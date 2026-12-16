"""Model-agnostic citations:
the model names the page (or a search passage's `src` handle) and writes
<cite src="..." q="exact quote">claim</cite>, the server verifies the quote
against the live page and turns it into a citation object."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

PROTOCOL = """\
Answer only from the knowledge base sources you were given. Every sentence that
relies on a source must be wrapped in a cite tag:

  <cite src="SRC" q="EXACT QUOTE">your sentence</cite>

Rules:
- src: p and the page id, e.g. p12 (a page you read with read_page), or the src of
  a kb_search passage exactly, e.g. p12#bkmrk-backup-steps.
- q: a short passage (under 120 characters) copied word for word from that page.
  Never paraphrase inside q. Use ... only to skip words inside one paragraph.
- A sentence may carry several cite tags; do not nest them.
- Do not cite anything that is not in the sources. If the sources do not answer
  the question, say so plainly.
- Write normal prose around the tags; the server replaces each tag with a
  numbered reference and drops any quote it cannot find in the source."""

_TAG = re.compile(r"<cite\b([^>]*)>(.*?)</cite>", re.S | re.I)
_ATTR = re.compile(r'(\w+)\s*=\s*("([^"]*)"|\'([^\']*)\')')
_LINK = re.compile(r"\]\([^)]*\)")
_MARKUP = re.compile(r"[*_`#>|~\[\]]")


def normalise(text: str) -> str:
    text = html.unescape(text)
    text = _LINK.sub("]", text)
    text = _MARKUP.sub(" ", text)
    text = text.replace("“", '"').replace("”", '"').replace("’", "'")
    return " ".join(text.split()).casefold()


def quote_in(quote: str, *haystacks: str) -> bool:
    parts = [normalise(p) for p in re.split(r"\.\.\.|…", quote) if p.strip()]
    if not parts:
        return False
    for hay in haystacks:
        h = normalise(hay)
        pos, ok = 0, True
        for p in parts:
            i = h.find(p, pos)
            if i < 0:
                ok = False
                break
            pos = i + len(p)
        if ok:
            return True
    return False


@dataclass
class CiteTag:
    src: str
    quote: str
    claim: str
    start: int
    end: int


def parse(answer: str) -> list[CiteTag]:
    tags = []
    for m in _TAG.finditer(answer):
        attrs = {a.group(1).lower(): html.unescape(a.group(3) if a.group(3) is not None else a.group(4))
                 for a in _ATTR.finditer(m.group(1))}
        tags.append(CiteTag(attrs.get("src", "").strip(), attrs.get("q", "").strip(),
                            m.group(2), m.start(), m.end()))
    return tags


def split_src(src: str) -> tuple[int, str] | None:
    m = re.fullmatch(r"p(\d+)(?:#(.+))?", src)
    if not m:
        return None
    return int(m.group(1)), m.group(2) or ""


@dataclass
class Resolved:
    text: str
    citations: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"text": self.text, "citations": self.citations, "rejected": self.rejected,
                "references_markdown": "\n".join(
                    f"[{c['n']}] [{c['page_name']}]({c['url']}) - \"{c['quote']}\""
                    for c in self.citations)}


async def resolve(answer: str, load_page) -> Resolved:
    """load_page(page_id) -> (page_meta dict, blocks list) using the CALLER's
    BookStack token, or raises if the caller may not see it."""
    tags = parse(answer)
    pages: dict[int, tuple[dict, list] | Exception] = {}
    for t in tags:
        ps = split_src(t.src)
        if ps and ps[0] not in pages:
            try:
                pages[ps[0]] = await load_page(ps[0])
            except Exception as e:      # not found or not visible to this caller
                pages[ps[0]] = e
    out: list[str] = []
    cursor = 0
    numbers: dict[tuple[str, str], int] = {}
    res = Resolved("")
    for t in tags:
        out.append(answer[cursor:t.start])
        cursor = t.end
        claim = t.claim.strip()
        reason = None
        block = None
        ps = split_src(t.src)
        if not ps:
            reason = "bad_src"
        elif isinstance(pages.get(ps[0]), Exception):
            reason = "page_not_visible"
        elif not t.quote:
            reason = "missing_quote"
        else:
            meta, blocks = pages[ps[0]]
            anchor = ps[1]
            same = [b for b in blocks if b.anchor == anchor]
            if same and quote_in(t.quote, same[0].content, same[0].text):
                block = same[0]
            else:
                # anchor drifted (Markdown pages regenerate ids): find the quote elsewhere
                block = next((b for b in blocks if quote_in(t.quote, b.content, b.text)), None)
                if block is None:
                    reason = "quote_not_found"
        if reason:
            res.rejected.append({"src": t.src, "q": t.quote, "claim": claim, "reason": reason})
            out.append(claim)
            continue
        meta, _ = pages[ps[0]]
        key = (block.src, normalise(t.quote))
        if key not in numbers:
            numbers[key] = len(numbers) + 1
            res.citations.append({
                "n": numbers[key], "src": block.src, "requested_src": t.src,
                "page_id": meta["id"], "page_name": meta["name"], "book": meta.get("book_name", ""),
                "chapter": meta.get("chapter_name", ""), "anchor": block.anchor,
                "url": f"{meta['url']}#{block.anchor}" if block.anchor else meta["url"],
                "link": f"{meta['link']}#{block.anchor}" if block.anchor else meta["link"],
                "revision": meta.get("revision_count"), "updated_at": meta.get("updated_at"),
                "quote": t.quote, "claim": claim,
                "anchor_moved": block.src != t.src,
            })
        out.append(f"{claim} [{numbers[key]}]")
    out.append(answer[cursor:])
    res.text = "".join(out)
    return res
