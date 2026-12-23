"""Index database: Postgres full-text (tsvector) + pgvector, hybrid search with RRF."""
from __future__ import annotations

import json
from dataclasses import dataclass

from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

RRF_K = 60


@dataclass
class Hit:
    chunk_id: int
    page_id: int
    score: float
    matched_by: list[str]


class IndexDB:
    def __init__(self, url: str, ts_config: str, embedding_name: str | None, dim: int):
        self.url = url
        self.ts = ts_config
        self.embedding_name = embedding_name
        self.dim = dim
        self.pool: AsyncConnectionPool | None = None

    async def open(self) -> None:
        # create the extension before the pool registers the vector type
        import psycopg
        async with await psycopg.AsyncConnection.connect(self.url, autocommit=True) as c:
            await c.execute("CREATE EXTENSION IF NOT EXISTS vector")

        async def configure(conn):
            await register_vector_async(conn)

        self.pool = AsyncConnectionPool(self.url, min_size=1, max_size=8, open=False,
                                        configure=configure, kwargs={"row_factory": dict_row})
        await self.pool.open()
        await self._migrate()

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    async def _migrate(self) -> None:
        async with self.pool.connection() as c:
            await c.execute("CREATE TABLE IF NOT EXISTS kb_meta (key text PRIMARY KEY, value text)")
            row = await (await c.execute("SELECT value FROM kb_meta WHERE key='index_signature'")).fetchone()
            sig = json.dumps({"ts": self.ts, "emb": self.embedding_name, "dim": self.dim})
            if row and row["value"] != sig:
                # embedding model or text config changed: rebuild the index
                await c.execute("DROP TABLE IF EXISTS chunks")
                await c.execute("DELETE FROM pages")
            vec = f"vector({self.dim})" if self.embedding_name else "vector(1)"
            await c.execute("""
                CREATE TABLE IF NOT EXISTS pages (
                  page_id int PRIMARY KEY, book_id int, chapter_id int,
                  name text, book_name text, chapter_name text,
                  slug text, book_slug text, url text, editor text,
                  revision int, updated_at timestamptz, indexed_at timestamptz DEFAULT now())""")
            await c.execute(f"""
                CREATE TABLE IF NOT EXISTS chunks (
                  id bigserial PRIMARY KEY,
                  page_id int NOT NULL REFERENCES pages ON DELETE CASCADE,
                  chunk_no int NOT NULL,
                  heading_path text[] NOT NULL,
                  title text NOT NULL,
                  body text NOT NULL,
                  blocks jsonb NOT NULL,
                  content_hash text NOT NULL,
                  embedding {vec},
                  tsv tsvector GENERATED ALWAYS AS (
                    setweight(to_tsvector('{self.ts}'::regconfig, title), 'A') ||
                    setweight(to_tsvector('{self.ts}'::regconfig, body), 'B')) STORED)""")
            await c.execute("CREATE INDEX IF NOT EXISTS chunks_tsv ON chunks USING gin (tsv)")
            await c.execute("CREATE INDEX IF NOT EXISTS chunks_page ON chunks (page_id)")
            await c.execute("CREATE INDEX IF NOT EXISTS chunks_hash ON chunks (content_hash)")
            if self.embedding_name:
                await c.execute("CREATE INDEX IF NOT EXISTS chunks_vec ON chunks "
                                "USING hnsw (embedding vector_cosine_ops)")
            # write log for edit tools; kept when the search index is rebuilt
            await c.execute("""
                CREATE TABLE IF NOT EXISTS changes (
                  change_id bigserial PRIMARY KEY,
                  created_at timestamptz NOT NULL DEFAULT now(),
                  employee text NOT NULL, key_name text NOT NULL, client text,
                  tool text NOT NULL, page_id int, page_name text,
                  status text NOT NULL,            -- saved | undone | failed
                  diff text,                       -- what the write changed, as returned to the agent
                  editor text,
                  before_content text, after_content text,
                  before_revision int, after_revision int, after_hash text,
                  stats jsonb, error text,
                  undone_at timestamptz, undo_revision int)""")
            await c.execute("ALTER TABLE changes DROP COLUMN IF EXISTS reason")   # no longer recorded
            await c.execute("ALTER TABLE changes DROP COLUMN IF EXISTS confirmed_by")   # the agent app confirms now
            await c.execute("ALTER TABLE changes ADD COLUMN IF NOT EXISTS diff text")
            await c.execute("CREATE INDEX IF NOT EXISTS changes_page ON changes (page_id, change_id DESC)")
            await c.execute("INSERT INTO kb_meta VALUES ('index_signature', %s) "
                            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (sig,))

    # ---- writes ------------------------------------------------------------
    async def page_state(self) -> dict[int, dict]:
        async with self.pool.connection() as c:
            rows = await (await c.execute("SELECT page_id, revision, updated_at FROM pages")).fetchall()
        return {r["page_id"]: r for r in rows}

    async def known_embeddings(self, hashes: list[str]) -> dict[str, list[float]]:
        if not hashes or not self.embedding_name:
            return {}
        async with self.pool.connection() as c:
            rows = await (await c.execute(
                "SELECT DISTINCT ON (content_hash) content_hash, embedding FROM chunks "
                "WHERE content_hash = ANY(%s) AND embedding IS NOT NULL", (hashes,))).fetchall()
        def as_list(v):
            return v.to_list() if hasattr(v, "to_list") else [float(x) for x in v]
        return {r["content_hash"]: as_list(r["embedding"]) for r in rows}

    async def replace_page(self, page: dict, chunks: list[dict]) -> None:
        async with self.pool.connection() as c, c.transaction():
            await c.execute("""
                INSERT INTO pages (page_id, book_id, chapter_id, name, book_name, chapter_name,
                                   slug, book_slug, url, editor, revision, updated_at, indexed_at)
                VALUES (%(page_id)s, %(book_id)s, %(chapter_id)s, %(name)s, %(book_name)s,
                        %(chapter_name)s, %(slug)s, %(book_slug)s, %(url)s, %(editor)s,
                        %(revision)s, %(updated_at)s, now())
                ON CONFLICT (page_id) DO UPDATE SET
                  book_id=EXCLUDED.book_id, chapter_id=EXCLUDED.chapter_id, name=EXCLUDED.name,
                  book_name=EXCLUDED.book_name, chapter_name=EXCLUDED.chapter_name,
                  slug=EXCLUDED.slug, book_slug=EXCLUDED.book_slug, url=EXCLUDED.url,
                  editor=EXCLUDED.editor, revision=EXCLUDED.revision,
                  updated_at=EXCLUDED.updated_at, indexed_at=now()""", page)
            await c.execute("DELETE FROM chunks WHERE page_id = %s", (page["page_id"],))
            for ch in chunks:
                await c.execute("""
                    INSERT INTO chunks (page_id, chunk_no, heading_path, title, body, blocks,
                                        content_hash, embedding)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (page["page_id"], ch["chunk_no"], ch["heading_path"], ch["title"], ch["body"],
                     json.dumps(ch["blocks"], ensure_ascii=False), ch["content_hash"],
                     ch.get("embedding")))

    async def update_page_meta(self, page: dict) -> None:
        async with self.pool.connection() as c:
            await c.execute("""UPDATE pages SET name=%(name)s, book_id=%(book_id)s,
                chapter_id=%(chapter_id)s, book_name=%(book_name)s, chapter_name=%(chapter_name)s,
                slug=%(slug)s, book_slug=%(book_slug)s, url=%(url)s WHERE page_id=%(page_id)s""", page)

    async def delete_pages(self, page_ids: list[int]) -> None:
        if page_ids:
            async with self.pool.connection() as c:
                await c.execute("DELETE FROM pages WHERE page_id = ANY(%s)", (page_ids,))

    # ---- write log -----------------------------------------------------------
    async def add_change(self, row: dict) -> int:
        cols = ["employee", "key_name", "client", "tool", "page_id", "page_name", "status",
                "diff", "editor", "before_content", "after_content", "before_revision",
                "after_revision", "after_hash", "stats", "error"]
        vals = [json.dumps(row.get(c)) if c == "stats" else row.get(c) for c in cols]
        async with self.pool.connection() as c:
            r = await (await c.execute(
                f"INSERT INTO changes ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                "RETURNING change_id", vals)).fetchone()
        return r["change_id"]

    async def get_change(self, change_id: int) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM changes WHERE change_id = %s",
                                          (change_id,))).fetchone()

    async def mark_undone(self, change_id: int, revision: int) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE changes SET status='undone', undone_at=now(), undo_revision=%s "
                            "WHERE change_id=%s", (revision, change_id))

    async def page_changes(self, page_id: int, limit: int = 20) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT change_id, created_at, employee, client, tool, status, "
                "before_revision, after_revision, stats, undone_at, undo_revision, error "
                "FROM changes WHERE page_id = %s ORDER BY change_id DESC LIMIT %s",
                (page_id, limit))).fetchall()

    # ---- reads -------------------------------------------------------------
    async def keyword(self, query: str, visible: list[int], book_id: int | None, n: int) -> list[dict]:
        """Full-text search with web-search syntax: "a phrase", -excluded, OR."""
        sql = f"""
            WITH q AS (SELECT websearch_to_tsquery('{self.ts}'::regconfig, %s) AS q)
            SELECT c.id, c.page_id, ts_rank_cd(c.tsv, q.q) AS score
            FROM chunks c JOIN pages p USING (page_id), q
            WHERE c.tsv @@ q.q AND c.page_id = ANY(%s) AND (%s::int IS NULL OR p.book_id = %s)
            ORDER BY score DESC LIMIT %s"""
        async with self.pool.connection() as c:
            return await (await c.execute(sql, (query, visible, book_id, book_id, n))).fetchall()

    async def vector(self, embedding: list[float], visible: list[int], book_id: int | None, n: int
                     ) -> list[dict]:
        import numpy as np
        async with self.pool.connection() as c:
            try:
                await c.execute("SET hnsw.iterative_scan = relaxed_order")
            except Exception:
                pass
            return await (await c.execute("""
                SELECT c.id, c.page_id, c.embedding <=> %s AS dist
                FROM chunks c JOIN pages p USING (page_id)
                WHERE c.embedding IS NOT NULL AND c.page_id = ANY(%s)
                  AND (%s::int IS NULL OR p.book_id = %s)
                ORDER BY dist LIMIT %s""",
                (np.array(embedding, dtype=np.float32), visible, book_id, book_id, n))).fetchall()

    async def chunks_by_id(self, ids: list[int]) -> dict[int, dict]:
        async with self.pool.connection() as c:
            rows = await (await c.execute("""
                SELECT c.id, c.page_id, c.chunk_no, c.heading_path, c.blocks, p.name, p.book_name,
                       p.chapter_name, p.url, p.revision, p.updated_at, p.book_id
                FROM chunks c JOIN pages p USING (page_id) WHERE c.id = ANY(%s)""", (ids,))).fetchall()
        return {r["id"]: r for r in rows}

    async def stats(self) -> dict:
        async with self.pool.connection() as c:
            r = await (await c.execute(
                "SELECT (SELECT count(*) FROM pages) AS pages, (SELECT count(*) FROM chunks) AS chunks"
            )).fetchone()
        return dict(r)


def rrf(*ranked: list[dict], labels: list[str], weights: list[float] | None = None, k: int = RRF_K) -> list[Hit]:
    """Reciprocal rank fusion: score = sum of weight / (k + rank), rank counted from 1."""
    weights = weights or [1.0] * len(ranked)
    scores: dict[int, Hit] = {}
    for rows, label, w in zip(ranked, labels, weights):
        for rank, row in enumerate(rows):
            h = scores.setdefault(row["id"], Hit(row["id"], row["page_id"], 0.0, []))
            h.score += w / (k + rank + 1)
            if label not in h.matched_by:
                h.matched_by.append(label)
    return sorted(scores.values(), key=lambda h: h.score, reverse=True)
