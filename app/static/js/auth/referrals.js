document.getElementById('copy-referral-link').addEventListener('click', () => {
    const url = document.getElementById('referral-url').textContent.trim();
    const status = document.getElementById('referral-copy-status');

    lltCopyText(url, (ok) => {
        status.textContent = ok ? 'Ссылка скопирована' : 'Не удалось скопировать ссылку';
    });
});
