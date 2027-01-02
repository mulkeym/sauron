# SAURON

**Structured Agentic Unified Retrieval Over Networks**

The all-seeing eye that finds everything in your documents.

SAURON is a self-hosted agentic RAG (Retrieval-Augmented Generation) system with document-level access control, multi-pass indexing, hybrid search, knowledge graph enrichment, and an admin UI. It integrates with any OpenAI-compatible LLM and embedding endpoint.

## Features

- **Hybrid Search** -- BM25 keyword + vector similarity with CrossEncoder reranking (LanceDB)
- **Multi-Pass Indexing** -- Documents stored at 4 chunk granularities (1K/2K/4K/8K chars)
- **Knowledge Graph** -- Category-aware entity/relationship extraction with LightRAG, 3D visualization, dataset and persona filtering
- **Agentic Pipeline** -- LangGraph orchestration with query classification, sub-task decomposition, and strategy selection
- **Single Sign-On** -- people use their company account (OpenID Connect: Keycloak, PingFederate, Microsoft Entra ID and others), and their company groups decide what they see
- **Chat Widgets** -- put a chat on another website with one line of code; each widget searches only its own datasets, with or without sign-in: see [the guide](docs/chat-widgets.md)
- **Your Own Branding** -- your name and your picture in place of Sauron's, on all pages and in all messages (**Settings → Branding**)
- **Document-Level RBAC** -- ACL group filtering enforced at the search layer, per-dataset isolation
- **Web Crawler** -- Multi-page crawling with Playwright fallback for bot-protected sites, auto-downloads PDFs/DOCX/PPTX
- **Dataset Workspaces** -- Organize documents, connectors, and queries by project with filtering across the UI
- **Native MCP Server** -- Streamable HTTP tools for OpenWebUI and other MCP clients at `/mcp`
- **Control panel** -- how long answers take, how many are complete, have gaps or fail and why; documents and datasets, reading queue, playground, knowledge graph, web connectors
- **Progress while you wait** -- Open WebUI shows each step and the draft as it is written, the Playground each step with its time. The answer itself appears once its quotes and sources are checked
- **OpenAI-Compatible API** -- Drop-in `/v1/chat/completions` endpoint with citations
- **Application API Keys** -- DB-backed multi-app service credentials (hashed, revocable) for backends that call SAURON
- **Docker Ready** -- Multi-stage build with health checks; CI publishes to `ghcr.io/mulkeym/sauron`

## Architecture

```
                         +------------------+
                         |   User / Client  |
                         +--------+---------+
                                  |
              +-------------------+-------------------+
              |                   |                   |
     +--------v-------+  +-------v--------+  +-------v--------+
     |   Admin UI     |  |   REST API     |  |  Native MCP    |
     |   :8080/admin  |  |   :8080/api    |  |   :8080/mcp    |
     +--------+-------+  +-------+--------+  +-------+--------+
              |                   |                   |
              +-------------------+-------------------+
                                  |
                    +-------------v--------------+
                    |     Agent Graph (LangGraph) |
                    |                             |
                    |  1. Classify Query           |
                    |  2. Retrieve (strategy)      |
                    |  3. Enrich (knowledge graph) |
                    |  4. Synthesize (LLM)         |
                    +--+----------+----------+----+
                       |          |          |
              +--------v--+  +---v------+  +v-----------+
              | LanceDB   |  | Metadata |  | LLM / Embed|
              | (vectors) |  | (SQLite) |  | (external) |
              +-----------+  +----------+  +------------+
```

## Query Pipeline

When a user asks a question, SAURON runs a 4-step agent pipeline:

### Step 1: Classify

The LLM analyzes the question and selects a retrieval strategy:

| Strategy | When | Example |
|----------|------|---------|
| `lookup`, `sweep` | Anything the documents say, from one fact to a long list | "What does policy 4.2 say?", "What contracts did the army award?" |
| `analytical` | Numbers, aggregations | "What was Q3 revenue?" |
| `cross_reference` | Compare across sources | "Does spending comply with policy?" |
| `temporal` | Time-based | "What changed last month?" |
| `metadata` | About the files themselves | "Which files are available?" |

The classifier also decomposes complex questions into **sub-tasks** that are searched in parallel.

### Step 2: Retrieve

Questions about what the documents say all get the same search, however they are worded:

1. The closest passages are collected, by meaning and by keywords.
2. The reranker puts them in order.
3. The LLM checks them from the top, in small batches, and keeps those with something for the answer. It goes on until nothing more fits.
4. If useful passages came from far down, twice as many are collected, and so on.

So a single fact takes a few dozen passages, and a long list as many as it needs. There is no fixed number of passages that
would cut a list short, and the whole library is never read for one question. See [what can limit an answer](docs/answer-limits.md).

| Strategy | Search |
|----------|--------|
| Lookup, sweep, temporal | As above, together with a query of the stored tables if one of them fits |
| Analytical | LLM generates SQL, executes against the stored tables. As above if no table fits |
| Cross-reference | Every part of the comparison is searched on its own, at the same time |

### Step 3: Enrich

If the knowledge graph has entities, SAURON:
1. Extracts key entities from the question via LLM
2. Traverses the graph (depth=2) to find connected entities and relationships
3. Adds a synthetic "Knowledge Graph Context" chunk to the results
4. Pulls additional document chunks where graph entities were mentioned

This finds documents that vector search alone would miss.

### Step 4: Synthesize

The LLM generates a cited answer from all retrieved context:
1. Score-based filtering removes low-relevance chunks (no LLM call needed)
2. Context is built with source filenames for citation
3. LLM generates the answer (supports streaming via SSE)
4. Reasoning artifacts from thinking models are stripped
5. Citations are deduplicated to one per source document

## Multi-Pass Indexing

Every document is chunked and embedded at 4 granularities:

| Tier | Size | Overlap | Purpose |
|------|------|---------|---------|
| Small | 1,024 chars | 100 | Precise entity mentions |
| Medium | 2,048 chars | 200 | Balanced (the search for an answer, entity extraction) |
| Large | 4,096 chars | 400 | Full paragraphs |
| XLarge | 8,192 chars | 800 | Complete sections |

Each search query targets one tier, avoiding duplicate content across tiers.

## Hybrid Search Engine

SAURON uses LanceDB with three search tiers:

1. **Semantic search** -- vector similarity (dense embeddings)
2. **Hybrid search** -- semantic + BM25 keyword matching with RRF fusion
3. **Hybrid + reranker** -- a second model puts the results in order by how well they fit the question

The embedding model and the reranker are built in and need no GPU. Both can also run on a server of your own: see
[models for finding passages](docs/models.md).

ACL filtering is enforced at the database level using `array_has_any()` on the `acl_groups` field.

**Window expansion** pulls neighboring chunks from the same document and tier after initial search, recovering context that chunking split apart.

## Knowledge Graph

Entity extraction is **category-aware** -- the extraction prompt adapts based on the document's category:

| Category | Entity Focus |
|----------|-------------|
| Contracts | Contractors, agencies, contract numbers, award amounts, locations |
| Budget/Finance | Budget items, fiscal years, programs, obligations |
| IT Policies | Systems, compliance frameworks, security controls |
| HIPAA | PHI/PII data types, safeguards, breach procedures |
| Meeting Notes | Attendees, action items, decisions, deadlines |

Entities are deduplicated at ingestion time with 3-tier matching (exact, case-insensitive, normalized). The reconciler can auto-merge high-confidence duplicates via LLM comparison.

Graph traversal uses SQL queries against the entity/relationship tables, not graph databases.

The knowledge graph explorer offers two renderers selectable via a dropdown:
- **Cosmos (GPU)** -- GPU-accelerated 2D force graph via cosmos.gl, handles thousands of nodes smoothly. Click a node to highlight its connections (neighbors glow, connected links turn white, everything else dims).
- **3D Force Graph** -- WebGL 3D visualization with particle effects, camera rotation, and link animations.

## Ingestion Pipeline

File parsing, PDF tables, OCR and figure extraction run in disposable subprocesses
inside the same container. A native parser crash fails that upload while the API
continues serving. See [extraction isolation and limits](docs/ingestion-isolation.md).

```
Parse -> Categorize -> Generate Summary -> Chunk (4 tiers) -> Embed -> Store -> Extract Entities
```

- **Parse**: PDF, DOCX, PPTX, XLSX, CSV, Markdown, plain text, meeting transcripts
- **Categorize**: LLM matches against existing categories or proposes new ones
- **Extract Metadata**: LLM extracts structured metadata (entities, people, organizations, locations, dates, amounts, identifiers, topics, procedures, action items, key facts) and a summary in a single call
- **Chunk**: 4 tiers stored in parallel, plus a dedicated summary embedding per document
- **Embed**: Batch or individual via OpenAI-compatible API
- **Store**: LanceDB with FTS index, scalar indexes on doc_id and acl_groups
- **Extract**: Category-aware entity/relationship extraction with knowledge graph building

The async ingestion queue shows live progress with entity/relationship counts.

## Document Metadata

Every document gets structured metadata extracted at ingestion time via a single LLM call:

- **summary** -- 2-4 sentence document overview (also embedded as a searchable vector)
- **entities, people, organizations, locations** -- named entities
- **dates, amounts, identifiers** -- structured data points
- **topics, procedures, action_items, key_facts** -- semantic content

It answers questions about the files themselves, such as which ones there are or which are from March. Existing documents can be backfilled from Settings.

## Adaptive Retrieval

SAURON learns from past queries to improve future retrieval accuracy:

- **Relevance Feedback** -- after each query, logs which documents were cited, relevant, or irrelevant. Similar future queries boost useful docs and exclude irrelevant ones (~50% speed improvement on repeated patterns)
- **Pseudo-Relevance Feedback (PRF)** -- expands queries using key terms from top initial results (organizations, identifiers, topics). Improves first-time query recall without needing history
- **Strategy Memory** -- learns which retrieval strategy works best for each query pattern. Tracks precision per pattern over time
- **Decay** -- feedback older than 90 days loses weight, preventing stale patterns from dominating
- **Overview and Questions** -- the control panel shows the result, the time of each step and the sources of every question, for the Playground, the API and Open WebUI. **Settings → Maintenance** shows what was learned from questions

## Web Crawler

SAURON can crawl websites and automatically ingest their content:

- **Multi-page crawling** with configurable depth (0-3 levels), URL pattern filtering, and max page limits
- **Multiple seed URLs** per connector -- a base URL plus additional URLs, all crawled at depth 0
- **File detection** -- automatically downloads linked PDFs, DOCX, PPTX, XLSX, and other file types
- **Playwright fallback** -- sites behind bot protection (Akamai, Cloudflare) are fetched with a headless Chromium browser; file downloads use in-page `fetch()` to carry session cookies
- **Content dedup** -- SHA-256 hashing prevents re-ingesting unchanged pages
- **Live progress** -- active crawl status (pages found/ingested, current URL) shown on the Queue page
- **Dataset assignment** -- crawled content is tagged with the connector's dataset and ACL groups

## Dataset Workspaces

Documents and connectors can be organized into **datasets** (projects/workspaces):

- Each dataset has a page for its name, description, groups, documents, uploads and on/off switch. See [the dataset guide](docs/datasets.md)
- A dataset's groups decide who can use its documents and the tables in them. A document can have its own groups instead
- Its managing groups decide who can add, replace and delete files from Open WebUI, on the page [My documents](docs/my-documents.md)
- A dataset that is off is left out of every answer and search
- A dataset can be opened to everyone, for [chat widgets](docs/chat-widgets.md) without sign-in
- The **Knowledge Graph** can be filtered by dataset (server-side entity filtering via document tracing)
- The **Playground** can be scoped to a dataset (restricts vector search to the dataset's documents via `doc_id IN` filtering)
- Filtering composes with persona/ACL filtering using intersection (AND) semantics

## Document-Level RBAC

Every document has an `acl_groups` field (e.g., `["finance", "executives"]`). When a user searches:

- Their groups are checked against each document's ACL
- `"ALL"` bypasses filtering (admin access)
- Filtering happens at the database level (LanceDB `array_has_any`)
- MCP tools use the authenticated caller's groups; they never default to `["ALL"]`
- OpenWebUI-forwarded `ALL` membership is removed unless an operator explicitly enables it

ACL groups can be set during upload or inherited from the document's category.

### Text of Word files

Everything a Word file shows is read once and in its order: paragraphs, tables, content controls, text boxes, fields, foot and endnotes (after the text they belong to), formulas, SmartArt, charts, and headers and footers. Tracked insertions count as accepted; deleted text, comments and the prompts of empty controls are left out. In a table, an empty cell keeps its column, and a merged cell counts for each column and row it covers. Not read: the automatic numbers of lists and headings, and the lines between shapes drawn in Word. A note of the document names inserted files, notes, charts and diagrams that can't be read.

### Embedded figures (images in PDFs, Word, PowerPoint, Excel)

When `FIGURE_EXTRACTION_ENABLED=true` (default), ingest also extracts embedded images from:

| Format | Image sources |
|--------|----------------|
| **PDF** | Embedded images with page bounds + full-page render for text-sparse pages |
| **Word (.docx)** | Pictures at their paragraph/table anchors, in the current and the older format, and previews of embedded objects; then those of page headers, footers, notes and diagrams |
| **Excel (.xlsx/.xlsm)** | Sheet drawings + `xl/media/*` |
| **PowerPoint (.pptx)** | Slide-positioned pictures, also in placeholders, filled shapes and embedded objects, with captions, neighboring text, speaker notes, tables, and chart data; then slide backgrounds and diagrams. Pictures of the slide template are left out |

For each region the pipeline:

1. Runs **OCR** (Tesseract) and classifies: table / network / process / text / other
2. Applies a strategy (vision + Phase-A OCR identifier merge when useful):
   - **table** — markdown grid → DuckDB path
   - **network** / **process** — structured diagram description
   - **text_scan** — OCR only (linear prose)
3. For Word, PowerPoint, and digital PDFs, passes section/slide context, captions, and neighboring text to vision as disambiguating context
4. Merges figure prose into the text stream **before** multi-tier chunking
5. Stores a dedicated figure chunk with its locator and local context
6. Feeds the **same enriched text** to LightRAG (PDF/DOCX/PPTX; Excel figures only when present)

Drawings pasted into Office files as EMF are turned into PNG first (see [EMF](docs/emf.md)). A picture that can't be read, for example in the WMF format, or that is only linked is named in the notes of the document. Pictures without a place in the text, such as those of a page header, are added at the end.

Word figure descriptions are inserted at the original drawing anchor in the derived indexing text; the uploaded `.docx` itself is not modified. PowerPoint descriptions are inserted at the picture's visual position on its slide; slide text, speaker notes, native tables, and chart categories/series remain searchable, while the uploaded `.pptx` is unchanged. Digital PDF figures are ordered against positioned text lines using their page bounding boxes. Scanned/full-page PDF renders retain page-level placement because no smaller reliable source anchor exists. Repeated image bytes are analyzed once but retain every occurrence and section/slide context. Figure-derived citations include page or slide, figure ID, section, and caption when available. Excel cell tables stay on the DuckDB path; chart/screenshot images get figure strategies and optional KG on that figure text only.

Requires the `tesseract` binary and a multimodal-capable model on `VLLM_BASE_URL`. Failures are fail-open.

### Managing groups, test users, and application API keys

**Settings → Single sign-on** lets people sign in with their company account, and maps the groups of the company to those of Sauron: see [the guide](docs/single-sign-on.md). **Settings → Groups** lists Sauron's groups, which company groups lead to each, and what uses it. New installations start without any group.

**Settings → Security** includes:

- **Playground Personas** — create/edit lab test users (Mike, Bob, …) and their group memberships (not production auth)
- **Programs and their API keys** — named service clients (demo apps, OpenWebUI, MCP gateways). Keys are stored **hashed**; the full secret is shown **once** on create. Revoke or deactivate per app without redeploying.

The Playground and Knowledge Graph “act as / view as” dropdowns load from personas. If imported documents use groups no persona holds, the UI warns and offers to add those groups to Alice (or you can use **Other groups** in the Playground).

#### API authentication (apps calling SAURON)

Every service endpoint requires an application API key, including
`/api/v1/auth/token`, `/api/health`, `/v1/models`, `/docs`, `/redoc`, and
`/openapi.json`. Missing or invalid keys return **403** before the endpoint
runs. New routes are protected automatically.

Administrators sign in with their company account
([single sign-on](docs/single-sign-on.md)) or with the emergency account, which
has a password. All `/admin` pages and `/admin/api/*` actions require an admin
session; application API keys do not grant administrator access. Unauthenticated
admin API requests return **401**. Only the start page (`/`), the pages to sign in (`/admin/login`,
`/admin/emergency`, `/admin/sign-in/<service>`, `/admin/signed-in`) and read-only
`/admin/static/*` assets are public. Browser CORS preflight responses do not
grant access to the subsequent request.

Create a key under **Settings → Security → Programs and their API keys**, or set a
unique `API_KEYS` bootstrap value. New installs have no built-in development
key. When upgrading, replace any previously configured `dev-key-1` / `dev-key-2`
values and revoke their imported keys under Security.

Document/query REST routes continue to require **both**:

| Header | Purpose |
|--------|---------|
| `X-API-Key` | Service credential — application key from Security (or legacy `API_KEYS` env during migration) |
| `Authorization: Bearer <JWT>` | User identity + **ACL groups** for document filtering |

OpenAI-compatible `/v1/*` routes also accept an application key in
`Authorization: Bearer <application-key>`. A user JWT alone never substitutes
for the API key. With a user JWT, also send `X-API-Key` to retain user ACLs.
Native MCP still requires both an application key and its existing user identity.

Mint a JWT using a trusted application key. This endpoint accepts any name and
groups that the program sends, so whoever has an application key can read
everything. Give keys only to programs that you trust:

```bash
curl -s -X POST http://localhost:8080/api/v1/auth/token \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <your-app-key>" \
  -d '{"username":"alice","password":"demo","groups":["finance","executives"]}'
```

Then query (sync or async):

```bash
curl -s -X POST http://localhost:8080/api/v1/query/async \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <your-app-key>" \
  -H "Authorization: Bearer <jwt>" \
  -d '{"question":"What is the expense policy?"}'

# Optional: skip the query cache (force a full retrieval)
# -d '{"question":"...","skip_cache":true}'

# List the datasets you can read (can_manage says which you may change), and upload into one.
# Uploading takes one of its managing groups: see docs/my-documents.md
curl -s http://localhost:8080/api/v1/datasets \
  -H "X-API-Key: <your-app-key>" -H "Authorization: Bearer <jwt>"

curl -s -X POST http://localhost:8080/api/v1/ingest/async \
  -H "X-API-Key: <your-app-key>" -H "Authorization: Bearer <jwt>" \
  -F "file=@./doc.pdf" -F "dataset_id=1"

# Follow uploads: your own, and those shared with your groups
curl -s http://localhost:8080/api/v1/ingest/queue \
  -H "X-API-Key: <your-app-key>" -H "Authorization: Bearer <jwt>"
```

**CORS:** SAURON allows browser origins on `localhost` / `127.0.0.1` for local demos. Production front-ends should call SAURON only from a **backend** (BFF), not the browser—use a dedicated application API key per client.

**Health checks:** `/api/health` requires `X-API-Key`. The bundled Docker and
Helm probes use the public `/admin/login` page to check HTTP readiness without
embedding credentials. Update any custom unauthenticated `/api/health` probes
when upgrading. Browser admin requests must remain same-origin; reverse proxies
must preserve the public Host and correctly forward the request scheme.

See [docs/API_APPLICATIONS.md](docs/API_APPLICATIONS.md) for multi-app key management.

## Backup & Restore

A single `.tar.gz` backup file contains everything needed to transport SAURON to another host:

- **metadata.db** -- all documents, categories, datasets, connectors, entities, relationships
- **lancedb/** -- vector embeddings and search indexes
- **lightrag/** -- knowledge graph (GraphML + JSON stores)
- **.env** -- configuration and secrets

Create and download backups from the **Settings** page. Restore by uploading a backup file -- current data is saved to `data.pre-restore/` before overwriting. Temp files (`_transactions/`, SQLite WAL, `.DS_Store`) are excluded to keep backups lean.

## MCP Server

SAURON exposes tools via the Model Context Protocol for integration with OpenWebUI, Claude Code, and other AI agents:

| Tool | Purpose |
|------|---------|
| `tool_answer_from_documents` | **Primary** -- answers any question with full RAG pipeline |
| `tool_summarize_topic` | Summarize a topic across all documents |
| `tool_compare` | Compare two items, policies, or topics |
| `tool_search_documents` | Low-level snippet search |
| `tool_query_database` | Text-to-SQL against registered databases |
| `tool_lookup_document` | Read full document content |
| `tool_list_documents` | Browse documents by category |
| `tool_search_knowledge_graph` | Find entity relationships |
| `tool_search_meetings` | Search meeting transcripts by speaker/topic |

The previous `tool_ask` name remains callable for compatibility but is hidden
from tool discovery. Use `tool_answer_from_documents(question="<user request>")`
for new integrations.

Sauron uses native **Streamable HTTP** for MCP at `/mcp` on port 8080. See
[`docs/MCP_OPENAPI_SETUP.md`](docs/MCP_OPENAPI_SETUP.md) for the authenticated
OpenWebUI configuration.

The MCP endpoint runs inside the existing FastAPI/Uvicorn process:

| Interface | Path | Container port |
|-----------|------|----------------|
| Admin UI | `/admin` | 8080 |
| REST API | `/api`, `/api/v1` | 8080 |
| OpenAI-compatible API | `/v1` | 8080 |
| Native MCP | `/mcp` | 8080 |

No `mcpo` process, MCP sidecar, second service, or ports 8090/8091 are needed.
MCP is configured as stateless Streamable HTTP so it can operate behind the
existing Run:AI/Knative HTTPS route without session affinity.

### MCP authentication and ACLs

OpenWebUI is the MCP client: users log into OpenWebUI, and OpenWebUI
forwards the current user on each `/mcp` call. Configure these custom
headers on the OpenWebUI MCP connection: `X-API-Key`,
`X-Sauron-Username` (`{{USER_EMAIL}}`), `X-Sauron-User-Groups`
(`{{USER_GROUPS}}`). You do not mint a Sauron token per OpenWebUI user.
Details:
[docs/MCP_OPENAPI_SETUP.md](docs/MCP_OPENAPI_SETUP.md#how-openwebui-authenticates-to-sauron-mcp).

| Client | User identity | ACL source |
|--------|---------------|------------|
| OpenWebUI | `X-Sauron-Username` (`{{USER_EMAIL}}`) | `X-Sauron-User-Groups` |
| OpenWebUI with optional signed forwarding | `X-OpenWebUI-User-Jwt` | `X-Sauron-User-Groups` |
| Direct Sauron client | `Authorization: Bearer <sauron-jwt>` | Signed `groups` claim |
| OpenWebUI with the person's own sign-in | `Authorization: Bearer <their access token>` | Their company groups, as mapped in Sauron |

OpenWebUI's own session token must not be sent as `Authorization: Bearer`. The
access token of the person's company account can be, and can be required: see
[chats in Open WebUI](docs/single-sign-on.md#chats-in-open-webui).

**Trust OpenWebUI user headers** defaults to enabled and can be changed in
**Settings → All Settings**. Previously configured `X-OpenWebUI-User-Name`
connectors remain supported. Supplied JWTs must validate; no shared JWT secret
is needed when using only the username/group headers.

## Control panel

**Settings → Answer Profiles** provides editable answer and routing instructions,
retrieval depth, clarification/evidence policies, isolated draft previews, and
published revisions with rollback. Profiles persist in the existing data volume.
See [the answer-profile guide](docs/answer-profiles.md) for the workflow and limits.

| Page | Purpose |
|------|---------|
| Overview | What happens right now (model server, running questions, files, disk), and for 1 to 90 days: how many questions got an answer, had gaps or failed, why, how long answers take and where the time goes |
| Questions | Every question with its result, time per step, sources and notes. Questions and user names are deleted after 90 days (**Settings → System**, `QUESTION_HISTORY_DAYS`, 0 keeps them) |
| Documents | Upload, edit category/ACL, bulk select/delete, sortable columns |
| Datasets | Choose who can use each dataset, turn it on or off, and upload, move or delete its documents |
| Widgets | Chats for other websites: which datasets they search, who can use them and from where, their limits and look, and the code to paste. See [the widget guide](docs/chat-widgets.md) |
| Settings → Branding | Your own name (up to 40 characters), a line under it, and a picture in place of the eye (PNG, JPEG or WebP, up to 20 MB). Zoom and move the picture to choose the part that is shown; it is made smaller by itself, and another part can be chosen later. They show at once in the control panel, when signing in, in My documents, in widgets, in messages and as the name of the model in Open WebUI. Technical names stay: addresses, headers, variables, the model's id `sauron`, backups and logs. `BRAND_NAME` and `BRAND_LINE` set the texts too; the control panel wins. The picture is kept in `data/branding` |
| Connectors | Web crawler configuration with inline editing, additional URLs, crawl-now button |
| Reading queue | Live ingestion progress with entity/relationship counts and active crawl status |
| Categories | Create, edit, manage document categories with NARA GRS mapping |
| Proposed categories | Accept or reject categories that Sauron proposes for new documents |
| Playground | Query testing with step trace, validated answers, dataset and persona filters |
| Knowledge Graph | GPU-accelerated (cosmos.gl) or 3D entity visualization with dataset, persona, and type filtering; click-to-highlight connections. Decide here on names that may mean the same thing |
| Settings | Endpoints of the LLM, embedding model and reranker (incl. ignore SSL cert errors for private CAs), Single sign-on and the emergency account, Groups, Security (test users, application API keys), backup & restore |
| Audit Log | JSONL audit trail of all operations, who signed in, and changes of access |

## Quick Start

### Local Development

```bash
# Clone and setup
git clone https://github.com/mulkeym/sauron.git
cd sauron
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -c constraints-security.txt
# For the tests: pip install -r requirements-test.txt && python -m pytest

# Configure
cp .env.example .env
# Edit .env with your LLM and embedding server URLs

# Run
uvicorn src.main:app --host 0.0.0.0 --port 8080 --timeout-keep-alive 330

# Native MCP is mounted automatically at http://localhost:8080/mcp
```

### Docker

**Build locally** (compose builds from the Dockerfile):

```bash
cp .env.example .env
# Edit .env with your LLM and embedding server URLs

docker compose up -d
```

**Corporate MITM / SSL errors during `docker compose build` (PyPI):**

1. Put your TLS inspection CA at `certs/Trusted_Root_CAs.pem`
2. Compose passes pip `--trusted-host` for public PyPI hosts (see `x-sauron-build`)
3. Optional proxy / private PyPI in `.env`:

```bash
# HTTP_PROXY=http://proxy.example:8080
# HTTPS_PROXY=http://proxy.example:8080
# PIP_INDEX_URL=https://pypi.internal.example/simple
# PIP_TRUSTED_HOST=pypi.internal.example files.internal.example
# TORCH_CPU_INDEX=https://pypi.internal.example/simple
# SAURON_PREFETCH_INSECURE_SSL=0  # default; enterprise CA remains verified
```

```bash
docker compose build --no-cache
docker compose up -d
```

Confirm in the build log: `certs/ contents:` lists `Trusted_Root_CAs.pem`,
`pip trusted-host args:` includes your hosts, and
`prefetch_hf_models: ALL models baked successfully`.

### Hugging Face models baked at build time

The image **must** download these during `docker build` / `compose build` so
runtime never calls Hugging Face:

| Model | Purpose |
|-------|---------|
| `nomic-ai/nomic-embed-text-v1` | Local embeddings |
| `nomic-ai/nomic-bert-2048` | Program code that the embedding model runs |
| `cross-encoder/ms-marco-MiniLM-L-6-v2` | App reranker |
| `cross-encoder/ms-marco-TinyBERT-L-6` | LanceDB CrossEncoder default |
| `unstructuredio/yolo_x_layout` | PDF hi_res layout (YOLOX) |
| `microsoft/table-transformer-structure-recognition` | PDF tables |

`docker/models.json` fixes the version of each model and names the files to
download. A model of your own (`EMBEDDING_MODEL_NAME` or `RERANK_MODEL` as a
build argument) should be added there, together with the repository of its
program code if that is a separate one (`auto_map` in its `config.json`).
Otherwise the build takes the newest version of both, and says so in the log.

**Artifactory / corporate HF proxy** (recommended on work networks): set in `.env`
before `docker compose build`:

```bash
HF_ENDPOINT=https://artifactory.example.com/artifactory/api/huggingfaceml/huggingface-remote
HF_TOKEN=your-token
SAURON_PREFETCH_INSECURE_SSL=0   # enterprise CA verification stays enabled
```

`huggingface_hub` honors `HF_ENDPOINT` + `HF_TOKEN` during the bake step. After
models are in the image, runtime stays offline (`HF_HUB_OFFLINE=1`) and needs no
token. Compose passes `HF_TOKEN` (from `.env` or the shell) to the build as a
BuildKit secret, so it is never stored in image layers, history or provenance.
Without Compose: `docker buildx build --secret id=hf_token,env=HF_TOKEN .`
In CI, set the optional `HF_TOKEN` repository secret.

If the hub is fully unreachable, fill `hf-cache/` on a connected machine and
copy it over before the build. It needs the versions in `docker/models.json`:

```bash
pip install huggingface_hub
python - <<'PY'
import json
from huggingface_hub import snapshot_download
for model in json.load(open("docker/models.json")):
    snapshot_download(model["repo"], revision=model["revision"],
                      allow_patterns=model["files"], cache_dir="hf-cache/hub")
PY
```

**Or pull the CI image** (published by GitHub Actions on every push to `master` and on `v*` tags):

```bash
docker pull ghcr.io/mulkeym/sauron:latest
# Tags also include sha-<short> and release versions (e.g. 1.0.0 from tag v1.0.0)
```

The Python environment and offline model caches are emitted as deterministic
overlay layers capped at 850 MB of uncompressed file payload. After publishing,
CI reads the linux/amd64 OCI manifest from GHCR and fails the workflow if any
compressed layer is 1,000,000,000 bytes or larger. This improves pull retries
and extraction behavior; it does not reduce the image's total size.

### Container image and security

- **Base:** [Wolfi](https://github.com/wolfi-dev) (`cgr.dev/chainguard/wolfi-base`,
  glibc, continuously patched) with Python 3.13, pinned by digest via the
  `WOLFI_IMAGE` build arg; the runtime stage runs `apk upgrade`. That doesn't
  update the base's own OpenSSL and glibc, so the weekly pull request raises the
  digest. Mirror the base image for air-gapped builds.
- **Source-built Python packages:** `pikepdf` and OpenCV are compiled against
  Wolfi's patched libraries (`docker/source-built-wheels.txt`), because their
  PyPI wheels bundle outdated native copies (libjpeg-turbo 1.5.3; OpenSSL 1.1.1k,
  FFmpeg, Qt 5). OpenCV is headless, with no video backends or DNN module; it
  replaces the `opencv-python` wheel that `unstructured-inference` requests.
- **Native renderers:** Wolfi does not package Inkscape (EMF) or libvisio
  (`vsd2xhtml`), so the Dockerfile's `native-tools` stage builds them, the
  gtkmm-3 stack and DejaVu fonts from SHA-256-pinned sources
  (`docker/native-sources.sha256`). A cold build compiles for roughly an hour;
  later builds reuse the cached stage. Scanners do not find these components.
  The inventory lists them, but their upstream releases have to be watched by hand.
- **Control panel:** its scripts and styles are part of Sauron
  (`src/admin/static/vendor`, with versions, checksums and licenses), so it
  works on a network without internet access. Only the API reference pages
  `/docs` and `/redoc` still load their scripts from public servers.
- **Non-root:** the container runs as uid/gid `65532` (`nonroot`). Models live
  read-only under `/opt/models`; only `/app/data`, `/tmp` and `$HOME` are
  writable. With Compose, the one-shot `data-permissions` service re-owns a
  volume written by an older (root) image on the first `docker compose up`;
  the `api` service drops all Linux capabilities. Without Compose, re-own the
  volume once:
  `docker run --rm --user 0 -v VOLUME:/app/data --entrypoint chown IMAGE -R 65532:65532 /app/data`.
  The Helm chart sets the matching non-root security context and `fsGroup`.
- **Vulnerability gate:** CI scans with Trivy and Grype (which also fingerprints
  native libraries inside Python wheels), stores both full reports, and refuses
  to publish an image with any Critical/High finding that has a fix available.
  The runtime check also fails on outdated libraries bundled in wheels. See
  [docs/CERBERUS_REMEDIATION_2026-09.md](docs/CERBERUS_REMEDIATION_2026-09.md).

Kubernetes / Run:ai: use the Helm chart under [`charts/sauron`](charts/sauron) (defaults to the GHCR image). For a cluster managed by Rancher, there is a [step-by-step guide](docs/rancher.md).

Services:
- **API + Admin UI + native MCP**: http://localhost:8080 (`/mcp` for MCP)

### OpenWebUI Integration

**For chatting with documents, use [Sauron as a model in Open WebUI](docs/openwebui-model.md).** People see
Sauron's checked answer with its sources and diagrams, on a standard Open WebUI install. The MCP connection below
suits people who want Open WebUI's own model to use Sauron as one of several tools. People who look after documents
manage them from the same chat: see [My documents](docs/my-documents.md).

To connect with an **API key, username, and groups without a shared JWT secret**,
check **Trust OpenWebUI user headers** in Sauron's **Settings -> All Settings** (enabled by default)
(or set `MCP_OPENWEBUI_TRUST_HEADERS=true`). In OpenWebUI, use MCP Streamable
HTTP at `/mcp`, Authentication **None**, and these connection headers:

```json
{
  "X-API-Key": "<dedicated-sauron-application-key>",
  "X-Sauron-Username": "{{USER_EMAIL}}",
  "X-Sauron-User-Groups": "{{USER_GROUPS}}"
}
```

This mode trusts the API-key holder to supply the user's identity and groups.
It needs no OpenWebUI forwarding environment variables. Leave OpenWebUI's JWT
forwarding secret unset; supplied signed tokens are still validated. The setting
also applies to `/v1/chat/completions`. The Docker setup helper accepts
`--identity-mode headers` for this configuration.

For the **signed identity** alternative:

Use OpenWebUI 0.9.6 or newer and configure these environment variables on the
OpenWebUI deployment:

```bash
ENABLE_FORWARD_USER_INFO_HEADERS=true
FORWARD_USER_INFO_HEADER_JWT_SECRET=<shared-random-secret>
WEBUI_SECRET_KEY=<persistent-openwebui-secret>
```

Configure the same identity secret on Sauron:

```bash
MCP_ENABLED=true
MCP_PATH=/mcp
MCP_STATELESS_HTTP=true
MCP_OPENWEBUI_JWT_SECRET=<same-shared-random-secret>
MCP_OPENWEBUI_GROUPS_HEADER=X-Sauron-User-Groups
MCP_OPENWEBUI_ALLOW_ALL_GROUP=false
```

Restart both deployments after changing environment variables. Then create an
OpenWebUI server under **Admin Settings -> External Tools**:

| Setting | Value |
|---------|-------|
| Type | MCP (Streamable HTTP) |
| URL | `https://<sauron-host>/mcp` |
| Authentication | None |

Add these custom headers to that connection:

```json
{
  "X-API-Key": "<dedicated-sauron-application-key>",
  "X-Sauron-User-Groups": "{{USER_GROUPS}}"
}
```

OpenWebUI group names must exactly match Sauron document ACL group names. Grant
the tool connection only to approved OpenWebUI users/groups, keep the
application key server-side, and test with two users in different groups before
production. Full setup and Run:AI/Knative notes are in
[`docs/MCP_OPENAPI_SETUP.md`](docs/MCP_OPENAPI_SETUP.md).

For a Docker deployment, use `openwebui.sh` to start the OpenWebUI container.
OpenWebUI v0.11 and newer can use
`scripts/configure_openwebui_sauron_mcp.sh` to configure the native MCP
connection. The setup guide documents the required environment file and script
options.

## Library versions and updates

The image contains exactly what these lists name. The build checks every file
against its checksum, so two builds of the same code get the same libraries.

| File | Content |
|------|---------|
| `requirements.txt` | The libraries Sauron wants, and which versions it accepts. Edit this one. |
| `requirements.lock.txt` | The exact versions in the image, with checksums. Written by `scripts/lock_libraries.sh`. |
| `requirements-test.txt`, `requirements-test.lock.txt` | The test tools. They are not in the image. |
| `docker/install-tools.txt` | pip and setuptools for the build. Also written by the script. |
| `docker/source-built-wheels.txt`, `docker/native-sources.sha256` | What the build compiles from source. |
| `docker/models.json` | The AI models: their versions and the files to download. |

**Add or change a library:** edit `requirements.txt`, run
`scripts/lock_libraries.sh` and commit the changed lists. The other versions
stay as they are. `scripts/lock_libraries.sh --upgrade` takes the newest
versions that `requirements.txt` accepts, and
`scripts/lock_libraries.sh --upgrade-package NAME` does that for one library.

System packages are not on a list. A build takes the newest ones from Wolfi,
unless it reuses its cache: a manual run of the "Docker" workflow never does, and
on your own computer `docker compose build --no-cache` does the same. glibc,
OpenSSL and zlib come with the base image, which is fixed in the `Dockerfile`
and raised by `scripts/raise_base_image.sh`.

### Staying up to date

Fixed versions grow old, so two scheduled workflows look after them:

- **Update libraries** (Mondays) opens a pull request with the newest accepted
  versions and the newest base image, and starts a test build for it. It also
  names the libraries that `requirements.txt` keeps on an older version. Merging
  is up to you.
- **Check published image** (daily) scans the published `latest` image. If a
  Critical or High finding has a fix, it renews that pull request at once, and
  the run fails and says what to do, so that GitHub notifies you.

What you need to know:

- An update reaches a server only when its image is replaced.
- The pull request needs the repository setting **Settings → Actions → General →
  Allow GitHub Actions to create and approve pull requests**.
- GitHub switches off scheduled workflows in a public repository after 60 days
  without activity. Switch them on again under **Actions**.
- What the build compiles from source (pikepdf, OpenCV, Inkscape, libvisio) is
  only raised by hand.
- The models are only changed by hand too. After a change of the embedding model,
  Sauron computes all vectors again at its next start, see [docs/models.md](docs/models.md).

Every build also uploads an inventory of the image (CycloneDX,
`sauron-inventory.cdx.json`, with the scan reports of the workflow run). It
lists system packages, libraries, the tools built from source and the models.

### Checking the libraries

```bash
pip install pip-audit
pip-audit --disable-pip --require-hashes -r requirements.lock.txt
```

It skips PyTorch, because PyPI does not know the CPU build. The scan of the
finished image covers that. `constraints-security.txt` holds the lowest versions that past security
findings allow. The script never goes below them.

### CPU-only PyTorch and package mirrors

Sauron uses PyTorch only for embeddings, reranking and scanned pages, all on the
CPU. `requirements.lock.txt` names the CPU build, which comes from
`TORCH_CPU_INDEX` (default `https://download.pytorch.org/whl/cpu`). The builds
on PyPI would bring several GB of `nvidia-*` packages.

For a build without internet, mirror both indexes:

```bash
docker build -t sauron \
  --build-arg PIP_INDEX_URL=https://your-mirror/simple \
  --build-arg TORCH_CPU_INDEX=https://your-mirror/.../whl/cpu .
```

A mirror has to serve the same files as the original, or their checksums won't
match and the build stops.

### Custom root CAs (MITM / private PKI)

If outbound HTTPS is **TLS-inspected** (corporate MITM proxy re-signs traffic),
or you use private roots, place a PEM bundle at:

```text
certs/Trusted_Root_CAs.pem
```

For MITM, this should be the **inspection / SSL-decrypt CA** from your security
stack (not a random internal web server cert). Without it, `pip` during
`docker build` fails with `CERTIFICATE_VERIFY_FAILED` even though the network
has internet access.

At **image build** time the Dockerfile:

1. Copies `certs/` into the image (the directory always exists; the `.pem` is optional)
2. If `Trusted_Root_CAs.pem` is present and non-empty, installs it via `update-ca-certificates`
3. Sets `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, and `PIP_CERT` to the system CA bundle so **OS tools, pip, and Python** trust those roots
4. Configures Hugging Face Hub 2.x through its supported `set_client_factory`
   API with an explicit `SSLContext` created from that merged system bundle

This runs in both the **builder** (pip → PyPI / pytorch.org through the proxy)
and **runtime** (LLM / embedding HTTPS through the same proxy). If the file is
missing, only the default public CA set is used.

```bash
# Typical MITM fix — no private PyPI required:
cp /path/to/corp-inspection-ca.pem certs/Trusted_Root_CAs.pem
docker build -t sauron .

# If the proxy is explicit (not transparent):
docker build -t sauron \
  --build-arg HTTPS_PROXY=http://proxy.example:8080 \
  --build-arg HTTP_PROXY=http://proxy.example:8080 \
  .
```

Prefer this over **Admin → Settings → Models → Ignore SSL certificate errors**.
The PEM is gitignored by default.

Builder `pip` also defaults `--trusted-host` for `pypi.org`,
`files.pythonhosted.org`, `pypi.python.org`, and `download.pytorch.org` so MITM
inspection cannot break package downloads even when the CA chain is incomplete.
Override with `--build-arg PIP_TRUSTED_HOST="..."`.

Hugging Face model prefetch uses **httpx2** in Hub 2.x. Sauron configures that
client explicitly with the merged system bundle and also refreshes certifi for
libraries that still use it. The build log should contain:

```text
prefetch_hf_models: huggingface_hub 2.x httpx2 client factory verify=/etc/ssl/certs/ca-certificates.crt
```

If prefetch still fails, use the insecure option only for one diagnostic build.
Success with this option proves that the enterprise bundle is missing the
correct inspection root or intermediate; fix the PEM before production builds:

```bash
docker build -t sauron --build-arg SAURON_PREFETCH_INSECURE_SSL=1 .
```

The image build also caches and offline-verifies every vocabulary supported by
the installed `tiktoken` package. LightRAG otherwise downloads its tokenizer
data from OpenAI blob storage the first time the knowledge graph is opened or
built. For a build host with no network, pre-populate `tiktoken-cache/`; the
Dockerfile copies it to the runtime `TIKTOKEN_CACHE_DIR`.

See `certs/README.md`.

## Configuration

See `.env.example` for all available settings. Key configuration:

```bash
# LLM (any OpenAI-compatible endpoint)
VLLM_BASE_URL=http://192.168.1.181:8080/v1
VLLM_MODEL_NAME=gemma-4-26B-A4B-it-UD-Q4_K_M.gguf
VLLM_REQUEST_TIMEOUT=300  # increase for thinking models

# Embeddings (default: local CPU, no GPU needed)
EMBEDDING_MODE=local
EMBEDDING_MODEL_NAME=nomic-ai/nomic-embed-text-v1
# Or point at an external OpenAI-compatible embedding provider:
# EMBEDDING_MODE=api
# EMBEDDING_API_URL=http://your-embedding-host:8000/v1
# The reranker can run on another server too, see docs/models.md

# TLS verification for outbound model API calls (LLM + embeddings).
# Set false when endpoints use private CAs or self-signed certs.
# Can also be toggled in Admin → Settings → Models (persists to data/settings.json).
SSL_VERIFY=true

# Vector store (embedded, no server needed)
LANCEDB_PATH=data/lancedb

# Auth
JWT_SECRET_KEY=change-me-in-production
# Bootstrap / legacy keys (also imported into Applications on startup)
API_KEYS=your-api-key-here
```

The first start of a new installation writes the password of the emergency account `admin` to the log once. Set `ADMIN_PASSWORD` to choose it yourself. To sign in with company accounts, see [single sign-on](docs/single-sign-on.md).

Prefer creating **per-application keys** in **Settings → Security** after first boot. Keep `JWT_SECRET_KEY` strong in production.

### Private CAs / self-signed model endpoints

If your LLM or embedding API uses an untrusted or private CA certificate:

1. Open **Admin → Settings → Models**
2. Check **Ignore SSL certificate errors**
3. Click **Save**

This sets `ssl_verify=false` for outbound model HTTP clients (LLM chat, embeddings, reranking, and admin connection tests). Prefer installing the private CA into the container/host trust store when possible; the ignore option is for trusted private networks only.

Equivalent env/Helm: `SSL_VERIFY=false` or `config.sslVerify: "false"`.

## Thinking Model Support

SAURON supports reasoning/thinking models (Gemma, Qwen, etc.) that use extended reasoning:

- Extracts content from `reasoning_content` field (llama.cpp format)
- Strips `<think>` blocks from responses
- All internal LLM calls use `max_tokens >= 1024` to leave room for reasoning
- Reasoning artifacts are stripped from final answers
- Streaming clients ignore empty `choices: []` usage chunks (Switchyard / OpenAI)

## LLM session headers (Switchyard)

When `VLLM_BASE_URL` points at a router such as Switchyard, one user question
still produces many LLM HTTP calls (cache judge, classify, SQL, MAP,
synthesize, LightRAG query). Sauron groups those calls under one session:

| Outbound header | Meaning |
|-----------------|---------|
| `x-switchyard-session-id` | Inbound session if the client sent one, else a UUID for this question |
| `x-switchyard-request-id` | New UUID on every LLM HTTP call |
| `x-switchyard-agent-id` | OpenWebUI user id, API username, or playground persona |

Inbound session is taken from the first non-empty of
`x-switchyard-session-id`, `x-session-id`, `session-id`,
`x-openwebui-chat-id`. Agent id prefers `x-switchyard-agent-id`, then
`x-openwebui-user-id`, then the authenticated identity.

This applies to the playground, `POST /api/v1/query`, async query, OpenAI-compat
`/v1/chat/completions`, and MCP `ask` / `summarize_topic` / `compare`. Ingest
and KG extract do not send session headers.

If the Switchyard route has `session_affinity = true`, the first easy call
(classify) can pin later steps to the cheap model. Leave affinity **off** on
the Sauron route to judge each step independently.

## Tech Stack

| Component | Technology |
|-----------|-----------|
| API Framework | FastAPI |
| Agent Orchestration | LangGraph |
| Vector Store | LanceDB (embedded) |
| Knowledge Graph | LightRAG (file-based, zero infrastructure) |
| Metadata Store | SQLite + SQLAlchemy (async) |
| Embeddings | nomic-embed-text-v1 / any OpenAI-compatible |
| Reranker | ms-marco-MiniLM-L-6-v2 / any with a `/rerank` endpoint |
| LLM | Any OpenAI-compatible endpoint |
| Web Crawling | requests + Playwright (headless Chromium fallback) |
| MCP | FastMCP |
| Admin UI | Jinja2 + HTMX |
| Graph Visualization | 3D Force Graph |
| Document Parsing | Unstructured, python-docx, openpyxl |
| Containerization | Docker + Docker Compose |

## License

MIT

### Answer trust and admin settings

See [Answer trust foundation](docs/answer-trust-foundation.md) for the **Answers** and **All settings** pages, scoped evidence and cache behavior, and the signed-user-identity requirement for OpenAI-compatible clients.

### Source diagram retrieval

Sauron retains extracted diagrams as persistent PNGs. Automatic image policy searches for relevant figure evidence during ordinary explanations and places cited diagrams beside their mentions in Playground. Configure `FIGURE_PUBLIC_BASE_URL`, `FIGURE_LINK_TTL_SECONDS`, and `FIGURE_LINK_SIGNING_SECRET` to include expiring image Markdown in OpenAI-compatible, REST and native MCP answers for unmodified OpenWebUI clients. Native MCP image attachments remain available when public links are disabled. Use **Diagrams** in the admin portal to search, preview, and backfill images from matching original documents. See [Stored source diagrams](docs/diagrams.md) for controls, APIs, permissions, expiry behavior and extraction limitations.

Visio `.vsdx` ingestion uses libvisio/librsvg for persistent page PNGs and indexes native labels, properties, and connections. See [Visio support and rendering limits](docs/visio.md).

The admin Playground renders Markdown answers and authenticated source diagrams with local parsing and sanitization. See [Playground Markdown](docs/playground-markdown.md).
