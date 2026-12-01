"""Signatures for drafts, loaded from a local folder (``SIGNATURES_DIR``) or a document-library folder
(``SIGNATURES_DRIVE_PATH``, read with the server's managed identity like drive attachments).

The folder holds a JSON manifest (``SIGNATURES_MANIFEST``, default ``signatures.json``) and one HTML file per
signature (a whole ``.htm`` saved from Outlook is fine: only its ``<body>`` content is used)::

    {
      "signatures": [
        {"id": "sales-en", "file": "sales-en.htm", "language": "en", "mailboxes": ["sales@example.com"]}
      ],
      "defaults": {"sales@example.com": "sales-en", "*": "sales-en"}
    }

``mailboxes`` (optional) limits which mailboxes may use a signature; ``defaults`` maps a mailbox (or ``*``
for any) to its default signature. The set is cached for ``SIGNATURES_CACHE_SECONDS``; when a reload fails
the last good set stays in use. Logs and errors never contain file names, paths or signature content.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from outlook_mcp.storage.drive import DriveError, download_drive_file, drive_enabled, normalize_drive_path
from outlook_mcp.tools._draft_layout import Signature, body_inner

MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 64 * 1024
MAX_SIGNATURES = 50
NONE_ID = "none"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")

log = logging.getLogger(__name__)


class SignaturesUnavailable(RuntimeError):
    """Signatures are configured but could not be loaded (and no earlier set is cached)."""


@dataclass(frozen=True)
class SignatureSet:
    signatures: dict[str, Signature] = field(default_factory=dict)
    defaults: dict[str, str] = field(default_factory=dict)  # lower-case mailbox or "*" -> id

    def allowed(self, mailbox: str | None) -> list[Signature]:
        mb = (mailbox or "").strip().lower()
        return [s for s in self.signatures.values() if s.mailboxes is None or (mb and mb in s.mailboxes)]

    def default_for(self, mailbox: str | None) -> Signature | None:
        mb = (mailbox or "").strip().lower()
        sid = self.defaults.get(mb) if mb else None
        sid = sid or self.defaults.get("*")
        sig = self.signatures.get(sid or "")
        return sig if sig and sig in self.allowed(mailbox) else None


def configured(settings: Any) -> bool:
    return bool(_dir(settings) or _drive_folder(settings))


def _str_setting(settings: Any, name: str, default: str = "") -> str:
    v = getattr(settings, name, default)
    return v.strip() if isinstance(v, str) else default


def _dir(settings: Any) -> str:
    return _str_setting(settings, "signatures_dir")


def _drive_folder(settings: Any) -> str:
    return _str_setting(settings, "signatures_drive_path").strip("/")


def _manifest_name(settings: Any) -> str:
    return _str_setting(settings, "signatures_manifest") or "signatures.json"


def _single_segment(name: Any) -> str:
    if not isinstance(name, str) or "/" in name or "\\" in name:
        raise ValueError("a file name must be a single path segment")
    return normalize_drive_path(name)


def parse_manifest(raw: bytes) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Validate the manifest; returns its signature entries and defaults. ``ValueError`` with fixed texts."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest too large")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("manifest is not valid JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("signatures"), list):
        raise ValueError("manifest needs a 'signatures' list")
    entries = data["signatures"]
    if not entries or len(entries) > MAX_SIGNATURES:
        raise ValueError(f"manifest needs 1 to {MAX_SIGNATURES} signatures")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for e in entries:
        if not isinstance(e, dict):
            raise ValueError("each signature must be an object")
        sid = e.get("id")
        if not isinstance(sid, str) or not _ID_RE.match(sid) or sid == NONE_ID:
            raise ValueError("signature id must match [a-z0-9][a-z0-9-]* (max 40) and not be 'none'")
        if sid in seen:
            raise ValueError("duplicate signature id")
        seen.add(sid)
        file = _single_segment(e.get("file"))
        lang = e.get("language", "")
        if not isinstance(lang, str) or len(lang) > 20:
            raise ValueError("language must be a short string")
        mbs = e.get("mailboxes")
        if mbs is not None:
            if not isinstance(mbs, list) or not all(isinstance(m, str) and _EMAIL_RE.match(m) for m in mbs):
                raise ValueError("mailboxes must be a list of addresses")
            mbs = frozenset(m.strip().lower() for m in mbs)
        out.append({"id": sid, "file": file, "language": lang, "mailboxes": mbs})
    defaults_raw = data.get("defaults") or {}
    if not isinstance(defaults_raw, dict):
        raise ValueError("defaults must be an object")
    defaults: dict[str, str] = {}
    by_id = {e["id"]: e for e in out}
    for mb, sid in defaults_raw.items():
        key = str(mb).strip().lower()
        if key != "*" and not _EMAIL_RE.match(key):
            raise ValueError("defaults keys must be addresses or '*'")
        entry = by_id.get(sid) if isinstance(sid, str) else None
        if entry is None:
            raise ValueError("a default refers to an unknown signature")
        if key != "*" and entry["mailboxes"] is not None and key not in entry["mailboxes"]:
            raise ValueError("a default signature is not allowed for its mailbox")
        defaults[key] = sid
    return out, defaults


def _decode_signature(raw: bytes) -> str:
    if len(raw) > MAX_SIGNATURE_BYTES:
        raise ValueError("signature file too large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("signature file is not UTF-8") from None
    inner = body_inner(text)
    if not inner:
        raise ValueError("signature file is empty")
    return inner


async def _read_dir(folder: str, name: str, max_bytes: int) -> bytes:
    path = Path(folder) / name

    def read() -> bytes:
        with path.open("rb") as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("signature source file too large")
        return data

    try:
        return await asyncio.to_thread(read)
    except OSError:
        raise ValueError("signature source file could not be read") from None


async def _read_drive(folder: str, name: str, max_bytes: int) -> bytes:
    try:
        _n, data = await download_drive_file(f"{folder}/{name}", max_bytes=max_bytes)
    except DriveError:
        raise ValueError("signature source file could not be read") from None
    return data


async def load_signature_set(settings: Any) -> SignatureSet:
    """Read and validate the configured source (no cache). ``ValueError`` with fixed texts on any problem."""
    folder_dir, folder_drive = _dir(settings), _drive_folder(settings)
    if folder_dir and folder_drive:
        raise ValueError("set only one of SIGNATURES_DIR and SIGNATURES_DRIVE_PATH")
    if folder_drive:
        if not drive_enabled(settings):
            raise ValueError("SIGNATURES_DRIVE_PATH needs drive access (ATTACHMENT_DRIVE_ID, managed identity)")
        folder = normalize_drive_path(folder_drive)

        async def read(name: str, cap: int) -> bytes:
            return await _read_drive(folder, name, cap)
    else:

        async def read(name: str, cap: int) -> bytes:
            return await _read_dir(folder_dir, name, cap)

    entries, defaults = parse_manifest(await read(_single_segment(_manifest_name(settings)), MAX_MANIFEST_BYTES))
    sigs: dict[str, Signature] = {}
    for e in entries:
        content = _decode_signature(await read(e["file"], MAX_SIGNATURE_BYTES))
        sigs[e["id"]] = Signature(id=e["id"], language=e["language"], html=content, mailboxes=e["mailboxes"])
    return SignatureSet(signatures=sigs, defaults=defaults)


_cache: tuple[float, SignatureSet] | None = None
_lock = asyncio.Lock()


def reset_signature_cache() -> None:
    global _cache
    _cache = None


async def get_signature_set(settings: Any) -> SignatureSet | None:
    """The cached set; ``None`` when signatures are not configured. Raises ``SignaturesUnavailable``."""
    global _cache
    if not configured(settings):
        return None
    raw_ttl = getattr(settings, "signatures_cache_seconds", 300)
    ttl = max(0, raw_ttl) if isinstance(raw_ttl, int) else 300
    now = time.monotonic()
    if _cache and now - _cache[0] < ttl:
        return _cache[1]
    async with _lock:
        if _cache and time.monotonic() - _cache[0] < ttl:
            return _cache[1]
        try:
            fresh = await load_signature_set(settings)
        except ValueError as e:
            if _cache:
                log.warning("signatures: reload failed, keeping the last good set (%s)", e)
                _cache = (time.monotonic(), _cache[1])
                return _cache[1]
            log.warning("signatures: load failed (%s)", e)
            raise SignaturesUnavailable(str(e)) from None
        _cache = (time.monotonic(), fresh)
        return fresh
