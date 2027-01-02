/* Before anything is drawn: light or dark, and the colour of the widget. */
(() => {
  const root = document.documentElement, dark = matchMedia('(prefers-color-scheme: dark)');
  function paint({theme, color, on_color}) {
    root.dataset.look = theme || 'device';
    root.dataset.theme = ['light', 'dark'].includes(theme) ? theme : dark.matches ? 'dark' : 'light';
    for (const [name, value] of [['--cw', color], ['--on-cw', on_color]]) if (value) root.style.setProperty(name, value);
  }
  paint({theme: root.dataset.look, color: root.dataset.color, on_color: root.dataset.onColor});
  dark.addEventListener('change', () => paint({theme: root.dataset.look}));
  window.SauronLook = Object.freeze({paint});
})();
