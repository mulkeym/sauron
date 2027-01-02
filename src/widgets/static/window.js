/* The small window after signing in. It hands the code to the chat that opened it, which has to be a page of Sauron. */
(async () => {
  'use strict';
  const {base, slug, code} = document.body.dataset, text = document.querySelector('main p');
  if (!code) return;
  delete document.body.dataset.code;
  const taken = new Promise(done => {
    if (!window.opener) return done(false); // Some sign-in services cut the connection between windows.
    addEventListener('message', event => { if (event.origin === location.origin && event.data?.sauron === 'got') done(true); });
    window.opener.postMessage({sauron: 'code', code}, location.origin);
    setTimeout(() => done(false), 2500);
  });
  if (await taken) {
    text.textContent = 'You can close this window and go on in the chat.';
    return window.close();
  }
  // Then the chat goes on here.
  text.textContent = 'One moment …';
  try {
    const here = `${base}/${encodeURIComponent(slug)}`, response = await fetch(`${here}/session`, {method: 'POST', body: new URLSearchParams({code}), credentials: 'omit'}), said = await response.json();
    if (!response.ok) { text.textContent = said.text; return; }
    sessionStorage.setItem(`sauron-chat-${slug}`, JSON.stringify({session: said, who: said.name}));
    location.replace(here);
  } catch { text.textContent = 'You are signed in, but the chat can\'t be reached from here. Close this window, and try again.'; }
})();
