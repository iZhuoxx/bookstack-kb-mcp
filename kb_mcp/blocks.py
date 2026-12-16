"""Turn a BookStack page into anchored blocks and the page text the model edits.

Every top-level element of BookStack page HTML carries a `bkmrk-` id. Each
becomes one block with a stable `src` handle (p{page}#{anchor}) and a type
that says how it is shown in the page text:

  heading  h1-h6, as enhanced Markdown (or HTML if Markdown would lose something)
  md       content that survives an enhanced-Markdown round trip unchanged
  html     anything Markdown would lose (callouts, merged cells, layout styles...)
  image    a paragraph holding only an image, shown as ![alt](kb://img/N)
  drawio   a draw.io diagram, shown as the token ![draw.io: ...](kb://drawio/N)
  include  a {{@id#anchor}} page include
  media    an iframe / video / audio alone in its paragraph, shown as cleaned HTML;
           an <object>/<embed> alone, shown as the token ![embedded object](kb://obj/N)

Enhanced Markdown is CommonMark + GFM tables and strikethrough, plus the inline
forms BookStack's editor writes: <u>, <mark>, <sub>, <sup>, <span style="color:..."
or "background-color:...">, and link attributes as [text](url){target="_blank"}.

The type is information only: every block can be edited. Diagrams, objects,
includes, images and embeds are atomic tokens in the page text (see pagetext.py).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict, field
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
from markdown_it import MarkdownIt
from markdownify import MarkdownConverter
from mdit_py_plugins.attrs import attrs_plugin

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
MEDIA_TAGS = {"iframe", "video", "audio", "embed", "object"}
EMBED_TAGS = {"iframe", "video", "audio"}           # media an edit may write
PLUGIN_TAGS = {"object", "embed"}                    # media kept as tokens, never written new
# attributes an embed keeps; everything else (event handlers, styles, srcdoc...) is dropped
EMBED_ATTRS = {
    "iframe": {"src", "width", "height", "title", "allow", "allowfullscreen", "frameborder", "loading",
               "referrerpolicy"},
    "video": {"src", "width", "height", "controls", "poster", "preload", "loop", "muted", "playsinline"},
    "audio": {"src", "controls", "preload", "loop", "muted"},
    "source": {"src", "type"},
}
# tags enhanced Markdown can represent
MD_TAGS = {"p", "br", "strong", "b", "em", "i", "code", "pre", "a", "img", "ul", "ol", "li",
           "blockquote", "hr", "table", "thead", "tbody", "tr", "th", "td", "del", "s",
           "h1", "h2", "h3", "h4", "h5", "h6", "span", "u", "mark", "sub", "sup"}
MD_ATTRS = {"id", "href", "src", "alt", "title", "start", "target", "rel", "style"}
STYLE_PROPS = {"color", "background-color"}          # the only styles Markdown keeps (on <span>)
LINK_ATTRS = ("target", "rel")
INCLUDE_RE = re.compile(r"\{\{@\s*(\d+)(#[^}]+)?\s*\}\}")

_md = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough").use(attrs_plugin)


@dataclass
class Block:
    id: str            # b1, b2 ... position among top-level elements (internal; not shown to the model)
    src: str           # stable citation handle p{page}#{anchor}
    anchor: str
    type: str
    content: str       # what the model reads in the page text (Markdown, or HTML for html blocks)
    text: str          # plain text, for search and citation checks

    @property
    def is_html(self) -> bool:
        """Shown (and rebuilt) as HTML rather than Markdown."""
        return self.type == "html" or (self.type == "heading" and self.content.lstrip().startswith("<"))

    def public(self) -> dict:
        d = asdict(self)
        for k in ("id", "text", "anchor"):
            d.pop(k)
        return d


def style_ok(style: str) -> str | None:
    """A span style Markdown keeps (only color / background-color), normalised; None otherwise."""
    decls = [d.strip() for d in (style or "").split(";") if d.strip()]
    out = []
    for d in decls:
        if ":" not in d:
            return None
        k, v = (x.strip() for x in d.split(":", 1))
        k = k.lower()
        if k not in STYLE_PROPS or not v or '"' in v:
            return None
        out.append(f"{k}: {v}")
    return "; ".join(out) + ";" if out else None


class _Converter(MarkdownConverter):
    def convert_span(self, el, text, *args, **kw):  # only a colour survives; other spans carry no meaning
        style = style_ok(el.get("style", ""))
        return f'<span style="{style}">{text}</span>' if style and text else text

    def _inline(tag):
        def conv(self, el, text, *args, **kw):
            return f"<{tag}>{text}</{tag}>" if text else ""
        return conv

    convert_u = _inline("u")
    convert_mark = _inline("mark")
    convert_sub = _inline("sub")
    convert_sup = _inline("sup")

    def convert_a(self, el, text, *args, **kw):
        extra = [(a, el.get(a)) for a in LINK_ATTRS if el.get(a)]
        if not extra:
            return super().convert_a(el, text, *args, **kw)
        href = el.get("href") or ""
        title = el.get("title")
        title_part = f' "{title}"' if title else ""
        attrs = " ".join(f'{a}="{" ".join(v) if isinstance(v, list) else v}"' for a, v in extra)
        return f"[{text}]({href}{title_part}){{{attrs}}}"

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
    md = _Converter(heading_style="ATX", bullets="-").convert(html)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def _attr_sig(node: Tag) -> str:
    """The attributes a Markdown round trip must keep, normalised."""
    keep = []
    if node.name == "a":
        for a in ("href", "title", *LINK_ATTRS):
            v = node.get(a)
            if v:
                v = " ".join(v) if isinstance(v, list) else v
                keep.append(f"{a}={unquote(v) if a == 'href' else v}")
    elif node.name == "img":
        for a in ("src", "alt", "title"):
            v = node.get(a)
            if v:
                keep.append(f"{a}={unquote(v) if a == 'src' else v}")
    elif node.name == "span":
        keep.append(f"style={style_ok(node.get('style', '')) or ''}")
    elif node.name == "ol" and node.get("start") not in (None, "1"):
        keep.append(f"start={node.get('start')}")
    return ",".join(keep)


def _signature(html: str) -> list[tuple[str, str]]:
    """Tag sequence (with the attributes that matter) + normalised text, used to
    test a Markdown round trip."""
    soup = BeautifulSoup(f"<div>{html}</div>", "lxml")
    sig: list[tuple[str, str]] = []
    for node in soup.div.descendants:
        if isinstance(node, Tag):
            if node.name in ("thead", "tbody") or (node.name == "span" and not node.get("style")):
                continue
            name = {"b": "strong", "i": "em", "s": "del"}.get(node.name, node.name)
            sig.append(("<", f"{name}[{_attr_sig(node)}]"))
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
        if "style" in node.attrs and (node.name != "span" or style_ok(node.get("style")) is None):
            return False
        if any(a in node.attrs for a in LINK_ATTRS) and node.name != "a":
            return False
        if node.name in ("td", "th") and (node.get("colspan") or node.get("rowspan")):
            return False
    html = str(el)
    return _signature(html) == _signature(_md.render(_to_markdown(html)))


class ImageResolver:
    """Map image URLs in page HTML to kb://img/{gallery id} references.
    Images not in the gallery (external links) become kb://ext/{n}.

    Also remembers the page's atomic content so an edit can put it back exactly:
    draw.io diagrams (kb://drawio/{diagram id}), <object>/<embed> elements
    (kb://obj/{n}) and iframe/video/audio embeds (by their cleaned HTML)."""

    def __init__(self, gallery: list[dict]):
        self.by_file: dict[str, dict] = {}
        for img in gallery:
            name = (img.get("path") or img.get("url") or "").rsplit("/", 1)[-1]
            if name:
                self.by_file[name] = img
        self.external: list[str] = []
        self.drawio: dict[str, str] = {}            # diagram id -> original element HTML
        self.objects: list[str] = []                # original <object>/<embed> HTML, kb://obj/{index+1}
        self.embeds: dict[str, str] = {}            # cleaned embed HTML -> original element HTML
        self.lone_embeds: dict[str, str] = {}       # cleaned embed HTML -> original top-level element HTML

    def ref(self, src: str) -> str:
        name = urlparse(src).path.rsplit("/", 1)[-1]
        img = self.by_file.get(name)
        if img:
            return f"kb://img/{img['id']}"
        if src not in self.external:
            self.external.append(src)
        return f"kb://ext/{self.external.index(src) + 1}"

    def drawio_token(self, el: Tag) -> str:
        did = str(el.get("drawio-diagram") or "").strip() or "0"
        self.drawio.setdefault(did, str(el))
        img = el if el.name == "img" else el.find("img")
        label = " ".join(((img.get("alt") if img is not None else "") or "").split()) or "diagram"
        return f"![draw.io: {label}](kb://drawio/{did})"

    def object_token(self, el: Tag) -> str:
        html = str(el)
        if html not in self.objects:
            self.objects.append(html)
        return f"![embedded {el.name}](kb://obj/{self.objects.index(html) + 1})"


def _only_image(el: Tag) -> Tag | None:
    imgs = el.find_all("img")
    if len(imgs) != 1 or el.get_text(strip=True):
        return None
    return imgs[0]


def _meaningful(el: Tag) -> list:
    return [c for c in el.children if isinstance(c, Tag) or str(c).strip()]


def lone(el: Tag, test) -> Tag | None:
    """el itself, or its only child (a <p>/<div> holding just that element), if test(it)."""
    if test(el):
        return el
    kids = _meaningful(el)
    if el.name in ("p", "div") and len(kids) == 1 and isinstance(kids[0], Tag) and test(kids[0]):
        return kids[0]
    return None


def _is_drawio(t: Tag) -> bool:
    return t.has_attr("drawio-diagram")


def clean_embed(el: Tag) -> str:
    """An iframe/video/audio element as HTML with only the EMBED_ATTRS attributes
    and <source> children: what the model reads and edits for an embed."""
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


def _tokenize(el: Tag, resolver: ImageResolver) -> None:
    """Replace atomic content inside el (in place) with its page-text form:
    diagrams and objects by tokens, embeds by their cleaned HTML."""
    for d in el.find_all(attrs={"drawio-diagram": True}):
        d.replace_with(NavigableString(resolver.drawio_token(d)))
    for m in el.find_all(list(PLUGIN_TAGS)):
        if m.parent is not None:
            m.replace_with(NavigableString(resolver.object_token(m)))
    for m in el.find_all(list(EMBED_TAGS)):
        clean = clean_embed(m)
        resolver.embeds.setdefault(clean, str(m))
        m.replace_with(BeautifulSoup(clean, "lxml").find(m.name))


def _strip_ids(el: Tag) -> Tag:
    for t in [el, *el.find_all(True)]:
        if t.get("id", "").startswith("bkmrk-"):
            del t["id"]
    return el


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

        def add(btype: str, content: str, plain: str = text):
            blocks.append(Block(bid, src, anchor, btype, content, plain))

        d = lone(el, _is_drawio)
        if d is not None:
            resolver.drawio.setdefault(str(d.get("drawio-diagram") or "").strip() or "0", str(el))
            token = resolver.drawio_token(d)
            add("drawio", token, text or "draw.io diagram")
            continue
        m = lone(el, lambda t: t.name in MEDIA_TAGS)
        if m is not None:
            if m.name in EMBED_TAGS:
                clean = clean_embed(m)
                resolver.embeds.setdefault(clean, str(m))
                resolver.lone_embeds.setdefault(clean, str(el))
                add("media", clean, text or f"embedded {m.name}")
            else:   # <embed>/<object>: plugin content, kept as a token
                add("media", resolver.object_token(m), text or f"embedded {m.name}")
            continue
        if INCLUDE_RE.search(text) and INCLUDE_RE.sub("", text).strip() == "" and not el.find(True):
            add("include", text)
            continue
        img = _only_image(el)
        if img is not None and not el.find(list(MEDIA_TAGS)) and not el.find(attrs={"drawio-diagram": True}):
            alt = img.get("alt") or ""
            add("image", f"![{alt}]({resolver.ref(img.get('src', ''))})", alt or "image")
            continue
        has_atomic = el.find(list(MEDIA_TAGS)) is not None or el.find(attrs={"drawio-diagram": True}) is not None
        if not text and not el.find("img") and not has_atomic:
            continue  # empty paragraph
        # rewrite image sources to kb:// refs before showing the block
        for im in el.find_all("img"):
            if im.find_parent(attrs={"drawio-diagram": True}) is not None or im.has_attr("drawio-diagram"):
                continue
            im["src"] = resolver.ref(im.get("src", ""))
            if im.parent and im.parent.name == "a":
                im.parent.unwrap()      # BookStack wraps images in a link to the original
        if not has_atomic and _is_markdown_safe(el):
            add("heading" if el.name in HEADINGS else "md", _to_markdown(str(el)))
            continue
        clean = _strip_ids(BeautifulSoup(str(el), "lxml").find(el.name))
        _tokenize(clean, resolver)
        add("heading" if el.name in HEADINGS else "html", str(clean))
    return blocks, resolver


def heading_level(block: Block) -> int | None:
    if block.type != "heading":
        return None
    c = block.content.lstrip()
    if c.startswith("<"):
        m = re.match(r"<h([1-6])\b", c, re.I)
        return int(m.group(1)) if m else None
    return len(c) - len(c.lstrip("#"))
