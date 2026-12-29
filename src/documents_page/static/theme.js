/* Before anything is drawn: the choice made here, else Open WebUI's on the same address, else the computer's. */
(() => {
  let chosen = "";
  try { chosen = localStorage.getItem("sauron-theme") || localStorage.getItem("theme") || ""; } catch (e) { /* storage is off */ }
  const found = /dark|light/.exec(chosen);
  document.documentElement.dataset.theme = found ? found[0] : matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
})();
