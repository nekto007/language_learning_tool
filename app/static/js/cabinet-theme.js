(function () {
  const enabled = document.currentScript.hasAttribute('data-cabinet-theme-enabled');
  const key = 'llt:theme';
  const modes = ['system', 'light', 'dark'];
  const system = window.matchMedia('(prefers-color-scheme: dark)');
  const root = document.documentElement;
  let choice;
  let mode = 'system';

  try {
    const saved = localStorage.getItem(key);
    const previous = localStorage.getItem('llt:listening:theme');
    if (modes.includes(saved)) {
      mode = saved;
    } else if (modes.includes(previous)) {
      mode = previous;
      localStorage.setItem(key, mode);
    }
  } catch (_) { }

  function applyTheme() {
    if (!enabled) return;
    const effectiveTheme = mode === 'system' ? (system.matches ? 'dark' : 'light') : mode;
    root.dataset.theme = effectiveTheme;
    root.dataset.bsTheme = effectiveTheme;
  }

  applyTheme();
  system.addEventListener('change', applyTheme);
  window.addEventListener('storage', event => {
    if (event.key !== key && event.key !== null) return;
    mode = modes.includes(event.newValue) ? event.newValue : 'system';
    if (choice) choice.value = mode;
    applyTheme();
  });
  document.addEventListener('DOMContentLoaded', () => {
    choice = document.querySelector('#cabinet-theme-choice');
    if (!choice) return;
    choice.value = mode;
    choice.addEventListener('change', () => {
      mode = choice.value;
      try { localStorage.setItem(key, mode); } catch (_) { }
      applyTheme();
    });
    choice.closest('li').hidden = false;
  }, {once: true});
})();
