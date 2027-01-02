// The pages of the chat widgets. Without it, they show every choice at once and have no preview.
(() => {
  'use strict';

  // The address: whether this browser reaches this very Sauron there.
  const check = document.getElementById('check');
  if (check) {
    const field = document.getElementById('widgets-address'), checked = document.getElementById('checked'), plain = document.getElementById('plain');
    const address = () => (field.value.trim() || (field.placeholder === field.dataset.example ? '' : field.placeholder)).replace(/\/+$/, '').replace(/\/widgets$/, '');
    const say = (kind, values) => {
      const part = document.getElementById(`check-${kind}`).content.cloneNode(true);
      for (const [name, text] of Object.entries(values)) part.querySelector(`[data-${name}]`).textContent = text;
      checked.append(part);
    };
    check.hidden = false;
    field.addEventListener('input', () => { checked.replaceChildren(); plain.hidden = !address().startsWith('http://'); });
    check.addEventListener('click', async () => {
      const here = address();
      checked.replaceChildren();
      if (!/^https?:\/\/[^/]/.test(here)) { say('bad', {text: 'Enter an address that begins with https:// first.'}); return; }
      check.disabled = true;
      try {
        const {key} = await (await fetch(check.dataset.key, {method: 'POST'})).json(), asked = `${here}/widgets/check?key=${key}`, options = {credentials: 'omit', cache: 'no-store'};
        const said = await fetch(asked, {...options, signal: AbortSignal.timeout(10000)}).then(r => r.json()).catch(() => null);
        if (said?.sauron) {
          say('good', {text: `${document.documentElement.dataset.brand} answers at ${here}${said.you ? `, and sees you at ${said.you}` : ''}`});
          if (said.proxy) say('proxy', {proxy: said.proxy});
          if (said.believes_all) say('believes', {});
        } else if (location.protocol === 'https:' && here.startsWith('http://')) say('bad', {text: `Your browser doesn't let this page ask an address without encryption. Open ${here}/widgets/chat.js in a new tab instead. You should see a script.`});
        // Whether anything is there can be told apart even if it doesn't want to be asked.
        else if (await fetch(asked, {...options, mode: 'no-cors', signal: AbortSignal.timeout(10000)}).then(() => true, () => false)) say('bad', {text: `Something answers at ${here}, but it doesn't pass on /widgets to this ${document.documentElement.dataset.brand}.`});
        else say('bad', {text: `Your browser can't reach ${here}. Check the name, the certificate, and whether the proxy is running.`});
      } catch { say('bad', {text: `${document.documentElement.dataset.brand} does not answer. Check the connection and try again.`}); }
      check.disabled = false;
    });
  }

  const form = document.getElementById('widget');
  if (!form) return;
  const value = name => form.elements[name].value;

  // Parts that only count for one choice.
  function showParts() {
    for (const part of document.querySelectorAll('[data-for]')) { const [name, wanted] = part.dataset.for.split('='); part.hidden = value(name) !== wanted; }
    for (const box of form.querySelectorAll('input[data-closed]')) {
      const closed = value('who') === 'anyone';
      if (closed && box.checked) { box.checked = false; box.dataset.was = ''; } else if (!closed && 'was' in box.dataset) { box.checked = true; delete box.dataset.was; }
      box.disabled = closed;
    }
    const none = document.getElementById('none-chosen');
    if (none) none.hidden = Boolean(form.querySelector('input[name="datasets"]:checked'));
  }

  // The code to paste
  const tabs = document.getElementById('code-tabs');
  if (tabs) {
    const choose = id => { for (const b of tabs.children) { b.setAttribute('aria-pressed', String(b.dataset.code === id)); document.getElementById(`code-${b.dataset.code}`).hidden = b.dataset.code !== id; } };
    tabs.hidden = false;
    tabs.addEventListener('click', event => { const b = event.target.closest('[data-code]'); if (b) choose(b.dataset.code); });
    choose(tabs.children[0].dataset.code);
  }

  // A field for picking the colour beside the one for typing it
  const typed = form.elements.color, picker = Object.assign(document.createElement('input'), {type: 'color', value: typed.value});
  picker.setAttribute('aria-label', 'Pick a color');
  typed.before(picker);
  picker.addEventListener('input', () => { typed.value = picker.value; preview(); });

  // The preview: the page of the real chat, told what it would show.
  const beside = document.getElementById('preview'), frame = beside.querySelector('iframe'), launch = beside.querySelector('.launch');
  function textOn(color) { // the same as text_on in src/widgets/store.py
    const [red, green, blue] = [1, 3, 5].map(i => parseInt(color.slice(i, i + 2), 16) / 255).map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4);
    return .2126 * red + .7152 * green + .0722 * blue > .18 ? beside.dataset.dark : beside.dataset.light;
  }
  let color = picker.value;
  function preview() {
    if (/^#[0-9a-f]{6}$/i.test(typed.value.trim())) picker.value = color = typed.value.trim();
    const look = {title: value('title'), greeting: value('greeting'), questions: value('questions').split('\n').map(q => q.trim()).filter(Boolean).slice(0, 3), signed: value('who') === 'signed', color, on_color: textOn(color), theme: value('theme')};
    frame.contentWindow?.postMessage({type: 'preview', widget: look}, location.origin);
    launch.style.setProperty('--cw', look.color);
    launch.style.setProperty('--on-cw', look.on_color);
    launch.classList.toggle('with-eye', value('picture') === 'eye');
    launch.querySelector('svg').toggleAttribute('hidden', value('picture') === 'eye');
    launch.querySelector('span').hidden = value('picture') !== 'eye';
    beside.classList.toggle('left', value('corner') === 'left');
  }
  frame.addEventListener('load', preview);
  frame.src = frame.dataset.src;
  const wide = matchMedia('(min-width: 1241px)'), place = () => { beside.hidden = !wide.matches; };
  wide.addEventListener('change', place);
  place();
  document.querySelector('.show-it').hidden = false;

  function changed() { showParts(); preview(); }
  form.addEventListener('input', changed);
  form.addEventListener('change', changed);
  form.addEventListener('input', () => {
    const off = document.getElementById('off');
    if (off) Object.assign(off.dataset, {sure: 'What you changed on this page isn\'t saved yet. Switch the widget off without saving it?', yes: 'Switch off'});
  }, {once: true});
  changed();
  const wrong = form.querySelector('[aria-invalid="true"]');
  if (wrong) { wrong.focus(); wrong.scrollIntoView({block: 'center'}); }
})();
