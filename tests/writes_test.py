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
    '<p id="bkmrk-b">Beta paragraph, long enough to read like a real paragraph on a real page.</p>\n')}


async def nolookup(_):
    return None


SRC = ["https://*.youtube.com", "https://*.vimeo.com"]
ORIGIN = "https://wiki.example.com"


def images(page):
    _, res = page_blocks(page, [])
    return writes.Images([], res, nolookup, {"up1"}, page["raw_html"], SRC, ORIGIN)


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
    plan = await writes.plan_edit(PAGE, blocks, [writes.Op("delete", "b2"), writes.Op("delete", "b6"),
                                                 writes.Op("delete", "b5")], images(PAGE))
    check("deleting most of the page is allowed (shown in the diff)",
          "Alpha" not in plan.html and "Beta" not in plan.html and plan.diff.count("[delete") == 3, plan.diff)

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

    # media blocks: iframe/video/audio can be changed or deleted, only to allowed sources
    media_page = {"id": 3, "editor": "wysiwyg", "raw_html": (
        '<p id="bkmrk-t">Training video for the new line, with some words so the page has text in it.</p>\n'
        '<p id="bkmrk-v"><iframe src="https://www.youtube.com/embed/old" width="560" height="315" '
        'onload="x()" allowfullscreen></iframe></p>\n'
        '<video id="bkmrk-w" controls><source src="/attachments/7" type="video/mp4"></video>\n'
        '<p id="bkmrk-o"><object data="https://example.com/x.swf"></object></p>\n')}
    mb, _ = page_blocks(media_page, [])
    kinds = [(b.type, b.editable) for b in mb]
    check("iframe and video are editable media blocks; object stays read-only",
          kinds[1:] == [("media", True), ("media", True), ("media", False)], str(kinds))
    check("media block shows its cleaned embed HTML",
          mb[1].content == '<iframe allowfullscreen="" height="315" src="https://www.youtube.com/embed/old" '
                           'width="560"></iframe>', mb[1].content)

    async def media(op):
        return await writes.plan_edit(media_page, mb, [op], images(media_page))

    plan = await media(writes.Op("str_replace", "b2", old="embed/old", new="embed/new"))
    check("media str_replace: new address, wrapper and anchor kept",
          '<p id="bkmrk-v"><iframe allowfullscreen="" height="315" src="https://www.youtube.com/embed/new"'
          in plan.html, plan.html)
    check("media diff shows the old and new embed", "[change b2 · media]" in plan.diff
          and 'src="https://www.youtube.com/embed/old"' in plan.diff.split("\n+")[0]
          and '+ <iframe allowfullscreen="" height="315" src="https://www.youtube.com/embed/new"' in plan.diff,
          plan.diff)
    plan = await media(writes.Op("replace", "b2", content='<iframe src="https://player.vimeo.com/video/9" '
                                                          'onload="steal()" style="x" srcdoc="<b>">x</iframe>'))
    check("media replace: allowed host saved, handlers/style/srcdoc dropped",
          'src="https://player.vimeo.com/video/9"' in plan.html and "onload" not in plan.html
          and "srcdoc" not in plan.html and "style" not in plan.html, plan.html)
    plan = await media(writes.Op("replace", "b3", content='<video controls><source src="/attachments/8" '
                                                          'type="video/mp4"></video>'))
    check("video on BookStack itself is allowed, anchor kept",
          '<video controls="" id="bkmrk-w"><source src="/attachments/8"' in plan.html, plan.html)
    plan = await media(writes.Op("delete", "b2"))
    check("media block can be deleted", "iframe" not in plan.html and "[delete b2 · media]" in plan.diff, plan.diff)
    for name, html in (("host not on the list", '<iframe src="https://evil.example.net/x"></iframe>'),
                       ("bare host when only *.youtube.com is allowed", '<iframe src="https://youtube.com/x"></iframe>'),
                       ("lookalike host", '<iframe src="https://www.youtube.com.evil.net/x"></iframe>'),
                       ("plain http", '<iframe src="http://www.youtube.com/embed/x"></iframe>'),
                       ("scheme-relative other host", '<iframe src="//evil.example.net/x"></iframe>'),
                       ("javascript: address", '<iframe src="javascript:alert(1)"></iframe>'),
                       ("video source elsewhere", '<video><source src="https://evil.example.net/v.mp4"></video>'),
                       ("poster elsewhere", '<video src="/attachments/8" poster="https://evil.example.net/p.png"></video>')):
        check(f"media replace refused: {name}", await expect_error("embed_not_allowed", media(
            writes.Op("replace", "b2", content=html))))
    for name, html in (("text instead of an embed", "Just text"),
                       ("two embeds", '<iframe src="https://www.youtube.com/a"></iframe>'
                                      '<iframe src="https://www.youtube.com/b"></iframe>'),
                       ("an embed tag", '<embed src="https://www.youtube.com/a">'),
                       ("no src", "<iframe></iframe>")):
        check(f"media replace refused: {name}", await expect_error("format_mismatch", media(
            writes.Op("replace", "b2", content=html))))
    check("object embeds stay read-only", await expect_error("readonly_block", media(writes.Op("delete", "b4"))))
    # inserting new embeds: on a line of their own, same allowlist
    plan = await media(writes.Op("insert", "b1", content='Watch this first:\n'
                                 '<iframe src="https://www.youtube.com/embed/new1" onload="x()" width="560"></iframe>\n'
                                 'Then read on.'))
    check("insert an iframe between text: allowed host kept, handler dropped, text around it kept",
          '<p>Watch this first:</p><iframe src="https://www.youtube.com/embed/new1" width="560"></iframe>'
          '<p>Then read on.</p>' in plan.html, plan.html)
    check("insert diff shows the cleaned embed",
          '+ <iframe src="https://www.youtube.com/embed/new1" width="560"></iframe>' in plan.diff, plan.diff)
    plan = await media(writes.Op("insert", "b1", content='<video controls>\n  <source src="/attachments/9" '
                                                         'type="video/mp4">\n</video>'))
    check("insert a multi-line video from BookStack itself",
          '<source src="/attachments/9" type="video/mp4"/>' in plan.html, plan.html)
    for code, name, md in (("embed_not_allowed", "host not on the list", '<iframe src="https://evil.example.net/x"></iframe>'),
                           ("format_mismatch", "iframe inside a sentence",
                            'See <iframe src="https://www.youtube.com/embed/a"></iframe> here.'),
                           ("format_mismatch", "unclosed iframe", '<iframe src="https://www.youtube.com/embed/a">'),
                           ("format_mismatch", "an <object> tag", '<object data="https://www.youtube.com/a"></object>')):
        check(f"insert embed refused: {name}", await expect_error(code, media(
            writes.Op("insert", "b1", content=md))))
    plan = await media(writes.Op("insert", "b1", content="```html\n<iframe src=\"https://evil.example.net\"></iframe>\n```"))
    check("an iframe inside a code block is just code",
          '<iframe src="https://evil' not in plan.html and '&lt;iframe src="https://evil' in plan.html,
          plan.html)
    md_page = {"id": 4, "editor": "markdown", "raw_html": '<p id="bkmrk-x">Text.</p>',
               "markdown": "Text."}
    mpb, _ = page_blocks(md_page, [])
    plan = await writes.plan_edit(md_page, mpb, [writes.Op("insert", "b1", content=
                                  '<iframe src="https://player.vimeo.com/video/5" onload="x()"></iframe>')],
                                  images(md_page))
    check("Markdown page stores the cleaned embed in its Markdown",
          'src="https://player.vimeo.com/video/5"' in plan.markdown and "onload" not in plan.markdown,
          repr(plan.markdown))
    html, _ = await writes.plan_create('# New\n\n<iframe src="https://www.youtube.com/embed/c"></iframe>\n',
                                       images(md_page))
    check("create_page takes an embed too", 'src="https://www.youtube.com/embed/c"' in html, html)

    check("source list '*' allows any https host",
          writes.source_allowed("https://any.example.org/v", ["*"]))

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        sys.exit(1)


asyncio.run(main())
