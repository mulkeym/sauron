// The pages of the datasets. Problems are shown next to what caused them, and cleared by the next attempt.
(() => {
  'use strict';
  function place(event) {
    const near = event.detail.elt.closest('form, tr, .part') || document;
    return near.querySelector('[role="alert"]') || document.getElementById('dataset-error');
  }
  document.addEventListener('htmx:beforeRequest', event => { const near = place(event); if (near) near.textContent = ''; });
  function show(event) {
    // What the page said about the earlier choices no longer holds.
    if (event.detail.elt.classList.contains('effect-box')) event.detail.elt.replaceChildren();
    const near = place(event);
    if (!near) return;
    let said = 'That did not work. Please try again.';
    try {
      const {detail} = JSON.parse(event.detail.xhr.responseText);
      if (typeof detail === 'string') said = detail;
    } catch { /* not from Sauron itself */ }
    near.textContent = said;
  }
  document.addEventListener('htmx:responseError', show);
  document.addEventListener('htmx:sendError', show);

  function addGroup(box) {
    const input = box.querySelector('.new-group'), problem = box.querySelector('.new-group-problem');
    const name = input.value.trim(), all = [...box.querySelectorAll('input[type="checkbox"]')];
    problem.textContent = '';
    if (!name) return;
    if (name.includes(',')) { problem.textContent = "Add one group at a time. Commas can't be part of a name."; return; }
    if (name === 'ALL') { problem.textContent = '"ALL" can\'t be used as a group.'; return; }
    if (name.toLowerCase() === '@everyone') { problem.textContent = 'To let everyone read this dataset, tick “Open to everyone”.'; return; }
    let choice = all.find(c => c.value === name);
    if (!choice) {
      const chip = document.createElement('label'), text = document.createElement('span');
      choice = Object.assign(document.createElement('input'), {type: 'checkbox', name: box.dataset.field, value: name});
      chip.className = 'chip';
      text.textContent = name;
      chip.append(choice, text);
      box.querySelector('.chips').append(chip);
    }
    choice.checked = true;
    input.value = '';
    choice.dispatchEvent(new Event('change', {bubbles: true}));
  }
  document.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || !event.target.matches('.new-group')) return;
    event.preventDefault();
    addGroup(event.target.closest('.group-choice'));
  });
  document.addEventListener('click', event => {
    if (event.target.closest('[data-adds-group]')) addGroup(event.target.closest('.group-choice'));
    if (event.target.closest('[data-closes]')) event.target.closest('td').replaceChildren();
  });
  // Choosing groups for one document means it no longer follows its dataset.
  document.addEventListener('change', event => {
    const box = event.target.closest('[data-picks]');
    if (box) box.closest('form').querySelector(`[value="${box.dataset.picks}"]`).checked = true;
  });
})();
