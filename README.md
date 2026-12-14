# BookStack knowledge base MCP server

An MCP server that turns a BookStack wiki into a knowledge base any AI agent can use:

- **Read:** hybrid search, page reading, images, and a citation check for the answers agents write.
- **Edit in conversation:** edit tools show the person a diff and ask for confirmation inside the same tool call; nothing is written unless they agree. Every change is logged and can be undone.

## What's inside

```
kb_mcp/
  config.py       environment variables and keys.json (MCP key -> BookStack account)
  bookstack.py    BookStack REST API client
  blocks.py       page -> typed, anchored blocks (heading/md/html/image/drawio/include/media)
  chunking.py     blocks -> retrieval chunks, keeping every block's anchor
  embeddings.py   embeddings: any OpenAI-compatible API; "hash" is for offline tests only
  db.py           Postgres full-text search + pgvector, merged with RRF (k=60)
  sync.py         incremental sync from BookStack webhooks + periodic full reconcile
  citations.py    the <cite src q> protocol: parsing and quote verification
  server.py       MCP server (Streamable HTTP at /mcp), /webhook, /healthz, read tools
  writes.py       edit planning for block pages: block edits / whole-page rewrite / new page, safety rules, the diff shown to people
  mdsource.py     Markdown-editor pages: the source with line numbers, text edits, the same safety rules, a line diff
  edits.py        edit tools: confirmation, revision check, write, change log, undo, page history
docker-compose.yml          production: kb-db + kb-mcp
docker-compose.testbed.yml  local testing: BookStack + MariaDB
testbed/seed.py             fills the test BookStack with sample content, accounts, a restricted book and a webhook
tests/e2e_test.py           end-to-end tests of the read tools (38 checks)
tests/edit_test.py          end-to-end tests of the edit tools (51 checks; creates its own pages and removes them)
tests/writes_test.py        offline tests of the edit planner (110 checks; no BookStack needed)
tests/scenarios_test.py     use cases for every write tool (131 checks; creates its own pages and removes them)
```

## MCP tools

| Tool | Arguments | Returns |
|---|---|---|
| kb_search | query, top_k=8, book_id?, mode=hybrid\|keyword\|native | matching blocks, each with a `src`; as text, `<source src=…>` |
| kb_browse | book_id? / chapter_id? | shelves, books, chapters and page tree |
| read_page | page_id or url, view_range? | page metadata + images, and for block pages blocks[{id, src, type, editable, content}]; for Markdown-editor pages the Markdown source with line numbers, total_lines and sections (heading line + `src`) |
| view_image | image_ref (kb://img/N), max_size=1568 | the image (for multimodal models) |
| kb_cite | answer (with `<cite>` tags) | the calling model writes the answer from kb_search/read_page results, then sends it here: text with [n] markers, citations (page link#block anchor, revision, quote), rejected |

The prompt `citation_protocol` gives any model the citation rules.

Edit tools:

| Tool | Arguments | What it does |
|---|---|---|
| edit_page | page_id, base_revision, ops[] | Block pages: replace / insert (after\|before) / delete / str_replace (a text that occurs exactly once in the block). md and heading blocks take Markdown; html blocks take HTML; media blocks take one `<iframe>`, `<video>` or `<audio>` element whose address is on the allowed list (see below); insert can add a new one the same way. draw.io and page-include blocks are read-only. Markdown-editor pages: str_replace (old text exactly once in the source; new `""` removes it) and insert with `line` (after that source line, 0 = top), applied in order |
| replace_page | page_id, base_revision, content | Block pages: rewrite the whole page in Markdown; unchanged blocks are kept with a `<!-- kb:keep bN -->` line; read-only blocks must be kept this way; a media block that is left out is deleted. Markdown-editor pages: content is the full new source |
| create_page | book_id or chapter_id, name, markdown, tags? | Create a page (a created page can't be undone with undo_change; delete it in BookStack) |
| upload_image | image (base64), mime_type, name, alt | Stage an image and get a `kb://upload/…` reference to use in content; it is uploaded to BookStack only when the person accepts the edit that uses it |
| undo_change | change_id | Undo one of your own saved changes; if the page changed since, returns undo_conflict with a link to the revision history |
| kb_page_history | page_id, limit=10 | AI changes to this page (who, which tool, status) and the current revision |

How an edit runs (the same for edit_page, replace_page and create_page):
1. Check: revision number, blocks exist, read-only blocks, format, and images. Any problem is returned as an error without asking the person.
2. Ask (MCP elicitation): one line naming the page, then only what changes: a per-block "- before / + after" diff on block pages, a source line diff on Markdown-editor pages (for a new page, its location and content).
3. After the person agrees, reload the page; if the revision changed, return revision_conflict and write nothing.
4. Write to BookStack with the revision summary `[AI] edit · employee` (`[AI] create · employee` for a new page, `[AI] Undo #N · employee` for an undo) and the `ai-edited` tag.
5. Re-index the page at once, record the change (the `changes` table in kb-db plus one JSON line on stdout), and return change_id, the new revision and the link.

Declined, confirmation closed, or no answer within `KB_CONFIRM_MINUTES` (default 30): returns status=declined, the page is unchanged, and it is not an error.

How the confirmation is shown:
- Clients that support elicitation (Claude Code and others): the server asks. The older protocol (2025-11-25 and earlier) uses an elicitation/create request; the 2026-07-28 protocol uses an InputRequiredResult round trip. Both are tested. The timeout applies only on the older protocol; on the newer one the client decides how long to wait.
- Clients without elicitation: confirmation_unavailable, nothing written. If the client asks the user before every tool call itself (for example LibreChat's toolApproval), set `"client_approval": true` on its key in keys.json and the server writes without asking again.
- Employee identity: the `X-KB-User` request header (in LibreChat, `{{LIBRECHAT_USER_EMAIL}}`), otherwise the key's name. It is used only for the change log and for "you can only undo your own changes", never for permissions.

Error codes: revision_conflict, block_not_found, bad_op, format_mismatch, readonly_block, embed_not_allowed, unsafe_html, no_match, multiple_matches, unknown_image, confirmation_unavailable, not_permitted (the BookStack account can't edit), undo_conflict, change_not_found, cannot_undo_create, bookstack_busy (BookStack API rate limit).

Unsafe content: the same check runs on block pages, Markdown pages and new pages. Anything new that could run code (a `<script>`, `<style>` or form, an `on…` handler, `srcdoc`, a `javascript:` link) returns unsafe_html, and an embed off the allowed list or a new `<object>`/`<embed>` returns embed_not_allowed, before the person is asked. Nothing is silently removed, so what the confirmation shows is what gets saved. HTML that was already on the page is left alone. The revision is checked before the ops are applied, both before asking and again after the person agrees, so a page changed in the meantime always returns revision_conflict.

Markdown-editor pages: BookStack stores these as Markdown source, so they are read and edited as source text rather than blocks. read_page shows each line with its number (the number and a tab are not part of the text), and image addresses as `kb://img/N` / `kb://ext/N`, which are turned back into the exact original address on write. Lines an edit does not touch are written back byte for byte, so list markers, wrapping and raw HTML stay as the author wrote them. Before asking, the old and new source are rendered and compared: anything new that block edits would not allow (a `<script>`, `<style>` or form, an `on…` handler, `srcdoc`, a `javascript:` link, an embed off the allowed list, `<object>`/`<embed>`, an image from outside BookStack) is refused, and draw.io diagrams and `{{@…}}` includes must stay exactly as they were. HTML that was already on the page is left alone.

Media blocks (video and iframe embeds): read_page shows each `<iframe>`, `<video>` or `<audio>` as its cleaned HTML, and edit_page can change or delete it. To add one, put the element alone on its own line in an edit_page insert, in replace_page content or in create_page Markdown; it becomes a media block. The new element's `src` (and any `<source>` or `poster` address) must be on `ALLOWED_IFRAME_SOURCES` or on BookStack itself; the default is BookStack's own default (`https://*.draw.io https://*.youtube.com https://*.youtube-nocookie.com https://*.vimeo.com`), and `*.example.com` covers subdomains only, as in BookStack. Anything else returns embed_not_allowed before the person is asked. An event handler, `srcdoc` or `javascript:` address on the element is refused (unsafe_html); other attributes the player doesn't need, such as styles, are left out, and the confirmation shows the element as it will be saved. `<embed>` and `<object>` blocks stay read-only.

Permissions: every MCP key is bound to one BookStack account's API token. Search is filtered to the pages that account can see (listed with its own token and cached for 60 seconds); reading pages, viewing images and verifying citations all call BookStack with its token.

## Run it locally (test environment)

Needs Docker and Python 3.11+ (for the seed script and the tests).

```bash
cp .env.example .env          # for testing, fill in the three BOOKSTACK_* values, KB_DB_PASSWORD and WEBHOOK_SECRET
                              # APP_KEY: echo "base64:$(head -c32 /dev/urandom | base64)"
                              # the testbed WEBHOOK_SECRET must match testbed/seed.py (dev-webhook-secret)
                              # EMBEDDING_PROVIDER=hash, EMBEDDING_DIM=384
docker compose -f docker-compose.yml -f docker-compose.testbed.yml up -d bookstack-db bookstack kb-db
# wait until http://localhost:6875 opens (admin@admin.com / password), then create an admin API token:
#   in BookStack: avatar > My Account > Access & Security > API Tokens,
#   and save it to config/.seed-admin-token.json: {"token_id": "...", "token_secret": "..."}
pip install -r requirements.txt
python testbed/seed.py        # sample content, a Contractor account, a restricted book, tokens, webhook; writes config/keys.json
docker compose -f docker-compose.yml -f docker-compose.testbed.yml up -d --build
python tests/e2e_test.py --webhook
```

## Connect to your BookStack

1. Create a `kb-indexer` account in BookStack whose role has only "view" permission and API access, and can see every book that should be searchable. Create its API token.
2. Give every agent (or every user) its own BookStack account and token; permissions follow that account. `python -m kb_mcp new-key` generates an MCP key; put the key's sha256 and the token into `config/keys.json` (format in `keys.example.json`). For the edit tools, the account needs "edit" and "upload images" on the books it may change, but not "delete". For clients like LibreChat that ask the user themselves, add `"client_approval": true` to the key.
   BookStack allows 180 API calls per account per minute by default (`API_REQUESTS_PER_MIN`, one site-wide setting). When many people share one AI account this runs out and the tools return bookstack_busy; raise it to fit the number of users before going live.
3. In `.env`, set `BOOKSTACK_URL`, `BOOKSTACK_PUBLIC_URL`, and the embedding model (putting LiteLLM in front lets any vendor's models use the same OpenAI-compatible API). If BookStack sets `ALLOWED_IFRAME_SOURCES`, set the same value here.
4. In BookStack Settings > Webhooks, add a webhook for All events pointing at `http://<kb-mcp internal address>:8080/webhook?secret=<WEBHOOK_SECRET>`.
5. `docker compose up -d --build`, then `docker compose exec kb-mcp python -m kb_mcp reindex` to build the first index.
6. Put Nginx (or another reverse proxy) in front for HTTPS, with `proxy_buffering off` so streamed responses aren't held back.

Use `docker-compose.yml` alone in production, without the testbed file.

## Connecting an agent

Streamable HTTP at `https://<your-host>/mcp` with the header `Authorization: Bearer <MCP key>`.

```bash
claude mcp add --transport http bookstack-kb https://kb.example.internal/mcp \
  --header "Authorization: Bearer kb_xxx"
```

To try editing in Claude Code, connect and say "change the maximum shelve time on page 9 to 4 hours". The AI calls read_page, then edit_page; Claude Code shows the confirmation with the before and after, and only writes if you accept. "Undo that change" calls undo_change. To record who asked, add `--header "X-KB-User: your-email"`.

Other clients (Cursor, the OpenAI Agents SDK, LangChain's MCP adapters, your own code) use the same URL and headers; plain JSON-RPC over HTTP works too.

## Test results (2026-12-04, full local Docker Compose stack)

```bash
python tests/e2e_test.py --webhook                 # 38 passed
python tests/edit_test.py                          # 51 passed
python tests/writes_test.py                        # 110 passed
python tests/scenarios_test.py                     # 131 passed
```

Use cases (scenarios_test.py, 131 checks), tool by tool:
- edit_page: insert before and after a block (two inserts after the same block stay in order); split one paragraph into two (the first keeps the anchor); rename a heading; change a list, one sentence and delete a paragraph in one call (one confirmation, one new revision); replace a callout with new HTML (a script and onclick are refused without asking; clean HTML is saved with its class, exactly as the confirmation showed); edit text inside a merged-cell table (colspan kept); reuse the page's own outside image `kb://ext/1` and a gallery image `kb://img/N`; insert a staged image into an existing page (uploaded to that page's gallery); unknown ext/img references and inline base64 images refused; existing tags kept and ai-edited added once; a colleague edits the page while the confirmation is open, so accepting returns revision_conflict and the colleague's text stays, also when the colleague changed the very text being replaced; closing the confirmation counts as declined; six deletes in one call are saved together; two ops on one block, blank content, missing content, empty old text, no ops, a malformed block id and an unknown page are all refused without asking; the revision summary reads `[AI] edit · employee`.
- media blocks: iframes show as editable media blocks with their embed HTML; change a YouTube video by str_replace (anchor kept, BookStack keeps the iframe, the box shows the old and new embed); replace a Vimeo embed (one with an event handler is refused); a host not on the list and plain text are refused without asking; insert a new YouTube embed between paragraphs (reads back as an editable media block; a host not on the list or an embed inside a sentence is refused without asking); delete a video and undo the delete; undo of an older media edit after later edits returns undo_conflict.
- replace_page: restructure a page (details moved first; callout, merged table, outside image and paragraph anchors kept; a new photo added); an unknown keep marker or the same block kept twice is refused; keeping every block says the content didn't change; declining writes nothing and doesn't upload the staged image; a very long change is shortened in the confirmation with a note while the page is written in full; on a Markdown page the new source is stored as sent.
- Markdown-editor pages, on a page mixing `*` and `1)` lists, a hard-wrapped paragraph, a callout `<p class="callout">`, `<details>`, a draw.io div, a `{{@…}}` include, an iframe and a table: read_page returns the source with numbered lines, sections with citation handles, and view_range by line; str_replace changes only that text and every other byte of the stored source stays the same; insert at a line plus a str_replace in one call; the confirmation shows a source line diff; BookStack still renders the callout, details, table and embed; a staged image is uploaded and its real address written into the source, and reads back as `kb://img/N`; an iframe off the allowed list, a script, an event handler, removing the draw.io diagram, changing the include, an outside image, text found twice or not at all, a block id and a line past the end are all refused without asking; a stale revision and a declined edit write nothing; replace_page stores the new source as sent and refuses dropping the include; undo restores the source byte for byte; `\r\n` line ends are kept.
- create_page: create in a chapter (right book and chapter; the confirmation shows "book > chapter"); reuse a gallery image; the new page is searchable at once and its history shows create_page and its revision summary reads `[AI] create · employee`; declining creates nothing; both book and chapter, neither, a missing book, empty content and an outside image are refused; an account without create permission is refused.
- upload_image: PNG, JPEG, GIF, WebP and a data: URL prefix accepted; a type that doesn't match the data, non-image data, over 5 MB and SVG refused; a photo close to 5 MB uploads and goes into the page; another person's staged image can't be used; a declined edit doesn't upload its image, and the same reference works on the next try.
- undo_change: undo an edit that added a photo and removed a paragraph, and undo a whole-page rewrite; the content is restored exactly, tags are kept, and the removed paragraph is searchable again; a client_approval key can undo its own change; undo after the page was deleted in BookStack returns page_not_found; a failed write can't be undone.
- kb_page_history: limit, newest first, undo revision on undone rows, revision history link, limit 0 refused, a page with no AI changes, an unknown page.

Edit tools (edit_test.py): save after accepting (the confirmation is the page title plus the diff; revision +1, anchors unchanged, new content searchable at once); decline (page unchanged); stale revision, text not found, text found more than once, outside image, unknown block, read-only block and Markdown sent to an html block are all refused before asking; whole-page rewrite keeps blocks and anchors; undo, undo twice, undo conflict after a later edit, nobody can undo someone else's change, created pages can't be undone; clients without confirmation support are refused and client_approval keys write directly; an account without edit permission gets not_permitted and the change is logged as failed; confirm and decline on the 2026-07-28 protocol; Markdown pages are read as source, a str_replace changes only that text, and undo restores the exact original; the BookStack revision summary reads `[AI] edit · employee`; every write logs one JSON line. The timeout was also tested separately: with KB_CONFIRM_MINUTES at 0.05, declined (timeout) came back after 3 seconds and the page was unchanged.

Read tools (e2e_test.py, 38 checks):
- No key or a wrong key returns 401; the tool and prompt lists are correct.
- Hybrid search: a backup question ranks the backup page first, with both keyword and vector hits; filtering by book; BookStack's native tag search.
- Permissions: a Contractor account can't search, read or cite pages in a restricted book; an admin can.
- read_page: headings, Markdown, callouts (html blocks), Markdown tables, merged-cell tables (html blocks), code blocks, images `kb://img/1`, draw.io (read-only), page includes `{{@…}}` (read-only, not expanded), Markdown-editor pages (read as their source), reading by URL, view_range.
- view_image returns a downscaled PNG; an unknown image returns unknown_image.
- kb_cite: real quotes pass and link to the block anchor; made-up quotes are rejected; when an anchor no longer exists the quote is located again.
- Webhook: an edit in BookStack reaches the index within 0.5 seconds.

## Known limitations

- The `hash` embedder is a character hash for offline tests and has no semantic ability. Use a real embedding model in production.
- The visible-page list is cached per account for 60 seconds. Webhooks for page create, restore and move and for permission changes clear the cache at once; if a webhook is missed, changes show up within 60 seconds. With tens of thousands of pages, store each chunk's visible roles in the index and pre-filter on them instead.
- Markdown-editor pages are checked by rendering the source with markdown-it; BookStack renders with its own Markdown library, so rare syntax may render slightly differently there. BookStack also filters the HTML it renders, as a second line of defence.
- The confirmation timeout is enforced by the server only on the older protocol; on 2026-07-28 the client decides how long to wait.
- Whether an account may edit is only known at the write step after the person agrees (the BookStack API can't check permissions in advance); the tool then returns not_permitted.
- Creating a page with images makes two revisions (create the page, then upload the images and fill in their addresses).
- upload_image keeps staged images in the server's memory for one hour; a multi-replica deployment needs shared storage.
