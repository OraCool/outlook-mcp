"""Mail content (subject, addresses, body, attachment and storage names) must not reach INFO+ logs."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from outlook_mcp import server
from outlook_mcp.config import Settings, get_settings
from outlook_mcp.tools import email_reader, email_writer, mailbox_settings

PDF = (Path(__file__).parent / "fixtures" / "contract_sample.pdf").read_bytes()
MARKER = "ZZ_MARKER_9431"
ADDRESS = "zz@contoso.com"
CONTAINER = "https://contosostorage.blob.core.windows.net/attachments"
MSG = {
    "id": "msg-1",
    "subject": f"Invoice {MARKER}",
    "bodyPreview": f"{MARKER} preview",
    "body": {"contentType": "text", "content": f"Hello {MARKER} {ADDRESS}"},
    "from": {"emailAddress": {"name": MARKER, "address": ADDRESS}},
    "toRecipients": [{"emailAddress": {"name": MARKER, "address": ADDRESS}}],
    "receivedDateTime": "2026-11-01T10:00:00Z",
    "isRead": False,
}


class _S(Settings):
    enable_write_operations: bool = True
    graph_trust_request_headers: bool = False
    attachment_storage: str = "azure_blob"
    attachment_blob_container_url: str = CONTAINER
    attachment_allowed_prefixes: str = ""


def _client() -> AsyncMock:
    c = AsyncMock()
    c.get_message = AsyncMock(return_value={**MSG, "isDraft": True})
    c.list_inbox = AsyncMock(return_value={"value": [MSG]})
    c.resolve_mail_folder_id_by_display_name = AsyncMock(return_value="folder-1")
    c.search_messages = AsyncMock(return_value={"value": [MSG]})
    c.create_message_rule = AsyncMock(return_value={"id": "rule-1", "displayName": MARKER})
    c.update_message_rule = AsyncMock(return_value={"id": "rule-1", "displayName": MARKER})
    c.delete_message_rule = AsyncMock(return_value=None)
    c.create_master_category = AsyncMock(return_value={"id": "cat-1", "displayName": MARKER})
    c.delete_master_category = AsyncMock(return_value=None)
    c.create_mail_folder = AsyncMock(return_value={"id": "f-1", "displayName": MARKER})
    c.update_message = AsyncMock(return_value={"id": "m1"})
    c.delete_message = AsyncMock(return_value=None)
    c.move_message = AsyncMock(return_value={"id": "m2", "parentFolderId": "folder-1", "subject": MARKER})
    c.create_reply = AsyncMock(return_value={"id": "draft-1", "subject": f"RE: {MARKER}"})
    c.get_attachment = AsyncMock(
        return_value={
            "@odata.type": "#microsoft.graph.fileAttachment",
            "id": "a1",
            "name": f"{MARKER}.pdf",
            "contentType": "application/pdf",
            "size": len(PDF),
        }
    )
    c.get_attachment_raw_bytes = AsyncMock(return_value=(PDF, "application/pdf"))
    return c


@pytest.mark.asyncio
async def test_no_content_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    client = _client()
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(201)))
    caplog.set_level(logging.DEBUG)
    with (
        patch("outlook_mcp.tools.email_reader.get_settings", return_value=_S()),
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=_S()),
        patch("outlook_mcp.tools.email_reader.make_graph_client", return_value=client),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
        patch("outlook_mcp.tools.email_reader.get_managed_identity_token", return_value=("tok", 9)),
        patch("outlook_mcp.tools.email_reader._storage_http_client", return_value=http),
    ):
        outs = [
            await email_reader.list_inbox(ctx=None, folder_name=f"{MARKER} folder"),
            await email_reader.get_email(f"{MARKER}-{ADDRESS}", ctx=None),
            await email_reader.get_attachment_text(f"{MARKER}-id", "a1", ctx=None),
            await email_reader.save_attachment_to_storage(f"{MARKER}-id", "a1", f"Docs/{MARKER}/x.pdf", ctx=None),
            await email_writer.create_reply_draft(ctx=None, message_id=f"{MARKER}-id", comment=f"{MARKER} {ADDRESS}"),
        ]
    # The tools really ran (not an early error), so the absence of the marker in logs means something.
    assert json.loads(outs[0])["count"] == 1
    assert MARKER in outs[1]
    assert json.loads(outs[2])["ok"] is True
    assert json.loads(outs[3])["ok"] is True
    assert json.loads(outs[4])["ok"] is True

    leaked = _leaked(caplog)
    assert leaked == []


def _leaked(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.INFO and (MARKER in r.getMessage() or ADDRESS in r.getMessage())
    ]


@pytest.mark.asyncio
async def test_no_names_or_queries_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Tools that take user/mail content as arguments (search query, rule/category/folder names, ids)."""
    client = _client()
    caplog.set_level(logging.DEBUG)
    ident = f"{MARKER}-{ADDRESS}"
    with (
        patch("outlook_mcp.tools.email_reader.get_settings", return_value=_S()),
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=_S()),
        patch("outlook_mcp.tools.mailbox_settings.get_settings", return_value=_S()),
        patch("outlook_mcp.tools.email_reader.make_graph_client", return_value=client),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
        patch("outlook_mcp.tools.mailbox_settings.make_graph_client", return_value=client),
    ):
        outs = [
            await email_reader.search_emails(f"from:{ADDRESS} {MARKER}", ctx=None),
            await email_reader.get_attachment_content(ident, ident, ctx=None),
            await mailbox_settings.create_message_rule(
                ctx=None,
                display_name=f"{MARKER} rule",
                sequence=1,
                conditions={"subjectContains": [MARKER]},
                actions={"markAsRead": True},
            ),
            await mailbox_settings.update_message_rule(ctx=None, rule_id=ident, display_name=f"{MARKER} rule"),
            await mailbox_settings.delete_message_rule(ctx=None, rule_id=ident),
            await mailbox_settings.create_master_category(ctx=None, display_name=f"{MARKER} cat"),
            await mailbox_settings.delete_master_category(ctx=None, category_id=ident),
            await email_writer.create_mail_folder(ctx=None, display_name=f"{MARKER} folder"),
            await email_writer.mark_as_read(ctx=None, message_id=ident),
            await email_writer.set_message_categories(ctx=None, message_id=ident, categories=[MARKER]),
            await email_writer.move_email(ctx=None, message_id=ident, destination_folder_id=ident),
            await email_writer.delete_draft(ctx=None, message_id=ident),
        ]
    # Each tool ran past argument validation (otherwise the empty-log assertion proves nothing).
    for out in outs:
        assert "validation_error" not in out and "write_disabled" not in out, out
    assert _leaked(caplog) == []


class _SDrive(_S):
    graph_application_credential: str = "managed_identity"
    attachment_drive_id: str = "drive-1"
    attachment_drive_root: str = f"Root {MARKER}"


@pytest.mark.asyncio
async def test_no_drive_paths_or_names_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    """drive_path attachments: neither the path, the file name nor Graph's body reach logs or errors."""
    client = _client()
    client.create_message_draft = AsyncMock(return_value={"id": "draft-1"})
    client.add_attachment_small = AsyncMock(
        side_effect=lambda mid, **kw: {"id": "a1", "name": kw["name"], "size": 1, "contentType": kw["content_type"]}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "missing" in request.url.path:
            return httpx.Response(404, json={"error": {"message": f"{MARKER} not found"}})
        if request.url.path.endswith(":/content"):
            return httpx.Response(200, content=PDF)
        return httpx.Response(200, json={"name": f"{MARKER}.pdf", "size": len(PDF), "file": {}})

    caplog.set_level(logging.DEBUG)
    s = _SDrive()
    with (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=s),
        patch("outlook_mcp.storage.drive.get_settings", return_value=s),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("tok", 9)),
        patch(
            "outlook_mcp.storage.drive._http_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    ):
        ok = await email_writer.create_draft(
            ctx=None, subject="S", body_text="B", attachments=[{"drive_path": f"{MARKER}/{MARKER}.pdf"}]
        )
        missing = await email_writer.create_draft(
            ctx=None, subject="S", body_text="B", attachments=[{"drive_path": f"{MARKER}/missing.pdf"}]
        )
    assert json.loads(ok)["ok"] is True
    assert json.loads(missing) == {"error": "validation_error", "message": "drive attachment not found"}
    assert _leaked(caplog) == []


@pytest.mark.asyncio
async def test_http_client_request_logs_never_carry_drive_paths(caplog: pytest.LogCaptureFixture) -> None:
    """httpx/httpcore log request URLs (drive paths) at INFO/DEBUG; the server's logging setup silences them."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(":/content"):
            return httpx.Response(200, content=PDF)
        return httpx.Response(200, json={"name": "f.pdf", "size": len(PDF), "file": {}})

    s = _SDrive()

    async def run() -> None:
        with (
            patch("outlook_mcp.storage.drive.get_settings", return_value=s),
            patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("tok", 9)),
            patch(
                "outlook_mcp.storage.drive._http_client",
                lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            ),
        ):
            from outlook_mcp.storage.drive import download_drive_file

            await download_drive_file(f"{MARKER}/f.pdf", max_bytes=len(PDF))

    def path_records() -> list[str]:
        return [r.getMessage() for r in caplog.records if MARKER in r.getMessage()]

    caplog.set_level(logging.DEBUG)
    noisy = [logging.getLogger(n) for n in ("httpx", "httpcore")]
    saved = [lg.level for lg in noisy]
    try:
        # Without the setup the libraries do log the URL (so the assertion below is meaningful).
        for lg in noisy:
            lg.setLevel(logging.NOTSET)
        await run()
        assert path_records(), "expected httpx to log request URLs when left at its default level"
        caplog.clear()

        server.build_mcp()
        assert all(lg.level == logging.WARNING for lg in noisy)
        await run()
        assert path_records() == []
    finally:
        for lg, level in zip(noisy, saved, strict=True):
            lg.setLevel(level)


def test_log_level_default_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    root, pkg = logging.getLogger(), logging.getLogger("outlook_mcp")
    before = (root.level, pkg.level)
    get_settings.cache_clear()
    try:
        server.build_mcp()
        assert (root.level, pkg.level) == before
    finally:
        get_settings.cache_clear()


def test_log_level_setting_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    root, pkg = logging.getLogger(), logging.getLogger("outlook_mcp")
    before = (root.level, pkg.level)
    monkeypatch.setenv("LOG_LEVEL", "warning")
    get_settings.cache_clear()
    try:
        server.build_mcp()
        assert root.level == logging.WARNING
        assert pkg.level == logging.WARNING
    finally:
        root.setLevel(before[0])
        pkg.setLevel(before[1])
        get_settings.cache_clear()


def test_log_level_invalid_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "chatty")
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        Settings()
