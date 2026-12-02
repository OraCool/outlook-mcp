"""Optional write operations (feature-flagged via ENABLE_WRITE_OPERATIONS).

Many deployments send outbound mail from a dedicated service; keep writes disabled
unless this process should call Graph send/category APIs directly.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from outlook_mcp.auth.graph_client import MailFolderAmbiguousError, MailFolderNotFoundError
from outlook_mcp.auth.token_handler import GRAPH_AUTH_ERRORS
from outlook_mcp.config import get_settings
from outlook_mcp.storage.drive import NOT_CONFIGURED as DRIVE_NOT_CONFIGURED
from outlook_mcp.storage.drive import download_drive_file, drive_enabled, normalize_drive_path
from outlook_mcp.tools._attachments import (
    attach_files_to_message,
    build_inline_small_attachments_payload,
    has_large_attachment,
    parse_attachment_inputs,
    resolve_attachment_bytes,
    validate_attachment_limits,
)
from outlook_mcp.storage.signatures import NONE_ID, SignaturesUnavailable, get_signature_set
from outlook_mcp.tools._batch import THROTTLE_ONLY_STATUSES, BatchOutcome, outcome_error_message, run_graph_batch
from outlook_mcp.tools._common import make_graph_client, sanitize_client_error_message, tool_error_token
from outlook_mcp.tools._draft_layout import (
    DEFAULT_BODY_STYLE,
    Signature,
    compose_body,
    html_to_text,
    insert_above_quote,
    reply_block,
)
from outlook_mcp.tools._folders import FOLDER_RESOLUTION_ERRORS, folder_error_payload, resolve_folder_reference
from outlook_mcp.tools._notify import _preview, tool_log_info, tool_log_warning, tool_report_progress
from outlook_mcp.tools.mail_query_params import graph_flag_for_patch, graph_importance_for_patch

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context

_MAX_MESSAGE_CATEGORIES = 25
# Upper bound per batch tool call: 50 Graph $batch envelopes; keeps one call's runtime bounded.
_MAX_BATCH_ITEMS = 1000


def _validate_categories(categories: Any) -> str | None:
    """Return an error message when ``categories`` is not a valid Graph ``categories`` list."""
    if not isinstance(categories, list) or not categories:
        return "categories must be a non-empty list."
    if len(categories) > _MAX_MESSAGE_CATEGORIES:
        return f"At most {_MAX_MESSAGE_CATEGORIES} categories allowed per message."
    for c in categories:
        if not isinstance(c, str) or not c.strip():
            return "Each category must be a non-empty string."
    return None


async def set_message_categories(ctx: Context, message_id: str, categories: list[str]) -> str:
    """Set Outlook message category tags (delegated ``Mail.ReadWrite``). Replaces the entire ``categories`` list.

    Disabled unless ENABLE_WRITE_OPERATIONS=true.
    """
    s = get_settings()
    if not s.enable_write_operations:
        await tool_log_info(ctx, "set_message_categories: write_disabled (ENABLE_WRITE_OPERATIONS=false)")
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable set_message_categories (requires Mail.ReadWrite).",
            }
        )

    invalid = _validate_categories(categories)
    if invalid:
        return json.dumps({"error": "validation_error", "message": invalid})

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    trimmed = [c.strip() for c in categories]
    await tool_log_info(ctx, f"set_message_categories: start message_id={_preview(message_id)} count={len(trimmed)}")
    await tool_report_progress(ctx, 20, 100, message="set_message_categories: start")
    try:
        await tool_report_progress(ctx, 60, 100, message="set_message_categories: calling Graph")
        await client.update_message(message_id, {"categories": trimmed})
        await tool_report_progress(ctx, 100, 100, message="set_message_categories: complete")
        await tool_log_info(ctx, "set_message_categories: Graph PATCH ok")
        return json.dumps({"ok": True, "message_id": message_id, "categories": trimmed})
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"set_message_categories: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"set_message_categories: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


_LAYOUTS = ("raw", "corporate")


@dataclass(frozen=True)
class _Layout:
    mode: str  # "raw" | "corporate"
    signature: Signature | None = None
    style: str = DEFAULT_BODY_STYLE
    markers: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        """Response fields; empty for ``raw`` so raw responses stay exactly as before."""
        if self.mode == "raw":
            return {}
        return {"layout": self.mode, "signature": self.signature.id if self.signature else None}


def _setting_str(s: Any, name: str, default: str) -> str:
    v = getattr(s, name, default)
    return v if isinstance(v, str) else default


def _client_mailbox(client: Any) -> str | None:
    mb = getattr(client, "mailbox", None)
    return mb if isinstance(mb, str) and mb else None


async def _resolve_layout(s: Any, client: Any, layout: str | None, signature: str | None) -> tuple[_Layout, dict | None]:
    """Pick the layout and signature for this call. Returns ``(layout, None)`` or ``(_, error_payload)``."""
    default_mode = _setting_str(s, "draft_layout_default", "raw").strip().lower()
    mode = (layout if layout is not None else default_mode).strip().lower()
    if mode not in _LAYOUTS:
        if layout is not None:
            return _Layout("raw"), {"error": "validation_error", "field": "layout",
                                    "message": "layout must be 'corporate' or 'raw'."}
        mode = "raw"
    sig_arg = signature.strip().lower() if isinstance(signature, str) and signature.strip() else None
    if mode == "raw":
        if sig_arg not in (None, NONE_ID):
            return _Layout("raw"), {"error": "validation_error", "field": "signature",
                                    "message": "signature needs layout='corporate'."}
        return _Layout("raw"), None
    style = _setting_str(s, "draft_body_style", DEFAULT_BODY_STYLE) or DEFAULT_BODY_STYLE
    markers = tuple(m.strip() for m in _setting_str(s, "signature_markers", "").split(",") if m.strip())
    base = _Layout("corporate", None, style, markers)
    if sig_arg == NONE_ID:
        return base, None
    try:
        sigset = await get_signature_set(s)
    except SignaturesUnavailable:
        return base, {"error": "signature_unavailable",
                      "message": "Signatures could not be loaded; nothing was created. Retry in a minute, "
                                 "or pass signature='none' to create the draft without a signature."}
    mailbox = _client_mailbox(client)
    if sigset is None:
        if sig_arg is None:
            return base, None
        return base, {"error": "validation_error", "field": "signature",
                      "message": "No signatures are configured on this server; use signature='none' or omit it."}
    if sig_arg is None:
        return _Layout("corporate", sigset.default_for(mailbox), style, markers), None
    allowed = {x.id: x for x in sigset.allowed(mailbox)}
    if sig_arg not in allowed:
        ids = ", ".join(sorted(allowed) + [NONE_ID])
        return base, {"error": "validation_error", "field": "signature",
                      "message": f"Unknown signature for this mailbox. Allowed: {ids}."}
    return _Layout("corporate", allowed[sig_arg], style, markers), None


def _laid_out_body(lay: _Layout, body_text: str, content_type: str) -> dict[str, str]:
    if lay.mode == "raw":
        return {"contentType": content_type, "content": body_text}
    content = compose_body(body_text, content_type, style=lay.style, signature=lay.signature, markers=lay.markers)
    return {"contentType": "HTML", "content": content}


async def list_signatures(ctx: Context) -> str:
    """Signatures this mailbox may use, its default, and the default layout (read-only)."""
    s = get_settings()
    mode = _setting_str(s, "draft_layout_default", "raw").strip().lower()
    mode = mode if mode in _LAYOUTS else "raw"
    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))
    try:
        sigset = await get_signature_set(s)
    except SignaturesUnavailable:
        return json.dumps({"error": "signature_unavailable", "message": "Signatures could not be loaded; retry in a minute."})
    if sigset is None:
        return json.dumps({"configured": False, "layout_default": mode, "default": None, "signatures": []})
    mailbox = _client_mailbox(client)
    default = sigset.default_for(mailbox)
    items = [
        {
            "id": x.id,
            "language": x.language,
            "is_default_for_this_mailbox": default is not None and x.id == default.id,
            "preview_text": html_to_text(x.html),
        }
        for x in sigset.allowed(mailbox)
    ]
    return json.dumps(
        {"configured": True, "layout_default": mode, "default": default.id if default else None, "signatures": items},
        ensure_ascii=False,
        indent=2,
    )


async def _parse_and_validate_attachments(attachments: list[dict] | None, s: Any) -> tuple[list, dict | None]:
    """Validate a tool's ``attachments`` argument. Returns ``(parsed, None)`` or ``([], error_json)``.

    ``drive_path`` entries are fetched here (managed identity), so the rest of the pipeline sees bytes
    exactly like a decoded ``content_base64`` entry. Their error messages are fixed texts without the
    path, the file name or Graph's response body.
    """
    try:
        parsed = parse_attachment_inputs(attachments)
        if not parsed:
            return [], None
        if len(parsed) > s.max_attachment_count:
            raise ValueError(f"At most {s.max_attachment_count} attachments allowed per call, got {len(parsed)}.")
        from_drive = [a for a in parsed if a.drive_path]
        if from_drive:
            if not drive_enabled(s):
                raise ValueError(DRIVE_NOT_CONFIGURED)
            for a in from_drive:
                try:
                    normalize_drive_path(a.drive_path)
                except ValueError as e:
                    raise ValueError(f"drive_path is invalid: {e}") from None
        local = [a for a in parsed if not a.drive_path]
        for a in local:
            # Decode / read once; every later step reuses these bytes.
            a.set_content(resolve_attachment_bytes(a))
        if local:
            # Per-file rules (empty, too large, bad base64) before any drive download.
            validate_attachment_limits(local, max_count=s.max_attachment_count, max_bytes=s.max_attachment_upload_bytes)
        budget = s.max_attachment_upload_bytes
        total = sum(len(resolve_attachment_bytes(a)) for a in local)
        if total > budget:
            raise ValueError(f"Attachments together exceed the {budget}-byte limit.")
        for a in from_drive:
            # Each download is capped by what is left of the total budget.
            _name, data = await download_drive_file(a.drive_path, max_bytes=budget - total)
            a.set_content(data)
            total += len(data)
        return parsed, None
    except ValueError as e:
        return [], {"error": "validation_error", "message": str(e)}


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
    """Send an email from the signed-in user (delegated ``Mail.Send``). Disabled unless ENABLE_WRITE_OPERATIONS=true.

    Optional ``attachments``: list of ``{"filename": str, "content_base64": str,
    "content_type": str | None, "is_inline": bool}``. Files small enough for Graph's inline
    limit (<=3MB) are sent in the same ``sendMail`` call; if any attachment is larger, this
    tool transparently creates a draft, attaches via a chunked upload session, then sends the
    draft instead (``used_draft_path: true`` in the response) — Graph's ``sendMail`` endpoint
    has no message id to attach large files to before the message exists.
    """
    s = get_settings()
    if not s.enable_write_operations:
        await tool_log_info(ctx, "send_email: write_disabled (ENABLE_WRITE_OPERATIONS=false)")
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable send_email.",
            }
        )

    parsed_attachments, error = await _parse_and_validate_attachments(attachments, s)
    if error:
        return json.dumps(error)

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))
    lay, lay_error = await _resolve_layout(s, client, layout, signature)
    if lay_error:
        return json.dumps(lay_error)
    await tool_log_info(ctx, f"send_email: start recipients={len(to_addresses)}")
    await tool_report_progress(ctx, 20, 100, message="send_email: start")

    message: dict = {
        "subject": subject,
        "body": _laid_out_body(lay, body_text, content_type),
        "toRecipients": [{"emailAddress": {"address": a}} for a in to_addresses],
    }

    try:
        if parsed_attachments and has_large_attachment(parsed_attachments):
            await tool_report_progress(ctx, 40, 100, message="send_email: creating draft for large attachment(s)")
            draft = await client.create_message_draft(message)
            draft_id = draft["id"]
            try:
                await tool_report_progress(ctx, 70, 100, message="send_email: attaching files")
                await attach_files_to_message(client, draft_id, parsed_attachments)
            except httpx.HTTPStatusError as e:
                await tool_log_warning(ctx, f"send_email: attach http_error status={e.response.status_code}")
                return json.dumps(
                    {
                        "error": "http_error",
                        "status_code": e.response.status_code,
                        "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
                        "draft_id": draft_id,
                    }
                )
            except httpx.HTTPError as e:
                await tool_log_warning(ctx, f"send_email: attach network_error {type(e).__name__}")
                return json.dumps(
                    {
                        "error": "network_error",
                        "message": sanitize_client_error_message(str(e)),
                        "draft_id": draft_id,
                    }
                )
            await tool_report_progress(ctx, 90, 100, message="send_email: sending draft")
            await client.send_draft(draft_id)
            await tool_report_progress(ctx, 100, 100, message="send_email: complete")
            await tool_log_info(ctx, "send_email: sent via draft+attach (large attachment present)")
            return json.dumps(
                {
                    "ok": True,
                    "message": "Sent via draft+attach (large attachment present).",
                    "used_draft_path": True,
                    **lay.summary(),
                }
            )

        if parsed_attachments:
            message["attachments"] = build_inline_small_attachments_payload(parsed_attachments)
        payload = {"message": message, "saveToSentItems": save_to_sent_items}
        await tool_report_progress(ctx, 60, 100, message="send_email: calling Graph sendMail")
        await client.send_mail(payload)
        await tool_report_progress(ctx, 100, 100, message="send_email: complete")
        await tool_log_info(ctx, "send_email: Graph accepted message")
        return json.dumps({"ok": True, "message": "Message accepted by Graph sendMail.", **lay.summary()})
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"send_email: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"send_email: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


async def send_draft_email(ctx: Context, draft_id: str) -> str:
    """Send an existing draft email by Graph message id (delegated ``Mail.Send``)."""
    s = get_settings()
    if not s.enable_write_operations:
        await tool_log_info(ctx, "send_draft_email: write_disabled (ENABLE_WRITE_OPERATIONS=false)")
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable send_draft_email.",
            }
        )

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    await tool_log_info(ctx, f"send_draft_email: start draft_id={_preview(draft_id)}")
    await tool_report_progress(ctx, 20, 100, message="send_draft_email: start")
    try:
        await tool_report_progress(ctx, 60, 100, message="send_draft_email: calling Graph messages/{id}/send")
        await client.send_draft(draft_id)
        await tool_report_progress(ctx, 100, 100, message="send_draft_email: complete")
        await tool_log_info(ctx, "send_draft_email: Graph accepted draft send")
        return json.dumps({"ok": True, "draft_id": draft_id, "message": "Draft accepted by Graph send endpoint."})
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"send_draft_email: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"send_draft_email: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


_MAX_TOTAL_RECIPIENTS = 500  # Exchange limit: to + cc + bcc per message


_FORBIDDEN_ADDR_CHARS = frozenset('<>,;"()')


def _valid_email_address(addr: str) -> bool:
    """Structural check only: one "@", non-empty local part, dotted domain with no empty labels,
    no whitespace, control/format (zero-width, bidi) characters or any of <>,;"()."""
    if not addr or any(c.isspace() or c in _FORBIDDEN_ADDR_CHARS or unicodedata.category(c) in ("Cc", "Cf") for c in addr):
        return False
    if addr.count("@") != 1:
        return False
    local, domain = addr.split("@")
    labels = domain.split(".")
    return bool(local) and len(labels) >= 2 and all(labels)


def _clean_recipient_list(field: str, addresses: list[str] | None) -> tuple[list[str], dict | None]:
    """Trim, validate and de-duplicate (case-insensitive) one recipient list.

    Errors name the field and the count of bad entries only; addresses are never echoed.
    """
    if not addresses:
        return [], None
    cleaned = [a.strip() if isinstance(a, str) else "" for a in addresses]
    bad = sum(1 for a in cleaned if not _valid_email_address(a))
    if bad:
        return [], {"field": field, "invalid_count": bad}
    seen: set[str] = set()
    unique: list[str] = []
    for a in cleaned:
        if a.lower() not in seen:
            seen.add(a.lower())
            unique.append(a)
    return unique, None


def _recipients_payload(addresses: list[str]) -> list[dict]:
    return [{"emailAddress": {"address": a}} for a in addresses]


def compact_created_draft(created: dict[str, Any], counts: dict[str, int]) -> dict[str, Any]:
    """The few fields an agent needs after creating a draft — no recipients, subject or body."""
    result: dict[str, Any] = {"ok": True, "id": created.get("id")}
    if created.get("webLink"):
        result["webLink"] = created["webLink"]
    if "isDraft" in created:
        result["isDraft"] = created["isDraft"]
    result.update(counts)
    return result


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
    """Create a draft message in the signed-in user's Drafts folder.

    ``cc_addresses`` / ``bcc_addresses`` are optional (trimmed, validated, de-duplicated per list;
    to + cc + bcc <= 500). A draft with only BCC recipients is allowed. Validation errors never echo
    addresses. ``compact`` (default) returns only ``{ok, id, webLink, isDraft, to_count, cc_count,
    bcc_count}`` (``webLink`` when Graph returned it) — no recipients, subject or body.
    ``compact=False`` returns the Graph message as ``message`` (recipients and body included) plus the counts.
    ``to_count`` is the raw length of ``to_addresses`` (not validated or de-duplicated, unlike cc/bcc).
    Graph error messages on failure paths may echo request details.

    Optional ``attachments``: list of ``{"filename": str, "content_base64": str,
    "content_type": str | None, "is_inline": bool}``. Each file is attached after the draft is
    created, using Graph's small-file path (<=3MB) or a chunked upload session for larger files.
    The response includes an ``attachments`` list (id/name/size/contentType) for what was attached.
    """
    s = get_settings()
    if not s.enable_write_operations:
        await tool_log_info(ctx, "create_draft: write_disabled (ENABLE_WRITE_OPERATIONS=false)")
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable create_draft.",
            }
        )

    cc_list, cc_error = _clean_recipient_list("cc_addresses", cc_addresses)
    bcc_list, bcc_error = _clean_recipient_list("bcc_addresses", bcc_addresses)
    if cc_error or bcc_error:
        errors = [e for e in (cc_error, bcc_error) if e]
        await tool_log_warning(ctx, "create_draft: validation_error recipients")
        detail = ", ".join(f"{e['field']}: {e['invalid_count']} invalid" for e in errors)
        return json.dumps(
            {
                "error": "validation_error",
                "field": errors[0]["field"],
                "invalid_count": errors[0]["invalid_count"],
                "fields": {e["field"]: e["invalid_count"] for e in errors},
                "message": f"Invalid recipient address(es) ({detail}). Each must be like name@domain.tld, "
                "without whitespace, control/zero-width characters or any of <>,;\"().",
            }
        )
    total = len(to_addresses or []) + len(cc_list) + len(bcc_list)
    if total > _MAX_TOTAL_RECIPIENTS:
        await tool_log_warning(ctx, f"create_draft: validation_error too_many_recipients count={total}")
        return json.dumps(
            {
                "error": "validation_error",
                "field": "recipients",
                "message": f"Too many recipients: {total} (to + cc + bcc); Exchange allows at most {_MAX_TOTAL_RECIPIENTS}.",
            }
        )

    parsed_attachments, error = await _parse_and_validate_attachments(attachments, s)
    if error:
        return json.dumps(error)

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))
    lay, lay_error = await _resolve_layout(s, client, layout, signature)
    if lay_error:
        return json.dumps(lay_error)
    await tool_log_info(ctx, f"create_draft: start cc={len(cc_list)} bcc={len(bcc_list)}")
    await tool_report_progress(ctx, 20, 100, message="create_draft: start")
    msg: dict = {
        "subject": subject,
        "body": _laid_out_body(lay, body_text, content_type),
    }
    if to_addresses:
        msg["toRecipients"] = _recipients_payload(to_addresses)
    if cc_list:
        msg["ccRecipients"] = _recipients_payload(cc_list)
    if bcc_list:
        msg["bccRecipients"] = _recipients_payload(bcc_list)

    try:
        await tool_report_progress(ctx, 60, 100, message="create_draft: calling Graph")
        created = await client.create_message_draft(msg)
        counts = {"to_count": len(to_addresses or []), "cc_count": len(cc_list), "bcc_count": len(bcc_list)}
        if compact:
            result: dict = compact_created_draft(created, counts)
        else:
            result = {"ok": True, "message": created, **counts}
        result.update(lay.summary())
        if parsed_attachments:
            await tool_report_progress(ctx, 80, 100, message="create_draft: attaching files")
            try:
                result["attachments"] = await attach_files_to_message(client, created["id"], parsed_attachments)
            except httpx.HTTPStatusError as e:
                await tool_log_warning(ctx, f"create_draft: attach http_error status={e.response.status_code}")
                return json.dumps(
                    {
                        "error": "http_error",
                        "status_code": e.response.status_code,
                        "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
                        "draft_id": created["id"],
                    }
                )
            except httpx.HTTPError as e:
                await tool_log_warning(ctx, f"create_draft: attach network_error {type(e).__name__}")
                return json.dumps(
                    {
                        "error": "network_error",
                        "message": sanitize_client_error_message(str(e)),
                        "draft_id": created["id"],
                    }
                )
        await tool_report_progress(ctx, 100, 100, message="create_draft: complete")
        await tool_log_info(ctx, "create_draft: draft created")
        return json.dumps(result, indent=2)
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"create_draft: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"create_draft: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


async def delete_draft(ctx: Context, message_id: str) -> str:
    """Delete a draft message by Graph id; refuses anything that is not a draft.

    Fetches ``isDraft`` first and only issues the DELETE when it is true (``not_a_draft`` otherwise).
    Graph's ``DELETE /messages/{id}`` does not purge: Exchange keeps the item recoverable
    (normally in Deleted Items, subject to the mailbox's retention policy). If the draft is sent
    between the check and the delete, the sent item may be moved to Deleted Items (narrow race). Requires
    ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite.
    """
    s = get_settings()
    if not s.enable_write_operations:
        await tool_log_info(ctx, "delete_draft: write_disabled (ENABLE_WRITE_OPERATIONS=false)")
        return json.dumps(
            {"error": "write_disabled", "message": "Set ENABLE_WRITE_OPERATIONS=true to enable delete_draft."}
        )

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    await tool_log_info(ctx, f"delete_draft: message_id={_preview(message_id)}")
    try:
        message = await client.get_message(message_id, select="id,isDraft")
        if message.get("isDraft") is not True:
            return json.dumps({"ok": False, "error": "not_a_draft"})
        await client.delete_message(message_id)
        return json.dumps({"ok": True, "deleted": True})
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return json.dumps({"ok": False, "error": "not_found"})
        await tool_log_warning(ctx, f"delete_draft: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"delete_draft: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


async def mark_as_read(ctx: Context, message_id: str, is_read: bool = True) -> str:
    """Mark a message as read (or unread). Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite."""
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {"error": "write_disabled", "message": "Set ENABLE_WRITE_OPERATIONS=true to enable mark_as_read."}
        )

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    await tool_log_info(ctx, f"mark_as_read: message_id={_preview(message_id)} is_read={is_read}")
    try:
        await client.update_message(message_id, {"isRead": is_read})
        return json.dumps({"ok": True, "message_id": message_id, "is_read": is_read})
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"mark_as_read: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"mark_as_read: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


async def set_email_priority(ctx: Context, message_id: str, priority: str) -> str:
    """Set Outlook message importance (Graph ``importance``). Requires ENABLE_WRITE_OPERATIONS and Mail.ReadWrite.

    ``priority``: ``HIGH``, ``MEDIUM``, or ``LOW`` (maps to Graph ``high``, ``normal``, ``low``).
    Persists on the message; not the same as classifier ``priority`` on ``categorize_email``.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable set_email_priority (requires Mail.ReadWrite).",
            }
        )

    try:
        importance = graph_importance_for_patch(priority)
    except ValueError as e:
        return json.dumps({"error": "validation_error", "message": str(e)})

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    await tool_log_info(ctx, f"set_email_priority: message_id={_preview(message_id)} importance={importance!r}")
    await tool_report_progress(ctx, 20, 100, message="set_email_priority: start")
    try:
        await tool_report_progress(ctx, 60, 100, message="set_email_priority: calling Graph")
        await client.update_message(message_id, {"importance": importance})
        await tool_report_progress(ctx, 100, 100, message="set_email_priority: complete")
        return json.dumps({"ok": True, "message_id": message_id, "importance": importance})
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"set_email_priority: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"set_email_priority: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


def compact_moved_message(moved: dict[str, Any]) -> dict[str, Any]:
    """The few fields an agent needs after a move — never the body (a full message is 15-60k chars)."""
    return {
        "ok": True,
        "new_id": moved.get("id"),
        "parent_folder_id": moved.get("parentFolderId"),
        "subject": moved.get("subject"),
    }


async def _resolve_destination(client: Any, destination: str) -> tuple[str | None, dict | None]:
    """Resolve a destination folder reference; returns ``(folder_id, None)`` or ``(None, error_payload)``."""
    try:
        return await resolve_folder_reference(client, destination), None
    except FOLDER_RESOLUTION_ERRORS as e:
        return None, folder_error_payload(e)


async def move_email(ctx: Context, message_id: str, destination_folder_id: str, compact: bool = True) -> str:
    """Move a message to a different mail folder. Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite.

    ``destination_folder_id``: folder id, well-known name (``archive``), display name, or path
    (``"Auto/DMARC"``). ``compact`` (default) returns ``{ok, new_id, parent_folder_id, subject}``;
    ``compact=False`` returns the full moved message as Graph sends it.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {"error": "write_disabled", "message": "Set ENABLE_WRITE_OPERATIONS=true to enable move_email."}
        )

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    try:
        dest_id, folder_error = await _resolve_destination(client, destination_folder_id)
        if folder_error:
            return json.dumps(folder_error)
        await tool_log_info(ctx, f"move_email: message_id={_preview(message_id)} dest={_preview(dest_id)}")
        moved = await client.move_message(message_id, dest_id)
        if compact:
            return json.dumps(compact_moved_message(moved))
        return json.dumps({"ok": True, "message": moved}, indent=2)
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"move_email: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"move_email: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


def _batch_error(outcome: BatchOutcome) -> str | None:
    msg = outcome_error_message(outcome)
    return sanitize_client_error_message(msg, max_len=300) if msg else None


def _batch_summary(items: list[dict[str, Any]]) -> dict[str, int]:
    ok = sum(1 for i in items if i["status"] and 200 <= i["status"] < 300)
    return {"total": len(items), "succeeded": ok, "failed": len(items) - ok}


async def move_emails(ctx: Context, message_ids: list[str], destination_folder_id: str) -> str:
    """Move many messages via Graph JSON ``$batch`` (20 per batch, throttling-aware retries).

    Returns ``{"ok", "destination_folder_id", "summary": {total, succeeded, failed},
    "results": [{old_id, new_id, status, error}]}`` — no message bodies.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {"error": "write_disabled", "message": "Set ENABLE_WRITE_OPERATIONS=true to enable move_emails."}
        )
    if not isinstance(message_ids, list) or not message_ids:
        return json.dumps({"error": "validation_error", "message": "message_ids must be a non-empty list."})
    if len(message_ids) > _MAX_BATCH_ITEMS:
        return json.dumps(
            {"error": "validation_error", "message": f"At most {_MAX_BATCH_ITEMS} message_ids per call."}
        )
    if not all(isinstance(m, str) and m.strip() for m in message_ids):
        return json.dumps({"error": "validation_error", "message": "Each message id must be a non-empty string."})

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    try:
        dest_id, folder_error = await _resolve_destination(client, destination_folder_id)
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"move_emails: folder lookup http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})
    if folder_error:
        return json.dumps(folder_error)

    # Duplicated ids would collide as $batch request ids; move each message once.
    unique_ids = list(dict.fromkeys(m.strip() for m in message_ids))
    requests = [
        {
            "id": str(i),
            "method": "POST",
            "url": f"{client.message_path(mid)}/move",
            "body": {"destinationId": dest_id},
            "headers": {"Content-Type": "application/json"},
        }
        for i, mid in enumerate(unique_ids)
    ]
    await tool_log_info(ctx, f"move_emails: count={len(unique_ids)} dest={_preview(dest_id)}")
    await tool_report_progress(ctx, 10, 100, message=f"move_emails: {len(unique_ids)} message(s)")
    # move is not idempotent: only retry 429 (guaranteed not executed), never 503/504.
    outcomes = await run_graph_batch(client, requests, retry_statuses=THROTTLE_ONLY_STATUSES)
    await tool_report_progress(ctx, 100, 100, message="move_emails: complete")

    results: list[dict[str, Any]] = []
    for i, mid in enumerate(unique_ids):
        o = outcomes.get(str(i), BatchOutcome(0))
        body = o.body if isinstance(o.body, dict) else {}
        results.append(
            {
                "old_id": mid,
                "new_id": body.get("id") if o.ok else None,
                "status": o.status,
                "error": _batch_error(o),
            }
        )
    summary = _batch_summary(results)
    return json.dumps(
        {"ok": summary["failed"] == 0, "destination_folder_id": dest_id, "summary": summary, "results": results}
    )


async def set_messages_categories(ctx: Context, items: list[dict[str, Any]]) -> str:
    """Set categories on many messages via Graph ``$batch`` (each item replaces that message's categories).

    ``items``: ``[{"message_id": str, "categories": [str, ...]}, ...]``. Returns
    ``{"ok", "summary", "results": [{message_id, status, error}]}``.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable set_messages_categories (requires Mail.ReadWrite).",
            }
        )
    if not isinstance(items, list) or not items:
        return json.dumps({"error": "validation_error", "message": "items must be a non-empty list."})
    if len(items) > _MAX_BATCH_ITEMS:
        return json.dumps({"error": "validation_error", "message": f"At most {_MAX_BATCH_ITEMS} items per call."})
    for idx, item in enumerate(items):
        mid = item.get("message_id") if isinstance(item, dict) else None
        if not isinstance(mid, str) or not mid.strip():
            return json.dumps(
                {"error": "validation_error", "message": f"items[{idx}].message_id must be a non-empty string."}
            )
        invalid = _validate_categories(item.get("categories"))
        if invalid:
            return json.dumps({"error": "validation_error", "message": f"items[{idx}]: {invalid}"})

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    requests = [
        {
            "id": str(i),
            "method": "PATCH",
            "url": client.message_path(item["message_id"]),
            "body": {"categories": [c.strip() for c in item["categories"]]},
            "headers": {"Content-Type": "application/json"},
        }
        for i, item in enumerate(items)
    ]
    await tool_log_info(ctx, f"set_messages_categories: count={len(items)}")
    await tool_report_progress(ctx, 10, 100, message=f"set_messages_categories: {len(items)} message(s)")
    outcomes = await run_graph_batch(client, requests)
    await tool_report_progress(ctx, 100, 100, message="set_messages_categories: complete")

    results = []
    for i, item in enumerate(items):
        o = outcomes.get(str(i), BatchOutcome(0))
        results.append({"message_id": item["message_id"].strip(), "status": o.status, "error": _batch_error(o)})
    summary = _batch_summary(results)
    return json.dumps({"ok": summary["failed"] == 0, "summary": summary, "results": results})


async def create_mail_folder(
    ctx: Context,
    display_name: str,
    parent_folder_id: str | None = None,
    parent_folder_name: str | None = None,
) -> str:
    """Create a mail folder at the mailbox root, or a subfolder under a parent.

    Parent may be given as ``parent_folder_id`` (Graph id or well-known name) or
    ``parent_folder_name`` (resolved case-insensitively; same semantics as ``list_inbox``).
    Do not set both parent fields.

    Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite. Use ``list_folders`` for ids.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable create_mail_folder (requires Mail.ReadWrite).",
            }
        )

    if not isinstance(display_name, str) or not display_name.strip():
        return json.dumps({"error": "validation_error", "message": "display_name must be a non-empty string."})

    if parent_folder_id and parent_folder_name:
        return json.dumps(
            {
                "error": "invalid_parameters",
                "message": "Specify only one of parent_folder_id or parent_folder_name.",
            }
        )

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    effective_parent_id = parent_folder_id
    if parent_folder_name is not None:
        pn = parent_folder_name.strip()
        if not pn:
            return json.dumps(
                {
                    "error": "validation_error",
                    "message": "parent_folder_name must be non-empty when set.",
                }
            )
        try:
            effective_parent_id = await client.resolve_mail_folder_id_by_display_name(pn)
        except MailFolderNotFoundError as e:
            return json.dumps(
                {
                    "error": "folder_not_found",
                    "message": str(e),
                    "folder_name": e.display_name,
                }
            )
        except MailFolderAmbiguousError as e:
            return json.dumps(
                {
                    "error": "folder_ambiguous",
                    "message": str(e),
                    "folder_name": e.display_name,
                    "match_count": e.match_count,
                }
            )

    await tool_log_info(
        ctx,
        f"create_mail_folder: parent_set={effective_parent_id is not None}",
    )
    try:
        created = await client.create_mail_folder(
            display_name.strip(), parent_folder_id=effective_parent_id
        )
        payload: dict[str, object] = {"ok": True, "folder": created}
        if parent_folder_name is not None:
            payload["resolved_parent_folder_id"] = effective_parent_id
            payload["parent_folder_name"] = parent_folder_name.strip()
        return json.dumps(payload, indent=2)
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"create_mail_folder: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"create_mail_folder: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


async def _corporate_reply(client: Any, message_id: str, comment: str | None, content_type: str, lay: _Layout) -> dict:
    """createReply without a comment (Graph flattens a text comment onto one line), then PATCH our wrapped
    text and signature in above the quote. A plain-text draft body becomes HTML with its line breaks kept."""
    draft = await client.create_reply(message_id)
    body = draft.get("body") or {}
    current = body.get("content") or ""
    current_type = body.get("contentType") or ""
    block = reply_block(comment, content_type, style=lay.style, signature=lay.signature, markers=lay.markers)
    if not block and current_type.strip().lower() == "html":
        return draft
    new_content = insert_above_quote(current, current_type, block)
    try:
        patched = await client.update_message(draft["id"], {"body": {"contentType": "HTML", "content": new_content}})
    except httpx.HTTPError:
        # Do not leave an empty reply behind: remove the draft this call just created, then report the error.
        try:
            await client.delete_message(draft["id"])
        except httpx.HTTPError:
            pass
        raise
    return patched if isinstance(patched, dict) and patched.get("id") else {**draft, "body": {"contentType": "html", "content": new_content}}


async def create_reply_draft(
    ctx: Context,
    message_id: str,
    comment: str | None = None,
    content_type: str = "Text",
    attachments: list[dict] | None = None,
    signature: str | None = None,
    layout: str | None = None,
) -> str:
    """Create a reply draft for a message, pre-populated with sender, subject (RE:), and quoted body.

    Optionally include a ``comment`` (reply text) to pre-fill the draft body.
    ``content_type``: ``Text`` (default) or ``HTML`` to send ``comment`` as markup — matching
    ``create_draft`` and ``send_email``. The quoted original is preserved either way.
    Optional ``attachments``: same shape as ``create_draft`` — attached after the reply draft
    is created; the response includes an ``attachments`` list (id/name/size/contentType).
    Requires ENABLE_WRITE_OPERATIONS=true and Mail.ReadWrite.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {"error": "write_disabled", "message": "Set ENABLE_WRITE_OPERATIONS=true to enable create_reply_draft."}
        )

    parsed_attachments, error = await _parse_and_validate_attachments(attachments, s)
    if error:
        return json.dumps(error)

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    lay, lay_error = await _resolve_layout(s, client, layout, signature)
    if lay_error:
        return json.dumps(lay_error)
    await tool_log_info(ctx, f"create_reply_draft: message_id={_preview(message_id)}")
    try:
        if lay.mode == "raw":
            draft = await client.create_reply(message_id, comment=comment, content_type=content_type)
        else:
            draft = await _corporate_reply(client, message_id, comment, content_type, lay)
        result: dict = {"ok": True, "message": draft, **lay.summary()}
        if parsed_attachments:
            try:
                result["attachments"] = await attach_files_to_message(client, draft["id"], parsed_attachments)
            except httpx.HTTPStatusError as e:
                await tool_log_warning(ctx, f"create_reply_draft: attach http_error status={e.response.status_code}")
                return json.dumps(
                    {
                        "error": "http_error",
                        "status_code": e.response.status_code,
                        "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
                        "draft_id": draft["id"],
                    }
                )
            except httpx.HTTPError as e:
                await tool_log_warning(ctx, f"create_reply_draft: attach network_error {type(e).__name__}")
                return json.dumps(
                    {
                        "error": "network_error",
                        "message": sanitize_client_error_message(str(e)),
                        "draft_id": draft["id"],
                    }
                )
        return json.dumps(result, indent=2)
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"create_reply_draft: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"create_reply_draft: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})


async def set_message_flag(
    ctx: Context,
    message_id: str,
    status: str,
    due_date: str | None = None,
    start_date: str | None = None,
    time_zone: str = "UTC",
) -> str:
    """Set the Outlook follow-up flag (Graph ``flag``) and optional reminder.

    ``status``: ``FLAGGED``, ``COMPLETE`` (Outlook "mark as complete") or ``NOTFLAGGED``
    (clear the flag). ``COMPLETE`` and ``NOTFLAGGED`` are different outcomes: the first keeps
    a record of finished follow-up, the second erases the flag.

    ``due_date`` / ``start_date``: ``YYYY-MM-DD`` (widened to 17:00) or a full
    ``YYYY-MM-DDTHH:MM:SS``. ``time_zone`` is a Windows or IANA zone name; it defaults to UTC,
    so pass the user's zone to avoid a due date landing hours off.

    Graph's ``message`` resource has no reminder fields of its own (``isReminderOn`` and
    ``reminderDateTime`` belong to calendar events). Outlook drives a follow-up reminder from
    the flag's ``dueDateTime``, so setting a due date is what produces one.

    Requires ENABLE_WRITE_OPERATIONS and Mail.ReadWrite.
    """
    s = get_settings()
    if not s.enable_write_operations:
        return json.dumps(
            {
                "error": "write_disabled",
                "message": "Set ENABLE_WRITE_OPERATIONS=true to enable set_message_flag (requires Mail.ReadWrite).",
            }
        )

    try:
        flag = graph_flag_for_patch(status, due_date=due_date, start_date=start_date, time_zone=time_zone)
    except ValueError as e:
        return json.dumps({"error": "validation_error", "message": str(e)})

    payload: dict[str, object] = {"flag": flag}

    try:
        client = make_graph_client(ctx)
    except GRAPH_AUTH_ERRORS as e:
        return json.dumps(tool_error_token(e))

    await tool_log_info(ctx, f"set_message_flag: message_id={_preview(message_id)} status={flag['flagStatus']!r}")
    await tool_report_progress(ctx, 20, 100, message="set_message_flag: start")
    try:
        await tool_report_progress(ctx, 60, 100, message="set_message_flag: calling Graph")
        await client.update_message(message_id, payload)
        await tool_report_progress(ctx, 100, 100, message="set_message_flag: complete")
        return json.dumps({"ok": True, "message_id": message_id, "flag": flag})
    except httpx.HTTPStatusError as e:
        await tool_log_warning(ctx, f"set_message_flag: http_error status={e.response.status_code}")
        return json.dumps(
            {
                "error": "http_error",
                "status_code": e.response.status_code,
                "message": sanitize_client_error_message(e.response.text[:2000], max_len=2000),
            }
        )
    except httpx.HTTPError as e:
        await tool_log_warning(ctx, f"set_message_flag: network_error {type(e).__name__}")
        return json.dumps({"error": "network_error", "message": sanitize_client_error_message(str(e))})
