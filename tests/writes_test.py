"""Offline checks of the edit planner (no BookStack needed).

    python tests/writes_test.py"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb_mcp import mdsource, writes  # noqa: E402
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

    # unsafe content is refused, never silently removed, so the confirmation shows what is saved
    for name, op in (("handler in an html block", writes.Op("replace", "b3", content='<p class="callout info" onclick="x()">t</p>')),
                     ("script in an html block", writes.Op("replace", "b3", content='<p class="callout info">t<script>x()</script></p>')),
                     ("javascript: href in an html block", writes.Op("replace", "b3", content='<p class="callout info"><a href="javascript:x()">t</a></p>')),
                     ("str_replace adding a handler", writes.Op("str_replace", "b3", old='class="callout info"', new='class="callout info" onmouseover="x()"')),
                     ("javascript: link in Markdown", writes.Op("replace", "b2", content="[go](javascript:alert(1))")),
                     ("raw script in Markdown", writes.Op("insert", "b2", content="<script>alert(1)</script>")),
                     ("style element in Markdown", writes.Op("insert", "b2", content="<style>p{color:red}</style>")),
                     ("form in Markdown", writes.Op("insert", "b2", content='<form action="/x"><input name="a"></form>')),
                     ("srcdoc", writes.Op("insert", "b2", content='<div srcdoc="&lt;script&gt;">x</div>'))):
        check(f"refused, not stripped: {name}",
              await expect_error("unsafe_html", writes.plan_edit(PAGE, blocks, [op], images(PAGE))))
    plan = await writes.plan_edit(PAGE, blocks, [writes.Op("replace", "b3", content='<p class="callout warning">New text.</p>')],
                                  images(PAGE))
    check("html block: what the confirmation shows is what is saved",
          '+ <p class="callout warning">New text.</p>' in plan.diff
          and '<p class="callout warning" id="bkmrk-c">New text.</p>' in plan.html, plan.diff + plan.html)
    check("html block: off-list iframe inside it is refused", await expect_error("embed_not_allowed", writes.plan_edit(
        PAGE, blocks, [writes.Op("replace", "b3", content='<div><iframe src="https://evil.example.net/x"></iframe></div>')],
        images(PAGE))))
    check("html block: <object> is refused", await expect_error("embed_not_allowed", writes.plan_edit(
        PAGE, blocks, [writes.Op("replace", "b3", content='<div><object data="/x.swf"></object></div>')], images(PAGE))))
    plan = await writes.plan_edit(PAGE, blocks, [writes.Op("replace", "b3", content=(
        '<table><tr><td><iframe src="https://www.youtube.com/embed/t"></iframe></td></tr></table>'))], images(PAGE))
    check("html block: allowed iframe inside a table is kept as shown",
          '<iframe src="https://www.youtube.com/embed/t"></iframe>' in plan.html, plan.html)
    legacy = {"id": 2, "editor": "wysiwyg", "raw_html": (
        '<p id="bkmrk-old" onclick="legacy()">Old text with a handler.</p><p id="bkmrk-n">Next.</p>')}
    lb, _ = page_blocks(legacy, [])
    plan = await writes.plan_edit(legacy, lb, [writes.Op("str_replace", "b2", old="Next.", new="Then.")], images(legacy))
    check("what the page already has is left alone when editing elsewhere",
          'onclick="legacy()"' in plan.html and "Then." in plan.html, plan.html)
    check("create_page refuses a script", await expect_error("unsafe_html", writes.plan_create(
        "Hello\n\n<script>x()</script>", images(PAGE))))
    check("replace_page refuses a handler", await expect_error("unsafe_html", writes.plan_replace(
        PAGE, blocks, '<p onclick="x()">Hi</p>\n\n<!-- kb:keep b4 -->', images(PAGE))))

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
    plan = await mdsource.plan_edit(md_page, mdsource.view(md_page["markdown"], []),
                                    [writes.Op("str_replace", None, old="one", new="two")], images(md_page))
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
                                                          'style="x">x</iframe>'))
    check("media replace: allowed host saved, style dropped (the diff shows the cleaned element)",
          'src="https://player.vimeo.com/video/9"' in plan.html and "style" not in plan.html
          and "style" not in plan.diff, plan.html)
    for name, html in (("event handler", '<iframe src="https://player.vimeo.com/video/9" onload="steal()"></iframe>'),
                       ("srcdoc", '<iframe src="https://player.vimeo.com/video/9" srcdoc="<b>"></iframe>')):
        check(f"media replace refused, not stripped: {name}", await expect_error("unsafe_html", media(
            writes.Op("replace", "b2", content=html))))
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
                       ("video source elsewhere", '<video><source src="https://evil.example.net/v.mp4"></video>'),
                       ("poster elsewhere", '<video src="/attachments/8" poster="https://evil.example.net/p.png"></video>')):
        check(f"media replace refused: {name}", await expect_error("embed_not_allowed", media(
            writes.Op("replace", "b2", content=html))))
    check("media replace refused: javascript: address", await expect_error("unsafe_html", media(
        writes.Op("replace", "b2", content='<iframe src="javascript:alert(1)"></iframe>'))))
    for name, html in (("text instead of an embed", "Just text"),
                       ("two embeds", '<iframe src="https://www.youtube.com/a"></iframe>'
                                      '<iframe src="https://www.youtube.com/b"></iframe>'),
                       ("an embed tag", '<embed src="https://www.youtube.com/a">'),
                       ("no src", "<iframe></iframe>")):
        check(f"media replace refused: {name}", await expect_error("format_mismatch", media(
            writes.Op("replace", "b2", content=html))))
    check("object embeds stay read-only", await expect_error("readonly_block", media(writes.Op("delete", "b4"))))
    # inserting new embeds: on a line of their own, same allowlist
    check("insert an iframe with a handler is refused", await expect_error("unsafe_html", media(writes.Op(
        "insert", "b1", content='<iframe src="https://www.youtube.com/embed/new1" onload="x()"></iframe>'))))
    plan = await media(writes.Op("insert", "b1", content='Watch this first:\n'
                                 '<iframe src="https://www.youtube.com/embed/new1" width="560"></iframe>\n'
                                 'Then read on.'))
    check("insert an iframe between text: allowed host kept, text around it kept",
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
    md_page = {"id": 4, "editor": "markdown", "raw_html": '<p id="bkmrk-x">Text.</p>', "markdown": "Text."}
    html, _ = await writes.plan_create('# New\n\n<iframe src="https://www.youtube.com/embed/c"></iframe>\n',
                                       images(md_page))
    check("create_page takes an embed too", 'src="https://www.youtube.com/embed/c"' in html, html)

    check("source list '*' allows any https host",
          writes.source_allowed("https://any.example.org/v", ["*"]))

    await markdown_pages()

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        sys.exit(1)


# ---- Markdown-editor pages: edits work on the source --------------------------------
WIKI = "https://wiki.example.com/uploads/images"
MD_SRC = f"""## Setup

* first item
* second item

Some **bold** text with a
hard wrapped line.

<p class="callout warning">Do not power off during backup.</p>

<details><summary>More</summary>

Hidden text.

</details>

<div drawio-diagram="7"><img src="{WIKI}/drawio/2026-12/drawing-7.png"></div>

{{{{@5#bkmrk-x}}}}

[![shot.png]({WIKI}/gallery/2026-12/scaled-1680-/shot.png)]({WIKI}/gallery/2026-12/shot.png)

<iframe src="https://www.youtube.com/embed/abc" width="560"></iframe>

1) step one
2) step two

## Notes

Last paragraph.
"""
GALLERY = [{"id": 31, "name": "shot.png", "type": "gallery", "url": f"{WIKI}/gallery/2026-12/shot.png",
            "path": "/uploads/images/gallery/2026-12/shot.png"}]


def md_page(src: str = MD_SRC) -> dict:
    html = mdsource._md.render(src).replace("<h2>Setup", '<h2 id="bkmrk-setup">Setup') \
        .replace("<h2>Notes", '<h2 id="bkmrk-notes">Notes')
    return {"id": 8, "editor": "markdown", "markdown": src, "raw_html": html}


async def md_plan(page: dict, ops=None, replace: str | None = None, lookup=nolookup):
    _, res = page_blocks(page, GALLERY)
    imgs = writes.Images(GALLERY, res, lookup, {"up1"}, page["raw_html"], SRC, ORIGIN)
    src = mdsource.view(page["markdown"], GALLERY)
    if replace is not None:
        return await mdsource.plan_replace(page, src, replace, imgs)
    return await mdsource.plan_edit(page, src, ops, imgs)


def sr(old, new):
    return writes.Op("str_replace", None, old=old, new=new)


def ins(line, content):
    return writes.Op("insert", None, content=content, line=line)


async def md_error(code: str, page: dict, ops=None, replace=None):
    try:
        await md_plan(page, ops, replace)
    except writes.EditError as e:
        return e.code == code, str(e)
    return False, "no error"


async def markdown_pages():
    page = md_page()
    blocks, _ = page_blocks(page, GALLERY)
    src = mdsource.view(MD_SRC, GALLERY)
    lines = src.lines()
    check("md view: one line per source line", len(lines) == MD_SRC.count("\n"), str(len(lines)))
    check("md view: gallery image shown as kb://img/31, the link around it kept",
          f"[![shot.png](kb://img/31)]({WIKI}/gallery/2026-12/shot.png)" in src.text, src.text)
    check("md view: other image shown as kb://ext/1", 'src="kb://ext/1"' in src.text)
    check("md view: numbered lines", mdsource.numbered(lines[:2], 1) == "   1\t## Setup\n   2\t")
    secs = mdsource.sections(src, blocks)
    check("md sections: headings with line and citation handle",
          secs == [{"line": 1, "heading": "## Setup", "src": "p8#bkmrk-setup"},
                   {"line": 28, "heading": "## Notes", "src": "p8#bkmrk-notes"}], str(secs))
    imgs, ext = mdsource.images_on_page(src)
    check("md images list", imgs == [{"ref": "kb://img/31", "name": "shot.png", "type": "gallery"}]
          and ext == [{"ref": "kb://ext/1", "url": f"{WIKI}/drawio/2026-12/drawing-7.png"}], f"{imgs} {ext}")

    plan = await md_plan(page, replace=src.text)
    check("md replace with the source as read writes it back byte for byte", plan.markdown == MD_SRC)
    check("md unchanged source: diff says so", plan.diff == "(no change to the content)", plan.diff)

    plan = await md_plan(page, [sr("Last paragraph.", "Final paragraph.")])
    check("md str_replace: only that text changes, every other byte kept",
          plan.markdown == MD_SRC.replace("Last paragraph.", "Final paragraph."))
    check("md str_replace keeps * bullets, 1) steps, hard wraps and raw HTML",
          all(x in plan.markdown for x in ("* first item", "1) step one", "text with a\nhard wrapped",
                                           '<p class="callout warning">', "<details><summary>")))
    check("md diff is a source line diff with the line number",
          plan.diff == "… line 29\n  \n- Last paragraph.\n+ Final paragraph.", plan.diff)
    check("md plan is written as Markdown", plan.editor == "markdown" and plan.html is None)
    check("md stats count lines", plan.stats == {"lines_before": 30, "lines_after": 30, "lines_removed": 1,
                                                 "lines_added": 1}, str(plan.stats))

    plan = await md_plan(page, [sr("Do not power off", "Never power off")])
    check("md edit inside a callout keeps its HTML", '<p class="callout warning">Never power off during backup.</p>'
          in plan.markdown and plan.markdown.count("\n") == MD_SRC.count("\n"))
    plan = await md_plan(page, [sr("Hidden text.", "Hidden text, now longer.")])
    check("md edit inside <details>", "Hidden text, now longer." in plan.markdown
          and plan.markdown == MD_SRC.replace("Hidden text.", "Hidden text, now longer."))

    plan = await md_plan(page, [ins(4, "* third item")])
    check("md insert after a line", plan.markdown == MD_SRC.replace("* second item\n", "* second item\n* third item\n"))
    plan = await md_plan(page, [ins(0, "# Title\n")])
    check("md insert at the top", plan.markdown == "# Title\n" + MD_SRC)
    plan = await md_plan(page, [ins(30, "\nAppended.")])
    check("md insert after the last line", plan.markdown == MD_SRC + "\nAppended.\n", repr(plan.markdown[-30:]))
    plan = await md_plan(page, [sr("* first item\n", ""), ins(3, "* third item")])
    check("md ops apply in order; line numbers follow earlier ops",
          plan.markdown == MD_SRC.replace("* first item\n* second item\n", "* second item\n* third item\n"),
          plan.markdown[:80])
    plan = await md_plan(page, [sr("[![shot.png](kb://img/31)]", "Screenshot:\n\n[![shot.png](kb://img/31)]")])
    check("md moving an image keeps its exact address",
          f"Screenshot:\n\n[![shot.png]({WIKI}/gallery/2026-12/scaled-1680-/shot.png)]" in plan.markdown)
    plan = await md_plan(page, [ins(30, "\n![new](kb://upload/up1)")])
    check("md new uploaded image stays a placeholder until the write",
          plan.markdown.endswith("![new](kb://upload/up1)\n") and plan.uploads == ["up1"], plan.markdown[-40:])
    plan = await md_plan(page, [ins(30, '\n<iframe src="https://player.vimeo.com/video/5"></iframe>')])
    check("md new iframe from an allowed source", "player.vimeo.com/video/5" in plan.markdown)

    for code, name, ops in (
            ("no_match", "text not in the source", [sr("Nope", "x")]),
            ("multiple_matches", "text found twice", [sr("item", "x")]),
            ("no_match", "line numbers copied into old", [sr("  31\tLast paragraph.", "x")]),
            ("bad_op", "block id on a Markdown page", [writes.Op("str_replace", "b2", old="Last", new="x")]),
            ("bad_op", "delete op on a Markdown page", [writes.Op("delete", None)]),
            ("bad_op", "insert without line", [writes.Op("insert", None, content="x")]),
            ("bad_op", "insert past the end", [ins(99, "x")]),
            ("unsafe_html", "new <script>", [ins(30, "<script>alert(1)</script>")]),
            ("unsafe_html", "new event handler", [sr("<details>", '<details ontoggle="x()">')]),
            ("unsafe_html", "new javascript: link", [ins(30, "[go](javascript:alert(1))")]),
            ("unsafe_html", "new javascript: link in HTML", [ins(30, '<a href="javascript:alert(1)">go</a>')]),
            ("unsafe_html", "new <style>", [ins(30, "<style>p{}</style>")]),
            ("embed_not_allowed", "iframe off the allowed list", [ins(30, '<iframe src="https://evil.example.net/x"></iframe>')]),
            ("embed_not_allowed", "existing iframe pointed elsewhere", [sr("www.youtube.com/embed/abc", "evil.example.net/x")]),
            ("embed_not_allowed", "new <object>", [ins(30, '<object data="https://www.youtube.com/a"></object>')]),
            ("unknown_image", "image from outside BookStack", [ins(30, "![x](https://evil.example.net/a.png)")]),
            ("unknown_image", "unknown gallery image", [ins(30, "![x](kb://img/999)")]),
            ("unknown_image", "unknown kb://ext ref", [ins(30, "![x](kb://ext/9)")]),
            ("unknown_image", "unknown upload", [ins(30, "![x](kb://upload/zzz)")]),
            ("readonly_block", "draw.io diagram removed", [sr('<div drawio-diagram="7">', '<div>')]),
            ("readonly_block", "page include changed", [sr("{{@5#bkmrk-x}}", "{{@6#bkmrk-x}}")]),
            ("readonly_block", "page include removed", [sr("{{@5#bkmrk-x}}\n", "")])):
        ok, detail = await md_error(code, page, ops)
        check(f"md refused: {name}", ok, detail)
    ok, detail = await md_error("bad_op", page, replace="<!-- kb:keep b1 -->\nText")
    check("md replace_page refuses kb:keep lines", ok, detail)
    ok, detail = await md_error("readonly_block", page, replace="## Setup\n\nShort page.\n")
    check("md replace_page must keep draw.io diagrams and includes", ok, detail)

    legacy = md_page('Intro.\n\n<iframe src="https://old.example.org/v"></iframe>\n<script>track()</script>\n\nEnd.\n')
    plan = await md_plan(legacy, [sr("End.", "The end.")])
    check("md editing elsewhere keeps HTML that was already on the page",
          plan.markdown == legacy["markdown"].replace("End.", "The end."))

    crlf = md_page("* a\r\n* b\r\n\r\n1) c\r\n")
    plan = await md_plan(crlf, [sr("* b", "* bee"), ins(2, "* sea")])
    check("md \\r\\n line ends are kept", plan.markdown == "* a\r\n* bee\r\n* sea\r\n\r\n1) c\r\n",
          repr(plan.markdown))
    empty = md_page("")
    plan = await md_plan(empty, [ins(0, "First line.")])
    check("md insert into an empty page", plan.markdown == "First line.\n", repr(plan.markdown))


asyncio.run(main())
