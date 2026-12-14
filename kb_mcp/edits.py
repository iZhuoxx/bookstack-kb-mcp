"""Edit tools: edit_page, replace_page, create_page,
upload_image, undo_change, kb_page_history.

An edit tool checks the change, shows the person a diff and waits for their
answer inside the same call (MCP elicitation), then re-checks the revision and
writes. Declined, closed or timed out: nothing is written. Clients that cannot
show a confirmation box get confirmation_unavailable, unless their key is
marked client_approval (the client asks before every tool call itself).

Imported at the end of server.py, which owns the MCPServer instance."""
from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Literal

import anyio
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp_types import CallToolResult
from mcp_types.version import is_version_at_least
from pydantic import BaseModel, Field

from . import mdsource, writes
from .blocks import page_blocks
from .bookstack import BookStack, BookStackError
from .config import BookStackCredential
from .server import _entity, caller, load_page, mcp, result, st

log = logging.getLogger("kb.write")

UPLOAD_TTL_SECONDS = 3600
UPLOAD_MAX_BYTES = 5 * 1024 * 1024
UPLOAD_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
AI_TAG = "ai-edited"


# ---- who is asking ---------------------------------------------------------------
@dataclass
class Who:
    cred: BookStackCredential
    employee: str      # the person in the chat: X-KB-User header, else the key's name
    client: str        # MCP client name (Claude Code, LibreChat ...)


def who(ctx: Context) -> Who:
    cred = caller(ctx)
    headers = ctx.headers or {}
    employee = (headers.get("x-kb-user") or headers.get("X-KB-User") or "").strip()[:120]
    client = ""
    try:
        params = ctx.session.client_params
        client = params.client_info.name if params and params.client_info else ""
    except Exception:
        pass
    return Who(cred, employee or cred.name, client or "unknown")


def write_log(event: dict) -> None:
    """One JSON line per write attempt on stdout, for the log collector."""
    event = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "kb_write", **event}
    print(json.dumps(event, ensure_ascii=False, default=str), file=sys.stdout, flush=True)


def changelog(text: str) -> str:
    return text if len(text) <= 180 else text[:179] + "…"


# ---- confirmation ----------------------------------------------------------------
class Confirm(BaseModel):
    """Empty form: the person only accepts or declines."""


@dataclass
class Answer:
    action: str        # accept | decline | cancel | timeout
    via: str           # elicitation | client_approval


def _form_elicitation(ctx: Context) -> bool:
    caps = ctx.client_capabilities
    el = caps.elicitation if caps is not None else None
    return el is not None and (el.form is not None or el.url is None)


async def ask(ctx: Context, cred: BookStackCredential, message: str):
    """Resolver body shared by the edit tools. Returns Elicit (new protocol:
    the framework asks and resumes) or an Answer (old protocol, asked here so a
    timeout can apply; or the client's own approval)."""
    if not _form_elicitation(ctx):
        if cred.client_approval:
            return Answer("accept", "client_approval")
        raise ToolError("confirmation_unavailable: this client cannot show a confirmation box, so the "
                        "change was not made. Use a client that supports MCP elicitation (e.g. Claude Code), "
                        "or ask an admin to mark this key client_approval if the client asks before every tool call.")
    version = ctx.protocol_version
    if version is not None and is_version_at_least(version, "2026-07-28"):
        return Elicit(message, Confirm)
    try:
        with anyio.fail_after(st().s.confirm_minutes * 60):
            r = await ctx.elicit(message, Confirm)
    except TimeoutError:
        return Answer("timeout", "elicitation")
    return Answer(r.action, "elicitation")


def answer_of(outcome) -> Answer:
    if isinstance(outcome, AcceptedElicitation):
        if isinstance(outcome.data, Answer):
            return outcome.data
        return Answer("accept", "elicitation")
    return Answer(getattr(outcome, "action", "decline"), "elicitation")


def declined(tool: str, w: Who, page_id: int | None, a: Answer) -> CallToolResult:
    write_log({"tool": tool, "status": "declined", "answer": a.action, "employee": w.employee,
               "key": w.cred.name, "client": w.client, "page_id": page_id})
    why = {"timeout": "no answer in time", "cancel": "the confirmation was closed"}.get(a.action, "not accepted")
    return result(f"Nothing written: {why}. The page is unchanged.", {"status": "declined", "answer": a.action,
                                                 "page_id": page_id})


# ---- shared helpers -----------------------------------------------------------------
def edit_error(e: Exception) -> ToolError:
    if isinstance(e, writes.EditError):
        return ToolError(str(e))
    if isinstance(e, BookStackError):
        if e.status == 403:
            return ToolError("not_permitted: this BookStack account may not change this page")
        if e.status == 404:
            return ToolError("page_not_found: the page does not exist or this account may not view it")
        if e.status == 429:
            return ToolError("bookstack_busy: BookStack is rate-limiting this account; try again in a minute")
        return ToolError(f"bookstack_error: {e.message}")
    raise e


def _uploads(w: Who) -> dict[str, dict]:
    s = st()
    store = getattr(s, "uploads", None)
    if store is None:
        store = s.uploads = {}
    now = time.time()
    for owner in list(store):
        for k in [k for k, v in store[owner].items() if v["expires"] < now]:
            del store[owner][k]
    return store.setdefault((w.cred.name, w.employee), {})


async def _images(bs: BookStack, meta: dict, resolver, page_html: str, w: Who) -> writes.Images:
    async def lookup(image_id: int):
        try:
            return await bs.get(f"image-gallery/{image_id}")
        except BookStackError:
            return None
    return writes.Images(meta["gallery"], resolver, lookup, set(_uploads(w)), page_html,
                         st().s.embed_sources, bs.public_url)


async def _push_uploads(bs: BookStack, page_id: int, keys: list[str], w: Who) -> dict[str, str]:
    store, urls = _uploads(w), {}
    for key in keys:
        u = store.get(key)
        if u is None:
            raise ToolError(f"unknown_image: kb://upload/{key} expired before the write; nothing was saved")
        img = await bs.upload_image(page_id, u["data"], f"{u['name']}.{UPLOAD_TYPES[u['mime']]}",
                                    u["mime"], u["name"])
        urls[key] = img["url"]
    return urls


def _merged_tags(page: dict, extra: list[dict] | None = None) -> list[dict]:
    tags = [{"name": t["name"], "value": t.get("value") or ""} for t in page.get("tags", [])]
    for t in extra or []:
        tags.append({"name": t["name"], "value": t.get("value") or ""})
    if not any(t["name"] == AI_TAG for t in tags):
        tags.append({"name": AI_TAG, "value": ""})
    return tags


async def _reindex(page_id: int) -> bool:
    try:
        await st().indexer.index_page(page_id)
        return True
    except Exception:
        log.exception("reindex after write failed for page %s; the webhook or reconcile will catch up", page_id)
        return False


async def _load(bs: BookStack, page_id: int):
    page = await bs.page(page_id)
    if page.get("draft"):
        raise BookStackError(404, "draft")
    meta, blocks, resolver = await load_page(bs, page_id)
    return page, meta, blocks, resolver


def _version_check(page: dict, base_revision: int) -> None:
    now = page.get("revision_count")
    if now != base_revision:
        raise ToolError(f"revision_conflict: the page is at revision {now}, not {base_revision}; someone changed it "
                        "after you read it. Call read_page again and redo the edit on the new text.")


async def _save(tool: str, w: Who, bs: BookStack, page: dict, meta: dict, plan: writes.Plan,
                a: Answer) -> CallToolResult:
    """Write a confirmed plan, log it and re-index the page."""
    pid = page["id"]
    before = page.get("markdown") if plan.editor == "markdown" else page.get("raw_html")
    row = {"employee": w.employee, "key_name": w.cred.name, "client": w.client, "tool": tool,
           "page_id": pid, "page_name": page["name"], "confirmed_by": a.via,
           "editor": plan.editor, "before_content": before, "before_revision": page.get("revision_count"),
           "stats": plan.stats}
    try:
        urls = await _push_uploads(bs, pid, plan.uploads, w)
        body = {"changelog": changelog(f"[AI] edit · {w.employee}"), "tags": _merged_tags(page)}
        if plan.editor == "markdown":
            body["markdown"] = writes.fill_uploads(plan.markdown, urls)
        else:
            body["html"] = writes.fill_uploads(plan.html, urls)
        saved = await bs.put(f"pages/{pid}", body)
        if "raw_html" not in saved:
            saved = await bs.page(pid)
    except (BookStackError, ToolError) as e:
        err = e if isinstance(e, ToolError) else edit_error(e)
        row.update(status="failed", error=str(err))
        cid = await st().db.add_change(row)
        write_log({**_log_fields(row), "change_id": cid})
        raise err
    row.update(status="saved", after_revision=saved.get("revision_count"),
               after_content=body.get("markdown") or body.get("html"),
               after_hash=writes.content_hash(saved.get("raw_html", "")))
    cid = await st().db.add_change(row)
    write_log({**_log_fields(row), "change_id": cid})
    indexed = await _reindex(pid)
    data = {"status": "saved", "change_id": cid, "page_id": pid, "revision": row["after_revision"],
            "url": meta["url"], "link": meta["link"], "stats": plan.stats, "indexed": indexed}
    text = (f"Saved \"{page['name']}\", now revision {row['after_revision']}. Change #{cid}; "
            f"to undo it, call undo_change(change_id={cid}).\n{meta['url']}")
    return result(text, data)


async def revisions_url(bs: BookStack, page: dict) -> str:
    book = await _entity(bs, "book", page["book_id"])
    if book.get("slug"):
        return f"{bs.page_url(dict(page, book_slug=book['slug']))}/revisions"
    return bs.page_link(page["id"])


def _log_fields(row: dict) -> dict:
    return {k: row.get(k) for k in ("tool", "status", "employee", "key_name", "client", "page_id",
                                    "confirmed_by", "before_revision", "after_revision", "stats", "error")}


# ---- edit_page ---------------------------------------------------------------------
class EditOp(BaseModel):
    op: Literal["replace", "insert", "delete", "str_replace"] = Field(description=(
        "Block pages: replace (new content for the block), insert (new block(s) after/before the block), "
        "delete (remove the block) or str_replace (one exact piece of text inside the block). "
        "Markdown pages: str_replace (exact text of the source, unique in it; new \"\" removes it) or "
        "insert (lines after source line `line`)."))
    block: str | None = Field(None, pattern=r"^b\d+$", description=(
        "Block pages only: block id from read_page, e.g. b7. Leave out on Markdown pages."))
    line: int | None = Field(None, ge=0, description=(
        "Markdown pages, insert only: insert after this source line from read_page (0 = top of the page)."))
    position: Literal["after", "before"] = Field("after", description="Block pages, insert only.")
    content: str | None = Field(None, description=(
        "replace/insert. Block pages: Markdown, or HTML for an html block (keep its HTML layout). "
        "Markdown pages: the source lines to insert, as they should appear. "
        "Images: ![alt](kb://img/N) for existing ones, kb://upload/... from upload_image for new ones."))
    old: str | None = Field(None, description=(
        "str_replace: exact text, unique in the block (block pages) or in the whole source (Markdown pages); "
        "copy it without read_page's line numbers."))
    new: str | None = Field(None, description="str_replace: what replaces it.")


def _ops(ops: list[EditOp]) -> list[writes.Op]:
    return [writes.Op(o.op, o.block, o.position, o.content, o.old, o.new, o.line) for o in ops]


async def _plan_edit(w: Who, page_id: int, base_revision: int, ops: list[EditOp]):
    bs = st().bs(w.cred)
    page, meta, blocks, resolver = await _load(bs, page_id)
    _version_check(page, base_revision)    # first: ops refer to the revision that was read
    images = await _images(bs, meta, resolver, page.get("raw_html", ""), w)
    if meta["editor"] == "markdown":
        src = mdsource.view(page.get("markdown") or "", meta["gallery"])
        plan = await mdsource.plan_edit(page, src, _ops(ops), images)
    else:
        plan = await writes.plan_edit(page, blocks, _ops(ops), images)
    return bs, page, meta, plan


async def confirm_edit(page_id: int, base_revision: int, ops: list[EditOp], ctx: Context):
    w = who(ctx)
    try:
        bs, page, meta, plan = await _plan_edit(w, page_id, base_revision, ops)
    except (writes.EditError, BookStackError) as e:
        raise edit_error(e)
    return await ask(ctx, w.cred, f"Change \"{page['name']}\"?\n\n{plan.diff}")


@mcp.tool(description=(
    "Change a knowledge base page. Read the page with read_page first and pass its revision as base_revision. "
    "Block pages (editor wysiwyg): ops refer to block ids (b1, b2...) of that revision: replace, insert "
    "(after/before), delete or str_replace (exact, unique text inside one block). md and heading blocks take "
    "Markdown; html blocks take HTML; media blocks take one <iframe>, <video> or <audio> element whose source is "
    "on the server's allowed list (ALLOWED_IFRAME_SOURCES, as in BookStack). To add a video or iframe, insert "
    "that element alone on its own line (same allowed list). Read-only blocks (drawio, include) cannot be changed. "
    "New scripts, styles, forms, event handlers and javascript: links are refused, never silently removed.\n"
    "Markdown pages (editor markdown): read_page shows the Markdown source with line numbers, and ops edit that "
    "source like a text editor: str_replace (old: exact text, unique in the source; new \"\" removes it) or "
    "insert (content goes after source line `line`; 0 = top). No block ids. Ops apply in order, and line numbers "
    "count the source as left by the ops before. Lines you do not touch are kept exactly. Raw HTML in the source "
    "is fine, but new scripts, styles, event handlers, embeds from sources off the allowed list and images from "
    "outside BookStack are refused, and draw.io diagrams and {{@...}} includes must stay unchanged.\n"
    "The person is shown the change and must agree in their chat app before anything is written; if they "
    "decline, status is declined and nothing changed. Returns change_id for undo_change."))
async def edit_page(
    page_id: int,
    base_revision: Annotated[int, Field(description="The page revision you read (read_page page.revision).")],
    ops: Annotated[list[EditOp], Field(min_length=1, max_length=20)],
    ctx: Context,
    confirm: Annotated[ElicitationResult[Confirm], Resolve(confirm_edit)],
) -> CallToolResult:
    w = who(ctx)
    a = answer_of(confirm)
    if a.action != "accept":
        return declined("edit_page", w, page_id, a)
    try:
        bs, page, meta, plan = await _plan_edit(w, page_id, base_revision, ops)
    except (writes.EditError, BookStackError) as e:
        raise edit_error(e)
    return await _save("edit_page", w, bs, page, meta, plan, a)


# ---- replace_page ---------------------------------------------------------------------
async def _plan_replace(w: Who, page_id: int, base_revision: int, content: str):
    bs = st().bs(w.cred)
    page, meta, blocks, resolver = await _load(bs, page_id)
    _version_check(page, base_revision)
    images = await _images(bs, meta, resolver, page.get("raw_html", ""), w)
    if meta["editor"] == "markdown":
        src = mdsource.view(page.get("markdown") or "", meta["gallery"])
        plan = await mdsource.plan_replace(page, src, content, images)
    else:
        plan = await writes.plan_replace(page, blocks, content, images)
    return bs, page, meta, plan


async def confirm_replace(page_id: int, base_revision: int, content: str, ctx: Context):
    w = who(ctx)
    try:
        bs, page, meta, plan = await _plan_replace(w, page_id, base_revision, content)
    except (writes.EditError, BookStackError) as e:
        raise edit_error(e)
    return await ask(ctx, w.cred, f"Rewrite \"{page['name']}\"?\n\n{plan.diff}")


@mcp.tool(description=(
    "Rewrite a whole page (for restructuring; prefer edit_page for local changes). Pass the revision you read "
    "as base_revision. The person must agree in their chat app before anything is written.\n"
    "Block pages (editor wysiwyg): content is the full new page in Markdown. Keep a block unchanged, including "
    "every read-only block, with a line <!-- kb:keep bN --> where it should go; a media block left out is "
    "deleted (change one with edit_page). A new <iframe>, <video> or <audio> element alone on its own line "
    "becomes a media block if its source is on the allowed list.\n"
    "Markdown pages (editor markdown): content is the full new Markdown source, without read_page's line "
    "numbers. The same checks as edit_page apply."))
async def replace_page(
    page_id: int,
    base_revision: int,
    content: Annotated[str, Field(min_length=1)],
    ctx: Context,
    confirm: Annotated[ElicitationResult[Confirm], Resolve(confirm_replace)],
) -> CallToolResult:
    w = who(ctx)
    a = answer_of(confirm)
    if a.action != "accept":
        return declined("replace_page", w, page_id, a)
    try:
        bs, page, meta, plan = await _plan_replace(w, page_id, base_revision, content)
    except (writes.EditError, BookStackError) as e:
        raise edit_error(e)
    return await _save("replace_page", w, bs, page, meta, plan, a)


# ---- create_page -----------------------------------------------------------------------
class Tag(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    value: str = ""


async def _plan_create(w: Who, book_id: int | None, chapter_id: int | None, markdown: str):
    if bool(book_id) == bool(chapter_id):
        raise ToolError("bad_op: pass book_id or chapter_id (one of them)")
    bs = st().bs(w.cred)
    try:
        if chapter_id:
            ch = await bs.chapter(chapter_id)
            book = await bs.book(ch["book_id"])
            where = f"{book['name']} > {ch['name']}"
        else:
            book = await bs.book(book_id)
            where = book["name"]
        images = writes.Images([], page_blocks({"id": 0, "raw_html": ""})[1], _no_lookup(bs),
                               set(_uploads(w)), "", st().s.embed_sources, bs.public_url)
        html, preview = await writes.plan_create(markdown, images)
    except BookStackError as e:
        if e.status in (403, 404):
            raise ToolError("not_found: that book or chapter does not exist or this account may not view it")
        raise edit_error(e)
    except writes.EditError as e:
        raise edit_error(e)
    return bs, where, html, preview, images.used_uploads


def _no_lookup(bs: BookStack):
    async def lookup(image_id: int):
        try:
            return await bs.get(f"image-gallery/{image_id}")
        except BookStackError:
            return None
    return lookup


async def confirm_create(name: str, markdown: str, ctx: Context,
                         book_id: int | None = None, chapter_id: int | None = None,
                         tags: list[Tag] | None = None):
    w = who(ctx)
    _, where, _, preview, _ = await _plan_create(w, book_id, chapter_id, markdown)
    lines = [f"Create \"{name}\" in {where}?"]
    if tags:
        lines.append("Tags: " + ", ".join(f"{t.name}={t.value}" if t.value else t.name for t in tags))
    return await ask(ctx, w.cred, "\n".join(lines) + "\n\n" + writes._cap(preview))


@mcp.tool(description=(
    "Create a new page in a book (book_id) or chapter (chapter_id) from Markdown. Search first so you do not "
    "duplicate an existing page. A video or iframe goes in as an <iframe>, <video> or "
    "<audio> element alone on its own line, with a source on the allowed list. The person must agree in their chat app before the page is created. "
    "New pages cannot be undone with undo_change; they are deleted in BookStack."))
async def create_page(
    name: Annotated[str, Field(min_length=1, max_length=255)],
    markdown: Annotated[str, Field(min_length=1)],
    ctx: Context,
    confirm: Annotated[ElicitationResult[Confirm], Resolve(confirm_create)],
    book_id: int | None = None,
    chapter_id: int | None = None,
    tags: list[Tag] | None = None,
) -> CallToolResult:
    w = who(ctx)
    a = answer_of(confirm)
    if a.action != "accept":
        return declined("create_page", w, None, a)
    bs, where, html, _, uploads = await _plan_create(w, book_id, chapter_id, markdown)
    body = {"name": name, "html": html, "changelog": changelog(f"[AI] create · {w.employee}"),
            "tags": _merged_tags({}, [t.model_dump() for t in tags or []])}
    body["chapter_id" if chapter_id else "book_id"] = chapter_id or book_id
    row = {"employee": w.employee, "key_name": w.cred.name, "client": w.client, "tool": "create_page",
           "page_name": name, "confirmed_by": a.via, "editor": "wysiwyg",
           "stats": {"blocks": html.count("</")}}
    try:
        page = await bs.post("pages", body)
        row["page_id"] = page["id"]
        if uploads:   # images need the page to exist first
            urls = await _push_uploads(bs, page["id"], uploads, w)
            page = await bs.put(f"pages/{page['id']}", {
                "html": writes.fill_uploads(html, urls),
                "changelog": changelog(f"[AI] create · {w.employee}")})
    except (BookStackError, ToolError) as e:
        err = e if isinstance(e, ToolError) else edit_error(e)
        row.update(status="failed", error=str(err))
        cid = await st().db.add_change(row)
        write_log({**_log_fields(row), "change_id": cid})
        raise err
    row.update(status="saved", after_revision=page.get("revision_count"),
               after_content=page.get("raw_html") or page.get("html"),
               after_hash=writes.content_hash(page.get("raw_html", "")))
    cid = await st().db.add_change(row)
    write_log({**_log_fields(row), "change_id": cid})
    st()._visible.clear()    # a new page: let search see it now, not after the visibility cache expires
    indexed = await _reindex(page["id"])
    book = await _entity(bs, "book", page["book_id"])
    url = bs.page_url(dict(page, book_slug=book["slug"])) if book.get("slug") else bs.page_link(page["id"])
    return result(f"Created \"{name}\" (page {page['id']}) in {where}.\n{url}",
                  {"status": "saved", "change_id": cid, "page_id": page["id"], "revision": row["after_revision"],
                   "url": url, "link": bs.page_link(page["id"]), "indexed": indexed})


# ---- upload_image ------------------------------------------------------------------------
@mcp.tool(description=(
    "Stage an image for an edit. Pass the image as base64 (PNG, JPEG, GIF or WebP, up to 5 MB). Returns a "
    "kb://upload/... ref to use in edit_page, replace_page or create_page content as ![alt](ref). Nothing is "
    "stored in BookStack until the person agrees to that edit. Staged images expire after an hour."))
async def upload_image(
    image: Annotated[str, Field(description="Base64 image data (no data: prefix needed).")],
    mime_type: Literal["image/png", "image/jpeg", "image/gif", "image/webp"],
    name: Annotated[str, Field(min_length=1, max_length=80, description="Short file name, no extension.")],
    alt: Annotated[str, Field(max_length=200, description="What the image shows, for people and search.")],
    ctx: Context,
) -> CallToolResult:
    w = who(ctx)
    raw = image.split(",", 1)[1] if image.startswith("data:") else image
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("bad_image: image is not valid base64")
    if not data or len(data) > UPLOAD_MAX_BYTES:
        raise ToolError(f"bad_image: the image must be 1 byte to {UPLOAD_MAX_BYTES // 1024 // 1024} MB")
    from PIL import Image as PILImage
    import io
    try:
        fmt = (PILImage.open(io.BytesIO(data)).format or "").lower()
    except Exception:
        raise ToolError("bad_image: not an image file")
    if UPLOAD_TYPES[mime_type] not in (fmt, "jpg" if fmt == "jpeg" else fmt):
        raise ToolError(f"bad_image: the data is {fmt or 'unknown'}, not {mime_type}")
    key = secrets.token_hex(6)
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in name)[:80] or "image"
    _uploads(w)[key] = {"data": data, "mime": mime_type, "name": safe, "alt": alt,
                        "expires": time.time() + UPLOAD_TTL_SECONDS}
    ref = f"kb://upload/{key}"
    return result(f"Staged. Use ![{alt}]({ref}) in the page content.",
                  {"ref": ref, "markdown": f"![{alt}]({ref})", "bytes": len(data),
                   "expires_in_seconds": UPLOAD_TTL_SECONDS})


# ---- undo_change ---------------------------------------------------------------------------
@mcp.tool(description=(
    "Undo one of your own saved changes (change_id from edit_page or replace_page). Works only while the page "
    "is unchanged since that save; otherwise returns undo_conflict and a link to the page's revision history "
    "in BookStack. New pages cannot be undone here."))
async def undo_change(change_id: int, ctx: Context) -> CallToolResult:
    w = who(ctx)
    s = st()
    row = await s.db.get_change(change_id)
    if row is None or row["employee"] != w.employee or row["key_name"] != w.cred.name:
        raise ToolError("change_not_found: no change with that id was made by you")
    if row["tool"] == "create_page":
        raise ToolError("cannot_undo_create: a new page cannot be undone here; delete it in BookStack "
                        f"({s.bs(w.cred).page_link(row['page_id'])})")
    if row["status"] != "saved":
        raise ToolError(f"not_undoable: change #{change_id} is {row['status']}")
    bs = s.bs(w.cred)
    try:
        page = await bs.page(row["page_id"])
    except BookStackError as e:
        raise edit_error(e)
    if (page.get("revision_count") != row["after_revision"]
            or writes.content_hash(page.get("raw_html", "")) != row["after_hash"]):
        raise ToolError(f"undo_conflict: the page changed after change #{change_id} (now revision "
                        f"{page.get('revision_count')}), so undoing could lose later edits. Compare and restore "
                        f"in BookStack's revision history: {await revisions_url(bs, page)}")
    field = "markdown" if row["editor"] == "markdown" else "html"
    body = {field: row["before_content"] or "",
            "changelog": changelog(f"[AI] Undo #{change_id} · {w.employee}")}
    try:
        saved = await bs.put(f"pages/{row['page_id']}", body)
    except BookStackError as e:
        raise edit_error(e)
    await s.db.mark_undone(change_id, saved.get("revision_count"))
    write_log({"tool": "undo_change", "status": "undone", "change_id": change_id, "employee": w.employee,
               "key_name": w.cred.name, "client": w.client, "page_id": row["page_id"],
               "after_revision": saved.get("revision_count")})
    indexed = await _reindex(row["page_id"])
    return result(f"Undid #{change_id}: \"{page['name']}\" is back to its content before the change (revision {saved.get('revision_count')}).",
                  {"status": "undone", "change_id": change_id, "page_id": row["page_id"],
                   "revision": saved.get("revision_count"), "indexed": indexed})


# ---- kb_page_history ------------------------------------------------------------------------
@mcp.tool(description=(
    "Recent AI changes to a page (who asked, saved/undone/failed) plus its current revision and a link "
    "to the full revision history in BookStack."))
async def kb_page_history(page_id: int, ctx: Context,
                          limit: Annotated[int, Field(ge=1, le=50)] = 10) -> CallToolResult:
    w = who(ctx)
    bs = st().bs(w.cred)
    try:
        page = await bs.page(page_id)     # only pages this account may view
    except BookStackError as e:
        raise edit_error(e)
    rows = await st().db.page_changes(page_id, limit)
    history = await revisions_url(bs, page)
    changes = [{"change_id": r["change_id"], "at": r["created_at"].isoformat(timespec="seconds"),
                "employee": r["employee"], "client": r["client"], "tool": r["tool"],
                "status": r["status"], "confirmed_by": r["confirmed_by"],
                "revision": r["after_revision"], "undo_revision": r["undo_revision"]} for r in rows]
    lines = [f"\"{page['name']}\" is at revision {page.get('revision_count')}. Full revision history: {history}"]
    lines += [f"#{c['change_id']} {c['at']} {c['employee']} {c['tool']} {c['status']}"
              + (f" -> revision {c['revision']}" if c["revision"] else "") for c in changes]
    if not changes:
        lines.append("No AI changes to this page yet.")
    return result("\n".join(lines), {"page_id": page_id, "revision": page.get("revision_count"),
                                     "revisions_url": history, "changes": changes})
