"""End-to-end test of the edit tools against the local BookStack testbed.

    python tests/edit_test.py [--mcp http://localhost:8080/mcp]

Acts as MCP clients (the agent app has already asked the person, so every
write goes straight through), including a client on the 2026-07-28 protocol.
Checks the tool annotations, the diff each write returns, the checks that
refuse a write, undo and the change log. Creates its own test pages and moves
them to the BookStack recycle bin at the end."""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx
import httpx2
import mcp_types as types
from mcp.client.client import Client
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kb_mcp import pagetext  # noqa: E402
from kb_mcp.blocks import page_blocks  # noqa: E402
KEYS = json.loads((ROOT / "config/dev-mcp-keys.json").read_text())
ADMIN_TOKEN = json.loads((ROOT / "config/.seed-admin-token.json").read_text())
BOOKSTACK = "http://localhost:6875"
API = f"{BOOKSTACK}/api"
BS_AUTH = {"Authorization": f"Token {ADMIN_TOKEN['token_id']}:{ADMIN_TOKEN['token_secret']}"}
EMPLOYEE = "david@example.com"

passed, failed = [], []


def check(name: str, cond: bool, detail: str = ""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  -- {detail}" if detail and not cond else ""))


class Asker:
    """Collects the diff each saved write returns, newest last, and any
    confirmation the server tries to ask for (it never should)."""

    def __init__(self):
        self.messages: list[str] = []     # diffs of saved writes
        self.asked: list[str] = []        # server-side confirmation requests

    async def __call__(self, context, params):
        self.asked.append(params.message)
        return types.ElicitResult(action="decline")


class Agent:
    def __init__(self, url: str, key: str, asker: Asker | None = None, user: str | None = None):
        self.url, self.key, self.asker, self.user = url, key, asker, user

    async def __aenter__(self):
        headers = {"Authorization": f"Bearer {self.key}"}
        if self.user:
            headers["X-KB-User"] = self.user
        self._http = httpx2.AsyncClient(headers=headers, timeout=60)
        self._cm = streamable_http_client(self.url, http_client=self._http)
        streams = await self._cm.__aenter__()
        self._sess = ClientSession(streams[0], streams[1], elicitation_callback=self.asker)
        await self._sess.__aenter__()
        await self._sess.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._sess.__aexit__(*exc)
        await self._cm.__aexit__(*exc)
        await self._http.aclose()

    async def call(self, tool: str, **args):
        r = await self._sess.call_tool(tool, args)
        text = "\n".join(c.text for c in r.content if getattr(c, "type", "") == "text")
        d = r.structured_content or {}
        if self.asker is not None and not r.is_error and d.get("diff"):
            self.asker.messages.append(d["diff"])
        return r, d, text


def png_b64(label: str) -> str:
    im = Image.new("RGB", (120, 80), (40, 120, 200))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def bs_page(pid: int) -> dict:
    return httpx.get(f"{API}/pages/{pid}", headers=BS_AUTH).json()


def line_of(d: dict, startswith: str) -> int:
    """Line number (1-based) of the first line of the page text that starts with startswith."""
    if "text" not in d:
        raise AssertionError(f"read_page failed: {json.dumps(d)[:300]}")
    lines = d["text"].split("\n")
    return d["first_line"] + next(i for i, ln in enumerate(lines) if ln.startswith(startswith))


def index_of(d: dict) -> list[dict]:
    """The blocks behind a block page's text, worked out here from the stored HTML
    (read_page itself has no block index): lines, type, src (anchor) and the
    block's text as read_page showed it. Call it before the page changes again."""
    blocks, _ = page_blocks(bs_page(d["page"]["id"]), [])
    shown = d["text"].split("\n")
    out, line = [], 1
    for u in pagetext.visible(pagetext.units_of(blocks)):
        n = u.text.count("\n") + 1
        b = u.blocks[0]
        text = "\n".join(shown[line - d["first_line"]:line - d["first_line"] + n])
        out.append({"lines": [line, line + n - 1], "type": b.type, "src": b.src, "text": text})
        line += n + 1
    return out


def block(d: dict, startswith: str) -> dict:
    """The block (lines, type, src, text) holding the first line that starts with startswith."""
    n = line_of(d, startswith)
    return next(b for b in index_of(d) if b["lines"][0] <= n <= b["lines"][1])


def line_text(d: dict, startswith: str) -> str:
    return next(ln for ln in d["text"].split("\n") if ln.startswith(startswith))


def remove_test_pages(ids: list[int]) -> None:
    """Move this run's pages, and any left by an aborted run, to the recycle bin."""
    leftovers = httpx.get(f"{API}/pages", headers=BS_AUTH, params={"count": 500}).json().get("data", [])
    ids = set(ids) | {p["id"] for p in leftovers if p["name"].startswith(("AI edit test ", "AI md test "))}
    for p in ids:
        httpx.delete(f"{API}/pages/{p}", headers=BS_AUTH)


async def main(mcp_url: str):
    created: list[int] = []
    remove_test_pages([])
    try:
        await run(mcp_url, created)
    finally:
        remove_test_pages(created)
    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        print("failed:", failed)
        sys.exit(1)


async def run(mcp_url: str, created: list[int]):
    stamp = time.strftime("%H%M%S")
    asker = Asker()
    async with Agent(mcp_url, KEYS["agent-admin"], asker, EMPLOYEE) as admin:
        # ---- annotations: apps ask the person before any tool that is not read-only
        ann = {t.name: t.annotations for t in (await admin._sess.list_tools()).tools}
        reads = {"kb_search", "kb_browse", "read_page", "view_image", "kb_page_history"}
        check("read tools are marked readOnlyHint true",
              all(ann[n] and ann[n].read_only_hint is True for n in reads), str({n: ann.get(n) for n in reads}))
        check("edit_page, create_page and upload_image are writes, not destructive",
              all(ann[n] and ann[n].read_only_hint is False and ann[n].destructive_hint is False
                  for n in ("edit_page", "create_page", "upload_image")))
        check("replace_page and undo_change are marked destructive",
              all(ann[n] and ann[n].read_only_hint is False and ann[n].destructive_hint is True
                  for n in ("replace_page", "undo_change")))

        # ---- upload + create
        _, d, _ = await admin.call("upload_image", image=png_b64("coffee"), mime_type="image/png",
                                   name="coffee-machine", alt="Coffee machine")
        ref = d.get("ref", "")
        check("upload_image stages an image and returns kb://upload/ ref", ref.startswith("kb://upload/"), json.dumps(d))
        r, _, text = await admin.call("upload_image", image="not base64!!", mime_type="image/png", name="x", alt="x")
        check("upload_image rejects bad data", r.is_error and "bad_image" in text, text)

        md = ("## Purpose\n\nThis page was written by the edit test. It explains how the control room "
              "coffee machine is cleaned so that the night shift and the day shift do it the same way.\n\n"
              "## Steps\n\n1. Empty the drip tray.\n2. Run the cleaning cycle twice.\n3. Wipe the steam wand.\n\n"
              f"![Coffee machine]({ref})\n\n"
              "## Notes\n\nDescale the machine every month. Use only the approved descaler from the store.\n")
        n0 = len(asker.messages)
        _, d, text = await admin.call("create_page", book_id=1, name=f"AI edit test {stamp}", markdown=md,
                                      tags=[{"name": "topic", "value": "test"}])
        check("create_page: the page is created and the result carries its diff",
              d.get("status") == "saved" and len(asker.messages) == n0 + 1, json.dumps(d)[:300])
        pid = d.get("page_id")
        created.append(pid)
        check("create_page: the diff shows name, place and content",
              f"AI edit test {stamp}" in asker.messages[-1] and "Operations Manual" in asker.messages[-1]
              and "+ 2. Run the cleaning cycle twice." in asker.messages[-1], asker.messages[-1][:400])
        raw = bs_page(pid)
        tags = {t["name"] for t in raw.get("tags", [])}
        check("create_page: ai-edited and given tags set", {"ai-edited", "topic"} <= tags, str(tags))

        _, page, text = await admin.call("read_page", page_id=pid)
        img = [b for b in index_of(page) if b["type"] == "image"]
        check("create_page: staged image uploaded to the new page's gallery",
              img and "![Coffee machine](kb://img/" in page["text"], page.get("text", "")[:400])
        rev = page["page"]["revision"]
        steps = block(page, "1. Empty")
        notes = block(page, "Descale")

        # ---- edit_page
        n0 = len(asker.messages)
        _, d, text = await admin.call("edit_page", page_id=pid, base_revision=rev,
                                      ops=[{"op": "str_replace", "old": "twice", "new": "three times"}])
        check("edit_page: saved at once with a new revision and change_id",
              d.get("status") == "saved" and d.get("revision", 0) > rev and d.get("change_id"), json.dumps(d))
        msg = asker.messages[-1] if len(asker.messages) > n0 else ""
        check("the result carries the block diff, also in its text",
              "- 2. Run the cleaning cycle twice." in msg and "+ 2. Run the cleaning cycle three times." in msg
              and "  1. Empty the drip tray." in msg and msg in text, msg[:500])
        check("the server never asks for a confirmation itself", not asker.asked, str(asker.asked)[:200])
        edit1 = d.get("change_id")
        _, page2, _ = await admin.call("read_page", page_id=pid)
        steps2 = block(page2, "1. Empty")
        check("edit keeps the block's anchor (links to it still land)", steps2["src"] == steps["src"],
              f"{steps['src']} -> {steps2['src']}")
        check("edited text is in the page", "three times" in page2["text"])
        _, s, _ = await admin.call("kb_search", query="cleaning cycle three times coffee", top_k=3)
        hit = [x for x in s["results"] if x["page_id"] == pid]
        check("index is updated right after the save",
              hit and "three times" in json.dumps(hit) and d.get("indexed") is True, json.dumps(s)[:300])
        rev = page2["page"]["revision"]
        notes_text = line_text(page2, "Descale")
        delete_notes = [{"op": "str_replace", "old": notes_text, "new": ""}]

        # ---- checks that refuse the write
        n0 = len(asker.messages)
        r, _, text = await admin.call("edit_page", page_id=pid, base_revision=rev - 1,
                                      ops=delete_notes)
        check("stale base_revision -> revision_conflict", r.is_error and "revision_conflict" in text, text)
        r, _, text = await admin.call("edit_page", page_id=pid, base_revision=rev,
                                      ops=[{"op": "str_replace", "old": "banana", "new": "x"}])
        check("str_replace with unknown text -> no_match", r.is_error and "no_match" in text, text)
        r, _, text = await admin.call("edit_page", page_id=pid, base_revision=rev,
                                      ops=[{"op": "str_replace", "old": "the", "new": "a"}])
        check("str_replace with repeated text -> multiple_matches", r.is_error and "multiple_matches" in text, text)
        r, _, text = await admin.call("edit_page", page_id=pid, base_revision=rev,
                                      ops=[{"op": "insert", "line": 1,
                                            "content": "\n![x](https://example.com/x.png)"}])
        check("image from outside BookStack -> unknown_image", r.is_error and "unknown_image" in text, text)
        r, _, text = await admin.call("edit_page", page_id=pid, base_revision=rev,
                                      ops=[{"op": "insert", "line": 9999, "content": "x"}])
        check("insert past the end -> bad_op", r.is_error and "bad_op" in text, text)

        _, p7, _ = await admin.call("read_page", page_id=7)
        inc = line_text(p7, "{{@")
        r, _, text = await admin.call("edit_page", page_id=7, base_revision=p7["page"]["revision"],
                                      ops=[{"op": "str_replace", "old": inc, "new": "{{@99999}}"}])
        check("include of a page that does not exist -> include_not_visible",
              r.is_error and "include_not_visible" in text, text)

        _, p6, _ = await admin.call("read_page", page_id=6)
        callout = line_text(p6, '<p class="callout')
        r, _, text = await admin.call("edit_page", page_id=6, base_revision=p6["page"]["revision"],
                                      ops=[{"op": "str_replace", "old": callout, "new": callout[:-4]}])
        check("HTML cut in half -> unbalanced_html", r.is_error and "unbalanced_html" in text, text)
        check("none of these wrote anything", len(asker.messages) == n0 and bs_page(pid)["revision_count"] == rev
              and bs_page(6)["revision_count"] == p6["page"]["revision"], str(len(asker.messages) - n0))

        # a page with an include, rewritten to almost nothing: saved, and the diff names what went
        inc_page = httpx.post(f"{API}/pages", headers=BS_AUTH, json={
            "book_id": 1, "name": f"AI edit test include {stamp}",
            "html": "<p>Intro paragraph that the rewrite drops.</p><p>{{@6}}</p>"}).json()
        created.append(inc_page["id"])
        _, ip, _ = await admin.call("read_page", page_id=inc_page["id"])
        r, d, text = await admin.call("replace_page", page_id=inc_page["id"], base_revision=ip["page"]["revision"],
                                      content="# Only this\n\nShort.")
        check("replace_page that drops an include: saved, and the diff opens with 'Removes: page include'",
              d.get("status") == "saved" and asker.messages[-1].startswith("Removes: ")
              and "page include {{@6}}" in asker.messages[-1].split("\n\n")[0], asker.messages[-1][:400])
        check("replace_page that removes most text is not refused", not r.is_error and "+ Short." in asker.messages[-1], text)

        # ---- replace_page that sends the first blocks back as read
        _, page, _ = await admin.call("read_page", page_id=pid)
        rev = page["page"]["revision"]
        old_index = index_of(page)
        keep = "\n\n".join(b["text"] for b in old_index[:4])
        new_content = (f"{keep}\n\n## Notes\n\nDescale the machine every two weeks. Use only the approved "
                       "descaler from the store. Log each descale in the maintenance book.\n")
        _, d, text = await admin.call("replace_page", page_id=pid, base_revision=rev, content=new_content)
        check("replace_page with the first blocks as read: saved", d.get("status") == "saved", text)
        replace_id = d.get("change_id")
        check("replace_page returns a line diff",
              "- Descale the machine every month." in asker.messages[-1]
              and "+ Descale the machine every two weeks." in asker.messages[-1], asker.messages[-1][-500:])
        _, after, _ = await admin.call("read_page", page_id=pid)
        check("kept blocks keep their anchors",
              [b["src"] for b in index_of(after)[:4]] == [b["src"] for b in old_index[:4]])
        notes_h = block(after, "## Notes")
        n = line_of(page, "## Notes")
        old_notes_h = next(b for b in old_index if b["lines"][0] <= n <= b["lines"][1])
        check("rewritten block with unchanged text gets its old anchor back", notes_h["src"] == old_notes_h["src"],
              f"{old_notes_h['src']} -> {notes_h['src']}")

        # ---- undo
        _, d, text = await admin.call("undo_change", change_id=replace_id)
        check("undo_change: undone", d.get("status") == "undone", text)
        _, back, _ = await admin.call("read_page", page_id=pid)
        check("undo restores the content", back["text"] == page["text"], back["text"][:300])
        r, _, text = await admin.call("undo_change", change_id=replace_id)
        check("undo twice -> not_undoable", r.is_error and "not_undoable" in text, text)
        r, _, text = await admin.call("undo_change", change_id=edit1)
        check("undo of an older change after later edits -> undo_conflict with history link",
              r.is_error and "undo_conflict" in text and "/revisions" in text, text)

        # undo_conflict: someone edits in BookStack after the AI save
        rev = back["page"]["revision"]
        _, d, _ = await admin.call("edit_page", page_id=pid, base_revision=rev,
                                   ops=[{"op": "insert", "line": back["total_lines"],
                                         "content": "\nTip: keep spare filters."}])
        tip_change = d.get("change_id")
        raw = bs_page(pid)
        httpx.put(f"{API}/pages/{pid}", headers=BS_AUTH,
                  json={"html": raw["raw_html"] + "<p>Edited by a person in BookStack.</p>"}).raise_for_status()
        r, _, text = await admin.call("undo_change", change_id=tip_change)
        check("page edited by a person after the save -> undo_conflict", r.is_error and "undo_conflict" in text, text)

        r, _, text = await admin.call("undo_change", change_id=0)
        check("unknown change id -> change_not_found", r.is_error and "change_not_found" in text, text)

        # ---- kb_page_history
        _, h, text = await admin.call("kb_page_history", page_id=pid)
        statuses = [c["status"] for c in h.get("changes", [])]
        check("kb_page_history lists AI changes newest first",
              statuses[:3] == ["saved", "undone", "saved"] and h["changes"][-1]["tool"] == "create_page", str(statuses))
        check("history records the person (X-KB-User) on every change",
              all(c["employee"] == EMPLOYEE and "confirmed_by" not in c for c in h["changes"]),
              json.dumps(h["changes"])[:300])

    # ---- same key, different person: cannot undo someone else's change
    async with Agent(mcp_url, KEYS["agent-admin"], Asker(), "someone.else@example.com") as other:
        r, _, text = await other.call("undo_change", change_id=edit1)
        check("another person cannot undo it -> change_not_found", r.is_error and "change_not_found" in text, text)
        _, page, _ = await other.call("read_page", page_id=pid)
        rev = page["page"]["revision"]

    # ---- a client with no elicitation support writes the same way (the app asked first)
    async with Agent(mcp_url, KEYS["gateway"], None, EMPLOYEE) as plain:
        _, d, text = await plain.call("edit_page", page_id=pid, base_revision=rev,
                                      ops=[{"op": "insert", "line": 1, "content": "\nAdded by a client without elicitation."}])
        check("client without elicitation support: saved", d.get("status") == "saved", text)
        approval_change = d.get("change_id")
        rev = d.get("revision", rev)

    # ---- contractor may read the page but not edit it in BookStack
    async with Agent(mcp_url, KEYS["agent-contractor"], Asker(), "casey@example.com") as contractor:
        r, _, text = await contractor.call("edit_page", page_id=pid, base_revision=rev,
                                           ops=[{"op": "insert", "line": 1, "content": "\nContractor text."}])
        check("account without edit rights -> not_permitted", r.is_error and "not_permitted" in text, text)
        r, _, text = await contractor.call("undo_change", change_id=approval_change)
        check("other key cannot undo -> change_not_found", r.is_error and "change_not_found" in text, text)

    # ---- 2026-07-28 protocol: a write is one call, with no confirmation round
    modern_asker = Asker()
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {KEYS['agent-admin']}", "X-KB-User": EMPLOYEE},
                              timeout=60)
    try:
        async with Client(streamable_http_client(mcp_url, http_client=http), mode="2026-07-28",
                          elicitation_callback=modern_asker) as client:
            check("modern client negotiated 2026-07-28", client.protocol_version == "2026-07-28", client.protocol_version)
            r = await client.call_tool("edit_page", {"page_id": pid, "base_revision": rev,
                                                     "ops": [{"op": "insert", "line": 1, "content": "\nAdded over the new protocol."}]})
            d = r.structured_content or {}
            check("modern protocol: saved without any confirmation round",
                  d.get("status") == "saved" and not modern_asker.asked,
                  json.dumps(d)[:300] + f" asked={len(modern_asker.asked)}")
    except Exception as e:
        check("modern protocol client works", False, repr(e))
    finally:
        await http.aclose()

    # ---- Markdown-editor page: written back as Markdown
    async with Agent(mcp_url, KEYS["agent-admin"], Asker(), EMPLOYEE) as admin:
        mdpage = httpx.post(f"{API}/pages", headers=BS_AUTH, json={
            "book_id": 2, "name": f"AI md test {stamp}",
            "markdown": "## Alpha\n\nAlpha text for the markdown edit test.\n\n## Beta\n\n- one\n- two\n"}).json()
        created.append(mdpage["id"])
        before_md = bs_page(mdpage["id"])["markdown"]
        _, page, _ = await admin.call("read_page", page_id=mdpage["id"])
        check("read_page on a Markdown page returns its source", page.get("source", "").startswith("## Alpha")
              and "blocks" not in page, json.dumps(page)[:300])
        _, d, text = await admin.call("edit_page", page_id=mdpage["id"], base_revision=page["page"]["revision"],
                                      ops=[{"op": "str_replace", "old": "Alpha text", "new": "Alpha words"}])
        raw = bs_page(mdpage["id"])
        check("Markdown page stays a Markdown page, only the replaced text changes",
              d.get("status") == "saved" and raw["editor"] == "markdown"
              and raw["markdown"] == before_md.replace("Alpha text", "Alpha words"), raw.get("markdown", "")[:200])
        _, d, text = await admin.call("undo_change", change_id=d.get("change_id"))
        check("undo on a Markdown page restores the Markdown source", bs_page(mdpage["id"])["markdown"] == before_md, text)

        r, _, text = await admin.call("undo_change", change_id=(await admin.call(
            "kb_page_history", page_id=pid))[1]["changes"][-1]["change_id"])
        check("a created page cannot be undone -> cannot_undo_create", r.is_error and "cannot_undo_create" in text, text)

    # ---- revision history summary and write log
    try:
        out = subprocess.run(["docker", "exec", "kb-mcp-bookstack-db-1", "sh", "-c",
                              'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" bookstack -N -e '
                              f'"select summary from page_revisions where page_id={pid} order by id"'],
                             capture_output=True, text=True, timeout=20).stdout
        check("BookStack revision summary says AI, the kind of change and the person",
              f"[AI] edit · {EMPLOYEE}" in out and "[AI] Undo #" in out, out[-400:])
        logs = subprocess.run(["docker", "logs", "kb-mcp-kb-mcp-1"], capture_output=True, text=True, timeout=20)
        lines = [json.loads(x) for x in (logs.stdout + logs.stderr).splitlines() if x.startswith('{"ts"')]
        kinds = {(x["tool"], x["status"]) for x in lines if x.get("kind") == "kb_write"}
        check("one JSON log line per write attempt",
              {("edit_page", "saved"), ("replace_page", "saved"), ("undo_change", "undone"),
               ("edit_page", "failed"), ("create_page", "saved")} <= kinds, str(sorted(kinds)))
    except FileNotFoundError:
        print("     (docker not available: skipped revision summary and log checks)")



if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mcp", default="http://localhost:8080/mcp")
    a = ap.parse_args()
    asyncio.run(main(a.mcp))
