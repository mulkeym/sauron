// The Playground: asks a question and shows each step while Sauron works on it.
(() => {
  const $ = id => document.getElementById(id);
  const STEPS = {
    cache_check: 'Look for an earlier answer', scope: 'Check which documents count', classify: 'Choose how to search', structured_lookup: 'Look in tables',
    retrieve: 'Find passages', enrich: 'Look in the knowledge graph', synthesize: 'Write and check the answer',
  };
  // A step begins when these are done. The others take no time or only happen for some questions, so they just appear.
  const AFTER = {cache_check: [], classify: ['cache_check'], retrieve: ['classify'], enrich: ['classify'], synthesize: ['retrieve', 'enrich']};
  const seconds = ms => ms < 9950 ? `${(ms / 1000).toFixed(1)} s` : ms < 60000 ? `${Math.round(ms / 1000)} s` : `${Math.floor(ms / 60000)} min ${Math.round(ms % 60000 / 1000)} s`;

  function make(tag, about = {}, ...children) {
    const element = Object.assign(document.createElement(tag), about);
    element.append(...children);
    return element;
  }
  function icon(name) {
    const picture = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    picture.setAttribute('class', 'i');
    picture.setAttribute('aria-hidden', 'true');
    use.setAttribute('href', `/admin/static/icons.svg#${name}`);
    picture.append(use);
    return picture;
  }

  // The list of steps. Those that are done can be opened while the others still run.
  function progress(place) {
    const rows = {};
    for (const [step, name] of Object.entries(STEPS)) {
      const time = make('span', {className: 'trace-time'}), label = make('span', {textContent: name}), mark = make('span', {className: 'trace-mark'});
      rows[step] = {row: make('li', {className: 'idle', hidden: !AFTER[step]}, make('div', {className: 'trace-line'}, mark, label, time)), mark, label, time, name};
    }
    place.replaceChildren(make('ol', {className: 'trace'}, ...Object.values(rows).map(r => r.row)));
    place.hidden = false;
    return {
      running(step, since, now) {
        const {row, mark, label, time, name} = rows[step];
        if (row.className !== 'running') { row.className = 'running'; mark.replaceChildren(icon('queue')); }
        const text = now ? `${name}: ${now}` : name;
        if (label.textContent !== text) label.textContent = text;
        time.textContent = seconds(Date.now() - since);
      },
      done({step, time, detail}) {
        if (!rows[step]) return;
        const body = make('div', {className: 'trace-detail'});
        body.innerHTML = detail || '';  // made by a template, which escapes what comes from documents
        rows[step].row.className = '';
        rows[step].row.hidden = false;
        rows[step].row.replaceChildren(make('details', {}, make('summary', {}, icon('ok'), make('span', {textContent: STEPS[step]}), make('span', {className: 'trace-time', textContent: seconds(1000 * time)})), body));
      },
    };
  }

  function failed(place, message) {
    const [first, ...more] = String(message).trim().split('\n');
    place.replaceChildren(make('p', {className: 'status-err', textContent: first}));
    if (more.length) place.append(make('details', {}, make('summary', {textContent: 'Technical details'}), make('pre', {textContent: more.join('\n')})));
  }

  function listen(id, place) {
    const output = make('div', {id: 'stream-output', className: 'result-answer'}), source = new EventSource(`/admin/api/playground/stream/${id}`);
    let text = '';
    place.replaceChildren(make('article', {className: 'result-card'}, output));
    source.onmessage = event => {
      const data = JSON.parse(event.data);
      if (data.token) SauronMarkdown.render(output, text += data.token, {streaming: true});
      if (data.done) { source.close(); SauronMarkdown.render(output, data.answer ?? text); }
      if (data.error) { source.close(); failed(output, data.error); }
    };
    source.onerror = () => source.close();
    return source;
  }

  async function ask(form) {
    const results = $('play-results'), place = $('play-progress'), about = new FormData(form);
    about.set('play_user', about.get('play_user') === '__custom__' ? about.get('play_custom_groups').trim() : about.get('play_user'));
    about.set('skip_cache', String(form.elements.skip_cache.checked));
    if (!about.get('play_user')) { failed(results, 'Enter the groups to ask with.'); $('play_custom_groups').focus(); return; }
    results.replaceChildren();
    const list = progress(place), began = {cache_check: Date.now()}, done = new Set();
    let stream;
    try {
      const {query_id: id, error} = await (await fetch('/admin/api/playground/start', {method: 'POST', body: new URLSearchParams(about)})).json();
      if (!id) throw new Error(error || 'The question was not accepted.');
      for (;;) {
        await new Promise(next => setTimeout(next, 500));
        const now = await (await fetch(`/admin/api/playground/status/${id}`)).json();
        for (const step of now.completed_steps || []) if (!done.has(step.step)) { done.add(step.step); list.done(step); }
        if (now.step === 'complete') {
          // The complete result counts: it has the sources, notes and pictures that a stream lacks.
          results.innerHTML = now.result_html;
          SauronMarkdown.renderResult(results);
          return;
        }
        if (now.step === 'error') { failed(results, now.error); return; }
        if (now.step === 'streaming') { stream ||= listen(id, results); began.synthesize ||= Date.now(); list.running('synthesize', began.synthesize); continue; }
        for (const [step, before] of Object.entries(AFTER)) {
          if (done.has(step) || !before.every(name => done.has(name))) continue;
          began[step] ||= Date.now();
          list.running(step, began[step], ['classify', 'synthesize'].includes(step) ? now.active_substep : '');
        }
      }
    } catch (error) {
      failed(results, error.message);
    } finally {
      stream?.close();
      place.hidden = true;
    }
  }

  $('play-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = $('ask-btn');
    button.disabled = true;
    button.textContent = 'Working…';
    await ask(event.target);
    button.disabled = false;
    button.textContent = 'Ask';
  });

  // “Ask again” on the page Questions brings the question along.
  try {
    const again = sessionStorage.getItem('sauron-ask');
    if (again) { $('play_question').value = again; $('play_question').focus(); }
    sessionStorage.removeItem('sauron-ask');
  } catch { /* Without storage the field stays empty. */ }
})();
