"""The page text of a block page: what read_page shows and edit_page edits.

A WYSIWYG page is a list of blocks (see blocks.py). Its page text is the blocks'
content joined with one blank line between them. Edits quote that text, the
way a text editor would: str_replace swaps one exact, unique piece of it (which
may span blocks) and insert adds lines after a line number.

An edit never touches the HTML of blocks it does not reach. A change is mapped
to the run of whole blocks it overlaps; only that run is rebuilt from its new
text, and every other block is written back byte for byte.

Some content is shown as tokens: images, draw.io diagrams, embedded objects,
page includes and iframe/video/audio embeds. A change may remove or move any
of them. Diagrams and embedded objects are put back exactly as stored, so a
change may not start or end inside one of those.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .blocks import Block

SEP = "\n\n"

# atomic regions of page text (and of Markdown source)
TOKEN_RE = re.compile(
    r"!\[[^\]\n]*\]\(kb://[a-z]+/[A-Za-z0-9]+\)"           # images, diagrams, objects
    r"|\{\{@[^}\n]*\}\}"                                       # page includes
    r"|<(iframe|video|audio)\b[\s\S]*?</\1\s*>"               # embeds
    r"|<(?:div|p|img)\b[^>]*\bdrawio-diagram\b[^>]*>(?:[\s\S]*?</(?:div|p)\s*>)?",   # raw draw.io HTML
    re.I)


class EditError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(eq=False)
class Unit:
    """A run of the page text: one block as read, a rebuilt run, or new text."""
    text: str
    blocks: list[Block] = field(default_factory=list)   # the blocks as read that this run replaces
    dirty: bool = False                                  # rebuilt from text
    gone: bool = False                                   # removed (still owns its blocks' places)

    @property
    def new(self) -> bool:
        return not self.blocks


def units_of(blocks: list[Block]) -> list[Unit]:
    return [Unit(b.content, [b]) for b in blocks]


def visible(units: list[Unit]) -> list[Unit]:
    return [u for u in units if not u.gone]


def joined(units: list[Unit]) -> str:
    return SEP.join(u.text for u in visible(units))


def spans(units: list[Unit]) -> list[tuple[Unit, int, int]]:
    out, pos = [], 0
    for u in visible(units):
        out.append((u, pos, pos + len(u.text)))
        pos += len(u.text) + len(SEP)
    return out


def split_lines(text: str) -> list[str]:
    return text.split("\n") if text else []


def line_index(units: list[Unit]) -> list[dict]:
    """Which lines of the page text each block covers (1-based, inclusive)."""
    out, line = [], 1
    for u in visible(units):
        n = u.text.count("\n") + 1
        b = u.blocks[0] if len(u.blocks) == 1 and not u.dirty else None
        out.append({"lines": [line, line + n - 1], "src": b.src if b else None, "type": b.type if b else None})
        line += n + 1
    return out


# tokens that stand for content kept exactly as stored: changed whole or not at all
ATOMIC_RE = re.compile(
    r"!\[[^\]\n]*\]\(kb://(?:drawio|obj)/[A-Za-z0-9]+\)"
    r"|<(?:div|p|img)\b[^>]*\bdrawio-diagram\b[^>]*>(?:[\s\S]*?</(?:div|p)\s*>)?",
    re.I)


def token_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in ATOMIC_RE.finditer(text)]


def guard(text: str, a: int, b: int, what: str) -> None:
    """Refuse a change whose start or end falls inside an atomic token."""
    for s, e in token_spans(text):
        if s < a < e or s < b < e:
            tok = text[s:e]
            raise EditError("cuts_token", f"{what} cuts into {tok[:80]!r}; a draw.io diagram or embedded object "
                                          "is moved or removed whole: quote all of it, or leave it out")


def splice(units: list[Unit], a: int, b: int, new: str) -> None:
    """Replace page text [a, b) with new, rebuilding only the blocks it reaches.

    A block is reached when the change overlaps it, or when it borders the
    change and would no longer be set off by a blank line: then the text runs
    into it (as it would in a text editor) and the two are rebuilt together.
    New text that stands between blank lines becomes blocks of its own."""
    sp = spans(units)
    full = joined(units)
    hit = {k for k, (u, s, e) in enumerate(sp) if s < b and e > a or s < a < e}
    right = next((k for k, (u, s, e) in enumerate(sp) if s >= b and k not in hit), None)
    left = next((k for k in reversed(range(len(sp))) if sp[k][2] <= a and k not in hit), None)
    if right is not None:
        lead = full[:a] + new + full[b:sp[right][1]]
        if lead and not lead.endswith(SEP):
            hit.add(right)
    if left is not None:
        tail = full[sp[left][2]:a] + new + full[b:]
        if tail and not tail.startswith(SEP):
            hit.add(left)
    if not hit:
        text = new.strip("\n")
        if text.strip():
            at = units.index(sp[left][0]) + 1 if left is not None else (units.index(sp[0][0]) if sp else len(units))
            units.insert(at, Unit(text, dirty=True))
        return
    first, s0, _ = sp[min(hit)]
    last, _, e1 = sp[max(hit)]
    text = ((full[s0:a] if a > s0 else "") + new + (full[b:e1] if b < e1 else "")).strip("\n")
    i, j = units.index(first), units.index(last)
    # removed units stay in the list (they own their blocks' places), folded into the merged unit
    units[i:j + 1] = [Unit(text, [x for u in units[i:j + 1] for x in u.blocks], dirty=True, gone=not text.strip())]


def apply_str_replace(units: list[Unit], old: str, new: str, i: int) -> None:
    text = joined(units)
    n = text.count(old)
    if n == 0:
        raise EditError("no_match", f"op {i}: the old text is not in the page; copy it exactly from read_page, "
                                    "without the line numbers")
    if n > 1:
        raise EditError("multiple_matches", f"op {i}: the old text appears {n} times in the page; include more "
                                            "surrounding text")
    a = text.index(old)
    b = a + len(old)
    guard(text, a, b, f"op {i}: the old text")
    splice(units, a, b, new)


def line_offset(text: str, line: int, i: int = 0) -> int:
    """Offset of the start of the line after `line` (0 = top of the text)."""
    lines = split_lines(text)
    if not 0 <= line <= len(lines):
        raise EditError("bad_op", f"op {i}: line {line} is outside the page (it has {len(lines)} lines)")
    if line == 0:
        return 0
    if line == len(lines):
        return len(text)
    return sum(len(x) + 1 for x in lines[:line])


def apply_insert(units: list[Unit], line: int, content: str, i: int) -> None:
    text = joined(units)
    pos = line_offset(text, line, i)
    guard(text, pos, pos, f"op {i}: line {line}")
    body = content[:-1] if content.endswith("\n") else content
    if pos == len(text) and text:
        splice(units, pos, pos, "\n" + body)
    else:
        splice(units, pos, pos, body + "\n" if text else body)
