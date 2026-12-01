"""Draft layout: text to HTML, wrapper, signature, placement above a reply quote."""

from __future__ import annotations

from outlook_mcp.tools._draft_layout import (
    BODY_ATTR,
    SIGNATURE_ATTR,
    Signature,
    body_inner,
    compose_body,
    html_to_text,
    insert_above_quote,
    reply_block,
    text_to_html,
)

STYLE = "font-family:Arial;"
SIG = Signature(id="sales-en", language="en", html='<table><tr><td>Jane Doe<br>Example Ltd</td></tr></table>')

# Shape of a Graph createReply body for an HTML original (observed): our text goes right after <body ...>,
# then <hr>, the header block and the original.
GRAPH_REPLY_HTML = (
    '<html><head>\r\n<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
    "<style>p {margin:0}</style></head>"
    '<body style="margin:0; padding:0"><hr tabindex="-1" style="display:inline-block; width:98%">'
    '<div id="divRplyFwdMsg" dir="ltr"><font face="Calibri, sans-serif" color="#000000" style="font-size:11pt">'
    "<b>From:</b> Sender &lt;sender@example.com&gt;<br><b>Subject:</b> Question</font><div>&nbsp;</div></div>"
    "<div>Original line one<br>Original line two</div></body></html>"
)
# A plain-text draft body (original sent as text): line breaks must survive.
GRAPH_REPLY_TEXT = "\r\n________________________________\r\nFrom: Sender <sender@example.com>\r\nSubject: Q\r\n\r\nLine A\r\nLine B"


def test_text_to_html_keeps_line_breaks_escapes_and_links() -> None:
    out = text_to_html("Привет, <Аня> & co\n\nОплата: https://pay.example.com/x1.\nКонец")
    assert out == (
        "Привет, &lt;Аня&gt; &amp; co<br><br>"
        'Оплата: <a href="https://pay.example.com/x1">https://pay.example.com/x1</a>.<br>Конец'
    )


def test_text_to_html_normalises_crlf() -> None:
    assert text_to_html("a\r\nb\rc") == "a<br>b<br>c"


def test_compose_text_wraps_and_signs() -> None:
    out = compose_body("Hi\nthere", "Text", style=STYLE, signature=SIG)
    assert out.startswith(f'<div {BODY_ATTR}="1" style="{STYLE}">Hi<br>there</div>')
    assert f'{SIGNATURE_ATTR}="sales-en"' in out
    assert out.endswith(f"{SIG.html}</div>")


def test_compose_html_fragment_wrapped_once() -> None:
    once = compose_body("<p>Hi</p>", "HTML", style=STYLE, signature=None)
    twice = compose_body(once, "HTML", style=STYLE, signature=None)
    assert once == twice
    assert once.count(BODY_ATTR) == 1


def test_compose_does_not_sign_twice_by_attribute_or_marker() -> None:
    signed = compose_body("Hi", "Text", style=STYLE, signature=SIG)
    again = compose_body(signed, "HTML", style=STYLE, signature=SIG)
    assert again.count(SIGNATURE_ATTR) == 1
    manual = '<p>Hi</p><img src="https://cdn.example.com/logo.png">'
    out = compose_body(manual, "HTML", style=STYLE, signature=SIG, markers=("cdn.example.com/logo.png",))
    assert SIGNATURE_ATTR not in out


def test_compose_full_document_is_kept_and_signed_before_body_end() -> None:
    doc = "<html><body><p>Hi</p></body></html>"
    out = compose_body(doc, "HTML", style=STYLE, signature=SIG)
    assert BODY_ATTR not in out
    assert out.startswith("<html><body><p>Hi</p><div ")
    assert out.endswith("</div></body></html>")


def test_compose_without_signature() -> None:
    assert SIGNATURE_ATTR not in compose_body("Hi", "Text", style=STYLE, signature=None)


def test_reply_block_inserted_above_graph_quote() -> None:
    block = reply_block("Thanks!\nSee you", "Text", style=STYLE, signature=SIG)
    out = insert_above_quote(GRAPH_REPLY_HTML, "html", block)
    body_open = out.index('<body style="margin:0; padding:0">') + len('<body style="margin:0; padding:0">')
    assert out[body_open:].startswith(f'<div {BODY_ATTR}="1"')
    assert out.index("Thanks!<br>See you") < out.index(SIGNATURE_ATTR) < out.index("<hr") < out.index("divRplyFwdMsg")
    assert out.endswith("Original line one<br>Original line two</div></body></html>")
    assert "<style>p {margin:0}</style>" in out  # original head untouched


def test_reply_plain_text_original_keeps_line_breaks() -> None:
    block = reply_block("Ok", "Text", style=STYLE, signature=None)
    out = insert_above_quote(GRAPH_REPLY_TEXT, "text", block)
    assert out.startswith(f'<html><body><div {BODY_ATTR}="1"')
    assert "From: Sender &lt;sender@example.com&gt;<br>Subject: Q<br><br>Line A<br>Line B" in out


def test_reply_signature_inside_quote_does_not_block_new_signature() -> None:
    quoted = GRAPH_REPLY_HTML.replace("Original line one", f'<div {SIGNATURE_ATTR}="sales-en">old</div>')
    block = reply_block("New text", "Text", style=STYLE, signature=SIG)
    out = insert_above_quote(quoted, "html", block)
    assert out.count(SIGNATURE_ATTR) == 2


def test_reply_block_empty_without_text_and_signature() -> None:
    assert reply_block(None, "Text", style=STYLE, signature=None) == ""
    assert reply_block("   ", "Text", style=STYLE, signature=None) == ""


def test_body_inner_drops_body_attributes() -> None:
    src = '<html><head><title>x</title></head><body style="margin:24px"><table><tr><td>A</td></tr></table></body></html>'
    assert body_inner(src) == "<table><tr><td>A</td></tr></table>"
    assert body_inner("<p>fragment</p>") == "<p>fragment</p>"


def test_html_to_text_preview() -> None:
    src = '<style>td{x}</style><table><tr><td>Jane&nbsp;Doe<br>Manager</td></tr><tr><td><a href="#">site</a></td></tr></table>'
    assert html_to_text(src) == "Jane Doe\nManager\nsite"
