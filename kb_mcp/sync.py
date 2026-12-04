"""Keep the index in step with BookStack: webhook events + periodic reconcile."""
from __future__ import annotations

import asyncio
import logging

from .blocks import page_blocks
from .bookstack import BookStack, BookStackError
from .chunking import chunk_blocks
from .db import IndexDB
from .embeddings import Embedder

log = logging.getLogger("kb.sync")

PAGE_EVENTS = {"page_create", "page_update", "page_restore", "page_move"}
DELETE_EVENTS = {"page_delete"}


class Indexer:
    def __init__(self, bs: BookStack, db: IndexDB, embedder: Embedder | None):
        self.bs, self.db, self.embedder = bs, db, embedder
        self.queue: asyncio.Queue = asyncio.Queue()
        self._names: dict[str, dict[int, str]] = {"book": {}, "chapter": {}, "book_slug": {}}
        # called when who-can-see-what may have changed, so search drops its cached visible page ids
        self.on_visibility_change = lambda: None

    async def _refresh_names(self) -> None:
        books = [b async for b in self.bs.paginate("books")]
        self._names["book"] = {b["id"]: b["name"] for b in books}
        self._names["book_slug"] = {b["id"]: b["slug"] for b in books}
        self._names["chapter"] = {c["id"]: c["name"] async for c in self.bs.paginate("chapters")}

    def _meta(self, p: dict) -> dict:
        p = dict(p, book_slug=p.get("book_slug") or self._names["book_slug"].get(p["book_id"], ""))
        return {
            "page_id": p["id"], "book_id": p["book_id"], "chapter_id": p.get("chapter_id") or None,
            "name": p["name"], "book_name": self._names["book"].get(p["book_id"], ""),
            "chapter_name": self._names["chapter"].get(p.get("chapter_id") or 0, ""),
            "slug": p["slug"], "book_slug": p.get("book_slug", ""),
            "url": self.bs.page_url(p) if p.get("book_slug") else self.bs.page_link(p["id"]),
            "editor": p.get("editor", ""), "revision": p.get("revision_count", 0),
            "updated_at": p.get("updated_at"),
        }

    async def index_page(self, page_id: int) -> int:
        try:
            page = await self.bs.page(page_id)
        except BookStackError as e:
            if e.status == 404:
                await self.db.delete_pages([page_id])
                return 0
            raise
        if page.get("draft"):
            return 0
        if page["book_id"] not in self._names["book"] or (
                page.get("chapter_id") and page["chapter_id"] not in self._names["chapter"]):
            await self._refresh_names()
        gallery = await self.bs.page_images(page_id)
        blocks, _ = page_blocks(page, gallery)
        chunks = chunk_blocks(blocks)
        meta = self._meta(page)
        rows = []
        for ch in chunks:
            title = " > ".join(x for x in [meta["book_name"], meta["chapter_name"], meta["name"],
                                            *ch.heading_path] if x)
            rows.append({
                "chunk_no": ch.chunk_no, "heading_path": ch.heading_path, "title": title,
                "body": ch.body, "content_hash": ch.content_hash,
                "blocks": [{"src": b.src, "type": b.type, "content": b.content, "text": b.text}
                           for b in ch.blocks],
            })
        if self.embedder:
            known = await self.db.known_embeddings([r["content_hash"] for r in rows])
            todo = [r for r in rows if r["content_hash"] not in known]
            if todo:
                vecs = await self.embedder.embed([f"{r['title']}\n\n{r['body']}" for r in todo])
                for r, v in zip(todo, vecs):
                    r["embedding"] = v
            for r in rows:
                if "embedding" not in r:
                    r["embedding"] = known[r["content_hash"]]
            import numpy as np
            for r in rows:
                r["embedding"] = np.array(r["embedding"], dtype=np.float32)
        await self.db.replace_page(meta, rows)
        return len(rows)

    async def reconcile(self) -> dict:
        """Compare every page BookStack lists for the indexer account with the
        index: (re)index new or changed pages, drop vanished ones, refresh names."""
        await self._refresh_names()
        live = {p["id"]: p async for p in self.bs.paginate("pages")}
        state = await self.db.page_state()
        changed = [pid for pid, p in live.items()
                   if pid not in state or state[pid]["revision"] != p.get("revision_count")
                   or str(state[pid]["updated_at"])[:19].replace(" ", "T") != str(p["updated_at"])[:19]]
        gone = [pid for pid in state if pid not in live]
        for pid in changed:
            await self.index_page(pid)
        for pid, p in live.items():
            if pid not in changed and pid in state:
                await self.db.update_page_meta(self._meta(p))
        await self.db.delete_pages(gone)
        log.info("reconcile: %d indexed, %d removed, %d total", len(changed), len(gone), len(live))
        return {"indexed": len(changed), "removed": len(gone), "total": len(live)}

    async def handle_event(self, payload: dict) -> None:
        await self.queue.put(payload)

    async def worker(self) -> None:
        while True:
            payload = await self.queue.get()
            try:
                event = payload.get("event", "")
                item = payload.get("related_item") or {}
                if event in PAGE_EVENTS and item.get("id"):
                    n = await self.index_page(int(item["id"]))
                    log.info("%s page %s -> %d chunks", event, item["id"], n)
                    if event != "page_update":    # a new, restored or moved page: show it in search now
                        self.on_visibility_change()
                elif event in DELETE_EVENTS and item.get("id"):
                    await self.db.delete_pages([int(item["id"])])
                    log.info("%s page %s removed", event, item["id"])
                elif event.startswith(("book_", "chapter_", "bookshelf_", "permissions_")):
                    await self.reconcile()
                    self.on_visibility_change()
            except Exception:
                log.exception("webhook event failed: %s", payload.get("event"))
            finally:
                self.queue.task_done()

    async def periodic(self, seconds: int) -> None:
        while True:
            try:
                await self.reconcile()
            except Exception:
                log.exception("reconcile failed")
            await asyncio.sleep(seconds)
