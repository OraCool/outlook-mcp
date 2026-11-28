"""Staged files: short-lived upload/download links and ``file_id`` attachments.

A staged file lives in a private blob container as ``<file_id>/<filename>`` (``file_id`` is 32
random hex characters). Clients that cannot pass file bytes through tool arguments (for example a
model's code sandbox) upload to a write-only link and refer to the file by ``file_id``; files can
also be fetched from the deployment's document storage into staging and downloaded through a
read-only link. Links are blob-scoped user delegation SAS (HTTPS only, minutes-long). Staged files
are never deleted here: the container's lifecycle policy removes them.

Nothing here logs file names, keys, links or content.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from outlook_mcp.auth.managed_identity import (
    ManagedIdentityError,
    get_managed_identity_token,
)
from outlook_mcp.config import get_settings
from outlook_mcp.storage.azure_blob import (
    STORAGE_RESOURCE,
    StorageConfigError,
    _validate_shape,
    blob_url,
    get_blob,
    get_user_delegation_key,
    list_blobs,
    normalize_container_url,
    parse_allowed_prefixes,
    put_blob,
    user_delegation_sas,
    validate_storage_key,
)
from outlook_mcp.tools._attachments import guess_content_type
from outlook_mcp.tools._common import tool_error_token
from outlook_mcp.tools._notify import tool_log_info, tool_log_warning

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context

FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_CLOCK_SKEW = timedelta(minutes=5)
_FETCH_TIMEOUT_SECONDS = 25.0


class StagingError(Exception):
    """A staging failure; ``payload`` is the tool's JSON error object (no names, keys or links)."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(payload.get("error", "staging_error"))
        self.payload = payload


def _storage_http_client() -> httpx.Client:
    return httpx.Client(timeout=120.0)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _staging_container(s: Any) -> str:
    """Validated staging container URL, or raise ``StagingError`` (configuration / trust checks)."""
    if s.graph_trust_request_headers:
        # Staging uses the server's managed identity; callers bringing their own Graph identity must
        # not be able to use the server's storage.
        raise StagingError(
            {
                "error": "configuration_error",
                "message": "Staged files use the server's managed identity; set GRAPH_TRUST_REQUEST_HEADERS=false.",
            }
        )
    if not s.attachment_staging_container_url.strip():
        raise StagingError(
            {
                "error": "configuration_error",
                "message": "Set ATTACHMENT_STAGING_CONTAINER_URL.",
            }
        )
    try:
        return normalize_container_url(s.attachment_staging_container_url)
    except StorageConfigError as e:
        raise StagingError(
            {
                "error": "configuration_error",
                "message": str(e).replace("ATTACHMENT_BLOB", "ATTACHMENT_STAGING"),
            }
        ) from None


def _filename(name: str) -> str:
    """A single path segment usable as a blob name and attachment name, or raise ``StagingError``."""
    try:
        clean = _validate_shape(name)
    except ValueError as e:
        raise StagingError({"error": "invalid_filename", "reason": str(e)}) from None
    if "/" in clean:
        raise StagingError({"error": "invalid_filename", "reason": "contains_slash"})
    if len(clean) > 255:
        raise StagingError({"error": "invalid_filename", "reason": "too_long"})
    return clean


def _check_file_id(file_id: str) -> str:
    fid = (file_id or "").strip().lower()
    if not FILE_ID_RE.match(fid):
        raise StagingError(
            {
                "error": "invalid_file_id",
                "message": "file_id must be 32 hex characters.",
            }
        )
    return fid


def _storage_token(s: Any) -> str:
    try:
        token, _expires = get_managed_identity_token(
            STORAGE_RESOURCE, client_id=s.azure_client_id
        )
    except ManagedIdentityError as e:
        raise StagingError(tool_error_token(e)) from None
    return token


def _http_failure(e: Exception) -> StagingError:
    if isinstance(e, httpx.HTTPStatusError):
        return StagingError(
            {
                "error": "storage_error",
                "status_code": e.response.status_code,
                "storage_error_code": e.response.headers.get("x-ms-error-code", ""),
            }
        )
    if isinstance(e, httpx.HTTPError):
        return StagingError(
            {"error": "network_error", "message": "Could not reach Azure Blob Storage."}
        )
    return StagingError(
        {"error": "storage_error", "message": "Azure Blob Storage request failed."}
    )


def _link(
    container: str, blob: str, token: str, permissions: str, ttl_minutes: int
) -> tuple[str, str]:
    """``(url, expires_at)`` of a blob-scoped user delegation SAS link."""
    now = _now()
    start, expiry = now - _CLOCK_SKEW, now + timedelta(minutes=ttl_minutes)
    with _storage_http_client() as http:
        key = get_user_delegation_key(
            container, start, expiry + _CLOCK_SKEW, token, http
        )
    query = user_delegation_sas(
        container, blob, key, permissions=permissions, start=start, expiry=expiry
    )
    return f"{blob_url(container, blob)}?{query}", _iso(expiry)


def _locate(container: str, file_id: str, token: str) -> tuple[str, int]:
    """``(blob_name, size)`` of a staged file, or raise ``StagingError`` (not uploaded yet / expired)."""
    with _storage_http_client() as http:
        found = list_blobs(container, f"{file_id}/", token, http)
    if len(found) != 1 or not found[0][1]:
        raise StagingError(
            {
                "error": "file_not_found",
                "message": "No staged file with this file_id (not uploaded yet, empty, or already expired).",
            }
        )
    return found[0]


def read_staged_file(file_id: str, max_bytes: int) -> tuple[str, bytes]:
    """``(filename, bytes)`` of a staged file of at most ``max_bytes``. Blocking; raises ``StagingError``."""
    s = get_settings()
    container = _staging_container(s)
    fid = _check_file_id(file_id)
    token = _storage_token(s)
    too_large = StagingError({"error": "file_too_large", "max_bytes": max_bytes})
    try:
        blob, size = _locate(container, fid, token)
        if size > max_bytes:
            raise too_large
        with _storage_http_client() as http:
            # Ranged read: the listed size is advisory, the cap is enforced on what is actually read.
            data = get_blob(container, blob, token, http, max_bytes=max_bytes)
    except StagingError:
        raise
    except Exception as e:  # noqa: BLE001 - never let transport surprises escape with names in them
        raise _http_failure(e) from None
    if len(data) > max_bytes:
        raise too_large
    return blob.split("/", 1)[1], data


async def resolve_file_id_attachments(
    attachments: list[Any], max_bytes: int, max_total_bytes: int
) -> dict[str, Any] | None:
    """Replace ``file_id`` attachment entries with their staged content in place; return an error or None.

    Each file is capped at ``max_bytes`` and all staged files of one call together at ``max_total_bytes``
    (checked before each download, so nothing beyond the budget is read).
    """
    remaining = max_total_bytes
    for a in attachments:
        if not getattr(a, "file_id", None):
            continue
        cap = min(max_bytes, remaining)
        if cap <= 0:
            return {
                "error": "file_too_large",
                "message": "Staged attachments exceed the total size limit.",
                "max_total_bytes": max_total_bytes,
            }
        try:
            name, data = await asyncio.to_thread(read_staged_file, a.file_id, cap)
        except StagingError as e:
            if e.payload.get("error") == "file_too_large" and cap < max_bytes:
                return {
                    "error": "file_too_large",
                    "message": "Staged attachments exceed the total size limit.",
                    "max_total_bytes": max_total_bytes,
                }
            return e.payload
        remaining -= len(data)
        a.content_base64 = base64.b64encode(data).decode()
        if not a.filename:
            a.filename = name
        a.file_id = None
    return None


def _result(payload: dict[str, Any]) -> str:
    return json.dumps(payload)


async def create_upload_link(filename: str, ctx: Context) -> str:
    """Create a write-only link for uploading one file into staging."""
    s = get_settings()
    if not s.enable_write_operations:
        return _result(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable uploads.",
            }
        )
    try:
        container = _staging_container(s)
        name = _filename(filename)
        file_id = secrets.token_hex(16)
        blob = f"{file_id}/{name}"

        def _make() -> tuple[str, str]:
            token = _storage_token(s)
            try:
                return _link(container, blob, token, "c", s.attachment_link_ttl_minutes)
            except StagingError:
                raise
            except Exception as e:  # noqa: BLE001
                raise _http_failure(e) from None

        url, expires = await asyncio.to_thread(_make)
    except StagingError as e:
        await tool_log_warning(ctx, f"create_upload_link: {e.payload.get('error')}")
        return _result(e.payload)
    await tool_log_info(ctx, "create_upload_link: ok")
    return _result(
        {
            "ok": True,
            "file_id": file_id,
            "upload_url": url,
            "method": "PUT",
            "headers": {"x-ms-blob-type": "BlockBlob"},
            "expires_at": expires,
            "max_bytes": s.max_attachment_upload_bytes,
            "command": f"curl -sS --fail -X PUT -H 'x-ms-blob-type: BlockBlob' -T <local file> '{url}'",
        }
    )


async def create_download_link(file_id: str, ctx: Context) -> str:
    """Create a read-only link for one staged file."""
    s = get_settings()
    try:
        container = _staging_container(s)
        fid = _check_file_id(file_id)

        def _make() -> tuple[str, int, str, str]:
            token = _storage_token(s)
            try:
                blob, size = _locate(container, fid, token)
                url, expires = _link(
                    container, blob, token, "r", s.attachment_link_ttl_minutes
                )
            except StagingError:
                raise
            except Exception as e:  # noqa: BLE001
                raise _http_failure(e) from None
            return blob, size, url, expires

        blob, size, url, expires = await asyncio.to_thread(_make)
    except StagingError as e:
        await tool_log_warning(ctx, f"create_download_link: {e.payload.get('error')}")
        return _result(e.payload)
    await tool_log_info(ctx, "create_download_link: ok")
    return _result(
        {
            "ok": True,
            "file_id": fid,
            "filename": blob.split("/", 1)[1],
            "bytes": size,
            "download_url": url,
            "expires_at": expires,
            "command": f"curl -sS --fail -o <local file> '{url}'",
        }
    )


# Token audiences that must never be sent to a fetch endpoint (they open storage, Graph, ARM or Key Vault).
_FORBIDDEN_AUDIENCE_HOSTS = frozenset(
    {
        "storage.azure.com",
        "graph.microsoft.com",
        "management.azure.com",
        "management.core.windows.net",
        "vault.azure.net",
        "login.microsoftonline.com",
        "graph.windows.net",
        "outlook.office.com",
        "outlook.office365.com",
    }
)
_FORBIDDEN_AUDIENCE_SUFFIXES = (
    ".blob.core.windows.net",
    ".vault.azure.net",
    ".documents.azure.com",
    ".database.windows.net",
)


def _audience_allowed(audience: str) -> bool:
    a = audience.strip().lower()
    host = (urlsplit(a).hostname or "") if "://" in a else ""
    if a.startswith("api://"):
        return True
    if host in _FORBIDDEN_AUDIENCE_HOSTS or host.endswith(_FORBIDDEN_AUDIENCE_SUFFIXES):
        return False
    return bool(a)


def _fetch_endpoint(s: Any) -> str:
    url = s.attachment_fetch_url.strip()
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or not s.attachment_fetch_audience.strip()
    ):
        raise StagingError(
            {
                "error": "configuration_error",
                "message": "Set ATTACHMENT_FETCH_URL (https) and ATTACHMENT_FETCH_AUDIENCE.",
            }
        )
    if not _audience_allowed(s.attachment_fetch_audience):
        raise StagingError(
            {
                "error": "configuration_error",
                "message": "ATTACHMENT_FETCH_AUDIENCE must be an audience of its own (e.g. api://...), not storage, Graph, ARM or Key Vault.",
            }
        )
    if not s.attachment_fetch_allowed_prefixes.strip():
        raise StagingError(
            {
                "error": "configuration_error",
                "message": "Set ATTACHMENT_FETCH_ALLOWED_PREFIXES.",
            }
        )
    return url


def _fetch_http_client() -> httpx.Client:
    return httpx.Client(timeout=_FETCH_TIMEOUT_SECONDS)


async def fetch_from_storage(key: str, ctx: Context) -> str:
    """Copy one stored file (by key) into staging; returns its ``file_id`` and a download link."""
    s = get_settings()
    try:
        container = _staging_container(s)
        endpoint = _fetch_endpoint(s)
        try:
            prefixes = parse_allowed_prefixes(s.attachment_fetch_allowed_prefixes)
        except StorageConfigError as e:
            raise StagingError(
                {
                    "error": "configuration_error",
                    "message": str(e).replace(
                        "ATTACHMENT_ALLOWED", "ATTACHMENT_FETCH_ALLOWED"
                    ),
                }
            ) from None
        try:
            norm_key = validate_storage_key(key, prefixes)
        except ValueError as e:
            raise StagingError({"error": "invalid_key", "reason": str(e)}) from None
        name = _filename(norm_key.rsplit("/", 1)[-1])
        file_id = secrets.token_hex(16)
        blob = f"{file_id}/{name}"

        def _run() -> tuple[int, str, str]:
            try:
                fetch_token, _exp = get_managed_identity_token(
                    s.attachment_fetch_audience.strip(), client_id=s.azure_client_id
                )
            except ManagedIdentityError as e:
                raise StagingError(tool_error_token(e)) from None
            try:
                with _fetch_http_client() as http:
                    resp = http.post(
                        endpoint,
                        json={"key": norm_key, "target": blob},
                        headers={"Authorization": f"Bearer {fetch_token}"},
                    )
            except httpx.TimeoutException:
                raise StagingError(
                    {
                        "error": "fetch_timeout",
                        "message": "The storage did not answer in time.",
                    }
                ) from None
            except Exception:  # noqa: BLE001
                raise StagingError(
                    {
                        "error": "network_error",
                        "message": "Could not reach the fetch endpoint.",
                    }
                ) from None
            if resp.status_code == 404:
                raise StagingError(
                    {"error": "not_found", "message": "No stored file with this key."}
                )
            if resp.status_code == 413:
                raise StagingError(
                    {
                        "error": "file_too_large",
                        "message": "The stored file is too large to fetch.",
                    }
                )
            if resp.status_code >= 300:
                raise StagingError(
                    {"error": "fetch_error", "status_code": resp.status_code}
                )
            token = _storage_token(s)
            try:
                try:
                    _blob, size = _locate(container, file_id, token)
                except StagingError:
                    raise StagingError(
                        {
                            "error": "fetch_error",
                            "message": "The fetch endpoint reported success but no file was staged.",
                        }
                    ) from None
                url, expires = _link(
                    container, blob, token, "r", s.attachment_link_ttl_minutes
                )
            except StagingError:
                raise
            except Exception as e:  # noqa: BLE001
                raise _http_failure(e) from None
            return size, url, expires

        size, url, expires = await asyncio.to_thread(_run)
    except StagingError as e:
        await tool_log_warning(ctx, f"fetch_from_storage: {e.payload.get('error')}")
        return _result(e.payload)
    await tool_log_info(ctx, "fetch_from_storage: ok")
    return _result(
        {
            "ok": True,
            "file_id": file_id,
            "filename": name,
            "bytes": size,
            "download_url": url,
            "expires_at": expires,
            "command": f"curl -sS --fail -o <local file> '{url}'",
        }
    )


async def save_file_to_storage(file_id: str, key: str, ctx: Context) -> str:
    """Copy one staged file to the attachment storage container under ``key`` (queued for delivery)."""
    s = get_settings()
    if not s.enable_write_operations:
        return _result(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable save_file_to_storage.",
            }
        )
    try:
        _staging_container(s)
        if (
            s.attachment_storage != "azure_blob"
            or not s.attachment_blob_container_url.strip()
        ):
            raise StagingError(
                {
                    "error": "configuration_error",
                    "message": "Set ATTACHMENT_STORAGE=azure_blob and ATTACHMENT_BLOB_CONTAINER_URL.",
                }
            )
        try:
            target = normalize_container_url(s.attachment_blob_container_url)
            prefixes = parse_allowed_prefixes(s.attachment_allowed_prefixes)
        except StorageConfigError as e:
            raise StagingError(
                {"error": "configuration_error", "message": str(e)}
            ) from None
        try:
            norm_key = validate_storage_key(key, prefixes)
        except ValueError as e:
            raise StagingError({"error": "invalid_key", "reason": str(e)}) from None

        def _run() -> int:
            _name, data = read_staged_file(file_id, s.max_attachment_upload_bytes)
            token = _storage_token(s)
            try:
                with _storage_http_client() as http:
                    put_blob(
                        target,
                        norm_key,
                        data,
                        guess_content_type(norm_key, None),
                        token,
                        http,
                    )
            except Exception as e:  # noqa: BLE001
                raise _http_failure(e) from None
            return len(data)

        size = await asyncio.to_thread(_run)
    except StagingError as e:
        await tool_log_warning(ctx, f"save_file_to_storage: {e.payload.get('error')}")
        return _result(e.payload)
    await tool_log_info(ctx, "save_file_to_storage: complete")
    return _result({"ok": True, "queued": True, "key": norm_key, "bytes": size})
