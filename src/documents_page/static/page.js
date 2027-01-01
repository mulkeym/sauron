/* The page "My documents". What a person may do comes with each file ("actions"); Sauron checks it again. */
const brand = document.documentElement.dataset.brand || "Sauron";  // the name that people see
"use strict";
const KINDS = {pdf: ["PDF", "#b3372f"], vsdx: ["VSDX", "#5b4bb0"], vsd: ["VSD", "#5b4bb0"], emf: ["EMF", "#5b4bb0"], docx: ["DOCX", "#2a5da8"], pptx: ["PPTX", "#b9541f"],
  xlsx: ["XLSX", "#2c7a4b"], xlsm: ["XLSM", "#2c7a4b"], xls: ["XLS", "#2c7a4b"], csv: ["CSV", "#2c7a4b"], tsv: ["TSV", "#2c7a4b"]};
const ORDER = ["failed", "interrupted", "attention", "uploading", "reading", "preparing", "waiting", "ready"];
const BUSY = new Set(["uploading", "reading", "preparing", "waiting"]), TROUBLE = new Set(["failed", "interrupted", "attention"]);
const SOON = 1500, LATER = 20000, MOST_PAGES = 1000;

const $ = s => document.querySelector(s);
const esc = t => String(t).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const icon = n => `<svg class="i" aria-hidden="true"><use href="#${n}"/></svg>`;
const many = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
const both = a => { const b = a.map(g => `<b>${esc(g)}</b>`); return b.length > 1 ? `${b.slice(0, -1).join(", ")} and ${b[b.length - 1]}` : b.join(""); };
const ending = name => name.includes(".") ? name.split(".").pop().toLowerCase() : "";
const first = t => t.charAt(0).toUpperCase() + t.slice(1);
function day(at) {
  if (!at) return "";
  const d = new Date(at), today = d.toDateString() === new Date().toDateString();
  return today ? `Today, ${d.toLocaleTimeString("en", {hour: "numeric", minute: "2-digit"})}` : d.toLocaleDateString("en", {month: "short", day: "numeric", year: "numeric"});
}
const size = b => b == null ? "" : b < 1e6 ? `${Math.max(1, Math.round(b / 1000))} KB` : b < 1e9 ? `${(b / 1e6).toFixed(1)} MB` : `${(b / 1e9).toFixed(1)} GB`;
function paper(f) {
  const [t, c] = KINDS[ending(f.name)] || [ending(f.name).toUpperCase().slice(0, 4), "#5a6268"];
  return `<svg class="doc" viewBox="0 0 28 34" aria-hidden="true"><path class="sheet" d="M4.500.5h13l7 7v23a3 3 0 0 1-3 3h-17a3 3 0 0 1-3-3v-27a3 3 0 0 1 3-3z"/><path class="fold" d="M17.500.5v4.500a2.500 2.500 0 0 0 2.500 2.500h4.500z"/><rect x="0" y="16" width="26" height="11.500" rx="2.500" fill="${c}"/><text x="13" y="24.500">${esc(t)}</text></svg>`;
}
function holds(f) {
  if (f.replaces || f.local || !f.known) return f.known === false && !f.local && f.actions.includes("delete") ? "Not known" : "";
  const plain = f.unit === "page" && f.pages === 1 && !f.figures;
  return [f.pages && !plain && many(f.pages, f.unit), f.figures && many(f.figures, "picture"), f.tables && many(f.tables, "table")].filter(Boolean).join(", ") || "Text";
}

/* What the page knows */
let me = {datasets: []}, set = null, rows = [], local = [], ends = 0, over = false, loaded = false, cut = 0;
let show = "all", words = "", by = ["day", -1], picked = new Set(), open = null, detail = null, page = 0;
const asking = new Map();  // what Sauron was asked to do with a file and hasn't answered yet
const all = () => [...local.filter(f => f.set === (set && set.id)), ...rows].map(f => asking.has(f.id) ? {...f, state: "waiting", text: asking.get(f.id), problems: [], asking: true} : f);
const find = id => all().find(f => f.id === id);
const own = files => files.length && files.every(f => f.own_groups && f.own_groups.length);
const readers = files => own(files) ? [...new Set(files.flatMap(f => f.own_groups))] : set.readers;
const people = files => set.open && !own(files || []) ? "everyone, also without signing in" : `everyone in ${both(files ? readers(files) : set.readers)}`;

/* Talking to Sauron */
const AWAY = new Set([502, 503, 504]);  // from the server in front of Sauron, while it restarts
/* A refusal that isn't Sauron's own, but comes from a server or security filter in front of it */
const between = status => status === 413 ? {detail: `The server in front of ${brand} doesn't let a file of this size through.`, fix: "Ask an administrator to raise its limit.", again: true}
  : [400, 403, 405, 406, 415, 429].includes(status) ? {detail: `A security filter in front of ${brand} refused this (error ${status}).`, fix: "Ask an administrator to let this page through.", again: true} : {};
async function ask(method, path, headers = {}) {
  let answer;
  try { answer = await fetch(path, {method, headers, credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(method === "GET" ? 30000 : 90000)}); }
  catch (e) { /* no connection */ }
  if (!answer || AWAY.has(answer.status)) {
    cut = cut || Date.now();
    clock();
    throw new Error(`${brand} can't be reached at the moment.`);
  }
  if (cut) { cut = 0; clock(); }
  const said = await answer.json().catch(() => ({}));
  if (answer.status === 401) finish();
  if (!answer.ok) { const why = said.detail ? said : between(answer.status); throw Object.assign(new Error(why.detail || `${brand} didn't answer. Try again in a moment.`), {status: answer.status, fix: why.fix || ""}); }
  return said;
}
const trouble = e => { if (!over) say([e.message, e.fix].filter(Boolean).join(" ")); };

async function loadMe() {
  me = await ask("GET", "api/me");
  ends = Date.now() + me.seconds * 1000;
  $("#chosen").accept = me.types.join(",");
  const wanted = set ? set.id : +location.hash.slice(1);
  const found = me.datasets.find(d => d.id === wanted) || me.datasets[0] || null;
  if (!set || !found || found.id !== set.id) choose(found); else set = found;
}
function choose(dataset) {
  set = dataset; rows = []; loaded = false; show = "all"; words = $("#words").value = ""; picked.clear(); shut();
  if (set) history.replaceState(null, "", `#${set.id}`);
  draw();
}
let timer, asked = 0, meAt = 0;
async function refresh(soon) {
  clearTimeout(timer);
  if (over) return;
  if (document.hidden && !soon) return;
  const mine = ++asked;
  try {
    if (Date.now() - meAt > LATER - 500 || soon === "all") { await loadMe(); meAt = Date.now(); }
    if (set) {
      const id = set.id, got = await ask("GET", `api/datasets/${id}/files`);
      if (mine !== asked || !set || set.id !== id) return;
      tell(rows, got); rows = got; loaded = true;
    }
    draw();
  } catch (e) {
    if (mine !== asked || over) return;
    if (e.status === 404) meAt = 0; else if (e.status) trouble(e);  // without a connection the page says so until it is back
  }
  if (mine === asked) timer = setTimeout(refresh, all().some(f => BUSY.has(f.state)) || !meAt ? SOON : LATER);
}
/* A file that got ready while someone is looking at another part of the page */
function tell(before, now) {
  if (!loaded) return;
  const was = new Map(before.map(f => [f.id, f])), known = new Set(before.map(f => f.id));
  for (const f of now) {
    const old = was.get(f.id), came = !known.has(f.id) && before.some(b => BUSY.has(b.state) && b.name === f.name) && !now.some(b => b.name === f.name && BUSY.has(b.state));
    const swapped = old && before.some(b => b.replaces === f.id) && !now.some(b => b.replaces === f.id);
    if (!came && !swapped && !(old && BUSY.has(old.state) && !BUSY.has(f.state))) continue;
    if (f.state === "ready") say(`${f.name} is ready`); else if (f.state === "attention") say(`${f.name}: ${f.text.charAt(0).toLowerCase() + f.text.slice(1)}`); else if (f.state === "failed") say(`${f.name} couldn't be read`);
  }
}
function finish() {
  if (over) return;
  over = true; clearTimeout(timer); noMenu(); clock();
  local.filter(f => f.state === "uploading").forEach(f => { if (f.request) f.request.abort(); });
  question("Your time here is over", `<p>${me && me.service ? "Sign in again to go on." : `Write <b>my documents</b> to ${brand} in Open WebUI to get a new link.`} Files that were uploaded are still being read.</p>`,
    me && me.service ? [["Sign in again", "again", "main"]] : [], false).then(({answer}) => { if (answer === "again") location.reload(); });
}
function clock() {
  const minutes = Math.ceil((ends - Date.now()) / 60000);
  $("#left").textContent = over || ends && minutes <= 0 ? "Signed out" : ends ? `Signed in, ${many(minutes, "minute")} left` : "";
  $("#leave").hidden = over || !me || !me.service;
  $("#cut").hidden = !cut || over;
  $("#cut").textContent = cut ? `No connection to ${brand} since ${new Date(cut).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})}. This list may be out of date. Trying again.` : "";
  if (ends && minutes <= 0) finish();
}

/* Drawing. Only what changed is drawn again, and focus stays where it was. */
function put(box, html) {
  if (box.drawn === html) return;
  const at = document.activeElement, inside = at && at !== box && box.contains(at), items = "button, input, a, select";
  const place = inside ? [...box.querySelectorAll(items)].indexOf(at) : -1, name = inside && at.getAttribute("aria-label");
  box.innerHTML = box.drawn = html;
  if (!inside) return;
  const now = [...box.querySelectorAll(items)], to = now.find(b => name && b.getAttribute("aria-label") === name) || now[place];
  if (to) to.focus({preventScroll: true});
}
function strip(f) {
  const marks = Math.min(f.total, 40), read = Math.floor((f.page - 1) / f.total * marks);
  return `<div class="strip" role="progressbar" aria-valuemin="0" aria-valuemax="${f.total}" aria-valuenow="${f.page}" aria-label="Reading ${esc(f.name)}">${Array.from({length: marks}, (_, i) => `<i class="${i < read ? "read" : i === read ? "now" : ""}"></i>`).join("")}</div>`;
}
function bar(f) {  // the same strip while the file is on its way
  const read = Math.floor(f.sent * 40);
  return `<div class="strip" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.floor(f.sent * 100)}" aria-label="Uploading ${esc(f.name)}">${Array.from({length: 40}, (_, i) => `<i class="${i < read ? "read" : i === read ? "now" : ""}"></i>`).join("")}</div>`;
}
function state(f) {
  if (f.state === "uploading" && f.request) return bar(f) + esc(f.text);
  if (f.state === "reading" && f.total) return strip(f) + esc(f.text);
  const [look, sign] = {ready: ["ready", "ok"], attention: ["warn", "odd"], interrupted: ["bad", "bad"], failed: ["bad", "bad"], reading: ["work", "look"], preparing: ["work", "look"], uploading: ["", "wait"], waiting: ["", "wait"]}[f.state];
  return `<span class="state ${look}">${icon(sign)}${esc(f.text)}</span>`;
}
function shown() {
  const key = {name: f => f.name.toLowerCase(), day: f => f.added, size: f => f.size || 0, state: f => ORDER.indexOf(f.state)}[by[0]];
  return all().filter(f => (show === "all" || (show === "busy" ? BUSY : TROUBLE).has(f.state)) && f.name.toLowerCase().includes(words.toLowerCase()))
    .sort((a, b) => (by[0] === "day" ? BUSY.has(b.state) - BUSY.has(a.state) : 0) || (key(a) > key(b) ? 1 : key(a) < key(b) ? -1 : a.name.localeCompare(b.name)) * by[1]);
}
function drawSets() {
  const count = d => d === set && loaded ? all().length : d.files;
  put($("#sets"), me.datasets.map(d => `<li><button data-set="${d.id}" aria-current="${d === set}">${icon("set")}${esc(d.name)}<span class="n">${count(d)}</span></button></li>`).join(""));
  put($("#set-choice"), me.datasets.map(d => `<option value="${d.id}"${d === set ? " selected" : ""}>${esc(d.name)} (${count(d)})</option>`).join(""));
  $("#me").textContent = me.name || "";
  $("#title").textContent = set ? set.name : "";
  put($("#readers"), !set ? "" : set.open ? "Open to everyone. People get answers from these files without signing in, so add only files that anyone may read." : `Everyone in ${both(set.readers)} gets answers from these files.`);
  $("#readers").classList.toggle("note", Boolean(set && set.open));
  $("#drop-title").textContent = set ? `Drop to add to ${set.name}` : "";
  put($("#drop-readers"), !set ? "" : set.open ? "Everyone will get answers from them, also without signing in." : `Everyone in ${both(set.readers)} will get answers from them.`);
  $("#add").hidden = !set || !all().length;
}
function drawTools() {
  const files = all(), chosen = files.filter(f => picked.has(f.id));
  $("#tools").hidden = !files.length; $("#picked").hidden = !chosen.length;
  if (chosen.length) put($("#picked"), `<strong>${many(chosen.length, "file")} selected</strong>${chosen.some(f => f.actions.includes("again")) ? `<button class="btn" data-all="again">${icon("again")}Read again</button>` : ""}<button class="btn bad" data-all="delete">${icon("bin")}Delete</button><button class="square" data-all="none" aria-label="Clear selection">${icon("shut")}</button>`);
  const tab = (id, text, n) => `<button data-show="${id}" aria-pressed="${show === id}">${text}<span class="n">${n}</span></button>`;
  put($("#tabs"), tab("all", "All files", files.length) + tab("busy", "Being read", files.filter(f => BUSY.has(f.state)).length) + tab("trouble", "Needs attention", files.filter(f => TROUBLE.has(f.state)).length));
}
const cells = f => `<td><input type="checkbox" data-pick aria-label="Select ${esc(f.name)}"${picked.has(f.id) ? " checked" : ""}></td><td><div class="name">${paper(f)}<button data-open title="${esc(f.name)}">${esc(f.name)}</button></div></td><td class="c-state">${state(f)}</td><td class="c-holds">${holds(f)}</td><td class="c-when">${day(f.added)}<span class="by">${esc(f.by)}</span></td><td class="c-size">${size(f.size)}</td><td class="c-more"><button class="square" data-more aria-label="Actions for ${esc(f.name)}" aria-haspopup="menu">${icon("more")}</button></td>`;
function drawList() {
  const files = shown(), box = $("#list"), none = html => put(box, `<div class="none">${html}</div>`);
  if (!set) return none(!meAt ? "<p>Loading your datasets…</p>" : me.reader_missing
    ? "<h3>A group that can read is missing</h3><p>You are in a group that manages documents, but in none that can read them. Managing takes both. Ask an administrator to add you.</p>"
    : "<h3>You don't manage any dataset</h3><p>Ask an administrator if you should look after one.</p>");
  if (!all().length) return none(!loaded ? "<p>Loading the files…</p>" : `<h3>No files in ${esc(set.name)} yet</h3><p>Drop files here, or choose them. ${brand} reads documents, Visio drawings, presentations, spreadsheets and configuration files.</p><button class="btn main" data-add>${icon("up")}Upload files</button>`);
  if (!files.length) return none(`<h3>${words ? `No file name contains “${esc(words)}”` : show === "busy" ? "Every file has been read" : "No file needs attention"}</h3><button class="btn" data-reset>Show all files</button>`);
  const col = (id, text, c = "") => `<th scope="col" class="${c}"${by[0] === id ? ` aria-sort="${by[1] > 0 ? "ascending" : "descending"}"` : ""}><button data-sort="${id}">${text}${icon("sort")}</button></th>`;
  const frame = `<table><thead><tr><th scope="col"><input type="checkbox" id="every" aria-label="Select all files"></th>${col("name", "Name")}${col("state", "State", "c-state")}<th scope="col" class="c-holds">Contents</th>${col("day", "Added", "c-when")}${col("size", "Size", "c-size")}<th scope="col" class="c-more"><span class="hide">Actions</span></th></tr></thead><tbody></tbody></table>`;
  put(box, frame);
  const body = box.querySelector("tbody"), there = new Map([...body.children].map(r => [r.dataset.id, r]));
  const at = document.activeElement;
  files.forEach((f, i) => {
    let row = there.get(f.id); there.delete(f.id);
    if (!row) { row = document.createElement("tr"); row.dataset.id = f.id; }
    row.className = picked.has(f.id) || open === f.id ? "on" : "";
    put(row, cells(f));
    row.querySelector("[data-pick]").checked = picked.has(f.id);
    if (body.children[i] !== row) body.insertBefore(row, body.children[i] || null);
  });
  there.forEach(r => r.remove());
  if (at && at !== document.activeElement && body.contains(at)) at.focus({preventScroll: true});
  box.querySelector("#every").checked = files.every(f => picked.has(f.id));
}
function drawPages(f) {
  const total = f.total || f.pages, read = f.total ? f.page - 1 : f.pages, unit = f.unit || "page", pic = new Set(f.pictures), odd = new Set(f.missing);
  if (!total) return "";
  const about = n => f.total ? `${first(unit)} ${n} ${n <= read ? "has been read" : n === f.page ? "is being read" : "hasn't been read yet"}` : `${first(unit)} ${n}${odd.has(n) ? " couldn't be read" : `: ${pic.has(n) ? "with a picture" : "text"}`}`;
  const marks = Array.from({length: Math.min(total, MOST_PAGES)}, (_, i) => i + 1).map(n => `<button data-page="${n}" class="${n > read ? "todo" : f.total ? "" : odd.has(n) ? "odd" : pic.has(n) ? "pic" : ""}" aria-pressed="${n === page}" aria-label="${about(n)}" title="${about(n)}"></button>`).join("");
  return `<section><h4>${f.total ? `Read so far: ${read} of ${many(total, unit)}` : `What ${brand} read: ${holds(f)}`}</h4><div class="pages">${marks}</div>${total > MOST_PAGES ? `<p class="about">And ${many(total - MOST_PAGES, "more " + unit)}.</p>` : ""}<p class="about">${page && page <= total ? about(page) + "." : `Choose a ${unit} to see what was read.`}</p>${f.total ? "" : `<div class="key">${new Set([...pic, ...odd]).size < total ? "<span><i></i>Text</span>" : ""}${pic.size ? '<span><i class="pic"></i>With pictures</span>' : ""}${odd.size ? '<span><i class="odd"></i>Missing</span>' : ""}</div>`}</section>`;
}
const DOES = {details: ["look", "Show details"], replace: ["swap", "Replace"], again: ["again", "Read again"], download: ["down", "Download"], retry: ["up", "Try again"], delete: ["bin", "Delete"], cancel: ["shut", "Cancel upload"], dismiss: ["shut", "Remove from list"]};
const BAD = new Set(["delete", "cancel"]);
function drawDetails() {
  const f = find(open), box = $("#details");
  if (open && !f) { shut(); return drawDetails(); }
  box.hidden = !f; $("#app").classList.toggle("with-details", !!f);
  if (!f) return put(box, "");
  const more = detail && detail.id === f.id ? detail : {}, isFile = !f.local && f.actions.includes("delete");
  put(box, `<header>${paper(f)}<h3>${esc(f.name)}</h3><button class="square" data-shut aria-label="Close details">${icon("shut")}</button></header>
  ${f.problems.length ? `<div class="notes">${f.problems.map(p => `<div class="note ${isFile ? "" : "bad"}"><strong>${esc(p.why)}</strong>${esc(p.fix)}${p.upload ? `<button data-settle="${esc(p.upload)}">Dismiss</button>` : ""}</div>`).join("")}</div>` : ""}
  ${more.summary ? `<p>${esc(more.summary)}</p>` : ""}
  ${BUSY.has(f.state) && !f.total ? `<p>${esc(f.text)}.${f.asking ? "" : isFile ? " Its present content keeps answering until then." : f.replaces ? " The earlier version keeps answering until then." : ""}</p>` : ""}
  ${isFile && !f.known ? `<p>${brand} kept no details when it read this file. Read it again to see its pages and what is missing.</p>` : drawPages(f)}
  ${more.shots && more.shots.length ? `<section><h4>Pictures shown with answers</h4><div class="shots">${more.shots.map(s => `<figure><a href="${pic(f, s)}" target="_blank" rel="noopener"><img src="${pic(f, s)}" width="${+s.width}" height="${+s.height}" alt="${esc(s.caption || "Picture")}" loading="lazy"></a><figcaption title="${esc(s.caption)}">${[s.place && `${first(f.unit || "page")} ${+s.place}`, esc(s.caption)].filter(Boolean).join(": ")}</figcaption></figure>`).join("")}</div></section>` : ""}
  ${f.own_groups && f.own_groups.length ? `<p>Only ${both(f.own_groups)} can read this file. An administrator gave it groups of its own.</p>` : ""}
  ${more.history ? `<section><h4>History</h4><ul class="past">${more.history.map(h => `<li><span>${esc(h.text)}</span><span>${day(h.at)}</span></li>`).join("")}</ul></section>` : isFile ? "" : `<dl class="facts"><dt>Uploaded by</dt><dd>${esc(f.by)}</dd><dt>Size</dt><dd>${size(f.size)}</dd></dl>`}
  ${f.actions.length ? `<div class="acts">${f.actions.map(a => `<button class="btn ${BAD.has(a) ? "bad" : ""}" data-do="${a}"${f.asking ? " disabled" : ""}>${icon(DOES[a][0])}${DOES[a][1]}</button>`).join("")}</div>` : ""}`);
}
const pic = (f, s) => `api/files/${encodeURIComponent(f.id)}/pictures/${encodeURIComponent(s.id)}`;
function draw() { for (const id of picked) if (!find(id)) picked.delete(id); drawSets(); drawTools(); drawList(); drawDetails(); clock(); loadDetail(); }

/* More about the open file, again whenever its row changes */
let seen = "";
async function loadDetail() {
  const f = find(open), now = f && f.actions.includes("delete") && !f.local ? JSON.stringify([f.id, f.added, f.state, f.problems, f.pages]) : "";
  if (now === seen) return;
  seen = now; if (!now) return;
  try { const got = await ask("GET", `api/files/${encodeURIComponent(f.id)}`); if (open === got.id) { detail = got; drawDetails(); } } catch (e) { if (e.status !== 404) trouble(e); }
}
function shut() { open = null; detail = null; page = 0; seen = ""; }
function look(id) { shut(); open = id; draw(); const b = $("#details").querySelector("[data-shut]"); if (b) b.focus(); }
function leave() { const id = open; shut(); draw(); const r = document.querySelector(`tr[data-id="${CSS.escape(id)}"] [data-open]`); if (r) r.focus(); }

/* Messages and questions */
let quiet;
const say = t => { $("#said").textContent = t; clearTimeout(quiet); quiet = setTimeout(() => { $("#said").textContent = ""; }, Math.max(3500, t.length * 70)); };
function question(title, text, buttons, canClose = true) {
  return new Promise(done => {
    const d = $("#ask"); if (d.open) d.close("");
    d.innerHTML = `<h3 id="ask-title">${title}</h3>${text}${buttons.length ? `<div class="row">${buttons.map(b => `<button class="btn ${b[2] || ""}" data-n="${b[1]}">${b[0]}</button>`).join("")}</div>` : ""}`;
    d.returnValue = "";
    d.onclick = e => { const b = e.target.closest("[data-n]"); if (b) d.close(b.dataset.n); };
    d.oncancel = e => { if (!canClose) e.preventDefault(); };
    d.onclose = () => { const box = d.querySelector("input"); done({answer: d.returnValue, ticked: !!(box && box.checked)}); };
    d.showModal();
  });
}

/* Deleting, reading again */
const gone = f => f.actions.includes("delete") ? ask("POST", `api/files/${encodeURIComponent(f.id)}/delete`) : ask("POST", `api/uploads/${encodeURIComponent(f.id.replace("upload-", ""))}/remove`);
async function each(files, act, doing) {
  let done = 0, note = "";
  files.forEach(f => asking.set(f.id, doing)); picked.clear(); draw();
  for (const f of files) { try { const said = await act(f); done++; note = said.note || note; } catch (e) { if (over) break; note = `${f.name}: ${[e.message, e.fix].filter(Boolean).join(" ")}`; } }
  await refresh("all");
  files.forEach(f => asking.delete(f.id)); draw();
  return [done, note];
}
async function remove(files) {
  const mine = files.filter(f => f.local && f.state === "failed"), stuck = files.filter(f => !f.actions.length), docs = files.filter(f => f.actions.includes("delete"));
  if (mine.length) { local = local.filter(f => !mine.includes(f)); mine.forEach(f => picked.delete(f.id)); draw(); }
  const rest = files.filter(f => !f.local && f.actions.some(a => ["delete", "cancel", "dismiss"].includes(a)));
  if (!rest.length) { if (stuck.length) say(`${stuck[0].name} is on its way. Delete it once it is ready.`); return; }
  if (docs.length) {
    const one = docs.length === 1;
    const {answer} = await question(one ? `Delete ${esc(docs[0].name)}?` : `Delete ${docs.length} files?`,
      `<p>Answers stop using ${one ? "it" : "them"} at once, for ${people(docs)}. This can't be undone.</p>${one ? "" : `<ul>${docs.map(f => `<li>${esc(f.name)}</li>`).join("")}</ul>`}`,
      [["Cancel", "", ""], [one ? "Delete file" : `Delete ${docs.length} files`, "yes", "bad solid"]]);
    if (answer !== "yes") return;
  }
  const [done, note] = await each(rest, gone, docs.length ? "Deleting" : "Removing");
  say([done && docs.length ? (rest.length === 1 ? `${rest[0].name} deleted` : `${many(done, "file")} deleted`) + "." : "", stuck.length ? `${stuck[0].name} is on its way. Delete it once it is ready.` : "", note].filter(Boolean).join(" "));
}
async function again(files) {
  const can = files.filter(f => f.actions.includes("again")), left = files.length - can.length;
  const [done, note] = await each(can, f => ask("POST", `api/files/${encodeURIComponent(f.id)}/read-again`), `Asking ${brand}`);
  say([done ? `${done === 1 && can.length === 1 ? can[0].name : many(done, "file")} will be read again. ${done === 1 ? "Its" : "Their"} present content keeps answering until then.` : "", left ? `${many(left, "file")} can't be read again.` : "", note].filter(Boolean).join(" "));
}

/* Uploading: one file after another, each with its own row from the start */
let number = 0, sending = false;
const waiting = [];
const row = (file, more) => ({id: `local-${++number}`, local: true, set: set.id, file, name: file.name, state: "uploading", text: "Waiting to be uploaded", sent: 0, known: false, size: file.size, unit: "", pages: 0, page: 0, total: 0, figures: 0, pictures: [], tables: 0, missing: [], problems: [], own_groups: [], actions: ["cancel"], added: new Date().toISOString(), by: me.name, ...more});
const fail = (f, why, fix, retry) => Object.assign(f, {state: "failed", text: retry ? "Upload failed" : "Couldn't be read", request: null, problems: [{why, fix}], actions: retry ? ["retry", "dismiss"] : ["dismiss"]});
function refused(file) {
  const end = ending(file.name);
  if (file.folder) return ["This is a folder.", "Open it and drop the files in it."];
  if (["vsd", "vdx", "vsdm"].includes(end)) return [`This is an older Visio format, which ${brand} can't read.`, "Open it in Visio, save it as .vsdx and upload it again."];
  if (!me.types.includes("." + end)) return [`${brand} can't read ${end ? "." + end : "such"} files.`, `Upload ${me.readable}.`];
  if (!file.size) return ["This file is empty.", "Check the file on your computer and upload it again."];
  if (file.size > me.max_mb * 1048576) return [`This file is larger than ${me.max_mb} MB.`, "Split it into smaller files, or ask an administrator to raise the limit."];
  return null;
}
async function add(files, target) {
  if (!set || !files.length || over) return;
  const here = set, start = (file, more = {}) => { const f = row(file, more); local.push(f); waiting.push(f); draw(); send(); };
  const same = [];
  for (const file of files) {
    const no = refused(file);
    if (no) { local.push(fail(row(file, target ? {name: file.name} : {}), ...no)); continue; }
    if (target) { start(file, {replaces: target.id}); continue; }
    const old = all().find(f => f.name.toLowerCase() === file.name.toLowerCase() && !["failed", "interrupted"].includes(f.state));
    if (old) same.push([file, old]); else start(file);
  }
  draw();
  if (target) return say("The earlier version keeps answering until the new one has been read.");
  let always = "";
  for (let i = 0; i < same.length; i++) {
    const [file, old] = same[i], swap = old.actions.includes("replace"), rest = same.length - i - 1;
    let choice = always === "replace" && !swap ? "" : always;
    if (!choice) {
      const asked = await decide(file.name, old, swap, rest);
      choice = asked.answer; if (asked.ticked) always = choice;
    }
    if (over || set !== here && (!set || set.id !== here.id)) return;
    if (choice === "keep") start(file, {keep: true}); else if (choice === "replace") start(file, {replaces: old.id});
  }
}
const decide = (name, old, swap, rest) => question(`${esc(name)} is already in ${esc(set.name)}`,
  `<p>${old.by ? `Added by ${esc(old.by)}, ${day(old.added).replace("Today", "today")}. ` : ""}${swap ? "If you replace it, the earlier version keeps answering until the new one has been read completely." : "It is being read now, so it can't be replaced at the moment."}</p>${rest ? `<label><input type="checkbox">Do the same for ${rest === 1 ? "the other file" : `the other ${rest} files`} that ${rest === 1 ? "is" : "are"} already here</label>` : ""}`,
  [["Skip", "skip"], ["Keep both", "keep"], ...(swap ? [["Replace", "replace", "main"]] : [])]);
async function send() {
  if (sending) return;
  sending = true;
  let sent = 0, last = null;
  while (waiting.length && !over) {
    const f = waiting.shift();
    if (!local.includes(f) || f.state !== "uploading") continue;
    const {status, said} = await post(f);
    if (!local.includes(f)) continue;  // cancelled on the way
    if (status === 201) { local = local.filter(x => x !== f); if (set && set.id === f.set && !rows.some(r => r.id === said.id)) rows = [...rows, said]; sent++; last = f; if (open === f.id) { open = said.id; } await refresh("soon"); }
    else if (status === 401) { fail(f, "Your time here was over before this file was uploaded.", me.service ? "Sign in and upload it again." : "Open the page with a new link and upload it again.", false); finish(); }
    else if (status === 409 && said.same && set && set.id === f.set) {
      const {answer} = await decide(f.name, said.same, said.same.actions.includes("replace"), 0);
      if (answer === "keep") { f.keep = true; waiting.unshift(f); } else if (answer === "replace") { f.replaces = said.same.id; waiting.unshift(f); } else local = local.filter(x => x !== f);
      f.sent = 0; f.request = null; f.text = "Waiting to be uploaded";
    }
    else if (status && !AWAY.has(status)) fail(f, said.detail || `${brand} didn't take this file.`, said.fix || "Try again, or ask an administrator.", status >= 500 || status === 409 || said.again);
    else fail(f, "The connection broke off.", "Try again.", true);
    draw();
  }
  sending = false;
  if (sent) say(sent === 1 ? `${last.name} is uploaded. ${brand} reads it next.` : `${many(sent, "file")} are uploaded. ${brand} reads them one after another.`);
}
/* A file goes in one request, or in pieces if it is large: servers and filters in front of Sauron
   limit the size of one request. If they refuse even that, the pieces get smaller. */
let most = 8 << 20;
const LEAST = 1 << 19, pause = ms => new Promise(done => setTimeout(done, ms));
const newKey = () => [...crypto.getRandomValues(new Uint8Array(16))].map(n => n.toString(16).padStart(2, "0")).join("");
async function post(f) {
  const total = f.file.size, away = got => !got.status || AWAY.has(got.status);
  let tries = 0, got = {status: 0, said: {}};
  while (!over && local.includes(f)) {
    if (!f.key && total > most) Object.assign(f, {key: newKey(), at: 0});
    const next = !!f.key && f.at < total, body = next ? f.file.slice(f.at, f.at + most) : f.key ? null : f.file;
    got = await request(f, body, next);
    if (got.status === 413 && got.said.again && body && body.size > LEAST) { most = Math.max(LEAST, Math.floor(Math.min(most, body.size) / 2)); continue; }
    if (got.said.again && got.status === 409) f.at = 0;  // Sauron no longer has the pieces
    if (!next || !(got.status === 200 || away(got))) return got;
    const on = got.status === 200 && got.said.have > f.at;
    if (got.status === 200) f.at = got.said.have;
    if (!got.status) most = Math.max(LEAST, Math.floor(most / 2));
    if (on) tries = 0; else if (++tries > 5) return {status: 0, said: {}}; else await pause(tries * 2000);
  }
  return got;
}
function request(f, body, piece) {
  return new Promise(done => {
    const x = f.request = new XMLHttpRequest(), total = f.file.size, before = f.key ? f.at : 0;
    x.open("POST", piece ? `api/datasets/${f.set}/pieces/${f.key}` : `api/datasets/${f.set}/files`);
    if (piece) x.setRequestHeader("X-At", f.at);
    else {
      x.setRequestHeader("X-File-Name", encodeURIComponent(f.name));
      if (f.key) { x.setRequestHeader("X-Pieces", f.key); x.setRequestHeader("X-Size", total); }
      if (f.keep) x.setRequestHeader("X-If-Exists", "keep");
      if (f.replaces) x.setRequestHeader("X-Replaces", f.replaces);
    }
    const show = part => { f.sent = Math.min(1, part / total); f.text = f.sent < 1 ? `Uploading, ${Math.floor(f.sent * 100)}%` : "Uploading, nearly done"; drawList(); if (open === f.id) drawDetails(); };
    x.upload.onprogress = e => { if (body && e.lengthComputable) show(before + Math.min(1, e.loaded / e.total) * body.size); };
    x.onload = () => { let said = {}; try { said = JSON.parse(x.responseText); } catch (e) { /* not from Sauron */ } if (x.status >= 400 && !said.detail) said = between(x.status); done({status: x.status, said}); };
    x.onerror = x.onabort = () => done({status: 0, said: {}});
    const form = new FormData(); if (body) form.append("file", body, "file");
    x.send(body ? form : null); show(before);
  });
}
let target = null;
function act(what, f) {
  if (!f) return;
  if (what === "details") look(f.id);
  else if (what === "replace") { target = f; $("#chosen").multiple = false; $("#chosen").click(); }
  else if (what === "again") again([f]);
  else if (what === "download") { const a = document.createElement("a"); a.href = `api/files/${encodeURIComponent(f.id)}/original`; a.download = f.name; document.body.append(a); a.click(); a.remove(); }
  else if (what === "retry") { Object.assign(f, {state: "uploading", text: "Waiting to be uploaded", problems: [], actions: ["cancel"], sent: 0}); waiting.push(f); draw(); send(); }
  else if (what === "cancel" && f.local) { local = local.filter(x => x !== f); if (f.request) f.request.abort(); draw(); }
  else remove([f]);
}

/* The menu of a row */
let menu;
const noMenu = back => { if (!menu) return; const from = menu.from; menu.remove(); menu = null; if (back) { const r = document.querySelector(`tr[data-id="${CSS.escape(from)}"] [data-more]`); if (r) r.focus(); } };
function openMenu(button, f) {
  noMenu(); const at = button.getBoundingClientRect();
  menu = document.createElement("div"); menu.className = "menu"; menu.setAttribute("role", "menu"); menu.from = f.id;
  menu.innerHTML = ["details", ...(f.asking ? [] : f.actions)].map(a => `<button role="menuitem" data-item="${a}" class="${BAD.has(a) ? "bad" : ""}">${icon(DOES[a][0])}${DOES[a][1]}</button>`).join("");
  document.body.append(menu);
  menu.style.left = `${Math.max(8, at.right - menu.offsetWidth)}px`; menu.style.top = `${Math.min(at.bottom + 4, innerHeight - menu.offsetHeight - 8)}px`;
  menu.querySelector("button").focus();
}

document.addEventListener("click", e => {
  const at = s => e.target.closest(s), tr = at("tr[data-id]"), f = tr && find(tr.dataset.id);
  if (menu && !at(".menu") && !at("[data-more]")) noMenu();
  if (over || at("dialog")) return;
  if (at("[data-set]")) { const id = +at("[data-set]").dataset.set; if (!set || set.id !== id) { choose(me.datasets.find(d => d.id === id)); refresh("soon"); } }
  else if (at("[data-add]")) { target = null; $("#chosen").multiple = true; $("#chosen").click(); }
  else if (at("[data-show]")) { show = at("[data-show]").dataset.show; draw(); }
  else if (at("[data-reset]")) { show = "all"; words = $("#words").value = ""; draw(); }
  else if (at("[data-sort]")) { const id = at("[data-sort]").dataset.sort; by = [id, by[0] === id ? -by[1] : id === "name" || id === "state" ? 1 : -1]; draw(); }
  else if (at("#every")) { const files = shown(), every = files.every(x => picked.has(x.id)); files.forEach(x => every ? picked.delete(x.id) : picked.add(x.id)); draw(); }
  else if (at("[data-pick]") && f) { if (picked.has(f.id)) picked.delete(f.id); else picked.add(f.id); draw(); }
  else if (at("[data-all]")) { const files = all().filter(x => picked.has(x.id) && !x.asking), what = at("[data-all]").dataset.all; if (what === "delete") remove(files); else if (what === "again") again(files); else { picked.clear(); draw(); } }
  else if (at("[data-more]") && f) { if (menu && menu.from === f.id) noMenu(true); else openMenu(at("[data-more]"), f); }
  else if (at("[data-item]")) { const x = find(menu.from), what = at("[data-item]").dataset.item; noMenu(true); act(what, x); }
  else if (at("[data-do]")) act(at("[data-do]").dataset.do, find(open));
  else if (at("[data-settle]")) { at("[data-settle]").disabled = true; each([{name: "", id: at("[data-settle]").dataset.settle}], u => ask("POST", `api/uploads/${encodeURIComponent(u.id)}/remove`)); }
  else if (at("[data-page]")) { page = +at("[data-page]").dataset.page; drawDetails(); }
  else if (at("[data-shut]")) leave();
  else if (at("#leave")) ask("POST", "sign-out").then(() => location.replace("./?choose=1&out=1"), trouble);
  else if (at("#theme")) { const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark"; document.documentElement.dataset.theme = next; try { localStorage.setItem("sauron-theme", next); } catch (err) { /* storage is off */ } }
  else if (f && !at("input")) { if (open === f.id) leave(); else look(f.id); }
});
document.addEventListener("keydown", e => {
  if (menu && (e.key === "ArrowDown" || e.key === "ArrowUp")) { const b = [...menu.querySelectorAll("button")]; b[(b.indexOf(document.activeElement) + (e.key === "ArrowDown" ? 1 : -1) + b.length) % b.length].focus(); e.preventDefault(); }
  if (menu && e.key === "Tab") noMenu(true);
  if (e.key === "Escape" && !$("#ask").open) { if (menu) noMenu(true); else if (open) leave(); else if (picked.size) { picked.clear(); draw(); } }
});
$("#words").addEventListener("input", e => { words = e.target.value; drawList(); });
$("#set-choice").addEventListener("change", e => { choose(me.datasets.find(d => d.id === +e.target.value)); refresh("soon"); });
$("#chosen").addEventListener("change", e => { const files = [...e.target.files]; e.target.value = ""; const old = target; target = null; add(files, old); });
let inside = 0;
const area = $("#files"), hasFiles = e => e.dataTransfer && [...e.dataTransfer.types].includes("Files");
document.addEventListener("dragover", e => { if (hasFiles(e)) { e.preventDefault(); if (!area.contains(e.target)) e.dataTransfer.dropEffect = "none"; } });
document.addEventListener("drop", e => { if (hasFiles(e)) e.preventDefault(); });  // a file dropped beside the list must not replace the page
area.addEventListener("dragenter", e => { if (!hasFiles(e) || !set || over) return; e.preventDefault(); inside++; area.classList.add("over"); });
area.addEventListener("dragleave", () => { if (--inside <= 0) { inside = 0; area.classList.remove("over"); } });
area.addEventListener("drop", e => {
  inside = 0; area.classList.remove("over"); if (!hasFiles(e)) return; e.preventDefault();
  const items = [...e.dataTransfer.items].filter(i => i.kind === "file").map(i => ({entry: i.webkitGetAsEntry && i.webkitGetAsEntry(), file: i.getAsFile()}));
  add(items.map(({entry, file}) => entry && entry.isDirectory ? {name: entry.name, size: 0, folder: true} : file).filter(Boolean));
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh("all"); });
addEventListener("beforeunload", e => { if (!over && local.some(f => f.state === "uploading")) e.preventDefault(); });
setInterval(clock, 15000);
drawList();
refresh("all");
