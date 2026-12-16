"""Offline checks of the edit planner (no BookStack needed).

    python tests/writes_test.py"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb_mcp import mdsource, pagetext, writes  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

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


async def visible(page_id):
    return page_id not in (99,)


SRC = ["https://*.youtube.com", "https://*.vimeo.com"]
ORIGIN = "https://wiki.example.com"


def images(page, gallery=()):
    _, res = page_blocks(page, list(gallery))
    return writes.Images(list(gallery), res, nolookup, {"up1"}, page["raw_html"], SRC, ORIGIN, page["id"], visible)


def sr(old, new):
    return writes.Op("str_replace", old=old, new=new)


def ins(line, content):
    return writes.Op("insert", line=line, content=content)


async def plan(page, *ops, gallery=()):
    blocks, _ = page_blocks(page, list(gallery))
    return await writes.plan_edit(page, blocks, list(ops), images(page, gallery))


async def replace(page, content, gallery=()):
    blocks, _ = page_blocks(page, list(gallery))
    return await writes.plan_replace(page, blocks, content, images(page, gallery))


async def expect_error(code: str, coro):
    try:
        await coro
    except writes.EditError as e:
        return e.code == code
    return False


def norm(html):
    return "".join(str(c) for c in BeautifulSoup(f"<body>{html}</body>", "lxml").body.children if str(c).strip())


def text_of(page, gallery=()):
    blocks, _ = page_blocks(page, list(gallery))
    return pagetext.joined(pagetext.units_of(blocks))


async def main():
    blocks, _ = page_blocks(PAGE, [])
    text = text_of(PAGE)
    check("page text: blocks joined by a blank line",
          text.startswith("## Intro\n\nAlpha paragraph") and "\n\n{{@5#bkmrk-x}}\n\n- one\n- two\n- three\n\n" in text,
          text)
    idx = pagetext.line_index(pagetext.units_of(blocks))
    check("page text: line index with src and type",
          idx[0] == {"lines": [1, 1], "src": "p1#bkmrk-intro", "type": "heading"}
          and idx[4] == {"lines": [9, 11], "src": "p1#bkmrk-l", "type": "md"}, str(idx))
    check("no block is read-only: Block has no editable flag", not hasattr(blocks[0], "editable"))

    # unsafe content is refused, never silently removed, so the confirmation shows what is saved
    for name, op in (("handler in an html block", sr('class="callout info"', 'class="callout info" onclick="x()"')),
                     ("script in an html block", sr("stays HTML.</p>", "stays HTML.<script>x()</script></p>")),
                     ("javascript: href in an html block",
                      sr("Callout text", '<a href="javascript:x()">Callout</a> text')),
                     ("javascript: link in Markdown", sr("Alpha paragraph", "[Alpha](javascript:alert(1)) paragraph")),
                     ("raw script in Markdown", ins(1, "\n<script>alert(1)</script>")),
                     ("style element in Markdown", ins(1, "\n<style>p{color:red}</style>")),
                     ("form in Markdown", ins(1, '\n<form action="/x"><input name="a"></form>')),
                     ("srcdoc", ins(1, '\n<div srcdoc="&lt;script&gt;">x</div>'))):
        check(f"refused, not stripped: {name}", await expect_error("unsafe_html", plan(PAGE, op)))
    p = await plan(PAGE, sr('<p class="callout info">Callout text stays HTML.</p>',
                            '<p class="callout warning">New text.</p>'))
    check("html block: what the confirmation shows is what is saved",
          '+ <p class="callout warning">New text.</p>' in p.diff
          and '<p class="callout warning" id="bkmrk-c">New text.</p>' in p.html, p.diff + p.html)
    check("html block: off-list iframe inside it is refused", await expect_error("embed_not_allowed", plan(
        PAGE, sr("Callout text stays HTML.", 'Callout <iframe src="https://evil.example.net/x"></iframe>'))))
    check("html block: <object> is refused", await expect_error("embed_not_allowed", plan(
        PAGE, sr("Callout text stays HTML.", 'Callout <object data="/x.swf"></object>'))))
    p = await plan(PAGE, sr('<p class="callout info">Callout text stays HTML.</p>',
                            '<table><tr><td><iframe src="https://www.youtube.com/embed/t"></iframe></td></tr></table>'))
    check("html block: allowed iframe inside a table is kept as shown",
          '<iframe src="https://www.youtube.com/embed/t"></iframe>' in p.html, p.html)
    legacy = {"id": 2, "editor": "wysiwyg", "raw_html": (
        '<p id="bkmrk-old" onclick="legacy()">Old text with a handler.</p><p id="bkmrk-n">Next.</p>')}
    p = await plan(legacy, sr("Next.", "Then."))
    check("what the page already has is left alone when editing elsewhere",
          'onclick="legacy()"' in p.html and "Then." in p.html, p.html)
    check("create_page refuses a script", await expect_error("unsafe_html", writes.plan_create(
        "Hello\n\n<script>x()</script>", images(PAGE))))
    check("replace_page refuses a handler", await expect_error("unsafe_html", replace(
        PAGE, '<p onclick="x()">Hi</p>\n\n<!-- kb:keep p1#bkmrk-inc -->')))

    # text-editor ops on the page text
    p = await plan(PAGE, sr("Alpha", "Gamma"))
    check("str_replace keeps the block anchor", 'id="bkmrk-a">Gamma paragraph' in p.html, p.html)
    check("untouched blocks are byte-identical", p.html.replace('<p id="bkmrk-a">Gamma', '<p id="bkmrk-a">Alpha')
          .replace("\n", "") == PAGE["raw_html"].replace("\n", ""), p.html)
    check("diff shows - and + lines with the line number",
          "… line" in p.diff and "- Alpha paragraph" in p.diff and "+ Gamma paragraph" in p.diff, p.diff)
    check("stats: one block rebuilt", p.stats["blocks_rebuilt"] == 1 and p.stats["anchors_lost"] == 0, str(p.stats))
    p = await plan(PAGE, ins(1, "\nNew ![x](kb://upload/up1)"))
    check("insert with a staged image records the upload", p.uploads == ["up1"] and "kb://upload/up1" in p.html,
          p.html)
    check("insert between blank lines makes a new block; neighbours untouched",
          '<h2 id="bkmrk-intro">Intro</h2>' in p.html and p.stats["blocks_rebuilt"] == 0
          and p.stats["blocks_added"] == 1, p.html + str(p.stats))
    p = await plan(PAGE, sr('more words.\n\n<p class="callout info">Callout', 'more words, see below.\n\n<p class="callout info">Note'))
    check("str_replace may cross blocks (Markdown into HTML)",
          p.stats["blocks_rebuilt"] == 2 and "see below.</p>" in p.html and ">Note text stays HTML.</p>" in p.html
          and 'id="bkmrk-a"' in p.html and 'id="bkmrk-c"' in p.html, str(p.stats) + p.html)
    check("str_replace across blocks rebuilds only those blocks", '<ul id="bkmrk-l"><li>one</li><li>two</li><li>three</li></ul>'
          in p.html and '<p id="bkmrk-b">Beta' in p.html, p.html)
    p = await plan(PAGE, sr("some more words.\n\n", "some more words. "))
    check("joining two blocks across the blank line is allowed (the text decides)",
          "words. <p" in p.diff or "+ Alpha" in p.diff, p.diff)
    p = await plan(PAGE, sr("- two\n- three\n\nBeta paragraph", "- two\n\nBeta paragraph, merged with the list"))
    check("one str_replace changes a list and the next paragraph",
          "<li>three</li>" not in p.html and "merged with the list" in p.html
          and 'id="bkmrk-l"' in p.html and 'id="bkmrk-b"' in p.html, p.html)
    p = await plan(PAGE, sr("{{@5#bkmrk-x}}\n\n", ""))
    check("an include can be deleted; the diff header lists it",
          "{{@5" not in p.html and p.diff.startswith("Removes: page include {{@5#bkmrk-x}}"), p.diff)
    check("deleting a block leaves its neighbours byte for byte",
          '<ul id="bkmrk-l"><li>one</li><li>two</li><li>three</li></ul>' in p.html, p.html)
    p = await plan(PAGE, sr("{{@5#bkmrk-x}}\n\n", ""), ins(0, "{{@5#bkmrk-x}}\n"))
    check("an include can be moved", p.html.index("{{@5#bkmrk-x}}") < p.html.index("Intro")
          and "Removes" not in p.diff, p.html + p.diff)
    p = await plan(PAGE, sr("{{@5#bkmrk-x}}", "{{@6}}"))
    check("an include can point at another visible page", "{{@6}}" in p.html, p.html)
    check("include of a page you cannot see is refused", await expect_error("include_not_visible", plan(
        PAGE, sr("{{@5#bkmrk-x}}", "{{@99}}"))))
    check("a page cannot include itself", await expect_error("include_not_visible", plan(
        PAGE, ins(0, "{{@1}}\n"))))
    p = await plan(PAGE, sr("@5#bkmrk-x", "@5#bkmrk-y"))
    check("an include's anchor can be edited in place", "{{@5#bkmrk-y}}" in p.html, p.html)
    check("two ops in order: second sees the first", (await plan(PAGE, sr("Alpha", "Gamma"),
                                                                    sr("Gamma paragraph", "Delta paragraph"))).html
          .count("Delta paragraph") == 1)
    check("unknown image ref refused", await expect_error("unknown_image", plan(PAGE, ins(1, "\n![x](kb://upload/nope)"))))
    check("no_match", await expect_error("no_match", plan(PAGE, sr("Nope", "x"))))
    check("multiple_matches", await expect_error("multiple_matches", plan(PAGE, sr("paragraph", "x"))))
    check("line numbers copied into old do not match", await expect_error("no_match", plan(PAGE, sr("   3\tAlpha", "x"))))
    check("insert past the end", await expect_error("bad_op", plan(PAGE, ins(99, "x"))))
    check("unknown op", await expect_error("bad_op", plan(PAGE, writes.Op("delete"))))
    check("unbalanced HTML is refused", await expect_error("unbalanced_html", plan(
        PAGE, sr("Callout text stays HTML.</p>", "Callout text stays HTML."))))
    p = await plan(PAGE, sr("Alpha paragraph with enough words to count as real text on the page, and then some more words.\n\n", ""),
                   sr("Beta paragraph, long enough to read like a real paragraph on a real page.", "Short."),
                   sr("- one\n- two\n- three\n\n", ""))
    check("deleting most of the page is allowed (shown in the diff)",
          "Alpha" not in p.html and "Beta" not in p.html and "- Alpha" in p.diff, p.diff)

    # enhanced Markdown keeps formatting that plain Markdown loses
    fmt = {"id": 6, "editor": "wysiwyg", "raw_html": (
        '<h2 id="bkmrk-h">Reset the <a href="https://kb.example.com/plc" target="_blank" rel="noopener">PLC</a> '
        '<span style="color: rgb(224, 62, 45);">now</span></h2>\n'
        '<p id="bkmrk-p">See <a href="https://kb.example.com/a" target="_blank" rel="noopener">the guide</a> and '
        '<u>underlined</u>, <mark>marked</mark>, H<sub>2</sub>O, x<sup>2</sup>.</p>\n'
        '<p id="bkmrk-q">Tail.</p>\n')}
    t = text_of(fmt)
    check("heading with link and colour reads as Markdown",
          t.startswith('## Reset the [PLC](https://kb.example.com/plc){target="_blank" rel="noopener"} '
                       '<span style="color: rgb(224, 62, 45);">now</span>'), t)
    p = await plan(fmt, sr("Reset the", "Restart the"))
    check("editing a heading keeps its link target and colour",
          'target="_blank"' in p.html.split("</h2>")[0] and 'color: rgb(224, 62, 45)' in p.html.split("</h2>")[0]
          and 'id="bkmrk-h"' in p.html, p.html)
    p = await plan(fmt, sr("See ", "Read "))
    para = p.html.split("</h2>")[1]
    check("editing a paragraph keeps target=_blank and inline tags",
          'target="_blank"' in para and "<u>underlined</u>" in para and "<mark>marked</mark>" in para
          and "<sub>2</sub>" in para and "<sup>2</sup>" in para, para)

    # atomic content: diagrams, objects, embeds
    atoms = {"id": 3, "editor": "wysiwyg", "raw_html": (
        '<p id="bkmrk-t">Training video for the new line, with some words so the page has text in it.</p>\n'
        '<p id="bkmrk-v"><iframe src="https://www.youtube.com/embed/old" width="560" height="315" '
        'onload="x()" allowfullscreen></iframe></p>\n'
        '<p id="bkmrk-m">Watch <iframe src="https://www.youtube.com/embed/inl"></iframe> before the shift.</p>\n'
        '<div drawio-diagram="7" id="bkmrk-d"><img src="https://wiki.example.com/uploads/images/drawio/d7.png" '
        'alt="Network"></div>\n'
        '<p id="bkmrk-o"><object data="https://example.com/x.swf"></object></p>\n'
        '<p id="bkmrk-e">End.</p>\n')}
    ab, _ = page_blocks(atoms, [])
    t = text_of(atoms)
    check("types: media, html, drawio, media", [b.type for b in ab] == ["md", "media", "html", "drawio", "media", "md"],
          str([b.type for b in ab]))
    check("lone iframe shows its cleaned HTML",
          '<iframe allowfullscreen="" height="315" src="https://www.youtube.com/embed/old" width="560"></iframe>' in t, t)
    check("text around an inline video is visible",
          "Watch <iframe" in t and "before the shift." in t, t)
    check("diagram and object are tokens",
          "![draw.io: Network](kb://drawio/7)" in t and "![embedded object](kb://obj/1)" in t, t)
    p = await plan(atoms, sr("before the shift", "before each shift"))
    check("editing text next to an inline video keeps the video as stored",
          '<iframe src="https://www.youtube.com/embed/inl"></iframe> before each shift' in p.html, p.html)
    p = await plan(atoms, sr("embed/old", "embed/new"))
    check("lone iframe edit: new address, wrapper and anchor kept",
          '<p id="bkmrk-v"><iframe allowfullscreen="" height="315" src="https://www.youtube.com/embed/new"' in p.html,
          p.html)
    p = await plan(atoms, sr("End.", "End.\n\n![draw.io: Network](kb://drawio/7)"),
                   sr("![draw.io: Network](kb://drawio/7)\n\n![embedded object](kb://obj/1)", "![embedded object](kb://obj/1)"))
    check("a diagram can be moved; it goes back exactly as stored",
          p.html.count('drawio-diagram="7"') == 1 and p.html.index("drawio-diagram") > p.html.index("End.")
          and "Removes" not in p.diff, p.html + p.diff)
    p = await plan(atoms, sr("![draw.io: Network](kb://drawio/7)\n\n", ""))
    check("a diagram can be deleted; the header lists it",
          "drawio" not in p.html and "draw.io diagram 'Network'" in p.diff.split("\n")[0], p.diff)
    check("a diagram cannot be copied", await expect_error("drawio_not_allowed", plan(
        atoms, ins(1, "\n![draw.io: Network](kb://drawio/7)"))))
    check("a made-up diagram is refused", await expect_error("unknown_token", plan(
        atoms, ins(1, "\n![draw.io: X](kb://drawio/9)"))))
    check("a made-up object is refused", await expect_error("unknown_token", plan(
        atoms, ins(1, "\n![embedded object](kb://obj/5)"))))
    check("an object cannot be copied", await expect_error("embed_not_allowed", plan(
        atoms, ins(1, "\n![embedded object](kb://obj/1)"))))
    p = await plan(atoms, sr("![embedded object](kb://obj/1)\n\n", ""))
    check("an object can be deleted", "<object" not in p.html and "embedded object kb://obj/1" in p.diff, p.diff)
    check("an <object> cannot be added", await expect_error("embed_not_allowed", plan(
        atoms, ins(1, '\n<object data="https://www.youtube.com/a"></object>'))))
    check("cutting into a diagram token is refused", await expect_error("cuts_token", plan(
        atoms, sr("Network](kb://", "Net](kb://"))))
    for name, html in (("event handler", '<iframe src="https://player.vimeo.com/video/9" onload="steal()"></iframe>'),
                       ("srcdoc", '<iframe src="https://player.vimeo.com/video/9" srcdoc="<b>"></iframe>')):
        check(f"new iframe refused, not stripped: {name}", await expect_error("unsafe_html", plan(atoms, ins(1, "\n" + html))))
    for name, html in (("host not on the list", '<iframe src="https://evil.example.net/x"></iframe>'),
                       ("bare host when only *.youtube.com is allowed", '<iframe src="https://youtube.com/x"></iframe>'),
                       ("lookalike host", '<iframe src="https://www.youtube.com.evil.net/x"></iframe>'),
                       ("plain http", '<iframe src="http://www.youtube.com/embed/x"></iframe>'),
                       ("scheme-relative other host", '<iframe src="//evil.example.net/x"></iframe>'),
                       ("video source elsewhere", '<video><source src="https://evil.example.net/v.mp4"></video>'),
                       ("poster elsewhere", '<video src="/attachments/8" poster="https://evil.example.net/p.png"></video>')):
        check(f"new embed refused: {name}", await expect_error("embed_not_allowed", plan(atoms, ins(1, "\n" + html))))
    check("new embed refused: javascript: address", await expect_error("unsafe_html", plan(
        atoms, ins(1, '\n<iframe src="javascript:alert(1)"></iframe>'))))
    p = await plan(atoms, ins(1, '\nWatch this first:\n\n<iframe src="https://www.youtube.com/embed/new1" width="560" '
                                 'style="x"></iframe>\n\nThen read on.'))
    check("insert an iframe between text: allowed host kept and cleaned, text around it kept",
          '<p>Watch this first:</p>' in p.html and '<iframe src="https://www.youtube.com/embed/new1" width="560"></iframe>'
          in p.html and '<p>Then read on.</p>' in p.html and "style" not in p.html.split("Then")[0].split("first")[1],
          p.html)
    p = await plan(atoms, ins(1, '\nSee <iframe src="https://www.youtube.com/embed/a"></iframe> here.'))
    check("an iframe inside a sentence is fine now", 'See <iframe src="https://www.youtube.com/embed/a"></iframe> here.'
          in p.html, p.html)
    p = await plan(atoms, ins(1, '\n<video controls>\n  <source src="/attachments/9" type="video/mp4">\n</video>'))
    check("insert a multi-line video from BookStack itself", 'src="/attachments/9"' in p.html, p.html)
    p = await plan(atoms, ins(1, "\n```html\n<iframe src=\"https://evil.example.net\"></iframe>\n```"))
    check("an iframe inside a code block is just code",
          '<iframe src="https://evil' not in p.html and '&lt;iframe src="https://evil' in p.html, p.html)
    p = await plan(atoms, sr('<iframe allowfullscreen="" height="315" src="https://www.youtube.com/embed/old" '
                             'width="560"></iframe>\n\n', ""))
    gal = [{"id": 4, "name": "a.png", "url": f"{ORIGIN}/uploads/images/gallery/a.png",
            "path": "/uploads/images/gallery/a.png"}]
    imgpage = {"id": 9, "editor": "wysiwyg", "raw_html": (
        f'<p id="bkmrk-x">Text.</p><p id="bkmrk-i"><img src="{ORIGIN}/uploads/images/gallery/a.png" alt="A"></p>')}
    p3 = await plan(imgpage, sr("\n\n![A](kb://img/4)", ""), gallery=gal)
    check("a removed image is listed", p3.diff.startswith("Removes: image kb://img/4") and "<img" not in p3.html,
          p3.diff[:200])
    check("a lone iframe can be deleted; the header lists it", "embed/old" not in p.html
          and p.diff.startswith("Removes: <iframe"), p.diff)
    html, _ = await writes.plan_create('# New\n\n<iframe src="https://www.youtube.com/embed/c"></iframe>\n', images(PAGE))
    check("create_page takes an embed too", 'src="https://www.youtube.com/embed/c"' in html, html)
    html, _ = await writes.plan_create('[guide](https://x.example.com){target="_blank" rel="noopener"}', images(PAGE))
    check("create_page takes link attributes", 'target="_blank"' in html, html)
    check("source list '*' allows any https host", writes.source_allowed("https://any.example.org/v", ["*"]))

    # replace_page: line diff, kept blocks, removed tokens
    p = await replace(PAGE, text)
    check("replace_page with the text as read changes nothing",
          p.html == PAGE["raw_html"] and p.diff == "(no change to the content)", p.html + p.diff)
    p = await replace(PAGE, text.replace("Beta paragraph", "Beta section"))
    check("replace_page rebuilds only changed blocks",
          p.stats["blocks_rebuilt"] == 1 and '<p id="bkmrk-b">Beta section' in p.html, str(p.stats) + p.html)
    p = await replace(PAGE, "## Intro\n\n<!-- kb:keep p1#bkmrk-c -->\n\nNew closing words.")
    check("replace_page lists what it removes",
          p.diff.startswith("Removes: page include {{@5#bkmrk-x}}"), p.diff)
    check("replace_page kb:keep stands for the block as it is",
          '<p class="callout info" id="bkmrk-c">Callout text stays HTML.</p>' in p.html, p.html)
    check("replace_page counts anchors lost", p.stats["anchors_lost"] >= 2, str(p.stats))
    check("replace_page unknown keep", await expect_error("block_not_found", replace(PAGE, "<!-- kb:keep p1#nope -->")))
    p = await replace(atoms, t.replace("End.", "The end."))
    check("replace_page keeps diagrams, objects and embeds untouched",
          norm(p.html.replace("The end.", "End.")) == norm(atoms["raw_html"]) and p.stats["blocks_rebuilt"] == 1,
          p.html)
    check("replace_page cannot invent a diagram", await expect_error("unknown_token", replace(
        atoms, t + "\n\n![draw.io: X](kb://drawio/9)")))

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
    imgs = writes.Images(GALLERY, res, lookup, {"up1"}, page["raw_html"], SRC, ORIGIN, page["id"], visible)
    src = mdsource.view(page["markdown"], GALLERY)
    if replace is not None:
        return await mdsource.plan_replace(page, src, replace, imgs)
    return await mdsource.plan_edit(page, src, ops, imgs)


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
            ("bad_op", "delete op on a Markdown page", [writes.Op("delete")]),
            ("bad_op", "insert without line", [writes.Op("insert", content="x")]),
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
            ("cuts_token", "cutting into a draw.io diagram", [sr('<div drawio-diagram="7">', '<div>')]),
            ("include_not_visible", "include of a page you cannot see", [sr("{{@5#bkmrk-x}}", "{{@99}}")]),
            ("drawio_not_allowed", "copying a draw.io diagram",
             [ins(30, f'\n<div drawio-diagram="7"><img src="{WIKI}/drawio/2026-12/drawing-7.png"></div>')])):
        ok, detail = await md_error(code, page, ops)
        check(f"md refused: {name}", ok, detail)
    ok, detail = await md_error("bad_op", page, replace="<!-- kb:keep b1 -->\nText")
    check("md replace_page refuses kb:keep lines", ok, detail)
    plan = await md_plan(page, replace="## Setup\n\nShort page.\n")
    check("md replace_page lists the diagram and include it removes",
          plan.diff.startswith("Removes: ") and "draw.io diagram" in plan.diff.split("\n")[0]
          and "{{@5#bkmrk-x}}" in plan.diff.split("\n")[0], plan.diff)
    plan = await md_plan(page, replace=MD_SRC)
    check("md replace with the stored addresses instead of kb:// refs removes nothing",
          plan.markdown == MD_SRC and "Removes" not in plan.diff, plan.diff[:200])
    plan = await md_plan(page, [sr(f"[![shot.png](kb://img/31)]({WIKI}/gallery/2026-12/shot.png)\n\n", "")])
    check("md removed image is listed", plan.diff.startswith("Removes: image ") and "shot.png" in plan.diff.split("\n")[0],
          plan.diff[:200])
    plan = await md_plan(page, [sr("{{@5#bkmrk-x}}\n\n", "")])
    check("md page include can be removed", "{{@5" not in plan.markdown and plan.diff.startswith("Removes:"), plan.diff)
    plan = await md_plan(page, [sr("{{@5#bkmrk-x}}", "{{@6}}")])
    check("md page include can point at another visible page", "{{@6}}" in plan.markdown)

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
