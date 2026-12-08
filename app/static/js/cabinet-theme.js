(function () {
  const enabled = document.currentScript.hasAttribute('data-cabinet-theme-enabled');
  const key = 'llt:theme';
  const modes = ['system', 'light', 'dark'];
  const system = window.matchMedia('(prefers-color-scheme: dark)');
  const root = document.documentElement;
  let choices = [];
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
    choices.forEach(choice => { choice.value = mode; });
    applyTheme();
  });
  document.addEventListener('DOMContentLoaded', () => {
    choices = Array.from(document.querySelectorAll('[data-cabinet-theme-choice]'));
    choices.forEach(choice => {
      choice.value = mode;
      choice.addEventListener('change', () => {
        mode = choice.value;
        choices.forEach(control => { control.value = mode; });
        try { localStorage.setItem(key, mode); } catch (_) { }
        applyTheme();
      });
      const row = choice.closest('[data-theme-control]');
      if (row) row.hidden = false;
    });
  }, {once: true});
})();
