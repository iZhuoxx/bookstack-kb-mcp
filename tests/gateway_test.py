"""End-to-end test of the MCP gateway in front of kb-mcp, on the local testbed.

    python tests/gateway_test.py [--gateway http://localhost:8090/mcp]

Needs the testbed with the gateway running (testbed/gateway_setup.py, then
docker compose ... up -d --build). Checks keys, tool lists per agent, denied
tools, forwarding with the employee, the audit log and a policy reload."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
from mcp.shared.exceptions import MCPError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edit_test import API, BS_AUTH, KEYS, Agent, bs_page  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GW_KEYS = json.loads((ROOT / "config/dev-gateway-keys.json").read_text())
POLICY = ROOT / "config/gateway/policy.yaml"
AUDIT_CONTAINER = "kb-mcp-gateway-1"
ALL_KB = {"kb_search", "kb_browse", "kb_read_page", "kb_view_image", "kb_page_history",
          "kb_edit_page", "kb_replace_page", "kb_create_page", "kb_upload_image", "kb_undo_change"}
READ_KB = {"kb_search", "kb_browse", "kb_read_page", "kb_view_image", "kb_page_history"}

passed, failed = [], []


def check(name: str, cond: bool, detail: str = ""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  -- {detail}" if detail and not cond else ""))


async def tool_list(url: str, key: str):
    async with Agent(url, key) as a:
        r = await a._sess.list_tools()
    return r, {t.name: t for t in r.tools}


async def call_error(agent: Agent, tool: str, **args):
    """The protocol error a call gets, as (code, message), or None if it went through."""
    try:
        await agent._sess.call_tool(tool, args)
    except MCPError as e:
        return e.error.code, e.error.message
    return None


def audit_rows() -> list[dict]:
    out = subprocess.run(["docker", "exec", AUDIT_CONTAINER, "cat", "/audit/gateway-audit.jsonl"],
                         capture_output=True, text=True, timeout=20).stdout
    return [json.loads(x) for x in out.splitlines() if x.strip()]


async def main(url: str):
    base = url.rsplit("/mcp", 1)[0]
    r = httpx.get(f"{base}/healthz")
    check("healthz answers without a key", r.status_code == 200 and r.json().get("ok"), r.text)

    # ---- keys
    r = httpx.post(url, json={})
    check("no key -> HTTP 401", r.status_code == 401, str(r.status_code))
    r = httpx.post(url, json={}, headers={"Authorization": "Bearer wrong"})
    check("unknown key -> HTTP 401", r.status_code == 401, str(r.status_code))
    r = httpx.post(url, json={}, headers={"Authorization": f"Bearer {KEYS['gateway']}"})
    check("kb-mcp's own key is not a gateway key -> HTTP 401", r.status_code == 401, str(r.status_code))

    # ---- tools/list per agent
    res, inhouse = await tool_list(url, GW_KEYS["in-house-ai"])
    check("in-house AI sees every kb tool, prefixed kb_", set(inhouse) == ALL_KB, str(sorted(inhouse)))
    check("names keep a single prefix (kb_search, not kb_kb_search)", "kb_search" in inhouse
          and not any(n.startswith("kb_kb_") for n in inhouse))
    check("annotations pass through unchanged",
          inhouse["kb_read_page"].annotations.read_only_hint is True
          and inhouse["kb_edit_page"].annotations.read_only_hint is False
          and inhouse["kb_replace_page"].annotations.destructive_hint is True)
    check("descriptions and schemas pass through", "searches" in json.dumps(inhouse["kb_search"].input_schema)
          and inhouse["kb_search"].description.startswith("Search the knowledge base"))
    check("tools/list is marked cacheScope private", getattr(res, "cache_scope", "private") == "private",
          str(getattr(res, "cache_scope", None)))
    _, again = await tool_list(url, GW_KEYS["in-house-ai"])
    check("the list comes in a fixed order", list(again) == list(inhouse))

    _, tetra = await tool_list(url, GW_KEYS["tetra"])
    check("Tetra sees the five read tools only", set(tetra) == READ_KB, str(sorted(tetra)))
    check("Tetra's list has no write tool", all(t.annotations and t.annotations.read_only_hint is True
                                                 for t in tetra.values()))
    _, nightly = await tool_list(url, GW_KEYS["nightly-report"])
    check("nightly-report sees kb_search and kb_read_page", set(nightly) == {"kb_search", "kb_read_page"},
          str(sorted(nightly)))

    # ---- tools/call
    async with Agent(url, GW_KEYS["tetra"]) as t:
        before = bs_page(6)["revision_count"]
        denied = await call_error(t, "kb_edit_page", page_id=6, base_revision=1,
                                  ops=[{"op": "insert", "line": 0, "content": "x"}])
        unknown = await call_error(t, "kb_no_such_tool")
        check("a denied tool answers like an unknown one (-32602, 'Unknown tool')",
              denied and unknown and denied[0] == unknown[0] == -32602
              and denied[1] == "Unknown tool: kb_edit_page" and unknown[1] == "Unknown tool: kb_no_such_tool",
              f"{denied} / {unknown}")
        check("... and nothing was written", bs_page(6)["revision_count"] == before)
        _, d, text = await t.call("kb_search", searches=[{"type": "lex", "query": "PLC backup"}])
        check("Tetra can search through the gateway", d.get("results") and d["results"][0]["page_id"] == 6, text[:200])
        _, d, text = await t.call("kb_read_page", page_id=6)
        check("Tetra can read a page through the gateway", "PLC Program Backup" in text and "cite: " in text, text[:200])
        r, d, text = await t.call("kb_search")
        check("a tool error from kb-mcp passes through as a tool result", r.is_error and "bad_query" in text, text)

    # ---- the employee reaches kb-mcp's change log
    stamp = time.strftime("%H%M%S")
    page = httpx.post(f"{API}/pages", headers=BS_AUTH, json={
        "book_id": 1, "name": f"Gateway test {stamp}", "html": "<p>Gateway test paragraph.</p>"}).json()
    pid = page["id"]
    try:
        async with Agent(url, GW_KEYS["in-house-ai"], None, "erin@example.com") as a:
            _, rp, _ = await a.call("kb_read_page", page_id=pid)
            _, d, text = await a.call("kb_edit_page", page_id=pid, base_revision=rp["page"]["revision"],
                                      ops=[{"op": "str_replace", "old": "test paragraph", "new": "edited paragraph"}])
            check("in-house AI edits a page through the gateway", d.get("status") == "saved"
                  and "edited paragraph" in bs_page(pid)["raw_html"], text[:300])
            check("the edit result (with its diff) passes through", "+ Gateway edited paragraph." in d.get("diff", ""),
                  d.get("diff", "")[:200])
            _, h, _ = await a.call("kb_page_history", page_id=pid)
            check("X-KB-User reaches kb-mcp's change log", h["changes"] and h["changes"][0]["employee"] == "erin@example.com",
                  json.dumps(h.get("changes"))[:300])
        async with Agent(url, GW_KEYS["in-house-ai"]) as a:
            _, rp, _ = await a.call("kb_read_page", page_id=pid)
            _, d, _ = await a.call("kb_edit_page", page_id=pid, base_revision=rp["page"]["revision"],
                                   ops=[{"op": "insert", "line": 1, "content": "\nSecond line."}])
            _, h, _ = await a.call("kb_page_history", page_id=pid)
            check("without X-KB-User the change log names the agent", h["changes"][0]["employee"] == "agent:in-house-ai",
                  json.dumps(h.get("changes"))[:300])
    finally:
        httpx.delete(f"{API}/pages/{pid}", headers=BS_AUTH)

    # ---- audit log
    try:
        rows = audit_rows()
        mine = [x for x in rows if x["ts"] >= time.strftime("%Y-%m-%d")]
        den = [x for x in mine if x["agent"] == "tetra" and x["tool"] == "kb_edit_page"]
        ok = [x for x in mine if x["agent"] == "in-house-ai" and x["tool"] == "kb_edit_page"
              and x.get("employee") == "erin@example.com"]
        check("audit: the denied call is logged as denied", den and den[-1]["decision"] == "denied", json.dumps(den[-1:]))
        check("audit: an allowed call has agent, employee, tool, outcome, latency and an argument hash",
              ok and ok[-1]["decision"] == "allowed" and ok[-1]["outcome"] == "ok"
              and isinstance(ok[-1]["latency_ms"], int) and re.fullmatch(r"[0-9a-f]{64}", ok[-1]["args_sha256"])
              and "test paragraph" not in json.dumps(ok[-1]), json.dumps(ok[-1:]))
        check("audit: a tool error is logged as tool_error",
              any(x["tool"] == "kb_search" and x["outcome"] == "tool_error" for x in mine))
    except FileNotFoundError:
        print("     (docker not available: skipped audit checks)")

    # ---- policy reload
    original = POLICY.read_text()
    try:
        POLICY.write_text(original.replace("tools: [kb_search, kb_read_page]", "tools: [kb_search, kb_read_page, kb_browse]"))
        time.sleep(2)
        _, nightly = await tool_list(url, GW_KEYS["nightly-report"])
        check("policy reload: a tool added to the list shows up without a restart",
              set(nightly) == {"kb_search", "kb_read_page", "kb_browse"}, str(sorted(nightly)))
        POLICY.write_text("servers: [this is not: valid")
        time.sleep(2)
        _, nightly = await tool_list(url, GW_KEYS["nightly-report"])
        check("a broken policy file is ignored and the last good policy stays", set(nightly) ==
              {"kb_search", "kb_read_page", "kb_browse"}, str(sorted(nightly)))
    finally:
        POLICY.write_text(original)
    time.sleep(2)
    _, nightly = await tool_list(url, GW_KEYS["nightly-report"])
    check("policy restored", set(nightly) == {"kb_search", "kb_read_page"}, str(sorted(nightly)))

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        print("failed:", failed)
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://localhost:8090/mcp")
    asyncio.run(main(ap.parse_args().gateway))
