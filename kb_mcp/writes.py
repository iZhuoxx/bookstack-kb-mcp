"""Plan page edits from block operations (edit_page) and whole-page rewrites (replace_page).

Nothing here talks to BookStack: the server loads the page, calls a planner,
shows `Plan.diff` to the person, and writes `Plan.html` or `Plan.markdown`
only after they agree. Planning is deterministic, so the plan written after
the confirmation is the one that was shown, as long as the page revision is
unchanged.

Block ids (b1, b2 ...) are positions among the page's top-level elements, the
same numbering read_page uses. All ops in one call refer to the page as read.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
from markdown_it import MarkdownIt

from .blocks import EMBED_TAGS, MEDIA_TAGS, Block, ImageResolver, _is_markdown_safe, _to_markdown, clean_embed

DIFF_SIDE_LINES = 12
DIFF_SIDE_CHARS = 1200
DIFF_TOTAL_CHARS = 6000

KEEP_RE = re.compile(r"^[ \t]*<!--\s*kb:keep\s+(b\d+)\s*-->[ \t]*$", re.M)
REF_RE = re.compile(r"kb://(img|ext|upload)/([A-Za-z0-9]+)")
DROP_TAGS = {"script", "style", "iframe", "object", "embed", "form", "input", "button",
             "textarea", "select", "link", "meta", "base", "frame", "frameset", "svg", "math"}
URL_ATTRS = {"href", "src", "action", "formaction", "xlink:href", "data", "poster", "srcset"}

_md = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough")


class EditError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass
class Segment:
    html: str                       # HTML of one top-level node (or stray text)
    pos: int | None = None          # position on the page as read (None: new)
    block: Block | None = None      # the read_page block at that position
    md: str | None = None           # Markdown source, for new segments
    new: bool = False


@dataclass
class Plan:
    page_id: int
    editor: str                     # wysiwyg | markdown: what gets written
    html: str | None                # body to PUT for wysiwyg pages / create
    markdown: str | None            # body to PUT for Markdown-editor pages
    diff: str                       # the change as the person sees it
    stats: dict
    uploads: list[str] = field(default_factory=list)   # kb://upload ids used


ImageLookup = Callable[[int], Awaitable[dict | None]]


# ---- parsing ----------------------------------------------------------------
def segments(page: dict, blocks: list[Block]) -> list[Segment]:
    """Top-level nodes of raw_html, numbered exactly like blocks.page_blocks."""
    html = page.get("raw_html") or page.get("html") or ""
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    by_id = {b.id: b for b in blocks}
    out: list[Segment] = []
    position = 0
    for node in soup.body.children:
        if isinstance(node, NavigableString):
            if str(node).strip():
                position += 1
                out.append(Segment(str(node), position))
            else:
                out.append(Segment(str(node)))
            continue
        if not isinstance(node, Tag):
            continue
        position += 1
        out.append(Segment(str(node), position, by_id.get(f"b{position}")))
    return out


def _elements(html: str) -> list[str]:
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    out = []
    for node in soup.body.children:
        if isinstance(node, Tag):
            out.append(str(node))
        elif isinstance(node, NavigableString) and str(node).strip():
            out.append(f"<p>{str(node).strip()}</p>")
    return out


def text_of(html: str) -> str:
    return " ".join(BeautifulSoup(f"<div>{html}</div>", "lxml").get_text(" ").split())


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


# ---- safety -----------------------------------------------------------------
def sanitize(html: str) -> str:
    """Drop scripts, embeds, event handlers, javascript: links and bkmrk ids
    from new content (BookStack filters too; this keeps the diff honest)."""
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    for t in soup.body.find_all(DROP_TAGS):
        t.decompose()
    for t in soup.body.find_all(True):
        for a in list(t.attrs):
            v = t.attrs[a]
            v = " ".join(v) if isinstance(v, list) else str(v)
            if a.lower().startswith("on") or a.lower() in ("style",) and "expression" in v.lower():
                del t.attrs[a]
            elif a.lower() in URL_ATTRS and re.match(r"\s*(javascript|vbscript|data:text)", v, re.I):
                del t.attrs[a]
            elif a == "id" and v.startswith("bkmrk-"):
                del t.attrs[a]
    return "".join(str(c) for c in soup.body.children)


def source_allowed(url: str, sources: list[str]) -> bool:
    """Is url covered by one of the sources? Same format as BookStack's
    ALLOWED_IFRAME_SOURCES: "https://*.example.com", "https://video.example.com", "*"."""
    u = urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    for src in sources:
        if src == "*":
            return True
        s = urlparse(src if "://" in src else f"{u.scheme}://{src}")
        host = (s.hostname or "").lower()
        if s.scheme != u.scheme or not host:
            continue
        if s.port and s.port != u.port:
            continue
        if host.startswith("*."):
            if u.hostname.endswith(host[1:]) and u.hostname != host[2:]:
                return True
        elif u.hostname == host:
            return True
    return False


def _lone_embed(html: str) -> Tag | None:
    """The iframe/video/audio element if html is just that element (or that
    element alone in a <p>/<div>, the way BookStack stores it)."""
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    if soup.body is None:
        return None
    nodes = [c for c in soup.body.children if isinstance(c, Tag) or str(c).strip()]
    if len(nodes) == 1 and isinstance(nodes[0], Tag) and nodes[0].name in ("p", "div"):
        nodes = [c for c in nodes[0].children if isinstance(c, Tag) or str(c).strip()]
    if len(nodes) == 1 and isinstance(nodes[0], Tag) and nodes[0].name in EMBED_TAGS:
        return nodes[0]
    return None


def embed(content: str, sources: list[str], own_origin: str) -> str:
    """Check and clean the new HTML for a media block: exactly one iframe, video
    or audio element whose every address is on the allowed list (or on BookStack
    itself). Returns the cleaned element."""
    el = _lone_embed(content)
    if el is None:
        raise EditError("format_mismatch", "an embed is exactly one <iframe>, <video> or <audio> element "
                                           "with nothing else around it")
    addresses = [el.get("src", ""), el.get("poster", "")] + [s.get("src", "") for s in el.find_all("source")]
    addresses = [a for a in addresses if a]
    if not addresses:
        raise EditError("format_mismatch", f"the <{el.name}> has no src")
    allowed = [*sources, own_origin]
    for a in addresses:
        absolute = urljoin(own_origin.rstrip("/") + "/", a.strip())   # handles /path and //host/path
        if not source_allowed(absolute, allowed):
            raise EditError("embed_not_allowed", f"{a[:120]} is not an allowed embed source "
                                                 f"(allowed: {' '.join(sources)} and this BookStack)")
    return clean_embed(el)


def _swap_embed(old_html: str, new_embed: str) -> str:
    """Put the new embed where the old one was, keeping its wrapper (BookStack
    stores an iframe inside a <p> that carries the block's anchor)."""
    soup = BeautifulSoup(f"<body>{old_html}</body>", "lxml")
    top = next(c for c in soup.body.children if isinstance(c, Tag))
    old = top if top.name in MEDIA_TAGS else top.find(list(MEDIA_TAGS))
    new = BeautifulSoup(f"<body>{new_embed}</body>", "lxml").body.find(list(EMBED_TAGS))
    if old is top:
        return str(new)
    old.replace_with(new)
    return str(top)


def _strip_ids(html: str) -> str:
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    for t in soup.body.find_all(True):
        if str(t.get("id", "")).startswith("bkmrk-"):
            del t["id"]
    return "".join(str(c) for c in soup.body.children)


def _set_anchor(html: str, anchor: str) -> str:
    if not anchor:
        return html
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    first = next((c for c in soup.body.children if isinstance(c, Tag)), None)
    if first is None:
        return html
    first["id"] = anchor
    return "".join(str(c) for c in soup.body.children)


class Images:
    """What new content may point at: kb:// image references (turned into real
    image addresses) and embeds from the allowed sources."""

    def __init__(self, gallery: list[dict], resolver: ImageResolver, lookup: ImageLookup,
                 uploads: set[str], page_html: str, embed_sources: list[str] = (), own_origin: str = ""):
        self.embed_sources, self.own_origin = list(embed_sources), own_origin
        self.by_id = {str(g["id"]): g for g in gallery}
        self.resolver, self.lookup, self.uploads = resolver, lookup, uploads
        self.page_srcs = set(re.findall(r'(?:src|href)="([^"]+)"', page_html or ""))
        self.used_uploads: list[str] = []

    async def url(self, kind: str, key: str) -> str:
        if kind == "img":
            g = self.by_id.get(key)
            if g is None:
                g = await self.lookup(int(key))
                if g is None:
                    raise EditError("unknown_image", f"kb://img/{key} does not exist or is not visible")
                self.by_id[key] = g
            return g["url"]
        if kind == "ext":
            n = int(key) if key.isdigit() else 0
            if not 1 <= n <= len(self.resolver.external):
                raise EditError("unknown_image", f"kb://ext/{key} is not an image on this page")
            return self.resolver.external[n - 1]
        if key not in self.uploads:
            raise EditError("unknown_image", f"kb://upload/{key} is unknown or expired; call upload_image again")
        if key not in self.used_uploads:
            self.used_uploads.append(key)
        return f"kb://upload/{key}"     # replaced after the upload, at write time

    async def resolve_text(self, text: str) -> str:
        out, last = [], 0
        for m in REF_RE.finditer(text):
            out.append(text[last:m.start()])
            out.append(await self.url(m.group(1), m.group(2)))
            last = m.end()
        out.append(text[last:])
        return "".join(out)

    async def check_html(self, html: str) -> str:
        """Resolve kb:// refs; refuse images from outside BookStack that the page
        does not already show (upload them with upload_image instead)."""
        html = await self.resolve_text(html)
        soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
        for im in soup.body.find_all("img"):
            src = im.get("src", "")
            if src.startswith("kb://upload/") or src in self.page_srcs:
                continue
            if any(src == g.get("url") for g in self.by_id.values()):
                continue
            raise EditError("unknown_image", f"image {src[:80]} is not in BookStack; "
                                             "add it with upload_image and use the kb://upload/ ref")
        return html


# ---- rendering ----------------------------------------------------------------
EMBED_START_RE = re.compile(r"^\s*(?:<(?:p|div)\b[^>]*>\s*)?<(iframe|video|audio)\b", re.I)
MEDIA_TAG_RE = re.compile(r"<\s*(?:" + "|".join(sorted(MEDIA_TAGS)) + r")\b", re.I)
FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _md_embeds(md: str, images: Images) -> str:
    """Check each embed in Markdown and put its cleaned HTML on lines of its own.
    An embed starts a line with <iframe, <video or <audio (optionally inside a
    <p>/<div>) and runs to its closing tag; media tags anywhere else are refused
    rather than silently dropped."""
    lines, out, i, fenced = md.split("\n"), [], 0, False
    while i < len(lines):
        line = lines[i]
        if FENCE_RE.match(line):
            fenced = not fenced
        m = None if fenced else EMBED_START_RE.match(line)
        if m:
            close = re.compile(rf"</\s*{m.group(1)}\s*>", re.I)
            j = i
            while j < len(lines) and not close.search(lines[j]):
                j += 1
            if j == len(lines):
                raise EditError("format_mismatch", f"<{m.group(1)}> has no closing tag")
            block = "\n".join(lines[i:j + 1])
            out += ["", embed(block, images.embed_sources, images.own_origin), ""]
            i = j + 1
            continue
        if not fenced and MEDIA_TAG_RE.search(re.sub(r"`[^`]*`", "", line)):
            raise EditError("format_mismatch", "put each <iframe>, <video> or <audio> on its own line, "
                                               "with nothing else around it")
        out.append(line)
        i += 1
    return "\n".join(out)


async def render_md(md: str, images: Images) -> tuple[list[str], str]:
    """Markdown -> list of top-level HTML elements, plus the Markdown as it will
    be stored (embeds cleaned)."""
    md = _md_embeds(md, images)
    out: list[str] = []
    for h in _elements(_md.render(md)):
        if _lone_embed(h) is not None:     # checked and cleaned by _md_embeds
            out.append(embed(h, images.embed_sources, images.own_origin))
        else:
            out += _elements(await images.check_html(sanitize(h)))
    return out, md.strip("\n")


def _looks_html(s: str) -> bool:
    return s.lstrip().startswith("<")


def _segment_markdown(seg: Segment) -> str:
    """Markdown for one segment when the page is written back as Markdown."""
    if seg.md is not None:
        return seg.md.strip()
    if seg.block is None:
        if not text_of(seg.html) and "<img" not in seg.html:
            return ""
        return _strip_ids(seg.html).strip()
    b = seg.block
    soup = BeautifulSoup(seg.html, "lxml")
    el = next((c for c in soup.body.children if isinstance(c, Tag)), None) if soup.body else None
    if b.type in ("heading", "md") and el is not None and (b.type == "heading" or _is_markdown_safe(el)):
        for a in el.find_all("a"):
            if a.find("img") and len(a.contents) == 1:
                a.unwrap()
        return _to_markdown(str(el))
    if b.type == "include":
        return b.text
    return _strip_ids(seg.html).strip()


def _shown(seg: Segment) -> str:
    if seg.md is not None:
        return seg.md.strip()
    if seg.block is not None:
        return seg.block.content
    return text_of(seg.html)


def _side(prefix: str, text: str) -> list[str]:
    lines = text.strip().splitlines() or [""]
    out, size = [], 0
    for ln in lines[:DIFF_SIDE_LINES]:
        if size + len(ln) > DIFF_SIDE_CHARS:
            out.append(f"{prefix}…")
            return out
        out.append(f"{prefix}{ln}")
        size += len(ln)
    if len(lines) > DIFF_SIDE_LINES:
        out.append(f"{prefix}… ({len(lines) - DIFF_SIDE_LINES} more lines)")
    return out


def _block_diff(old: str, new: str) -> list[str]:
    """Line diff inside one block: changed lines with - / +, one unchanged
    line of context around them, longer unchanged runs shown as …"""
    a, b = old.strip().splitlines(), new.strip().splitlines()
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    out: list[str] = []
    for k, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag == "equal":
            run = a[i1:i2]
            head = run[:1] if k > 0 else []
            tail = run[-1:] if k < len(ops) - 1 else []
            if len(run) <= 2:
                out += ["  " + x for x in run] if (head or tail) else []
            else:
                out += ["  " + x for x in head] + ["  …"] + ["  " + x for x in tail]
            continue
        out += _side("- ", "\n".join(a[i1:i2])) if i2 > i1 else []
        out += _side("+ ", "\n".join(b[j1:j2])) if j2 > j1 else []
    if len(out) > 2 * DIFF_SIDE_LINES:
        out = out[:2 * DIFF_SIDE_LINES] + ["  … (more changes)"]
    return out


def _cap(text: str) -> str:
    if len(text) <= DIFF_TOTAL_CHARS:
        return text
    return text[:DIFF_TOTAL_CHARS].rsplit("\n", 1)[0] + "\n… (change too long, showing the first part only)"


def _finish(page: dict, segs: list[Segment], diff: str, stats: dict, images: Images) -> Plan:
    editor = page.get("editor") or "wysiwyg"
    html = "".join(s.html for s in segs)
    if editor == "markdown":
        parts = [_segment_markdown(s) for s in segs]
        return Plan(page["id"], "markdown", None, "\n\n".join(p for p in parts if p) + "\n",
                    _cap(diff), stats, images.used_uploads)
    return Plan(page["id"], "wysiwyg", html, None, _cap(diff), stats, images.used_uploads)


# ---- edit_page ------------------------------------------------------------------
@dataclass
class Op:
    op: str                     # replace | insert | delete | str_replace
    block: str
    position: str = "after"     # insert: after | before the block
    content: str | None = None
    old: str | None = None
    new: str | None = None


async def plan_edit(page: dict, blocks: list[Block], ops: list[Op], images: Images) -> Plan:
    if not ops:
        raise EditError("no_ops", "pass at least one op")
    segs = segments(page, blocks)
    by_block = {f"b{s.pos}": s for s in segs if s.pos is not None}
    replaced: dict[int, list[Segment]] = {}     # id(segment) -> what takes its place
    before: dict[int, list[Segment]] = {}
    after: dict[int, list[Segment]] = {}
    touched: set[str] = set()
    diff: list[str] = []
    stats = {"changed": 0, "added": 0, "removed": 0}

    for i, op in enumerate(ops, 1):
        seg = by_block.get(op.block)
        if seg is None or (seg.block is None and op.op != "insert"):
            raise EditError("block_not_found", f"op {i}: no block {op.block} on this revision; read_page again")
        b = seg.block
        label = f"{op.block}" + (f" · {b.type}" if b else "")
        if op.op == "insert":
            if not op.content or not op.content.strip():
                raise EditError("bad_op", f"op {i}: insert needs content")
            els, md = await render_md(op.content, images)
            new = [Segment(h, md=md if j == 0 else "", new=True) for j, h in enumerate(els)]
            (after if op.position == "after" else before).setdefault(id(seg), []).extend(new)
            where = "after" if op.position == "after" else "before"
            diff += [f"[new, {where} {op.block}]", *_side("+ ", md), ""]
            stats["added"] += len(els)
            continue
        if op.block in touched:
            raise EditError("bad_op", f"op {i}: {op.block} is already changed by an earlier op; combine them")
        touched.add(op.block)
        if not b.editable:
            raise EditError("readonly_block", f"op {i}: {op.block} is a {b.type} block and cannot be changed here; "
                                              "edit it in BookStack")
        if op.op == "delete":
            replaced[id(seg)] = []
            diff += [f"[delete {label}]", *_side("- ", b.content), ""]
            stats["removed"] += 1
            continue
        if op.op == "str_replace":
            if op.old is None or op.new is None or op.old == "":
                raise EditError("bad_op", f"op {i}: str_replace needs old and new")
            n = b.content.count(op.old)
            if n == 0:
                raise EditError("no_match", f"op {i}: the old text is not in {op.block}; copy it exactly from read_page")
            if n > 1:
                raise EditError("multiple_matches", f"op {i}: the old text appears {n} times in {op.block}; "
                                                    "include more surrounding words")
            content = b.content.replace(op.old, op.new)
        elif op.op == "replace":
            if op.content is None or not op.content.strip():
                raise EditError("bad_op", f"op {i}: replace needs content (use delete to remove a block)")
            content = op.content
        else:
            raise EditError("bad_op", f"op {i}: unknown op {op.op}")
        if b.type == "media":
            new_embed = embed(content, images.embed_sources, images.own_origin)
            els = [_swap_embed(seg.html, new_embed)]
            content = new_embed
            md_src = None
        elif b.type == "html":
            if not _looks_html(content):
                raise EditError("format_mismatch", f"op {i}: {op.block} is an html block; send HTML, "
                                                   "not Markdown, so its layout is kept")
            html = await images.check_html(sanitize(content))
            els = _elements(html)
            md_src = None
        else:
            els, content = await render_md(content, images)
            md_src = content
        if not els:
            raise EditError("bad_op", f"op {i}: the new content is empty; use delete to remove a block")
        els[0] = _set_anchor(els[0], b.anchor)
        replaced[id(seg)] = [Segment(h, md=(md_src if j == 0 else "") if md_src is not None else None,
                                     new=True) for j, h in enumerate(els)]
        if md_src is None:   # html/media block: keep its HTML as the Markdown-page source too
            for s in replaced[id(seg)]:
                s.md = _strip_ids(s.html)
        diff += [f"[change {label}]", *_block_diff(b.content, content), ""]
        stats["changed"] += 1

    out: list[Segment] = []
    for s in segs:
        out += before.get(id(s), [])
        out += replaced.get(id(s), [s])
        out += after.get(id(s), [])
    return _finish(page, out, "\n".join(diff).strip(), stats, images)


# ---- replace_page ------------------------------------------------------------------
async def plan_replace(page: dict, blocks: list[Block], content: str, images: Images) -> Plan:
    segs = segments(page, blocks)
    by_block = {f"b{s.pos}": s for s in segs if s.block is not None}
    kept: list[str] = []
    out: list[Segment] = []
    shown_new: list[str] = []
    last = 0
    pieces: list[tuple[str, str]] = []
    for m in KEEP_RE.finditer(content):
        pieces.append(("md", content[last:m.start()]))
        pieces.append(("keep", m.group(1)))
        last = m.end()
    pieces.append(("md", content[last:]))

    unused = {b.anchor: b for b in blocks if b.anchor and b.editable}
    for kind, val in pieces:
        if kind == "keep":
            seg = by_block.get(val)
            if seg is None:
                raise EditError("block_not_found", f"<!-- kb:keep {val} -->: no such block on this revision")
            if val in kept:
                raise EditError("bad_op", f"{val} is kept twice")
            kept.append(val)
            unused.pop(seg.block.anchor, None)
            out.append(seg)
            shown_new.append(seg.block.content)
            continue
        if not val.strip():
            continue
        els, val = await render_md(val, images)
        # give rewritten blocks with unchanged text their old anchor, so citations still land
        for j, h in enumerate(els):
            t = text_of(h)
            match = next((a for a, b in unused.items() if b.text == t), None)
            if match:
                els[j] = _set_anchor(h, match)
                unused.pop(match)
        out += [Segment(h, md=val if j == 0 else "", new=True) for j, h in enumerate(els)]
        shown_new.append(val.strip())

    missing = [b.id for b in blocks if not b.editable and b.id not in kept]
    if missing:
        raise EditError("readonly_block", "replace_page must keep the read-only blocks "
                                          + ", ".join(missing) + " with lines like <!-- kb:keep "
                                          + missing[0] + " -->")
    if not out:
        raise EditError("bad_op", "the new content is empty")

    old_lines = "\n\n".join(b.content for b in blocks).splitlines()
    new_lines = "\n\n".join(shown_new).splitlines()
    diff = []
    for ln in difflib.unified_diff(old_lines, new_lines, lineterm="", n=1):
        if ln.startswith(("---", "+++")):
            continue
        if ln.startswith("@@"):
            diff.append("…")
        elif ln.startswith("-"):
            diff.append("- " + ln[1:])
        elif ln.startswith("+"):
            diff.append("+ " + ln[1:])
        else:
            diff.append("  " + ln[1:])
    old_ids = {b.anchor for b in blocks if b.anchor}
    new_html = "".join(s.html for s in out)
    new_ids = set(re.findall(r'id="(bkmrk-[^"]+)"', new_html))
    stats = {"kept": len(kept), "blocks_before": len(blocks),
             "blocks_after": len([s for s in out if s.pos is not None or s.new]),
             "anchors_lost": len(old_ids - new_ids)}
    return _finish(page, out, "\n".join(diff).strip() or "(no change to the content)", stats, images)


# ---- create_page --------------------------------------------------------------------
async def plan_create(markdown: str, images: Images) -> tuple[str, str]:
    """Returns (html to create the page with, diff preview)."""
    els, markdown = await render_md(markdown, images)
    if not els:
        raise EditError("bad_op", "the page content is empty")
    return "".join(els), "\n".join(_side("+ ", markdown)).strip()


def fill_uploads(text: str, urls: dict[str, str]) -> str:
    for key, url in urls.items():
        text = text.replace(f"kb://upload/{key}", url)
    return text
