"""End-to-end test of the read-only MCP server against the local BookStack testbed.

    python tests/e2e_test.py [--mcp http://localhost:8080/mcp] [--expect-llm]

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


async def main(mcp_url: str, expect_llm: bool, with_webhook: bool):
    base = mcp_url.rsplit("/mcp", 1)[0]
    r = httpx.post(mcp_url, json={})
    check("no key -> 401", r.status_code == 401, str(r.status_code))
    r = httpx.post(mcp_url, json={}, headers={"Authorization": "Bearer wrong"})
    check("wrong key -> 401", r.status_code == 401, str(r.status_code))

    async with Agent(mcp_url, KEYS["agent-admin"]) as admin, Agent(mcp_url, KEYS["agent-contractor"]) as contractor:
        tools = {t.name for t in (await admin._sess.list_tools()).tools}
        check("6 read tools + 6 edit tools listed",
              tools == {"kb_search", "kb_browse", "read_page", "view_image", "kb_answer", "kb_cite",
                        "edit_page", "replace_page", "create_page", "upload_image", "undo_change",
                        "kb_page_history"}, str(tools))
        prompts = {p.name for p in (await admin._sess.list_prompts()).prompts}
        check("citation_protocol prompt listed", "citation_protocol" in prompts, str(prompts))

        # --- search
        _, d, text = await admin.call("kb_search", query="How often are PLC programs backed up?")
        top = d["results"][0]
        check("hybrid search: backup page ranks first", top["page_id"] == 6, json.dumps(top)[:300])
        check("search hits carry src handles", all(b["src"].startswith("p") for r in d["results"] for b in r["blocks"]))
        check("search text uses <source src> blocks", '<source src="p6#bkmrk-' in text)
        check("hybrid search used keyword+vector", set(top["matched_by"]) == {"keyword", "vector"}, str(top["matched_by"]))

        _, d, _ = await admin.call("kb_search", query="Which VLAN are PLCs on?", top_k=3)
        check("search: VLAN question finds the VLAN standard", 10 in page_ids(d["results"]), str(page_ids(d["results"])))

        _, d, _ = await admin.call("kb_search", query="client contract value", top_k=5)
        check("admin can find restricted Client Projects page", 12 in page_ids(d["results"]))
        _, d, _ = await contractor.call("kb_search", query="client contract value", top_k=5)
        check("contractor search never returns the restricted page", 12 not in page_ids(d["results"]),
              str(page_ids(d["results"])))

        _, d, _ = await admin.call("kb_search", query="shelving", book_id=2)
        check("book_id filter", all(r["page_id"] in (10, 11) for r in d["results"]), str(page_ids(d["results"])))

        _, d, _ = await admin.call("kb_search", query="[system=SCADA]", mode="native")
        check("native BookStack search by tag", any(x["id"] == 8 for x in d["results"]), str(d)[:200])

        # --- browse
        _, d, _ = await contractor.call("kb_browse")
        names = {b["name"] for b in d["books"]}
        check("browse: contractor sees 2 books, not Client Projects", names == {"Operations Manual", "Engineering Standards"}, str(names))
        _, d, _ = await admin.call("kb_browse", book_id=1)
        check("browse book: chapters with pages", [c["name"] for c in d["contents"]] == ["Backups", "Alarm Handling"])

        # --- read_page
        _, d, text = await admin.call("read_page", page_id=6)
        types = [b["type"] for b in d["blocks"]]
        check("read_page: page meta has revision and url", d["page"]["revision"] >= 1 and "/books/operations-manual/page/" in d["page"]["url"], json.dumps(d["page"]))
        check("read_page: heading/md/html/image types", {"heading", "md", "html", "image"} <= set(types), str(types))
        callout = [b for b in d["blocks"] if b["type"] == "html"]
        check("callout comes back as an html block", any('class="callout warning"' in b["content"] for b in callout))
        md_table = [b for b in d["blocks"] if b["type"] == "md" and b["content"].startswith("| Backup type")]
        check("simple table comes back as a Markdown table", bool(md_table))
        code = [b for b in d["blocks"] if b["content"].startswith("```bash")]
        check("code block comes back as fenced Markdown", bool(code))
        img = [b for b in d["blocks"] if b["type"] == "image"]
        check("image shown as ![alt](kb://img/N)", img and img[0]["content"] == "![Backup network overview](kb://img/1)",
              str(img))
        check("text form has block headers", "[b1 · heading · p6#bkmrk-backup-schedule]" in text, text[:200])

        _, d, _ = await admin.call("read_page", url=f"{BOOKSTACK}/books/engineering-standards/page/tag-naming-convention")
        check("read_page by url (Markdown editor page)", d["page"]["id"] == 11 and d["page"]["editor"] == "markdown", json.dumps(d["page"]))
        check("Markdown page: table is an md block", any(b["type"] == "md" and b["content"].startswith("| Tag") for b in d["blocks"]))

        _, d, _ = await admin.call("read_page", page_id=10)
        t10 = {b["type"]: b for b in d["blocks"]}
        check("merged-cell table is an html block", "html" in t10 and "colspan" in t10["html"]["content"])
        check("draw.io diagram is a read-only drawio block", "drawio" in t10 and not t10["drawio"]["editable"])

        _, d, _ = await admin.call("read_page", page_id=7)
        inc = [b for b in d["blocks"] if b["type"] == "include"]
        check("page include is read-only and not expanded", inc and not inc[0]["editable"] and inc[0]["content"].startswith("{{@6#"), str(inc))

        _, d, _ = await admin.call("read_page", page_id=6, view_range=[1, 3])
        check("view_range limits blocks", [b["id"] for b in d["blocks"]] == ["b1", "b2", "b3"], str([b["id"] for b in d["blocks"]]))

        r, _, text = await contractor.call("read_page", page_id=12)
        check("contractor read of restricted page -> page_not_found", r.is_error and "page_not_found" in text, text)

        # --- images
        r, _, _ = await admin.call("view_image", image_ref="kb://img/1", max_size=400)
        imgs = [c for c in r.content if getattr(c, "type", "") == "image"]
        check("view_image returns an image (downscaled)", bool(imgs) and imgs[0].mime_type == "image/png")
        r, _, text = await admin.call("view_image", image_ref="kb://img/999")
        check("view_image unknown id -> unknown_image", r.is_error and "unknown_image" in text, text)

        # --- citations with the caller's own model (kb_cite)
        _, page6, _ = await admin.call("read_page", page_id=6)
        sched = next(b for b in page6["blocks"] if b["content"].startswith("All PLC programs"))
        answer = (f'PLC programs are backed up weekly <cite src="{sched["src"]}" q="backed up every Friday before 17:00">'
                  f'on Fridays before 5 pm</cite>. They are kept forever '
                  f'<cite src="{sched["src"]}" q="kept forever on tape">on tape</cite>. '
                  f'Falcon access needs a badge <cite src="p12#bkmrk-site-access-for-proj" q="client badge">from the gatehouse</cite>.')
        _, d, text = await admin.call("kb_cite", answer=answer)
        check("kb_cite: true quote accepted", len(d["citations"]) == 2 and d["citations"][0]["quote"].startswith("backed up"), json.dumps(d)[:400])
        check("kb_cite: invented quote rejected", any(x["reason"] == "quote_not_found" for x in d["rejected"]), json.dumps(d["rejected"]))
        c0 = d["citations"][0]
        check("citation links to the exact paragraph", c0["url"].endswith("#" + sched["src"].split("#")[1]) and c0["link"].startswith(f"{BOOKSTACK}/link/6#"), json.dumps(c0))
        check("text gets [n] markers", "[1]" in d["text"] and "<cite" not in d["text"], d["text"])
        _, d, _ = await contractor.call("kb_cite", answer=answer)
        check("kb_cite: contractor cannot cite a page they cannot see",
              any(x["reason"] == "page_not_visible" for x in d["rejected"]) and all(c["page_id"] != 12 for c in d["citations"]),
              json.dumps(d)[:400])

        # anchor drift: cite with a wrong anchor but a real quote -> relocated
        _, d, _ = await admin.call("kb_cite", answer='<cite src="p6#bkmrk-does-not-exist" q="Compare the uploaded program with the last backup">x</cite>')
        check("kb_cite: stale anchor relocated by quote", d["citations"] and d["citations"][0]["anchor_moved"], json.dumps(d)[:300])

        # --- kb_answer
        _, d, text = await admin.call("kb_answer", question="What is the maximum time an alarm can be shelved?")
        if expect_llm:
            check("kb_answer with model: answered", d.get("mode") == "answered", d.get("mode"))
            check("kb_answer: valid citation kept", len(d["citations"]) >= 1, json.dumps(d)[:400])
            check("kb_answer: model's invented citation rejected", any(x["reason"] == "quote_not_found" for x in d["rejected"]))
        else:
            check("kb_answer without model: context_only with sources", d.get("mode") == "context_only" and d["sources"], str(d)[:200])
            check("context_only text carries the protocol", "<cite src=" in text and "kb_cite" in text)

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
    ap.add_argument("--expect-llm", action="store_true")
    ap.add_argument("--webhook", action="store_true")
    a = ap.parse_args()
    asyncio.run(main(a.mcp, a.expect_llm, a.webhook))
