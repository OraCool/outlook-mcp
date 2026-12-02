"""Attachments fetched from a OneDrive/SharePoint drive (``drive_path``)."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from outlook_mcp.config import Settings
from outlook_mcp.storage import drive
from outlook_mcp.tools._attachments import parse_attachment_inputs
from outlook_mcp.tools.email_writer import create_draft, create_reply_draft

DRIVE = "drive-abc"
FILE_BYTES = b"%PDF-1.4 drive file"
REL = "Reports/2026/Отчёт — итог #2.pdf"


class _S(Settings):
    enable_write_operations: bool = True
    graph_trust_request_headers: bool = False
    graph_application_credential: str = "managed_identity"
    attachment_drive_id: str = DRIVE
    attachment_drive_root: str = "Shared Files/Out"


class _SNoDrive(_S):
    attachment_drive_id: str = ""


class _SSecret(_S):
    graph_application_credential: str = "client_secret"


def _graph(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[[], httpx.AsyncClient]:
    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ok_handler(seen: list[httpx.Request], data: bytes = FILE_BYTES, name: str = "Отчёт — итог #2.pdf"):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.raw_path.decode()
        if path.endswith(":/content"):
            return httpx.Response(302, headers={"Location": "https://dl.example.net/file?sig=x"})
        if request.url.host == "dl.example.net":
            return httpx.Response(200, content=data)
        return httpx.Response(200, json={"name": name, "size": len(data), "file": {"mimeType": "application/pdf"}})

    return handler


def _patches(settings: Settings, handler, client: AsyncMock | None = None):
    return (
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=settings),
        patch("outlook_mcp.storage.drive.get_settings", return_value=settings),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client or AsyncMock()),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("tok-123", 9_999_999_999)),
        patch("outlook_mcp.storage.drive._http_client", _graph(handler)),
    )


def _draft_client() -> AsyncMock:
    c = AsyncMock()
    c.create_message_draft = AsyncMock(return_value={"id": "draft-1"})
    c.create_reply = AsyncMock(return_value={"id": "draft-2"})
    c.add_attachment_small = AsyncMock(
        side_effect=lambda mid, **kw: {"id": "att-1", "name": kw["name"], "size": 1, "contentType": kw["content_type"]}
    )
    c.upload_large_attachment = AsyncMock(
        side_effect=lambda mid, **kw: {"id": "att-L", "name": kw["name"], "size": 1, "contentType": kw["content_type"]}
    )
    return c


@pytest.mark.asyncio
async def test_drive_path_attaches_bytes_with_last_segment_name() -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(_S(), _ok_handler(seen), client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": REL}])
        )
    assert out["ok"] is True, out
    client.add_attachment_small.assert_awaited_once_with(
        "draft-1",
        name="Отчёт — итог #2.pdf",
        content_type="application/pdf",
        content_b64=base64.b64encode(FILE_BYTES).decode(),
        is_inline=False,
    )
    meta, content, download = seen
    # root + relative path, each segment percent-encoded; drive id in the URL.
    assert meta.url.raw_path.decode() == (
        "/v1.0/drives/drive-abc/root:/Shared%20Files/Out/Reports/2026/"
        "%D0%9E%D1%82%D1%87%D1%91%D1%82%20%E2%80%94%20%D0%B8%D1%82%D0%BE%D0%B3%20%232.pdf:"
    )
    assert meta.headers["Authorization"] == "Bearer tok-123"
    assert content.headers["Authorization"] == "Bearer tok-123"
    # The pre-authenticated download URL never gets the bearer token.
    assert "Authorization" not in download.headers


@pytest.mark.asyncio
async def test_drive_path_explicit_filename_wins() -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(_S(), _ok_handler(seen), client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_draft(
                ctx=None, subject="S", body_text="B", attachments=[{"drive_path": REL, "filename": "x.pdf"}]
            )
        )
    assert out["ok"] is True
    assert client.add_attachment_small.await_args.kwargs["name"] == "x.pdf"


def test_drive_path_rules() -> None:
    for bad in ("../x", "/x", "a/../b", "a/./b", "a//b", "a/", "", "a/b.", " a", "a ", "a:b", 'a"b', "a\\b",
                "a|b", "a?b", "a*b", "a<b", "a>b", "a​b", "a\x07b", "a b", "x" * 256, "a/" * 200 + "a"):
        with pytest.raises(ValueError):
            drive.normalize_drive_path(bad)
    # NFC: decomposed й becomes composed.
    assert drive.normalize_drive_path("Новы\u0438\u0306/f.pdf") == "Новы\u0439/f.pdf" == "Новый/f.pdf"
    assert drive.normalize_drive_path("a b/«x» & y+z %.pdf") == "a b/«x» & y+z %.pdf"


@pytest.mark.asyncio
async def test_drive_path_rules_refused_by_tool_without_echo() -> None:
    seen: list[httpx.Request] = []
    p = _patches(_S(), _ok_handler(seen), _draft_client())
    for bad in ("../secret-name.pdf", "/abs-name.pdf"):
        with p[0], p[1], p[2], p[3], p[4]:
            out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": bad}]))
        assert out["error"] == "validation_error"
        assert "name" not in out["message"]
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [_SNoDrive(), _SSecret(), _S(graph_trust_request_headers=True)])
async def test_drive_not_configured_refused(settings: Settings) -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(settings, _ok_handler(seen), client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "a.pdf"}]))
    assert out == {"error": "validation_error", "message": "drive attachments are not configured"}
    assert seen == []
    client.create_message_draft.assert_not_awaited()


def test_exactly_one_source() -> None:
    for item in (
        {"drive_path": "a.pdf", "content_base64": "aGk=", "filename": "a"},
        {"drive_path": "a.pdf", "file_path": "/tmp/a.pdf"},
        {"filename": "a"},
    ):
        with pytest.raises(ValueError) as ei:
            parse_attachment_inputs([item])
        assert "a.pdf" not in str(ei.value) and "aGk=" not in str(ei.value)
    (a,) = parse_attachment_inputs([{"drive_path": "x/y/Счёт.pdf"}])
    assert a.filename == "Счёт.pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "drive attachment not found"), (403, "drive attachment could not be read (HTTP 403)")],
)
async def test_drive_404_is_validation_error_without_path_in_message(status: int, message: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": "itemNotFound", "message": "Reports/secret.pdf gone"}})

    client = _draft_client()
    p = _patches(_S(), handler, client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "Reports/secret.pdf"}])
        )
    assert out == {"error": "validation_error", "message": message}
    client.create_message_draft.assert_not_awaited()


@pytest.mark.asyncio
async def test_drive_folder_and_too_large_refused() -> None:
    def folder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"name": "f", "size": 0, "folder": {"childCount": 1}})

    def big(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path.decode().endswith(":"):
            return httpx.Response(200, json={"name": "f", "size": 10, "file": {}})
        raise AssertionError("content must not be fetched when metadata size exceeds the limit")

    for handler, msg in ((folder, "drive attachment is a folder"), (big, "drive attachment too large")):
        s = _S(max_attachment_upload_bytes=5)
        p = _patches(s, handler, _draft_client())
        with p[0], p[1], p[2], p[3], p[4]:
            out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "f"}]))
        assert out == {"error": "validation_error", "message": msg}


@pytest.mark.asyncio
async def test_download_stream_cap_when_size_understated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path.decode().endswith(":"):
            return httpx.Response(200, json={"name": "f", "size": 1, "file": {}})
        return httpx.Response(200, content=b"x" * 100)

    s = _S()
    with (
        patch("outlook_mcp.storage.drive.get_settings", return_value=s),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("t", 9)),
        patch("outlook_mcp.storage.drive._http_client", _graph(handler)),
        pytest.raises(drive.DriveError) as ei,
    ):
        await drive.download_drive_file("f", max_bytes=10)
    assert str(ei.value) == "drive attachment too large"


@pytest.mark.asyncio
async def test_large_drive_file_uses_upload_session() -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(_S(), _ok_handler(seen), client)
    with p[0], p[1], p[2], p[3], p[4], patch("outlook_mcp.tools._attachments.SMALL_ATTACHMENT_THRESHOLD_BYTES", 1):
        out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": REL}]))
    assert out["ok"] is True
    assert client.upload_large_attachment.await_args.kwargs["content_bytes"] == FILE_BYTES


@pytest.mark.asyncio
async def test_create_reply_draft_accepts_drive_path() -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(_S(), _ok_handler(seen), client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_reply_draft(ctx=None, message_id="orig", attachments=[{"drive_path": "a/b/Счёт 1.pdf"}])
        )
    assert out["ok"] is True
    assert out["attachments"][0]["name"] == "Счёт 1.pdf"
    client.add_attachment_small.assert_awaited_once()
    assert client.add_attachment_small.await_args.args == ("draft-2",)


@pytest.mark.asyncio
async def test_upload_create_only() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"name": "n.pdf", "size": 3, "webUrl": "https://example.sharepoint.com/n.pdf"})

    with (
        patch("outlook_mcp.storage.drive.get_settings", return_value=_S()),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("t", 9)),
        patch("outlook_mcp.storage.drive._http_client", _graph(handler)),
    ):
        res = await drive.upload_drive_file_create_only("a/n.pdf", b"abc")
    assert res == {"name": "n.pdf", "size": 3, "web_url": "https://example.sharepoint.com/n.pdf"}
    (req,) = seen
    assert req.method == "PUT"
    assert req.url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert req.url.raw_path.decode().startswith("/v1.0/drives/drive-abc/root:/Shared%20Files/Out/a/n.pdf:/content")


@pytest.mark.asyncio
async def test_upload_conflict_raises_file_exists() -> None:
    with (
        patch("outlook_mcp.storage.drive.get_settings", return_value=_S()),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("t", 9)),
        patch("outlook_mcp.storage.drive._http_client", _graph(lambda r: httpx.Response(409))),
        pytest.raises(FileExistsError),
    ):
        await drive.upload_drive_file_create_only("a/n.pdf", b"abc")


@pytest.mark.asyncio
async def test_upload_large_uses_session_with_fail() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.raw_path.decode().endswith("createUploadSession"):
            return httpx.Response(200, json={"uploadUrl": "https://up.example.net/s?x=1"})
        return httpx.Response(201, json={"name": "big", "size": 5, "webUrl": "https://w"})

    with (
        patch("outlook_mcp.storage.drive.get_settings", return_value=_S()),
        patch("outlook_mcp.storage.drive.get_managed_identity_token", return_value=("t", 9)),
        patch("outlook_mcp.storage.drive._http_client", _graph(handler)),
        patch("outlook_mcp.storage.drive.SIMPLE_UPLOAD_MAX", 2),
    ):
        res = await drive.upload_drive_file_create_only("big", b"12345")
    assert res["name"] == "big"
    session, put = seen
    assert json.loads(session.content) == {"item": {"@microsoft.graph.conflictBehavior": "fail"}}
    assert "Authorization" not in put.headers
    assert put.headers["Content-Range"] == "bytes 0-4/5"


def test_instructions_drive_line_only_when_configured() -> None:
    from outlook_mcp.instructions import build_instructions

    assert "drive_path" not in build_instructions({"create_draft"})
    assert "drive_path" in build_instructions({"create_draft"}, drive_attachments=True)
    assert "drive_path" not in build_instructions({"list_inbox"}, drive_attachments=True)
    assert drive.drive_enabled(_S()) is True
    assert drive.drive_enabled(_SNoDrive()) is False


def _sized_handler(seen: list[httpx.Request], sizes: dict[str, int]):
    """Metadata/content for files named in ``sizes`` (last segment -> byte size)."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        content = path.endswith(":/content")
        name = path.removesuffix(":/content").removesuffix(":").rsplit("/", 1)[-1]
        n = sizes[name]
        if content:
            return httpx.Response(200, content=b"x" * n)
        return httpx.Response(200, json={"name": name, "size": n, "file": {}})

    return handler


@pytest.mark.asyncio
async def test_total_budget_across_drive_files_second_download_not_started() -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(_S(max_attachment_upload_bytes=30), _sized_handler(seen, {"a.pdf": 20, "b.pdf": 20}), client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_draft(
                ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "a.pdf"}, {"drive_path": "b.pdf"}]
            )
        )
    assert out == {"error": "validation_error", "message": "drive attachment too large"}
    contents = [r.url.path for r in seen if r.url.path.endswith(":/content")]
    assert contents == ["/v1.0/drives/drive-abc/root:/Shared Files/Out/a.pdf:/content"]
    client.create_message_draft.assert_not_awaited()


@pytest.mark.asyncio
async def test_total_budget_exhausted_no_request_for_next_drive_file() -> None:
    seen: list[httpx.Request] = []
    p = _patches(_S(max_attachment_upload_bytes=20), _sized_handler(seen, {"a.pdf": 20, "b.pdf": 1}), _draft_client())
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_draft(
                ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "a.pdf"}, {"drive_path": "b.pdf"}]
            )
        )
    assert out == {"error": "validation_error", "message": "drive attachment too large"}
    assert not any("b.pdf" in r.url.path for r in seen)


@pytest.mark.asyncio
async def test_total_budget_counts_inline_and_local_files(tmp_path) -> None:
    f = tmp_path / "local.bin"
    f.write_bytes(b"y" * 10)
    seen: list[httpx.Request] = []
    p = _patches(_S(max_attachment_upload_bytes=25), _sized_handler(seen, {"a.pdf": 10}), _draft_client())
    atts = [
        {"filename": "i.txt", "content_base64": base64.b64encode(b"z" * 10).decode()},
        {"file_path": str(f)},
        {"drive_path": "a.pdf"},
    ]
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=atts))
    assert out == {"error": "validation_error", "message": "drive attachment too large"}
    assert not any(r.url.path.endswith(":/content") for r in seen)
    # Local entries alone over the budget: a total message without names, no drive request at all.
    seen.clear()
    p = _patches(_S(max_attachment_upload_bytes=15), _sized_handler(seen, {"a.pdf": 1}), _draft_client())
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=atts))
    assert out == {"error": "validation_error", "message": "Attachments together exceed the 15-byte limit."}
    assert seen == []


@pytest.mark.asyncio
async def test_empty_drive_file_refused_without_name() -> None:
    seen: list[httpx.Request] = []
    client = _draft_client()
    p = _patches(_S(), _sized_handler(seen, {"Секрет.pdf": 0}), client)
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(
            await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "Секрет.pdf"}])
        )
    assert out == {"error": "validation_error", "message": "drive attachment is empty"}
    client.create_message_draft.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_drive_root_means_not_configured(caplog: pytest.LogCaptureFixture) -> None:
    bad_root = "Root/../Other"
    s = _S(attachment_drive_root=bad_root)
    seen: list[httpx.Request] = []
    p = _patches(s, _ok_handler(seen), _draft_client())
    with p[0], p[1], p[2], p[3], p[4]:
        out = json.loads(await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "a.pdf"}]))
    assert out == {"error": "validation_error", "message": "drive attachments are not configured"}
    assert seen == []
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings and all(bad_root not in m and "Other" not in m for m in warnings)
    assert drive.drive_enabled(_S(attachment_drive_root="/Ok/Root/")) is True


@pytest.mark.asyncio
async def test_large_drive_file_real_upload_session_over_mock_transport() -> None:
    """A drive file > 3 MB goes through the REAL upload_large_attachment / upload_session_chunk."""
    from outlook_mcp.auth.graph_client import GraphMailClient

    big = bytes(range(256)) * (13 * 1024 + 7)  # ~3.25 MB, over the 3 MB inline threshold
    drive_seen: list[httpx.Request] = []
    graph_seen: list[tuple[str, str, bytes, dict]] = []

    def graph_handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        graph_seen.append((request.method, str(request.url), body, dict(request.headers)))
        if request.url.path.endswith("/messages"):
            return httpx.Response(201, json={"id": "draft-1"})
        if request.url.path.endswith("createUploadSession"):
            return httpx.Response(200, json={"uploadUrl": "https://outlook.example.net/upload/s1"})
        if request.url.host == "outlook.example.net":
            end = int(request.headers["Content-Range"].split(" ")[1].split("/")[0].split("-")[1])
            if end + 1 == len(big):
                return httpx.Response(201, json={"id": "att-big", "name": "big.pdf", "size": len(big)})
            return httpx.Response(202, json={})
        return httpx.Response(500)

    graph = GraphMailClient("tok")
    transport = httpx.MockTransport(graph_handler)
    p = _patches(_S(), _ok_handler(drive_seen, data=big, name="big.pdf"), graph)
    with (
        p[0], p[1], p[2], p[3], p[4],
        patch.object(
            GraphMailClient,
            "_client",
            lambda self: httpx.AsyncClient(base_url="https://graph.microsoft.com/v1.0", transport=transport),
        ),
        patch.object(GraphMailClient, "_raw_client", lambda self: httpx.AsyncClient(transport=transport)),
    ):
        out = json.loads(
            await create_draft(ctx=None, subject="S", body_text="B", attachments=[{"drive_path": "a/big.pdf"}])
        )
    assert out["ok"] is True, out
    assert out["attachments"][0]["id"] == "att-big"
    chunks = [(b, h) for m, u, b, h in graph_seen if "outlook.example.net" in u]
    assert len(chunks) >= 2
    assert b"".join(b for b, _ in chunks) == big
    assert all("authorization" not in h for _, h in chunks)
