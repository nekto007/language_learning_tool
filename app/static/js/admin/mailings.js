'use strict';

const composer = document.querySelector('[data-audience]');

if (composer) {
    const status = composer.querySelector('[data-recipient-count]');
    const preview = composer.querySelector('[data-recipients]');
    const users = composer.querySelector('[data-preview-user]');
    const fields = ['preset', 'segment_id', 'channel', ...['signup_from', 'signup_to', 'activity', 'inactive_min',
        'inactive_max', 'plan', 'plan_days', 'level', 'telegram', 'email', 'source', 'app_usage'].map((name) => 'filter_' + name)];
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
            const response = await fetch(`${composer.dataset.audience}?${params}`, {signal: controller.signal});
            const data = await response.json();
            if (controller.signal.aborted) return;
            if (!response.ok) throw new Error(data.error);
            status.textContent = `По фильтрам: ${data.matched}. Доступно: ${data.eligible}. Email: ${data.counts.email}, Telegram: ${data.counts.telegram}.`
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
    composer.querySelector('[data-template-select]').addEventListener('change', (event) => {
        const option = event.target.selectedOptions[0];
        if (!option.dataset.template) return;
        composer.elements.namedItem('image').value = 'none';
        for (const [key, value] of Object.entries(JSON.parse(option.dataset.template))) {
            const field = composer.elements.namedItem(key);
            if (field) field.value = value;
        }
    });
    refreshAudience();
}
