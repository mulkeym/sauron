# Chat Widget Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** People ask Sauron from other websites, in a chat that Sauron hosts, limited to the datasets an administrator chose, with or without signing in.

**Architecture:** A new package `src/widgets/` holds the widgets (`store.py`), their address and headers (`address.py`), limits and the line (`limits.py`), who is asking (`people.py`), the answer as a stream (`answers.py`), the public routes (`routes.py`, `sign_in_routes.py`) and the files for browsers (`static/`). The control panel gets `src/admin/widget_routes.py`. A question is limited to datasets in `resolve_query_scope`. An open dataset has the reserved reader group `@everyone`, which every person gets while there is an open dataset (`src/datasets/everyone.py`).

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy async, Jinja, htmx, plain JavaScript. No new libraries. Markdown in the chat uses the marked and DOMPurify files that Sauron already has.

**Spec:** `docs/superpowers/specs/2026-12-31-chat-widget-design.md` and the mockup next to it, whose texts and looks are binding.

## Global Constraints

- No new libraries, nothing loaded from other servers.
- Everything public is under `/widgets`. No route there uses a cookie to decide what somebody may see.
- A widget never adds rights. Signed in: datasets of the widget and groups of the person. Without sign-in: datasets of the widget that are open to everyone.
- An empty list of datasets means nothing, never everything. `None` means no limit.
- Never `ALL` for a visitor. `@everyone` can't be typed in, mapped or sent by another system for a document.
- What is saved in the control panel wins over the environment. Every limit can be changed there.
- Start values: 30 questions per person and hour, 1000 per day, 2 at the same time, line of 20, longest question 4000 letters, session as `session_minutes`, one-time code 2 minutes.
- While no dataset is open and no widget exists, everything else behaves as before.
- The repository is public: `example.org` names only.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`.

## Review Focus

1. A document contains HTML, scripts, `javascript:` links or pictures of other sites: the chat shows text and contacts nobody. (Task 8)
2. The browser keeps nothing for frames (storage blocked): the chat works, and the sign-in lasts until the page is loaded again. (Task 8)
3. A widget is switched off, a dataset closed or a mapping taken away while a chat is open: the next question counts it. (Tasks 6, 7)
4. Somebody leaves while waiting or while the answer is made: the line moves up and the model stops. (Tasks 4, 6)
5. The code is pasted twice, in the head, or the website sends a strict content policy: one button, or a note in the console that says what the website has to allow. (Task 8)

---

### Task 1: Datasets as a limit for questions

**Files:** Modify `src/retrieval/query_scope.py`, `src/retrieval/query_cache.py`, `src/generation/rag_chain.py`, `src/agent/state.py`, `src/agent/graph.py`, `src/agent/diagram_answers.py`, `src/agent/quote_support.py`, `src/agent/strategies/graph_sources.py`, `src/figures/service.py`, `src/knowledge/graph_rag.py`, `src/admin/routes.py` (Playground). Test `tests/test_retrieval/test_dataset_limit.py`.

**Interfaces (produces):** the parameter and state key `dataset_id` becomes `dataset_ids: Collection[int] | None = None` in `resolve_query_scope`, `judged_cache_lookup`, `query_graph`, `_get_allowed_filenames_for_query`, `search_chunks`, `AgentState`; new in `agent_query_streamed` and `run_agent_streamed`. `query_scope.in_datasets(doc, dataset_ids) -> bool` is the one test for it.

- [ ] Tests first: scope with `[1, 2]`, with `[]` (nothing) and `None` (all); revision differs per list and not per order; `scoped_schemas` leaves outside databases out as soon as `dataset_ids` is not `None`; `agent_query_streamed(dataset_ids=[1])` reaches the saved answers and the agent's state; graph files, quote repair and pictures each refuse a document of another dataset; a question for the list of files names only files of the datasets
- [ ] Run, see them fail, change the code, run with the older tests of these modules, commit `feat: limit a question to chosen datasets`

### Task 2: The address of widgets

**Files:** Create `src/widgets/__init__.py`, `src/widgets/address.py`, `tests/test_widgets/conftest.py`, `tests/test_widgets/test_address.py`. Modify `src/config.py`, `src/admin/settings_catalog.py`, `src/sso/sign_in.py`, `src/sso/sessions.py`, `src/admin/sso_routes.py`, `src/admin/templates/sso_connect.html`, `.env.example`, `docker-compose.yml`.

**Interfaces (produces):**
- Settings `widgets_address: str = ""`, `trusted_proxies: str = ""` (both treated like the other link settings: blank falls back to the environment), `widget_longest_question: int = 4000` (100 to 100000), `widget_longest_line: int = 20` (0 to 1000)
- `address.PATH = "/widgets"`, `address.address() -> str` (own one or `figure_public_base_url`, plus `PATH`; `""` if there is none), `address.policy(sites: list[str]) -> str` (content policy of the chat page), `address.private(send)` (strict headers for every answer that has none of its own), `address.new_check() -> str`, `address.checks(key) -> bool` (10 minutes, in memory)
- `sessions.WIDGETS = "widgets"` (one-time code), `sessions.CHAT = "chat"`, `async sessions.exchange(store, code) -> str | None`; `sign_in.return_address(WIDGETS) == address() + "/signed-in"`; `next` carries the slug

- [ ] Tests first: own address wins over the public one; environment, panel and emptied field; third return address on the page of Single sign-on, and not without an address; `policy` has the sites as `frame-ancestors`, `'none'` without any; a code works once, for 2 minutes and for nothing else; `_let_in` at `WIDGETS` lets people without groups in
- [ ] Implement, run, commit `feat: an address for chat widgets`

### Task 3: Widgets in the database

**Files:** Create `src/widgets/store.py`, `tests/test_widgets/test_store.py`. Modify `src/db/models.py`.

**Interfaces (produces):**
- Tables `Widget` (`chat_widgets`: id, slug unique, name, title, greeting, questions, datasets, who `signed`/`anyone`, from_where `listed`/`anywhere`, networks, sites, per_person, per_day, at_once, color, picture `bubble`/`eye`, corner `right`/`left`, theme `device`/`light`/`dark`, on, created_at) and `WidgetQuestion` (`widget_questions`: id, widget_id, person, at as whole seconds)
- `all_of(store)`, `by_slug(store, slug)`, `get(store, id)`, `async save(store, who, widget_id: int | None, values: dict) -> Widget`, `async switch(store, who, id, on)`, `async remove(store, who, id)`; `class Wrong(ValueError)` with `.field`
- `sites(text) -> list[str]`, `networks(text) -> list[str]`, `BLANK: dict` (what a new widget starts with)

- [ ] Tests first: slug from the name, kept on renaming, `-2` for a double one and for `static`, `check`, `signed-in`; sites: path cut off, `https://*.example.org` taken, refused with the line named: `*`, `javascript:`, blanks, `;`, `,`, quotes; networks: single addresses, `10.20.0.0/16`, host bits set, IPv6, refused ones named; color only `#rrggbb`; limits at least 1; not switched on without dataset, site, address, sign-in service (`signed`) or open dataset (`anyone`), and saving a widget that is on checks the same; changes are in the audit log with who and what
- [ ] Implement, run, commit `feat: keep chat widgets in the database`

### Task 4: Limits and the line

**Files:** Create `src/widgets/limits.py`, `tests/test_widgets/test_limits.py`.

**Interfaces (produces):** `async count(store, widget, person: str)`, raises `Reached(text, again_at: int)`; `turn(widget_id, at_once: int, longest: int, told: Callable[[int], None])`, an async context manager that raises `Full(text)`; `waiting(widget_id) -> int`; `async forget(store)` removes questions older than a day (called with `forget_old_questions`).

- [ ] Tests first: 30 per hour and person, `again_at` is when the oldest of them is an hour old; the day counts for the widget; two people don't share the hour; the count survives a new store object; two at once, the third is told 1, the fourth 2, and 1 when the line moves; leaving the line moves it up; an error frees the place; a changed `at_once` counts from the next question on; full line; widgets don't wait for each other
- [ ] Implement, run, commit `feat: limits and a waiting line for widgets`

### Task 5: The answer as a stream

**Files:** Create `src/widgets/answers.py`, `tests/test_widgets/test_answers.py`. Modify `src/citations.py`, `src/api/openwebui_stream.py`, `src/audit/activity.py`.

**Interfaces (produces):**
- `citations.linked_numbers(answer, citations) -> str` (`[1](#source-1)`), `citations.citation_place(citation) -> str` (the part of `citation_label` after the file's name)
- `openwebui_stream.said(name, detail) -> str | None`: the status text for a report, used by `_Progress.lines` too
- `answers.stream(widget, person, question, history) -> AsyncIterator[str]` of `data: {json}` events: `{"type": "line", "number"}`, `{"type": "step", "key", "text"}`, `{"type": "answer", "text", "sources": [{"name", "place", "text", "link"}], "notes": [str]}`, `{"type": "picture", "number", "data"}` after the answer, `{"type": "error", "text"}`. Pictures travel in the stream, so no address for them has to be protected.
- `answers.history(text) -> list[dict]`: reads what the browser sent, takes out the links of sources and pictures

- [ ] Tests first: order of events; pictures stand as `![title](picture-0)` after the paragraph that names them, and one that is gone is left out; outside pictures in the text become links; notices are all there; the documented errors (model unreachable, output limit, anything else) each with the text used elsewhere; closing the stream cancels the work and frees the place; the question is recorded with `source="widget"`, `tool=slug` and the person or `Visitor`; the saved status texts for Open WebUI stay as they were; damaged history is refused, a long one is taken whole
- [ ] Implement, run, commit `feat: answers for the chat widget`

### Task 6: The public routes

**Files:** Create `src/widgets/people.py`, `src/widgets/routes.py`, `src/widgets/static/message.html`, `src/widgets/static/page.html`, `tests/test_widgets/test_routes.py`. Modify `src/auth/http.py`, `src/main.py`.

**Interfaces (produces):**
- `people.Asking(name, key, groups, signed_in, expires_at)`; `async people.asking(request, store, widget, tab="") -> Asking`, raises `people.Refused(status, kind, text)` with kinds `signed_out`, `no_access`, `elsewhere`
- Routes under `/widgets`: `GET /chat.js`, `/static/{name}`, `/check?key=`, `/{slug}` (page), `/{slug}/look` (any origin: title, color, text color, picture, corner, theme), `/{slug}/me`, `POST /{slug}/ask` (form: `question`, `chat`, `tab`), `POST /{slug}/sign-out`. The session travels in the header `X-Sauron-Chat`.

- [ ] Tests first, with two datasets, one widget for one of them: reachable without a key, and nothing else is; the page sends the sites as `frame-ancestors` and no `X-Frame-Options`; off, deleted or unknown gives the same page "This chat isn't available"; `ask` refuses other origins, no session, wrong methods, a question over the limit (named), a body over 2 MB; `look` tells nothing about switched-off widgets; a dataset closed, switched off or a mapping taken away counts at the next request; leaving stops the answer
- [ ] Implement, run, commit `feat: serve chat widgets`

### Task 7: Sign-in in a small window

**Files:** Create `src/widgets/sign_in_routes.py`, `src/widgets/static/window.js`, `tests/test_widgets/test_sign_in.py`.

**Interfaces (produces):** `GET /widgets/{slug}/sign-in` (one service: straight on; several: buttons), `GET /widgets/{slug}/sign-in/{service_id}`, `GET /widgets/signed-in`, `POST /widgets/{slug}/session` (form `code`, gives `{"session", "name", "until"}`).

- [ ] Tests first: whole way with the made-up service of `tests/test_sso/standin.py`; the code is in the page of the window only, never in an address; used twice, too late or from another origin: refused; another browser can't finish the sign-in; a person without groups gets in and `me` says `no_access` with the text for the administrator; service switched off; refused by the service: a page with "Try again"; sign-out ends it
- [ ] Implement, run, commit `feat: sign in to a chat widget in a small window`

### Task 8: The chat and the script in the browser

**Files:** Create `src/widgets/static/page.css`, `page.js`, `answer.js`, `look.js`, `chat.js`, `tests/test_widgets/test_browser.py`.

**Interfaces (produces):** the chat of the mockup. `chat.js` puts a button into a shadow root, opens the frame, closes with Escape, fills the screen up to 520 px. `page.html` takes `data-widget` (JSON) and `data-preview`; with `data-preview` it takes `{type: "preview", widget}` from the page of the control panel by `postMessage`, same origin only.

- [ ] Tests first, in a real browser (`SAURON_TEST_BROWSER`), website and Sauron at two addresses: button, open, close, Escape, focus; question, steps, answer, number opens the source, picture, notices; a follow-up sends the earlier messages; line, limit with the time, signed out while asking (the question stays); sign-in through the window; cut connection: the chat goes on in the window; not shown on a site that isn't listed; storage blocked; everything of Review Focus 1 and 5; 360 px wide without sideways scrolling; dark and light; no outside requests and no errors in the console
- [ ] Implement, run, look at pictures in light, dark and narrow, commit `feat: the chat widget`

### Task 9: Widgets in the control panel

**Files:** Create `src/admin/widget_routes.py`, `src/admin/templates/widgets.html`, `widget.html`, `src/admin/static/widgets.js`, `tests/test_admin/test_widget_pages.py`. Modify `src/admin/routes.py`, `templates/base.html`, `static/style.css`, `static/icons.svg`.

**Interfaces (produces):** `GET /admin/widgets`, `/admin/widgets/new`, `/admin/widgets/{id}`, `/admin/widgets/preview`, `POST /admin/api/widgets/address`, `/admin/api/widgets`, `/admin/api/widgets/{id}`, `/{id}/switch`, `/{id}/delete`. Plain forms; a mistake comes back with what was typed, at its field.

- [ ] Tests first: texts of the mockup; menu entry; list with sites, who, questions of 7 days, state; address saved, emptied, from the environment, http notice, "Check" works across addresses and names the address Sauron sees; both codes contain the address and the slug; mistakes keep what was typed; switch on refused with the reason; delete asks; the preview follows what is typed; no code without an address
- [ ] Implement, run, pictures, commit `feat: manage chat widgets in the control panel`

### Task 10: Questions from widgets

**Files:** Modify `src/audit/statistics.py`, `src/admin/overview_routes.py`, templates of Questions. Test in `tests/test_audit/`.

- [ ] Tests first: "Chat widgets" is a place to choose; a question shows the widget's name, and its slug once it is deleted; the person or "Visitor"
- [ ] Implement, run, commit `feat: show which widget a question came from`

### Task 11: Open datasets

**Files:** Create `src/datasets/everyone.py`, `tests/test_datasets/` or beside the present tests `test_open_datasets.py`. Modify `src/datasets/service.py`, `src/datasets/access.py`, `src/datasets/groups.py`, `src/admin/dataset_routes.py`, `templates/dataset.html`, `dataset_effect.html`, lists that show groups, `src/mcp/auth.py`, `src/auth/` (Sauron's own tokens), `src/db/metadata.py` (test persons), `src/documents_page/` (notice before an upload), `src/sso/store.py`, `src/sso/environment.py`.

**Interfaces (produces):** `everyone.OPEN = "@everyone"`, `is_open(dataset)`, `async with_open(store, groups) -> list[str]` (adds `OPEN` while there is an open dataset), `without_open(groups)`; `save_dataset(..., open_to_all: bool | None = None)`.

- [ ] Tests first: opening reaches passages, tables and files, closing takes it away everywhere; files with own groups stay closed; a file moved out, kept with its groups or loaded with typed groups never stays open; `@everyone` refused wherever a group is typed, mapped or read from the environment; people of Open WebUI, MCP, own tokens and test persons read an open dataset without any group of theirs, and get what they got before when nothing is open; managers of an open dataset still manage it; the page says how many files, which stay closed and which widgets use it; "My documents" says it before an upload
- [ ] Implement, run, commit `feat: open a dataset to everyone`

### Task 12: Widgets without sign-in

**Files:** Create `src/widgets/visitors.py`, `tests/test_widgets/test_visitors.py`. Modify `src/widgets/people.py`, `store.py`, `routes.py`, pages of Task 9.

**Interfaces (produces):** `visitors.address_of(request) -> str`, `visitors.proxies() -> list[network]`, `visitors.inside(address, networks) -> bool`.

- [ ] Tests first: `X-Forwarded-For` counts only from listed proxies, from the right, with forged entries in front, IPv6, IPv4 inside IPv6, rubbish; outside the networks: page, `look`, `me` and `ask` refuse; a tab and its address are a person; new widgets start with "Only from these networks" and can't be switched on without one; only open datasets can be chosen; "From anywhere" warns; visitors are told how long questions are kept
- [ ] Implement, run, commit `feat: chat widgets without sign-in`

### Task 13: Guide, whole suite, review

**Files:** Create `docs/chat-widgets.md`. Modify `README.md`, `docs/datasets.md`, `docs/single-sign-on.md`, `docs/my-documents.md`.

- [ ] Guide: first widget, code for a website and for SharePoint (marked as not tried there), proxy rules, trusted proxies, what open means, limits, what is stored
- [ ] Walk through everything in a running Sauron with made-up documents, light, dark and narrow
- [ ] Whole suite on the test server; compare with 4,030 passed, 4 skipped
- [ ] Review the whole change against the spec and Review Focus, fix what is important with a failing test first, commit
