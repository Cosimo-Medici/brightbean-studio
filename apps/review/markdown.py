"""A small, safe Markdown renderer for essays (EXE-282 phase 7).

The essay preview and the paste-ready view on the Scheduled page show the essay's Markdown as rich text. Every
character of the source is HTML-escaped before any Markdown is read, so text in an essay can never become a tag,
an attribute, or a script. The renderer then adds only these tags: ``h2`` to ``h4``, ``p``, ``blockquote``,
``ul``, ``ol``, ``li``, ``strong``, ``em``, ``code``, ``br``, and ``a``. A link keeps only an ``http`` or ``https``
address, so ``javascript:`` and ``data:`` addresses stay as plain text.

The hub has no Markdown library, and an essay needs no more than this.
"""

from __future__ import annotations

import re

from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

# After escaping, an address can hold "&amp;" but never a quote or an angle bracket.
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s()]+)\)")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])|(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")
_CODE = re.compile(r"`([^`\n]+)`")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_QUOTE = re.compile(r"^\s*&gt;\s?(.*)$")
# A heading in the source is "#" to "######". The essay's own title is the page's h1, so "#" renders as h2.
_LEVEL = {1: 2, 2: 2, 3: 3, 4: 4, 5: 4, 6: 4}


def _inline(text: str) -> str:
    """Links, bold, italic, and code in text that is already escaped."""
    codes: list[str] = []

    def keep_code(match):
        codes.append(f"<code>{match.group(1)}</code>")
        return f"\x00{len(codes) - 1}\x00"

    text = _CODE.sub(keep_code, text)
    links: list[str] = []

    def keep_link(match):
        label, href = match.group(1), match.group(2)
        links.append(f'<a href="{href}" target="_blank" rel="noopener noreferrer">{label}</a>')
        return f"\x01{len(links) - 1}\x01"

    text = _LINK.sub(keep_link, text)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(lambda m: f"<em>{m.group(1) or m.group(2)}</em>", text)
    text = re.sub(r"\x01(\d+)\x01", lambda m: _inline_link(links[int(m.group(1))]), text)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], text)


def _inline_link(html: str) -> str:
    """Bold and italic inside a link's label."""
    start = html.index(">") + 1
    end = html.rindex("</a>")
    label = _BOLD.sub(r"<strong>\1</strong>", html[start:end])
    label = _ITALIC.sub(lambda m: f"<em>{m.group(1) or m.group(2)}</em>", label)
    return html[:start] + label + html[end:]


def _blocks(lines: list[str]) -> list[list[str]]:
    """Lines grouped into blocks at blank lines. A heading line is a block of its own."""
    blocks, current = [], []
    for line in lines:
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        if _HEADING.match(line):
            if current:
                blocks.append(current)
            blocks.append([line])
            current = []
            continue
        current.append(line)
    if current:
        blocks.append(current)
    return blocks


def _render_block(block: list[str]) -> str:
    heading = _HEADING.match(block[0])
    if heading and len(block) == 1:
        level = _LEVEL[len(heading.group(1))]
        return f"<h{level}>{_inline(heading.group(2))}</h{level}>"
    if all(_QUOTE.match(line) for line in block):
        inner = render_html("\n".join(_QUOTE.match(line).group(1) for line in block), escaped=True)
        return f"<blockquote>{inner}</blockquote>"
    if all(_BULLET.match(line) for line in block):
        items = "".join(f"<li>{_inline(_BULLET.match(line).group(1))}</li>" for line in block)
        return f"<ul>{items}</ul>"
    if all(_NUMBERED.match(line) for line in block):
        items = "".join(f"<li>{_inline(_NUMBERED.match(line).group(1))}</li>" for line in block)
        return f"<ol>{items}</ol>"
    return f"<p>{'<br>'.join(_inline(line.strip()) for line in block)}</p>"


def render_html(source: str, *, escaped: bool = False) -> str:
    """The Markdown *source* as HTML. Every character is escaped first unless *escaped* says it already is."""
    text = str(source or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").replace("\x01", "")
    if not escaped:
        text = escape(text)
    return "\n".join(_render_block(block) for block in _blocks(text.split("\n")))


def render(source: str) -> SafeString:
    """The Markdown *source* as HTML that a template can show as it is."""
    return mark_safe(render_html(source))  # noqa: S308 - every character is escaped before any tag is added


_STRIP_LINK = re.compile(r"\[([^\]\n]+)\]\((?:[^\s()]+)\)")


def plain_words(source: str) -> list[str]:
    """The words a reader reads: a link counts its label, and Markdown marks don't count.

    The Mac's essay check (``content-engine/weekly-posts/essay.cjs``, ``essayWords``) counts the same way.
    """
    text = _STRIP_LINK.sub(r"\1", str(source or ""))
    text = re.sub(r"(?m)^\s*(#{1,6}|>|[-*+]|\d+[.)])\s+", " ", text)
    text = re.sub(r"[*_`]", " ", text)
    return [w for w in text.split() if re.search(r"[A-Za-z0-9]", w)]


def links(source: str) -> list[str]:
    """Every address the Markdown links to, in order, without repeats."""
    seen = []
    for match in re.finditer(r"\[[^\]\n]+\]\((https?://[^\s()]+)\)", str(source or "")):
        if match.group(1) not in seen:
            seen.append(match.group(1))
    return seen
