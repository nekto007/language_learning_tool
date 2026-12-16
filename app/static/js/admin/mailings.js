'use strict';

const composer = document.querySelector('[data-audience]');

if (composer) {
    const status = composer.querySelector('[data-recipient-count]');
    const preview = composer.querySelector('[data-recipients]');
    const users = composer.querySelector('[data-preview-user]');
    const fields = ['preset', 'segment_id', 'channel', 'schedule', ...['signup_from', 'signup_to', 'activity', 'inactive_min',
        'inactive_max', 'plan', 'plan_days', 'level', 'telegram', 'email', 'source', 'app_usage', 'user_ids'].map((name) => 'filter_' + name)];
    let request;
    let timer;

    async function refreshAudience() {
        request?.abort();
        const controller = new AbortController();
        request = controller;
        const params = new URLSearchParams();
        for (const name of fields) {
            const field = composer.elements.namedItem(name);
            if (field.value) params.set(name, field.value);
        }
        try {
            let response;
            if (params.has('filter_user_ids')) {
                params.set('action', 'audience');
                params.set('csrf_token', composer.elements.namedItem('csrf_token').value);
                response = await fetch(composer.getAttribute('action'), {method: 'POST', body: params,
                    headers: {'Accept': 'application/json'}, signal: controller.signal});
            } else {
                response = await fetch(`${composer.dataset.audience}?${params}`, {signal: controller.signal});
            }
            const data = await response.json();
            if (controller.signal.aborted) return;
            if (!response.ok) throw new Error(data.error || 'Не удалось рассчитать аудиторию.');
            status.textContent = (data.list_found === null ? '' : `Найдено по списку: ${data.list_found}. `)
                + `По фильтрам: ${data.matched}. Доступно: ${data.eligible}. Email: ${data.counts.email}, Telegram: ${data.counts.telegram}.`
                + (data.eligible > data.limit ? ` Уточните фильтры. Лимит: ${data.limit}.` : '');
            const selected = users.value;
            preview.replaceChildren();
            users.replaceChildren(new Option('Выбрать ученика', ''));
            for (const user of data.preview) {
                const caption = `${user.name} · №${user.id}`;
                const row = document.createElement('li');
                row.textContent = caption;
                preview.append(row);
                users.add(new Option(caption, user.id, false, selected === String(user.id)));
            }
        } catch (error) {
            if (controller.signal.aborted) return;
            status.textContent = error.message || 'Не удалось рассчитать аудиторию.';
            preview.replaceChildren();
            users.replaceChildren(new Option('Выбрать ученика', ''));
        }
    }

    composer.addEventListener('input', (event) => {
        if (!fields.includes(event.target.name)) return;
        if (event.target.hasAttribute('data-segment-select')) {
            const option = event.target.selectedOptions[0];
            const selectedFilters = option.dataset.filters ? JSON.parse(option.dataset.filters) : {};
            for (const related of composer.querySelectorAll('[data-segment-select]')) {
                if (related !== event.target) related.value = '';
            }
            for (const name of fields.filter((field) => field.startsWith('filter_'))) {
                composer.elements.namedItem(name).value = selectedFilters[name.slice(7)] ?? '';
            }
        } else if (event.target.name.startsWith('filter_')) {
            for (const selection of composer.querySelectorAll('[data-segment-select]')) selection.value = '';
        }
        request?.abort();
        clearTimeout(timer);
        timer = setTimeout(refreshAudience, 350);
    });
    composer.querySelector('[data-refresh]').addEventListener('click', refreshAudience);
    const legacy = composer.querySelector('[data-legacy-select]');
    const legacyNote = composer.querySelector('[data-legacy-note]');
    const applyLegacy = (fill) => {
        // A ready email template supplies its own body: the text field is unused then.
        const option = legacy.selectedOptions[0];
        const body = composer.elements.namedItem('email');
        const chosen = Boolean(legacy.value);
        body.disabled = chosen;
        legacyNote.hidden = !chosen;
        legacyNote.textContent = chosen
            ? `Текст письма берётся из шаблона «${option.textContent}». ${option.dataset.description || ''}`.trim()
            : '';
        if (chosen && fill) {
            composer.elements.namedItem('subject').value = option.dataset.subject || '';
            composer.elements.namedItem('cta').value = option.dataset.cta || '';
        }
    };
    legacy.addEventListener('change', () => applyLegacy(true));
    composer.querySelector('[data-template-select]').addEventListener('change', (event) => {
        const option = event.target.selectedOptions[0];
        if (!option.dataset.template) return;
        composer.elements.namedItem('image').value = 'none';
        for (const [key, value] of Object.entries(JSON.parse(option.dataset.template))) {
            const field = composer.elements.namedItem(key);
            if (field) field.value = value;
        }
        // A saved template keeps its own subject and button text.
        applyLegacy(false);
    });
    applyLegacy(false);
    refreshAudience();
}
