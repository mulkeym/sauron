// Setting up single sign-on. Everything here also works without it.
(() => {
  // Only the browser knows the address it came by, for example behind a proxy.
  const address = document.getElementById('panel_address'), shown = document.querySelector('[data-return]');
  if (address) {
    if ('unsaved' in address.dataset) address.value = location.origin;
    const follow = () => {
      const back = address.value.trim().replace(/\/+$/, '').replace(/\/admin(\/.*)?$/, '') + '/admin/signed-in';
      shown.textContent = back;
      shown.parentElement.querySelector('[data-copy]').dataset.copy = back;
      document.getElementById('panel-open').hidden = !address.value.trim().startsWith('http:');
    };
    address.addEventListener('input', follow);
    follow();
  }
  // How many groups are left, after one of them was changed.
  document.addEventListener('mapped', event => { document.getElementById('mapped').textContent = event.detail.text; });
  // Whoever sets this up has to keep their own access.
  const who = document.getElementById('who');
  who?.addEventListener('change', () => {
    const keeps = !!who.querySelector('[data-mine]:checked');
    document.getElementById('locked-out').hidden = keeps;
    document.getElementById('stays').hidden = !keeps;
  });
})();
