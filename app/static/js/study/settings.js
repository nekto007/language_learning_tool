(() => {
    const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;
    const loading = document.getElementById('telegram-loading');
    const linked = document.getElementById('telegram-linked');
    const notLinked = document.getElementById('telegram-not-linked');
    const codeButton = document.getElementById('btn-generate-code');
    const codeArea = document.getElementById('telegram-code-area');

    function render(data) {
        loading.hidden = true;
        linked.hidden = !data.linked;
        notLinked.hidden = Boolean(data.linked);
        if (!data.linked) return;
        document.getElementById('telegram-username').textContent = data.username ? '@' + data.username : '';
        if (data.linked_at) {
            const date = new Date(data.linked_at);
            document.getElementById('telegram-linked-at').textContent = date.toLocaleDateString();
        }
    }

    fetch('/telegram/status', {cache: 'no-store'})
        .then(response => {
            if (!response.ok) throw new Error('telegram_status');
            return response.json();
        })
        .then(render)
        .catch(() => { loading.textContent = (window.I18N?.settings_error_of_charging || "Ошибка загрузки"); });

    document.addEventListener('llt:telegram-linked', event => render(event.detail));

    codeButton?.addEventListener('click', async () => {
        codeButton.disabled = true;
        const previousLabel = codeButton.textContent;
        codeButton.textContent = (window.I18N?.settings_generation || "Генерация…");
        try {
            const response = await fetch('/telegram/generate-code', {
                method: 'POST',
                headers: {'X-CSRFToken': csrfToken, 'Content-Type': 'application/json'},
            });
            const data = await response.json();
            if (!data.success) {
                alert(data.error || (window.I18N?.answer_diff_wrong || "Ошибка"));
                codeButton.textContent = previousLabel;
                return;
            }
            document.getElementById('telegram-code').textContent = data.code;
            document.getElementById('telegram-code-ttl').textContent = data.expires_in_minutes;
            codeArea.hidden = false;
            codeButton.textContent = codeButton.dataset.retryText;
        } catch (_) {
            alert((window.I18N?.settings_the_network_error || "Ошибка сети"));
            codeButton.textContent = previousLabel;
        } finally {
            codeButton.disabled = false;
        }
    });

    document.getElementById('telegram-unlink').addEventListener('click', async () => {
        if (!confirm((window.I18N?.settings_to_link_telegramnotifications_will_stop_coming || "Отвязать Telegram? Уведомления перестанут приходить."))) return;
        try {
            const response = await fetch('/telegram/unlink', {
                method: 'POST', headers: {'X-CSRFToken': csrfToken},
            });
            const data = await response.json();
            if (!data.success) return alert(data.error || (window.I18N?.answer_diff_wrong || "Ошибка"));
            window.location.reload();
        } catch (_) {
            alert((window.I18N?.settings_the_network_error || "Ошибка сети"));
        }
    });
})();

// ── Form validation ──
(function () {
    const FIELD_RULES = [
        { id: 'new_words_per_day', min: 1, max: 50,  label: (window.I18N?.settings_new_words_per_day || "Новых слов в день") },
        { id: 'reviews_per_day',   min: 5, max: 500, label: (window.I18N?.settings_repeats_per_day || "Повторений в день") },
        { id: 'show_hint_time',    min: 0, max: 60,  label: (window.I18N?.settings_the_story_s || "Подсказка (сек)") },
    ];

    function clearError(fieldId) {
        const input = document.getElementById(fieldId);
        const errEl = document.getElementById('error-' + fieldId);
        if (!input || !errEl) return;
        input.removeAttribute('aria-invalid');
        errEl.textContent = '';
        errEl.hidden = true;
    }

    function showError(fieldId, message) {
        const input = document.getElementById(fieldId);
        const errEl = document.getElementById('error-' + fieldId);
        if (!input || !errEl) return;
        input.setAttribute('aria-invalid', 'true');
        errEl.textContent = message;
        errEl.hidden = false;
    }

    function validateField(rule) {
        const input = document.getElementById(rule.id);
        if (!input) return true;
        const raw = input.value.trim();
        if (raw === '') {
            showError(rule.id, rule.label + (window.I18N?.settings_fields_required_to_fill || ": поле обязательно для заполнения"));
            return false;
        }
        const val = Number(raw);
        if (!Number.isInteger(val) || isNaN(val)) {
            showError(rule.id, rule.label + (window.I18N?.settings_enter_the_whole_number || ": введите целое число"));
            return false;
        }
        if (val < rule.min || val > rule.max) {
            showError(rule.id, rule.label + (window.I18N?.settings_the_permissible_range || ": допустимый диапазон") + " " + rule.min + '–' + rule.max);
            return false;
        }
        clearError(rule.id);
        return true;
    }

    const form = document.getElementById('account-study-form');
    if (form) {
        // Live validation on blur
        FIELD_RULES.forEach(function (rule) {
            const input = document.getElementById(rule.id);
            if (input) {
                input.addEventListener('blur', function () { validateField(rule); });
                input.addEventListener('input', function () { clearError(rule.id); });
            }
        });

        // Block submission if any field is invalid
        form.addEventListener('submit', function (e) {
            let valid = true;
            FIELD_RULES.forEach(function (rule) {
                if (!validateField(rule)) valid = false;
            });
            if (!valid) {
                e.preventDefault();
                const firstErr = form.querySelector('[aria-invalid="true"]');
                if (firstErr) firstErr.focus();
            }
        });
    }
})();
