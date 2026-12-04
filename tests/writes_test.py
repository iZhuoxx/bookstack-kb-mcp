"""Offline checks of the edit planner (no BookStack needed).

    python tests/writes_test.py"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb_mcp import writes  # noqa: E402
from kb_mcp.blocks import page_blocks  # noqa: E402

passed, failed = [], []


def check(name: str, cond: bool, detail: str = ""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  -- {detail}" if detail and not cond else ""))


PAGE = {"id": 1, "editor": "wysiwyg", "raw_html": (
    '<h2 id="bkmrk-intro">Intro</h2>\n'
    '<p id="bkmrk-a">Alpha paragraph with enough words to count as real text on the page, and then some more words.</p>\n'
    '<p class="callout info" id="bkmrk-c">Callout text stays HTML.</p>\n'
    '<p id="bkmrk-inc">{{@5#bkmrk-x}}</p>\n'
    '<ul id="bkmrk-l"><li>one</li><li>two</li><li>three</li></ul>\n'
    '<p id="bkmrk-b">Beta paragraph, also long enough to keep the shrink guard quiet here when only one block goes.</p>\n')}


async def nolookup(_):
    return None


def images(page):
    _, res = page_blocks(page, [])
    return writes.Images([], res, nolookup, {"up1"}, page["raw_html"])


async def expect_error(code: str, coro):
    try:
        await coro
    except writes.EditError as e:
        return e.code == code
    return False


async def main():
    blocks, _ = page_blocks(PAGE, [])
    ids = {b.content[:5]: b.id for b in blocks}

    s = writes.sanitize('<p onclick="x()">hi<script>alert(1)</script><a href="javascript:x">l</a></p>')
    check("sanitize drops scripts, handlers and javascript: links",
          "script" not in s and "onclick" not in s and "javascript" not in s, s)

    plan = await writes.plan_edit(PAGE, blocks, [writes.Op("str_replace", "b2", old="Alpha", new="Gamma")], images(PAGE))
    check("str_replace keeps the block anchor", 'id="bkmrk-a">Gamma paragraph' in plan.html, plan.html)
    check("untouched blocks are byte-identical", '<p class="callout info" id="bkmrk-c">Callout text stays HTML.</p>' in plan.html)
    check("diff shows - and + lines", "- Alpha paragraph" in plan.diff and "+ Gamma paragraph" in plan.diff, plan.diff)

    plan = await writes.plan_edit(PAGE, blocks, [writes.Op("insert", "b1", content="New ![x](kb://upload/up1)")], images(PAGE))
    check("insert with a staged image records the upload", plan.uploads == ["up1"] and "kb://upload/up1" in plan.html)

    check("include block is read-only", await expect_error(
        "readonly_block", writes.plan_edit(PAGE, blocks, [writes.Op("delete", "b4")], images(PAGE))))
    check("html block needs HTML", await expect_error(
        "format_mismatch", writes.plan_edit(PAGE, blocks, [writes.Op("replace", "b3", content="words")], images(PAGE))))
    check("two ops on one block are refused", await expect_error("bad_op", writes.plan_edit(
        PAGE, blocks, [writes.Op("delete", "b2"), writes.Op("str_replace", "b2", old="Alpha", new="x")], images(PAGE))))
    check("unknown image ref refused", await expect_error("unknown_image", writes.plan_edit(
        PAGE, blocks, [writes.Op("insert", "b1", content="![x](kb://upload/nope)")], images(PAGE))))
    check("deleting most of the page trips shrink_guard", await expect_error("shrink_guard", writes.plan_edit(
        PAGE, blocks, [writes.Op("delete", "b2"), writes.Op("delete", "b6"), writes.Op("delete", "b5")], images(PAGE))))

    keep_all = "\n".join(f"<!-- kb:keep {b.id} -->" for b in blocks)
    plan = await writes.plan_replace(PAGE, blocks, keep_all, images(PAGE))
    check("replace_page keeping every block changes nothing but whitespace",
          plan.html.replace("\n", "") == PAGE["raw_html"].replace("\n", ""), plan.html)
    check("replace_page without the include keep -> readonly_block", await expect_error(
        "readonly_block", writes.plan_replace(PAGE, blocks, "# New\n\n" + "words " * 60, images(PAGE))))

    md_page = {"id": 2, "editor": "markdown", "markdown": "## A\n\nText one.\n\n- x\n- y\n",
               "raw_html": '<h2 id="bkmrk-a">A</h2>\n<p id="bkmrk-text-one.">Text one.</p>\n<ul id="bkmrk-x"><li>x</li><li>y</li></ul>'}
    mb, _ = page_blocks(md_page, [])
    plan = await writes.plan_edit(md_page, mb, [writes.Op("str_replace", "b2", old="one", new="two")], images(md_page))
    check("Markdown page is written back as Markdown",
          plan.editor == "markdown" and plan.markdown == "## A\n\nText two.\n\n- x\n- y\n", repr(plan.markdown))

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        sys.exit(1)


asyncio.run(main())
