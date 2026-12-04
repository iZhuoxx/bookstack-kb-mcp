"""Group page blocks into retrieval chunks (design section 4).

Consecutive blocks under the same heading are merged up to `max_chars`;
tables and code blocks stand alone. Every chunk keeps its blocks, so a
search hit still points at exact anchors."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .blocks import Block, heading_level

STANDALONE_PREFIXES = ("|", "```")


@dataclass
class Chunk:
    chunk_no: int
    heading_path: list[str]
    blocks: list[Block] = field(default_factory=list)

    @property
    def body(self) -> str:
        return "\n\n".join(b.text for b in self.blocks)

    @property
    def content_hash(self) -> str:
        h = hashlib.sha256()
        h.update(" > ".join(self.heading_path).encode())
        for b in self.blocks:
            h.update(b"\0" + b.src.encode() + b"\0" + b.content.encode())
        return h.hexdigest()[:24]

    def size(self) -> int:
        return sum(len(b.text) for b in self.blocks)


def _standalone(b: Block) -> bool:
    return b.type == "md" and b.content.startswith(STANDALONE_PREFIXES) or (
        b.type == "html" and b.content.startswith(("<table", "<pre")))


def chunk_blocks(blocks: list[Block], max_chars: int = 1500) -> list[Chunk]:
    chunks: list[Chunk] = []
    path: list[tuple[int, str]] = []
    cur: Chunk | None = None

    def flush():
        nonlocal cur
        if cur and cur.blocks:
            cur.chunk_no = len(chunks)
            chunks.append(cur)
        cur = None

    def start() -> Chunk:
        return Chunk(0, [t for _, t in path])

    for b in blocks:
        lvl = heading_level(b)
        if lvl is not None:
            flush()
            path = [p for p in path if p[0] < lvl] + [(lvl, b.text)]
            cur = start()
            cur.blocks.append(b)
            continue
        if _standalone(b):
            # keep the heading with its table when the chunk holds only the heading
            if not (cur and len(cur.blocks) == 1 and heading_level(cur.blocks[0]) is not None):
                flush()
                cur = start()
            cur.blocks.append(b)
            flush()
            continue
        if cur is None:
            cur = start()
        elif cur.blocks and cur.size() + len(b.text) > max_chars:
            flush()
            cur = start()
        cur.blocks.append(b)
    flush()
    return chunks
