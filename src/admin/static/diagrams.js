(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  async function json(url, options) {
    const response = await fetch(url, {credentials: 'same-origin', ...options});
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'The request could not be completed.');
    return data;
  }
  async function inventory() {
    const docs = await json('/admin/api/figures/inventory');
    $('diagram-inventory').replaceChildren(...docs.map(doc => {
      const row = document.createElement('tr'), cells = [doc.filename, doc.figures, doc.analyzed, doc.source_extracted || 0, `${(doc.bytes / 1048576).toFixed(1)} MiB`];
      row.append(...cells.map((text, i) => Object.assign(document.createElement('td'), {textContent: text, className: i ? 'num' : 't'})));
      if (doc.warnings.length) row.cells[0].append(Object.assign(document.createElement('p'), {className: 'fine', textContent: doc.warnings.join(' ')}));
      return row;
    }));
    const pending = docs.filter(doc => doc.can_backfill);
    $('diagram-document').replaceChildren(...pending.map(doc => new Option(doc.filename, doc.doc_id)));
    $('diagram-backfill-button').disabled = !pending.length;
    if (!pending.length) $('diagram-backfill-status').textContent = `No document needs this. Documents that ${document.documentElement.dataset.brand} read without keeping a checksum have to be uploaded again instead.`;
  }
  $('diagram-search').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.target.querySelector('button'); button.disabled = true;
    $('diagram-status').textContent = 'Searching…'; $('diagram-results').replaceChildren();
    try {
      const params = new URLSearchParams({query: $('diagram-query').value, groups: $('diagram-groups').value});
      const refs = await json('/admin/api/figures/search?' + params);
      $('diagram-results').replaceChildren(...refs.map(ref => {
        const figure = document.createElement('figure');
        const link = document.createElement('a');
        link.href = ref.content_url.replace('/api/v1/documents/', '/admin/api/figure-documents/');
        link.target = '_blank'; link.rel = 'noopener';
        const image = document.createElement('img'); image.src = link.href; image.alt = ref.caption || ref.figure_id;
        image.loading = 'lazy'; link.append(image);
        const caption = document.createElement('figcaption'), title = document.createElement('strong'), from = document.createElement('p');
        title.textContent = ref.caption || ref.kind;
        from.textContent = `${ref.filename}${ref.page ? ', page ' + ref.page : ''}${ref.slide ? ', slide ' + ref.slide : ''}`; from.title = ref.figure_id;
        const description = document.createElement('p'); description.textContent = ref.description;
        const notices = document.createElement('p'); notices.textContent = (ref.render_warnings || []).join(' ');
        caption.append(title, from, description, notices);
        figure.append(link, caption); return figure;
      }));
      $('diagram-status').textContent = refs.length ? `${refs.length === 1 ? 'One picture fits.' : `${refs.length} pictures fit, the best first.`} Check the source and the site or version before you rely on it.` : 'No picture fits in the documents that these groups can use.';
    } catch (error) { $('diagram-status').textContent = error.message; }
    finally { button.disabled = false; }
  });
  $('diagram-backfill').addEventListener('submit', async event => {
    event.preventDefault(); $('diagram-backfill-button').disabled = true;
    $('diagram-backfill-status').textContent = 'Checking the file and reading its pictures…';
    try {
      const body = new FormData(); body.append('file', $('diagram-source').files[0]);
      const result = await json(`/admin/api/figure-documents/${encodeURIComponent($('diagram-document').value)}/backfill`, {method: 'POST', body});
      await inventory();
      $('diagram-backfill-status').textContent = `${result.stored} pictures added. ${(result.warnings || []).join(' ')}`;
    } catch (error) { $('diagram-backfill-status').textContent = error.message; $('diagram-backfill-button').disabled = false; }
  });
  inventory().catch(error => { $('diagram-backfill-status').textContent = error.message; });
})();
