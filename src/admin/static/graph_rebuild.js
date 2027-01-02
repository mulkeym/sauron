// Building the knowledge graph again, as a whole or only what is incomplete. Only one of them can run, and both
// places show its progress. On its own, so that the buttons don't wait for the large libraries that draw the graph.
{
  const el = id => document.getElementById(id);
  const builders = [el('kg-rebuild-button'), el('kg-complete-button')].filter(Boolean);
  const WORDS = {queued: 'waiting', complete: 'finished', failed: 'failed'};
  async function rebuildState() {
    const answer = await fetch('/admin/api/knowledge-graph/rebuild');
    if (!answer.ok) throw Object.assign(new Error('The progress could not be loaded. Reload the page.'), {over: [401, 403].includes(answer.status)});
    const {running, jobs} = await answer.json();
    for (const button of builders) button.disabled = running;
    el('kg-rebuild-jobs').replaceChildren(...jobs.map(job => {
      const item = document.createElement('li');
      item.textContent = [`${job.filename}: ${WORDS[job.status] || 'in progress'}`, job.error || job.progress, ...job.warnings].filter(Boolean).join('. ');
      return item;
    }));
    el('kg-rebuild-details').hidden = !jobs.length;
    if (jobs.length) {
      const failed = jobs.filter(job => job.status === 'failed').length, done = jobs.filter(job => ['complete', 'failed'].includes(job.status)).length;
      for (const place of [el('kg-rebuild-message'), el('kg-complete-message')]) if (place) place.textContent = running ? `${done} of ${jobs.length} documents are done.`
        : `Finished. ${failed ? `${failed} of ${jobs.length} documents failed.` : 'Reload this page to see the new graph.'}`;
    }
    if (running) setTimeout(watch, 3000);
  }
  async function watch() {
    try { await rebuildState(); } catch (error) {
      el('kg-rebuild-message').textContent = error.message;
      if (!error.over) setTimeout(watch, 5000);
    }
  }
  const build = (only, message) => async event => {
    for (const button of builders) button.disabled = true;
    try {
      const answer = await fetch(`/admin/api/knowledge-graph/rebuild${only}`, {method: 'POST'}), {queued, detail} = await answer.json();
      if (!answer.ok) throw new Error(detail || 'That did not start. Try again.');
      message.textContent = queued === 1 ? '1 document is waiting.' : `${queued} documents are waiting.`;
      await rebuildState();
    } catch (error) {
      message.textContent = error.message;
      for (const button of builders) button.disabled = false;
    }
  };
  el('kg-rebuild-button').addEventListener('click', build('', el('kg-rebuild-message')));
  el('kg-complete-button')?.addEventListener('click', build('?only=incomplete', el('kg-complete-message')));
  watch();
}
