// The knowledge graph, drawn flat (Cosmos) or in space (3D Force Graph).
const el = id => document.getElementById(id);
const read = JSON.parse(el('graph-data').textContent);
const own = {nodes: [], links: []};  // what the chosen dataset and persona allow
const canDraw = !!document.createElement('canvas').getContext('webgl2');  // both views need it
let cosmosGraph = null, forceGraph = null, shown = null;

// Three colours can be told apart by everyone, so the three most frequent kinds have one. It stays
// with the kind, whatever is filtered.
const kinds = nodes => nodes.reduce((all, n) => all.set(n.type, (all.get(n.type) || 0) + 1), new Map());
const often = [...kinds(read.entities)].sort((a, b) => b[1] - a[1]).slice(0, 3).map(([kind]) => kind);
const ink = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const inkOf = node => node.found ? ink('--ink') : ink(often.includes(node.type) ? `--g${often.indexOf(node.type) + 1}` : '--g0');
function numbers(colour, strength = 1) {
  const n = parseInt(colour.slice(1), 16);
  return [(n >> 16) / 255, (n >> 8 & 255) / 255, (n & 255) / 255, strength];
}
const end = side => side.id ?? side;  // 3D Force Graph replaces names by the nodes themselves

function take(entities, relationships) {
  const byName = new Map(entities.map(e => [e.name, {id: e.name, type: e.type, connections: 0}]));
  for (const r of relationships) for (const name of [r.source, r.target]) {
    if (!byName.has(name)) byName.set(name, {id: name, type: 'unknown', connections: 0});
    byName.get(name).connections++;
  }
  own.nodes = [...byName.values()];
  own.links = relationships.map(r => ({source: r.source, target: r.target, label: r.label || ''}));
  const counts = kinds(own.nodes);
  el('kg-filter').replaceChildren(new Option('All kinds', ''), ...[...counts].sort().map(([kind, count]) => new Option(`${kind} (${count})`, kind)));
  el('kg-key').replaceChildren(...[...often.filter(kind => counts.has(kind)), 'Other kinds'].map(kind => {
    const item = document.createElement('li'), colour = document.createElement('i');
    colour.className = often.includes(kind) ? `g${often.indexOf(kind) + 1}` : 'g0';
    item.append(colour, kind);
    return item;
  }));
}

function draw() {
  const kind = el('kg-filter').value, words = el('kg-search').value.trim().toLowerCase();
  let nodes = own.nodes.filter(n => !kind || n.type === kind);
  if (words) {
    const found = new Set(nodes.filter(n => n.id.toLowerCase().includes(words)).map(n => n.id)), near = new Set(found);
    for (const l of own.links) { if (found.has(l.source)) near.add(l.target); if (found.has(l.target)) near.add(l.source); }
    nodes = nodes.filter(n => near.has(n.id)).map(n => ({...n, found: found.has(n.id)}));
  }
  const names = new Set(nodes.map(n => n.id));
  shown = {nodes, links: own.links.filter(l => names.has(l.source) && names.has(l.target)).map(l => ({...l}))};
  el('graph-tip').hidden = true;
  el('graph-status').textContent = nodes.length ? '' : words || kind ? 'Nothing fits.' : 'The graph is empty. It grows when documents are read.';
  // A graph that isn't taken down goes on moving in the background.
  cosmosGraph?.destroy();
  forceGraph?._destructor();
  cosmosGraph = forceGraph = null;
  el('graph-container').replaceChildren();
  if (!nodes.length) return;
  if (!canDraw) { el('graph-status').textContent = "This browser can't draw the graph, because it lacks 3D graphics (WebGL). All names are in the table."; return; }
  if (el('kg-renderer').value === '3d') drawInSpace(shown); else drawFlat(shown);
}

function drawFlat({nodes, links}) {
  const place = new Map(nodes.map((n, i) => [n.id, i])), space = 4096;
  // Start in a spiral around the middle of the space. Gravity pulls the nodes there,
  // so a start anywhere else makes the whole graph wander out of the picture.
  const positions = new Float32Array(nodes.flatMap((_, i) => [space / 2 + 10 * Math.sqrt(i) * Math.cos(2.4 * i), space / 2 + 10 * Math.sqrt(i) * Math.sin(2.4 * i)]));
  const colours = new Float32Array(nodes.flatMap(n => numbers(inkOf(n))));
  const sizes = new Float32Array(nodes.map(n => Math.max(6, Math.min(18, 1.5 * n.connections + 5))));
  const pairs = links.map(l => [place.get(l.source), place.get(l.target)]);
  const line = numbers(ink('--g0'), .5);

  // Keep the whole graph in the picture while it settles, until the user takes over
  const stepsToSettle = 300;
  let step = 0, userTookOver = false;

  function pick(index) {
    const chosen = nodes[index];
    const with_ = new Set([index]), lines = new Set();
    pairs.forEach(([a, b], i) => { if (a === index || b === index) { with_.add(a).add(b); lines.add(i); } });
    const strong = numbers(ink('--ink'));
    graph.setPointColors(chosen ? new Float32Array(nodes.flatMap((n, i) => i === index ? strong : numbers(inkOf(n), with_.has(i) ? 1 : .12))) : colours);
    graph.setPointSizes(chosen ? sizes.map((size, i) => i === index ? Math.max(14, size) : with_.has(i) ? size : 4) : sizes);
    graph.setLinkColors(new Float32Array(links.flatMap((_, i) => !chosen ? line : lines.has(i) ? numbers(ink('--ink'), .7) : numbers(ink('--g0'), .06))));
    graph.render();
    if (chosen) showDetail(chosen);
  }

  const graph = new Cosmos.Graph(el('graph-container'), {
    backgroundColor: ink('--rail'), spaceSize: space, pointSizeScale: 1, linkWidth: 1.5, linkColor: line, curvedLinks: true, renderLinks: true,
    simulationFriction: .85, simulationGravity: .25, simulationRepulsion: 1, simulationLinkSpring: .3, fitViewOnInit: false,
    onSimulationTick: () => {
      step++;
      if (!userTookOver && step <= stepsToSettle && step % 10 === 0) graph.fitView(100);
    },
    onZoomStart: (event, userDriven) => { if (userDriven) userTookOver = true; },
    onClick: index => { userTookOver = true; pick(index); },
    onPointMouseOver: index => { if (nodes[index]) showTip(nodes[index]); },
    onPointMouseOut: () => { el('graph-tip').hidden = true; },
  });
  cosmosGraph = graph;
  graph.setPointPositions(positions);
  graph.setPointColors(colours);
  graph.setPointSizes(sizes);
  graph.setLinks(new Float32Array(pairs.flat()));
  graph.render();
}

function drawInSpace({nodes, links}) {
  const line = ink('--g0');
  forceGraph = ForceGraph3D()(el('graph-container'))
    .width(el('graph-container').clientWidth).height(el('graph-container').clientHeight)
    .graphData({nodes, links}).backgroundColor(ink('--rail')).showNavInfo(false)
    .nodeColor(inkOf).nodeVal(n => Math.max(3, Math.min(20, 2 * n.connections + 3))).nodeOpacity(.9)
    .linkColor(() => line).linkWidth(1).linkOpacity(.5).linkDirectionalArrowLength(4).linkDirectionalArrowRelPos(1)
    .onNodeHover(n => { if (n) showTip(n); else el('graph-tip').hidden = true; })
    .onNodeClick(n => {
      const ratio = 1 + 200 / Math.hypot(n.x, n.y, n.z);
      forceGraph.cameraPosition({x: n.x * ratio, y: n.y * ratio, z: n.z * ratio}, n, matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 1000);
      showDetail(n);
    });
  forceGraph.d3Force('charge').strength(-80);
  forceGraph.d3Force('link').distance(60);
}

const count = n => `${n} connection${n === 1 ? '' : 's'}`;

// Names come from documents, so they are only ever set as text.
function showTip(node) {
  const name = document.createElement('strong'), more = document.createElement('span');
  name.textContent = node.id;
  more.textContent = `${node.type}, ${count(node.connections)}`;
  el('graph-tip').replaceChildren(name, more);
  el('graph-tip').hidden = false;
}

function showDetail(node) {
  el('detail-title').textContent = node.id;
  el('detail-text').textContent = `${node.type}, ${count(node.connections)}`;
  const rows = own.links.filter(l => end(l.source) === node.id || end(l.target) === node.id).map(l => {
    const row = document.createElement('tr'), name = document.createElement('td'), how = document.createElement('td');
    name.className = 't';
    name.textContent = end(l.source) === node.id ? end(l.target) : end(l.source);
    how.textContent = l.label;
    row.append(name, how);
    return row;
  });
  el('detail-table').tBodies[0].replaceChildren(...rows);
  el('detail-table').hidden = !rows.length;
  el('node-detail').hidden = false;
}

el('graph-container').addEventListener('mousemove', event => {
  el('graph-tip').style.left = `${Math.min(event.clientX + 14, innerWidth - 270)}px`;
  el('graph-tip').style.top = `${event.clientY + 14}px`;
});
el('kg-renderer').addEventListener('change', draw);
el('kg-filter').addEventListener('change', draw);
let typing;
el('kg-search').addEventListener('input', () => { clearTimeout(typing); typing = setTimeout(draw, 250); });
for (const id of ['kg-app', 'kg-persona']) el(id).addEventListener('change', async () => {
  const query = new URLSearchParams({groups: el('kg-persona').value, app_id: el('kg-app').value || '0'});
  const answer = await fetch(`/admin/api/knowledge-graph/filtered?${query}`);
  if (!answer.ok) { el('graph-status').textContent = 'The graph could not be loaded. Reload the page.'; return; }
  const {entities, relationships} = await answer.json();
  take(entities, relationships);
  draw();
});
document.addEventListener('sauron:theme', draw);

// Building it again, as a whole or only what is incomplete. Only one of them can run, and both places show its progress.
const builders = [el('kg-rebuild-button'), el('kg-complete-button')].filter(Boolean);
const WORDS = {queued: 'waiting', complete: 'finished', failed: 'failed'};
async function rebuildState() {
  const answer = await fetch('/admin/api/knowledge-graph/rebuild');
  if (!answer.ok) throw Object.assign(new Error('The progress could not be loaded. Reload the page.'), {over: [401, 403].includes(answer.status)});
  const {running, jobs} = await answer.json();
  for (const button of builders) button.disabled = running;
  el('kg-rebuild-jobs').replaceChildren(...jobs.map(job => {
    const item = document.createElement('li');
    item.textContent = [`${job.filename}: ${WORDS[job.status] || 'in progress'}`, job.error || job.progress, ...job.warnings].filter(Boolean).join('. ');
    return item;
  }));
  el('kg-rebuild-details').hidden = !jobs.length;
  if (jobs.length) {
    const failed = jobs.filter(job => job.status === 'failed').length, done = jobs.filter(job => ['complete', 'failed'].includes(job.status)).length;
    for (const place of [el('kg-rebuild-message'), el('kg-complete-message')]) if (place) place.textContent = running ? `${done} of ${jobs.length} documents are done.`
      : `Finished. ${failed ? `${failed} of ${jobs.length} documents failed.` : 'Reload this page to see the new graph.'}`;
  }
  if (running) setTimeout(watch, 3000);
}
async function watch() {
  try { await rebuildState(); } catch (error) {
    el('kg-rebuild-message').textContent = error.message;
    if (!error.over) setTimeout(watch, 5000);
  }
}
const build = (only, message) => async event => {
  for (const button of builders) button.disabled = true;
  try {
    const answer = await fetch(`/admin/api/knowledge-graph/rebuild${only}`, {method: 'POST'}), {queued, detail} = await answer.json();
    if (!answer.ok) throw new Error(detail || 'That did not start. Try again.');
    message.textContent = queued === 1 ? '1 document is waiting.' : `${queued} documents are waiting.`;
    await rebuildState();
  } catch (error) {
    message.textContent = error.message;
    for (const button of builders) button.disabled = false;
  }
};
el('kg-rebuild-button').addEventListener('click', build('', el('kg-rebuild-message')));
el('kg-complete-button')?.addEventListener('click', build('?only=incomplete', el('kg-complete-message')));

take(read.entities, read.relationships);
draw();
watch();
