'use strict';

// Send the parts of a course bundle one request each (a request is limited to
// 16 MB), then open the combined preview for the stored upload.
const bundleForm = document.querySelector('[data-course-bundle]');
if (bundleForm) {
    const fileInput = bundleForm.elements.namedItem('file');
    const uploadInput = bundleForm.elements.namedItem('upload');
    const csrf = bundleForm.elements.namedItem('csrf_token').value;
    const progress = document.querySelector('[data-course-bundle-progress]');
    const submit = bundleForm.querySelector('button[type="submit"]');

    // Returning from the preview with the Back button restores a usable form.
    window.addEventListener('pageshow', () => {
        fileInput.disabled = false;
        submit.disabled = false;
    });

    bundleForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (submit.disabled) return;
        const files = Array.from(fileInput.files);
        if (!files.length) return;
        submit.disabled = true;
        progress.replaceChildren();
        let upload = '';
        let failed = false;
        for (const file of files) {
            const row = progress.appendChild(document.createElement('li'));
            row.textContent = file.name + ' — отправляется…';
            const payload = new FormData();
            payload.set('csrf_token', csrf);
            payload.set('upload', upload);
            payload.set('file', file);
            try {
                const response = await fetch(bundleForm.dataset.partsUrl, {
                    method: 'POST', headers: {Accept: 'application/json'}, body: payload,
                });
                if (response.status === 413) throw new Error('часть больше лимита запроса.');
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || 'сервер отклонил часть.');
                upload = result.upload;
                row.textContent = file.name + ' — часть ' + result.part + ' из ' + result.parts + ' получена';
            } catch (error) {
                failed = true;
                row.textContent = file.name + ' — ошибка: ' +
                    (error instanceof SyntaxError ? 'сервер не вернул ответ.' : error.message);
                break;
            }
        }
        if (failed) {
            submit.disabled = false;
            return;
        }
        const row = progress.appendChild(document.createElement('li'));
        row.textContent = 'Проверка комплекта… Это может занять минуту.';
        uploadInput.value = upload;
        fileInput.disabled = true;
        bundleForm.submit();
    });
}

const applyForm = document.querySelector('[data-course-bundle-apply]');
if (applyForm) {
    applyForm.addEventListener('submit', (event) => {
        const button = applyForm.querySelector('button[type="submit"]');
        if (button.disabled) {
            event.preventDefault();
            return;
        }
        button.disabled = true;
        button.textContent = 'Применяется…';
    });
}
