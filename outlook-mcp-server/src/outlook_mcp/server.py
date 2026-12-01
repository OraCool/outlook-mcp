"""Outlook MCP server entrypoint (stdio + streamable-http)."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ContentBlock
from starlette.requests import Request
from starlette.responses import JSONResponse

from outlook_mcp.config import get_settings, parse_tool_names
from outlook_mcp.instructions import build_instructions
from outlook_mcp.storage.drive import drive_enabled
from outlook_mcp.tools import (
    email_classifier,
    email_drafter,
    email_extractor,
    email_reader,
    email_summarizer,
    email_writer,
    mailbox_settings,
)

logger = logging.getLogger(__name__)


def build_mcp(_extra_tools: Callable[[Any], None] | None = None) -> MCPServer:
    s = get_settings()
    if s.log_level:
        # Opt-in only: the default (empty) leaves logging exactly as before.
        _level = getattr(logging, s.log_level)
        logging.getLogger().setLevel(_level)
        logging.getLogger("outlook_mcp").setLevel(_level)
    # httpx logs full request URLs at INFO; attachment storage URLs contain blob keys.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # pypdf warnings on malformed input can embed object data from attachments; keep them out of logs.
    _pypdf_log = logging.getLogger("pypdf")
    _pypdf_log.setLevel(logging.ERROR)
    _pypdf_log.propagate = False
    mcp = MCPServer(name="outlook-mcp")

    enabled = parse_tool_names(s.mcp_enabled_tools)
    disabled = parse_tool_names(s.mcp_disabled_tools)
    # name -> None when the package would register it, else the reason it cannot be registered.
    declared: dict[str, str | None] = {}
    registered: list[str] = []
    # Write tools stay registered by default and refuse at call time (existing behaviour);
    # selecting one explicitly while writes are off is a startup error instead.
    write_gated: set[str] = set()

    def tool(*, requires_writes: bool = False, condition: bool = True, reason: str = ""):
        """Register a tool through the MCP_ENABLED_TOOLS / MCP_DISABLED_TOOLS selection.

        ``requires_writes``: the tool refuses at call time unless ENABLE_WRITE_OPERATIONS. ``condition`` /
        ``reason``: a tool that exists only when a prerequisite setting is configured; ``reason``
        names the missing setting. Selection only removes tools, it never adds unavailable ones.
        """

        def decorator(fn):
            name = fn.__name__
            declared[name] = None if condition else (reason or "prerequisite not configured")
            if requires_writes:
                write_gated.add(name)
            selected = (not enabled or name in enabled) and name not in disabled
            if selected and condition:
                registered.append(name)
                return mcp.tool()(fn)
            return fn

        return decorator

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"status": "ok", "service": "outlook-mcp"})

    if s.graph_oauth_enabled and s.graph_oauth_client_id.strip():
        from outlook_mcp.auth.oauth_routes import register_oauth_routes

        register_oauth_routes(mcp)

    @tool()
    async def get_email(message_id: str, ctx: Context) -> str:
        """Fetch one message by Graph message id (includes full body and bodyPreview).

        Also returns ``is_draft`` and the ``cc_recipients`` / ``bcc_recipients`` lists (Bcc is visible
        only on drafts and sent items of this mailbox).
        """
        return await email_reader.get_email(message_id, ctx)

    @tool()
    async def get_thread(conversation_id: str, ctx: Context, top: int = 50) -> str:
        """Fetch messages sharing the same conversationId (thread).

        Omits the full message body by default; use ``get_email`` for body text.
        Each item includes ``bodyPreview`` and metadata.

        The thread includes the mailbox's own sent replies: before deciding a message is
        unanswered, check its thread here rather than relying on the inbox view alone.
        """
        return await email_reader.get_thread(conversation_id, ctx, top=top)

    @tool()
    async def search_emails(
        query: str,
        ctx: Context,
        top: int = 25,
        read_filter: str = "any",
        received_on: str | None = None,
        received_after: str | None = None,
        received_before: str | None = None,
        priority_filter: str = "any",
    ) -> str:
        """Search the mailbox using KQL (Keyword Query Language).

        Microsoft Graph applies the query via ``$search`` on the mailbox's messages with
        ``ConsistencyLevel: eventual`` (eventual consistency; very recent mail may be missing).

        Results omit the full message body by default; use ``get_email`` for body text.
        Each hit includes ``bodyPreview`` and metadata.

        ``read_filter``: ``any`` (default), ``read``, or ``unread``.

        Date filters (UTC, YYYY-MM-DD for KQL): ``received_on`` (single day), or
        ``received_after`` / ``received_before`` (range or open-ended). Do not combine
        ``received_on`` with ``received_after`` / ``received_before``. Prefer these parameters
        over KQL date terms such as ``received:2026-01-01..2026-01-31``.

        ``priority_filter``: ``any`` (default), ``high``, ``medium``, or ``low`` — Outlook
        message importance (Graph ``high`` / ``normal`` / ``low``), not classifier priority.

        Examples (combine with AND / OR where supported):
        - ``from:alice@contoso.com``
        - ``subject:invoice``
        - ``hasattachment:yes``
        - ``from:bob@contoso.com AND subject:payment``

        Full syntax and limitations:
        https://learn.microsoft.com/en-us/graph/search-query-parameter
        """
        return await email_reader.search_emails(
            query,
            ctx,
            top=top,
            read_filter=read_filter,
            received_on=received_on,
            received_after=received_after,
            received_before=received_before,
            priority_filter=priority_filter,
        )

    @tool()
    async def list_inbox(
        ctx: Context,
        top: int = 25,
        skip: int = 0,
        unread_only: bool = False,
        received_on: str | None = None,
        received_after: str | None = None,
        received_before: str | None = None,
        folder_id: str | None = None,
        folder_name: str | None = None,
        priority_filter: str = "any",
        sort_by_priority: bool = False,
    ) -> str:
        """List messages in a mail folder (default: Inbox).

        Omits the full message body by default; use ``get_email`` for body text.
        Each item includes ``bodyPreview`` and metadata.
        When ``unread_only`` is true, only messages with ``isRead`` false are returned.

        ``folder_id``: Graph folder id from ``list_folders``, or a well-known name (e.g.
        ``inbox``, ``sentitems``, ``drafts``, ``archive``). Omit for Inbox.

        ``folder_name``: resolve folder by display name (case-insensitive). Do not set
        together with ``folder_id``. If no match or multiple matches, returns an error.

        ``received_on`` (YYYY-MM-DD): that UTC calendar day only.
        ``received_after`` / ``received_before``: ISO date or datetime; lower bound
        inclusive, upper bound exclusive. Do not set ``received_on`` together with
        ``received_after`` / ``received_before``.

        ``priority_filter``: ``any``, ``high``, ``medium``, or ``low`` (Outlook importance).
        ``sort_by_priority``: when true, order by importance then newest first.

        The inbox view does not show replies already sent from this mailbox: before deciding
        a message is unanswered, check its thread (``get_thread``) or ``sentitems``.
        """
        return await email_reader.list_inbox(
            ctx,
            top=top,
            skip=skip,
            unread_only=unread_only,
            received_on=received_on,
            received_after=received_after,
            received_before=received_before,
            folder_id=folder_id,
            folder_name=folder_name,
            priority_filter=priority_filter,
            sort_by_priority=sort_by_priority,
        )

    @tool()
    async def get_attachments(message_id: str, ctx: Context) -> str:
        """List attachment metadata for a message (id, name, contentType, size — never file bytes).

        Use ``get_attachment_content`` with an ``id`` from this list to download a specific
        attachment's bytes.
        """
        return await email_reader.get_attachments(message_id, ctx)

    @tool()
    async def get_attachment_content(
        message_id: str, attachment_id: str, ctx: Context, as_resource: bool = False
    ) -> list[ContentBlock]:
        """Download one attachment's bytes and return them as native multimodal content.

        By default, images are returned as an ``ImageContent`` block the model can see
        directly; every other file type (PDF, Office docs, etc.) is returned as an
        ``EmbeddedResource`` blob. Set ``as_resource=True`` to always get an ``EmbeddedResource``
        instead (base64 text, ``mimeType`` deliberately generic even for images — MCP clients
        render an image/* mimeType inline and truncate the response before the base64 reaches
        the model as usable text). A leading text block carries the filename/size/real
        content-type either way. Attachments larger than ``MAX_MULTIMODAL_ATTACHMENT_BYTES``
        (default 8MB) return a metadata-only error instead of the blob — check size with
        ``get_attachments`` first for large files.

        To actually save an attachment to local disk, prefer ``save_attachment_to_path`` over
        ``as_resource=True`` — it writes the file directly server-side with no base64 round-trip
        through the tool response at all, so it isn't subject to context/token limits either.
        """
        return await email_reader.get_attachment_content(message_id, attachment_id, ctx, as_resource=as_resource)

    @tool()
    async def get_attachment_text(message_id: str, attachment_id: str, ctx: Context, max_chars: int = 200000) -> str:
        """Read the text of a PDF or plain-text attachment (TXT, CSV, XML, JSON, ...) without saving it.

        PDF: ``{"ok": true, "format": "pdf", "pages": n, "text": "...", "truncated": bool}``.
        Text (UTF-8, or UTF-16 with BOM): ``{"ok": true, "format": "text", "text": "...",
        "truncated": bool}`` — returned verbatim, XML is not parsed. Otherwise
        ``{"ok": false, "error": "unsupported_format" | "too_large" | "unreadable"}``. Detection uses
        the file's bytes, not its name. Size is capped by ATTACHMENT_TEXT_MAX_BYTES.
        """
        return await email_reader.get_attachment_text(message_id, attachment_id, ctx, max_chars=max_chars)

    @tool(requires_writes=True)
    async def save_attachment_to_path(message_id: str, attachment_id: str, path: str, ctx: Context) -> str:
        """Download one attachment and write it directly to local disk (no base64 round-trip).

        ``path`` is either the exact target file path, or an existing directory — in which case
        the attachment's own filename is used. Missing parent directories are created
        automatically. Requires ENABLE_WRITE_OPERATIONS=true (this tool writes to the local
        filesystem the server process runs on, not to Outlook).
        """
        return await email_reader.save_attachment_to_path(message_id, attachment_id, path, ctx)

    @tool(
        requires_writes=True,
        condition=bool(s.attachment_storage == "azure_blob" and s.attachment_blob_container_url.strip()),
        reason="ATTACHMENT_STORAGE=azure_blob and ATTACHMENT_BLOB_CONTAINER_URL are not set",
    )
    async def save_attachment_to_storage(message_id: str, attachment_id: str, key: str, ctx: Context) -> str:
        """Download one attachment and write it to the configured private Azure Blob container.

        ``key`` is the blob name, e.g. ``Folder/2026/file.pdf`` (``/`` separates folders; no
        leading slash, ``..`` or backslashes; may be limited to ATTACHMENT_ALLOWED_PREFIXES).
        An existing blob with the same key is overwritten. Returns ``{"ok", "queued", "key",
        "bytes"}`` without file contents; a separate system moves the blob onward. Requires
        ENABLE_WRITE_OPERATIONS=true.
        """
        return await email_reader.save_attachment_to_storage(message_id, attachment_id, key, ctx)

    @tool(
        requires_writes=True,
        condition=bool(s.enable_write_operations and drive_enabled(s)),
        reason=(
            "ATTACHMENT_DRIVE_ID (with GRAPH_APPLICATION_CREDENTIAL=managed_identity, "
            "GRAPH_TRUST_REQUEST_HEADERS=false) and ENABLE_WRITE_OPERATIONS=true are required"
        ),
    )
    async def save_attachment_to_drive(message_id: str, attachment_id: str, path: str, ctx: Context) -> str:
        """Save one file attachment into the configured document library (create-only).

        ``path`` is the full file path inside the library, file name included, e.g.
        ``Folder/2026/file.pdf`` (relative to the library root; no leading ``/``, ``..`` or
        segment ending in ``.``). An existing file is never replaced (``already_exists``).
        Inline, item and reference attachments are refused. Returns ``{"saved", "name", "size",
        "web_url"}``. Requires ENABLE_WRITE_OPERATIONS=true.
        """
        return await email_reader.save_attachment_to_drive(message_id, attachment_id, path, ctx)

    @tool()
    async def list_master_categories(ctx: Context, top: int = 500) -> str:
        """List Outlook master categories (display name and color) for the signed-in user.

        Not the same as message ``categories`` tags or the AR email classifier taxonomy.
        Requires delegated ``MailboxSettings.Read`` (add to app registration / token scopes).
        ``top`` is Graph ``$top`` (default 500).

        https://learn.microsoft.com/en-us/graph/api/outlookuser-list-mastercategories
        """
        return await email_reader.list_master_categories(ctx, top=top)

    @tool()
    async def categorize_email(message_id: str, ctx: Context) -> str:
        """Classify email via MCP sampling (falls back to raw email if sampling unavailable)."""
        return await email_classifier.categorize_email(message_id, ctx)

    @tool(requires_writes=True)
    async def apply_llm_category_to_email(message_id: str, ctx: Context) -> str:
        """Classify via MCP sampling, then set Outlook message categories to that label.

        Requires ENABLE_WRITE_OPERATIONS=true and delegated Mail.ReadWrite. Replaces existing
        categories on the message with the single AR taxonomy label from the classifier (same
        taxonomy as categorize_email).
        """
        return await email_classifier.apply_llm_category_to_email(message_id, ctx)

    @tool(requires_writes=True)
    async def set_message_categories(
        ctx: Context,
        message_id: str,
        categories: list[str],
    ) -> str:
        """Set Outlook category tags on a message (replaces existing categories).

        Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite. Use ``apply_llm_category_to_email``
        to set the category from LLM classification in one step.
        """
        return await email_writer.set_message_categories(ctx, message_id, categories)

    @tool()
    async def extract_email_data(message_id: str, ctx: Context) -> str:
        """Extract structured fields via MCP sampling (falls back if sampling unavailable)."""
        return await email_extractor.extract_email_data(message_id, ctx)

    @tool()
    async def summarize_email(message_id: str, ctx: Context) -> str:
        """Summarize a single email: 1-2 sentence summary with key entity extraction.

        Uses MCP sampling to produce a concise summary capturing intent and key financial
        context. Falls back to raw email JSON if sampling unavailable.
        """
        return await email_summarizer.summarize_email(message_id, ctx)

    @tool()
    async def summarize_thread(conversation_id: str, ctx: Context, top: int = 50) -> str:
        """Summarize an entire email thread: progression, key facts, commitments, and state.

        Fetches all messages sharing the conversationId and produces a thread summary via
        MCP sampling. Useful for long threads where individual email context is insufficient.
        """
        return await email_summarizer.summarize_thread(conversation_id, ctx, top=top)

    @tool()
    async def draft_reply(
        message_id: str,
        ctx: Context,
        classification_context: str | None = None,
    ) -> str:
        """Generate an AI-powered draft reply for an email via MCP sampling.

        Produces professional AR reply text based on the email content and optional
        classification context. Does NOT create an Outlook draft — use ``create_draft``
        to persist the generated text. Requires MCP sampling support on the client.
        """
        return await email_drafter.draft_reply(message_id, ctx, classification_context=classification_context)

    @tool(requires_writes=True)
    async def send_email(
        ctx: Context,
        subject: str,
        body_text: str,
        to_addresses: list[str],
        content_type: str = "Text",
        save_to_sent_items: bool = True,
        attachments: list[dict] | None = None,
        signature: str | None = None,
        layout: str | None = None,
    ) -> str:
        """Send email (requires ENABLE_WRITE_OPERATIONS=true and Mail.Send).

        Layout and signature: ``layout`` is ``"corporate"`` or ``"raw"`` (omitted = the server default, see
        ``list_signatures``). ``corporate``: Text bodies are converted to HTML (each line break kept, links
        made clickable); the body is wrapped in the house font; the mailbox's default signature is appended.
        Graph never adds the Outlook client's own signature, so do not paste one yourself. ``signature``:
        omitted = the mailbox default, ``"none"`` = no signature, or an id from ``list_signatures`` (an
        unknown id is refused and nothing is created). A body that already contains a signature (an element
        with ``data-mcp-signature`` or a configured marker such as the logo URL) is not signed again.
        ``raw``: the body is sent exactly as given, with no wrapper and no signature. The response reports
        the ``layout`` and ``signature`` used.

        Optional ``attachments``: list of ``{"filename": str | None, "content_type": str | None,
        "content_base64": str | None, "file_path": str | None, "drive_path": str | None, "is_inline": bool}``
        — exactly one of ``content_base64``/``file_path``/``drive_path`` per entry. Prefer ``file_path`` (the server reads
        the file itself from local disk) over ``content_base64`` for anything but tiny files:
        transcribing a large file's base64 content as a literal argument value is slow and
        error-prone for the calling model. ``filename`` defaults to the path's basename when
        ``file_path`` is used. Files over Graph's small-attachment limit (3MB) automatically go
        through a draft-then-send fallback (see tool docstring); the response includes
        ``used_draft_path: true`` when that happens.
        ``{"drive_path": "<folder/file.pdf>"}`` (instead of the other two) attaches a file from the
        configured document library: the path is relative to the library root, the server fetches the
        file itself, and ``filename`` defaults to the last path segment.
        """
        return await email_writer.send_email(
            ctx,
            subject=subject,
            body_text=body_text,
            to_addresses=to_addresses,
            content_type=content_type,
            save_to_sent_items=save_to_sent_items,
            attachments=attachments,
            signature=signature,
            layout=layout,
        )

    @tool(requires_writes=True)
    async def send_draft_email(ctx: Context, draft_id: str) -> str:
        """Send an existing draft by Graph message id (requires ENABLE_WRITE_OPERATIONS=true and Mail.Send)."""
        return await email_writer.send_draft_email(ctx, draft_id=draft_id)

    @tool(requires_writes=True)
    async def create_draft(
        ctx: Context,
        subject: str,
        body_text: str,
        to_addresses: list[str] | None = None,
        content_type: str = "Text",
        attachments: list[dict] | None = None,
        cc_addresses: list[str] | None = None,
        bcc_addresses: list[str] | None = None,
        compact: bool = True,
        signature: str | None = None,
        layout: str | None = None,
    ) -> str:
        """Create a draft message (requires ENABLE_WRITE_OPERATIONS=true). Nothing is sent.

        Layout and signature: ``layout`` is ``"corporate"`` or ``"raw"`` (omitted = the server default, see
        ``list_signatures``). ``corporate``: Text bodies are converted to HTML (each line break kept, links
        made clickable); the body is wrapped in the house font; the mailbox's default signature is appended.
        Graph never adds the Outlook client's own signature, so do not paste one yourself. ``signature``:
        omitted = the mailbox default, ``"none"`` = no signature, or an id from ``list_signatures`` (an
        unknown id is refused and nothing is created). A body that already contains a signature (an element
        with ``data-mcp-signature`` or a configured marker such as the logo URL) is not signed again.
        ``raw``: the body is sent exactly as given, with no wrapper and no signature. The response reports
        the ``layout`` and ``signature`` used.

        Optional ``cc_addresses`` / ``bcc_addresses`` (lists of plain addresses; trimmed, validated,
        de-duplicated per list; at most 500 recipients in total across to + cc + bcc). For group
        reminders put all participants in ``bcc_addresses`` so they don't see each other; a draft with
        only BCC recipients is allowed (leave ``to_addresses`` empty or use your own mailbox). The
        validation errors never echo addresses.

        ``compact`` (default true) returns only ``{ok, id, webLink, isDraft, to_count, cc_count,
        bcc_count}`` (``webLink`` when Graph returned it) — counts only, no recipients, subject or
        body. ``compact=false`` returns the Graph message as ``message`` (recipients and body
        included) plus the counts. ``to_count`` is the raw length of ``to_addresses`` (not validated
        or de-duplicated). Graph error messages on failure paths may echo request details.

        Optional ``attachments``: list of ``{"filename": str | None, "content_type": str | None,
        "content_base64": str | None, "file_path": str | None, "drive_path": str | None, "is_inline": bool}``
        — exactly one of ``content_base64``/``file_path``/``drive_path`` per entry; prefer ``file_path`` for anything
        but tiny files (see ``send_email`` for why). ``{"drive_path": "<folder/file.pdf>"}`` attaches a
        file from the configured document library (path relative to the library root; the server fetches
        it, no upload needed; ``filename`` defaults to the last segment). Response includes an
        ``attachments`` list (id/name/size/contentType) for what was attached (in both modes).
        """
        return await email_writer.create_draft(
            ctx,
            subject=subject,
            body_text=body_text,
            to_addresses=to_addresses,
            content_type=content_type,
            attachments=attachments,
            cc_addresses=cc_addresses,
            bcc_addresses=bcc_addresses,
            compact=compact,
            signature=signature,
            layout=layout,
        )

    @tool(requires_writes=True)
    async def delete_draft(ctx: Context, message_id: str) -> str:
        """Delete a draft by Graph message id (requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite).

        Drafts only: the message is fetched first and a non-draft is refused with ``not_a_draft``
        (nothing is deleted). Graph's DELETE does not purge; Exchange keeps the item recoverable
        (normally in Deleted Items, per the mailbox's retention policy). Returns
        ``{"ok": true, "deleted": true}``, or ``{"ok": false, "error": "not_found" | "not_a_draft"}``.
        """
        return await email_writer.delete_draft(ctx, message_id=message_id)

    @tool(requires_writes=True)
    async def mark_as_read(ctx: Context, message_id: str, is_read: bool = True) -> str:
        """Mark a message as read or unread (requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite)."""
        return await email_writer.mark_as_read(ctx, message_id, is_read=is_read)

    @tool(requires_writes=True)
    async def set_email_priority(ctx: Context, message_id: str, priority: str) -> str:
        """Set Outlook message importance: HIGH, MEDIUM, or LOW (case-insensitive; Graph high/normal/low).

        Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite. Distinct from classifier
        priority on ``categorize_email``.
        """
        return await email_writer.set_email_priority(ctx, message_id, priority)

    @tool(requires_writes=True)
    async def set_message_flag(
        ctx: Context,
        message_id: str,
        status: str,
        due_date: str | None = None,
        start_date: str | None = None,
        time_zone: str = "UTC",
    ) -> str:
        """Set the Outlook follow-up flag and optional reminder on a message.

        ``status``: ``FLAGGED``, ``COMPLETE`` (Outlook "mark as complete"), or ``NOTFLAGGED``
        (clear the flag). ``COMPLETE`` keeps a record of finished follow-up; ``NOTFLAGGED``
        erases the flag — they are not interchangeable.

        Dates accept ``YYYY-MM-DD`` (widened to 17:00, so a due date is not instantly overdue)
        or ``YYYY-MM-DDTHH:MM:SS``. ``time_zone`` defaults to UTC — pass the user's zone to
        avoid a due date landing hours off. Graph requires a start date whenever a due date is
        given; it defaults to the due date.

        Outlook's follow-up reminder is driven by the flag's due date; Graph messages have no
        separate reminder field (that belongs to calendar events).

        Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite.
        """
        return await email_writer.set_message_flag(
            ctx,
            message_id,
            status,
            due_date=due_date,
            start_date=start_date,
            time_zone=time_zone,
        )

    @tool(requires_writes=True)
    async def move_email(ctx: Context, message_id: str, destination_folder_id: str, compact: bool = True) -> str:
        """Move a message to a different mail folder (requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite).

        ``destination_folder_id`` accepts a folder id (from ``list_folders``), a well-known name
        (``archive``, ``deleteditems``, ``junkemail``, ...), a display name (unique, case-insensitive)
        or a path such as ``"Auto/DMARC"``.

        ``compact`` (default true) returns only ``{ok, new_id, parent_folder_id, subject}`` —
        moving changes the message id, so keep ``new_id``. ``compact=false`` returns the whole
        moved message including its body (tens of thousands of characters). For more than a
        couple of messages use ``move_emails``.
        """
        return await email_writer.move_email(ctx, message_id, destination_folder_id, compact=compact)

    @tool(requires_writes=True)
    async def move_emails(ctx: Context, message_ids: list[str], destination_folder_id: str) -> str:
        """Move many messages to one folder in a few Graph ``$batch`` calls (requires ENABLE_WRITE_OPERATIONS=true).

        Up to 1000 ids per call; sent 20 per batch with throttling-aware retries (429 /
        MailboxConcurrency honour ``Retry-After``). ``destination_folder_id`` accepts the same forms
        as ``move_email`` (id, well-known name, display name, ``"Parent/Child"`` path).

        Returns ``{"ok", "destination_folder_id", "summary": {total, succeeded, failed},
        "results": [{old_id, new_id, status, error}]}`` — never message bodies. ``ok`` is false
        if any message failed; retry just the failed ``old_id`` values.
        """
        return await email_writer.move_emails(ctx, message_ids, destination_folder_id)

    @tool(requires_writes=True)
    async def set_messages_categories(ctx: Context, items: list[dict[str, Any]]) -> str:
        """Set categories on many messages in Graph ``$batch`` calls (requires ENABLE_WRITE_OPERATIONS=true).

        ``items``: ``[{"message_id": "...", "categories": ["DMARC", "Auto"]}, ...]`` (up to 1000).
        Each item *replaces* that message's categories. Returns ``{"ok", "summary",
        "results": [{message_id, status, error}]}``.
        """
        return await email_writer.set_messages_categories(ctx, items)

    @tool()
    async def list_message_rules(ctx: Context) -> str:
        """List Inbox rules: id, displayName, sequence, isEnabled, conditions, actions, exceptions.

        Requires delegated ``MailboxSettings.Read`` (or ``MailboxSettings.ReadWrite``).
        """
        return await mailbox_settings.list_message_rules(ctx)

    @tool(requires_writes=True)
    async def create_message_rule(
        ctx: Context,
        display_name: str,
        sequence: int,
        conditions: dict[str, Any],
        actions: dict[str, Any],
        exceptions: dict[str, Any] | None = None,
        is_enabled: bool = True,
    ) -> str:
        """Create an Inbox rule (Graph ``messageRule``). Requires ENABLE_WRITE_OPERATIONS=true and
        delegated ``MailboxSettings.ReadWrite`` (add it to GRAPH_OAUTH_SCOPES).

        ``sequence``: execution order, lower runs first (>= 1).

        ``conditions`` / ``exceptions`` — ``messageRulePredicates``. Common keys:
        ``senderContains``, ``subjectContains``, ``bodyContains``, ``bodyOrSubjectContains``,
        ``headerContains``, ``recipientContains`` (each a string or list of strings — all matched
        as substrings); ``fromAddresses`` / ``sentToAddresses`` (list of plain email strings is
        fine, converted to Graph recipients); booleans such as ``sentToMe``, ``sentOnlyToMe``,
        ``sentCcMe``, ``hasAttachments``, ``isAutomaticReply``; ``importance`` (``low``/``normal``/``high``).
        Unknown keys are rejected before calling Graph.

        ``actions`` — ``messageRuleActions``: ``moveToFolder`` / ``copyToFolder`` (folder id,
        well-known name, display name, or path like ``"Auto/DMARC"``), ``assignCategories``
        (list of master category names), ``markAsRead``, ``markImportance``, ``delete``,
        ``stopProcessingRules``, ``forwardTo`` / ``redirectTo`` (email strings).

        Example — DMARC reports into a folder, stop further rules::

            display_name="DMARC reports", sequence=1,
            conditions={"subjectContains": ["Report domain:"]},
            actions={"moveToFolder": "Auto/DMARC", "assignCategories": ["DMARC"],
                     "markAsRead": true, "stopProcessingRules": true}

        Graph validation errors come back as ``graph_code`` / ``graph_message``.
        """
        return await mailbox_settings.create_message_rule(
            ctx,
            display_name=display_name,
            sequence=sequence,
            conditions=conditions,
            actions=actions,
            exceptions=exceptions,
            is_enabled=is_enabled,
        )

    @tool(requires_writes=True)
    async def update_message_rule(
        ctx: Context,
        rule_id: str,
        display_name: str | None = None,
        sequence: int | None = None,
        conditions: dict[str, Any] | None = None,
        actions: dict[str, Any] | None = None,
        exceptions: dict[str, Any] | None = None,
        is_enabled: bool | None = None,
    ) -> str:
        """Update an Inbox rule (PATCH). Only the fields you pass change — e.g. ``is_enabled=false``
        to switch a rule off, or a new ``sequence``. Passing ``conditions`` / ``actions`` /
        ``exceptions`` replaces that whole object (same shapes as ``create_message_rule``).
        Requires ENABLE_WRITE_OPERATIONS=true and ``MailboxSettings.ReadWrite``.
        """
        return await mailbox_settings.update_message_rule(
            ctx,
            rule_id,
            display_name=display_name,
            sequence=sequence,
            conditions=conditions,
            actions=actions,
            exceptions=exceptions,
            is_enabled=is_enabled,
        )

    @tool(requires_writes=True)
    async def delete_message_rule(ctx: Context, rule_id: str) -> str:
        """Delete an Inbox rule by id (from ``list_message_rules``). Requires ENABLE_WRITE_OPERATIONS=true
        and ``MailboxSettings.ReadWrite``.
        """
        return await mailbox_settings.delete_message_rule(ctx, rule_id)

    @tool(requires_writes=True)
    async def create_master_category(ctx: Context, display_name: str, color: str = "preset0") -> str:
        """Create an Outlook master category. Requires ENABLE_WRITE_OPERATIONS=true and
        ``MailboxSettings.ReadWrite``.

        ``display_name`` must be unique and **cannot be renamed later through Graph** (only the
        color is mutable) — to rename, create a new category and delete the old one.

        ``color``: ``preset0``..``preset24``, ``none``, or the color name below (case-insensitive):

        | preset | color | preset | color |
        |---|---|---|---|
        | preset0 | Red | preset13 | DarkGray |
        | preset1 | Orange | preset14 | Black |
        | preset2 | Brown | preset15 | DarkRed |
        | preset3 | Yellow | preset16 | DarkOrange |
        | preset4 | Green | preset17 | DarkBrown |
        | preset5 | Teal | preset18 | DarkYellow |
        | preset6 | Olive | preset19 | DarkGreen |
        | preset7 | Blue | preset20 | DarkTeal |
        | preset8 | Purple | preset21 | DarkOlive |
        | preset9 | Cranberry | preset22 | DarkBlue |
        | preset10 | Steel | preset23 | DarkPurple |
        | preset11 | DarkSteel | preset24 | DarkCranberry |
        | preset12 | Gray | | |
        """
        return await mailbox_settings.create_master_category(ctx, display_name, color=color)

    @tool(requires_writes=True)
    async def delete_master_category(ctx: Context, category_id: str) -> str:
        """Delete an Outlook master category by id (from ``list_master_categories``). Messages keep the
        category name string; it just loses its color. Requires ENABLE_WRITE_OPERATIONS=true and
        ``MailboxSettings.ReadWrite``.
        """
        return await mailbox_settings.delete_master_category(ctx, category_id)

    @tool(requires_writes=True)
    async def create_mail_folder(
        ctx: Context,
        display_name: str,
        parent_folder_id: str | None = None,
        parent_folder_name: str | None = None,
    ) -> str:
        """Create a mail folder at the mailbox root, or a subfolder under a parent folder.

        Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite.

        Parent (for a subfolder): ``parent_folder_id`` (Graph id or well-known name), or
        ``parent_folder_name`` (display name, resolved like ``list_inbox`` ``folder_name``).
        Do not set both parent fields.
        """
        return await email_writer.create_mail_folder(
            ctx,
            display_name,
            parent_folder_id=parent_folder_id,
            parent_folder_name=parent_folder_name,
        )

    @tool(requires_writes=True)
    async def create_reply_draft(
        ctx: Context,
        message_id: str,
        comment: str | None = None,
        content_type: str = "Text",
        attachments: list[dict] | None = None,
        signature: str | None = None,
        layout: str | None = None,
    ) -> str:
        """Create a reply draft for a message (sender, RE: subject and quoted body pre-filled).

        Layout and signature: ``layout`` is ``"corporate"`` or ``"raw"`` (omitted = the server default, see
        ``list_signatures``). ``corporate``: Text bodies are converted to HTML (each line break kept, links
        made clickable); the body is wrapped in the house font; the mailbox's default signature is appended.
        Graph never adds the Outlook client's own signature, so do not paste one yourself. ``signature``:
        omitted = the mailbox default, ``"none"`` = no signature, or an id from ``list_signatures`` (an
        unknown id is refused and nothing is created). A body that already contains a signature (an element
        with ``data-mcp-signature`` or a configured marker such as the logo URL) is not signed again.
        ``raw``: the body is sent exactly as given, with no wrapper and no signature. The response reports
        the ``layout`` and ``signature`` used.
        In a reply, ``corporate`` puts the wrapped ``comment`` and the signature above the quoted original;
        the quote keeps its own formatting, and a plain-text original keeps its line breaks. A signature
        inside the quote (from an earlier message) does not count as "already signed".

        ``comment`` pre-fills the reply text. ``content_type``: ``Text`` (default) or ``HTML``
        to send ``comment`` as markup, matching ``create_draft`` / ``send_email``. The quoted
        original is preserved in both cases. Optional ``attachments``: same shape as
        ``create_draft`` (including ``{"drive_path": "<folder/file.pdf>"}``, relative to the configured
        document library root).

        The reply is addressed to the original sender. If the original was sent from this
        mailbox (e.g. a follow-up to your own message), the reply would be addressed to the
        mailbox itself: use ``create_draft`` with explicit recipients instead. Nothing is sent.

        Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite.
        """
        return await email_writer.create_reply_draft(
            ctx,
            message_id,
            comment=comment,
            content_type=content_type,
            attachments=attachments,
            signature=signature,
            layout=layout,
        )

    @tool()
    async def list_signatures(ctx: Context) -> str:
        """List the signatures this mailbox may use for create_draft / create_reply_draft / send_email.

        Returns ``{configured, layout_default, default, signatures: [{id, language,
        is_default_for_this_mailbox, preview_text}]}``. ``preview_text`` is the signature as plain text.
        Pass an ``id`` as ``signature`` (with ``layout="corporate"``); ``"none"`` means no signature.
        Signatures set in the Outlook client are never added by Graph; only these are.
        """
        return await email_writer.list_signatures(ctx)

    @tool()
    async def list_folders(ctx: Context, top: int = 100) -> str:
        """List mail folders for the signed-in user (id, displayName, item counts).

        Use folder ``id`` values with ``list_inbox`` (``folder_id``) and ``move_email``,
        or as ``parent_folder_id`` / ``parent_folder_name`` for ``create_mail_folder``.
        """
        return await email_reader.list_folders(ctx, top=top)

    if _extra_tools is not None:
        # Test seam: lets tests declare extra (e.g. conditional) tools through the same ``tool`` decorator.
        _extra_tools(tool)

    unknown = sorted((enabled | disabled) - set(declared))
    if unknown:
        msg = f"Unknown tool name(s) in MCP_ENABLED_TOOLS / MCP_DISABLED_TOOLS: {', '.join(unknown)}"
        raise ValueError(msg)
    for name in sorted(enabled - disabled):
        if declared[name] is not None:
            msg = f"Tool {name!r} is enabled in MCP_ENABLED_TOOLS but cannot be registered: {declared[name]}"
            raise ValueError(msg)
    if not s.enable_write_operations:
        for name in sorted((enabled - disabled) & write_gated):
            msg = f"Tool {name!r} is enabled in MCP_ENABLED_TOOLS but ENABLE_WRITE_OPERATIONS is not true"
            raise ValueError(msg)
    # WARNING so it stays visible at LOG_LEVEL=WARNING (container default); names only.
    logger.warning("registered tools: %s", ", ".join(sorted(registered)))

    # MCPServer.instructions is a read-only view of the low-level server's plain attribute, which
    # ``initialize`` reads per request; the text depends on the final tool set, so set it here.
    # Guarded by tests/test_server_instructions.py::test_initialize_result_carries_instructions (private SDK attribute).
    instructions = build_instructions(registered, s.mcp_instructions_append, drive_attachments=drive_enabled(s))
    mcp._lowlevel_server.instructions = instructions  # noqa: SLF001

    return mcp


# Singleton used by console script and tests
mcp_app = build_mcp()


def main() -> None:
    s = get_settings()
    transport = s.mcp_transport.strip().lower().replace("_", "-")
    if transport in ("http", "streamablehttp"):
        transport = "streamable-http"
    if transport not in ("stdio", "streamable-http", "sse"):
        msg = f"Unknown MCP_TRANSPORT: {s.mcp_transport}"
        raise SystemExit(msg)
    if transport == "stdio":
        print(
            "outlook-mcp: stdio transport active — waiting for MCP JSON-RPC on stdin/stdout "
            "(spawn from Cursor, MCP Inspector, or another client; Ctrl+C exits).",
            file=sys.stderr,
        )
        mcp_app.run(transport="stdio")
    elif transport == "sse":
        # ``run_sse_async`` takes no ``stateless_http`` — SSE is inherently stateful.
        mcp_app.run(transport="sse", host=s.mcp_host, port=s.mcp_port)
    else:
        mcp_app.run(
            transport="streamable-http",
            host=s.mcp_host,
            port=s.mcp_port,
            stateless_http=s.mcp_stateless_http,
        )


if __name__ == "__main__":
    main()
