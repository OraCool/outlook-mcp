"""Staged files: user delegation SAS links, file_id attachments, fetch/save tools."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from outlook_mcp import server
from outlook_mcp.config import Settings, get_settings
from outlook_mcp.storage.azure_blob import (
    get_user_delegation_key,
    list_blobs,
    user_delegation_sas,
)
from outlook_mcp.tools import staging

STAGING = "https://acct.blob.core.windows.net/mail-in"
TARGET = "https://acct.blob.core.windows.net/mail-out"
FETCH = "https://fetch.example.net/run"
FID = "0123456789abcdef0123456789abcdef"

KEY = {
    "oid": "11111111-2222-3333-4444-555555555555",
    "tid": "66666666-7777-8888-9999-000000000000",
    "start": "2026-01-01T00:00:00Z",
    "expiry": "2026-01-01T02:00:00Z",
    "service": "b",
    "version": "2023-11-03",
    "value": base64.b64encode(b"k" * 32).decode(),
}


def _q(query: str) -> dict[str, list[str]]:
    return parse_qs(query, keep_blank_values=True)


# Reference values produced by azure-storage-blob 12.31.1 (BlobSharedAccessSignature.generate_blob
# with the same user delegation key, start, expiry and protocol="https").
@pytest.mark.parametrize(
    ("blob", "perm", "start", "expiry", "sig"),
    [
        (
            f"{FID}/Договор 1.pdf",
            "cw",
            datetime(2026, 1, 1, 0, 55, tzinfo=UTC),
            datetime(2026, 1, 1, 1, 15, tzinfo=UTC),
            "wVuvbaCcpYEaxYeQqQ0tx4l9TpBpK3TW25ehwrtX2Bk=",
        ),
        (
            "fedcba9876543210fedcba9876543210/«Шаблон» v2.docx",
            "r",
            datetime(2026, 3, 1, 10, 0, tzinfo=UTC),
            datetime(2026, 3, 1, 10, 15, tzinfo=UTC),
            "WiEMDL3p6KQBZhn4aIhwD1CfExWNgBNP5JVxmXNh/3g=",
        ),
    ],
)
def test_sas_matches_azure_sdk(
    blob: str, perm: str, start: datetime, expiry: datetime, sig: str
) -> None:
    q = _q(
        user_delegation_sas(
            STAGING, blob, KEY, permissions=perm, start=start, expiry=expiry
        )
    )
    assert q["sig"] == [sig]
    assert q["sp"] == [perm]
    assert q["sr"] == ["b"]
    assert q["spr"] == ["https"]
    assert q["skoid"] == [KEY["oid"]]
    assert "value" not in q and KEY["value"] not in json.dumps(q)


def test_user_delegation_key_parsed_with_bom() -> None:
    xml = (
        '﻿<?xml version="1.0" encoding="utf-8"?><UserDelegationKey>'
        "<SignedOid>o</SignedOid><SignedTid>t</SignedTid><SignedStart>s</SignedStart>"
        "<SignedExpiry>e</SignedExpiry><SignedService>b</SignedService><SignedVersion>v</SignedVersion>"
        "<Value>dmFs</Value></UserDelegationKey>"
    )
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = req.content.decode()
        return httpx.Response(200, content=xml.encode("utf-8"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        key = get_user_delegation_key(
            STAGING,
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, 1, tzinfo=UTC),
            "tok",
            http,
        )
    assert key == {
        "oid": "o",
        "tid": "t",
        "start": "s",
        "expiry": "e",
        "service": "b",
        "version": "v",
        "value": "dmFs",
    }
    assert seen["url"].startswith("https://acct.blob.core.windows.net/?")
    assert "comp=userdelegationkey" in seen["url"]
    assert seen["auth"] == "Bearer tok"
    assert "<Start>2026-01-01T00:00:00Z</Start>" in seen["body"]


def test_user_delegation_key_incomplete_raises() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, content=b"<UserDelegationKey/>")
        )
    ) as http:
        with pytest.raises(ValueError):
            get_user_delegation_key(
                STAGING, datetime.now(UTC), datetime.now(UTC), "t", http
            )


def test_list_blobs_parses_names_and_sizes() -> None:
    xml = (
        "<EnumerationResults><Blobs><Blob><Name>a/x.pdf</Name><Properties><Content-Length>12</Content-Length>"
        "</Properties></Blob></Blobs></EnumerationResults>"
    )
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["params"] = dict(req.url.params)
        return httpx.Response(200, content=xml.encode())

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert list_blobs(STAGING, "a/", "t", http) == [("a/x.pdf", 12)]
    assert seen["params"]["prefix"] == "a/"
    assert seen["params"]["comp"] == "list"


# --- tools -------------------------------------------------------------------------------------


class _S(Settings):
    enable_write_operations: bool = True
    graph_trust_request_headers: bool = False
    attachment_storage: str = "azure_blob"
    attachment_blob_container_url: str = TARGET
    attachment_staging_container_url: str = STAGING
    attachment_allowed_prefixes: str = "Документы/"
    attachment_fetch_url: str = FETCH
    attachment_fetch_audience: str = "api://fetch"
    attachment_fetch_allowed_prefixes: str = "Документы/"
    azure_client_id: str = "mi-client"


_KEY_XML = (
    "<UserDelegationKey><SignedOid>o</SignedOid><SignedTid>t</SignedTid><SignedStart>2026-01-01T00:00:00Z</SignedStart>"
    "<SignedExpiry>2026-01-01T02:00:00Z</SignedExpiry><SignedService>b</SignedService>"
    "<SignedVersion>2023-11-03</SignedVersion><Value>"
    + base64.b64encode(b"k" * 32).decode()
    + "</Value></UserDelegationKey>"
)


class FakeStorage:
    """In-memory blob service + fetch endpoint behind one MockTransport."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}  # "<container>/<name>" -> bytes
        self.requests: list[httpx.Request] = []
        self.fetch_status = 200
        self.stored: dict[str, bytes] = {
            "Документы/2026/Группа/20260101-01 Иванова.pdf": b"%PDF-stored"
        }

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        url = str(req.url)
        if url.startswith(FETCH):
            body = json.loads(req.content)
            if self.fetch_status != 200:
                return httpx.Response(self.fetch_status)
            if body["key"] not in self.stored:
                return httpx.Response(404)
            self.blobs[f"mail-in/{body['target']}"] = self.stored[body["key"]]
            return httpx.Response(200)
        parts = urlsplit(url)
        path = unquote(parts.path).lstrip("/")
        if req.method == "POST" and "userdelegationkey" in parts.query:
            return httpx.Response(200, content=_KEY_XML.encode())
        if req.method == "GET" and "comp=list" in parts.query:
            prefix = req.url.params.get("prefix", "")
            items = "".join(
                f"<Blob><Name>{n.split('/', 1)[1]}</Name><Properties><Content-Length>{len(d)}</Content-Length></Properties></Blob>"
                for n, d in self.blobs.items()
                if n.startswith(f"{path}/{prefix}")
            )
            return httpx.Response(
                200,
                content=f"<EnumerationResults><Blobs>{items}</Blobs></EnumerationResults>".encode(),
            )
        if req.method == "GET":
            if path not in self.blobs:
                return httpx.Response(404)
            return httpx.Response(200, content=self.blobs[path])
        if req.method == "PUT":
            self.blobs[path] = req.content
            return httpx.Response(201)
        return httpx.Response(400)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def _env(fake: FakeStorage, settings: Settings | None = None, log=None):
    from contextlib import ExitStack

    stack = ExitStack()
    s = settings or _S()
    stack.enter_context(patch("outlook_mcp.tools.staging.get_settings", return_value=s))
    stack.enter_context(
        patch("outlook_mcp.tools.email_writer.get_settings", return_value=s)
    )
    stack.enter_context(
        patch(
            "outlook_mcp.tools.staging.get_managed_identity_token",
            return_value=("secret-token", 9),
        )
    )
    stack.enter_context(
        patch("outlook_mcp.tools.staging._storage_http_client", side_effect=fake.client)
    )
    stack.enter_context(
        patch("outlook_mcp.tools.staging._fetch_http_client", side_effect=fake.client)
    )
    if log is not None:
        stack.enter_context(patch("outlook_mcp.tools.staging.tool_log_info", log))
        stack.enter_context(patch("outlook_mcp.tools.staging.tool_log_warning", log))
    return stack


async def test_upload_link_shape() -> None:
    fake = FakeStorage()
    with _env(fake):
        out = json.loads(await staging.create_upload_link("Договор 1.pdf", AsyncMock()))
    assert out["ok"] is True
    assert len(out["file_id"]) == 32
    url = urlsplit(out["upload_url"])
    assert url.hostname == "acct.blob.core.windows.net"
    assert unquote(url.path) == f"/mail-in/{out['file_id']}/Договор 1.pdf"
    q = _q(url.query)
    assert q["sp"] == ["c"] and q["sr"] == [
        "b"
    ]  # create only: an uploaded file cannot be overwritten
    assert out["headers"] == {"x-ms-blob-type": "BlockBlob"}
    assert out["upload_url"] in out["command"]
    assert "secret-token" not in json.dumps(out)


async def test_upload_link_refusals() -> None:
    fake = FakeStorage()
    with _env(fake, _S(enable_write_operations=False)):
        assert (
            json.loads(await staging.create_upload_link("a.pdf", AsyncMock()))["error"]
            == "write_disabled"
        )
    with _env(fake, _S(graph_trust_request_headers=True)):
        assert (
            json.loads(await staging.create_upload_link("a.pdf", AsyncMock()))["error"]
            == "configuration_error"
        )
    with _env(fake):
        for bad in ("a/b.pdf", "", "x.", "..", "a\\b.pdf"):
            assert (
                json.loads(await staging.create_upload_link(bad, AsyncMock()))["error"]
                == "invalid_filename"
            )
    assert fake.requests == []


async def test_download_link_not_found_and_ok() -> None:
    fake = FakeStorage()
    with _env(fake):
        assert (
            json.loads(await staging.create_download_link(FID, AsyncMock()))["error"]
            == "file_not_found"
        )
        assert (
            json.loads(await staging.create_download_link("nothex", AsyncMock()))[
                "error"
            ]
            == "invalid_file_id"
        )
        fake.blobs[f"mail-in/{FID}/Шаблон.docx"] = b"PK\x03\x04"
        out = json.loads(await staging.create_download_link(FID, AsyncMock()))
    assert out["filename"] == "Шаблон.docx" and out["bytes"] == 4
    assert _q(urlsplit(out["download_url"]).query)["sp"] == ["r"]


async def test_fetch_from_storage_roundtrip() -> None:
    fake = FakeStorage()
    key = "Документы/2026/Группа/20260101-01 Иванова.pdf"
    with _env(fake):
        out = json.loads(await staging.fetch_from_storage(key, AsyncMock()))
    assert (
        out["ok"] is True
        and out["filename"] == "20260101-01 Иванова.pdf"
        and out["bytes"] == 11
    )
    post = next(r for r in fake.requests if str(r.url).startswith(FETCH))
    assert json.loads(post.content) == {
        "key": key,
        "target": f"{out['file_id']}/20260101-01 Иванова.pdf",
    }
    assert post.headers["Authorization"] == "Bearer secret-token"
    assert _q(urlsplit(out["download_url"]).query)["sp"] == ["r"]


async def test_fetch_from_storage_errors() -> None:
    fake = FakeStorage()
    with _env(fake):
        assert (
            json.loads(
                await staging.fetch_from_storage("Документы/none.pdf", AsyncMock())
            )["error"]
            == "not_found"
        )
        assert (
            json.loads(await staging.fetch_from_storage("Other/x.pdf", AsyncMock()))[
                "reason"
            ]
            == "prefix_not_allowed"
        )
        fake.fetch_status = 502
        assert (
            json.loads(
                await staging.fetch_from_storage("Документы/x.pdf", AsyncMock())
            )["error"]
            == "fetch_error"
        )
    with _env(fake, _S(attachment_fetch_url="http://insecure.example/run")):
        assert (
            json.loads(
                await staging.fetch_from_storage("Документы/x.pdf", AsyncMock())
            )["error"]
            == "configuration_error"
        )


async def test_save_file_to_storage_copies_to_target() -> None:
    fake = FakeStorage()
    fake.blobs[f"mail-in/{FID}/x.pdf"] = b"%PDF-new"
    with _env(fake):
        out = json.loads(
            await staging.save_file_to_storage(
                FID, "Документы/2026/x v2.pdf", AsyncMock()
            )
        )
        assert out == {
            "ok": True,
            "queued": True,
            "key": "Документы/2026/x v2.pdf",
            "bytes": 8,
        }
        assert fake.blobs["mail-out/Документы/2026/x v2.pdf"] == b"%PDF-new"
        bad = json.loads(
            await staging.save_file_to_storage(FID, "Other/x.pdf", AsyncMock())
        )
        assert bad["reason"] == "prefix_not_allowed"
    with _env(fake, _S(enable_write_operations=False)):
        assert (
            json.loads(
                await staging.save_file_to_storage(FID, "Документы/x.pdf", AsyncMock())
            )["error"]
            == "write_disabled"
        )


async def test_create_draft_attaches_file_id() -> None:
    from outlook_mcp.tools import email_writer

    fake = FakeStorage()
    fake.blobs[f"mail-in/{FID}/20260101-01 Иванова.pdf"] = b"%PDF-contract"
    client = AsyncMock()
    client.create_message_draft = AsyncMock(return_value={"id": "d1", "isDraft": True})
    attach = AsyncMock(return_value=[{"id": "a1", "name": "20260101-01 Иванова.pdf"}])
    with (
        _env(fake),
        patch("outlook_mcp.tools.email_writer.make_graph_client", return_value=client),
        patch("outlook_mcp.tools.email_writer.attach_files_to_message", attach),
    ):
        out = json.loads(
            await email_writer.create_draft(
                AsyncMock(),
                subject="s",
                body_text="b",
                to_addresses=["a@b.cd"],
                attachments=[{"file_id": FID}],
            )
        )
    assert out["ok"] is True and out["attachments"][0]["id"] == "a1"
    (passed,) = attach.call_args.args[2]
    assert passed.filename == "20260101-01 Иванова.pdf"
    assert base64.b64decode(passed.content_base64) == b"%PDF-contract"


async def test_create_draft_file_id_errors_before_graph() -> None:
    from outlook_mcp.tools import email_writer

    fake = FakeStorage()
    fake.blobs[f"mail-in/{FID}/big.pdf"] = b"x" * 20
    make = AsyncMock()
    with (
        _env(fake, _S(max_attachment_upload_bytes=10)),
        patch("outlook_mcp.tools.email_writer.make_graph_client", make),
    ):
        big = json.loads(
            await email_writer.create_draft(
                AsyncMock(), subject="s", body_text="b", attachments=[{"file_id": FID}]
            )
        )
        missing = json.loads(
            await email_writer.create_draft(
                AsyncMock(),
                subject="s",
                body_text="b",
                attachments=[{"file_id": "f" * 32}],
            )
        )
        both = json.loads(
            await email_writer.create_draft(
                AsyncMock(),
                subject="s",
                body_text="b",
                attachments=[{"file_id": FID, "content_base64": "eA=="}],
            )
        )
    assert big["error"] == "file_too_large"
    assert missing["error"] == "file_not_found"
    assert both["error"] == "validation_error"
    make.assert_not_called()


async def test_nothing_sensitive_logged() -> None:
    fake = FakeStorage()
    fake.blobs[f"mail-in/{FID}/Секретное имя.pdf"] = b"%PDF"
    lines: list[str] = []

    async def capture(_ctx, msg, *a, **k):
        lines.append(msg)

    with _env(fake, log=capture):
        await staging.create_upload_link("Секретное имя.pdf", AsyncMock())
        await staging.create_download_link(FID, AsyncMock())
        await staging.fetch_from_storage(
            "Документы/2026/Группа/20260101-01 Иванова.pdf", AsyncMock()
        )
        await staging.save_file_to_storage(
            FID, "Документы/Секретное имя.pdf", AsyncMock()
        )
    joined = "\n".join(lines)
    assert lines
    for needle in ("Секретное", "Иванова", "sig=", "secret-token", FID):
        assert needle not in joined


def _names(monkeypatch: pytest.MonkeyPatch, **env: str) -> set[str]:
    for key in (
        "ATTACHMENT_STAGING_CONTAINER_URL",
        "ATTACHMENT_FETCH_URL",
        "ATTACHMENT_FETCH_AUDIENCE",
        "ATTACHMENT_FETCH_ALLOWED_PREFIXES",
        "GRAPH_TRUST_REQUEST_HEADERS",
        "ATTACHMENT_STORAGE",
        "ATTACHMENT_BLOB_CONTAINER_URL",
        "MCP_ENABLED_TOOLS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ENABLE_WRITE_OPERATIONS", "true")
    monkeypatch.setenv("GRAPH_TRUST_REQUEST_HEADERS", "false")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        return {t.name for t in asyncio.run(server.build_mcp().list_tools())}
    finally:
        get_settings.cache_clear()


STAGING_TOOLS = {
    "create_upload_link",
    "create_download_link",
    "fetch_from_storage",
    "save_file_to_storage",
}


def test_staging_tools_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not (_names(monkeypatch) & STAGING_TOOLS)
    assert _names(
        monkeypatch, ATTACHMENT_STAGING_CONTAINER_URL=STAGING
    ) & STAGING_TOOLS == {
        "create_upload_link",
        "create_download_link",
    }
    full = _names(
        monkeypatch,
        ATTACHMENT_STAGING_CONTAINER_URL=STAGING,
        ATTACHMENT_FETCH_URL=FETCH,
        ATTACHMENT_FETCH_AUDIENCE="api://fetch",
        ATTACHMENT_FETCH_ALLOWED_PREFIXES="Документы/",
        ATTACHMENT_STORAGE="azure_blob",
        ATTACHMENT_BLOB_CONTAINER_URL=TARGET,
    )
    assert full & STAGING_TOOLS == STAGING_TOOLS


def test_staging_tools_hidden_when_request_headers_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = _names(
        monkeypatch,
        ATTACHMENT_STAGING_CONTAINER_URL=STAGING,
        GRAPH_TRUST_REQUEST_HEADERS="true",
    )
    assert not (names & STAGING_TOOLS)


@pytest.mark.parametrize(
    "audience",
    [
        "https://storage.azure.com/",
        "https://graph.microsoft.com",
        "https://management.core.windows.net/",
        "https://x.vault.azure.net",
        "https://acct.blob.core.windows.net/",
    ],
)
async def test_fetch_refuses_powerful_audiences(audience: str) -> None:
    fake = FakeStorage()
    with _env(fake, _S(attachment_fetch_audience=audience)):
        out = json.loads(
            await staging.fetch_from_storage("Документы/x.pdf", AsyncMock())
        )
    assert out["error"] == "configuration_error"
    assert fake.requests == []


async def test_fetch_uses_its_own_prefixes() -> None:
    fake = FakeStorage()
    with _env(fake, _S(attachment_fetch_allowed_prefixes="Шаблоны/")):
        out = json.loads(
            await staging.fetch_from_storage(
                "Документы/2026/Группа/20260101-01 Иванова.pdf", AsyncMock()
            )
        )
    assert out["reason"] == "prefix_not_allowed"
    with _env(fake, _S(attachment_fetch_allowed_prefixes="")):
        out = json.loads(
            await staging.fetch_from_storage("Документы/x.pdf", AsyncMock())
        )
    assert out["error"] == "configuration_error"


async def test_fetch_success_without_file_is_fetch_error() -> None:
    fake = FakeStorage()
    fake.handler_orig = fake.handler

    def lying(req: httpx.Request) -> httpx.Response:
        if str(req.url).startswith(FETCH):
            return httpx.Response(200)
        return fake.handler_orig(req)

    fake.handler = lying  # type: ignore[method-assign]
    with _env(fake):
        out = json.loads(
            await staging.fetch_from_storage(
                "Документы/2026/Группа/20260101-01 Иванова.pdf", AsyncMock()
            )
        )
    assert out["error"] == "fetch_error"


async def test_total_budget_across_file_ids() -> None:
    from outlook_mcp.tools import email_writer

    fake = FakeStorage()
    other = "f" * 32
    fake.blobs[f"mail-in/{FID}/a.pdf"] = b"x" * 6
    fake.blobs[f"mail-in/{other}/b.pdf"] = b"y" * 6
    make = AsyncMock()
    with (
        _env(fake, _S(max_attachment_total_bytes=10)),
        patch("outlook_mcp.tools.email_writer.make_graph_client", make),
    ):
        out = json.loads(
            await email_writer.create_draft(
                AsyncMock(),
                subject="s",
                body_text="b",
                attachments=[{"file_id": FID}, {"file_id": other}],
            )
        )
    assert out["error"] == "file_too_large" and out["max_total_bytes"] == 10
    reads = [
        r for r in fake.requests if r.method == "GET" and "comp=list" not in str(r.url)
    ]
    assert len(reads) == 1  # the second file is never downloaded
    assert reads[0].headers["x-ms-range"] == "bytes=0-10"
    make.assert_not_called()


async def test_ranged_read_enforces_cap_when_listing_lies() -> None:
    fake = FakeStorage()
    fake.blobs[f"mail-in/{FID}/a.pdf"] = b"z" * 50
    orig = fake.handler

    def small_listing(req: httpx.Request) -> httpx.Response:
        resp = orig(req)
        if "comp=list" in str(req.url):
            return httpx.Response(200, content=resp.content.replace(b">50<", b">5<"))
        if req.method == "GET" and "x-ms-range" in req.headers:
            end = int(req.headers["x-ms-range"].split("-")[1])
            return httpx.Response(206, content=resp.content[: end + 1])
        return resp

    fake.handler = small_listing  # type: ignore[method-assign]
    with _env(fake):
        with pytest.raises(staging.StagingError) as ei:
            staging.read_staged_file(FID, 10)
    assert ei.value.payload["error"] == "file_too_large"
