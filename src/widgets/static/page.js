/* The chat. Messages and the sign-in stay in this browser tab; Sauron keeps neither. */
(() => {
  'use strict';
  const {make, render, picture} = SauronAnswer, $ = id => document.getElementById(id), body = document.body;
  const preview = 'preview' in body.dataset, framed = window.parent !== window, button = framed && location.hash === '#button';
  let widget = JSON.parse(body.dataset.widget);
  const here = `${body.dataset.base}/${encodeURIComponent(widget.slug)}`, KEY = `sauron-chat-${widget.slug}`;
  const talk = $('talk'), box = $('question');

  // Kept in the tab. Some browsers keep nothing for frames: then it lasts until the page is loaded again.
  const fresh = () => ({tab: [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, '0')).join(''), session: null, messages: []});
  let kept = fresh();
  try { kept = {...kept, ...JSON.parse(sessionStorage.getItem(KEY) || '{}')}; } catch { /* as if it were new */ }
  function keep() {
    if (preview) return;
    try { sessionStorage.setItem(KEY, JSON.stringify(kept)); } catch { /* nothing is kept */ }
  }

  const icon = name => {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    svg.setAttribute('class', 'i'); svg.setAttribute('aria-hidden', 'true'); use.setAttribute('href', `#${name}`); svg.append(use);
    return svg;
  };
  const act = (text, run, className = 'btn main') => { const made = make('button', {type: 'button', className, textContent: text}); made.addEventListener('click', run); return made; };
  const large = new Map(); // the large pictures that were already fetched
  async function enlarge(ref, small, title) {
    const shown = $('large').querySelector('img'), said = $('large').querySelector('p'), mine = shown.dataset.sha = ref.sha;
    shown.src = large.get(mine) || small; shown.alt = title;
    shown.width = ref.width; shown.height = ref.height; // the same for both, so that nothing jumps
    said.textContent = 'Loading the large picture'; said.hidden = large.has(mine);
    $('large').showModal();
    if (large.has(mine)) return;
    const data = await fetched(ref, 'large').catch(() => null);
    if (data) large.set(mine, data);
    if (shown.dataset.sha !== mine) return; // another one by now
    if (data) { shown.src = data; said.hidden = true; } else said.textContent = "The large picture couldn't be loaded. This is the small one.";
  }

  let asking = null; // what stops the running question
  let away = new AbortController(); // and what stops the pictures of a chat that is over
  let state = 'ready'; // or signed_out, no_access

  function show(message) {
    if (message.role === 'user') return make('p', {className: 'mine', textContent: message.content});
    const sources = message.sources || [], list = make('div', {className: 'sources'}, make('h2', {textContent: sources.length === 1 ? 'Source' : 'Sources'}));
    const open = number => { const one = list.querySelectorAll('details')[number - 1]; if (one) { one.open = true; one.querySelector('summary').focus(); one.scrollIntoView({block: 'nearest'}); } };
    sources.forEach((source, i) => {
      const inside = make('details', {}, make('summary', {}, `${i + 1}. ${source.name}`, make('small', {textContent: source.place || ''})));
      if (source.text) inside.append(make('blockquote', {textContent: source.text}));
      if (/^https?:\/\//.test(source.link || '')) inside.append(make('a', {href: source.link, target: '_blank', rel: 'noopener noreferrer', textContent: 'Open the document'}));
      list.append(inside);
    });
    const answer = make('div', {className: 'answer'}, render(message.content, {sources: sources.length, open}));
    for (const note of message.notes || []) answer.append(make('p', {className: 'note'}, icon('odd'), make('span', {textContent: note})));
    if (sources.length) answer.append(list);
    answer.querySelectorAll('figure').forEach(f => { const ref = message.pictures?.[f.dataset.number]; picture(f, ref, () => fetched(ref, 'small'), enlarge); });
    return answer;
  }

  const trouble = (text, ...more) => { const made = make('div', {className: 'trouble'}, make('p', {textContent: text}), ...more); made.setAttribute('role', 'alert'); return made; };

  function gate(text, name = 'Sign in to ask', again = '') {
    const made = make('div', {className: 'stop'}, act(name, () => sign_in(made, again)));
    made.append(make('p', {textContent: text}));
    return made;
  }

  function draw() {
    const signedIn = state === 'ready' && (!widget.signed || kept.session);
    $('title').textContent = document.title = widget.title;
    $('close').hidden = !button;
    $('anew').hidden = $('foot').hidden = !signedIn;
    $('leave').hidden = !widget.signed;
    $('under').textContent = widget.signed ? `Signed in as ${kept.session?.name || ''}`
      : `Please don't enter personal details. Questions are kept${widget.days ? ` for ${widget.days} ${widget.days === 1 ? 'day' : 'days'}` : ''}.`;
    const first = kept.messages.length ? kept.messages.map(show) : [make('p', {className: 'hello', textContent: widget.greeting})];
    talk.replaceChildren(...first);
    if (signedIn && !kept.messages.length && widget.questions.length)
      talk.append(make('div', {className: 'try'}, ...widget.questions.map(q => act(q, () => ask(q), ''))));
    if (!signedIn && state !== 'no_access')
      talk.append(state === 'signed_out' ? gate('You are signed out. Sign in again to go on.', 'Sign in again')
        : gate("Your company's sign-in opens in a small window. You get answers only from documents that you may see."));
    hold(preview);
    talk.scrollTop = kept.messages.length ? talk.scrollHeight : 0;
  }

  function hold(on) { box.disabled = $('go').disabled = on; }
  function grow() { box.style.height = 'auto'; box.style.height = `${Math.min(box.scrollHeight, 150)}px`; }
  function write(text) { box.value = text; grow(); }
  const focus = () => { if (!$('foot').hidden && !box.disabled && matchMedia('(hover: hover)').matches) box.focus({preventScroll: true}); };

  function refused(said, question) {
    asking = null;
    if (question && !box.value) write(question);
    if (said.kind === 'signed_out') {
      kept.session = null; state = 'signed_out'; keep(); draw();
      talk.lastElementChild.scrollIntoView({block: 'nearest'});
    } else if (said.kind === 'no_access') {
      state = 'no_access'; draw();
      const box = trouble(said.text);
      if (said.note) box.append(make('p', {textContent: 'Pass this on to the people who run this chat:'}), make('p', {className: 'pass-on', textContent: said.note}));
      talk.replaceChildren(box);
      if (widget.signed) { const again = gate('', 'Use another account', '?again=1'); again.lastElementChild.remove(); talk.append(again); }
    } else {
      let text = said.text;
      if (said.again_at) {
        const at = new Date(said.again_at * 1000), today = at.toDateString() === new Date().toDateString();
        text += ` You can ask again ${today ? 'at' : 'on'} ${at.toLocaleString([], {...(today ? {} : {weekday: 'long'}), hour: 'numeric', minute: '2-digit'})}.`;
      }
      talk.append(trouble(text));
      talk.lastElementChild.scrollIntoView({block: 'nearest'});
      hold(false); focus();
    }
  }

  const headers = () => kept.session ? {'X-Sauron-Chat': kept.session.session} : {};
  const call = (path, form, signal) => fetch(here + path, {method: form ? 'POST' : 'GET', headers: headers(), body: form && new URLSearchParams(form), credentials: 'omit', signal});
  const UNREACHED = {kind: 'unreached', text: `${document.documentElement.dataset.brand} can't be reached right now. Check your connection, and ask again.`};
  async function problem(response) { try { const said = await response.json(); return said.text ? said : UNREACHED; } catch { return UNREACHED; } }

  /** A picture as data. An error with `final` tells why there will never be one. */
  async function fetched(ref, size) {
    const response = await call('/picture', {doc: ref.doc, figure: ref.figure, sha: ref.sha, size}, away.signal);
    if (!response.ok) throw Object.assign(new Error(), {final: response.status === 404 ? (await problem(response)).text : ''});
    const reader = new FileReader(), read = new Promise((done, failed) => { reader.onload = () => done(reader.result); reader.onerror = failed; });
    reader.readAsDataURL(await response.blob());
    return read;
  }

  async function* events(response) {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    for (let rest = ''; ;) {
      const {value, done} = await reader.read();
      if (done) return;
      const parts = (rest + value).split('\n\n');
      rest = parts.pop();
      for (const part of parts) if (part.startsWith('data: ')) yield JSON.parse(part.slice(6));
    }
  }

  async function ask(question) {
    question = question.trim();
    if (!question || asking || preview) return;
    const mine = asking = new AbortController(), steps = make('ul', {className: 'steps'}), asked = show({role: 'user', content: question});
    talk.querySelectorAll('.trouble, .hello, .try, .failed').forEach(e => e.remove());
    talk.append(asked, steps);
    write(''); hold(true);
    talk.scrollTop = talk.scrollHeight;
    const doing = new Map();
    function step(key, text) {
      steps.querySelector('.line')?.remove();
      steps.querySelector('.now')?.classList.remove('now');
      steps.querySelectorAll('li:not(.now) > i').forEach(e => e.replaceWith(icon('ok')));
      const made = make('li', {className: key === 'line' ? 'now line' : 'now'}, make('i', {className: 'turn'}), make('span', {textContent: text}));
      if (doing.has(key) && doing.get(key).isConnected) doing.get(key).replaceWith(made); else steps.append(made);
      doing.set(key, made);
      talk.scrollTop = talk.scrollHeight;
    }
    const fail = said => { if (asking !== mine) return; steps.remove(); asked.classList.add('failed'); refused(said, question); };
    let answer = null;
    try {
      const response = await call('/ask', {question, tab: kept.tab, chat: JSON.stringify(kept.messages.map(({role, content}) => ({role, content})))}, mine.signal);
      if (!response.ok) return fail(await problem(response));
      for await (const event of events(response)) {
        if (asking !== mine) return;
        if (event.type === 'line') step('line', `Others are asking right now. You are number ${event.number} in line.`);
        else if (event.type === 'step') step(event.key, event.text);
        else if (event.type === 'error') return fail({kind: 'failed', text: event.text});
        else if (event.type === 'answer') {
          answer = {role: 'assistant', content: event.text, sources: event.sources, notes: event.notes, pictures: event.pictures};
          steps.replaceWith(show(answer));
          asked.scrollIntoView({block: 'start'});
        }
      }
    } catch (gone) { if (!answer) { if (gone.name !== 'AbortError') fail(steps.childElementCount ? {kind: 'cut', text: 'The connection ended before the answer was there. Ask again.'} : UNREACHED); return; } }
    if (!answer) return fail({kind: 'cut', text: 'The connection ended before the answer was there. Ask again.'});
    if (asking !== mine) return;
    asking = null;
    kept.messages.push({role: 'user', content: question}, answer);
    keep(); hold(false); focus();
  }

  function stop() { asking?.abort(); asking = null; away.abort(); away = new AbortController(); }
  function anew() { stop(); kept.messages = []; keep(); draw(); focus(); }

  // Signing in. The small window comes back to Sauron and sends a code, which is good for one use.
  function sign_in(place, again) {
    const to = `${here}/sign-in${again}`, left = (screen.availWidth - 480) / 2, top = (screen.availHeight - 680) / 2;
    if (window.open(to, 'sauron-sign-in', `popup,width=480,height=680,left=${Math.max(0, left)},top=${Math.max(0, top)}`)) return;
    const link = make('a', {className: 'btn main', href: to, target: '_blank', rel: 'opener', textContent: 'Open the sign-in'});
    place.replaceChildren(link, make('p', {textContent: 'Your browser stopped the small window. This opens the sign-in in a tab of its own.'}));
  }
  addEventListener('message', async event => {
    const said = event.data || {};
    if (event.origin === location.origin && said.sauron === 'code' && widget.signed && !preview) {
      event.source?.postMessage({sauron: 'got'}, location.origin);
      const response = await call('/session', {code: String(said.code)}).catch(() => null);
      if (!response?.ok) return refused(response ? await problem(response) : UNREACHED);
      forget(); // the sign-in before this one
      kept.session = await response.json();
      // Somebody else's chat is none of their business.
      if (kept.who !== undefined && kept.who !== kept.session.name) kept.messages = [];
      kept.who = kept.session.name; state = 'ready'; keep();
      draw(); await check(); focus();
    } else if (framed && event.source === window.parent && said.sauron === 'open') focus();
    else if (preview && event.origin === location.origin && said.type === 'preview') { widget = {...widget, ...said.widget}; SauronLook.paint(widget); draw(); }
  });
  const forget = () => { if (kept.session) call('/sign-out', {}).catch(() => {}); };
  function leave() {
    stop(); forget();
    kept = fresh(); state = 'ready'; write(''); keep(); draw();
  }

  /** Whether this person may ask at all. Asked once more with every question. */
  async function check() {
    if (preview || widget.signed && !kept.session) return;
    const response = await call('/me').catch(() => null);
    if (response?.ok) { const me = await response.json(); if (kept.session) { kept.session.name = me.name; $('under').textContent = `Signed in as ${me.name}`; } } else if (response && !asking) refused(await problem(response));
  }

  $('ask').addEventListener('submit', event => { event.preventDefault(); ask(box.value); });
  box.addEventListener('keydown', event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); ask(box.value); } });
  box.addEventListener('input', grow);
  $('anew').addEventListener('click', anew);
  $('leave').addEventListener('click', leave);
  $('large').querySelector('button').addEventListener('click', () => $('large').close());
  const close = () => { if (button) window.parent.postMessage({sauron: 'close'}, '*'); };
  $('close').addEventListener('click', close);
  addEventListener('keydown', event => { if (event.key === 'Escape' && !$('large').open) close(); });
  addEventListener('pagehide', stop);
  draw();
  if (button || !framed) focus();
  check();
})();
