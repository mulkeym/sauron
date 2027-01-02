/* For websites: a button that opens a chat with Sauron.
   <script src="https://sauron.example.org/widgets/chat.js" data-widget="name" async></script>
   The chat is a page of Sauron in a frame, so this website can't read it. */
(() => {
  'use strict';
  const tag = document.currentScript || document.querySelector('script[src*="/widgets/chat.js"][data-widget]');
  const slug = tag?.dataset.widget, base = tag && new URL('.', tag.src).href, origin = tag && new URL(tag.src).origin;
  const tell = (text, how = 'warn') => console[how](`Sauron chat: ${text}`);
  if (!slug) return tell('the code needs data-widget with the name of a widget.');
  const there = window.sauronChats ||= new Set();
  if (there.has(slug)) return; // pasted twice
  there.add(slug);

  let stopped = false;
  const blocked = what => tell(`the content policy of this website stops it. Add ${origin} to ${what}. The chat needs it in script-src, connect-src and frame-src.`);
  document.addEventListener('securitypolicyviolation', event => {
    if (!event.blockedURI.startsWith(origin)) return;
    if (event.effectiveDirective.startsWith('img')) return; // The speech bubble takes its place.
    stopped = true;
    blocked(event.effectiveDirective.replace('child-src', 'frame-src').replace('script-src-elem', 'script-src'));
  });

  const STYLE = `
    :host { all: initial !important; }
    button, iframe { position: fixed; z-index: 2147483000; right: 24px; box-sizing: border-box; border: 0; margin: 0; }
    :host([data-corner="left"]) :is(button, iframe) { right: auto; left: 24px; }
    button { bottom: 24px; width: 60px; height: 60px; padding: 0; border-radius: 50%; display: grid; place-items: center; cursor: pointer; background: var(--cw); color: var(--on-cw); box-shadow: 0 6px 20px rgba(0, 0, 0, .24); }
    button:focus-visible { outline: 3px solid var(--cw); outline-offset: 3px; }
    button.eye { background: var(--ground); box-shadow: 0 6px 20px rgba(0, 0, 0, .24), inset 0 0 0 2px var(--cw); }
    svg { width: 27px; height: 27px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
    img { width: 42px; height: 42px; } img.eye { margin-top: -6px; }
    iframe { bottom: 98px; width: 400px; max-width: calc(100vw - 48px); height: min(640px, calc(100vh - 122px)); height: min(640px, calc(100dvh - 122px)); border-radius: 16px; background: var(--ground); color-scheme: normal; box-shadow: 0 12px 40px rgba(0, 0, 0, .2), 0 2px 6px rgba(0, 0, 0, .1); }
    [hidden] { display: none; }
    :host { --ground: #fff; } :host([data-theme="dark"]) { --ground: #171717; }
    @media (prefers-color-scheme: dark) { :host([data-theme="device"]) { --ground: #171717; } }
    @media (max-width: 520px) { iframe, :host([data-corner="left"]) iframe { inset: 0; width: 100%; max-width: none; height: 100%; border-radius: 0; } iframe:not([hidden]) ~ button { display: none; } }
    @media print { :host { display: none !important; } }`;
  const SHAPES = {ask: 'M3 4.7c0-.9.7-1.7 1.7-1.7h8.6c1 0 1.7.8 1.7 1.7v5.6c0 .9-.7 1.7-1.7 1.7H8.2L5 14.8V12h-.3c-1 0-1.7-.8-1.7-1.7z', down: 'm4.5 7 4.5 4.5L13.5 7'};
  function shape(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    svg.setAttribute('viewBox', '0 0 18 18'); svg.setAttribute('aria-hidden', 'true'); path.setAttribute('d', SHAPES[name]); svg.append(path);
    return svg;
  }

  function start(look) {
    const host = document.createElement('div'), inside = host.attachShadow({mode: 'open'}), button = document.createElement('button');
    host.dataset.sauronChat = slug; host.dataset.corner = look.corner; host.dataset.theme = look.theme;
    host.style.setProperty('--cw', look.color); host.style.setProperty('--on-cw', look.on_color);
    if ('adoptedStyleSheets' in inside) { const sheet = new CSSStyleSheet(); sheet.replaceSync(STYLE); inside.adoptedStyleSheets = [sheet]; } // no policy of a website stops this
    else { const style = document.createElement('style'); style.textContent = STYLE; inside.append(style); }
    button.type = 'button';
    let frame = null, loaded = false, eye = null;
    if (look.picture === 'eye') { // The speech bubble stands in until it is there.
      const image = document.createElement('img');
      image.alt = '';
      image.addEventListener('load', () => { eye = image; draw(); });
      image.src = `${base}static/${look.image || 'eye.svg'}`;
      image.className = look.image ? '' : 'eye';
    }
    const shown = () => Boolean(frame && !frame.hidden);
    function draw() {
      button.replaceChildren(shown() ? shape('down') : eye || shape('ask'));
      button.classList.toggle('eye', Boolean(eye) && !shown());
      button.setAttribute('aria-expanded', shown());
      button.setAttribute('aria-label', shown() ? 'Close the chat' : look.title);
    }
    function open() {
      if (!frame) {
        frame = document.createElement('iframe');
        frame.title = look.title;
        frame.src = `${base}${encodeURIComponent(slug)}#button`;
        frame.addEventListener('load', () => { loaded = true; if (shown()) greet(); });
        button.before(frame);
      }
      frame.hidden = false;
      draw(); greet();
    }
    const greet = () => { frame.focus(); if (loaded) frame.contentWindow?.postMessage({sauron: 'open'}, origin); };
    function close() { frame.hidden = true; draw(); button.focus(); }
    button.addEventListener('click', () => shown() ? close() : open());
    host.addEventListener('keydown', event => { if (event.key === 'Escape' && shown()) close(); });
    addEventListener('message', event => { if (frame && event.source === frame.contentWindow && event.origin === origin && event.data?.sauron === 'close' && shown()) close(); });
    inside.append(button);
    draw();
    document.body.append(host);
  }

  fetch(`${base}${encodeURIComponent(slug)}/look`, {credentials: 'omit'}).then(async response => {
    const look = await response.json();
    if (!response.ok) return tell(`“${slug}” isn't shown. ${look.text || ''}`, 'info');
    if (document.body) start(look); else addEventListener('DOMContentLoaded', () => start(look));
  }).catch(() => setTimeout(() => stopped || tell(`${origin} can't be reached from this website.`), 300)); // A policy is reported a little later.
})();
