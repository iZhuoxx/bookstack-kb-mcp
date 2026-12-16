"""BookStack knowledge MCP server (Streamable HTTP).

Read tools: kb_search, kb_browse, read_page, view_image, kb_cite, plus the prompt `citation_protocol`. Edit tools live in
edits.py: edit_page, replace_page, create_page, upload_image, undo_change,
kb_page_history.

Every call runs as the BookStack account bound to the caller's MCP key, so an
agent only ever sees pages that account may see in BookStack."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import io
import json
import logging
import re
import time
from typing import Annotated, Literal

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, ImageContent, TextContent
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import citations, mdsource, pagetext
from .blocks import Block, page_blocks
from .bookstack import BookStack, BookStackError
from .config import BookStackCredential, Settings, bearer_from_headers
from .db import IndexDB, rrf
from .embeddings import make_embedder
from .sync import Indexer

log = logging.getLogger("kb.mcp")

PAGE_CHAR_LIMIT = 40_000
PER_PAGE_LIMIT = 3          # source diversity: at most this many chunks per page


class State:
    def __init__(self, settings: Settings):
        self.s = settings
        self.http = httpx.AsyncClient(timeout=30)
        self.embedder = make_embedder(settings)
        self.db = IndexDB(settings.database_url, settings.ts_config,
                          self.embedder.name if self.embedder else None,
                          self.embedder.dim if self.embedder else 1)
        self.indexer = Indexer(self.bs(settings.indexer), self.db, self.embedder)
        self._visible: dict[str, tuple[float, set[int]]] = {}
        self.indexer.on_visibility_change = self._visible.clear
        self._locks: dict[str, asyncio.Lock] = {}

    def bs(self, cred: BookStackCredential) -> BookStack:
        return BookStack(self.s.bookstack_url, self.s.bookstack_public_url, cred, self.http)

    async def visible_ids(self, cred: BookStackCredential) -> set[int]:
        now = time.monotonic()
        hit = self._visible.get(cred.token_id)
        if hit and hit[0] > now:
            return hit[1]
        lock = self._locks.setdefault(cred.token_id, asyncio.Lock())
        async with lock:
            hit = self._visible.get(cred.token_id)
            if hit and hit[0] > now:
                return hit[1]
            ids = await self.bs(cred).visible_page_ids()
            self._visible[cred.token_id] = (now + self.s.visible_cache_seconds, ids)
            return ids


STATE: State | None = None


def st() -> State:
    assert STATE is not None
    return STATE


def caller(ctx: Context) -> BookStackCredential:
    key = bearer_from_headers(ctx.headers)
    cred = st().s.credential_for_key(key) if key else None
    if cred is None:
        raise ToolError("unauthorized: send Authorization: Bearer <your MCP key>")
    return cred


def result(text: str, data: dict) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data)


def bs_error(e: BookStackError) -> ToolError:
    if e.status in (403, 404):
        return ToolError("page_not_found: the page does not exist or this account may not view it")
    if e.status == 429:
        return ToolError("bookstack_busy: BookStack is rate-limiting this account; try again in a minute")
    return ToolError(f"bookstack_error: {e.message}")


# --------------------------------------------------------------------------
mcp = MCPServer(
    name="bookstack-kb",
    title="Company knowledge base (BookStack)",
    version="0.2.0",
    instructions=(
        "Search and read the company BookStack knowledge base. Start with kb_search, "
        "open pages with read_page, and cite with the <cite src q> protocol "
        "(prompt: citation_protocol). Every content block carries a `src` handle "
        "such as p12#bkmrk-backup-steps; cite that handle and quote the block word for word. "
        "Write your answer and pass it to kb_cite to check and number the citations. "
        "To change a page, read it, then call edit_page (block ops, or text edits on a Markdown page's source) or replace_page with the "
        "revision you read; the person confirms the change in their chat app before it is saved. "
        "undo_change reverts one of your saved changes."),
)


@mcp.prompt(name="citation_protocol", description="How to cite knowledge base sources (works with any model).")
def citation_protocol() -> str:
    return citations.PROTOCOL


# ---- search --------------------------------------------------------------
async def _search(cred: BookStackCredential, query: str, top_k: int, book_id: int | None) -> list[dict]:
    s = st()
    visible = sorted(await s.visible_ids(cred))
    if not visible:
        return []
    kw = await s.db.keyword(query, visible, book_id, 40)
    ranked, labels = [kw], ["keyword"]
    if s.embedder:
        emb = (await s.embedder.embed([query]))[0]
        ranked.append(await s.db.vector(emb, visible, book_id, 40))
        labels.append("vector")
    hits = rrf(*ranked, labels=labels)
    per_page: dict[int, int] = {}
    chosen = []
    for h in hits:
        if per_page.get(h.page_id, 0) >= PER_PAGE_LIMIT:
            continue
        per_page[h.page_id] = per_page.get(h.page_id, 0) + 1
        chosen.append(h)
        if len(chosen) >= top_k:
            break
    rows = await s.db.chunks_by_id([h.chunk_id for h in chosen])
    out = []
    for rank, h in enumerate(chosen, 1):
        r = rows[h.chunk_id]
        out.append({
            "rank": rank, "page_id": r["page_id"], "page_name": r["name"], "book": r["book_name"],
            "chapter": r["chapter_name"] or None, "heading_path": r["heading_path"],
            "url": r["url"], "revision": r["revision"],
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            "score": round(h.score, 5), "matched_by": h.matched_by,
            "blocks": [{"src": b["src"], "type": b["type"], "content": b["content"]} for b in r["blocks"]],
        })
    return out


def _sources_text(results: list[dict]) -> str:
    parts = []
    for r in results:
        path = " > ".join(x for x in [r["book"], r["chapter"], r["page_name"], *r["heading_path"]] if x)
        parts.append(f"[{r['rank']}] {path}  (page {r['page_id']}, rev {r['revision']}, {r['url']})")
        for b in r["blocks"]:
            parts.append(f'<source src="{b["src"]}" type="{b["type"]}">\n{b["content"]}\n</source>')
        parts.append("")
    return "\n".join(parts).strip()


@mcp.tool(description=(
    "Search the knowledge base. mode=hybrid (default) combines keyword and semantic search "
    "and returns passages as blocks, each with a `src` handle to cite. mode=keyword uses only "
    "full-text search. mode=native uses BookStack's own search (good for exact titles, "
    "tags like [system=SCADA], or {type:page}); it returns pages, not passages."))
async def kb_search(
    query: Annotated[str, Field(description="What to look for, in natural language or keywords.")],
    ctx: Context,
    top_k: Annotated[int, Field(ge=1, le=20, description="How many passages to return.")] = 8,
    book_id: Annotated[int | None, Field(description="Only search inside this book.")] = None,
    mode: Literal["hybrid", "keyword", "native"] = "hybrid",
) -> CallToolResult:
    cred = caller(ctx)
    s = st()
    if mode == "native":
        try:
            data = await s.bs(cred).get("search", {"query": query, "count": top_k})
        except BookStackError as e:
            raise bs_error(e)
        items = [{"type": d["type"], "id": d["id"], "name": d["name"], "url": d.get("url"),
                  "book_id": d.get("book_id"),
                  "preview": re.sub(r"<[^>]+>", "", (d.get("preview_html") or {}).get("content", ""))[:300]}
                 for d in data.get("data", [])]
        text = "\n".join(f"- {i['type']} {i['id']}: {i['name']} ({i['url']}) {i['preview']}" for i in items)
        return result(text or "No results.", {"mode": "native", "query": query, "results": items})
    if mode == "keyword":
        saved, s.embedder = s.embedder, None
        try:
            results = await _search(cred, query, top_k, book_id)
        finally:
            s.embedder = saved
    else:
        results = await _search(cred, query, top_k, book_id)
    text = _sources_text(results) if results else "No matching passages."
    return result(text, {"mode": mode, "query": query, "results": results})


# ---- browse ----------------------------------------------------------------
@mcp.tool(description=(
    "Browse the knowledge base structure. No arguments: list shelves and books. "
    "book_id: the book's chapters and pages. chapter_id: the chapter's pages."))
async def kb_browse(ctx: Context, book_id: int | None = None, chapter_id: int | None = None) -> CallToolResult:
    bs = st().bs(caller(ctx))
    try:
        if chapter_id:
            ch = await bs.chapter(chapter_id)
            pages = [{"id": p["id"], "name": p["name"]} for p in ch.get("pages", [])]
            data = {"chapter": {"id": ch["id"], "name": ch["name"], "book_id": ch["book_id"]}, "pages": pages}
            text = f"Chapter {ch['id']}: {ch['name']}\n" + "\n".join(f"  page {p['id']}: {p['name']}" for p in pages)
        elif book_id:
            b = await bs.book(book_id)
            contents = []
            lines = [f"Book {b['id']}: {b['name']}"]
            for item in b.get("contents", []):
                if item["type"] == "chapter":
                    pages = [{"id": p["id"], "name": p["name"]} for p in item.get("pages", [])]
                    contents.append({"type": "chapter", "id": item["id"], "name": item["name"], "pages": pages})
                    lines.append(f"  chapter {item['id']}: {item['name']}")
                    lines += [f"    page {p['id']}: {p['name']}" for p in pages]
                else:
                    contents.append({"type": "page", "id": item["id"], "name": item["name"]})
                    lines.append(f"  page {item['id']}: {item['name']}")
            data = {"book": {"id": b["id"], "name": b["name"], "description": b.get("description", "")},
                    "contents": contents}
            text = "\n".join(lines)
        else:
            shelves = [{"id": x["id"], "name": x["name"]} async for x in bs.paginate("shelves")]
            books = [{"id": x["id"], "name": x["name"], "description": (x.get("description") or "")[:200]}
                     async for x in bs.paginate("books")]
            data = {"shelves": shelves, "books": books}
            text = "Shelves:\n" + "\n".join(f"  {x['id']}: {x['name']}" for x in shelves) + \
                   "\nBooks:\n" + "\n".join(f"  {x['id']}: {x['name']} - {x['description']}" for x in books)
    except BookStackError as e:
        raise bs_error(e)
    return result(text, data)


# ---- read_page ---------------------------------------------------------------
_names_cache: dict[tuple[str, int], tuple[float, dict]] = {}


async def _entity(bs: BookStack, kind: str, eid: int | None) -> dict:
    """Book or chapter name/slug, cached for 5 minutes (renames show up after that)."""
    if not eid:
        return {}
    key = (kind, eid)
    hit = _names_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        e = await (bs.book(eid) if kind == "book" else bs.chapter(eid))
        val = {"name": e["name"], "slug": e["slug"]}
    except BookStackError:
        val = {}
    _names_cache[key] = (time.monotonic() + 300, val)
    return val


async def load_page(bs: BookStack, page_id: int, with_images: bool = True) -> tuple[dict, list[Block], object]:
    page = await bs.page(page_id)
    if page.get("draft"):
        raise BookStackError(404, "draft")
    gallery = await bs.page_images(page_id) if with_images else []
    blocks, resolver = page_blocks(page, gallery)
    book = await _entity(bs, "book", page["book_id"])
    chapter = await _entity(bs, "chapter", page.get("chapter_id"))
    book_slug = page.get("book_slug") or book.get("slug")
    meta = {
        "id": page["id"], "name": page["name"],
        "book_id": page["book_id"], "chapter_id": page.get("chapter_id") or None,
        "book_name": book.get("name", ""),
        "chapter_name": chapter.get("name", ""),
        "url": bs.page_url(dict(page, book_slug=book_slug)) if book_slug else bs.page_link(page["id"]),
        "link": bs.page_link(page["id"]), "editor": page.get("editor") or "wysiwyg",
        "revision_count": page.get("revision_count"), "updated_at": page.get("updated_at"),
        "gallery": gallery, "markdown": page.get("markdown") or "",
    }
    return meta, blocks, resolver


@mcp.tool(description=(
    "Read a page. Pass page_id or a BookStack page url. The page comes as numbered lines of text (the number "
    "and tab are not part of the text); edit it with edit_page (str_replace or insert-at-line) or "
    "replace_page. page.editor says how the page is stored.\n"
    "Block pages (editor wysiwyg): the text is enhanced Markdown: CommonMark with tables, ~~strike~~, links "
    "with {target=\"_blank\" rel=\"...\"} and inline <u>, <mark>, <sub>, <sup> and <span style=\"color: "
    "...\">. Blocks Markdown cannot express (callouts, merged table cells, aligned headings) are shown as HTML. "
    "Blocks are separated by a blank line. blocks lists each block's lines, type and src (the stable handle to "
    "cite). Atomic content is shown as tokens: images ![alt](kb://img/N) or kb://ext/N, draw.io diagrams "
    "![draw.io: label](kb://drawio/N), embedded objects ![embedded object](kb://obj/N), page includes "
    "{{@page#anchor}} and <iframe>/<video>/<audio> elements.\n"
    "Markdown pages (editor markdown): the page's own Markdown source. sections lists the headings with their "
    "line and src to cite.\n"
    "view_range=[first, last] is line numbers. Call view_image to look at a kb://img/N image if you can see "
    "images. Long pages are cut; continue with next_view_range. To edit, pass page.revision as base_revision "
    "to edit_page/replace_page."))
async def read_page(
    ctx: Context,
    page_id: int | None = None,
    url: str | None = None,
    view_range: Annotated[list[int] | None, Field(min_length=2, max_length=2,
                                                  description="[first, last] line number, 1-based")] = None,
) -> CallToolResult:
    bs = st().bs(caller(ctx))
    try:
        if page_id is None:
            if not url:
                raise ToolError("pass page_id or url")
            page_id = await bs.resolve_page_url(url)
        meta, blocks, resolver = await load_page(bs, page_id)
    except BookStackError as e:
        raise bs_error(e)
    except ValueError as e:
        raise ToolError(str(e))
    if meta["editor"] == "markdown":
        return _read_markdown(meta, blocks, view_range)
    units = pagetext.units_of(blocks)
    lines = pagetext.split_lines(pagetext.joined(units))
    lo, hi, kept, truncated = _window(lines, view_range)
    last = lo + len(kept) - 1
    index = [dict(lines=x["lines"], type=x["type"], src=x["src"]) for x in pagetext.line_index(units)
             if x["lines"][1] >= lo and x["lines"][0] <= last]
    images = [{"ref": f"kb://img/{g['id']}", "name": g.get("name"), "type": g.get("type")}
              for g in meta["gallery"]]
    external = [{"ref": f"kb://ext/{i + 1}", "url": u} for i, u in enumerate(resolver.external)]
    page = {k: meta[k] for k in ("id", "name", "url", "link", "editor", "updated_at")}
    page.update(book=meta["book_name"], chapter=meta["chapter_name"] or None,
                revision=meta["revision_count"])
    data = {"page": page, "text": "\n".join(kept), "first_line": lo, "last_line": last,
            "total_lines": len(lines), "truncated": truncated, "blocks": index, "total_blocks": len(blocks),
            "images": images, "external_images": external}
    if truncated:
        data["next_view_range"] = [last + 1, min(last + 2000, len(lines))]
    head = [f"# {page['name']}  (page {page['id']}, rev {page['revision']}, editor {page['editor']})",
            f"Book: {page['book']}" + (f" > {page['chapter']}" if page["chapter"] else "") + f" | {page['url']}",
            f"Page text, lines {lo}-{last} of {len(lines)} (line number, tab, then the line):", ""]
    text = "\n".join(head) + mdsource.numbered(kept, lo)
    if truncated:
        text += f"\n... truncated: {len(lines)} lines in total, continue with view_range={data['next_view_range']}"
    if index:
        text += "\n\nBlocks (lines · type · src to cite):\n" + "\n".join(
            f"{x['lines'][0]}-{x['lines'][1]} · {x['type']} · {x['src']}" for x in index)
    return result(text, data)


def _window(lines: list[str], view_range: list[int] | None) -> tuple[int, int, list[str], bool]:
    """The lines to show: view_range, cut at PAGE_CHAR_LIMIT."""
    total = len(lines)
    lo, hi = (view_range if view_range else [1, total])
    lo, hi = max(lo, 1), min(hi, total)
    kept, size = [], 0
    for ln in lines[lo - 1:hi]:
        if kept and size + len(ln) + 1 > PAGE_CHAR_LIMIT:
            break
        kept.append(ln)
        size += len(ln) + 1
    return lo, hi, kept, lo + len(kept) - 1 < hi


def _read_markdown(meta: dict, blocks: list[Block], view_range: list[int] | None) -> CallToolResult:
    """read_page for a Markdown-editor page: its source with line numbers."""
    src = mdsource.view(meta["markdown"], meta["gallery"])
    lines = src.lines()
    total = len(lines)
    lo, hi, kept, truncated = _window(lines, view_range)
    last = lo + len(kept) - 1
    images, external = mdsource.images_on_page(src)
    page = {k: meta[k] for k in ("id", "name", "url", "link", "editor", "updated_at")}
    page.update(book=meta["book_name"], chapter=meta["chapter_name"] or None, revision=meta["revision_count"])
    data = {"page": page, "source": "\n".join(kept), "first_line": lo, "last_line": last,
            "total_lines": total, "truncated": truncated, "sections": mdsource.sections(src, blocks),
            "images": images, "external_images": external}
    if truncated:
        data["next_view_range"] = [last + 1, min(last + 2000, total)]
    head = [f"# {page['name']}  (page {page['id']}, rev {page['revision']}, editor markdown)",
            f"Book: {page['book']}" + (f" > {page['chapter']}" if page["chapter"] else "") + f" | {page['url']}",
            f"Markdown source, lines {lo}-{last} of {total} (line number, tab, then the line):", ""]
    text = "\n".join(head) + mdsource.numbered(kept, lo)
    if truncated:
        text += f"\n... truncated: {total} lines in total, continue with view_range={data['next_view_range']}"
    return result(text, data)


# ---- view_image --------------------------------------------------------------
@mcp.tool(description=(
    "Return an image from the knowledge base so a vision-capable model can look at it. "
    "image_ref is a kb://img/N reference from read_page or kb_search. Only call this if "
    "you can see images; otherwise rely on the alt text."))
async def view_image(
    image_ref: str,
    ctx: Context,
    max_size: Annotated[int, Field(ge=128, le=2048, description="Longest side in pixels.")] = 1568,
) -> CallToolResult:
    bs = st().bs(caller(ctx))
    m = re.fullmatch(r"kb://img/(\d+)", image_ref.strip())
    if not m:
        if image_ref.startswith("kb://ext/"):
            raise ToolError("external_image: images hosted outside BookStack are not fetched; "
                            "see external_images in read_page for its address")
        raise ToolError("unknown_image: expected kb://img/N")
    try:
        info = await bs.get(f"image-gallery/{m.group(1)}")
        raw = await bs.get_bytes(f"image-gallery/{m.group(1)}/data")
    except BookStackError as e:
        if e.status in (403, 404):
            raise ToolError("unknown_image: not found or not visible to this account")
        raise bs_error(e)
    from PIL import Image as PILImage
    try:
        im = PILImage.open(io.BytesIO(raw))
        im.thumbnail((max_size, max_size))
        buf = io.BytesIO()
        fmt = "PNG" if im.mode in ("RGBA", "LA", "P") or (im.format or "").upper() == "PNG" else "JPEG"
        if fmt == "JPEG" and im.mode != "RGB":
            im = im.convert("RGB")
        im.save(buf, fmt)
        data, mime = buf.getvalue(), f"image/{fmt.lower()}"
        w, h = im.size
    except Exception:
        raise ToolError("unsupported_image: this image format cannot be shown (e.g. SVG)")
    caption = f"{info.get('name')} ({info.get('type')}, {w}x{h}, uploaded to page {info.get('uploaded_to')})"
    return CallToolResult(content=[
        TextContent(type="text", text=caption),
        ImageContent(type="image", data=base64.b64encode(data).decode(), mime_type=mime)])


# ---- citations ---------------------------------------------------------------
async def _cite(bs: BookStack, answer: str) -> citations.Resolved:
    async def loader(pid: int):
        meta, blocks, _ = await load_page(bs, pid, with_images=False)
        return meta, blocks
    return await citations.resolve(answer, loader)


@mcp.tool(description=(
    "Check and number the citations in an answer you wrote yourself. Write the answer with "
    '<cite src="SRC" q="EXACT QUOTE">claim</cite> tags (see prompt citation_protocol). '
    "Returns the text with [n] markers, a citations list with page links to the exact "
    "paragraph, and rejected entries whose quote was not found in the cited source."))
async def kb_cite(answer: str, ctx: Context) -> CallToolResult:
    bs = st().bs(caller(ctx))
    res = await _cite(bs, answer)
    d = res.as_dict()
    text = d["text"] + ("\n\nReferences:\n" + d["references_markdown"] if res.citations else "")
    if res.rejected:
        text += "\n\nRejected citations:\n" + "\n".join(
            f"- {r['src']} \"{r['q']}\": {r['reason']}" for r in res.rejected)
    return result(text, d)


# ---- HTTP routes ---------------------------------------------------------------
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request):
    try:
        stats = await st().db.stats()
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
    return JSONResponse({"ok": True, **stats,
                         "embedding": st().embedder.name if st().embedder else None})


@mcp.custom_route("/webhook", methods=["POST"])
async def webhook(request: Request):
    """BookStack webhooks are unsigned, so the URL carries a shared secret:
    http://kb-mcp:8080/webhook?secret=..."""
    secret = request.query_params.get("secret", "")
    if not st().s.webhook_secret or not hmac.compare_digest(secret, st().s.webhook_secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)
    await st().indexer.handle_event(payload)
    return JSONResponse({"queued": payload.get("event")}, status_code=202)


class AuthGate:
    """Reject MCP requests without a valid key before they reach the SDK."""

    def __init__(self, app, settings: Settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] not in ("/healthz", "/webhook"):
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            key = bearer_from_headers(headers)
            if not key or not self.settings.credential_for_key(key):
                body = json.dumps({"error": "unauthorized"}).encode()
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="bookstack-kb"')]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


MAX_REQUEST_BYTES = 8 * 1024 * 1024


def build_app(settings: Settings):
    global STATE
    STATE = State(settings)
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        # upload_image takes up to 5 MB as base64 (about 6.7 MB of JSON); the SDK default is 4 MiB.
        max_request_body_size=MAX_REQUEST_BYTES,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=settings.host,
    )
    inner_lifespan = inner.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app):
        s = st()
        await s.db.open()
        tasks = [asyncio.create_task(s.indexer.worker()),
                 asyncio.create_task(s.indexer.periodic(settings.reconcile_seconds))]
        try:
            async with inner_lifespan(app):
                yield
        finally:
            for t in tasks:
                t.cancel()
            await s.db.close()

    inner.router.lifespan_context = lifespan
    return AuthGate(inner, settings)


from . import edits  # noqa: E402,F401  registers the edit tools on `mcp`
