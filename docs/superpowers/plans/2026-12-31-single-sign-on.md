# Single sign-on (OpenID Connect) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** People sign in to Sauron with their company account, and what they may see follows from a mapping of company groups to Sauron groups.

**Architecture:** A new package `src/sso/` holds the protocol (`oidc.py`, no database), what is read from a sign-in (`groups.py`), the tables' functions (`store.py`), the way through a sign-in (`sign_in.py`), sessions (`sessions.py`) and the person's own token from Open WebUI (`tokens.py`). The control panel, "My documents" and the two question interfaces (`/v1`, MCP) only ask these modules who someone is. Rights are worked out from the mapping at every request, so a changed mapping counts at once.

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy async, PyJWT, cryptography, httpx, Jinja, htmx. No new libraries.

**Spec:** `docs/superpowers/specs/2026-12-31-single-sign-on-design.md` (steps 1 to 4 of its order of work; SAML gets its own plan) and the mockup next to it.

## Global Constraints

- No new libraries. SAML isn't part of this plan; nothing on the pages offers it yet.
- Only asymmetric algorithms: RS, PS and ES with 256, 384, 512, and EdDSA. Authorization code flow with PKCE S256, `state`, `nonce`.
- Certificate errors of a sign-in service can never be ignored, also not with `ssl_verify` off.
- A company group without a mapping gives nothing. `ALL` can't be chosen and never comes from a sign-in.
- Sauron keeps no tokens of the service. Sessions are stored as keyed hashes.
- The secret is never shown again. Addresses to return to come from settings, never from the request.
- Persons are known by service and ID there. Never merged by name or mail address.
- What is saved in the control panel wins over the environment. Limits are adjustable in the control panel: `session_minutes` 60 (5 to 1440), `wrong_passwords` 5 (1 to 100), `access_log_days` 365 (0 keeps them).
- With no service switched on, an existing installation behaves as before: same sign-in page, same password.
- Return addresses: `/admin/signed-in` and `/my-documents/signed-in`.
- The repository is public: `example.org` names only, no real hosts, groups or people.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`.

## Review Focus

1. The panel is opened under another address than the saved one (IP instead of name, a proxy that hides https): the person is taken to the saved address once and signs in there, never in a circle. (Task 6)
2. Two tabs sign in at once, or the browser's back button repeats the return address: both tabs get in, the repeat gets a page with a way on, not an error. (Task 4)
3. Groups arrive as a single text, nested (`realm_access.roles`), as numbers, or the field is missing: read correctly, or named as the reason for no access. (Task 2)
4. The service is down, slow, or its certificate has expired: the sign-in page says which and offers the emergency account; people who are signed in go on. (Tasks 1, 6)
5. A mapping is taken away, a service switched off or a Sauron group deleted while people are signed in: their next click counts it. (Tasks 4, 11)

---

### Task 1: The protocol

**Files:** Create `src/sso/__init__.py`, `src/sso/oidc.py`, `tests/test_sso/__init__.py`, `tests/test_sso/standin.py`, `tests/test_sso/test_oidc.py`.

**Interfaces (produces):**
- `class Problem(Exception)`: `str()` is a sentence for people, `fix: str` what to do.
- `@dataclass(frozen=True) Connection(address, client_id="", secret="", certificate="", scopes="openid profile email", field="", programs=())`
- `@dataclass(frozen=True) Description(issuer, authorize, token, keys, userinfo, introspect, logout, methods, unencrypted: bool)`
- `async describe(connection, fresh=False) -> Description`; kept for an hour, an older copy is used while the service can't be reached
- `begin(description, connection, return_to, again=False) -> Begun(url, state, nonce, verifier)`
- `@dataclass Arrived(subject, name, fields: dict, notes: list[str], expires_at: int)`
- `async finish(connection, code, return_to, nonce, verifier) -> Arrived`
- `async read_token(connection, token) -> Arrived` for access tokens; `program(fields) -> list[str]`
- `standin.Service`: a made-up service behind `httpx.MockTransport` with switches (`claims`, `userinfo`, `alg`, `aud`, `iss`, `expired`, `opaque`, `rotate()`, `down`, `auth_methods`), and `connected(monkeypatch, service)`, which routes `oidc.client` there.

- [ ] Tests first (`test_oidc.py`):
  - `test_a_sign_in_brings_name_id_and_fields`: `arrived.subject == "p-1"`, `name == "dana@example.org"`, `fields["groups"] == ["/network"]`
  - `test_the_way_there_has_pkce_state_and_nonce`: `code_challenge_method=S256`, challenge is the hash of the verifier, two calls differ
  - refused, each with its own sentence: wrong `iss`, wrong `aud`, several `aud` with foreign `azp`, expired, missing or other `nonce`, missing `sub`, `alg` `none` and `HS256` signed with the public key, signature of a foreign key, key marked for encryption
  - `test_new_keys_are_fetched_once`: after `rotate()` a sign-in works; 20 tokens with made-up key IDs cause at most one more fetch per minute
  - `test_userinfo_of_somebody_else_is_refused`: `sub` differs
  - `test_userinfo_fills_what_the_id_token_leaves_out`, and the ID token wins where both have a field
  - `test_userinfo_that_fails_is_noted`: sign-in works, `notes` names it
  - client authentication: basic (with special characters in ID and secret encoded), post, and none without a secret
  - `describe`: address with `/.well-known/openid-configuration` or a final slash is understood; other issuer named; no JSON; 404; redirect; more than 1 MB; https address that names http endpoints refused; plain http marks `unencrypted`
  - `test_own_certificate` and `test_certificate_errors_cant_be_ignored`: a real local https server with a made-up authority; fails without `certificate`, also with `settings.ssl_verify = False`; works with it
  - access tokens: `typ` `ID` refused; own client ID and `api://` + client ID as audience accepted; a listed program in `azp`, `client_id` or `appid` accepted; any other refused, naming the program; unreadable ones asked about with introspection (`active: false` refused, `iss` and `exp` checked)
- [ ] Run, see them fail, write `oidc.py`, run, commit.

`client(connection)` returns an `httpx.AsyncClient` with an explicit TLS context (own certificate added to the usual ones), 10 seconds, no redirects. Keys: `PyJWK(data, algorithm=header alg)` after `alg` is in the list and fits the key's own `alg`.

### Task 2: What a sign-in says about groups

**Files:** Create `src/sso/groups.py`, `tests/test_sso/test_groups.py`.

**Interfaces (produces):**
- `fields_of(fields) -> list[Field(name, values: list[str], groups: bool)]`: nested ones as `a.b`; `groups` marks the one suggested
- `groups_in(fields, name) -> Found(groups: list[str], state)`, state is `"ok"`, `"missing"` or `"too_many"`
- `short(value) -> str`; `suggestion(value, names) -> str | None`
- `gives(rows, groups) -> Rights(groups: list[str], panel: bool)`; rows have `value`, `gives`, `panel`

- [ ] Tests first:
  - `groups_in`: list, single text, numbers, list of objects with `name` or `value`, `realm_access.roles`, a field named like an address with dots, blank and double ones left out, missing
  - too many: `_claim_names` with `groups`, `hasgroups`; also when the field is another than `groups`
  - `short`: `/network` stays, `EXAMPLE\Network` → `Network`, `CN=Field\, East,OU=Groups,DC=example` → `Field, East`, an ID stays
  - `suggestion`: equal ignoring case, leading `/`, domain, directory name; `_`, `-` and space count as equal; two that fit → none; never `ALL`
  - `gives`: unmapped equal name gives nothing; several to one and one to several; `ALL` in a row is ignored; panel right without groups
  - suggested field: `groups`, `memberOf`, `roles`, an address ending in `/groups`; none for `amr` or `scope`
- [ ] Run, fail, write, run, commit.

### Task 3: Tables and their functions

**Files:** Modify `src/db/models.py`; create `src/sso/store.py`, `tests/test_sso/conftest.py`, `tests/test_sso/test_store.py`.

**Tables:** `sign_in_services` (id, name, state `new|on|off`, connection JSON, draft JSON or empty, environment JSON, last_sign_in_at, created_at), `company_groups` (id, service_id, value, label, gives JSON, panel, ignored, first_seen, unique service and value), `sign_ins_begun` (state_hash, browser_hash, service_id, place, purpose, next, nonce, verifier, draft bool, expires_at), `signed_in` (token_hash, place, name, service_id, subject, company_groups JSON, expires_at), `access_events` (id, at, who, what, kind), `question_people` (name, with_token_at, without_at, program, problem).

**Interfaces (produces, all `async` with `store` first):** `services(state=None)`, `service(id)`, `add_service`, `change_service(id, **)`, `remove_service(id)` (with its groups and sessions), `company_groups(service_id=None)`, `remember(service_id, values) -> None`, `map_group(id, gives=None, panel=None, label=None, ignored=None)`, `add_company_group(service_id, value)`, `record(who, what, kind)`, `events(limit=200)`, `Unusable(ValueError)` for refused values.
- `Service` has `id, name, state, connection: Connection, draft: Connection | None, from_environment`.

- [ ] Tests first: a round trip of each; `map_group` refuses `ALL` and names that aren't groups of Sauron; `remember` keeps what is mapped and never stores a person; the secret isn't in `repr(service)`; removing a service removes its groups and sessions; tables appear in a database made by the version before.
- [ ] Run, fail, write, run, commit.

### Task 4: Through a sign-in to a session

**Files:** Create `src/sso/sign_in.py`, `src/sso/sessions.py`, `tests/test_sso/test_sign_in.py`, `tests/test_sso/test_sessions.py`. Modify `src/config.py` (`session_minutes`, `control_panel_address`), `src/admin/settings_catalog.py` (label).

**Interfaces (produces):**
- `sessions.Person(name, service_id, subject, groups, panel, expires_at, company_groups)`; `EMERGENCY = 0`
- `sessions.start(store, place, person..., seconds) -> token`; `sessions.person(store, place, token) -> Person | None`; `sessions.end(store, token)`; `sessions.end_all(store, service_id)`
- `sign_in.start(store, service, place, next, browser, purpose="sign-in", again=False) -> url`
- `sign_in.arrive(store, place, query, browser) -> Outcome(kind, person, token, service, next, problem)`; kind is `"in"`, `"nothing"`, `"tried"`, `"problem"`
- `sign_in.return_address(place) -> str`; `sign_in.safe_next(place, text) -> str`
- `sign_in.tried(service_id) -> Tried | None`: name, groups, fields, at; in memory only, one day

- [ ] Tests first:
  - in with rights; without any → `"nothing"` with the names of the groups; panel place without the panel right → `"nothing"`; "My documents" without a Sauron group → `"nothing"`
  - state used twice, unknown, older than 10 minutes, from another browser, for the other place → `"problem"`, no session; two sign-ins of one browser at once both work
  - the service's own error (`access_denied`, `login_required`) named in plain words; its text shown only escaped and cut to 300 letters
  - `iss` in the return address that isn't the service's → refused
  - `safe_next`: only paths below the place; `//evil`, `/\evil`, `https:`, line breaks, `/admin/login`, `/admin/logout` → the start page
  - sessions: survive a new store on the same file; hash in the table isn't the token's plain hash; end after `session_minutes`; a mapping taken away, a service switched off or removed counts at the next look; another place's token is nobody; a lost `data/session.key` ends all; the key file is readable by its owner only
  - a try with the draft changes nothing: no session, `tried()` has fields, groups are remembered
- [ ] Run, fail, write, run, commit.

### Task 5: The emergency account

**Files:** Create `src/auth/emergency.py`, `tests/test_auth/test_emergency.py`. Modify `src/config.py` (`emergency_account`, `wrong_passwords`), `src/db/metadata.py` (`new_installation`), `src/main.py`.

**Interfaces (produces):** `check(name, password, where) -> Checked(ok, wait_seconds)`, `built_in_password() -> bool`, `first_password(store) -> str | None`, `python -m src.auth.emergency on|password`.

- [ ] Tests first: right and wrong; blank never fits; after 5 wrong ones the next has to wait 30 seconds, then 60, at most 15 minutes, also with the right password; a right one clears it; another address isn't held up; at most 1,000 addresses are remembered; a new installation without `ADMIN_PASSWORD` gets one, logged once, saved, and none at the second start; an existing one keeps its own; a password from the environment is kept; off → `check` refuses; the command switches it on again and can set a new random password, printed once.
- [ ] Run, fail, write, run, commit.

### Task 6: Signing in to the control panel

**Files:** Create `src/admin/sign_in_routes.py`, templates `emergency.html`, `sign_in_message.html`, `tests/test_admin/test_sign_in.py`, `tests/panel.py`. Modify `src/auth/http.py`, `src/admin/routes.py`, `src/admin/profile_routes.py`, `login.html`, `base.html`, `panel.js`, `src/ingestion/queue.py`, `src/documents_page/view.py`, tests that made sessions in memory.

**Interfaces:** the gate puts `sessions.Person` in `request.state.person`; `routes._who(request) -> str`. Public without a session: `/admin/login`, `/admin/emergency`, `/admin/sign-in/{id}`, `/admin/signed-in`, static files. `tests/panel.py`: `TOKEN`, `sign_in(client)`.

- [ ] Tests first:
  - no service: `/admin/login` has the password form as before, `POST /admin/login` works
  - with a service: a button for each, "Use the emergency account" unless it is off; the password only at `/admin/emergency`
  - whole way with the stand-in: `/admin/documents` → sign-in → back at `/admin/documents`, name in the rail
  - expired session: the next page goes straight to the service last used; after signing out it doesn't, and the page says that one may still be signed in there
  - no rights: 403 page with group names, no further redirect
  - opened at another address: one hop to the saved one, marked; a second time none
  - service down: 503 page that names it, with the emergency account
  - cookies: `HttpOnly`, `Lax`, `Secure` when the saved address is https
  - upload, deletion, publishing an answer profile and approving a category name the person
  - every other `/admin` path stays closed without a session (existing test extended)
- [ ] Run, fail, write, run the whole of `tests/test_admin tests/test_auth tests/test_mcp`, commit.

### Task 7: Signing in to "My documents"

**Files:** Modify `src/documents_page/routes.py`, `links.py`, `static/message.html`, `static/page.js`, `docs/my-documents.md`; test `tests/test_documents_page/test_sign_in.py`.

- [ ] Tests first: without a session, buttons for services that are on, and the hint about Open WebUI; whole way with the stand-in; rights of the person as mapped; the link from Open WebUI works as before; the return page moves on by itself (a page, not a redirect, so that the session cookie is sent); 60 minutes over → "Sign in again" instead of "write my documents"; signing out; with the page off all addresses are 404.
- [ ] Run, fail, write, run, commit.

### Task 8: Audit log

**Files:** Modify `src/admin/routes.py` (audit page), `audit.html`, `src/audit/activity.py` (`forget_old_questions` also forgets old events), `src/config.py` (`access_log_days`); test `tests/test_admin/test_audit_access.py`.

- [ ] Tests first: sign-in, refusal, use of the emergency account, wrong password, changed mapping, switching on and off appear with time and person; markup in names is escaped; older than `access_log_days` is deleted, 0 keeps all.
- [ ] Run, fail, write, run, commit.

### Task 9: The wizard

**Files:** Create `src/admin/sso_routes.py`, templates `sso_connect.html`, `sso_try.html`, `sso_map.html`, `sso_switch.html`, `sso_steps.html`, `sso_help.html`, static `sso.js`; modify `settings_base.html`, `style.css`; test `tests/test_admin/test_sso_wizard.py`.

Plain forms, so it works without scripts. Addresses: `/admin/settings/single-sign-on/new`, `/{id}/connect`, `/{id}/try`, `/{id}/map`, `/{id}/switch`; posts to `/admin/api/sso/…`. The test sign-in runs in the same tab and comes back to the step.

- [ ] Tests first: Connect checks the address and names the problem beside the field; the secret is never in a page, and leaving it empty keeps it; certificate upload shows its name and end, refuses a private key or something else; http warning; both return addresses follow the address of the control panel; Try shows every field and takes the chosen one; no groups → says so and "Continue" is closed; Map takes suggestions, several groups, a typed group, a name for an ID; Switch on refused unless the person who tried it keeps the control panel and the emergency account has a password of its own, and the page says which; changing the address of a service in use keeps the old one working until switched on again; without a groups field the step before is shown.
- [ ] Run, fail, write, run, commit.

### Task 10: The page "Single sign-on"

**Files:** Modify `src/admin/sso_routes.py`; create `settings_sso.html`; modify `overview.html`, `overview_routes.py`, `settings_security.html`; test in `test_sso_page.py`.

- [ ] Tests first: services with state, groups mapped "3 of 5", last sign-in; switch off and on, remove after asking; settings for the time and the emergency account (it can only be switched off while a service is on and somebody signed in through it is looking); password change; warning on the overview while the built-in password is in use.
- [ ] Run, fail, write, run, commit.

### Task 11: The page "Groups"

**Files:** Create `src/admin/group_routes.py`, `src/datasets/groups.py` (`usage(store) -> dict[str, Use]`), `settings_groups.html`; modify `settings_security.html`, `acl_group.html`, `src/db/metadata.py` (no example groups for new installations); test `tests/test_admin/test_groups_page.py`, `tests/test_db/test_access_control.py`.

- [ ] Tests first: each group shows the company groups that lead to it, documents and datasets; "Waiting" with "Use …", choose, ignore; delete only what nothing uses (documents, datasets, managing groups, categories, connectors, uploads, mappings, test persons), checked again when it happens; new installations have no groups and no test persons, and the Playground works without them; example groups shown first and only unused, unchanged ones removed; `ALL` can't be created.
- [ ] Run, fail, write, run, commit.

### Task 12: The person's own token with a question

**Files:** Create `src/sso/tokens.py`; modify `src/mcp/auth.py` (`async identify(headers) -> MCPContext`), `src/mcp/http.py`, `src/api/routes_openai_compat.py`, `src/config.py` (`require_own_sign_in`); test `tests/test_sso/test_tokens.py`, `tests/test_mcp/test_auth.py`.

- [ ] Tests first:
  - not required: Open WebUI's groups count as before, a token is only counted (with, without, refused and why, for which program); a refused token breaks nothing
  - required: groups come from the token through the mapping, headers are ignored; without a token, or with a refused one, 401 with a sentence that says what to do; Sauron's own signed tokens still work; the API key is still needed
  - groups missing in the token are fetched from UserInfo once and kept until it ends, at most `session_minutes`; a service that is off or unknown → refused
  - nobody's rights: a chat answer that names the groups, not an empty search
  - a token never reaches a log, the database or the model
- [ ] Run, fail, write, run, commit.

### Task 13: Switching Open WebUI over

**Files:** Modify `sso_routes.py`, `settings_sso.html`; test `test_sso_page.py`.

- [ ] Tests first: people with and without in the last 30 days, and who hasn't; programs seen, to be accepted; "Require" is closed until a program is accepted and somebody came with a valid token; the line for Microsoft; switching back.
- [ ] Run, fail, write, run, commit.

### Task 14: Automated installations

**Files:** Create `src/sso/environment.py`; modify `src/main.py`, `docker-compose.yml`, `charts/sauron/values.yaml`, `templates/secret.yaml`, `templates/configmap.yaml`; test `tests/test_sso/test_environment.py`.

`SSO_ADDRESS`, `SSO_CLIENT_ID`, `SSO_CLIENT_SECRET`, `SSO_NAME`, `SSO_CERTIFICATE_FILE`, `SSO_GROUPS_FIELD`, `SSO_GROUPS` (JSON: company group to list of Sauron groups), `SSO_PANEL_GROUPS` (JSON list), `SSO_ON`.

- [ ] Tests first: made at the first start; a changed variable counts at the next start unless that value was changed in the control panel; the secret isn't copied into the database; a mistake is logged and doesn't stop Sauron; the chart has no built-in password.
- [ ] Run, fail, write, run, commit.

### Task 15: Documentation

**Files:** Create `docs/single-sign-on.md`; modify `README.md`, `docs/MCP_OPENAPI_SETUP.md`, `docs/openwebui-model.md`, `docs/my-documents.md`, `charts/sauron/README.md`.

- [ ] Setup for each service, both return addresses, mapping, switching Open WebUI over, emergency account and its command, what to do when nobody gets in, the bridge for SAML, what is proven and what isn't. Commit.

### Task 16: Prove it

- [ ] Whole suite on the server in seven parts. Expected: no failure that `master` doesn't have.
- [ ] The app on this Mac with the stand-in: whole way, both themes, phone width, no script errors.
- [ ] A real Keycloak: sign-in, mapping, renamed group, second realm, token of Open WebUI, introspection.
- [ ] Review of the whole branch against the design; findings fixed with a failing test first.
