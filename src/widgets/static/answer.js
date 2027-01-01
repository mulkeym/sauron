/* Shows an answer. Its text comes from documents, so it is untrusted: HTML stays text, and no address in it is contacted. */
(() => {
  'use strict';
  const escape = text => String(text).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const parser = window.marked && new marked.Marked({gfm: true, breaks: false, renderer: {
    html: ({text}) => escape(text),
    image: ({href, text}) => `<span data-picture="${escape(href)}">${escape(text || 'Picture')}</span>`, // never an element that loads something
  }});
  const TAGS = ['p', 'br', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'em', 'del', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'a', 'span'];

  function make(tag, {data = {}, ...values} = {}, ...inside) {
    const made = Object.assign(document.createElement(tag), values);
    Object.assign(made.dataset, data);
    made.append(...inside);
    return made;
  }

  function chip(number, open) {
    const button = make('button', {type: 'button', className: 'cite', textContent: number, title: `Source ${number}`});
    button.setAttribute('aria-label', `Source ${number}`);
    button.addEventListener('click', () => open(Number(number)));
    return button;
  }

  /** `sources` is how many there are; `open(number)` shows one. */
  function render(markdown, {sources = 0, open = () => {}} = {}) {
    const place = make('div', {className: 'text'});
    if (!parser || !window.DOMPurify || !DOMPurify.isSupported) {
      place.textContent = markdown;
      return place;
    }
    const found = DOMPurify.sanitize(parser.parse(String(markdown || '')), {
      RETURN_DOM_FRAGMENT: true, ALLOWED_TAGS: TAGS, ALLOWED_ATTR: ['href', 'start', 'align', 'data-picture'], ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false});
    for (const link of found.querySelectorAll('a')) {
      const to = link.getAttribute('href') || '', number = /^#source-(\d+)$/.exec(to)?.[1];
      let url = null;
      try { url = new URL(to); } catch { /* not a whole address */ }
      if (number && number >= 1 && number <= sources) link.replaceWith(chip(number, open));
      else if (url && ['http:', 'https:', 'mailto:'].includes(url.protocol)) Object.assign(link, {target: '_blank', rel: 'noopener noreferrer'});
      else link.removeAttribute('href');
    }
    for (const stand of found.querySelectorAll('[data-picture]')) {
      const number = /^picture-(\d+)$/.exec(stand.dataset.picture)?.[1], title = stand.textContent;
      if (number === undefined) { stand.replaceWith(`[Picture: ${title}]`); continue; }
      const figure = make('figure', {data: {number}}, make('figcaption', {textContent: title}));
      const around = stand.parentElement;
      if (around?.tagName === 'P' && around.childNodes.length === 1) around.replaceWith(figure); else stand.replaceWith(figure);
    }
    for (const table of found.querySelectorAll('table')) {
      const box = make('div', {className: 'wide', tabIndex: 0});
      box.setAttribute('role', 'region');
      box.setAttribute('aria-label', 'Table');
      table.replaceWith(box);
      box.append(table);
    }
    place.append(found);
    return place;
  }

  /** Fetches a picture when somebody gets to see its place, and says so meanwhile. `get()` gives the address of its data. */
  function picture(figure, ref, get, enlarge) {
    const title = figure.querySelector('figcaption').textContent, place = make('div', {className: 'wait'});
    figure.prepend(place);
    const say = (...what) => { place.replaceChildren(...what); };
    if (!ref?.doc) return say(make('span', {textContent: 'Ask again to see this picture.'}));
    place.style.aspectRatio = `${Number(ref.width) || 5} / ${Number(ref.height) || 3}`; // The text below it doesn't move later.
    async function load() {
      say(make('i', {className: 'turn'}), make('span', {textContent: 'Loading the picture'}));
      let data;
      try { data = await get(); } catch (problem) {
        say(make('span', {textContent: problem.final || "This picture couldn't be loaded."}));
        if (!problem.final) { const again = make('button', {type: 'button', className: 'btn', textContent: 'Try again'}); again.addEventListener('click', load); place.append(again); }
        return;
      }
      const button = make('button', {type: 'button', title: 'Enlarge'}, make('img', {src: data, alt: title}));
      button.setAttribute('aria-label', `Enlarge: ${title}`);
      button.addEventListener('click', () => enlarge(ref, data, title));
      place.replaceWith(button);
    }
    say(make('span', {textContent: 'Loading the picture'}));
    const seen = new IntersectionObserver(entries => { if (entries.some(e => e.isIntersecting)) { seen.disconnect(); load(); } }, {rootMargin: '300px'});
    seen.observe(place);
  }
  window.SauronAnswer = Object.freeze({make, render, picture});
})();
