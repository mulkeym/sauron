// Loaded before anything is drawn, so that a dark page never flashes white.
(() => {
  const chosen = () => { try { return localStorage.getItem('sauron-theme'); } catch { return null; } };
  const dark = matchMedia('(prefers-color-scheme: dark)');
  const show = () => { document.documentElement.dataset.theme = chosen() || (dark.matches ? 'dark' : 'light'); };
  show();
  const tell = () => document.dispatchEvent(new Event('sauron:theme')); // for what is drawn by scripts
  dark.addEventListener('change', () => { show(); tell(); });
  document.addEventListener('click', event => {
    if (!event.target.closest('[data-theme-switch]')) return;
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('sauron-theme', next); } catch { /* It holds for this page. */ }
    tell();
  });
})();
