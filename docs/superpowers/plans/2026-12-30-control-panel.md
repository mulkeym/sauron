# Control panel implementation plan

> **For agentic workers:** use superpowers:executing-plans, task by task. Steps use checkboxes.

**Goal:** Give the control panel one modern look and a dashboard about how well Sauron answers.

**Architecture:** A record follows each question through the code that answers it and is stored with `query_activity`. `src/audit/statistics.py` turns the rows into numbers, `src/admin/overview_routes.py` renders them with Jinja. All pages share one shell, one stylesheet and one small script.

**Tech stack:** FastAPI, SQLAlchemy async (SQLite), Jinja, htmx 1.9 (served by Sauron), plain JavaScript and CSS.

**Spec:** `docs/superpowers/specs/2026-12-30-control-panel-design.md` and the mockup next to it.

## Global constraints

- Results: `answered`, `gaps`, `no_answer`, `failed`, `asked_back`, `stopped`. Steps: `searching`, `reading`, `writing`, `checking`.
- `question_history_days`: default 90, 0 keeps everything.
- No request to another host, no graphics library, no build step.
- No inline styles in pages, except custom properties for sizes (`style="--share: 40%"`). No fixed colours outside the tokens in `style.css`.
- Every function of today's pages stays, with the same routes.
- Only made-up names in tests, documents and pictures.

## Review focus

- Question texts, names and file names with HTML in them: shown as text in tables, details, tooltips and links.
- A period without questions, with one question, or with only older questions: no division by zero, no "0%" that means "nothing known".
- Two questions at the same time, one of them in worker threads: each keeps its own steps and result.
- A model server that hangs: the overview still opens within a second.
- A database from before this change, with rows without a result.

## Tasks

### 1. Record what became of a question
Files: `src/audit/answers.py`, `src/audit/activity.py`, `src/db/models.py`, `src/db/metadata.py`, `src/agent/synthesizer.py`, `src/agent/strategies/map_reduce.py`, `src/generation/rag_chain.py`, `src/api/query_jobs.py`, `src/admin/routes.py`. Tests: `tests/test_audit/test_answers.py`, `tests/test_audit/test_recorded_questions.py`.
Produces: `answers.step(name)`, `answers.made(result)`, `answers.sent(citations, warnings, images)`, `answers.gap(warning) -> str`, `running_questions() -> list[float]`, `answers_a_question(source, tool) -> bool`; columns `result, reason, steps, sources, notes, pictures`.
- [x] Tests for every result, reason and entry point fail, then pass
- [x] A database from before opens and keeps its rows

### 2. Delete old questions
Files: `src/config.py`, `src/db/metadata.py` (`forget_questions(days) -> int`), `src/main.py`. Test: `tests/test_db/test_question_history.py`.
- [ ] Rows older than the limit go from both tables; 0 deletes nothing; a failure doesn't stop the server

### 3. Statistics
Files: `src/audit/statistics.py`. Test: `tests/test_audit/test_statistics.py`.
Produces: `Question` rows, `questions(store, days, place, now) -> (now_rows, before_rows)`, `overview(rows, before, days, now) -> dict`, `find(rows, result, reason, words) -> list`, `REASONS`, `KINDS`, `PLACES`.
- [ ] Shares, medians, averages per step, buckets, reasons, missing topics; empty and old rows

### 4. Right now
Files: `src/generation/model_health.py`, `src/generation/llm_client.py`, `src/admin/system_state.py`. Tests: `tests/test_generation/test_model_health.py`, `tests/test_admin/test_system_state.py`.
- [ ] Failed calls, recovery, a hanging server, memory and disk readings

### 5. Shell and look
Files: `src/admin/templates/base.html`, `settings_base.html`, `login.html`, `macros.html`, `src/admin/static/style.css`, `panel.js`. Test: `tests/test_admin/test_shell.py`.
- [ ] Menu with the current page, narrow windows, theme without flicker, sign out

### 6. Overview and Questions
Files: `src/admin/overview_routes.py`, `overview.html`, `overview_now.html`, `questions.html`, `question_rows.html`, `question_details.html`, `src/admin/static/overview.js`. Test: `tests/test_admin/test_overview.py`.
- [ ] Both pages, filters, search, details, chart data, escaping

### 7. The other pages
All other templates and the HTML that `src/admin/routes.py` builds. Test: `tests/test_admin/test_look.py` (no inline styles, no fixed colours).
- [ ] Every page converted, every function still there

### 8. Check everything
- [ ] Whole suite; every page in light, dark, wide and narrow windows; keyboard; one independent review, findings fixed
