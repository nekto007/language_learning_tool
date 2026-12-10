(() => {
    'use strict';

    const defaults = {size: 18, font: 'sans', spacing: 'normal', width: 'normal', theme: null, highlight_words: true};
    const root = document.documentElement;
    const panel = document.getElementById('readerSettings');
    const reader = document.getElementById('readerBody');
    const key = 'llt:reader-appearance-v2:' + reader.dataset.readerAccount;
    const controls = [...document.querySelectorAll('[data-reader-setting]')];
    const themes = [...document.querySelectorAll('[name="reader-theme"]')];
    const highlight = document.getElementById('reader-highlight-words');
    const status = document.getElementById('reader-preferences-status');
    const sizeValue = document.getElementById('reader-size-value');
    const server = JSON.parse(panel.dataset.preferences);
    let version = server.version;
    let pending = null;
    let sending = false;
    let timer;
    let accountChanged = false;

    function readLocal() {
        try {
            const cached = JSON.parse(localStorage.getItem(key));
            if (cached?.pending && cached.version === version) return cached.values;
            if (version) return null;
            if (cached) return cached.values ?? cached;
            const old = JSON.parse(localStorage.getItem('llt:reader-appearance-v1'));
            if (old) return old;
            const size = localStorage.getItem('readerFontSize');
            const theme = localStorage.getItem('readerDarkTheme');
            return size !== null || theme !== null
                ? {size: size ?? defaults.size, theme: theme === null ? null : theme === 'true' ? 'dark' : 'light'}
                : null;
        } catch (_) {
            return null;
        }
    }

    function cache(values, pending = false) {
        try { localStorage.setItem(key, JSON.stringify({values, version, pending})); } catch (_) {}
    }

    function render(candidate) {
        const values = {...defaults};
        for (const control of controls) {
            const name = control.dataset.readerSetting;
            const value = String(candidate[name]);
            if (name === 'size') {
                const size = Number(value);
                if (Number.isInteger(size) && size >= +control.min && size <= +control.max) values.size = size;
            } else if ([...control.options].some(option => option.value === value)) {
                values[name] = value;
            }
            control.value = values[name];
        }
        if (themes.some(theme => theme.value === candidate.theme)) values.theme = candidate.theme;
        values.highlight_words = typeof candidate.highlight_words === 'boolean' ? candidate.highlight_words : true;
        highlight.checked = values.highlight_words;
        root.dataset.readerHighlightWords = String(values.highlight_words);
        for (const word of reader.querySelectorAll('.word-clickable[data-learning-state]')) {
            const state = word.dataset.learningState === 'mastered' ? 'Выучено' : 'В изучении';
            word.setAttribute('aria-label', 'Перевести: ' + word.dataset.word + (values.highlight_words ? '. ' + state : ''));
        }
        sizeValue.value = values.size + ' px';
        window.readerReflow(() => {
            root.style.setProperty('--reader-size', values.size + 'px');
            root.dataset.readerFont = values.font;
            root.dataset.readerSpacing = values.spacing;
            root.dataset.readerWidth = values.width;
            if (values.theme) root.dataset.readerTheme = values.theme;
            else delete root.dataset.readerTheme;
            document.dispatchEvent(new Event('llt:reader-theme-change'));
            for (const theme of themes) theme.checked = theme.value === (values.theme ?? root.dataset.theme);
        });
        return values;
    }

    function setStatus(message = '') {
        status.textContent = message;
        status.hidden = !message;
    }

    async function flush() {
        if (sending || !pending || accountChanged || reader.dataset.disableReading) return;
        const values = pending;
        pending = null;
        sending = true;
        let failed = false;
        try {
            const response = await fetch(panel.dataset.saveUrl, {
                method: 'PATCH',
                credentials: 'same-origin',
                keepalive: true,
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content,
                },
                body: JSON.stringify({version, values}),
            });
            if (accountChanged) return;
            if (response.status === 409) {
                const {preferences} = await response.json();
                version = preferences.version;
                pending = null;
                currentValues = render(preferences.values);
                cache(currentValues);
                setStatus('Загружены настройки, сохранённые на другом устройстве.');
            } else if (response.ok) {
                version = (await response.json()).version;
                cache(currentValues, Boolean(pending));
                setStatus();
            } else {
                throw new Error('reader preferences');
            }
        } catch (_) {
            failed = true;
            pending ??= values;
            setStatus('Не удалось сохранить настройки в аккаунте.');
        } finally {
            sending = false;
            if (pending && !failed) void flush();
        }
    }

    function update(values) {
        currentValues = render(values);
        cache(currentValues, true);
        pending = currentValues;
        clearTimeout(timer);
        timer = setTimeout(flush, 250);
    }

    const local = readLocal();
    let currentValues = render(local ?? server.values);
    if (version && !local) cache(currentValues);
    if (local) update(currentValues);
    for (const control of [...controls, ...themes, highlight]) {
        control.addEventListener('input', () => {
            const values = Object.fromEntries(controls.map(item => [item.dataset.readerSetting, item.value]));
            values.theme = themes.includes(control) ? control.value : currentValues.theme;
            values.highlight_words = highlight.checked;
            update(values);
        });
    }
    window.addEventListener('online', flush);
    window.addEventListener('pagehide', flush);
    window.addEventListener('llt:account-changed', () => {
        accountChanged = true;
        clearTimeout(timer);
    });
    new MutationObserver(() => {
        if (currentValues.theme) return;
        for (const theme of themes) theme.checked = theme.value === root.dataset.theme;
    }).observe(root, {attributeFilter: ['data-theme']});
    document.getElementById('reader-reset').addEventListener('click', () => update(defaults));

    for (const trigger of document.querySelectorAll('[data-reader-panel]')) {
        const dialog = document.getElementById(trigger.dataset.readerPanel);
        trigger.addEventListener('click', () => {
            dialog.showModal();
            const current = dialog.querySelector('[aria-current], input');
            if (current) {
                current.focus({preventScroll: true});
                current.scrollIntoView({block: 'nearest'});
            }
        });
        dialog.querySelector('[data-reader-close]').addEventListener('click', () => dialog.close());
        dialog.addEventListener('close', () => {
            // Native dialog restores its opener. Use a fallback only if focus
            // stayed inside or returned to the document body.
            if (dialog.contains(document.activeElement) || document.activeElement === document.body) {
                trigger.focus({preventScroll: true});
            }
        });
        dialog.addEventListener('click', event => {
            if (event.target !== dialog) return;
            const box = dialog.getBoundingClientRect();
            if (event.clientX < box.left || event.clientX > box.right ||
                event.clientY < box.top || event.clientY > box.bottom) dialog.close();
        });
    }
})();
