"""Turn a BookStack page into typed, anchored blocks.

Every top-level element of BookStack page HTML carries a `bkmrk-` id. Each
becomes one block with a stable `src` handle (p{page}#{anchor}) and a type:

  heading  h1-h6, shown as Markdown
  md       content that survives a Markdown round trip unchanged
  html     anything Markdown would lose (callouts, merged cells, styles...)
  image    a paragraph holding only an image, shown as ![alt](kb://img/N)
  drawio   a draw.io diagram (read-only)
  include  a {{@id#anchor}} page include (read-only)
  media    an iframe / video / audio embed, shown as its cleaned HTML
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from urllib.parse import urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
from markdown_it import MarkdownIt
from markdownify import MarkdownConverter

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
MEDIA_TAGS = {"iframe", "video", "audio", "embed", "object"}
EMBED_TAGS = {"iframe", "video", "audio"}           # media an edit may write
# attributes an embed keeps; everything else (event handlers, styles, srcdoc...) is dropped
EMBED_ATTRS = {
    "iframe": {"src", "width", "height", "title", "allow", "allowfullscreen", "frameborder", "loading",
               "referrerpolicy"},
    "video": {"src", "width", "height", "controls", "poster", "preload", "loop", "muted", "playsinline"},
    "audio": {"src", "controls", "preload", "loop", "muted"},
    "source": {"src", "type"},
}
# tags Markdown (CommonMark + GFM tables) can represent
MD_TAGS = {"p", "br", "strong", "b", "em", "i", "code", "pre", "a", "img", "ul", "ol", "li",
           "blockquote", "hr", "table", "thead", "tbody", "tr", "th", "td", "del", "s",
           "h1", "h2", "h3", "h4", "h5", "h6", "span"}
MD_ATTRS = {"id", "href", "src", "alt", "title", "start", "target", "rel"}
INCLUDE_RE = re.compile(r"\{\{@\s*\d+(#[^}]+)?\s*\}\}")

_md = MarkdownIt("commonmark").enable("table").enable("strikethrough")


@dataclass
class Block:
    id: str            # b1, b2 ... position among top-level elements (current revision only)
    src: str           # stable citation handle p{page}#{anchor}
    anchor: str
    type: str
    editable: bool
    content: str       # what the model reads (Markdown, or HTML for html blocks)
    text: str          # plain text, for search and citation checks

    def public(self) -> dict:
        d = asdict(self)
        d.pop("text")
        d.pop("anchor")
        return d


class _Converter(MarkdownConverter):
    def convert_span(self, el, text, *args, **kw):  # spans carry no meaning in md
        return text

    def convert_pre(self, el, text, *args, **kw):    # keep the code language
        code = el.find("code")
        lang = ""
        if code is not None:
            for c in code.get("class", []):
                if c.startswith("language-"):
                    lang = c[9:]
        body = el.get_text()
        return f"\n\n```{lang}\n{body.rstrip()}\n```\n\n"


def _to_markdown(html: str) -> str:
    md = _Converter(heading_style="ATX", bullets="-", strip=["span"]).convert(html)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def _signature(html: str) -> list[tuple[str, str]]:
    """Tag sequence + normalised text, used to test a Markdown round trip."""
    soup = BeautifulSoup(f"<div>{html}</div>", "lxml")
    sig: list[tuple[str, str]] = []
    for node in soup.div.descendants:
        if isinstance(node, Tag):
            if node.name in ("span", "thead", "tbody"):
                continue
            name = {"b": "strong", "i": "em", "s": "del"}.get(node.name, node.name)
            sig.append(("<", name))
        elif isinstance(node, NavigableString):
            t = " ".join(str(node).split())
            if t:
                sig.append(("t", t))
    # merge adjacent text pieces
    out: list[tuple[str, str]] = []
    for k, v in sig:
        if out and k == "t" and out[-1][0] == "t":
            out[-1] = ("t", out[-1][1] + " " + v)
        else:
            out.append((k, v))
    return out


def _is_markdown_safe(el: Tag) -> bool:
    for node in [el, *el.find_all(True)]:
        if node.name not in MD_TAGS:
            return False
        extra = set(node.attrs) - MD_ATTRS
        if node.name == "code" and all(c.startswith("language-") for c in node.get("class", [])):
            extra.discard("class")
        if extra:
            return False
        if node.name in ("td", "th") and (node.get("colspan") or node.get("rowspan")):
            return False
    html = str(el)
    return _signature(html) == _signature(_md.render(_to_markdown(html)))


class ImageResolver:
    """Map image URLs in page HTML to kb://img/{gallery id} references.
    Images not in the gallery (external links) become kb://ext/{n}."""

    def __init__(self, gallery: list[dict]):
        self.by_file: dict[str, dict] = {}
        for img in gallery:
            name = (img.get("path") or img.get("url") or "").rsplit("/", 1)[-1]
            if name:
                self.by_file[name] = img
        self.external: list[str] = []

    def ref(self, src: str) -> str:
        name = urlparse(src).path.rsplit("/", 1)[-1]
        img = self.by_file.get(name)
        if img:
            return f"kb://img/{img['id']}"
        if src not in self.external:
            self.external.append(src)
        return f"kb://ext/{self.external.index(src) + 1}"


def _only_image(el: Tag) -> Tag | None:
    imgs = el.find_all("img")
    if len(imgs) != 1 or el.get_text(strip=True):
        return None
    return imgs[0]


def clean_embed(el: Tag) -> str:
    """An iframe/video/audio element as HTML with only the EMBED_ATTRS attributes
    and <source> children: what the model reads and edits for a media block."""
    soup = BeautifulSoup("", "lxml")
    out = soup.new_tag(el.name)
    for a in sorted(EMBED_ATTRS[el.name] & set(el.attrs)):
        v = el.attrs[a]
        out[a] = " ".join(v) if isinstance(v, list) else v
    if el.name in ("video", "audio"):
        for s in el.find_all("source"):
            src = soup.new_tag("source")
            for a in sorted(EMBED_ATTRS["source"] & set(s.attrs)):
                src[a] = s.attrs[a]
            out.append(src)
    return str(out)


def page_blocks(page: dict, gallery: list[dict] | None = None) -> tuple[list[Block], ImageResolver]:
    """page = JSON from GET /api/pages/{id}. Uses raw_html: `html` has
    {{@ }} includes already expanded, which would duplicate other pages."""
    html = page.get("raw_html") or page.get("html") or ""
    resolver = ImageResolver(gallery or [])
    soup = BeautifulSoup(f"<body>{html}</body>", "lxml")
    pid = page["id"]
    blocks: list[Block] = []
    position = 0
    for node in soup.body.children:
        if isinstance(node, NavigableString):
            if str(node).strip():
                position += 1   # stray text: BookStack wraps it on save; skip
            continue
        if not isinstance(node, Tag):
            continue
        position += 1
        el = node
        anchor = el.get("id", "")
        text = " ".join(el.get_text(" ", strip=True).split())
        bid = f"b{position}"
        src = f"p{pid}#{anchor}" if anchor else f"p{pid}"

        def add(btype: str, editable: bool, content: str, plain: str = text):
            blocks.append(Block(bid, src, anchor, btype, editable, content, plain))

        drawio = el if el.has_attr("drawio-diagram") else el.find(attrs={"drawio-diagram": True})
        if drawio is not None:
            img_id = drawio.get("drawio-diagram")
            add("drawio", False, f"[draw.io diagram](kb://img/{img_id})", text or "draw.io diagram")
            continue
        if el.name in MEDIA_TAGS or el.find(list(MEDIA_TAGS)):
            m = el if el.name in MEDIA_TAGS else el.find(list(MEDIA_TAGS))
            if m.name in EMBED_TAGS:
                add("media", True, clean_embed(m), text or f"embedded {m.name}")
            else:   # <embed>/<object>: plugin content, never written by an edit
                add("media", False, f"[embedded {m.name}: {m.get('src') or m.get('data') or ''}]",
                    text or f"embedded {m.name}")
            continue
        if INCLUDE_RE.search(text) and INCLUDE_RE.sub("", text).strip() == "":
            add("include", False, text)
            continue
        img = _only_image(el)
        if img is not None:
            alt = img.get("alt") or ""
            add("image", True, f"![{alt}]({resolver.ref(img.get('src', ''))})", alt or "image")
            continue
        if not text and not el.find("img"):
            continue  # empty paragraph
        # rewrite image sources to kb:// refs before showing the block
        for im in el.find_all("img"):
            im["src"] = resolver.ref(im.get("src", ""))
            if im.parent and im.parent.name == "a":
                im.parent.unwrap()      # BookStack wraps images in a link to the original
        if el.name in HEADINGS:
            level = int(el.name[1])
            add("heading", True, "#" * level + " " + text)
        elif _is_markdown_safe(el):
            add("md", True, _to_markdown(str(el)))
        else:
            clean = BeautifulSoup(str(el), "lxml").find(el.name)
            for t in [clean, *clean.find_all(True)]:
                if t.get("id", "").startswith("bkmrk-"):
                    del t["id"]
            add("html", True, str(clean))
    return blocks, resolver


def heading_level(block: Block) -> int | None:
    if block.type != "heading":
        return None
    return len(block.content) - len(block.content.lstrip("#"))
