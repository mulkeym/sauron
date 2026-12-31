// The list of all documents: search, sort, and work on several at once.
(() => {
  'use strict';
  const $ = id => document.getElementById(id), body = $('doc-table-body');
  if (!body) return;
  const rows = () => [...body.querySelectorAll('tr:not(.more-of)')];
  const chosen = () => [...body.querySelectorAll('.doc-select:checked')];

  function count() {
    const picked = chosen().length;
    $('selected-count').textContent = picked;
    $('bulk-actions').hidden = !picked;
    $('select-all').checked = picked > 0 && picked === rows().filter(row => !row.hidden).length;
  }

  // Rows that a search hides are not selected, so nothing happens to files that can't be seen.
  $('doc-find').addEventListener('input', event => {
    const words = event.target.value.toLowerCase().split(/\s+/).filter(Boolean);
    let left = 0;
    for (const row of rows()) {
      const text = row.textContent.toLowerCase();
      row.hidden = !words.every(word => text.includes(word));
      if (row.hidden) { row.querySelector('.doc-select').checked = false; row.nextElementSibling.hidden = true; }
      else left++;
    }
    $('doc-none').hidden = left > 0;
    count();
  });

  $('doc-table').addEventListener('click', event => {
    const button = event.target.closest('[data-sorts]');
    if (!button) return;
    const heading = button.closest('th'), column = Number(button.dataset.sorts), down = heading.getAttribute('aria-sort') === 'ascending';
    for (const other of heading.parentElement.children) other.removeAttribute('aria-sort');
    heading.setAttribute('aria-sort', down ? 'descending' : 'ascending');
    const value = row => { const cell = row.cells[column]; return cell.dataset.sort ?? cell.textContent.trim(); };
    const pairs = rows().map(row => [row, row.nextElementSibling]);
    pairs.sort(([a], [b]) => value(a).localeCompare(value(b), undefined, {numeric: true, sensitivity: 'base'}) * (down ? -1 : 1));
    body.append(...pairs.flat());
  });

  document.addEventListener('change', event => {
    if (event.target.id === 'select-all') for (const row of rows()) row.querySelector('.doc-select').checked = event.target.checked && !row.hidden;
    if (event.target.matches('#select-all, .doc-select')) count();
  });
  $('clear-selection').addEventListener('click', () => { for (const box of chosen()) box.checked = false; count(); });

  function problem(text) { $('document-delete-error').textContent = text; }
  document.addEventListener('htmx:beforeRequest', () => problem(''));
  document.addEventListener('htmx:afterSettle', count);
  document.addEventListener('htmx:responseError', event => {
    let said = 'That did not work. Please try again.';
    try { said = JSON.parse(event.detail.xhr.responseText).detail || said; } catch { /* not from Sauron itself */ }
    problem(said);
  });

  $('bulk-delete').addEventListener('click', async () => {
    const boxes = chosen(), many = boxes.length;
    if (!many || !await sure(many === 1 ? "Delete 1 document? This can't be undone." : `Delete ${many} documents? This can't be undone.`, 'Delete')) return;
    problem('');
    for (const box of boxes) {
      const row = box.closest('tr');
      try {
        const reply = await fetch(`/admin/api/documents/${encodeURIComponent(box.value)}`, {method: 'DELETE'});
        if (!reply.ok) throw new Error((await reply.json().catch(() => ({}))).detail || 'A document could not be deleted. Please try again.');
        row.nextElementSibling.remove();
        row.remove();
      } catch (error) { problem(error.message); break; }
    }
    count();
  });
})();
