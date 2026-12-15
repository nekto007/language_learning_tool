'use strict';

const archiveForm = document.querySelector('[data-course-audio-archives]');
if (archiveForm) {
    const fileInput = archiveForm.elements.namedItem('file');
    const results = document.querySelector('[data-course-audio-results]');
    const submit = archiveForm.querySelector('button[type="submit"]');

    archiveForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (submit.disabled) return;
        const files = Array.from(fileInput.files);
        const payload = new FormData(archiveForm);
        submit.disabled = true;
        results.replaceChildren();
        try {
            for (const file of files) {
                const row = results.appendChild(document.createElement('li'));
                row.textContent = file.name + ' — загружается…';
                payload.set('file', file);
                try {
                    const response = await fetch(archiveForm.action, {
                        method: 'POST',
                        headers: {Accept: 'application/json'},
                        body: payload,
                    });
                    if (response.status === 413) throw new Error('Превышен лимит 16 МБ на запрос.');
                    const result = await response.json();
                    if (!response.ok) {
                        row.textContent = (result.module || file.name) + ' — ошибка: ' + result.error;
                        continue;
                    }
                    const link = document.createElement('a');
                    link.href = result.url;
                    link.textContent = result.module;
                    row.replaceChildren(link, ' — загружено файлов: ' + result.uploaded +
                        ', не хватает ' + result.missing);
                } catch (error) {
                    row.textContent = file.name + ' — ошибка: ' +
                        (error instanceof SyntaxError ? 'Сервер не вернул результат загрузки.' : error.message);
                }
            }
        } finally {
            submit.disabled = false;
        }
    });
}
