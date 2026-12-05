"""Markdown-editor pages: read and edit the page's own Markdown source.

BookStack stores a Markdown-editor page as source text plus the HTML rendered
from it. Pages like that are read and edited as text, the way a text editor
would: read_page shows the source with line numbers, edit_page changes it with
exact string replacement or by inserting lines, and replace_page takes the
whole new source. Every line an edit does not touch is written back byte for
byte, so list markers, wrapping and raw HTML stay exactly as the author wrote
them.

Before anything is written, the old and new source are rendered and compared,
with the same rules as block edits:
  - no new <script>, <style>, forms, event handlers (on*), srcdoc or
    javascript: links,
  - new <iframe>, <video> and <audio> only from allowed sources; no new
    <object>/<embed>,
  - new images only from BookStack (kb://img/N, or kb://upload/... from
    upload_image),
  - draw.io diagrams and {{@...}} page includes unchanged.

Image addresses in the source are shown as kb:// references (kb://img/N for
images in BookStack's gallery, kb://ext/N for others) and turned back into the
exact address they stand for when the page is written.
"""
from __future__ import annotations

import difflib
import re
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

from .blocks import EMBED_TAGS, INCLUDE_RE, ImageResolver
from .writes import DROP_TAGS, KEEP_RE, REF_RE, URL_ATTRS, EditError, Images, Op, Plan, _cap, source_allowed

_md = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough")

MD_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\(\s*<?([^\s)>]+)")             # ![alt](url "title")
HTML_IMG_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*(["'])(.*?)\1""", re.I | re.S)
ATX_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*(?:#+[ \t]*)?$")
FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")
UNSAFE_TAGS = DROP_TAGS - EMBED_TAGS - {"object", "embed"}
BAD_URL_RE = re.compile(r"\s*(javascript|vbscript|data:text)", re.I)
# Markdown link targets: markdown-it refuses these itself, but BookStack's renderer is its own
MD_BAD_LINK_RE = re.compile(r"\]\(\s*<?\s*((?:javascript|vbscript|data:text)[^)\s>]*)", re.I)


@dataclass
class Source:
    text: str                                   # what the model reads and edits
    crlf: bool                                  # the stored source uses \r\n line ends
    refs: dict[str, str] = field(default_factory=dict)   # kb:// ref -> the exact address it stands for
    gallery: dict[str, dict] = field(default_factory=dict)

    def lines(self) -> list[str]:
        return split_lines(self.text)


def split_lines(text: str) -> list[str]:
    if text == "":
        return []
    lines = text.split("\n")
    return lines[:-1] if text.endswith("\n") else lines


def view(markdown: str, gallery: list[dict]) -> Source:
    """The page's Markdown as the model sees it: \\n line ends and image
    addresses replaced by kb:// references (reversed exactly on write)."""
    crlf = "\r\n" in markdown and markdown.count("\r\n") == markdown.count("\n")
    text = markdown.replace("\r\n", "\n") if crlf else markdown
    by_file = ImageResolver(gallery).by_file
    spans = sorted([(m.start(1), m.end(1)) for m in MD_IMAGE_RE.finditer(text)]
                   + [(m.start(2), m.end(2)) for m in HTML_IMG_RE.finditer(text)])
    src = Source("", crlf, gallery={str(g["id"]): g for g in gallery})
    by_url: dict[str, str] = {}
    external = 0
    out, last = [], 0
    for start, end in spans:
        url = text[start:end]
        if start < last or not url or url.startswith("kb://"):
            continue
        ref = by_url.get(url)
        if ref is None:
            g = by_file.get(urlparse(url).path.rsplit("/", 1)[-1])
            ref = f"kb://img/{g['id']}" if g else None
            if ref is None or ref in src.refs:      # a second address for the same gallery image
                external += 1
                ref = f"kb://ext/{external}"
            src.refs[ref] = url
            by_url[url] = ref
        out += [text[last:start], ref]
        last = end
    out.append(text[last:])
    src.text = "".join(out)
    return src


def numbered(lines: list[str], first: int) -> str:
    return "\n".join(f"{n:>4}\t{ln}" for n, ln in enumerate(lines, first))


def sections(src: Source, blocks: list) -> list[dict]:
    """ATX headings with their line numbers, and the citation handle (src) of
    the matching heading in the rendered page where one is found."""
    heads = [b for b in blocks if b.type == "heading"]
    out, k, fenced = [], 0, False
    for n, line in enumerate(src.lines(), 1):
        if FENCE_RE.match(line):
            fenced = not fenced
            continue
        m = None if fenced else ATX_RE.match(line)
        if not m:
            continue
        text = " ".join(m.group(2).split())
        item = {"line": n, "heading": f"{m.group(1)} {text}"}
        for j in range(k, len(heads)):
            if heads[j].text == text:
                item["src"] = heads[j].src
                k = j + 1
                break
        out.append(item)
    return out


def images_on_page(src: Source) -> tuple[list[dict], list[dict]]:
    images, external = [], []
    for ref, url in src.refs.items():
        if ref.startswith("kb://img/"):
            g = src.gallery.get(ref.rsplit("/", 1)[1], {})
            images.append({"ref": ref, "name": g.get("name"), "type": g.get("type")})
        else:
            external.append({"ref": ref, "url": url})
    return images, external


# ---- edits ----------------------------------------------------------------------
def apply_ops(text: str, ops: list[Op]) -> str:
    """Apply text-editor ops in order; each sees the source as left by the ops before it."""
    if not ops:
        raise EditError("no_ops", "pass at least one op")
    for i, op in enumerate(ops, 1):
        if op.block:
            raise EditError("bad_op", f"op {i}: this is a Markdown page; ops work on its source, not on blocks "
                                      "(str_replace with old/new, or insert with line)")
        if op.op == "str_replace":
            if not op.old or op.new is None:
                raise EditError("bad_op", f"op {i}: str_replace needs old (not empty) and new")
            n = text.count(op.old)
            if n == 0:
                raise EditError("no_match", f"op {i}: the old text is not in the page source; copy it exactly from "
                                            "read_page, without the line numbers")
            if n > 1:
                raise EditError("multiple_matches", f"op {i}: the old text appears {n} times in the page source; "
                                                    "include more surrounding text")
            text = text.replace(op.old, op.new, 1)
        elif op.op == "insert":
            if op.line is None:
                raise EditError("bad_op", f"op {i}: insert on a Markdown page needs line "
                                          "(insert after that line; 0 = top of the page)")
            if not op.content:
                raise EditError("bad_op", f"op {i}: insert needs content")
            body = split_lines(text)
            if not 0 <= op.line <= len(body):
                raise EditError("bad_op", f"op {i}: line {op.line} is outside the page (it has {len(body)} lines)")
            new = op.content[:-1] if op.content.endswith("\n") else op.content
            body = body[:op.line] + new.split("\n") + body[op.line:]
            text = "\n".join(body) + ("\n" if text.endswith("\n") or text == "" else "")
        else:
            raise EditError("bad_op", f"op {i}: {op.op} works on block pages; on a Markdown page use str_replace "
                                      "(new \"\" removes text) or insert with line")
    return text


async def _unview(text: str, src: Source, images: Images) -> str:
    """kb:// references back to addresses. References read from this page get
    their exact original address; other gallery images get theirs from
    BookStack; kb://upload/... stays until the upload happens at write time."""
    out, last = [], 0
    for m in REF_RE.finditer(text):
        ref = m.group(0)
        if ref in src.refs:
            url = src.refs[ref]
        elif m.group(1) == "ext":
            raise EditError("unknown_image", f"{ref} is not an image on this page")
        else:
            url = await images.url(m.group(1), m.group(2))
        out += [text[last:m.start()], url]
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def _render(markdown: str) -> BeautifulSoup:
    return BeautifulSoup(f"<body>{_md.render(markdown)}</body>", "lxml")


def _unsafe(markdown: str, soup: BeautifulSoup) -> Counter:
    found: Counter = Counter((f"a {m.group(1).split(':')[0].lower()}: address", m.group(1))
                             for m in MD_BAD_LINK_RE.finditer(markdown))
    for t in soup.body.find_all(True):
        if t.name in UNSAFE_TAGS:
            found[(f"a <{t.name}> element", str(t))] += 1
        for a, v in t.attrs.items():
            v = " ".join(v) if isinstance(v, list) else str(v)
            a = a.lower()
            if a.startswith("on") or a == "srcdoc":
                found[(f"a {a} attribute on <{t.name}>", v)] += 1
            elif a in URL_ATTRS and BAD_URL_RE.match(v):
                found[(f"a {v.split(':')[0].strip().lower()}: address", v)] += 1
    return found


def _addresses(soup: BeautifulSoup) -> list[str]:
    out = []
    for el in soup.body.find_all(list(EMBED_TAGS)):
        out += [el.get("src", ""), el.get("poster", "")] + [s.get("src", "") for s in el.find_all("source")]
    return [a.strip() for a in out if a and a.strip()]


def _readonly(markdown: str, soup: BeautifulSoup) -> Counter:
    parts = Counter(m.group(0) for m in INCLUDE_RE.finditer(markdown))
    parts.update(str(el) for el in soup.body.find_all(attrs={"drawio-diagram": True}))
    return parts


def check(old: str, new: str, images: Images) -> None:
    """Refuse a new source that adds anything a block edit would not allow."""
    before, after = _render(old), _render(new)
    added = _unsafe(new, after) - _unsafe(old, before)
    if added:
        what = next(iter(added))[0]
        raise EditError("unsafe_html", f"the new source adds {what}; scripts, styles, forms, event handlers and "
                                       "javascript: links cannot be written to the knowledge base")
    old_addresses = set(_addresses(before))
    allowed = [*images.embed_sources, images.own_origin]
    for a in _addresses(after):
        if a in old_addresses:
            continue
        if not source_allowed(urljoin(images.own_origin.rstrip("/") + "/", a), allowed):
            raise EditError("embed_not_allowed", f"{a[:120]} is not an allowed embed source "
                                                 f"(allowed: {' '.join(images.embed_sources)} and this BookStack)")
    plugins = Counter(str(t) for t in after.body.find_all(["object", "embed"])) \
        - Counter(str(t) for t in before.body.find_all(["object", "embed"]))
    if plugins:
        raise EditError("embed_not_allowed", "<object> and <embed> cannot be added; use an <iframe>, <video> "
                                             "or <audio> from an allowed source")
    old_srcs = {im.get("src", "") for im in before.body.find_all("img")}
    gallery_urls = {g.get("url") for g in images.by_id.values()}
    for im in after.body.find_all("img"):
        s = im.get("src", "")
        if s in old_srcs or s in gallery_urls or s.startswith("kb://upload/"):
            continue
        raise EditError("unknown_image", f"image {s[:80]} is not in BookStack; add it with upload_image and "
                                         "use the kb://upload/ ref")
    if _readonly(old, before) != _readonly(new, after):
        raise EditError("readonly_block", "draw.io diagrams and page includes ({{@...}}) cannot be added, changed "
                                          "or removed here; edit them in BookStack")


def diff(old: str, new: str) -> str:
    """Line diff of the source: changed lines with - / +, one line of context,
    each hunk headed by the line number it starts at in the source as read."""
    a, b = split_lines(old), split_lines(new)
    out: list[str] = []
    for group in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(1):
        out.append(f"… line {group[0][1] + 1}")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += ["  " + x for x in a[i1:i2]]
                continue
            out += ["- " + x for x in a[i1:i2]]
            out += ["+ " + x for x in b[j1:j2]]
    if not out and old != new:
        out.append("(only line endings or the final newline change)")
    return "\n".join(out) or "(no change to the content)"


async def _plan(page: dict, src: Source, new_text: str, images: Images) -> Plan:
    old_real = page.get("markdown") or ""
    new_real = await _unview(new_text, src, images)
    if src.crlf:
        new_real = new_real.replace("\r\n", "\n").replace("\n", "\r\n")
    check(old_real, new_real, images)
    a, b = split_lines(src.text), split_lines(new_text)
    removed = added = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            removed += i2 - i1
            added += j2 - j1
    stats = {"lines_before": len(a), "lines_after": len(b), "lines_removed": removed, "lines_added": added}
    return Plan(page["id"], "markdown", None, new_real, _cap(diff(src.text, new_text)), stats,
                images.used_uploads)


async def plan_edit(page: dict, src: Source, ops: list[Op], images: Images) -> Plan:
    return await _plan(page, src, apply_ops(src.text, ops), images)


async def plan_replace(page: dict, src: Source, content: str, images: Images) -> Plan:
    if KEEP_RE.search(content):
        raise EditError("bad_op", "this is a Markdown page: send its whole new source; <!-- kb:keep --> lines "
                                  "are for block pages")
    if not content.strip():
        raise EditError("bad_op", "the new content is empty")
    return await _plan(page, src, content, images)
