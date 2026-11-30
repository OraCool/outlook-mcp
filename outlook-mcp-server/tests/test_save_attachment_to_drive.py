"""save_attachment_to_drive: create-only save of a mail attachment into the configured library."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from outlook_mcp import server
from outlook_mcp.config import Settings, get_settings
from outlook_mcp.storage import drive
from outlook_mcp.tools import email_reader

DRIVE = "drive-abc"
DATA = b"%PDF-1.4 attachment"
REL = "Inbox/2026/Счёт — итог #2.pdf"
SECRET_BITS = ("Счёт", "итог", "Inbox")


class _S(Settings):
    enable_write_operations: bool = True
    graph_trust_request_headers: bool = False
    graph_application_credential: str = "managed_identity"
    attachment_drive_id: str = DRIVE
    attachment_drive_root: str = "Shared Files/In"


def _client(meta: dict | None = None, data: bytes = DATA) -> AsyncMock:
    c = AsyncMock()
    c.get_attachment = AsyncMock(
        return_value=meta
        if meta is not None
        else {"@odata.type": "#microsoft.graph.fileAttachment", "name": "x.pdf", "size": len(data), "isInline": False}
    )
    c.get_attachment_raw_bytes = AsyncMock(return_value=(data, "application/pdf"))
    return c


async def _call(path: str, handler, client: AsyncMock | None = None, settings: Settings | None = None) -> str:
    s = settings or _S()
    with (
        patch("outlook_mcp.tools.email_reader.get_settings", return_value=s),
        patch("outlook_mcp.storage.drive.get_settings", return_value=s),
        patch("outlook_mcp.tools.email_reader.make_graph_client", return_value=client or _client()),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("tok", 9_999_999_999)),
        patch(
            "outlook_mcp.storage.drive._http_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    ):
        return await email_reader.save_attachment_to_drive("m1", "a1", path, ctx=None)


def _created(seen: list[httpx.Request]):
    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(201, json={"name": "Счёт — итог #2.pdf", "size": len(DATA), "webUrl": "https://sp/x"})

    return handler


@pytest.mark.asyncio
async def test_saves_create_only() -> None:
    seen: list[httpx.Request] = []
    out = json.loads(await _call(REL, _created(seen)))
    assert out == {"saved": True, "name": "Счёт — итог #2.pdf", "size": len(DATA), "web_url": "https://sp/x"}
    assert len(seen) == 1
    assert seen[0].method == "PUT"
    assert seen[0].url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert seen[0].content == DATA


@pytest.mark.asyncio
async def test_existing_not_overwritten() -> None:
    out = json.loads(await _call(REL, lambda r: httpx.Response(409, json={"error": {"message": REL}})))
    assert out == {
        "error": "already_exists",
        "message": "a file already exists at this path; nothing was overwritten",
    }


@pytest.mark.asyncio
async def test_path_rules() -> None:
    def boom(r: httpx.Request) -> httpx.Response:
        raise AssertionError("no request for an invalid path")

    for bad in ("", "/abs.pdf", "a/../b.pdf", "a//b.pdf", "a/b.", "a/b:c.pdf", "a/ b.pdf"):
        out = json.loads(await _call(bad, boom))
        assert out["error"] == "invalid_path", bad
        assert bad not in out["message"] or bad == ""


@pytest.mark.asyncio
async def test_refuses_non_file_and_inline_attachments() -> None:
    def boom(r: httpx.Request) -> httpx.Response:
        raise AssertionError("no upload")

    for odata, inline in (
        ("#microsoft.graph.itemAttachment", False),
        ("#microsoft.graph.referenceAttachment", False),
        ("#microsoft.graph.fileAttachment", True),
    ):
        meta = {"@odata.type": odata, "name": "Секрет.pdf", "size": 3, "isInline": inline}
        out = json.loads(await _call(REL, boom, client=_client(meta)))
        assert out["error"] == "validation_error"
        assert "Секрет" not in json.dumps(out, ensure_ascii=False)


@pytest.mark.asyncio
async def test_metadata_uses_select_and_oversize_refused_before_content() -> None:
    def boom(r: httpx.Request) -> httpx.Response:
        raise AssertionError("no upload")

    c = _client()
    out = json.loads(await _call(REL, boom, client=c, settings=_S(max_attachment_upload_bytes=5)))
    assert out["error"] == "too_large"
    select = c.get_attachment.await_args.kwargs["select"]
    assert "contentBytes" not in select
    assert set(select.split(",")) == {"id", "size", "isInline"}
    c.get_attachment_raw_bytes.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_session_for_large_files() -> None:
    big = b"x" * 4_000_001
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if r.url.path.endswith("/createUploadSession"):
            return httpx.Response(200, json={"uploadUrl": "https://up.example.net/s"})
        return httpx.Response(201, json={"name": "n", "size": len(big), "webUrl": "https://sp/b"})

    out = json.loads(await _call(REL, handler, client=_client(data=big)))
    assert out["saved"] is True and out["size"] == len(big)
    assert json.loads(seen[0].content) == {"item": {"@microsoft.graph.conflictBehavior": "fail"}}

    def conflict(r: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": {"message": REL}})

    out = json.loads(await _call(REL, conflict, client=_client(data=big)))
    assert out["error"] == "already_exists"


@pytest.mark.asyncio
async def test_too_large_by_cap() -> None:
    def boom(r: httpx.Request) -> httpx.Response:
        raise AssertionError("no upload")

    s = _S(max_attachment_upload_bytes=5)
    out = json.loads(await _call(REL, boom, settings=s))
    assert out["error"] == "too_large"


@pytest.mark.asyncio
async def test_write_disabled_and_not_configured() -> None:
    def boom(r: httpx.Request) -> httpx.Response:
        raise AssertionError("no request")

    assert json.loads(await _call(REL, boom, settings=_S(enable_write_operations=False)))["error"] == "write_disabled"
    assert json.loads(await _call(REL, boom, settings=_S(attachment_drive_id="")))["error"] == "configuration_error"


@pytest.mark.asyncio
async def test_logs_have_no_names(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    ok = await _call(REL, _created([]))
    exists = await _call(REL, lambda r: httpx.Response(409))
    fail = await _call(REL, lambda r: httpx.Response(500, text=REL))
    for out in (exists, fail):
        assert not any(b in out for b in SECRET_BITS)
    assert json.loads(fail)["error"] == "graph_error"
    assert json.loads(ok)["saved"] is True
    text = "\n".join(r.getMessage() for r in caplog.records)
    for bit in (*SECRET_BITS, "x.pdf", "sp/x"):
        assert bit not in text


# --- registration ---------------------------------------------------------------------------


def _names(monkeypatch: pytest.MonkeyPatch, **env: str) -> set[str]:
    for key in (
        "MCP_ENABLED_TOOLS",
        "MCP_DISABLED_TOOLS",
        "ATTACHMENT_DRIVE_ID",
        "ATTACHMENT_DRIVE_ROOT",
        "GRAPH_APPLICATION_CREDENTIAL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ENABLE_WRITE_OPERATIONS", "false")
    monkeypatch.setenv("GRAPH_TRUST_REQUEST_HEADERS", "false")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        return {t.name for t in asyncio.run(server.build_mcp().list_tools())}
    finally:
        get_settings.cache_clear()


_DRIVE_ENV = {
    "ATTACHMENT_DRIVE_ID": DRIVE,
    "GRAPH_APPLICATION_CREDENTIAL": "managed_identity",
    "ENABLE_WRITE_OPERATIONS": "true",
}


def test_not_registered_without_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "save_attachment_to_drive" not in _names(monkeypatch)
    assert "save_attachment_to_drive" not in _names(monkeypatch, ENABLE_WRITE_OPERATIONS="true")
    # drive configured but writes off
    env = {k: v for k, v in _DRIVE_ENV.items() if k != "ENABLE_WRITE_OPERATIONS"}
    assert "save_attachment_to_drive" not in _names(monkeypatch, **env)
    with pytest.raises(ValueError, match="save_attachment_to_drive"):
        _names(monkeypatch, MCP_ENABLED_TOOLS="save_attachment_to_drive")


def test_registered_with_drive_and_respects_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "save_attachment_to_drive" in _names(monkeypatch, **_DRIVE_ENV)
    assert "save_attachment_to_drive" not in _names(
        monkeypatch, MCP_DISABLED_TOOLS="save_attachment_to_drive", **_DRIVE_ENV
    )
    assert _names(monkeypatch, MCP_ENABLED_TOOLS="save_attachment_to_drive", **_DRIVE_ENV) == {
        "save_attachment_to_drive"
    }


def test_instruction_line() -> None:
    from outlook_mcp.instructions import build_instructions

    assert "save_attachment_to_drive: create-only; an existing file is never replaced." in build_instructions(
        {"save_attachment_to_drive"}
    )
    assert "save_attachment_to_drive" not in build_instructions({"get_email"})


def test_drive_module_exports() -> None:
    assert hasattr(drive, "upload_drive_file_create_only")
