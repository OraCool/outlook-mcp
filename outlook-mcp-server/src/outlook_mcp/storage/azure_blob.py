"""Minimal Azure Blob Storage client over plain HTTPS (no Azure SDK).

Authenticates with a bearer token (e.g. from a managed identity). Upload links are user
delegation SAS (signed with an Entra-issued key, so they work with shared-key access disabled).
Nothing here logs; error messages never contain tokens, keys, file names or content.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit

import httpx

MAX_KEY_LENGTH = 1024
BLOB_API_VERSION = "2023-11-03"
# Signed version of upload/download links; the string-to-sign layout below is the one for this version
# (it matches azure-storage-blob 12.31's output, see tests/test_attachment_uploads.py).
SAS_VERSION = "2026-10-06"
STORAGE_RESOURCE = "https://storage.azure.com/"
_BLOB_HOST_SUFFIX = ".blob.core.windows.net"
_CONTAINER_NAME_RE = re.compile(r"^[a-z0-9](?!.*--)[a-z0-9-]{1,61}[a-z0-9]$")
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class StorageConfigError(ValueError):
    """The storage configuration (container URL) is invalid."""


def normalize_container_url(container_url: str) -> str:
    """Return ``https://<acct>.blob.core.windows.net/<container>`` or raise ``StorageConfigError``."""
    raw = (container_url or "").strip()
    err = StorageConfigError(
        "ATTACHMENT_BLOB_CONTAINER_URL must look like https://<account>.blob.core.windows.net/<container>."
    )
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise err from None
    segments = [p for p in parts.path.split("/") if p]
    ok = (
        parts.scheme == "https"
        and host.endswith(_BLOB_HOST_SUFFIX)
        and len(host) > len(_BLOB_HOST_SUFFIX)
        and port is None
        and not parts.username
        and not parts.query
        and not parts.fragment
        and len(segments) == 1
        and parts.path.rstrip("/") == "/" + segments[0]
        and (segments[0] == "$root" or _CONTAINER_NAME_RE.match(segments[0]) is not None)
    )
    if not ok:
        raise err
    return f"https://{host}/{segments[0]}"


def _validate_shape(key: str) -> str:
    """Shared key rules (no prefix check); returns the NFC-normalized key or raises ``ValueError(code)``."""
    if key is None or not key.strip():
        raise ValueError("empty")
    k = unicodedata.normalize("NFC", key)
    if len(k) > MAX_KEY_LENGTH:
        raise ValueError("too_long")
    if k.startswith("/"):
        raise ValueError("absolute")
    if "\\" in k:
        raise ValueError("backslash")
    if any(unicodedata.category(c) in _FORBIDDEN_CATEGORIES for c in k):
        raise ValueError("control_char")
    segments = k.split("/")
    if any(s in ("..", ".") for s in segments):
        raise ValueError("dotdot")
    if any(s == "" for s in segments):
        raise ValueError("empty_segment")
    # Compatibility look-alikes (full-width dots/slashes, two-dot leader, ...) must not change the structure.
    nk = unicodedata.normalize("NFKC", k)
    nsegs = nk.split("/")
    if "\\" in nk or nk.count("/") != k.count("/") or any(s in ("..", ".", "") for s in nsegs):
        raise ValueError("dotdot" if any(s in ("..", ".") for s in nsegs) else "confusable")
    if any(s != s.strip() or s.endswith(".") for s in segments):
        raise ValueError("bad_segment_edge")
    return k


def parse_allowed_prefixes(value: str) -> list[str]:
    """Parse and validate the configured prefixes; invalid ones are a configuration error."""
    out: list[str] = []
    for raw in (value or "").split(","):
        if not raw.strip():
            continue
        try:
            out.append(_validate_shape(raw.strip().rstrip("/") or "/").rstrip("/"))
        except ValueError as e:
            raise StorageConfigError(f"ATTACHMENT_ALLOWED_PREFIXES contains an invalid prefix ({e}).") from None
    return out


def validate_storage_key(key: str, allowed_prefixes: list[str]) -> str:
    """Return the NFC-normalized key, or raise ``ValueError`` whose message is a reason code."""
    k = _validate_shape(key)
    prefixes = [unicodedata.normalize("NFC", p).rstrip("/") for p in allowed_prefixes if p.strip("/")]
    if prefixes and not any(k == p or k.startswith(p + "/") for p in prefixes):
        raise ValueError("prefix_not_allowed")
    return k


def blob_url(container_url: str, key: str) -> str:
    """Absolute blob URL: every key segment percent-encoded, ``/`` kept."""
    base = normalize_container_url(container_url)
    return base + "/" + "/".join(quote(seg, safe="") for seg in key.split("/"))


def put_blob(
    container_url: str,
    key: str,
    data: bytes,
    content_type: str,
    token: str,
    http: httpx.Client,
) -> None:
    """``PUT`` a block blob. Raises ``httpx.HTTPStatusError`` / ``httpx.HTTPError`` on failure."""
    url = blob_url(container_url, key)
    ctype = content_type if content_type.isascii() and content_type.isprintable() else "application/octet-stream"
    resp = http.put(
        url,
        content=data,
        headers={
            "x-ms-blob-type": "BlockBlob",
            "x-ms-version": BLOB_API_VERSION,
            "x-ms-blob-content-type": ctype or "application/octet-stream",
            "Authorization": f"Bearer {token}",
        },
    )
    resp.raise_for_status()


def get_blob(
    container_url: str, key: str, token: str, http: httpx.Client, *, max_bytes: int | None = None
) -> bytes:
    """Download a blob's bytes (at most ``max_bytes + 1`` when set, so callers can detect "too large").

    Raises ``httpx.HTTPStatusError`` / ``httpx.HTTPError`` on failure.
    """
    headers = {"x-ms-version": BLOB_API_VERSION, "Authorization": f"Bearer {token}"}
    if max_bytes is not None:
        headers["x-ms-range"] = f"bytes=0-{max_bytes}"
    resp = http.get(blob_url(container_url, key), headers=headers)
    resp.raise_for_status()
    return resp.content


def _xml_root(content: bytes) -> ET.Element:
    """Parse an Azure Storage XML response (may start with a byte-order mark)."""
    text = content.decode("utf-8-sig")
    return ET.fromstring(text)


def list_blobs(container_url: str, prefix: str, token: str, http: httpx.Client) -> list[tuple[str, int]]:
    """``(name, size)`` of blobs under ``prefix`` (first page, at most 50 entries)."""
    resp = http.get(
        normalize_container_url(container_url),
        params={"restype": "container", "comp": "list", "prefix": prefix, "maxresults": "50"},
        headers={"x-ms-version": BLOB_API_VERSION, "Authorization": f"Bearer {token}"},
    )
    resp.raise_for_status()
    out: list[tuple[str, int]] = []
    for blob in _xml_root(resp.content).iter("Blob"):
        name = blob.findtext("Name") or ""
        size = blob.findtext("Properties/Content-Length") or "0"
        out.append((name, int(size) if size.isdigit() else 0))
    return out


def _sas_time(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_user_delegation_key(
    container_url: str, start: datetime, expiry: datetime, token: str, http: httpx.Client
) -> dict[str, str]:
    """Request a user delegation key (needs ``generateUserDelegationKey``, e.g. Storage Blob Delegator)."""
    parts = urlsplit(normalize_container_url(container_url))
    body = f"<?xml version=\"1.0\" encoding=\"utf-8\"?><KeyInfo><Start>{_sas_time(start)}</Start><Expiry>{_sas_time(expiry)}</Expiry></KeyInfo>"
    resp = http.post(
        f"https://{parts.hostname}/",
        params={"restype": "service", "comp": "userdelegationkey"},
        content=body.encode(),
        headers={
            "x-ms-version": BLOB_API_VERSION,
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/xml",
        },
    )
    resp.raise_for_status()
    root = _xml_root(resp.content)
    fields = {
        "oid": "SignedOid",
        "tid": "SignedTid",
        "start": "SignedStart",
        "expiry": "SignedExpiry",
        "service": "SignedService",
        "version": "SignedVersion",
        "value": "Value",
    }
    key = {k: (root.findtext(tag) or "") for k, tag in fields.items()}
    if not all(key.values()):
        raise ValueError("incomplete user delegation key")
    return key


def user_delegation_sas(
    container_url: str,
    key: str,
    delegation_key: dict[str, str],
    *,
    permissions: str,
    start: datetime,
    expiry: datetime,
) -> str:
    """Query string of a blob-scoped user delegation SAS (HTTPS only), signed for ``SAS_VERSION``."""
    parts = urlsplit(normalize_container_url(container_url))
    account = (parts.hostname or "")[: -len(_BLOB_HOST_SUFFIX)]
    container = parts.path.strip("/")
    st, se = _sas_time(start), _sas_time(expiry)
    canonical = f"/blob/{account}/{container}/{key}"
    string_to_sign = "\n".join(
        [
            permissions,
            st,
            se,
            canonical,
            delegation_key["oid"],
            delegation_key["tid"],
            delegation_key["start"],
            delegation_key["expiry"],
            delegation_key["service"],
            delegation_key["version"],
            "",  # signedAuthorizedUserObjectId
            "",  # signedUnauthorizedUserObjectId
            "",  # signedCorrelationId
            "",  # signedKeyDelegatedUserTenantId
            "",  # signedDelegatedUserObjectId
            "",  # signedIP
            "https",
            SAS_VERSION,
            "b",
            "",  # signedSnapshotTime
            "",  # signedEncryptionScope
            "",  # signedRequestHeaders
            "",  # signedRequestQueryParameters
            "",  # rscc
            "",  # rscd
            "",  # rsce
            "",  # rscl
            "",  # rsct
        ]
    )
    sig = base64.b64encode(
        hmac.new(base64.b64decode(delegation_key["value"]), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode()
    return urlencode(
        {
            "st": st,
            "se": se,
            "sp": permissions,
            "spr": "https",
            "sv": SAS_VERSION,
            "sr": "b",
            "skoid": delegation_key["oid"],
            "sktid": delegation_key["tid"],
            "skt": delegation_key["start"],
            "ske": delegation_key["expiry"],
            "sks": delegation_key["service"],
            "skv": delegation_key["version"],
            "sig": sig,
        }
    )
