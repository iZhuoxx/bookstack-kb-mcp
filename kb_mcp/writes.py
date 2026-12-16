"""Plan block-page edits on the page text (edit_page) and whole-page rewrites
(replace_page). Markdown-editor pages are edited on their source instead; see
mdsource.py.

Nothing here talks to BookStack: the server loads the page, calls a planner,
shows `Plan.diff` to the person, and writes `Plan.html` or `Plan.markdown`
only after they agree. Planning is deterministic, so the plan written after
the confirmation is the one that was shown, as long as the page revision is
unchanged.

An edit is mapped to the blocks it reaches (pagetext.py); only those are
rebuilt, from enhanced Markdown or, for blocks shown as HTML, from HTML. Every
other block is written back byte for byte.
"""
from __future__ import annotations

import difflib
from collections import Counter
import hashlib
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
from markdown_it import MarkdownIt

from mdit_py_plugins.attrs import attrs_plugin

from . import pagetext
from .blocks import EMBED_TAGS, INCLUDE_RE, MEDIA_TAGS, PLUGIN_TAGS, Block, ImageResolver, clean_embed
from .pagetext import EditError

DIFF_SIDE_LINES = 12
DIFF_SIDE_CHARS = 1200
DIFF_TOTAL_CHARS = 6000

KEEP_RE = re.compile(r"^[ \t]*<!--\s*kb:keep\s+(\S+?)\s*-->[ \t]*$", re.M)
REF_RE = re.compile(r"kb://(img|ext|upload)/([A-Za-z0-9]+)")
TOKEN_IMG_RE = re.compile(r"kb://(drawio|obj)/([A-Za-z0-9]+)")
MD_TOKEN_RE = re.compile(r"!\[[^\]\n]*\]\(kb://(drawio|obj)/([A-Za-z0-9]+)\)")
DROP_TAGS = {"script", "style", "iframe", "object", "embed", "form", "input", "button",
             "textarea", "select", "link", "meta", "base", "frame", "frameset", "svg", "math"}
URL_ATTRS = {"href", "src", "action", "formaction", "xlink:href", "data", "poster", "srcset"}

_md = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough").use(attrs_plugin)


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
PageVisible = Callable[[int], Awaitable[bool]]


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
UNSAFE_TAGS = DROP_TAGS - EMBED_TAGS - {"object", "embed"}
BAD_URL_RE = re.compile(r"\s*(javascript|vbscript|data:text)", re.I)
# Markdown link targets: markdown-it refuses these itself, but BookStack's renderer is its own
MD_BAD_LINK_RE = re.compile(r"\]\(\s*<?\s*((?:javascript|vbscript|data:text)[^)\s>]*)", re.I)


def soup_of(html: str) -> BeautifulSoup:
    return BeautifulSoup(f"<body>{html}</body>", "lxml")


def unsafe_parts(soup: BeautifulSoup, markdown: str = "") -> Counter:
    """Everything in the HTML (and Markdown link targets) that may not be written:
    scripts, styles, forms and the like, event handlers, srcdoc and javascript: addresses."""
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


def embed_addresses(soup: BeautifulSoup) -> list[str]:
    out = []
    for el in soup.body.find_all(list(EMBED_TAGS)):
        out += [el.get("src", ""), el.get("poster", "")] + [s.get("src", "") for s in el.find_all("source")]
    return [a.strip() for a in out if a and a.strip()]


def check_added(before: BeautifulSoup, after: BeautifulSoup, images: "Images",
                old_md: str = "", new_md: str = "") -> None:
    """Refuse a change that adds anything unsafe, an embed from a source off the
    allowed list, or an <object>/<embed>. What the page already has is left alone.
    Nothing is silently removed, so the confirmation shows what will be saved."""
    added = unsafe_parts(after, new_md) - unsafe_parts(before, old_md)
    if added:
        what = next(iter(added))[0]
        raise EditError("unsafe_html", f"the new content adds {what}; scripts, styles, forms, event handlers and "
                                       "javascript: links cannot be written to the knowledge base")
    old_addresses = set(embed_addresses(before))
    allowed = [*images.embed_sources, images.own_origin]
    for a in embed_addresses(after):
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


def strip_ids(html: str) -> str:
    """Drop bkmrk- ids from new content; the planner sets anchors itself."""
    soup = soup_of(html)
    for t in soup.body.find_all(id=re.compile(r"^bkmrk-")):
        del t.attrs["id"]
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


def check_embed(el: Tag, sources: list[str], own_origin: str) -> str:
    """Check and clean one new iframe, video or audio element: no event handlers,
    and every address on the allowed list (or on BookStack itself). Returns the
    cleaned element."""
    bad = unsafe_parts(soup_of(str(el)))
    if bad:
        raise EditError("unsafe_html", f"the new content adds {next(iter(bad))[0]}; event handlers cannot be "
                                       "written to the knowledge base")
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


def embed(content: str, sources: list[str], own_origin: str) -> str:
    """Check and clean HTML that is exactly one iframe, video or audio element."""
    el = _lone_embed(content)
    if el is None:
        raise EditError("format_mismatch", "an embed is exactly one <iframe>, <video> or <audio> element "
                                           "with nothing else around it")
    return check_embed(el, sources, own_origin)


def _rewrap(original: str, new: str) -> str:
    """A changed lone embed keeps the wrapper it was stored in (e.g. <p><iframe></p>)."""
    soup = soup_of(original)
    root = next((c for c in soup.body.children if isinstance(c, Tag)), None)
    target = root if root is None or root.name in EMBED_TAGS else root.find(list(EMBED_TAGS))
    el = _lone_embed(new)
    if root is None or target is None or el is None:
        return new
    if target is root:
        return new
    target.replace_with(el)
    return strip_ids(str(root))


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
                 uploads: set[str], page_html: str, embed_sources: list[str] = (), own_origin: str = "",
                 page_id: int = 0, page_visible: PageVisible | None = None):
        self.embed_sources, self.own_origin = list(embed_sources), own_origin
        self.page_id, self.page_visible = page_id, page_visible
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
BALANCE_TAGS = ("p", "div", "span", "table", "thead", "tbody", "tfoot", "tr", "td", "th", "ul", "ol", "li",
                "a", "strong", "em", "b", "i", "u", "s", "del", "mark", "sub", "sup", "code", "pre",
                "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "iframe", "video", "audio", "figure",
                "figcaption", "details", "summary")
CODE_RE = re.compile(r"^ {0,3}(```|~~~)[\s\S]*?^ {0,3}\1[^\n]*$|`[^`\n]*`", re.M)
BLOCK_ROOTS = {"p", "div", "figure"}


def check_balanced(text: str) -> None:
    """Refuse text whose HTML tags do not pair up (outside code), which would
    otherwise be repaired in ways nobody saw."""
    t = re.sub(r"""=\s*(?:"[^"]*"|'[^']*')""", '=""', CODE_RE.sub("", text))    # tags inside attribute values
    for name in BALANCE_TAGS:
        opens = len(re.findall(rf"<{name}(?=[\s>/])[^>]*(?<!/)>", t, re.I))
        closes = len(re.findall(rf"</{name}\s*>", t, re.I))
        if opens != closes:
            raise EditError("unbalanced_html", f"the new text has {opens} <{name}> and {closes} </{name}>; "
                                               "quote whole HTML elements, opening and closing tags together")


def _original(images: "Images", kind: str, key: str) -> str:
    r = images.resolver
    if kind == "drawio":
        if key in r.drawio:
            return r.drawio[key]
    elif key.isdigit() and 1 <= int(key) <= len(r.objects):
        return r.objects[int(key) - 1]
    raise EditError("unknown_token", f"kb://{kind}/{key} is not on this page; diagrams and embedded objects "
                                     "can be moved or removed, not made up")


def _swap_tokens(html: str, images: "Images") -> str:
    """Put each draw.io diagram and embedded object back exactly as it was stored."""
    soup = soup_of(html)
    for im in soup.body.find_all("img"):
        m = TOKEN_IMG_RE.fullmatch(im.get("src", ""))
        if not m:
            continue
        orig = BeautifulSoup(_original(images, m.group(1), m.group(2)), "lxml").body
        node = next(c for c in orig.children if isinstance(c, Tag))
        p = im.parent
        if (p is not None and p.name == "p" and p.parent is soup.body and node.name in BLOCK_ROOTS
                and [c for c in p.children if isinstance(c, Tag) or str(c).strip()] == [im]):
            p.replace_with(node)
        else:
            im.replace_with(node)
    html = "".join(str(c) for c in soup.body.children)
    # tokens inside raw HTML are plain text: swap those too
    return MD_TOKEN_RE.sub(lambda m: _original(images, m.group(1), m.group(2)), html)


def fix_embeds(els: list[str], images: "Images") -> list[str]:
    """Existing embeds go back as stored (a lone one with its wrapper); new ones
    are checked against the allowed sources and cleaned."""
    r = images.resolver
    out = []
    for h in els:
        lone_el = _lone_embed(h)
        if lone_el is not None and clean_embed(lone_el) in r.lone_embeds:
            out.append(r.lone_embeds[clean_embed(lone_el)])
            continue
        soup = soup_of(h)
        found = soup.body.find_all(list(EMBED_TAGS))
        if not found:
            out.append(h)
            continue
        for el in found:
            clean = clean_embed(el)
            if clean in r.embeds:
                rep = r.embeds[clean]
            else:
                rep = check_embed(el, images.embed_sources, images.own_origin)
            el.replace_with(BeautifulSoup(rep, "lxml").find(el.name))
        out.append("".join(str(c) for c in soup.body.children))
    return out


async def render(text: str, images: Images, as_html: bool = False) -> list[str]:
    """Page text (enhanced Markdown, or HTML for blocks shown as HTML) -> the
    top-level HTML elements to store."""
    check_balanced(text)
    html = text if as_html else _md.render(text)
    html = _swap_tokens(html, images)
    html = await images.check_html(strip_ids(html))
    return fix_embeds(_elements(html), images)


async def render_md(md: str, images: Images) -> tuple[list[str], str]:
    """New Markdown (create_page) -> top-level HTML elements, and the Markdown."""
    md = md.strip("\n")
    return await render(md, images), md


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


def text_diff(old: str, new: str) -> str:
    """Line diff: changed lines with - / +, one line of context, each hunk headed
    by the line number it starts at in the text as read."""
    a, b = pagetext.split_lines(old.rstrip("\n")), pagetext.split_lines(new.rstrip("\n"))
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


def _cap(text: str) -> str:
    if len(text) <= DIFF_TOTAL_CHARS:
        return text
    return text[:DIFF_TOTAL_CHARS].rsplit("\n", 1)[0] + "\n… (change too long, showing the first part only)"


# ---- atomic content ----------------------------------------------------------------
DRAWIO_ID_RE = re.compile(r"""drawio-diagram\s*=\s*["']?([^"'\s>]*)""", re.I)
HTML_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
MD_IMG_RE = re.compile(r"!\[[^\]\n]*\]\(\s*<?([^\s)>]+)[^)\n]*\)")
IMG_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']?([^"'\s>]+)""", re.I)


def _token_key(tok: str) -> tuple[str, str]:
    m = MD_TOKEN_RE.fullmatch(tok)
    if m:
        return m.group(1), m.group(2)
    if "drawio-diagram" in tok.lower():
        m = DRAWIO_ID_RE.search(tok)
        return "drawio", (m.group(1) if m else "") or "0"
    m = INCLUDE_RE.fullmatch(tok)
    if m:
        return "include", f"{m.group(1)}{m.group(2) or ''}"
    m = MD_IMG_RE.fullmatch(tok)
    if m:
        return "image", m.group(1)
    if tok.lower().startswith("<img"):
        m = IMG_SRC_RE.search(tok)
        return "image", m.group(1) if m else tok
    return "other", tok


def _label(tok: str) -> str:
    kind, key = _token_key(tok)
    if kind == "drawio":
        m = re.match(r"!\[draw\.io: ([^\]]*)\]", tok)
        return f"draw.io diagram {m.group(1)!r}" if m else "a draw.io diagram"
    if kind == "obj":
        return f"embedded object kb://obj/{key}"
    if kind == "include":
        return f"page include {{{{@{key}}}}}"
    if kind == "image":
        return f"image {key if len(key) <= 70 else '…' + key[-67:]}"
    t = " ".join(tok.split())
    return t if len(t) <= 80 else t[:77] + "…"


async def check_tokens(before: str, after: str, images: Images) -> list[str]:
    """Atomic content may be moved or removed. Refuse new or copied draw.io
    diagrams and embedded objects, tokens that were never on the page, and
    includes of pages the caller cannot see. Returns what the change removes."""
    def tokens(text):
        found = [m.group(0) for m in pagetext.TOKEN_RE.finditer(text)]
        rest = CODE_RE.sub("", pagetext.TOKEN_RE.sub("", text))
        return found + [m.group(0) for m in MD_IMG_RE.finditer(rest)] + HTML_IMG_TAG_RE.findall(rest)
    old = Counter(_token_key(t) for t in tokens(before))
    new = Counter(_token_key(t) for t in tokens(after))
    for (kind, key), n in (new - old).items():
        if kind == "drawio":
            if MD_TOKEN_RE.search(after) and key not in images.resolver.drawio and ("drawio", key) not in old:
                raise EditError("unknown_token", f"kb://drawio/{key} is not on this page; diagrams can be moved "
                                                 "or removed, not made up")
            raise EditError("drawio_not_allowed", "a draw.io diagram can be moved or removed, not added or copied; "
                                                  "draw new diagrams in BookStack")
        if kind == "obj":
            _original(images, "obj", key)
            raise EditError("embed_not_allowed", "an embedded object can be moved or removed, not copied; <object> "
                                                 "and <embed> cannot be added")
        if kind == "include":
            pid = int(re.match(r"\d+", key).group(0))
            if pid == images.page_id:
                raise EditError("include_not_visible", "a page cannot include itself")
            if images.page_visible is not None and not await images.page_visible(pid):
                raise EditError("include_not_visible", f"{{{{@{key}}}}}: page {pid} does not exist or you cannot "
                                                       "see it, so it cannot be included")
    removed: list[str] = []
    gone = old - new
    for t in tokens(before):
        k = _token_key(t)
        if gone[k] > 0:
            gone[k] -= 1
            removed.append(_label(t))
    return removed


def _finish(page: dict, before_html: str, after_html: str, diff: str, removed: list[str], stats: dict,
            images: Images, editor: str = "wysiwyg", markdown: str | None = None,
            old_src: str = "", new_src: str = "") -> Plan:
    check_added(soup_of(before_html), soup_of(after_html), images, old_src, new_src)
    if removed:
        diff = "Removes: " + "; ".join(removed) + "\n\n" + diff
    if editor == "markdown":
        return Plan(page["id"], "markdown", None, markdown, _cap(diff), stats, images.used_uploads)
    return Plan(page["id"], "wysiwyg", after_html, None, _cap(diff), stats, images.used_uploads)


# ---- block pages: build the page from edited page text -------------------------------
@dataclass
class Op:
    op: str                     # str_replace | insert
    old: str | None = None      # str_replace: exact, unique text of the page as read
    new: str | None = None
    line: int | None = None     # insert: after this line of the page text (0 = top)
    content: str | None = None  # insert: the new lines


async def _build(page: dict, blocks: list[Block], units: list[pagetext.Unit], images: Images,
                 diff: str) -> Plan:
    before_text = pagetext.joined(pagetext.units_of(blocks))
    after_text = pagetext.joined(units)
    removed = await check_tokens(before_text, after_text, images)
    segs = segments(page, blocks)
    seg_of = {id(s.block): k for k, s in enumerate(segs) if s.block is not None}

    rendered: dict[int, list[str]] = {}
    for u in units:
        if u.dirty and not u.gone:
            as_html = bool(u.blocks) and all(b.is_html for b in u.blocks) and u.text.lstrip().startswith("<")
            els = await render(u.text, images, as_html)
            if len(u.blocks) == 1 and u.blocks[0].type == "media" and len(els) == 1 and _lone_embed(els[0]):
                els = [_rewrap(segs[seg_of[id(u.blocks[0])]].html, els[0])]
            if not els:
                u.gone = True
            else:
                rendered[id(u)] = els

    # anchors: rebuilt content keeps the anchor of the block it came from, so citations still land
    pool = {}
    for u in units:
        if u.dirty:
            for b in u.blocks:
                if b.anchor:
                    pool[b.anchor] = (strip_ids(segs[seg_of[id(b)]].html), b.text)
    slots = [(u, j) for u in units for j in range(len(rendered.get(id(u), [])))]
    given: dict[tuple[int, int], str] = {}
    used: set[str] = set()

    def give(test):
        for u, j in slots:
            if (id(u), j) in given:
                continue
            h = rendered[id(u)][j]
            a = next((a for a, v in pool.items() if a not in used and test(u, j, h, v)), None)
            if a:
                given[(id(u), j)] = a
                used.add(a)
    give(lambda u, j, h, v: v[0] == h)
    give(lambda u, j, h, v: bool(v[1]) and v[1] == text_of(h))
    for u, j in slots:      # an edited block keeps its anchor: the most similar block of the run it came from
        if (id(u), j) in given:
            continue
        t = text_of(rendered[id(u)][j])
        scored = [(difflib.SequenceMatcher(None, b.text, t, autojunk=False).ratio(), b.anchor) for b in u.blocks
                  if b.anchor in pool and b.anchor not in used and b.text]
        best = max(scored, default=(0, ""))
        if best[1] and (best[0] >= 0.5 or (len(u.blocks) == 1 and j == 0)):
            given[(id(u), j)] = best[1]
            used.add(best[1])
    for (uid, j), a in given.items():
        els = rendered[uid]
        els[j] = _set_anchor(els[j], a)

    # assemble: untouched nodes stay byte for byte; a rebuilt run takes the place of its blocks
    owner: dict[int, pagetext.Unit] = {}
    first_of: dict[int, int] = {}
    for u in units:
        if u.dirty and u.blocks:
            ks = [seg_of[id(b)] for b in u.blocks]
            for k in range(min(ks), max(ks) + 1):
                owner[k] = u
            first_of[id(u)] = min(ks)
    after_seg: dict[int, list[pagetext.Unit]] = {}
    last = -1
    for u in units:
        if u.blocks:
            last = max(seg_of[id(b)] for b in u.blocks)
        elif id(u) in rendered:
            after_seg.setdefault(last, []).append(u)
    out: list[str] = ["\n".join(rendered[id(u)]) + "\n" for u in after_seg.get(-1, [])]
    for k, s in enumerate(segs):
        u = owner.get(k)
        if u is None:
            out.append(s.html)
        elif first_of[id(u)] == k and id(u) in rendered:
            out.append("\n".join(rendered[id(u)]) + "\n")
        out += ["\n".join(rendered[id(n)]) + "\n" for n in after_seg.get(k, [])]
    html = "".join(out)

    anchors = {b.anchor for b in blocks if b.anchor}
    stats = {"blocks_before": len(blocks),
             "blocks_rebuilt": sum(len(u.blocks) for u in units if u.dirty),
             "blocks_added": sum(1 for u in units if u.dirty and not u.blocks and not u.gone),
             "anchors_lost": len(anchors - set(re.findall(r'id="(bkmrk-[^"]+)"', html)))}
    return _finish(page, page.get("raw_html") or page.get("html") or "", html, diff, removed, stats, images,
                   old_src=before_text, new_src=after_text)


async def plan_edit(page: dict, blocks: list[Block], ops: list[Op], images: Images) -> Plan:
    if not ops:
        raise EditError("no_ops", "pass at least one op")
    units = pagetext.units_of(blocks)
    before = pagetext.joined(units)
    for i, op in enumerate(ops, 1):
        if op.op == "str_replace":
            if not op.old or op.new is None:
                raise EditError("bad_op", f"op {i}: str_replace needs old (not empty) and new")
            pagetext.apply_str_replace(units, op.old, op.new, i)
        elif op.op == "insert":
            if op.line is None:
                raise EditError("bad_op", f"op {i}: insert needs line (insert after that line; 0 = top of the page)")
            if not op.content or not op.content.strip():
                raise EditError("bad_op", f"op {i}: insert needs content")
            pagetext.apply_insert(units, op.line, op.content, i)
        else:
            raise EditError("bad_op", f"op {i}: unknown op {op.op}; use str_replace (new \"\" removes text) "
                                      "or insert with line")
    return await _build(page, blocks, units, images, text_diff(before, pagetext.joined(units)))


async def plan_replace(page: dict, blocks: list[Block], content: str, images: Images) -> Plan:
    """The whole new page text. Lines like <!-- kb:keep p12#bkmrk-x --> stand for
    that block as it is. The change is applied as the line diff between the old
    and new text, so blocks whose lines are unchanged are written back as they are."""
    if not content.strip():
        raise EditError("bad_op", "the new content is empty")
    left = list(blocks)

    def keep(m):
        b = next((b for b in left if b.src == m.group(1)), None)
        if b is None:
            raise EditError("block_not_found", f"<!-- kb:keep {m.group(1)} -->: no such block on this revision, "
                                               "or it is kept twice; use the src from read_page")
        left.remove(b)
        return b.content
    new_text = KEEP_RE.sub(keep, content).strip("\n")

    units = pagetext.units_of(blocks)
    old_text = pagetext.joined(units)
    a = (old_text + "\n").splitlines(keepends=True)
    b = (new_text + "\n").splitlines(keepends=True)
    starts = [0]
    for ln in a:
        starts.append(starts[-1] + len(ln))
    ops = [o for o in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if o[0] != "equal"]
    for _, i1, i2, j1, j2 in reversed(ops):     # last first, so earlier offsets stay valid
        x, y = starts[i1], starts[i2]
        rep = "".join(b[j1:j2])
        if y > len(old_text):                   # the change reaches the end of the text
            y = len(old_text)
            rep = rep[:-1] if rep.endswith("\n") else rep
            if x == y and x == len(old_text) and old_text:
                rep = "\n" + rep
        pagetext.splice(units, x, y, rep)
    if not pagetext.joined(units).strip():
        raise EditError("bad_op", "the new content is empty")
    return await _build(page, blocks, units, images, text_diff(old_text, new_text))


# ---- create_page --------------------------------------------------------------------
async def plan_create(markdown: str, images: Images) -> tuple[str, str]:
    """Returns (html to create the page with, diff preview)."""
    els, markdown = await render_md(markdown, images)
    if not els:
        raise EditError("bad_op", "the page content is empty")
    check_added(soup_of(""), soup_of("".join(els)), images, "", markdown)
    return "".join(els), "\n".join(_side("+ ", markdown)).strip()


def fill_uploads(text: str, urls: dict[str, str]) -> str:
    for key, url in urls.items():
        text = text.replace(f"kb://upload/{key}", url)
    return text
