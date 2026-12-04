# BookStack knowledge base MCP server

An MCP server that turns a BookStack wiki into a knowledge base any AI agent can use:

- **Read:** hybrid search, page reading, images, and answers with verified citations.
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
  llm.py          answer model for kb_answer (any OpenAI-compatible API, optional)
  server.py       MCP server (Streamable HTTP at /mcp), /webhook, /healthz, read tools
  writes.py       edit planning: block edits / whole-page rewrite / new page, safety rules, the diff shown to people
  edits.py        edit tools: confirmation, revision check, write, change log, undo, page history
docker-compose.yml          production: kb-db + kb-mcp
docker-compose.testbed.yml  local testing: BookStack + MariaDB + a mock answer model
testbed/seed.py             fills the test BookStack with sample content, accounts, a restricted book and a webhook
tests/e2e_test.py           end-to-end tests of the read tools (41 checks)
tests/edit_test.py          end-to-end tests of the edit tools (49 checks; creates its own pages and removes them)
tests/writes_test.py        offline tests of the edit planner (13 checks; no BookStack needed)
tests/scenarios_test.py     use cases for every write tool (82 checks; creates its own pages and removes them)
```

## MCP tools

| Tool | Arguments | Returns |
|---|---|---|
| kb_search | query, top_k=8, book_id?, mode=hybrid\|keyword\|native | matching blocks, each with a `src`; as text, `<source src=…>` |
| kb_browse | book_id? / chapter_id? | shelves, books, chapters and page tree |
| read_page | page_id or url, view_range? | page metadata + blocks[{id, src, type, editable, content}] + images |
| view_image | image_ref (kb://img/N), max_size=1568 | the image (for multimodal models) |
| kb_answer | question, top_k=8, book_id? | with an answer model: answer + verified citations + rejected ones; without: context_only (sources + protocol, so the caller writes the answer and sends it to kb_cite) |
| kb_cite | answer (with `<cite>` tags) | text with [n] markers, citations (page link#block anchor, revision, quote), rejected |

The prompt `citation_protocol` gives any model the citation rules.

Edit tools:

| Tool | Arguments | What it does |
|---|---|---|
| edit_page | page_id, base_revision, reason, ops[] | Block edits: replace / insert (after\|before) / delete (at most 5 blocks per call) / str_replace (a text that occurs exactly once in the block). md and heading blocks take Markdown; html blocks take HTML |
| replace_page | page_id, base_revision, reason, content | Rewrite the whole page in Markdown. Unchanged blocks are kept with a `<!-- kb:keep bN -->` line; read-only blocks must be kept this way |
| create_page | book_id or chapter_id, name, markdown, reason, tags? | Create a page (a created page can't be undone with undo_change; delete it in BookStack) |
| upload_image | image (base64), mime_type, name, alt | Stage an image and get a `kb://upload/…` reference to use in content; it is uploaded to BookStack only when the person accepts the edit that uses it |
| undo_change | change_id | Undo one of your own saved changes; if the page changed since, returns undo_conflict with a link to the revision history |
| kb_page_history | page_id, limit=10 | AI changes to this page (who, why, status) and the current revision |

How an edit runs (the same for edit_page, replace_page and create_page):
1. Check: revision number, blocks exist, read-only blocks, format, images, and whether the change would remove more than half of the page text. Any problem is returned as an error without asking the person.
2. Ask (MCP elicitation): page, link, reason, who asked, and a per-block "- before / + after" diff.
3. After the person agrees, reload the page; if the revision changed, return revision_conflict and write nothing.
4. Write to BookStack with the revision summary `[AI] reason · employee` and the `ai-edited` tag.
5. Re-index the page at once, record the change (the `changes` table in kb-db plus one JSON line on stdout), and return change_id, the new revision and the link.

Declined, confirmation closed, or no answer within `KB_CONFIRM_MINUTES` (default 30): returns status=declined, the page is unchanged, and it is not an error.

How the confirmation is shown:
- Clients that support elicitation (Claude Code and others): the server asks. The older protocol (2025-11-25 and earlier) uses an elicitation/create request; the 2026-07-28 protocol uses an InputRequiredResult round trip. Both are tested. The timeout applies only on the older protocol; on the newer one the client decides how long to wait.
- Clients without elicitation: confirmation_unavailable, nothing written. If the client asks the user before every tool call itself (for example LibreChat's toolApproval), set `"client_approval": true` on its key in keys.json and the server writes without asking again.
- Employee identity: the `X-KB-User` request header (in LibreChat, `{{LIBRECHAT_USER_EMAIL}}`), otherwise the key's name. It is used only for the change log and for "you can only undo your own changes", never for permissions.

Error codes: revision_conflict, block_not_found, format_mismatch, readonly_block, no_match, multiple_matches, shrink_guard, unknown_image, confirmation_unavailable, not_permitted (the BookStack account can't edit), undo_conflict, change_not_found, cannot_undo_create, bookstack_busy (BookStack API rate limit).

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
python tests/e2e_test.py --expect-llm --webhook
```

## Connect to your BookStack

1. Create a `kb-indexer` account in BookStack whose role has only "view" permission and API access, and can see every book that should be searchable. Create its API token.
2. Give every agent (or every user) its own BookStack account and token; permissions follow that account. `python -m kb_mcp new-key` generates an MCP key; put the key's sha256 and the token into `config/keys.json` (format in `keys.example.json`). For the edit tools, the account needs "edit" and "upload images" on the books it may change, but not "delete". For clients like LibreChat that ask the user themselves, add `"client_approval": true` to the key.
   BookStack allows 180 API calls per account per minute by default (`API_REQUESTS_PER_MIN`, one site-wide setting). When many people share one AI account this runs out and the tools return bookstack_busy; raise it to fit the number of users before going live.
3. In `.env`, set `BOOKSTACK_URL`, `BOOKSTACK_PUBLIC_URL`, and the embedding and answer models (putting LiteLLM in front lets any vendor's models use the same OpenAI-compatible API).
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
python tests/e2e_test.py --expect-llm --webhook   # 41 passed
python tests/edit_test.py                          # 49 passed
python tests/writes_test.py                        # 13 passed
python tests/scenarios_test.py                     # 82 passed
```

Use cases (scenarios_test.py, 82 checks), tool by tool:
- edit_page: insert before and after a block (two inserts after the same block stay in order); split one paragraph into two (the first keeps the anchor); rename a heading; change a list, one sentence and delete a paragraph in one call (one confirmation, one new revision); replace a callout with new HTML (script and onclick removed, class kept); edit text inside a merged-cell table (colspan kept); reuse the page's own outside image `kb://ext/1` and a gallery image `kb://img/N`; insert a staged image into an existing page (uploaded to that page's gallery); unknown ext/img references and inline base64 images refused; existing tags kept and ai-edited added once; a colleague edits the page while the confirmation is open, so accepting returns revision_conflict and the colleague's text stays; closing the confirmation counts as declined; six deletes, two ops on one block, blank content, missing content, empty old text, no ops, a reason that is too short, a malformed block id and an unknown page are all refused without asking; a long reason is cut to 180 characters in the revision summary.
- replace_page: restructure a page (details moved first; callout, merged table, outside image and paragraph anchors kept; a new photo added); an unknown keep marker or the same block kept twice is refused; keeping every block says the content didn't change; declining writes nothing and doesn't upload the staged image; a very long change is shortened in the confirmation with a note while the page is written in full; a Markdown page stays Markdown.
- create_page: create in a chapter (right book and chapter; the confirmation shows "book > chapter"); reuse a gallery image; the new page is searchable at once and its history shows create_page; declining creates nothing; both book and chapter, neither, a missing book, empty content and an outside image are refused; an account without create permission is refused.
- upload_image: PNG, JPEG, GIF, WebP and a data: URL prefix accepted; a type that doesn't match the data, non-image data, over 5 MB and SVG refused; a photo close to 5 MB uploads and goes into the page; another person's staged image can't be used; a declined edit doesn't upload its image, and the same reference works on the next try.
- undo_change: undo an edit that added a photo and removed a paragraph, and undo a whole-page rewrite; the content is restored exactly, tags are kept, and the removed paragraph is searchable again; a client_approval key can undo its own change; undo after the page was deleted in BookStack returns page_not_found; a failed write can't be undone.
- kb_page_history: limit, newest first, undo revision on undone rows, revision history link, limit 0 refused, a page with no AI changes, an unknown page.

Edit tools (edit_test.py): save after accepting (revision +1, anchors unchanged, new content searchable at once); decline (page unchanged); stale revision, text not found, text found more than once, outside image, unknown block, too many deletes, read-only block and Markdown sent to an html block are all refused before asking; whole-page rewrite keeps blocks and anchors; undo, undo twice, undo conflict after a later edit, nobody can undo someone else's change, created pages can't be undone; clients without confirmation support are refused and client_approval keys write directly; an account without edit permission gets not_permitted and the change is logged as failed; confirm and decline on the 2026-07-28 protocol; Markdown pages stay Markdown and undo restores the exact original; the BookStack revision summary reads `[AI] reason · employee`; every write logs one JSON line. The timeout was also tested separately: with KB_CONFIRM_MINUTES at 0.05, declined (timeout) came back after 3 seconds and the page was unchanged.

Read tools (e2e_test.py, 41 checks):
- No key or a wrong key returns 401; the tool and prompt lists are correct.
- Hybrid search: a backup question ranks the backup page first, with both keyword and vector hits; filtering by book; BookStack's native tag search.
- Permissions: a Contractor account can't search, read or cite pages in a restricted book; an admin can.
- read_page: headings, Markdown, callouts (html blocks), Markdown tables, merged-cell tables (html blocks), code blocks, images `kb://img/1`, draw.io (read-only), page includes `{{@…}}` (read-only, not expanded), Markdown-editor pages, reading by URL, view_range.
- view_image returns a downscaled PNG; an unknown image returns unknown_image.
- kb_cite: real quotes pass and link to the block anchor; made-up quotes are rejected; when an anchor no longer exists the quote is located again.
- kb_answer: returns context_only without a model; with the mock model it keeps real citations and rejects the one the model made up.
- Webhook: an edit in BookStack reaches the index within 0.5 seconds.

## Known limitations

- The `hash` embedder is a character hash for offline tests and has no semantic ability. Use a real embedding model in production. The test environment can't reach external model APIs, so the answer model there is a mock.
- The visible-page list is cached per account for 60 seconds. Webhooks for page create, restore and move and for permission changes clear the cache at once; if a webhook is missed, changes show up within 60 seconds. With tens of thousands of pages, store each chunk's visible roles in the index and pre-filter on them instead.
- Markdown-editor pages: editing one block regenerates the page's Markdown block by block, so untouched blocks may be normalized (for example list markers). Content and rendering are unchanged.
- The confirmation timeout is enforced by the server only on the older protocol; on 2026-07-28 the client decides how long to wait.
- Whether an account may edit is only known at the write step after the person agrees (the BookStack API can't check permissions in advance); the tool then returns not_permitted.
- Creating a page with images makes two revisions (create the page, then upload the images and fill in their addresses).
- upload_image keeps staged images in the server's memory for one hour; a multi-replica deployment needs shared storage.
- Text shown to people (the confirmation, tool results, revision summaries and page history) is in Chinese.
