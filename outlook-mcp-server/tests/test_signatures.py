"""Signatures: manifest validation, loading (folder and drive), cache, and the draft tools end to end."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from outlook_mcp.storage import signatures as sigmod
from outlook_mcp.storage.signatures import SignaturesUnavailable, get_signature_set, parse_manifest
from outlook_mcp.tools._draft_layout import BODY_ATTR, SIGNATURE_ATTR
from outlook_mcp.tools.email_writer import create_draft, create_reply_draft, list_signatures, send_email

SALES = "sales@example.com"
OTHER = "other@example.com"
MANIFEST = {
    "signatures": [
        {"id": "sales-en", "file": "sales-en.htm", "language": "en", "mailboxes": [SALES]},
        {"id": "sales-de", "file": "sales-de.htm", "language": "de", "mailboxes": [SALES]},
        {"id": "team", "file": "team.htm", "language": "en"},
    ],
    "defaults": {SALES: "sales-en", "*": "team"},
}
HTM = '<html><head><meta charset="utf-8"></head><body style="margin:24px"><p>{name}</p>' \
      '<img src="https://cdn.example.com/logo.png"></body></html>'


@pytest.fixture(autouse=True)
def _fresh_cache():
    sigmod.reset_signature_cache()
    yield
    sigmod.reset_signature_cache()


def _write_dir(tmp: Path, manifest: dict | None = None) -> Path:
    (tmp / "signatures.json").write_text(json.dumps(manifest or MANIFEST), encoding="utf-8")
    for e in (manifest or MANIFEST)["signatures"]:
        (tmp / e["file"]).write_text(HTM.format(name=e["id"]), encoding="utf-8")
    return tmp


def _settings(**kw):
    base = dict(
        enable_write_operations=True,
        max_attachment_count=10,
        max_attachment_upload_bytes=10_000_000,
        draft_layout_default="corporate",
        draft_body_style="font-family:Arial;",
        signatures_dir="",
        signatures_drive_path="",
        signatures_manifest="signatures.json",
        signatures_cache_seconds=300,
        signature_markers="",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _client(mailbox: str | None = SALES) -> AsyncMock:
    c = AsyncMock()
    c.mailbox = mailbox
    c.create_message_draft = AsyncMock(return_value={"id": "d1", "isDraft": True})
    return c


async def _draft(settings, client, **kw):
    with (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=settings),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
    ):
        return json.loads(await create_draft(ctx=None, subject="S", body_text=kw.pop("body", "Hi\nthere"), **kw))


# --- manifest ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"signatures": []},
        {"signatures": [{"id": "none", "file": "a.htm"}]},
        {"signatures": [{"id": "Bad Id", "file": "a.htm"}]},
        {"signatures": [{"id": "a", "file": "../a.htm"}]},
        {"signatures": [{"id": "a", "file": "sub/a.htm"}]},
        {"signatures": [{"id": "a", "file": "a.htm"}, {"id": "a", "file": "b.htm"}]},
        {"signatures": [{"id": "a", "file": "a.htm"}], "defaults": {"x@example.com": "missing"}},
        {"signatures": [{"id": "a", "file": "a.htm", "mailboxes": [SALES]}], "defaults": {OTHER: "a"}},
    ],
)
def test_manifest_rejects_invalid(bad: dict) -> None:
    with pytest.raises(ValueError):
        parse_manifest(json.dumps(bad).encode())


def test_manifest_rejects_non_json() -> None:
    with pytest.raises(ValueError):
        parse_manifest(b"{not json")


# --- loading and cache --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_not_configured_returns_none() -> None:
    assert await get_signature_set(_settings()) is None


@pytest.mark.asyncio
async def test_dir_source_extracts_body_and_resolves_defaults(tmp_path: Path) -> None:
    sset = await get_signature_set(_settings(signatures_dir=str(_write_dir(tmp_path))))
    assert sset.default_for(SALES).id == "sales-en"
    assert sset.default_for(OTHER).id == "team"
    assert {s.id for s in sset.allowed(OTHER)} == {"team"}
    html = sset.signatures["sales-en"].html
    assert html.startswith("<p>sales-en</p>") and "margin:24px" not in html and "<body" not in html


@pytest.mark.asyncio
async def test_drive_source_reads_through_download(tmp_path: Path) -> None:
    files = {"Mail/Sigs/signatures.json": json.dumps(MANIFEST).encode()}
    for e in MANIFEST["signatures"]:
        files[f"Mail/Sigs/{e['file']}"] = HTM.format(name=e["id"]).encode()

    async def fake_download(rel: str, *, max_bytes: int):
        return rel.rsplit("/", 1)[-1], files[rel]

    s = _settings(signatures_drive_path="Mail/Sigs")
    with (
        patch("outlook_mcp.storage.signatures.drive_enabled", return_value=True),
        patch("outlook_mcp.storage.signatures.download_drive_file", side_effect=fake_download),
    ):
        sset = await get_signature_set(s)
    assert set(sset.signatures) == {"sales-en", "sales-de", "team"}


@pytest.mark.asyncio
async def test_failed_first_load_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(SignaturesUnavailable):
        await get_signature_set(_settings(signatures_dir=str(tmp_path)))  # empty folder


@pytest.mark.asyncio
async def test_failed_reload_keeps_last_good_set(tmp_path: Path) -> None:
    s = _settings(signatures_dir=str(_write_dir(tmp_path)), signatures_cache_seconds=0)
    first = await get_signature_set(s)
    (tmp_path / "signatures.json").write_text("{broken", encoding="utf-8")
    assert await get_signature_set(s) is first


@pytest.mark.asyncio
async def test_cache_is_reused_within_ttl(tmp_path: Path) -> None:
    s = _settings(signatures_dir=str(_write_dir(tmp_path)))
    first = await get_signature_set(s)
    (tmp_path / "signatures.json").unlink()
    assert await get_signature_set(s) is first


# --- create_draft --------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_draft_default_signature_for_mailbox(tmp_path: Path) -> None:
    client = _client()
    out = await _draft(_settings(signatures_dir=str(_write_dir(tmp_path))), client)
    body = client.create_message_draft.call_args[0][0]["body"]
    assert body["contentType"] == "HTML"
    assert f'<div {BODY_ATTR}="1" style="font-family:Arial;">Hi<br>there</div>' in body["content"]
    assert f'{SIGNATURE_ATTR}="sales-en"' in body["content"]
    assert out["layout"] == "corporate" and out["signature"] == "sales-en"


@pytest.mark.asyncio
async def test_create_draft_explicit_signature_and_none(tmp_path: Path) -> None:
    s = _settings(signatures_dir=str(_write_dir(tmp_path)))
    client = _client()
    out = await _draft(s, client, signature="sales-de")
    assert out["signature"] == "sales-de"
    assert f'{SIGNATURE_ATTR}="sales-de"' in client.create_message_draft.call_args[0][0]["body"]["content"]
    client = _client()
    out = await _draft(s, client, signature="none")
    assert out["signature"] is None
    assert SIGNATURE_ATTR not in client.create_message_draft.call_args[0][0]["body"]["content"]


@pytest.mark.asyncio
async def test_create_draft_unknown_or_foreign_signature_is_refused(tmp_path: Path) -> None:
    s = _settings(signatures_dir=str(_write_dir(tmp_path)))
    for sig, mailbox in (("nope", SALES), ("sales-en", OTHER)):
        client = _client(mailbox)
        out = await _draft(s, client, signature=sig)
        assert out["error"] == "validation_error" and out["field"] == "signature"
        assert "none" in out["message"]
        client.create_message_draft.assert_not_called()


@pytest.mark.asyncio
async def test_create_draft_does_not_sign_twice(tmp_path: Path) -> None:
    s = _settings(signatures_dir=str(_write_dir(tmp_path)), signature_markers="cdn.example.com/logo.png")
    client = _client()
    out = await _draft(s, client, body='<p>Hi</p><img src="https://cdn.example.com/logo.png">', content_type="HTML")
    assert SIGNATURE_ATTR not in client.create_message_draft.call_args[0][0]["body"]["content"]
    assert out["ok"] is True


@pytest.mark.asyncio
async def test_create_draft_signatures_unavailable_creates_nothing(tmp_path: Path) -> None:
    client = _client()
    out = await _draft(_settings(signatures_dir=str(tmp_path)), client)
    assert out["error"] == "signature_unavailable"
    client.create_message_draft.assert_not_called()
    # signature="none" still works while signatures are down
    out = await _draft(_settings(signatures_dir=str(tmp_path)), client, signature="none")
    assert out["ok"] is True


@pytest.mark.asyncio
async def test_create_draft_raw_unchanged_and_rejects_signature(tmp_path: Path) -> None:
    s = _settings(signatures_dir=str(_write_dir(tmp_path)))
    client = _client()
    out = await _draft(s, client, layout="raw")
    assert client.create_message_draft.call_args[0][0]["body"] == {"contentType": "Text", "content": "Hi\nthere"}
    assert "layout" not in out
    out = await _draft(s, _client(), layout="raw", signature="sales-en")
    assert out["error"] == "validation_error" and out["field"] == "signature"
    out = await _draft(s, _client(), layout="fancy")
    assert out["field"] == "layout"


@pytest.mark.asyncio
async def test_default_layout_raw_keeps_old_behaviour() -> None:
    client = _client()
    out = await _draft(_settings(draft_layout_default="raw"), client)
    assert client.create_message_draft.call_args[0][0]["body"] == {"contentType": "Text", "content": "Hi\nthere"}
    assert "signature" not in out


@pytest.mark.asyncio
async def test_corporate_without_signatures_configured_wraps_only() -> None:
    client = _client()
    out = await _draft(_settings(), client)
    content = client.create_message_draft.call_args[0][0]["body"]["content"]
    assert BODY_ATTR in content and SIGNATURE_ATTR not in content
    assert out["signature"] is None
    out = await _draft(_settings(), _client(), signature="sales-en")
    assert out["error"] == "validation_error"


# --- create_reply_draft ------------------------------------------------------------------------------------

REPLY_HTML = '<html><head></head><body style="margin:0"><hr><div id="divRplyFwdMsg">From: x</div><div>orig</div></body></html>'


def _reply_client(content: str, content_type: str = "html") -> AsyncMock:
    c = _client()
    c.create_reply = AsyncMock(return_value={"id": "r1", "body": {"contentType": content_type, "content": content}})
    c.update_message = AsyncMock(side_effect=lambda mid, payload: {"id": mid, "body": payload["body"]})
    c.delete_message = AsyncMock()
    return c


async def _reply(settings, client, **kw):
    with (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=settings),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
    ):
        return json.loads(await create_reply_draft(ctx=None, message_id="orig", **kw))


@pytest.mark.asyncio
async def test_reply_puts_text_and_signature_above_quote(tmp_path: Path) -> None:
    client = _reply_client(REPLY_HTML)
    out = await _reply(_settings(signatures_dir=str(_write_dir(tmp_path))), client, comment="Line 1\nLine 2")
    client.create_reply.assert_awaited_once_with("orig")  # no comment: Graph would flatten it
    sent = client.update_message.call_args[0][1]["body"]
    assert sent["contentType"] == "HTML"
    c = sent["content"]
    assert c.index("Line 1<br>Line 2") < c.index(SIGNATURE_ATTR) < c.index("<hr>") < c.index("divRplyFwdMsg")
    assert out["ok"] is True and out["signature"] == "sales-en"


@pytest.mark.asyncio
async def test_reply_to_plain_text_original_keeps_breaks() -> None:
    client = _reply_client("From: x\r\nLine A\r\nLine B", "text")
    await _reply(_settings(), client, comment="Ok", signature="none")
    c = client.update_message.call_args[0][1]["body"]["content"]
    assert "From: x<br>Line A<br>Line B" in c and c.index("Ok") < c.index("Line A")


@pytest.mark.asyncio
async def test_reply_patch_failure_removes_the_new_draft() -> None:
    client = _reply_client(REPLY_HTML)
    req = httpx.Request("PATCH", "https://graph.example/x")
    client.update_message = AsyncMock(side_effect=httpx.HTTPStatusError("x", request=req, response=httpx.Response(500, request=req)))
    out = await _reply(_settings(), client, comment="Hi", signature="none")
    assert out["error"] == "http_error"
    client.delete_message.assert_awaited_once_with("r1")


@pytest.mark.asyncio
async def test_reply_raw_keeps_old_call() -> None:
    client = _reply_client(REPLY_HTML)
    out = await _reply(_settings(draft_layout_default="raw"), client, comment="Hi")
    client.create_reply.assert_awaited_once_with("orig", comment="Hi", content_type="Text")
    client.update_message.assert_not_called()
    assert "layout" not in out


# --- send_email and list_signatures ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_email_gets_the_same_layout(tmp_path: Path) -> None:
    client = _client()
    client.send_mail = AsyncMock()
    with (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=_settings(signatures_dir=str(_write_dir(tmp_path)))),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
    ):
        out = json.loads(await send_email(ctx=None, subject="S", body_text="Hi", to_addresses=["a@example.com"]))
    body = client.send_mail.call_args[0][0]["message"]["body"]
    assert body["contentType"] == "HTML" and SIGNATURE_ATTR in body["content"]
    assert out["signature"] == "sales-en"


@pytest.mark.asyncio
async def test_list_signatures_for_mailbox(tmp_path: Path) -> None:
    with (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=_settings(signatures_dir=str(_write_dir(tmp_path)))),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=_client(OTHER)),
    ):
        out = json.loads(await list_signatures(ctx=None))
    assert out["configured"] is True and out["default"] == "team" and out["layout_default"] == "corporate"
    assert out["signatures"] == [
        {"id": "team", "language": "en", "is_default_for_this_mailbox": True, "preview_text": "team"}
    ]


@pytest.mark.asyncio
async def test_list_signatures_not_configured() -> None:
    with (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=_settings(draft_layout_default="raw")),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=_client()),
    ):
        out = json.loads(await list_signatures(ctx=None))
    assert out == {"configured": False, "layout_default": "raw", "default": None, "signatures": []}
