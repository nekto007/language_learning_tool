// Run in the document head so a saved choice is applied before the passage paints.
(() => {
  const account = document.currentScript.dataset.account;
  const key = 'llt:reading-translation:' + account;
  const root = document.documentElement;
  try {
    const saved = localStorage.getItem(key);
    if (saved === 'on' || saved === 'off') root.dataset.readingTranslation = saved;
  } catch (_) {
    // The authored level default still works when storage is denied.
  }
  document.addEventListener('DOMContentLoaded', () => {
    const toggle = document.querySelector('.reading-passage__translation-switch input');
    if (!toggle) return;
    if (root.dataset.readingTranslation) toggle.checked = root.dataset.readingTranslation === 'on';
    toggle.addEventListener('change', () => {
      const choice = toggle.checked ? 'on' : 'off';
      root.dataset.readingTranslation = choice;
      try { localStorage.setItem(key, choice); } catch (_) { /* This page still uses the choice. */ }
    });
  }, {once: true});
})();
