"""Use-case tests for every write and edit tool, against the local BookStack testbed.

    python tests/scenarios_test.py [--mcp http://localhost:8080/mcp]

Complements tests/edit_test.py (main flow, errors, protocols, permissions).
This file walks each tool through the cases a person would actually hit:

  edit_page      insert at a line, str_replace over paragraphs, headings,
                 lists, callouts and tables, deletes, several ops in one call,
                 images (staged, gallery, page's own external), videos, HTML
                 clean-up, tags kept, page changed while the box is open,
                 closing the box, limits and bad input
  replace_page   restructure with keep lines, new image, html block kept,
                 decline, bad keep lines, Markdown page, long change shortened
                 in the box
  Markdown pages source shown with line numbers, str_replace and insert at a
                 line, untouched lines byte for byte (callouts, <details>,
                 draw.io, includes, * and 1) lists, hard wraps), images,
                 safety checks, replace, undo
  create_page    in a chapter, with an existing gallery image, decline,
                 book/chapter mistakes, empty content, found by search at once
  upload_image   formats, wrong type, too big, other person's staged image,
                 staged image never stored when the edit is declined
  undo_change    edit and replace with images, client_approval key, history,
                 deleted page
  kb_page_history  limit, page with no AI changes, unknown page

Each case builds its own page through the BookStack API and everything goes to
the recycle bin at the end."""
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
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edit_test import API, BS_AUTH, KEYS, Agent, Asker, bs_page  # noqa: E402

EMPLOYEE = "david@example.com"
PREFIX = "AI scenario "
passed, failed = [], []


def check(name: str, cond: bool, detail: str = ""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  -- {detail}" if detail and not cond else ""))


def image_b64(fmt: str, size=(120, 80), color=(200, 80, 40)) -> str:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, fmt)
    return base64.b64encode(buf.getvalue()).decode()


def gallery(pid: int) -> list[dict]:
    r = httpx.get(f"{API}/image-gallery", headers=BS_AUTH, params={"filter[uploaded_to]": pid, "count": 100})
    return r.json().get("data", [])


def summaries(pid: int) -> list[str]:
    out = subprocess.run(["docker", "exec", "kb-mcp-bookstack-db-1", "sh", "-c",
                          'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" bookstack -N -e '
                          f'"select summary from page_revisions where page_id={pid} order by id"'],
                         capture_output=True, text=True, timeout=20).stdout
    return [x for x in out.splitlines() if x.strip()]


LONG = ("This paragraph is here so the page reads like a real one, "
        "and so that search has something real to index for the scenario tests. ")


def fixture_html(n_paras: int = 8) -> str:
    paras = "".join(f"<p>Detail paragraph {i}. {LONG}</p>" for i in range(1, n_paras + 1))
    return ("<h2>Overview</h2>"
            f"<p>Intro paragraph. {LONG}</p>"
            "<ul><li>alpha</li><li>beta</li></ul>"
            '<p class="callout warning">Wear gloves when you open the pump housing.</p>'
            '<table><tbody><tr><td colspan="2">Merged header</td></tr><tr><td>a</td><td>b</td></tr></tbody></table>'
            '<p><img src="https://example.org/pump.png" alt="Pump"></p>'
            "<h2>Details</h2>" + paras)


class Pages:
    def __init__(self, stamp: str):
        self.stamp, self.ids = stamp, []

    def make(self, label: str, html: str | None = None, book_id: int = 1, tags=None, markdown: str | None = None):
        body = {"book_id": book_id, "name": f"{PREFIX}{label} {self.stamp}", "tags": tags or []}
        if markdown is not None:
            body["markdown"] = markdown
        else:
            body["html"] = html or fixture_html()
        p = httpx.post(f"{API}/pages", headers=BS_AUTH, json=body).json()
        self.ids.append(p["id"])
        return p["id"]

    def track(self, pid):
        if pid:
            self.ids.append(pid)

    def cleanup(self):
        rows = httpx.get(f"{API}/pages", headers=BS_AUTH, params={"count": 500}).json().get("data", [])
        for pid in set(self.ids) | {p["id"] for p in rows if p["name"].startswith(PREFIX)}:
            httpx.delete(f"{API}/pages/{pid}", headers=BS_AUTH)


def num(d: dict, sub: str) -> int:
    """Line number of the first page line that contains sub."""
    return d["first_line"] + next(i for i, ln in enumerate(d["text"].split("\n")) if sub in ln)


def blk(d: dict, sub: str) -> dict:
    """The blocks index entry holding the first line that contains sub."""
    n = num(d, sub)
    return next(b for b in d["blocks"] if b["lines"][0] <= n <= b["lines"][1])


def txt(d: dict, sub: str) -> str:
    """The first page line that contains sub."""
    return next(ln for ln in d["text"].split("\n") if sub in ln)


def has(d: dict, sub: str) -> bool:
    return sub in d["text"]


def paras(d: dict) -> list[str]:
    return d["text"].split("\n\n")


def top(content: str) -> dict:
    """Insert a new paragraph at the top of a block page: its lines, then a blank line."""
    return {"op": "insert", "line": 0, "content": content + "\n\n"}


def removes_line(box: str) -> str:
    """The 'Removes: ...' line of a confirmation box, or ''."""
    return next((ln for ln in box.split("\n") if ln.startswith("Removes:")), "")


def keep(b: dict) -> str:
    return f"<!-- kb:keep {b['src']} -->"


async def read(agent: Agent, pid: int) -> dict:
    _, d, _ = await agent.call("read_page", page_id=pid)
    if "blocks" not in d or "text" not in d:
        raise AssertionError(f"read_page {pid} failed: {json.dumps(d)[:300]}")
    return d


async def edit(agent: Agent, pid: int, ops: list[dict], rev: int | None = None):
    if rev is None:
        rev = (await read(agent, pid))["page"]["revision"]
    return await agent.call("edit_page", page_id=pid, base_revision=rev, ops=ops)


async def gallery_ref(agent: Agent) -> str:
    """The kb://img/N markdown of the seeded gallery image, read from the page it sits on."""
    imgs = httpx.get(f"{API}/image-gallery", headers=BS_AUTH, params={"filter[type]": "gallery", "count": 100}).json()
    for im in imgs.get("data", []):
        if not im["name"].startswith("Backup network"):
            continue
        _, d, _ = await agent.call("read_page", page_id=im["uploaded_to"])
        ref = next((ln for ln in d.get("text", "").split("\n") if "kb://img/" in ln), "")
        if ref:
            return ref[ref.index("!["):ref.index(")", ref.index("kb://img/")) + 1]
    raise AssertionError("seeded gallery image not found")


def err(r, text: str, code: str) -> bool:
    return bool(r.is_error) and code in text


async def main(mcp_url: str):
    pages = Pages(time.strftime("%H%M%S"))
    pages.cleanup()
    try:
        await run(mcp_url, pages)
    finally:
        pages.cleanup()
    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        print("failed:", failed)
        sys.exit(1)


async def run(mcp_url: str, pages: Pages):
    asker = Asker()
    async with Agent(mcp_url, KEYS["agent-admin"], asker, EMPLOYEE) as a:
        await edit_page_cases(a, asker, pages)
        await media_cases(a, asker, pages)
        await replace_page_cases(a, asker, pages)
        await markdown_page_cases(a, asker, pages)
        await create_page_cases(a, asker, pages)
        await upload_cases(a, asker, pages, mcp_url)
        await undo_and_history_cases(a, asker, pages, mcp_url)


# ---------------------------------------------------------------- edit_page
async def edit_page_cases(a: Agent, asker: Asker, pages: Pages):
    pid = pages.make("edit", tags=[{"name": "system", "value": "SCADA"}])
    p = await read(a, pid)
    intro = blk(p, "Intro paragraph")
    lst = blk(p, "- alpha")
    callout = blk(p, "gloves")
    table = blk(p, "Merged header")
    ext = blk(p, "](kb://ext/")
    details_h = blk(p, "## Details")
    check("fixture: callout and merged table read as html blocks, outside image as kb://ext/",
          callout["type"] == "html" and table["type"] == "html" and ext["type"] == "image"
          and txt(p, "](kb://ext/") == "![Pump](kb://ext/1)", p["text"][:600])

    # insert after and before in one call; ops apply in order, each on the text the one before left
    k = num(p, "Intro paragraph")
    r, d, text = await edit(a, pid, [
        {"op": "insert", "line": k, "content": "\nInserted after the intro."},
        {"op": "insert", "line": k - 2, "content": "\nInserted before the intro."},
        {"op": "insert", "line": k + 4, "content": "\nSecond insert after the intro."}])
    q = await read(a, pid)
    ps = paras(q)
    i = next(n for n, x in enumerate(ps) if x.startswith("Intro paragraph"))
    check("edit_page insert before/after lands around the paragraph in order",
          d.get("status") == "saved" and ps[i - 1] == "Inserted before the intro."
          and ps[i + 1:i + 3] == ["Inserted after the intro.", "Second insert after the intro."],
          json.dumps(ps[:8]))
    check("insert: box shows each new paragraph as an added line",
          "+ Inserted before the intro." in asker.messages[-1] and "+ Inserted after the intro." in asker.messages[-1]
          and "+ Second insert after the intro." in asker.messages[-1], asker.messages[-1][:400])
    check("inserting around a paragraph keeps its anchor", blk(q, "Intro paragraph")["src"] == intro["src"])

    # replace a paragraph with two paragraphs: the first keeps the anchor
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": txt(q, "Intro paragraph"),
                                      "new": "New intro, part one.\n\nNew intro, part two."}])
    q = await read(a, pid)
    one = blk(q, "New intro, part one")
    check("replace a paragraph with two: saved, first keeps the anchor",
          d.get("status") == "saved" and one["src"] == intro["src"] and "New intro, part two." in paras(q), one["src"])

    # rename a heading
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": "## Details", "new": "## More details"}])
    q = await read(a, pid)
    h = blk(q, "## More details")
    check("rename heading: renamed, anchor kept", d.get("status") == "saved" and h["src"] == details_h["src"], text)

    # several ops in one call: extend the list, change a word, delete the last paragraph
    r, d, text = await edit(a, pid, [
        {"op": "str_replace", "old": "- alpha\n- beta", "new": "- alpha\n- beta\n- gamma"},
        {"op": "str_replace", "old": "Detail paragraph 3.", "new": "Detail paragraph three."},
        {"op": "str_replace", "old": "\n\n" + txt(q, "Detail paragraph 8."), "new": ""}])
    q2 = await read(a, pid)
    check("several ops in one call: one save, one box, one revision",
          d.get("status") == "saved" and d.get("revision") == q["page"]["revision"] + 1
          and "- alpha\n- beta\n- gamma" in q2["text"] and has(q2, "Detail paragraph three.")
          and not has(q2, "Detail paragraph 8."), json.dumps(d))
    check("list change keeps the list anchor", blk(q2, "- alpha")["src"] == lst["src"])

    # HTML callout: a script or handler is refused before asking; clean HTML is saved as shown
    gloves = txt(q2, "gloves")
    n0 = len(asker.messages)
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": gloves,
                                      "new": '<p class="callout warning" onclick="steal()">Wear gloves and '
                                             'goggles.<script>alert(1)</script></p>'}])
    check("callout with a script and handler -> unsafe_html, nobody asked",
          err(r, text, "unsafe_html") and len(asker.messages) == n0, text)
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": gloves,
                                      "new": '<p class="callout warning">Wear gloves and goggles.</p>'}])
    raw = bs_page(pid)["raw_html"]
    check("callout takes HTML: saved with callout class, exactly as the box showed",
          d.get("status") == "saved" and 'class="callout warning"' in raw and "goggles" in raw
          and '+ <p class="callout warning">Wear gloves and goggles.</p>' in asker.messages[-1],
          raw[raw.find("goggles") - 120:raw.find("goggles") + 60])
    q = await read(a, pid)
    check("callout keeps its anchor after an HTML edit", blk(q, "goggles")["src"] == callout["src"])

    # merged table edited with str_replace inside the HTML
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": "Merged header", "new": "Pump settings"}])
    raw = bs_page(pid)["raw_html"]
    check("str_replace inside a merged-cell table keeps colspan", d.get("status") == "saved"
          and 'colspan="2"' in raw and "Pump settings" in raw, text)

    # images: page's own outside image and an existing gallery image can be reused
    q = await read(a, pid)
    gal_ref = await gallery_ref(a)
    r, d, text = await edit(a, pid, [{"op": "insert", "line": num(q, "## More details"),
                                      "content": "\nSame pump, again: ![Pump](kb://ext/1)\n\n" + gal_ref}])
    raw = bs_page(pid)["raw_html"]
    check("reuse the page's outside image (kb://ext/1) and a gallery image (kb://img/N)",
          d.get("status") == "saved" and raw.count("https://example.org/pump.png") == 2 and "/uploads/images/" in raw,
          text)
    r, d, text = await edit(a, pid, [top("![x](kb://ext/9)")])
    check("kb://ext/N that is not on the page -> unknown_image", err(r, text, "unknown_image"), text)
    r, d, text = await edit(a, pid, [top("![x](kb://img/999999)")])
    check("kb://img/N that does not exist -> unknown_image", err(r, text, "unknown_image"), text)
    r, d, text = await edit(a, pid, [top("![x](data:image/png;base64,iVBORw0KGgo=)")])
    check("base64 data: image in content -> unknown_image", err(r, text, "unknown_image"), text)

    # staged image into an existing page
    n_gal = len(gallery(pid))
    _, up, _ = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/png", name="valve", alt="Valve")
    r, d, text = await edit(a, pid, [top(f"![Valve]({up['ref']})")])
    raw = bs_page(pid)["raw_html"]
    check("staged image inserted into an existing page: uploaded to its gallery, no kb:// left",
          d.get("status") == "saved" and len(gallery(pid)) == n_gal + 1 and "kb://" not in raw, text)

    # existing tags are kept and ai-edited added once
    tags = [(t["name"], t["value"]) for t in bs_page(pid)["tags"]]
    check("page tags kept, ai-edited added once", ("system", "SCADA") in tags
          and [n for n, _ in tags].count("ai-edited") == 1, str(tags))

    # page changed in BookStack while the box is open -> revision_conflict after accept, nothing written
    class Meddler(Asker):
        async def __call__(self, context, params):
            raw = bs_page(pid)
            httpx.put(f"{API}/pages/{pid}", headers=BS_AUTH,
                      json={"html": raw["raw_html"] + "<p>A colleague added this meanwhile.</p>"}).raise_for_status()
            return await super().__call__(context, params)
    q = await read(a, pid)
    before = bs_page(pid)["revision_count"]
    meddler = Meddler()
    async with Agent(a.url, KEYS["agent-admin"], meddler, EMPLOYEE) as m:
        r, d, text = await edit(m, pid, [top("Racing edit.")], rev=q["page"]["revision"])
    raw = bs_page(pid)
    check("page changed while the box was open -> revision_conflict after accept, colleague's text kept",
          err(r, text, "revision_conflict") and raw["revision_count"] == before + 1
          and "Racing edit." not in raw["raw_html"] and "meanwhile" in raw["raw_html"], text)

    # the colleague changes the very text being replaced: still revision_conflict, not no_match
    q = await read(a, pid)

    class Rewriter(Asker):
        async def __call__(self, context, params):
            raw = bs_page(pid)
            httpx.put(f"{API}/pages/{pid}", headers=BS_AUTH,
                      json={"html": raw["raw_html"].replace("meanwhile", "in the meantime")}).raise_for_status()
            return await super().__call__(context, params)
    async with Agent(a.url, KEYS["agent-admin"], Rewriter(), EMPLOYEE) as m:
        r, d, text = await edit(m, pid, [{"op": "str_replace", "old": "meanwhile", "new": "later"}],
                                rev=q["page"]["revision"])
    check("the replaced text changed while the box was open -> revision_conflict, not no_match",
          err(r, text, "revision_conflict") and "in the meantime" in bs_page(pid)["raw_html"], text)

    # closing the box (cancel) = declined, nothing written
    rev = bs_page(pid)["revision_count"]
    asker.answer = "cancel"
    r, d, text = await edit(a, pid, [top("Cancelled.")])
    asker.answer = "accept"
    check("closing the box -> declined (answer cancel), nothing written",
          d.get("status") == "declined" and d.get("answer") == "cancel" and bs_page(pid)["revision_count"] == rev,
          json.dumps(d))

    # limits and bad input (none of these may ask the person)
    q = await read(a, pid)
    n0 = len(asker.messages)
    p1 = txt(q, "Detail paragraph 1.")
    r, _, text = await edit(a, pid, [{"op": "str_replace", "old": p1, "new": "Gone."},
                                     {"op": "str_replace", "old": "Detail paragraph 1.", "new": "x"}])
    check("ops apply in order: a later op on text an earlier op removed -> no_match", err(r, text, "no_match"), text)
    r, _, text = await edit(a, pid, [{"op": "str_replace", "old": "No such text on this page", "new": "x"}])
    check("old text not on the page -> no_match", err(r, text, "no_match"), text)
    r, _, text = await edit(a, pid, [{"op": "str_replace", "old": "Detail paragraph", "new": "x"}])
    check("old text found more than once -> multiple_matches", err(r, text, "multiple_matches"), text)
    r, _, text = await edit(a, pid, [{"op": "insert", "line": q["total_lines"] + 5, "content": "x"}])
    check("insert past the last line -> bad_op", err(r, text, "bad_op"), text)
    r, _, text = await edit(a, pid, [{"op": "insert", "line": 3}])
    check("insert without content -> bad_op", err(r, text, "bad_op"), text)
    r, _, text = await edit(a, pid, [{"op": "str_replace", "old": "", "new": "x"}])
    check("str_replace with empty old -> bad_op", err(r, text, "bad_op"), text)
    r, _, text = await edit(a, pid, [])
    check("no ops -> refused", bool(r.is_error), text)
    r, _, text = await edit(a, pid, [{"op": "delete", "block": "b1"}])
    check("an op that does not exist (block delete) -> refused",
          bool(r.is_error) and ("bad_op" in text or "validation error" in text), text)
    r, _, text = await a.call("edit_page", page_id=999999, base_revision=1,
                              ops=[{"op": "str_replace", "old": "a", "new": "b"}])
    check("unknown page -> page_not_found", err(r, text, "page_not_found"), text)
    check("bad input never asks the person, nothing written",
          len(asker.messages) == n0 and bs_page(pid)["revision_count"] == q["page"]["revision"],
          str(len(asker.messages) - n0))

    # no cap on deletes per call: add six short notes, then delete all six in one call
    notes = [f"Scratch note {i}." for i in range(1, 7)]
    await edit(a, pid, [top("\n\n".join(notes))])
    q = await read(a, pid)
    found = [x for x in paras(q) if x.startswith("Scratch note")]
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": x + "\n\n", "new": ""} for x in notes])
    check("six deletes in one call -> saved, all six in the box",
          len(found) == 6 and d.get("status") == "saved" and asker.messages[-1].count("- Scratch note") == 6
          and "Scratch note" not in bs_page(pid)["raw_html"], text)

    # the BookStack revision summary is fixed: [AI] edit · person
    r, d, text = await edit(a, pid, [top("Summary check edit.")])
    try:
        last = summaries(pid)[-1]
        check("revision summary is '[AI] edit · person'",
              d.get("status") == "saved" and last == f"[AI] edit · {EMPLOYEE}", last)
    except FileNotFoundError:
        print("     (docker not available: skipped the summary check)")


# ---------------------------------------------------------------- media blocks
async def media_cases(a: Agent, asker: Asker, pages: Pages):
    pid = pages.make("media", html=(
        f"<p>Training videos for the pump line. {LONG}</p>"
        '<p><iframe src="https://www.youtube.com/embed/aaaa1111" width="560" height="315" '
        'allowfullscreen></iframe></p>'
        f"<p>Second video below. {LONG}</p>"
        '<p><iframe src="https://player.vimeo.com/video/222" width="640" height="360"></iframe></p>'))
    p = await read(a, pid)
    vids = [b for b in p["blocks"] if b["type"] == "media"]
    check("read_page: iframes are media blocks showing their embed HTML",
          len(vids) == 2 and blk(p, "aaaa1111") == vids[0] and blk(p, "vimeo.com/video/222") == vids[1]
          and 'src="https://www.youtube.com/embed/aaaa1111"' in txt(p, "aaaa1111")
          and txt(p, "aaaa1111").startswith("<iframe"), p["text"])
    yt, vm = vids
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": "aaaa1111", "new": "bbbb2222"}])
    raw = bs_page(pid)["raw_html"]
    check("media str_replace: saved to a new YouTube video, BookStack keeps the iframe",
          d.get("status") == "saved" and "youtube.com/embed/bbbb2222" in raw and "aaaa1111" not in raw, text)
    check("media box shows the old and new embed",
          "- <iframe" in asker.messages[-1] and "aaaa1111" in asker.messages[-1]
          and "+ <iframe" in asker.messages[-1] and "bbbb2222" in asker.messages[-1], asker.messages[-1][:400])
    yt_change = d.get("change_id")
    p2 = await read(a, pid)
    check("media edit keeps the block's anchor", blk(p2, "bbbb2222")["src"] == yt["src"])
    vm_line = txt(p2, "vimeo.com/video/222")

    n0 = len(asker.messages)
    r, _, text = await edit(a, pid, [{"op": "str_replace", "old": vm_line,
                                      "new": '<iframe src="https://evil.example.net/phish"></iframe>'}])
    check("media replace to a host not on the list -> embed_not_allowed", err(r, text, "embed_not_allowed"), text)
    r, _, text = await edit(a, pid, [{"op": "str_replace", "old": vm_line, "new":
                                      '<iframe src="https://player.vimeo.com/video/333" onload="steal()"></iframe>'}])
    check("media replace with an event handler -> unsafe_html", err(r, text, "unsafe_html"), text)
    check("refused media edits never ask the person", len(asker.messages) == n0, str(len(asker.messages) - n0))

    # replacing the video with text removes the embed: the box says so (declined here, nothing written)
    rev = bs_page(pid)["revision_count"]
    asker.answer = "decline"
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": vm_line, "new": "A plain sentence."}])
    asker.answer = "accept"
    check("media replaced with text: box opens with what it removes, declined writes nothing",
          d.get("status") == "declined" and "vimeo.com/video/222" in removes_line(asker.messages[-1])
          and bs_page(pid)["revision_count"] == rev, asker.messages[-1][:300])

    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": vm_line, "new":
                                      '<iframe src="https://player.vimeo.com/video/333" '
                                      'width="640" height="360"></iframe>'}])
    raw = bs_page(pid)["raw_html"]
    check("media replace: new Vimeo video saved", d.get("status") == "saved" and "vimeo.com/video/333" in raw, text)
    p3 = await read(a, pid)
    check("replaced video keeps its anchor", blk(p3, "vimeo.com/video/333")["src"] == vm["src"])

    # insert a new video
    k = num(p3, "Training videos")
    r, d, text = await edit(a, pid, [{"op": "insert", "line": k, "content":
                                      "\nStart with the overview:\n\n"
                                      '<iframe src="https://www.youtube-nocookie.com/embed/cccc3333" '
                                      'width="560" height="315"></iframe>'}])
    raw = bs_page(pid)["raw_html"]
    p3 = await read(a, pid)
    check("insert a new YouTube embed: saved, reads back as a media block",
          d.get("status") == "saved" and "youtube-nocookie.com/embed/cccc3333" in raw
          and blk(p3, "cccc3333")["type"] == "media" and "Start with the overview" in raw, text)
    check("insert box shows the new embed", "+ <iframe" in asker.messages[-1]
          and "cccc3333" in asker.messages[-1], asker.messages[-1][:400])
    n0 = len(asker.messages)
    r, _, text = await edit(a, pid, [{"op": "insert", "line": k,
                                      "content": '\n<iframe src="https://evil.example.net/x"></iframe>'}])
    check("insert an embed from a host not on the list -> embed_not_allowed", err(r, text, "embed_not_allowed"), text)
    r, _, text = await edit(a, pid, [{"op": "insert", "line": k, "content":
                                      '\nLook <iframe src="https://evil.example.net/x"></iframe> here.'}])
    check("off-list embed inside a sentence -> embed_not_allowed", err(r, text, "embed_not_allowed"), text)
    check("refused inserts never ask the person", len(asker.messages) == n0)
    r, d, text = await edit(a, pid, [{"op": "insert", "line": k, "content":
                                      '\nLook <iframe src="https://www.youtube.com/embed/dddd4444"></iframe> here.'}])
    p4 = await read(a, pid)
    check("allowed embed inside a sentence: saved, the paragraph keeps its text and the embed",
          d.get("status") == "saved" and "youtube.com/embed/dddd4444" in bs_page(pid)["raw_html"]
          and has(p4, "here.") and "dddd4444" in txt(p4, "Look"), text)

    vm_line = txt(p4, "vimeo.com/video/333")
    r, d, text = await edit(a, pid, [{"op": "str_replace", "old": "\n\n" + vm_line, "new": ""}])
    raw = bs_page(pid)["raw_html"]
    check("media block deleted", d.get("status") == "saved" and "vimeo.com" not in raw, text)
    r, u, text = await a.call("undo_change", change_id=d.get("change_id"))
    raw = bs_page(pid)["raw_html"]
    check("undo brings the deleted video back", u.get("status") == "undone" and "vimeo.com/video/333" in raw, text)
    r, _, text = await a.call("undo_change", change_id=yt_change)
    check("undo of an older media edit after later edits -> undo_conflict", err(r, text, "undo_conflict"), text)


# ---------------------------------------------------------------- replace_page
async def replace_page_cases(a: Agent, asker: Asker, pages: Pages):
    pid = pages.make("replace")
    p = await read(a, pid)
    callout = blk(p, "gloves")
    table = blk(p, "Merged header")
    image = blk(p, "](kb://ext/1)")
    details = [blk(p, f"Detail paragraph {i}.") for i in range(1, 9)]
    _, up, _ = await a.call("upload_image", image=image_b64("JPEG"), mime_type="image/jpeg", name="pump-room",
                            alt="Pump room")
    # restructure: details first, then overview; keep the html blocks and the outside image; add a photo
    content = "\n\n".join(
        ["## Details", *[keep(b) for b in details],
         "## Overview", keep(callout), keep(table), keep(image),
         "A new closing paragraph written during the restructure.", f"![Pump room]({up['ref']})"])
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=p["page"]["revision"],
                              content=content)
    q = await read(a, pid)
    first = [x[:16] for x in paras(q)[:2]]
    raw = bs_page(pid)["raw_html"]
    check("replace_page restructure: saved, new order, html blocks and their anchors kept",
          d.get("status") == "saved" and first == ["## Details", "Detail paragraph"]
          and blk(q, "gloves")["src"] == callout["src"] and 'colspan="2"' in raw, json.dumps(first))
    check("replace_page: staged photo uploaded, outside image kept",
          len(gallery(pid)) == 1 and "https://example.org/pump.png" in raw and "kb://" not in raw, raw[-400:])
    check("replace_page: anchors of moved paragraphs kept",
          [blk(q, f"Detail paragraph {i}.")["src"] for i in range(1, 9)] == [b["src"] for b in details])
    replace_change = d.get("change_id")

    # bad keep markers
    q_rev = q["page"]["revision"]
    keep_all = "\n\n".join(keep(b) for b in q["blocks"])
    n0 = len(asker.messages)
    r, _, text = await a.call("replace_page", page_id=pid, base_revision=q_rev,
                              content=keep_all + f"\n\n<!-- kb:keep p{pid}#bkmrk-no-such-block -->")
    check("keep marker for a block that does not exist -> block_not_found", err(r, text, "block_not_found"), text)
    r, _, text = await a.call("replace_page", page_id=pid, base_revision=q_rev,
                              content=keep_all + "\n\n" + keep(q["blocks"][0]))
    check("same block kept twice -> block_not_found", err(r, text, "block_not_found"), text)
    check("bad keep markers never ask the person", len(asker.messages) == n0)
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=q_rev, content=keep_all)
    check("replace_page with every block kept: box says nothing changed",
          d.get("status") == "saved" and "(no change to the content)" in asker.messages[-1], asker.messages[-1][-200:])
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=bs_page(pid)["revision_count"],
                              content=q["text"])
    check("replace_page with the page text exactly as read: box says nothing changed",
          d.get("status") == "saved" and "(no change to the content)" in asker.messages[-1], asker.messages[-1][-200:])
    q_rev = bs_page(pid)["revision_count"]

    # decline: nothing written and the staged image is not stored
    _, up2, _ = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/png", name="unused", alt="Unused")
    asker.answer = "decline"
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=q_rev,
                              content=keep_all + f"\n\n![Unused]({up2['ref']})")
    asker.answer = "accept"
    check("replace_page declined: nothing written, staged image not stored",
          d.get("status") == "declined" and bs_page(pid)["revision_count"] == q_rev and len(gallery(pid)) == 1,
          json.dumps(d))

    # a long rewrite is shortened in the box
    big = keep_all + "\n\n" + "\n\n".join(f"Added line {i}. {LONG}" for i in range(60))
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=q_rev, content=big)
    check("very long change: box is shortened with a note, save still complete",
          d.get("status") == "saved" and "change too long" in asker.messages[-1] and len(asker.messages[-1]) < 7000
          and "Added line 59." in bs_page(pid)["raw_html"], str(len(asker.messages[-1])))

    # Markdown page: replace keeps it a Markdown page
    md = "## One\n\nFirst section text for the markdown replace test.\n\n## Two\n\n- a\n- b\n"
    mid = pages.make("md replace", markdown=md, book_id=2)
    _, mp, _ = await a.call("read_page", page_id=mid)
    content = "## Two\n\n- a\n- b\n\n## One\n\nFirst section text for the markdown replace test, now moved below.\n"
    r, d, text = await a.call("replace_page", page_id=mid, base_revision=mp["page"]["revision"],
                              content=content)
    raw = bs_page(mid)
    check("replace_page on a Markdown page: the new source is stored as sent",
          d.get("status") == "saved" and raw["editor"] == "markdown" and raw["markdown"] == content.rstrip("\n"),
          raw.get("markdown", "")[:200])
    return replace_change


# ---------------------------------------------------------------- Markdown pages
def mixed_markdown(include_page: int, drawio_id: int) -> str:
    return (
        "## Setup\n\n"
        "* first item\n* second item\n\n"
        "Some **bold** text with a\nhard wrapped line.\n\n"
        '<p class="callout warning">Do not power off during backup.</p>\n\n'
        "<details><summary>More</summary>\n\nHidden text.\n\n</details>\n\n"
        f'<div drawio-diagram="{drawio_id}"><img src="/uploads/images/drawio/2026-12/drawing-{drawio_id}.png"></div>\n\n'
        f"{{{{@{include_page}}}}}\n\n"
        '<iframe src="https://www.youtube.com/embed/abc" width="560" height="315"></iframe>\n\n'
        "1) step one\n2) step two\n\n"
        "## Notes\n\n"
        "| Key | Value |\n|-----|-------|\n| a   | 1     |\n\n"
        "Last paragraph.\n")


async def markdown_page_cases(a: Agent, asker: Asker, pages: Pages):
    other = pages.make("md include target")
    sent = mixed_markdown(other, 9001)
    pid = pages.make("md mixed", markdown=sent, book_id=2)
    md = bs_page(pid)["markdown"]
    check("BookStack stores the mixed Markdown as sent (it trims the final newline)",
          md == sent.rstrip("\n"), repr(md[-100:]))

    _, p, text = await a.call("read_page", page_id=pid)
    lines = p.get("source", "").split("\n")
    check("read_page: Markdown page comes back as source, not blocks",
          p["page"]["editor"] == "markdown" and "blocks" not in p and p.get("total_lines") == len(md.split("\n")),
          json.dumps(p)[:300])
    check("read_page: numbered lines in the text", "   1\t## Setup" in text and "\t* first item" in text, text[:300])
    check("read_page: raw HTML, * and 1) lists shown exactly as written",
          '<p class="callout warning">Do not power off during backup.</p>' in lines and "1) step one" in lines
          and "* second item" in lines, p.get("source", "")[:400])
    check("read_page: sections give heading lines and citation handles",
          [s_["heading"] for s_ in p.get("sections", [])] == ["## Setup", "## Notes"]
          and all(s_.get("src", "").startswith(f"p{pid}#bkmrk-") for s_ in p["sections"]), json.dumps(p.get("sections")))
    _, part, _ = await a.call("read_page", page_id=pid, view_range=[3, 4])
    check("read_page view_range reads lines", part.get("source") == "* first item\n* second item"
          and part.get("first_line") == 3, json.dumps(part)[:200])
    rev = p["page"]["revision"]

    # str_replace: one line changes, the rest is byte for byte
    r, d, text = await a.call("edit_page", page_id=pid, base_revision=rev,
                              ops=[{"op": "str_replace", "old": "Last paragraph.", "new": "Final paragraph."}])
    after = bs_page(pid)
    check("str_replace on a Markdown page: stored source differs only in that text",
          d.get("status") == "saved" and after["markdown"] == md.replace("Last paragraph.", "Final paragraph."),
          repr(after.get("markdown", "")[-200:]))
    check("confirmation box shows a source line diff",
          "- Last paragraph." in asker.messages[-1] and "+ Final paragraph." in asker.messages[-1]
          and "… line" in asker.messages[-1], asker.messages[-1])
    html = after["html"]
    check("BookStack still renders the callout, details, table and embed",
          'class="callout warning"' in html and "<details" in html and "<table" in html
          and "youtube.com/embed/abc" in html, html[:400])
    first = d

    # insert after a line, then a second op using the new numbering
    cur = md.replace("Last paragraph.", "Final paragraph.")
    r, d, text = await a.call("edit_page", page_id=pid, base_revision=after["revision_count"], ops=[
        {"op": "insert", "line": 4, "content": "* third item"},
        {"op": "str_replace", "old": "2) step two", "new": "2) step two\n3) step three"}])
    cur = cur.replace("* second item\n", "* second item\n* third item\n").replace("2) step two\n", "2) step two\n3) step three\n")
    after = bs_page(pid)
    check("insert at a line + str_replace in one call: exact result",
          d.get("status") == "saved" and after["markdown"] == cur, repr(after.get("markdown", "")[:300]))

    # images: staged upload and a gallery image
    _, up, _ = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/png", name="md-shot", alt="Shot")
    total = len(cur.split("\n"))
    r, d, text = await a.call("edit_page", page_id=pid, base_revision=after["revision_count"],
                              ops=[{"op": "insert", "line": total, "content": f"\n![Shot]({up['ref']})"}])
    after = bs_page(pid)
    m = after["markdown"]
    check("staged image: uploaded and its real address written into the source",
          d.get("status") == "saved" and "kb://" not in m and "/uploads/images/gallery/" in m.split("\n")[-1]
          and m.startswith(cur), repr(m[-200:]))
    _, p2, _ = await a.call("read_page", page_id=pid)
    check("read_page shows the new image as kb://img/N", any(i["ref"] in p2["source"] for i in p2["images"])
          and "![Shot](kb://img/" in p2["source"], json.dumps(p2.get("images")))
    cur = m
    rev = after["revision_count"]

    # refused changes: nothing is asked, nothing written
    n_asked = len(asker.messages)
    refused = [
        ("embed_not_allowed", "iframe from a host off the list",
         [{"op": "insert", "line": 2, "content": '<iframe src="https://evil.example.net/x"></iframe>'}]),
        ("unsafe_html", "a <script>", [{"op": "insert", "line": 2, "content": "<script>alert(1)</script>"}]),
        ("unsafe_html", "an event handler", [{"op": "str_replace", "old": "<details>", "new": '<details ontoggle="x()">'}]),
        ("cuts_token", "cutting into the draw.io diagram's HTML",
         [{"op": "str_replace", "old": '<div drawio-diagram="9001">', "new": "<div>"}]),
        ("include_not_visible", "an include of a page nobody can see",
         [{"op": "str_replace", "old": f"{{{{@{other}}}}}", "new": "{{@999999}}"}]),
        ("include_not_visible", "the page including itself",
         [{"op": "str_replace", "old": f"{{{{@{other}}}}}", "new": f"{{{{@{pid}}}}}"}]),
        ("unknown_image", "an image from outside BookStack",
         [{"op": "insert", "line": 2, "content": "![x](https://example.org/a.png)"}]),
        ("multiple_matches", "old text found twice", [{"op": "str_replace", "old": "item", "new": "x"}]),
        ("no_match", "old text not there", [{"op": "str_replace", "old": "No such text", "new": "x"}]),
        ("bad_op", "insert past the end", [{"op": "insert", "line": 999, "content": "x"}]),
    ]
    for code, name, ops in refused:
        r, _, text = await a.call("edit_page", page_id=pid, base_revision=rev, ops=ops)
        check(f"Markdown page refuses {name} -> {code}", err(r, text, code), text)
    check("refused Markdown edits ask nothing and write nothing",
          len(asker.messages) == n_asked and bs_page(pid)["revision_count"] == rev and bs_page(pid)["markdown"] == cur)
    r, _, text = await a.call("edit_page", page_id=pid, base_revision=rev - 1,
                              ops=[{"op": "str_replace", "old": "Final paragraph.", "new": "Stale."}])
    check("stale revision on a Markdown page -> revision_conflict", err(r, text, "revision_conflict"), text)

    # declined: nothing written
    asker.answer = "decline"
    r, d, text = await a.call("edit_page", page_id=pid, base_revision=rev,
                              ops=[{"op": "str_replace", "old": "Final paragraph.", "new": "Declined."}])
    asker.answer = "accept"
    check("declined Markdown edit writes nothing", d.get("status") == "declined" and bs_page(pid)["markdown"] == cur, text)

    # replace_page with the whole source
    new_src = cur.replace("## Notes", "## Remarks").replace("* first item\n", "")
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=rev, content=new_src)
    after = bs_page(pid)
    check("replace_page on a mixed Markdown page stores the source as sent",
          d.get("status") == "saved" and after["markdown"] == new_src, repr(after.get("markdown", "")[:200]))
    # dropping the include is allowed, but the box names it first (declined here)
    _, rp, _ = await a.call("read_page", page_id=pid)
    asker.answer = "decline"
    r, dd, text = await a.call("replace_page", page_id=pid, base_revision=after["revision_count"],
                               content=rp["source"].replace(f"{{{{@{other}}}}}\n\n", ""))
    asker.answer = "accept"
    check("replace_page dropping the include: box says 'Removes: page include', declined writes nothing",
          dd.get("status") == "declined" and removes_line(asker.messages[-1]) == f"Removes: page include {{{{@{other}}}}}"
          and bs_page(pid)["markdown"] == new_src, asker.messages[-1][:300])

    # undo walks back exactly
    r, u, text = await a.call("undo_change", change_id=d.get("change_id"))
    check("undo a Markdown replace: source back byte for byte", u.get("status") == "undone"
          and bs_page(pid)["markdown"] == cur, text)
    _, h, _ = await a.call("kb_page_history", page_id=pid)
    check("history lists the Markdown page changes",
          {c["change_id"] for c in h["changes"]} >= {first.get("change_id"), d.get("change_id")}, json.dumps(h)[:300])

    # Windows line ends survive an edit
    cid = pages.make("md crlf", markdown="* a\r\n* b\r\n\r\n1) c\r\n", book_id=2)
    raw = bs_page(cid)
    crlf = raw["markdown"]
    r, d, text = await a.call("edit_page", page_id=cid, base_revision=raw["revision_count"],
                              ops=[{"op": "str_replace", "old": "* b", "new": "* bee"}])
    check("\\r\\n line ends kept on a Markdown page",
          "\r\n" in crlf and d.get("status") == "saved" and bs_page(cid)["markdown"] == crlf.replace("* b", "* bee"),
          repr(bs_page(cid)["markdown"]))


# ---------------------------------------------------------------- create_page
async def create_page_cases(a: Agent, asker: Asker, pages: Pages):
    chapters = httpx.get(f"{API}/chapters", headers=BS_AUTH).json()["data"]
    ch = next(c for c in chapters if c["name"] == "Backups")
    stamp = pages.stamp
    gal_ref = await gallery_ref(a)
    md = (f"## Why\n\nScenario page about the quarterly zebra-valve inspection {stamp}, created in a chapter.\n\n"
          f"{gal_ref}\n\n## Steps\n\n1. Close the valve.\n2. Check the seal.\n")
    r, d, text = await a.call("create_page", chapter_id=ch["id"], name=f"{PREFIX}create {stamp}", markdown=md)
    pages.track(d.get("page_id"))
    raw = bs_page(d["page_id"]) if d.get("page_id") else {}
    check("create_page in a chapter: placed in that chapter and its book",
          d.get("status") == "saved" and raw.get("chapter_id") == ch["id"] and raw.get("book_id") == ch["book_id"],
          json.dumps(d))
    check("create_page box names book > chapter", f"> {ch['name']}" in asker.messages[-1], asker.messages[-1][:200])
    check("create_page reuses an existing gallery image", "/uploads/images/" in raw.get("raw_html", ""),
          gal_ref)
    _, s, _ = await a.call("kb_search", query=f"zebra-valve inspection {stamp}", top_k=3)
    check("new page is found by kb_search right away",
          any(x["page_id"] == d.get("page_id") for x in s.get("results", [])), json.dumps(s)[:300])
    _, h, _ = await a.call("kb_page_history", page_id=d["page_id"])
    check("new page history shows create_page", [c["tool"] for c in h.get("changes", [])] == ["create_page"])
    try:
        check("new page revision summary is '[AI] create · person'",
              summaries(d["page_id"]) == [f"[AI] create · {EMPLOYEE}"], str(summaries(d["page_id"])))
    except FileNotFoundError:
        pass

    n_pages = httpx.get(f"{API}/pages", headers=BS_AUTH, params={"count": 1}).json()["total"]
    asker.answer = "decline"
    r, d, text = await a.call("create_page", book_id=1, name=f"{PREFIX}declined {stamp}", markdown="Text.")
    asker.answer = "accept"
    check("create_page declined: no page created", d.get("status") == "declined"
          and httpx.get(f"{API}/pages", headers=BS_AUTH, params={"count": 1}).json()["total"] == n_pages, json.dumps(d))

    n0 = len(asker.messages)
    r, _, text = await a.call("create_page", name=f"{PREFIX}nowhere", markdown="Text.")
    check("create_page without book or chapter -> bad_op", err(r, text, "bad_op"), text)
    r, _, text = await a.call("create_page", book_id=1, chapter_id=ch["id"], name=f"{PREFIX}both", markdown="Text.")
    check("create_page with both book and chapter -> bad_op", err(r, text, "bad_op"), text)
    r, _, text = await a.call("create_page", book_id=999999, name=f"{PREFIX}ghost", markdown="Text.")
    check("create_page in a missing book -> not_found", err(r, text, "not_found"), text)
    r, _, text = await a.call("create_page", book_id=1, name=f"{PREFIX}blank", markdown="  \n ")
    check("create_page with blank content -> bad_op", err(r, text, "bad_op"), text)
    r, _, text = await a.call("create_page", book_id=1, name=f"{PREFIX}outside img",
                              markdown="![x](https://example.com/a.png)")
    check("create_page with an outside image -> unknown_image", err(r, text, "unknown_image"), text)
    check("create_page bad input never asks the person", len(asker.messages) == n0, str(len(asker.messages) - n0))

    async with Agent(a.url, KEYS["agent-contractor"], Asker(), "casey@example.com") as c:
        r, _, text = await c.call("create_page", book_id=1, name=f"{PREFIX}contractor", markdown="Text.")
        check("create_page with an account that cannot create -> not_permitted (or not_found)",
              bool(r.is_error) and ("not_permitted" in text or "not_found" in text), text)


# ---------------------------------------------------------------- upload_image
async def upload_cases(a: Agent, asker: Asker, pages: Pages, mcp_url: str):
    for fmt, mime in (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("GIF", "image/gif"), ("WEBP", "image/webp")):
        r, d, text = await a.call("upload_image", image=image_b64(fmt), mime_type=mime, name=f"t-{fmt}", alt=fmt)
        check(f"upload_image accepts {mime}", d.get("ref", "").startswith("kb://upload/"), text)
    r, d, text = await a.call("upload_image", image="data:image/png;base64," + image_b64("PNG"),
                              mime_type="image/png", name="with prefix", alt="x")
    check("upload_image accepts a data: URL prefix", d.get("ref", "").startswith("kb://upload/"), text)
    r, _, text = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/jpeg", name="wrong", alt="x")
    check("PNG data sent as image/jpeg -> bad_image", err(r, text, "bad_image"), text)
    r, _, text = await a.call("upload_image", image=base64.b64encode(b"%PDF-1.4 not an image").decode(),
                              mime_type="image/png", name="pdf", alt="x")
    check("non-image data -> bad_image", err(r, text, "bad_image"), text)
    big = base64.b64encode(b"\x89PNG" + b"0" * (5 * 1024 * 1024 + 10)).decode()
    r, _, text = await a.call("upload_image", image=big, mime_type="image/png", name="big", alt="x")
    check("image over 5 MB -> bad_image", err(r, text, "bad_image"), text)
    noise = Image.frombytes("RGB", (1200, 1200), __import__("os").urandom(1200 * 1200 * 3))
    buf = io.BytesIO()
    noise.save(buf, "PNG")
    size_mb = len(buf.getvalue()) / 1024 / 1024
    r, d, text = await a.call("upload_image", image=base64.b64encode(buf.getvalue()).decode(), mime_type="image/png",
                              name="big-photo", alt="Big photo")
    big_ref = d.get("ref", "")
    check(f"a {size_mb:.1f} MB photo is accepted (just under the 5 MB limit)", big_ref.startswith("kb://upload/"), text)
    r, _, text = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/svg+xml", name="svg", alt="x")
    check("SVG type refused", bool(r.is_error), text)

    # one person's staged image cannot be used by another
    _, up, _ = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/png", name="mine", alt="Mine")
    pid = pages.make("upload")
    async with Agent(mcp_url, KEYS["agent-admin"], Asker(), "someone.else@example.com") as other:
        r, _, text = await edit(other, pid, [top(f"![x]({up['ref']})")])
        check("someone else's staged image -> unknown_image", err(r, text, "unknown_image"), text)
    # declined edit with a staged image stores nothing; the same ref still works afterwards
    asker.answer = "decline"
    r, d, _ = await edit(a, pid, [top(f"![Mine]({up['ref']})")])
    asker.answer = "accept"
    check("declined edit: staged image not stored", d.get("status") == "declined" and len(gallery(pid)) == 0)
    r, d, text = await edit(a, pid, [top(f"![Mine]({up['ref']})")])
    check("same staged ref works on the next try", d.get("status") == "saved" and len(gallery(pid)) == 1, text)
    r, d, text = await edit(a, pid, [top(f"![Mine again]({up['ref']})")])
    check("a staged ref can be used again (uploaded again)", d.get("status") == "saved" and len(gallery(pid)) == 2, text)
    if big_ref:
        r, d, text = await edit(a, pid, [top(f"![Big photo]({big_ref})")])
        g = gallery(pid)
        check("the big photo goes into the page and BookStack's gallery",
              d.get("status") == "saved" and len(g) == 3 and any(x["name"] == "big-photo" for x in g),
              text + json.dumps([x["name"] for x in g]))


# ---------------------------------------------------------------- undo_change + kb_page_history
async def undo_and_history_cases(a: Agent, asker: Asker, pages: Pages, mcp_url: str):
    marker = f"Quokka lubrication checklist {pages.stamp}"
    pid = pages.make("undo", html=fixture_html() + f"<p>{marker}. {LONG}</p>",
                     tags=[{"name": "system", "value": "SCADA"}])
    original = bs_page(pid)["raw_html"]
    _, up, _ = await a.call("upload_image", image=image_b64("PNG"), mime_type="image/png", name="gauge", alt="Gauge")
    p = await read(a, pid)
    r, d, text = await edit(a, pid, [top(f"![Gauge]({up['ref']})"),
                                     {"op": "str_replace", "old": "\n\n" + txt(p, marker), "new": ""}])
    r, u, text = await a.call("undo_change", change_id=d.get("change_id"))
    now = bs_page(pid)
    check("undo an edit that added a photo and deleted a paragraph: content back",
          u.get("status") == "undone" and now["raw_html"] == original, text)
    check("undo keeps page tags", ("system", "SCADA") in [(t["name"], t["value"]) for t in now["tags"]])
    _, s, _ = await a.call("kb_search", query="Quokka lubrication checklist", top_k=5)
    check("undo re-indexes the page: the deleted paragraph is found again", u.get("indexed") is True
          and any(x["page_id"] == pid and "Quokka" in json.dumps(x) for x in s.get("results", [])),
          json.dumps(s)[:200])
    try:
        check("undo summary names the change and person",
              summaries(pid)[-1].startswith(f"[AI] Undo #{d.get('change_id')} · {EMPLOYEE}"), summaries(pid)[-1])
    except FileNotFoundError:
        pass

    # replace_page then undo
    p = await read(a, pid)
    kept = "\n\n".join(keep(b) for b in p["blocks"][1:])
    r, d, text = await a.call("replace_page", page_id=pid, base_revision=p["page"]["revision"],
                              content="## Summary\n\nPump checks, short version.\n\n" + kept)
    before_undo = bs_page(pid)["revision_count"]
    r, u, text = await a.call("undo_change", change_id=d.get("change_id"))
    check("undo a replace_page: content back, one new revision",
          u.get("status") == "undone" and bs_page(pid)["raw_html"] == original
          and bs_page(pid)["revision_count"] == before_undo + 1, text)

    # client_approval key undoes its own change
    async with Agent(mcp_url, KEYS["agent-approval"], None, EMPLOYEE) as lc:
        p = await read(lc, pid)
        r, d, text = await edit(lc, pid, [top("From the approval client.")],
                                rev=p["page"]["revision"])
        r, u, text = await lc.call("undo_change", change_id=d.get("change_id"))
        check("client_approval key can undo its own change", u.get("status") == "undone", text)
        _, h, _ = await lc.call("kb_page_history", page_id=pid)
        check("history shows confirmed_by client_approval",
              any(c["confirmed_by"] == "client_approval" for c in h["changes"]), json.dumps(h["changes"])[:300])

    # history: newest first, limit, undo revision recorded
    _, h, _ = await a.call("kb_page_history", page_id=pid, limit=2)
    check("kb_page_history limit=2 returns two rows, newest first",
          len(h["changes"]) == 2 and h["changes"][0]["change_id"] > h["changes"][1]["change_id"], json.dumps(h)[:300])
    _, h, _ = await a.call("kb_page_history", page_id=pid, limit=10)
    undone = [c for c in h["changes"] if c["status"] == "undone"]
    check("undone rows carry their undo revision", undone and all(c["undo_revision"] for c in undone))
    check("history gives the BookStack revisions link", h.get("revisions_url", "").endswith("/revisions"),
          h.get("revisions_url"))
    r, _, text = await a.call("kb_page_history", page_id=pid, limit=0)
    check("kb_page_history limit 0 -> refused", bool(r.is_error), text)
    fresh = pages.make("no history")
    _, h, text = await a.call("kb_page_history", page_id=fresh)
    check("page with no AI changes: empty list and a plain note", h.get("changes") == [] and "No AI changes to this page yet" in text, text)
    r, _, text = await a.call("kb_page_history", page_id=999999)
    check("kb_page_history on an unknown page -> page_not_found", err(r, text, "page_not_found"), text)

    # page deleted in BookStack after the AI change -> undo reports page_not_found
    gone = pages.make("deleted")
    r, d, _ = await edit(a, gone, [top("Soon deleted.")])
    httpx.delete(f"{API}/pages/{gone}", headers=BS_AUTH)
    r, _, text = await a.call("undo_change", change_id=d.get("change_id"))
    check("undo after the page was deleted -> page_not_found", err(r, text, "page_not_found"), text)

    # a failed write is recorded and cannot be undone
    async with Agent(mcp_url, KEYS["agent-contractor"], Asker(), "casey@example.com") as c:
        p = await read(c, pid)
        r, _, text = await edit(c, pid, [top("No rights.")],
                                rev=p["page"]["revision"])
        _, h, _ = await c.call("kb_page_history", page_id=pid)
        failed_row = next((x for x in h["changes"] if x["status"] == "failed"), None)
        check("a refused write shows as failed in the history", failed_row is not None, json.dumps(h["changes"])[:300])
        if failed_row:
            r, _, text = await c.call("undo_change", change_id=failed_row["change_id"])
            check("a failed change cannot be undone -> not_undoable", err(r, text, "not_undoable"), text)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mcp", default="http://localhost:8080/mcp")
    asyncio.run(main(ap.parse_args().mcp))
