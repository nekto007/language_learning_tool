(() => {
    let selectedFile;

    document.addEventListener('submit', async (event) => {
        const form = event.target;
        const section = form.closest('#translation-batch');
        if (!section) return;

        event.preventDefault();
        const data = new FormData(form);
        const file = data.get('file');
        if (file?.name) selectedFile = file;
        if (selectedFile) data.set('file', selectedFile);

        const button = form.querySelector('button[type="submit"]');
        const error = section.querySelector('[data-batch-request-error]');
        error.hidden = true;
        button.disabled = true;
        section.setAttribute('aria-busy', 'true');
        try {
            // The form has an <input name="action">, which shadows form.action.
            const response = await fetch(form.getAttribute('action'), {
                method: 'POST',
                headers: { 'X-Translation-Preview': '1', 'X-Requested-With': 'XMLHttpRequest' },
                body: data,
            });
            if (response.status === 400 && response.headers.get('Content-Type')?.includes('application/json')) {
                const problem = await response.json();
                if (problem.csrf_expired) {
                    error.textContent = 'Сессия устарела. Обновите страницу и повторите загрузку.';
                    error.hidden = false;
                    return;
                }
            }
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const updated = page.getElementById('translation-batch');
            if (!updated) throw new Error('Missing translation form');

            const reselect = updated.querySelector('[data-batch-reselect]');
            if (reselect) {
                reselect.hidden = true;
                reselect.querySelector('input').disabled = true;
            } else {
                selectedFile = undefined;
            }
            section.replaceWith(updated);
            updated.querySelector('h2').focus();
        } catch {
            error.textContent = 'Не удалось получить ответ. Обновите страницу или повторите загрузку.';
            error.hidden = false;
        } finally {
            button.disabled = false;
            section.removeAttribute('aria-busy');
        }
    });
})();
