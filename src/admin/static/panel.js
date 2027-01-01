// What all pages of the control panel share.
const DAY = 864e5;

// Times are sent in UTC and shown in the viewer's time zone.
function showTimes(root) {
  const clock = {hour: '2-digit', minute: '2-digit'};
  for (const time of root.querySelectorAll('time[datetime]:not([data-shown])')) {
    const at = new Date(time.dateTime);
    if (isNaN(at)) continue;
    const midnight = moment => new Date(moment).setHours(0, 0, 0, 0);
    const days = Math.round((midnight(Date.now()) - midnight(at)) / DAY);
    const hour = at.toLocaleTimeString([], clock);
    const date = at.toLocaleDateString([], {day: 'numeric', month: 'short', ...(at.getFullYear() === new Date().getFullYear() ? {} : {year: 'numeric'})});
    time.textContent = time.dataset.only === 'date' ? (days === 0 ? 'Today' : days === 1 ? 'Yesterday' : date)
      : time.dataset.only === 'lower' ? (days === 0 ? hour : days === 1 ? `yesterday ${hour}` : date)
      : days === 0 ? `Today ${hour}` : days === 1 ? `Yesterday ${hour}` : `${date} ${hour}`;
    time.title = at.toLocaleString();
    time.dataset.shown = '';
  }
}
showTimes(document);
document.addEventListener('htmx:afterSettle', event => showTimes(event.target.parentElement || document));

// htmx only shows good answers. A refusal says what is wrong, so it is shown too.
document.addEventListener('htmx:beforeSwap', event => {
  const {xhr} = event.detail;
  if ((xhr.status === 409 || xhr.status === 422) && (xhr.getResponseHeader('Content-Type') || '').startsWith('text/html')) Object.assign(event.detail, {shouldSwap: true, isError: false});
});
// What renews itself waits while a question is open, because the button that asked may be part of it.
const renews = element => element.matches('[hx-trigger*="every"]');
for (const kind of ['htmx:beforeRequest', 'htmx:beforeSwap']) document.addEventListener(kind, event => {
  if (document.getElementById('sure').open && renews(event.detail.elt)) event.preventDefault();
});

// Sessions end after a while. Another tab to sign in keeps what was typed here.
let told = false;
function signedOut(byItself) {
  if (byItself && told) return;
  told = true;
  sure('You have been signed out. Sign in again in the new tab, then repeat this here.', 'Sign in').then(yes => { if (yes) open('/admin/', '_blank', 'noopener'); });
}
// Pages with [data-shows-errors] say themselves what went wrong.
for (const kind of ['htmx:responseError', 'htmx:sendError']) document.addEventListener(kind, event => {
  const {xhr, elt} = event.detail;
  if (xhr.status === 401) { signedOut(renews(elt)); return; }
  if (document.querySelector('[data-shows-errors]') || renews(elt)) return;
  let reason = '';
  try { reason = JSON.parse(xhr.responseText).detail; } catch { /* Not every error explains itself. */ }
  sure(typeof reason === 'string' && reason ? reason : xhr.status ? `That did not work. Try again, and look at the log of ${document.documentElement.dataset.brand} if it happens again.` : `${document.documentElement.dataset.brand} does not answer. Check the connection and try again.`, '');
});

// Asks before something can't be undone. Without a word for yes there is only something to read.
function sure(question, yes = 'Yes') {
  const box = document.getElementById('sure'), [no, go] = box.querySelectorAll('button');
  box.querySelector('p').textContent = question;
  no.textContent = yes ? 'Cancel' : 'Close';
  go.textContent = yes;
  go.hidden = !yes;
  box.returnValue = '';
  if (!box.open) box.showModal();
  return new Promise(resolve => { box.onclose = () => resolve(box.returnValue === 'yes'); });
}
document.addEventListener('htmx:confirm', event => {
  if (!event.detail.question) return;
  event.preventDefault();
  sure(event.detail.question, event.target.dataset.yes).then(yes => { if (yes) event.detail.issueRequest(true); });
});

// The same for a button of a plain form.
document.addEventListener('submit', event => {
  const button = event.submitter;
  if (!button?.dataset.sure || button.dataset.asked) return;
  event.preventDefault();
  sure(button.dataset.sure, button.dataset.yes).then(yes => {
    if (!yes) return;
    button.dataset.asked = 'yes';
    event.target.requestSubmit(button);
    delete button.dataset.asked;
  });
});

// Fields that only count for one choice of a list.
function showFields(list) {
  document.querySelectorAll(`[data-when^="${list.id}="]`).forEach(part => { part.hidden = part.dataset.when !== `${list.id}=${list.value}`; });
}
document.querySelectorAll('select[data-shows]').forEach(showFields);

// Shows only the parts of a long list that have the words that were typed.
function findIn(field) {
  const words = field.value.toLowerCase().split(/\s+/);
  for (const part of document.querySelectorAll(`#${field.dataset.filter} [data-find]`)) part.hidden = !words.every(word => part.dataset.find.toLowerCase().includes(word));
}
document.addEventListener('input', event => { if (event.target.matches('[data-filter]')) findIn(event.target); });
document.addEventListener('htmx:afterSettle', () => document.querySelectorAll('[data-filter]').forEach(findIn));

document.addEventListener('change', event => {
  if (event.target.matches('select[data-go]')) location.href = event.target.value;
  if (event.target.matches('select[data-shows]')) showFields(event.target);
  if (event.target.matches('[data-submit]')) event.target.form.requestSubmit();
});

document.addEventListener('click', event => {
  // Opens and closes what belongs to a button.
  const opener = event.target.closest('[data-opens]');
  if (opener) {
    const part = document.getElementById(opener.dataset.opens);
    part.hidden = !part.hidden;
    for (const button of document.querySelectorAll(`[data-opens="${CSS.escape(opener.dataset.opens)}"][aria-expanded]`)) button.setAttribute('aria-expanded', String(!part.hidden));
    return;
  }
  // navigator.clipboard only exists on https and localhost, and this panel is often neither.
  const copy = event.target.closest('[data-copy]');
  if (copy) {
    const text = Object.assign(document.createElement('textarea'), {value: copy.dataset.copy}), said = copy.textContent;
    copy.after(text);
    text.select();
    const done = document.execCommand('copy');
    text.remove();
    copy.focus();
    if (said !== 'Copied') { copy.textContent = done ? 'Copied' : 'Select it and copy'; setTimeout(() => { copy.textContent = said; }, 2000); }
  }
});
