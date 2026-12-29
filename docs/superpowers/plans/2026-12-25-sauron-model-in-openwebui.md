# Sauron as a Model in Open WebUI: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Engineers pick Sauron in stock Open WebUI and get its checked answer, with sources and diagrams that are still there when the chat is reopened.

**Architecture:** Part 1 fixes three problems the first real upload showed: missing Visio pages, a graph step Harbor refuses, and slow answers. Part 2 teaches Sauron's existing `/v1/chat/completions` to stream in the form Open WebUI shows natively. New code sits in `src/api/openwebui.py` (translation, no network) and `src/api/openwebui_stream.py` (streaming), so the route file stays small.

**Tech Stack:** Python 3.13, FastAPI, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-25-openwebui-document-management-design.md`, section 5

## Global Constraints

- Works with stock Open WebUI 0.14.3. No change to its code.
- Sources "carry the document name, page and passage, and **never a web address**". Open WebUI also contacts Google when a source *name* starts with `http`.
- Diagrams: "each whole and in one piece, directly after the paragraph that cites it" (2 by default, 5 at most, 3 MB each).
- Sending diagrams this way is a setting, **off by default**.
- Requests without `"stream": true` get exactly the response they get today.
- The `ALL` group is never accepted from a header unless `mcp_openwebui_allow_all_group` is on.
- The repository is public. Tests use made-up documents only; no real document text, passwords or keys in code, tests, logs or commits.
- Nothing is pushed without the user's OK.

## Review Focus

1. An engineer presses Stop or closes the tab: Sauron stops working on that answer (Task 7).
2. A user is in no groups: they get no documents and a plain answer, never an error or everything (Task 4).
3. A message has a picture or file attached, so its content is a list: the typed question still works (Task 5).
4. The answer contains a literal `[3]`, such as an interface number: it does not turn into a source link (Task 6).
5. A document's name is a web address: the name is shown without `http://`, and nothing goes to Google (Task 6).

## Running the tests

There is no local Python setup. Copy the branch to the test server (`git archive HEAD | ssh … tar x -C /root/sauron-dev`) and run pytest in the published image with `src` and `tests` mounted, no network, as CI does. "Run: X" below means `python -m pytest X -q` that way. Run the full suite in four parts at once: `test_ingestion`; `test_admin test_api test_auth test_audit test_db`; `test_agent test_retrieval test_knowledge`; everything else. That takes about 70 seconds. Give `test_ingestion` 3 GB or more; with 1.7 GB one EMF test runs out of memory. On 2026-12-25 every test passed on `60c98b9` (1 skipped).

---

# Part 1: Fixes from the first real upload

Branch `fix/first-upload-findings` from `master`, its own pull request.

### Task 1: Draw Visio pages that have shadows

Five of the six main pages in the first real Visio file hit the 120-second limit. Drop shadows make `rsvg-convert` process the whole page once per shadow. Without them each page takes about 2 seconds and looks the same otherwise.

**Files:**
- Modify: `src/ingestion/visio.py` (new function beside `_safe_svg`; call it in `render_visio` after `replace_embedded_emfs`)
- Modify: `docs/visio.md`
- Test: `tests/test_ingestion/test_visio.py`

**Interfaces:**
- Produces: `_drop_shadows(svg) -> int`, which edits `svg` in place and returns how many shapes changed

- [ ] **Step 1: Write the failing tests**

```python
SHADOW = ('<filter id="shadow1" filterUnits="userSpaceOnUse"><feOffset in="SourceGraphic" result="o" dx="0" dy="2"/>'
          '<feColorMatrix in="o" result="c" type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 1 0"/>'
          '<feMerge><feMergeNode in="c"/><feMergeNode in="SourceGraphic"/></feMerge></filter>')

def test_shadows_are_dropped_but_shapes_and_other_filters_stay():
    svg = visio.ET.fromstring(f'<svg xmlns="{visio.S}"><defs>{SHADOW}<filter id="tint"><feColorMatrix type="saturate" values="0"/></filter></defs>'
        '<path id="a" d="M0 0h9" style="fill:#fff;filter:url(#shadow1);stroke:#000"/>'
        '<path id="b" d="M0 0h9" filter="url(#shadow1)"/><path id="c" d="M0 0h9" style="filter:url(#tint)"/></svg>')
    assert visio._drop_shadows(svg) == 2
    a, b, c = (svg.find(f'.//*[@id="{i}"]') for i in 'abc')
    assert a.get('style') == 'fill:#fff;stroke:#000' and a.get('d') == 'M0 0h9'
    assert b.get('filter') is None
    assert c.get('style') == 'filter:url(#tint)'
    assert visio._drop_shadows(svg) == 0

@pytest.mark.skipif(not shutil.which('rsvg-convert'), reason='native Visio tools not installed')
def test_page_with_many_shadows_draws_quickly(tmp_path):
    shapes = ''.join(f'<rect x="{i*90}" y="50" width="80" height="80" style="fill:#0078d4;filter:url(#shadow1)"/>' for i in range(29))
    svg = visio.ET.fromstring(f'<svg xmlns="{visio.S}" viewBox="0 0 4096 2650"><defs>{SHADOW}</defs>{shapes}</svg>')
    visio._drop_shadows(svg)
    (tmp_path/'p.svg').write_bytes(visio._safe_svg(svg))
    visio._run(['rsvg-convert', '--width', '4096', str(tmp_path/'p.svg')], tmp_path/'p.png', 20, 50_000_000)
    assert Image.open(tmp_path/'p.png').convert('RGB').getpixel((40, 90)) == (0, 120, 212)
```

- [ ] **Step 2: Run them.** Run: `tests/test_ingestion/test_visio.py -k shadow`. Expected: FAIL, no attribute `_drop_shadows`
- [ ] **Step 3: Implement `_drop_shadows`.** A shadow is a `filter` whose children are only `feOffset`, `feGaussianBlur`, `feColorMatrix`, `feMerge`, and that includes `feOffset` and `feMerge`. Remove references to it from the `filter` attribute and the `style` attribute. In `render_visio`, when the count is not 0, add the page warning `f'{n} drop shadow(s) left out; shapes, lines and text are unchanged.'`
- [ ] **Step 4: Run** `tests/test_ingestion/test_visio.py tests/test_ingestion/test_visio_text.py`. Expected: PASS
- [ ] **Step 5: Add one line to `docs/visio.md`** saying shadows are left out and why, then commit: `fix: draw Visio pages with drop shadows instead of timing out`

### Task 2: Send no key from the graph step when none is set

Harbor accepts requests with no key but refuses a made-up one. All 63 parts of the first Visio file failed because `graph_rag.py:87` sends `not-needed`.

**Files:**
- Modify: `src/knowledge/graph_rag.py:52-92`
- Test: `tests/test_knowledge/test_graph_model_request.py` (new)

- [ ] **Step 1: Write the failing test.** Use a plain local HTTP server that records headers and returns the text `entity<|#|>Router A<|#|>device<|#|>A router.`

```python
@pytest.mark.asyncio
@pytest.mark.parametrize('key, expected', [('', None), ('real-key', 'Bearer real-key')])
async def test_graph_step_only_sends_a_configured_key(model_server, monkeypatch, key, expected):
    monkeypatch.setattr(settings, 'vllm_api_key', key)
    await graph_rag._llm_func('Synthetic text')
    assert model_server.requests[0].headers.get('Authorization') == expected
```

- [ ] **Step 2: Run it.** Expected: the blank-key case FAILS with `Bearer not-needed`
- [ ] **Step 3: Implement.** When `settings.vllm_api_key` is blank, set `extra_headers['Authorization'] = openai.Omit()`. Keep the `not-needed` argument, because the client requires a value. (Checked against the image's openai 3.16.2 and lightrag 1.5.7.)
- [ ] **Step 4: Run** `tests/test_knowledge`. Expected: PASS
- [ ] **Step 5: Commit:** `fix: omit the Authorization header from graph requests when no key is set`

### Task 3: Choose how long the model thinks

`Muse-glimmer` thinks at its highest level by default and has no off switch. In one short test through Harbor, "low" used 358 tokens and "medium" 881, against about 1,200 at the default. A real answer took 105 of its 127 seconds in this step.

**Files:**
- Modify: `src/config.py` (after `llm_reasoning_adapter`), `src/generation/llm_client.py` (`_build_payload`), `src/knowledge/graph_rag.py` (`_llm_func`), `src/admin/templates/settings_models.html`, `docs/thinking.md`
- Test: `tests/test_generation/test_reasoning.py`, `tests/test_knowledge/test_graph_model_request.py`, `tests/test_admin/test_answer_settings.py`

**Interfaces:**
- Produces: `settings.llm_reasoning_effort: Literal["default", "low", "medium", "high"] = "default"`, title "Thinking level"

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize('level, expected', [('default', None), ('low', 'low'), ('medium', 'medium'), ('high', 'high')])
def test_thinking_level_is_sent_only_when_chosen(monkeypatch, level, expected):
    monkeypatch.setattr(settings, 'llm_reasoning_effort', level)
    payload = llm_client._build_payload([{'role': 'user', 'content': 'q'}], 'm', 0.1, 100)
    assert payload.get('reasoning_effort') == expected
```

Add the same check for the body `_llm_func` sends, and a settings-page test that `low` saves and `invented` returns 422 (copy the pattern at `test_answer_settings.py:173`).

- [ ] **Step 2: Run them.** Expected: FAIL, no setting `llm_reasoning_effort`
- [ ] **Step 3: Implement.** Send it as the top-level field `reasoning_effort` on every model call. Help text: "How long the model thinks before it writes. Lower is faster and may miss detail. Applies to answers, question sorting and the knowledge graph. Leave at Provider default if your model server doesn't support levels."
- [ ] **Step 4: Run** `tests/test_generation tests/test_knowledge tests/test_admin`. Expected: PASS
- [ ] **Step 5: Commit:** `feat: add a thinking level setting`

---

# Part 2: Sauron as a model

Branch `feat/openwebui-documents`, on top of Part 1, its own pull request.

### Task 4: Read group names the way Open WebUI sends them

**Files:**
- Modify: `src/mcp/auth.py:34-44`
- Test: `tests/test_mcp/test_auth.py`

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize('header, groups', [
    ('Ing%C3%A9nieurs,engineering', ['Ingénieurs', 'engineering']),
    ('50% Team', ['50% Team']), ('a%2Cb', ['a,b']), ('', []),
    ('%41LL,engineering', ['engineering']), ('ALL', []),
])
def test_openwebui_group_names(monkeypatch, header, groups):
    monkeypatch.setattr(settings, 'mcp_openwebui_allow_all_group', False)
    assert _openwebui_groups({'x-sauron-user-groups': header}) == groups
```

Also add a `/v1/chat/completions` test: an empty groups header reaches `agent_query` as `user_groups == []` and returns 200.

- [ ] **Step 2: Run them.** Expected: the encoded cases FAIL
- [ ] **Step 3: Implement.** Split on commas first, then `urllib.parse.unquote` each name, then remove `ALL`
- [ ] **Step 4: Run** `tests/test_mcp tests/test_api`. Expected: PASS
- [ ] **Step 5: Commit:** `fix: match Open WebUI group names that contain accents`

### Task 5: Understand what Open WebUI is asking

Covers attached files, title and tag jobs, and follow-ups such as "explain step 2".

**Files:**
- Create: `src/api/openwebui.py`, `src/agent/followup.py`
- Modify: `src/api/routes_openai_compat.py`
- Test: `tests/test_api/test_openwebui_requests.py`, `tests/test_agent/test_followup.py`

**Interfaces:**
- Produces in `openwebui.py`: `message_text(content: str | list | None) -> str`; `is_open_webui(headers) -> bool` (the `X-Sauron-Task` header is present, even if empty); `task_name(headers) -> str` (`""` for a normal question); `async run_task(messages: list[dict]) -> str`
- Produces in `followup.py`: `async standalone_question(question: str, conversation: list[dict]) -> str`

- [ ] **Step 1: Write the failing tests**

```python
def test_message_text_accepts_every_shape():
    assert message_text('hi') == 'hi'
    assert message_text([{'type': 'text', 'text': 'What is this?'}, {'type': 'image_url', 'image_url': {'url': 'data:x'}}]) == 'What is this?'
    assert message_text(None) == ''

def test_title_job_does_not_search_documents(client, monkeypatch):
    # headers include X-Sauron-Task: title_generation
    assert response.json()['choices'][0]['message']['content'] == '{"title": "Failover"}'
    agent_query.assert_not_awaited(); record_activity.assert_not_awaited()

async def test_follow_up_becomes_a_complete_question(monkeypatch):
    history = [{'role': 'user', 'content': 'How do I add an edge?'},
               {'role': 'assistant', 'content': '1. Register it.\n2. Attach the template.\n\n![Diagram](/api/v1/files/abc/content)'}]
    assert await standalone_question('explain step 2', history) == 'How do I attach the template when adding an edge?'
    assert '/api/v1/files/' not in sent_prompt and 'Attach the template' in sent_prompt

@pytest.mark.parametrize('reply', [LLMTimeoutError('late'), '', 'x' * 1001])
async def test_follow_up_falls_back_to_the_original(reply): ...   # returns 'explain step 2'

async def test_first_question_makes_no_extra_model_call(): ...    # returns it unchanged, model not called
```

Add an endpoint test that a title job still needs a valid key and user (401/403 without).

- [ ] **Step 2: Run them.** Expected: FAIL, modules missing
- [ ] **Step 3: Implement.**
  - `ChatMessage.content` becomes `str | list[dict] | None`. History passed to `agent_query` keeps today's limit of 8 messages and 4,000 characters each.
  - `run_task` sends the messages to the model unchanged, with `max_tokens=4096` because thinking shares that limit, and returns `final_text(...)`.
  - `standalone_question` runs only when an earlier assistant message exists. It removes image links, keeps up to 12,000 characters of the last answer and 2,000 of older messages, and uses temperature 0. Prompt: "Rewrite the user's last message as one complete question that makes sense without the conversation. Keep product names, versions and environment exactly. Do not answer it and do not add facts. If it is already complete, return it unchanged. Return only the question."
  - The rewritten question goes to `agent_query`. The activity log keeps what the user typed.
- [ ] **Step 4: Run** `tests/test_api tests/test_agent`. Expected: PASS
- [ ] **Step 5: Commit:** `feat: handle Open WebUI follow-ups, attachments and title jobs`

### Task 6: Put sources and diagrams in Open WebUI's form

**Files:**
- Modify: `src/api/openwebui.py`, `src/citations.py`, `src/config.py`
- Test: `tests/test_api/test_openwebui_answer.py`

**Interfaces:**
- Consumes: `_MARKER`, `citation_label` (`src/citations.py`); `inline_images(answer, images, url_field=...)`, `public_images` (`src/figures/presentation.py`); `image_bytes` (`src/figures/service.py`)
- Produces: `numbered_citations(answer: str, citations: list) -> str` in `src/citations.py`; `source_events(citations: list) -> list[dict]` and `async answer_parts(answer: str, citations: list, images: list[dict], groups: list[str], metadata_store) -> list[str]` in `src/api/openwebui.py`; `settings.openwebui_inline_diagrams: bool = False`, title "Send diagrams to Open WebUI"

- [ ] **Step 1: Write the failing tests**

```python
def test_numbers_match_the_source_order():
    assert numbered_citations('Up [E7]. Down [E2][E7].', [cite('E7'), cite('E2')]) == 'Up [1]. Down [2][1].'

def test_literal_brackets_do_not_become_sources():
    assert numbered_citations('Use interface [3] `x[1]` [E7].', [cite('E7')]) == r'Use interface \[3\] `x[1]` [1].'

def test_source_event_has_name_and_passage_but_no_address():
    c = cite('E7', filename='https://wiki.example/a', page=12, source_url='https://wiki.example/a', snippet='Each edge…')
    data = source_events([c])[0]['event']['data']
    assert data['source']['name'].startswith('wiki.example/a') and 'page 12' in data['source']['name']
    assert data['document'] == ['Each edge…']
    assert 'http' not in json.dumps(source_events([c]))

def test_two_passages_from_one_file_stay_two_sources():
    ids = [e['event']['data']['metadata'][0]['source'] for e in source_events([cite('E1'), cite('E2')])]
    assert len(set(ids)) == 2

async def test_each_diagram_is_one_part_after_its_paragraph(store):
    parts = await answer_parts('One [E1].\n\nTwo [E2].', [cite('E1', figure_id='f'), cite('E2')], [image('f', 'E1')], ['eng'], store)
    assert parts[0].strip() == 'One [1].'
    assert re.fullmatch(r'!\[[^\n]*\]\(data:image/png;base64,[A-Za-z0-9+/=]+\)', parts[1].strip())
    assert parts[2].strip() == 'Two [2].'

async def test_diagram_the_user_can_no_longer_read_is_left_out(store): ...   # groups=['other'] gives text only
async def test_setting_off_sends_no_image_data(store): ...                  # no 'data:image' in any part
```

- [ ] **Step 2: Run them.** Expected: FAIL, functions missing
- [ ] **Step 3: Implement.** Place diagrams with short placeholder addresses through `inline_images`, number the citations, split on the placeholders, and only then swap in the image data, so text handling never runs over megabytes of base64. With the setting off, use today's `present_answer` links. Remove a leading `http://` or `https://` from source names.
- [ ] **Step 4: Run** `tests/test_api tests/test_figures tests/test_generation`. Expected: PASS
- [ ] **Step 5: Commit:** `feat: present answers as Open WebUI sources and saved diagrams`

### Task 7: Stream the answer, showing progress

An answer can take two minutes. Open WebUI shows and saves `status` events, so engineers see what is happening.

**Files:**
- Create: `src/api/openwebui_stream.py`
- Modify: `src/api/routes_openai_compat.py`
- Test: `tests/test_api/test_openwebui_stream.py`

**Interfaces:**
- Consumes: `agent_query_streamed(..., step_callback=fn(name, detail=None))`; everything Tasks 5 and 6 produce
- Produces: `async stream_answer(*, question, conversation, groups, identity, headers, model) -> AsyncIterator[str]`, giving complete `data: …\n\n` lines

- [ ] **Step 1: Write the failing tests**

```python
def test_stream_order(client):
    kinds = [kind(e) for e in events(response)]
    assert kinds == ['role', 'status', 'status', 'status', 'source', 'source', 'text', 'diagram', 'text', 'status', 'stop', '[DONE]']

def test_status_wording(client):
    assert descriptions == ['Reading your question', 'Searching your documents', 'Writing and checking the answer', 'Done']
    assert [s['done'] for s in statuses] == [False, False, False, True]

async def test_quiet_periods_send_a_keepalive(): ...       # interval patched to 0.05 s, a slow answer gives ': keepalive'
async def test_stop_cancels_the_answer(): ...              # closing the iterator cancels the running query
async def test_failure_is_plain_and_logged(caplog): ...    # {'error': {'message': "Sauron couldn't answer that. Please try again."}}, no exception text
def test_other_streaming_apps_get_text_only(client): ...   # no X-Sauron-Task header: no 'event' items, sources written as text
def test_without_stream_nothing_changes(client): ...       # same JSON keys and answer text as before this branch
```

- [ ] **Step 2: Run them.** Expected: FAIL, `stream` is ignored
- [ ] **Step 3: Implement.** Run the query as a task feeding an `asyncio.Queue`; use `loop.call_soon_threadsafe` because steps can report from other threads. Show each stage as it *starts*: `cache_check` gives "Reading your question", `classify.done` gives "Searching your documents", `merge` gives "Writing and checking the answer"; ignore the rest. Send a keepalive comment every 15 seconds. Put answer warnings at the end as text, as today. Record activity through `query_activity_span`. Send `X-Accel-Buffering: no`.
- [ ] **Step 4: Run** the full suite in four parts. Expected: PASS
- [ ] **Step 5: Commit:** `feat: stream checked answers to Open WebUI with progress`

### Task 8: Setup guide, then prove it on the test servers

**Files:**
- Create: `docs/openwebui-model.md`
- Modify: `README.md` (one link), `docs/API_APPLICATIONS.md` (one link), the spec's results table

- [ ] **Step 1: Write the guide.** Connection address `http://<sauron>:8880/v1`, authentication **None**, and these headers:

```json
{"X-API-Key": "<application key>", "X-Sauron-Username": "{{USER_EMAIL}}", "X-Sauron-User-Groups": "{{USER_GROUPS}}", "X-Sauron-Task": "{{TASK}}", "X-OpenWebUI-Chat-Id": "{{CHAT_ID}}"}
```

  Also cover: giving engineers access to the model (new models are visible to administrators only); group names that match Sauron's exactly and contain no commas; `ENABLE_CHAT_RESPONSE_BASE64_IMAGE_URL_CONVERSION=true` before turning on "Send diagrams to Open WebUI"; and keeping the key on the Open WebUI server.
- [ ] **Step 2: Build the branch on the Sauron test server** as `sauron:dev` and switch its compose file to it, keeping the published image for rollback.
- [ ] **Step 3: User steps.** Create an application key in Sauron and paste it into the Open WebUI connection. Create an `engineering` group in Open WebUI with a non-admin test user. Upload the Visio file again, and use "Rebuild from uploaded documents" for the graph.
- [ ] **Step 4: Check with real documents, and record each result in the spec**
  - All 6 main Visio pages have pictures, and the graph rebuild finishes with no 401.
  - The three questions already asked in the playground, at thinking levels default, medium and low: time, sources, diagrams, and whether each answer is right. The user picks the level.
  - Progress messages show, sources open to the right passage, and each diagram sits after its paragraph.
  - Reopening the chat still shows everything.
  - "Explain step 2" works as a follow-up. The chat gets a sensible title without a document search.
  - The non-admin user sees Sauron. A user outside `engineering` gets nothing from these documents.
  - The browser sends no request to any other site while an answer is shown.
  - Stop ends the work on Sauron.
- [ ] **Step 5: Commit** the guide and results: `docs: explain how to add Sauron as an Open WebUI model`

## Not in this plan

- Blank icons (VM, Firewall, Key Vault) in converted Visio pages. The converter already left these out before the shadow fix.
- The documents panel, manager permissions and retiring the fork, which are steps 2 to 4 of the design.
- The 20 to 30 engineer questions. They are needed before this goes to the customer, and can be run through Task 8's setup once collected.
