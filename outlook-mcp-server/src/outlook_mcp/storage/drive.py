"""Minimal Microsoft Graph drive access (OneDrive / SharePoint library) with the managed identity.

Paths are relative to ``ATTACHMENT_DRIVE_ROOT`` inside ``ATTACHMENT_DRIVE_ID``. Nothing here logs, and
error messages are fixed texts: never a path, a file name, a token or a Graph response body.
The bearer token goes to Graph only, never to download or upload-session URLs. Creates never
overwrite (``conflictBehavior=fail``); there is no delete.
"""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from typing import Any
from urllib.parse import quote

import httpx

from outlook_mcp.auth.managed_identity import ManagedIdentityError, get_managed_identity_token
from outlook_mcp.config import get_settings

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_RESOURCE = "https://graph.microsoft.com"
MAX_PATH = 400
MAX_SEGMENT = 255
SIMPLE_UPLOAD_MAX = 4_000_000  # Graph simple PUT limit is 4 MB
CHUNK = 16 * 320 * 1024  # 5 MiB, a multiple of 320 KiB
_CONFLICT = "@microsoft.graph.conflictBehavior"
_FORBIDDEN = set('"*:<>?\\|')
_BAD_CATEGORIES = {"Cc", "Cf", "Zl", "Zp"}
_REDIRECTS = (301, 302, 303, 307, 308)

NOT_CONFIGURED = "drive attachments are not configured"

log = logging.getLogger(__name__)


class DriveError(ValueError):
    """A drive operation failed. ``str(e)`` is a fixed text without paths, names or Graph bodies."""


def drive_enabled(settings: Any) -> bool:
    """Drive access exists only with a drive id, the managed-identity credential and untrusted headers.

    The drive is read with the server's own identity, so the mail identity must be the server's own
    too (``GRAPH_TRUST_REQUEST_HEADERS=false``); otherwise a caller with a header token could pull
    library files into a mailbox of their choosing.
    """
    if not (
        bool(str(getattr(settings, "attachment_drive_id", "") or "").strip())
        and getattr(settings, "graph_application_credential", "") == "managed_identity"
        and getattr(settings, "graph_trust_request_headers", True) is False
    ):
        return False
    try:
        _root(settings)
    except ValueError:
        log.warning("ATTACHMENT_DRIVE_ROOT is invalid; drive attachments are disabled")
        return False
    return True


def _root(settings: Any) -> str:
    """The configured root (NFC, no surrounding '/'), validated with the path rules; '' = drive root."""
    root = str(getattr(settings, "attachment_drive_root", "") or "").strip("/")
    return normalize_drive_path(root) if root else ""


def normalize_drive_path(raw: str) -> str:
    """Validate a path relative to the configured root and return its NFC form (``ValueError`` otherwise).

    Whitespace is not trimmed: leading/trailing whitespace on a segment is itself invalid. Error
    messages never contain the path.
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError("path is empty")
    p = unicodedata.normalize("NFC", raw)
    if len(p) > MAX_PATH:
        raise ValueError(f"path is longer than {MAX_PATH} characters")
    if p.startswith("/"):
        raise ValueError("path must be relative (no leading '/')")
    for seg in p.split("/"):
        if seg == "":
            raise ValueError("path has an empty segment")
        if seg in (".", ".."):
            raise ValueError("path must not contain '.' or '..' segments")
        if len(seg) > MAX_SEGMENT:
            raise ValueError(f"a segment is longer than {MAX_SEGMENT} characters")
        if seg.endswith("."):
            raise ValueError("a segment must not end with '.'")
        if seg[0].isspace() or seg[-1].isspace():
            raise ValueError("a segment must not start or end with whitespace")
        if any(ch in _FORBIDDEN or unicodedata.category(ch) in _BAD_CATEGORIES for ch in seg):
            raise ValueError("a segment contains a forbidden or control character")
    return p


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=120.0, follow_redirects=False)


def _config() -> tuple[str, str, str]:
    s = get_settings()
    if not drive_enabled(s):
        raise DriveError(NOT_CONFIGURED)
    return s.attachment_drive_id.strip(), _root(s), s.azure_client_id


def _addr(drive_id: str, root: str, rel: str, suffix: str = "") -> str:
    full = f"{root}/{rel}" if root else rel
    enc = "/".join(quote(seg, safe="") for seg in full.split("/"))
    return f"{GRAPH}/drives/{quote(drive_id, safe='')}/root:/{enc}:{suffix}"


async def _token(client_id: str, what: str) -> str:
    try:
        token, _exp = await asyncio.to_thread(get_managed_identity_token, GRAPH_RESOURCE, client_id=client_id)
    except ManagedIdentityError:
        raise DriveError(f"{what} (managed identity unavailable)") from None
    return token


def _json(resp: httpx.Response, what: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        raise DriveError(f"{what} (malformed response)") from None
    if not isinstance(data, dict):
        raise DriveError(f"{what} (malformed response)")
    return data


async def _stream_get(
    http: httpx.AsyncClient, url: str, headers: dict[str, str], max_bytes: int
) -> tuple[int, str, bytes]:
    """GET with a running byte cap. Returns ``(status, location, body)``; body only on 2xx."""
    async with http.stream("GET", url, headers=headers) as resp:
        if not 200 <= resp.status_code < 300:
            return resp.status_code, resp.headers.get("Location", ""), b""
        length = resp.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > max_bytes:
            raise DriveError("drive attachment too large")
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) > max_bytes:
                raise DriveError("drive attachment too large")
        # bytes, not the bytearray: httpx treats a bytearray body as a sync iterable and an AsyncClient
        # then refuses it. The copy is brief; ``buf`` is released when this returns.
        return resp.status_code, "", bytes(buf)


async def download_drive_file(rel: str, *, max_bytes: int) -> tuple[str, bytes]:
    """Return ``(name, bytes)`` of the file at ``rel`` (relative to the configured root).

    ``max_bytes <= 0`` is refused as too large
    before any request. Raises ``DriveError`` (fixed messages) or ``ValueError`` for an invalid path.
    """
    drive_id, root, client_id = _config()
    rel = normalize_drive_path(rel)
    if max_bytes <= 0:
        raise DriveError("drive attachment too large")
    what = "drive attachment could not be read"
    token = await _token(client_id, what)
    auth = {"Authorization": f"Bearer {token}"}
    try:
        async with _http_client() as http:
            meta_resp = await http.get(_addr(drive_id, root, rel), headers=auth)
            if meta_resp.status_code == 404:
                raise DriveError("drive attachment not found")
            if meta_resp.status_code != 200:
                raise DriveError(f"{what} (HTTP {meta_resp.status_code})")
            meta = _json(meta_resp, what)
            if "folder" in meta or "file" not in meta:
                raise DriveError("drive attachment is a folder")
            try:
                size = int(meta.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if size > max_bytes:
                raise DriveError("drive attachment too large")
            status, location, body = await _stream_get(http, _addr(drive_id, root, rel, "/content"), auth, max_bytes)
            if status in _REDIRECTS:
                if not location.startswith("https://"):
                    raise DriveError(f"{what} (bad redirect)")
                # Pre-authenticated download URL: no bearer token.
                status, _loc, body = await _stream_get(http, location, {}, max_bytes)
            if status == 404:
                raise DriveError("drive attachment not found")
            if not 200 <= status < 300:
                raise DriveError(f"{what} (HTTP {status})")
    except httpx.HTTPError as e:
        raise DriveError(f"{what} ({type(e).__name__})") from None
    if not body:
        raise DriveError("drive attachment is empty")
    name = unicodedata.normalize("NFC", str(meta.get("name") or rel.rsplit("/", 1)[-1]))
    return name, body


def _upload_result(resp: httpx.Response, what: str) -> dict[str, Any]:
    d = _json(resp, what)
    return {
        "name": unicodedata.normalize("NFC", str(d.get("name", ""))),
        "size": int(d.get("size") or 0),
        "web_url": str(d.get("webUrl", "")),
    }


def _check_upload(resp: httpx.Response, what: str) -> None:
    if resp.status_code == 409:
        raise FileExistsError("drive file already exists")
    if not 200 <= resp.status_code < 300:
        raise DriveError(f"{what} (HTTP {resp.status_code})")


async def upload_drive_file_create_only(rel: str, data: bytes) -> dict[str, Any]:
    """Create a new file at ``rel``; never overwrites (an existing item raises ``FileExistsError``).

    Returns ``{"name", "size", "web_url"}``. Large files go through an upload session.
    """
    drive_id, root, client_id = _config()
    rel = normalize_drive_path(rel)
    what = "drive file could not be written"
    token = await _token(client_id, what)
    auth = {"Authorization": f"Bearer {token}"}
    try:
        async with _http_client() as http:
            if len(data) <= SIMPLE_UPLOAD_MAX:
                resp = await http.put(
                    _addr(drive_id, root, rel, "/content"),
                    params={_CONFLICT: "fail"},
                    content=data,
                    headers={**auth, "Content-Type": "application/octet-stream"},
                )
                _check_upload(resp, what)
                return _upload_result(resp, what)
            resp = await http.post(
                _addr(drive_id, root, rel, "/createUploadSession"),
                json={"item": {_CONFLICT: "fail"}},
                headers=auth,
            )
            _check_upload(resp, what)
            upload_url = _json(resp, what).get("uploadUrl")
            if not isinstance(upload_url, str) or not upload_url.startswith("https://"):
                raise DriveError(f"{what} (no upload session)")
            total = len(data)
            pos = 0
            while pos < total:
                end = min(pos + CHUNK, total)
                # Upload-session URLs are pre-authenticated: no bearer token.
                part = await http.put(
                    upload_url, content=data[pos:end], headers={"Content-Range": f"bytes {pos}-{end - 1}/{total}"}
                )
                _check_upload(part, what)
                pos = end
                if pos == total:
                    if part.status_code in (200, 201):
                        return _upload_result(part, what)
                    raise DriveError(f"{what} (upload did not complete)")
            raise DriveError(f"{what} (upload did not complete)")
    except httpx.HTTPError as e:
        raise DriveError(f"{what} ({type(e).__name__})") from None
