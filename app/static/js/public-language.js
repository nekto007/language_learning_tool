// Public pages: the "this page is available in your language" hint.
// Closing it, or picking any language in the footer switcher, hides the hint for a year.
(function () {
  function hideHintForAYear() {
    try {
      document.cookie = 'llt_lang_banner=off; path=/; max-age=31536000; SameSite=Lax';
    } catch (e) { /* cookies blocked: the hint simply comes back next time */ }
  }

  document.addEventListener('click', function (event) {
    var target = event.target.closest && event.target.closest('[data-web-language-switch] a, [data-language-banner-close]');
    if (!target) return;
    hideHintForAYear();
    if (target.hasAttribute('data-language-banner-close')) {
      var banner = target.closest('[data-language-banner]');
      if (banner) banner.hidden = true;
    }
  });
})();
