(function () {
  const systemOnly = document.currentScript.hasAttribute('data-cabinet-theme-system-only');
  const reader = document.currentScript.hasAttribute('data-cabinet-reader-theme');
  const key = 'llt:theme';
  const modes = ['system', 'light', 'dark'];
  const system = window.matchMedia('(prefers-color-scheme: dark)');
  const root = document.documentElement;
  let choices = [];
  let mode = 'system';

  if (!systemOnly) {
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
  }

  function applyTheme() {
    const readerTheme = reader && root.dataset.readerTheme;
    const cabinetTheme = mode === 'system' ? (system.matches ? 'dark' : 'light') : mode;
    const effectiveTheme = readerTheme === 'sepia' ? 'light' : readerTheme || cabinetTheme;
    root.dataset.theme = effectiveTheme;
    root.dataset.bsTheme = effectiveTheme;
  }

  if (reader) {
    try {
      const appearance = JSON.parse(localStorage.getItem('llt:reader-appearance-v1'));
      const legacy = localStorage.getItem('readerDarkTheme');
      const theme = appearance ? appearance.theme : legacy === null ? null : legacy === 'true' ? 'dark' : 'light';
      if (['light', 'dark', 'sepia'].includes(theme)) root.dataset.readerTheme = theme;
    } catch (_) { }
    document.addEventListener('llt:reader-theme-change', applyTheme);
  }
  applyTheme();
  system.addEventListener('change', applyTheme);
  window.addEventListener('storage', event => {
    if (systemOnly || (event.key !== key && event.key !== null)) return;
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
