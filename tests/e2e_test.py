"""End-to-end test of the read-only MCP server against the local BookStack testbed.

    python tests/e2e_test.py [--mcp http://localhost:8080/mcp] [--webhook]

Uses the MCP keys in config/dev-mcp-keys.json (written by testbed/seed.py)."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edit_test import block, index_of, line_of, line_text  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
KEYS = json.loads((ROOT / "config/dev-mcp-keys.json").read_text())
ADMIN_TOKEN = json.loads((ROOT / "config/.seed-admin-token.json").read_text())
BOOKSTACK = "http://localhost:6875"

passed, failed = [], []


def check(name: str, cond: bool, detail: str = ""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  -- {detail}" if detail and not cond else ""))


class Agent:
    def __init__(self, url: str, key: str):
        self.url, self.key = url, key

    async def __aenter__(self):
        self._http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.key}"}, timeout=60)
        self._cm = streamable_http_client(self.url, http_client=self._http)
        streams = await self._cm.__aenter__()
        self._sess = ClientSession(streams[0], streams[1])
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
        return r, (r.structured_content or {}), text


def page_ids(results: list[dict]) -> set[int]:
    return {r["page_id"] for r in results}


async def main(mcp_url: str, with_webhook: bool):
    base = mcp_url.rsplit("/mcp", 1)[0]
    r = httpx.post(mcp_url, json={})
    check("no key -> 401", r.status_code == 401, str(r.status_code))
    r = httpx.post(mcp_url, json={}, headers={"Authorization": "Bearer wrong"})
    check("wrong key -> 401", r.status_code == 401, str(r.status_code))

    async with Agent(mcp_url, KEYS["agent-admin"]) as admin, Agent(mcp_url, KEYS["agent-contractor"]) as contractor:
        tools = {t.name for t in (await admin._sess.list_tools()).tools}
        check("4 read tools + 6 edit tools listed",
              tools == {"kb_search", "kb_browse", "read_page", "view_image",
                        "edit_page", "replace_page", "create_page", "upload_image", "undo_change",
                        "kb_page_history"}, str(tools))
        prompts = {p.name for p in (await admin._sess.list_prompts()).prompts}
        check("no citation prompt: pages are cited by url", "citation_protocol" not in prompts, str(prompts))

        # --- search: typed sub-queries
        _, d, text = await admin.call("kb_search", searches=[
            {"type": "lex", "query": "PLC backup"},
            {"type": "vec", "query": "How often are PLC programs backed up?"},
            {"type": "hyde", "query": "PLC programs are backed up every week to the NAS."}])
        top = d["results"][0]
        check("typed search: backup page ranks first", top["page_id"] == 6, json.dumps(top)[:300])
        check("matched_by names the sub-queries that found the passage",
              set(top["matched_by"]) <= {"lex#1", "vec#2", "hyde#3"} and "lex#1" in top["matched_by"]
              and any(m.startswith(("vec", "hyde")) for m in top["matched_by"]), str(top["matched_by"]))
        check("search passages carry type and content, no src handle",
              all(set(b) == {"type", "content"} for r in d["results"] for b in r["blocks"]), json.dumps(top["blocks"])[:300])
        check("search text uses <source type> blocks", '<source type="' in text and "src=" not in text)
        check("every search hit carries its page url to cite, also in the text",
              all("/books/" in r["url"] and "/page/" in r["url"] for r in d["results"]) and top["url"] in text,
              json.dumps([r["url"] for r in d["results"]]))
        check("at most 3 passages per page",
              all(sum(1 for r in d["results"] if r["page_id"] == p) <= 3 for p in page_ids(d["results"])))

        _, d, _ = await admin.call("kb_search", searches=[{"type": "lex", "query": '"engineering NAS"'}])
        check("lex phrase search finds the exact phrase", page_ids(d["results"]) == {6}, str(page_ids(d["results"])))
        _, d, _ = await admin.call("kb_search", searches=[{"type": "lex", "query": "backup -Friday"}])
        check("lex -excluded word drops passages that contain it",
              all("friday" not in json.dumps(r["blocks"]).lower() for r in d["results"]), str(page_ids(d["results"])))
        _, d, _ = await admin.call("kb_search", searches=[{"type": "lex", "query": "zzqx nothing like this"}])
        check("lex with no match returns no results, not an error", d.get("results") == [], json.dumps(d)[:200])

        # a plain query runs as lex + vec
        _, d, text = await admin.call("kb_search", query="How often are PLC programs backed up?")
        check("plain query runs as lex#1 and vec#2", [q["type"] for q in d["searches"]] == ["lex", "vec"]
              and d["results"] and d["results"][0]["page_id"] == 6, json.dumps(d)[:300])
        r, _, text = await admin.call("kb_search")
        check("neither searches nor query -> bad_query", r.is_error and "bad_query" in text, text)
        r, _, text = await admin.call("kb_search", searches=[{"type": "lex", "query": "x"}] * 7)
        check("more than 6 sub-queries refused", bool(r.is_error), text)
        r, _, text = await admin.call("kb_search", searches=[{"type": "fuzzy", "query": "x"}])
        check("unknown sub-query type refused", bool(r.is_error), text)

        _, d, _ = await admin.call("kb_search", query="Which VLAN are PLCs on?", top_k=3)
        check("search: VLAN question finds the VLAN standard", 10 in page_ids(d["results"]), str(page_ids(d["results"])))

        _, d, _ = await admin.call("kb_search", query="client contract value", top_k=5)
        check("admin can find restricted Client Projects page", 12 in page_ids(d["results"]))
        _, d, _ = await contractor.call("kb_search", query="client contract value", top_k=5)
        check("contractor search never returns the restricted page", 12 not in page_ids(d["results"]),
              str(page_ids(d["results"])))

        _, d, _ = await admin.call("kb_search", query="shelving", book_id=2)
        check("book_id filter", all(r["page_id"] in (10, 11) for r in d["results"]), str(page_ids(d["results"])))


        # --- browse
        _, d, _ = await contractor.call("kb_browse")
        names = {b["name"] for b in d["books"]}
        check("browse: contractor sees 2 books, not Client Projects", names == {"Operations Manual", "Engineering Standards"}, str(names))
        _, d, _ = await admin.call("kb_browse", book_id=1)
        check("browse book: chapters with pages", [c["name"] for c in d["contents"]] == ["Backups", "Alarm Handling"])

        # --- read_page
        _, d, text = await admin.call("read_page", page_id=6)
        types = [b["type"] for b in index_of(d)]
        check("read_page: page meta has revision and url", d["page"]["revision"] >= 1 and "/books/operations-manual/page/" in d["page"]["url"], json.dumps(d["page"]))
        check("read_page: page text with line numbers",
              d["first_line"] == 1 and d["last_line"] == d["total_lines"] == len(d["text"].split("\n"))
              and "   1\t## Backup schedule" in text, text[:300])
        check("read_page: heading/md/html/image types", {"heading", "md", "html", "image"} <= set(types), str(types))
        check("callout comes back as an html block",
              block(d, '<p class="callout warning">')["type"] == "html", d["text"][:400])
        check("simple table comes back as a Markdown table", block(d, "| Backup type")["type"] == "md")
        code = block(d, "```bash")
        check("code block comes back as fenced Markdown", code["type"] == "md"
              and line_of(d, "```") == code["lines"][0] and code["lines"][1] > code["lines"][0])
        check("image shown as ![alt](kb://img/N)", block(d, "![")["type"] == "image"
              and line_text(d, "![") == "![Backup network overview](kb://img/1)", d["text"][-200:])
        check("read_page has no block index; the text names the page url to cite",
              "blocks" not in d and "Blocks (" not in text and f"cite: {d['page']['url']}" in text, text[:400])

        _, d, _ = await admin.call("read_page", url=f"{BOOKSTACK}/books/engineering-standards/page/tag-naming-convention")
        check("read_page by url (Markdown editor page)", d["page"]["id"] == 11 and d["page"]["editor"] == "markdown", json.dumps(d["page"]))
        check("Markdown page: read as its source, table lines as written",
              "blocks" not in d and any(ln.startswith("| Tag") for ln in d.get("source", "").split("\n")),
              d.get("source", "")[:200])

        _, d, _ = await admin.call("read_page", page_id=10)
        check("merged-cell table is an html block", block(d, "<tr><td colspan")["type"] == "html", d["text"])
        check("draw.io diagram is a drawio block shown as a kb://drawio/N token",
              block(d, "![draw.io")["type"] == "drawio" and "](kb://drawio/" in line_text(d, "![draw.io"), d["text"])

        _, d, _ = await admin.call("read_page", page_id=7)
        check("page include is an include block, not expanded",
              block(d, "{{@6#")["type"] == "include" and line_text(d, "{{@6#").endswith("}}"), d["text"][-200:])

        _, d, _ = await admin.call("read_page", page_id=6, view_range=[1, 3])
        check("view_range limits lines",
              d["first_line"] == 1 and d["last_line"] == 3 and d["total_lines"] > 3
              and len(d["text"].split("\n")) == 3, json.dumps(d)[:400])

        r, _, text = await contractor.call("read_page", page_id=12)
        check("contractor read of restricted page -> page_not_found", r.is_error and "page_not_found" in text, text)

        # --- images
        r, _, _ = await admin.call("view_image", image_ref="kb://img/1", max_size=400)
        imgs = [c for c in r.content if getattr(c, "type", "") == "image"]
        check("view_image returns an image (downscaled)", bool(imgs) and imgs[0].mime_type == "image/png")
        r, _, text = await admin.call("view_image", image_ref="kb://img/999")
        check("view_image unknown id -> unknown_image", r.is_error and "unknown_image" in text, text)

        # --- webhook sync: edit a page in BookStack, the index follows
        if with_webhook:
            tok = f"Token {ADMIN_TOKEN['token_id']}:{ADMIN_TOKEN['token_secret']}"
            pg = httpx.get(f"{BOOKSTACK}/api/pages/9", headers={"Authorization": tok}).json()
            import re
            hours = int(re.search(r"Maximum shelving time is (\d+) hours", pg["raw_html"]).group(1))
            new = 6 if hours != 6 else 7
            new_html = pg["raw_html"].replace(f"is {hours} hours", f"is {new} hours")
            httpx.put(f"{BOOKSTACK}/api/pages/9", headers={"Authorization": tok}, json={"html": new_html}).raise_for_status()
            ok, t0 = False, time.time()
            for _ in range(40):
                time.sleep(0.5)
                _, d, _ = await admin.call("kb_search", query="maximum shelving time hours", top_k=3)
                p9 = json.dumps([r for r in d["results"] if r["page_id"] == 9])
                if f"is {new} hours" in p9 and f"is {hours} hours" not in p9:
                    ok = True
                    break
            blob = p9
            print(f"     (index updated {time.time() - t0:.1f}s after the edit)")
            check("webhook: page edit reaches the index within seconds", ok, blob[:300])

    health = httpx.get(f"{base}/healthz").json()
    print("\nhealth:", health)
    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        print("failed:", failed)
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mcp", default="http://localhost:8080/mcp")
    ap.add_argument("--webhook", action="store_true")
    a = ap.parse_args()
    asyncio.run(main(a.mcp, a.webhook))
