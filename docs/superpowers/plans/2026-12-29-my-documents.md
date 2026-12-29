# "My documents" Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** People in a dataset's managing groups keep its files up to date on a page they open from Open WebUI.

**Architecture:** One small module holds the access rule; the programming interface, the chat and the page
all ask it. The existing upload queue keeps doing the reading. It now stores open and failed uploads, what
was read of each file, and who changed what. The page is static HTML, CSS and JavaScript over a JSON
interface of its own, opened by a one-time link that Sauron answers in the chat.

**Tech Stack:** FastAPI, SQLAlchemy (SQLite), Jinja, plain JavaScript. No new library.

**Spec:** `docs/superpowers/specs/2026-12-29-my-documents-design.md`, look: `2026-12-29-my-documents-mockup.html`

## Global Constraints

- Manage = in a managing group **and** in a reading group. Groups only, never single people.
- `managing_groups` starts empty. A token with `ALL` keeps the access it has today.
- Datasets that are off, or have no reading groups, are changed by the administrator only.
- Someone in a managing group only learns that a reading group is missing, never which dataset.
- Link: once, 10 minutes, used up only by "Continue". Session: 60 minutes, this page only.
- The page answers 404 until `FIGURE_PUBLIC_BASE_URL` and `FIGURE_LINK_SIGNING_SECRET` (32+) are set.
- 100 MB for each file (`documents_page_max_mb`). Nothing is loaded from other sites.
- Only `my documents`, `manage my documents`, `upload documents` as the whole message open it.
- Made-up names only in tests, docs and commits. Plain words, sentence case, no traceback on the page.

## Review Focus

- A file that is read while its dataset is turned off or its groups change: hidden from the page at once.
- Two people replace the same file, or one deletes it while another replaces it: a clear message, no lost file.
- A restart after a file is ready but before its knowledge graph is done: the file stays.
- A file name with quotes, HTML, slashes, a line break or 300 characters: shown as text, saved safely.
- The hour ends while files upload: what was accepted is read, the rest says how to continue.

---

### Task 1: The rule and "Managed by"

**Files:** create `src/datasets/access.py`; modify `src/db/models.py`, `src/db/metadata.py` (`_migrate`),
`src/datasets/service.py`, `src/admin/dataset_routes.py`, `templates/dataset.html`, `group_choice.html`,
`dataset_script.html`, `dataset_effect.html`, `datasets.html`; test `tests/test_datasets/test_access.py`,
`tests/test_admin/test_dataset_page.py`, `test_dataset_access.py`.

**Produces:**
- `Dataset.managing_groups: list[str]` (JSON, default `[]`)
- `reads(dataset, groups) -> bool`, `manages(dataset, groups) -> bool`, `sees(doc, groups) -> bool`
- `managed(store, groups) -> Managed(datasets: list, reader_missing: bool)`
- `service.save_dataset(..., managing: list[str] | None = None)`; `None` leaves them as they are

- [ ] Failing tests: every row of the spec's table (both groups, managing only, reading only, neither, `ALL`),
  off, no reading groups, empty `managing_groups`; an old database gets the column with `[]`; saving stores
  the groups; a form opened before someone changed them is refused; the page shows, adds and keeps them, warns
  about unknown names, and says that nobody can manage while nobody can read.
- [ ] Implement, run, commit `feat(datasets): let a dataset name the groups that manage it`

### Task 2: The programming interface follows the rule

**Files:** create `src/datasets/removal.py`; modify `src/api/routes_ingest.py`, `src/api/models.py`,
`src/admin/routes.py` (its own copy of deleting goes); test `tests/test_api/test_managing.py`, `test_routes_ingest.py`.

**Produces:** `removal.delete_document(store, vectors, registry, doc_id, who) -> str` (the file name, `LookupError` if gone).

| Request without `ALL` | Answer |
|---|---|
| Upload without a dataset | 422, choose one |
| Upload to a dataset the person can't read, that is off or doesn't exist | 404, all alike |
| Upload to one they only read | 403 |
| Upload with groups other than the dataset's | 403 |
| Delete a file they see but don't manage, or one without a dataset | 403 |
| `GET /datasets` | only those they can read, with `can_manage` |

- [ ] Failing tests for each line, for both upload routes, and for `ALL` working as before; implement, run, commit

### Task 3: What was read of each file

**Files:** create `src/ingestion/reading.py`; modify `pdf_extract.py`, `parser.py` (page, slide counts),
`prepared.py`, `queue.py`, `pipeline.py`, `models.py`, `metadata.py`; test `tests/test_ingestion/test_reading_facts.py`.

**Produces:**
- `DocumentRecord.reading: dict | None`: `{"size", "unit": "page"|"slide"|"sheet"|"", "pages", "figures", "pictures": [n], "tables", "missing": [n], "problems": [{"why", "fix"}]}`; `None` = read before this existed
- `reading.page_message(n, total) -> str`, `reading.page_of(message) -> tuple[int, int] | None`
- `ExtractedPdf.unread: list[int]` (0-based): text recognition failed, or a page with drawings or pictures gave nothing
- `reading.facts(prepared) -> dict`; `reading.explain(error, filename) -> {"why", "fix"}` for files that failed

- [ ] Failing tests: a PDF reports each page while it is read; a page whose text recognition fails is named in
  `missing` and in the warnings; a blank page isn't; a page that only has a described picture isn't; counts for
  PDF, PowerPoint, Visio, Excel, CSV, Word; `.vsd`, password, unknown binary, out of memory and an unexpected
  error each get a plain sentence and a next step; read again and first reading store the same facts.
- [ ] Implement, run, commit `feat(ingestion): keep what was read of each file`

### Task 4: Uploads that stay, replacing, and the record

**Files:** modify `src/db/models.py`, `metadata.py`, `src/ingestion/queue.py`, `uploads.py`, `src/datasets/service.py`,
`src/main.py`, `src/api/routes_ingest.py`, `src/admin/routes.py`, `templates/audit.html`, `queue.html`;
test `tests/test_ingestion/test_uploads_kept.py`, `test_replace.py`, `tests/test_admin/test_document_record.py`.

**Produces:**
- `UploadRecord(job_id, filename, dataset_id, acl_groups, follows, uploaded_by, size, action, doc_id, state, why, fix, created_at)`;
  `action` add, replace or read again; `state` open, failed or interrupted. Gone once the file is ready.
- `DocumentActivity(id, at, who, action, doc_id, filename, dataset_id)`; `action` added, replaced, read again, deleted.
  Written in `record_document`, `replace_document` and `removal.delete_document`, so no way around it exists.
- `await queue.submit(store, **job) -> job_id` (keeps the upload, then `enqueue`); `enqueue(..., replaces="", reader_groups=None)`;
  `enqueue_read_again(doc, who="admin")`; `queue.cancel(job_id) -> bool` (only while it waits)
- `store.interrupt_uploads()` at start

- [ ] Failing tests: open uploads become "interrupted" at the next start; a failed one keeps its reason; a finished
  one is gone; stopping Sauron while the graph is built keeps the file; replacing keeps the document's ID, groups
  and dataset, answers from the old content until the end, takes the new name, date and person; a failed replacement
  leaves the old one; a second replacement of the same file is refused; identical content is only reported when the
  person can see that file; each change is recorded once with who and when; the admin site lists them.
- [ ] Implement, run, commit `feat(ingestion): keep uploads over a restart, replace files, record changes`

### Task 5: Link, session and chat

**Files:** create `src/documents_page/__init__.py`, `links.py`, `chat.py`; modify `models.py`, `metadata.py`, `src/auth/http.py`,
`src/api/routes_openai_compat.py`, `src/api/openwebui.py`, `src/config.py`; test `tests/test_documents_page/test_links.py`, `test_chat.py`.

**Produces:**
- `PageAccess(token_hash, kind, username, groups, expires_at)`; hash = HMAC-SHA256 of the token with the signing secret
- `links.new_link(store, username, groups) -> url`, `links.exists(store, token) -> bool`, `links.redeem(store, token) -> session token | None`,
  `links.person(store, session_token) -> Person(username, groups, expires_at) | None`, `links.without_links(text) -> str`
- `chat.answer(question, identity, store) -> str | None` (`None`: a normal question)

- [ ] Failing tests: used, expired and altered links; two at once, one wins; a new secret ends links and sessions; looking
  at the link doesn't use it; exact messages in any case with a final stop, nothing longer; the three answers (link,
  manages nothing, reading group missing); streamed and plain; no link reaches a model from history or title jobs.
- [ ] Implement, run, commit `feat(openwebui): open "My documents" from the chat`

### Task 6: The page's interface

**Files:** create `src/documents_page/view.py`, `routes.py`; modify `src/main.py`, `src/ingestion/uploads.py`
(`save_stream(name, chunks, limit) -> Path`, `TooLarge`); test `tests/test_documents_page/test_routes.py`.

| Route under `/my-documents` | Does |
|---|---|
| `GET open/{token}`, `POST open/{token}` | "Continue", then the session (cookie: HttpOnly, SameSite=Strict, this path, Secure on https) |
| `GET /`, `GET static/{file}` | The page |
| `GET api/me` | Name, end of session, datasets with counts, `reader_missing`, file types, size limit |
| `GET api/datasets/{id}/files` | Rows: files and open or failed uploads, with state, text, page and total |
| `GET api/files/{id}` | Summary, pages, notes, first pictures, history |
| `GET api/files/{id}/pictures/{figure}`, `GET api/files/{id}/original` | Preview, download |
| `POST api/datasets/{id}/files` | One file as the body; name in `X-File-Name` (percent-encoded), `X-If-Exists: keep` or `replace`, `X-Replaces` |
| `POST api/files/{id}/read-again`, `DELETE api/files/{id}`, `DELETE api/uploads/{id}` | As named |

Writes need `Origin` = origin of the public address. All answers: `no-store`, `no-referrer`, `nosniff`, a content policy
of `'self'` only, no framing.

- [ ] Failing tests: each row of the spec's table; own groups; off; every state's text; same name (409, keep, replace);
  too large with and without a declared length; unsupported type; foreign and missing `Origin`; no session; names with
  HTML and slashes; groups changed in the middle of a session.
- [ ] Implement, run, commit `feat: interface of the page "My documents"`

### Task 7: The page

**Files:** create `src/documents_page/static/page.html`, `page.css`, `page.js`, `templates/message.html`; test
`tests/test_documents_page/test_page.py` (served files name no other site, no inline code).

- [ ] Take look and behaviour from the mockup; data from the interface; refresh every 1.5 s while something is read, every
  20 s otherwise, not while hidden; keep focus, selection and scrolling; upload progress; files refused by the page
  stay as rows with what to do; end of session explained.
- [ ] Check in a browser against a real server with made-up files: light, dark, phone, keyboard; upload, replace, delete,
  read again, download, restart, end of session. Commit `feat: the page "My documents"`

### Task 8: Guides and the whole suite

- [ ] `docs/my-documents.md` (set up: groups, address, proxy path, suggested question; use; if something is wrong),
  `docs/datasets.md`, `docs/openwebui-model.md`, `README.md`. Whole suite, one review of the branch, commit.
