/* Bounded funnel goals with an allowlisted signup failure reason. */
(function () {
    'use strict';
    var element = document.getElementById('llt-metrika-config');
    if (!element || window.lltMetrikaGoal) return;
    var config;
    try { config = JSON.parse(element.textContent); } catch (_) { return; }
    if (!Number.isSafeInteger(config.id) || config.id <= 0) return;

    var allowed = new Set([
        'landing_preview_started', 'landing_preview_answered', 'landing_registration_click',
        'study_start_view', 'study_start_click', 'signup_completed', 'signup_failed',
        'learning_answered', 'lesson_completed',
        'word_check_started', 'word_check_completed', 'word_check_register_click'
    ]);
    var signupReasons = new Set([
        'password_too_short', 'password_too_long', 'password_no_digit',
        'password_no_upper', 'password_no_lower', 'password_no_letter',
        'password_common', 'password_matches_identity', 'password_trivial',
        'passwords_mismatch', 'username_taken', 'username_invalid', 'email_taken', 'email_invalid',
        'csrf', 'other'
    ]);
    var oncePerPage = new Set();
    window.ym = window.ym || function () {
        (window.ym.a = window.ym.a || []).push(arguments);
    };
    window.ym.l = window.ym.l || Date.now();
    window.lltMetrikaGoal = function (name, params) {
        if (!allowed.has(name)) return;
        // First checked answer on this page, including an incorrect answer.
        if (name === 'learning_answered') {
            if (oncePerPage.has(name)) return;
            oncePerPage.add(name);
        }
        try {
            if (name === 'signup_failed') {
                if (params && signupReasons.has(params.reason)) {
                    window.ym(config.id, 'reachGoal', name, { reason: params.reason });
                }
            } else {
                window.ym(config.id, 'reachGoal', name);
            }
        } catch (_) { /* optional analytics */ }
    };

    window.ym(config.id, 'init', config.options);
    var script = document.createElement('script');
    script.async = true;
    script.src = 'https://mc.yandex.ru/metrika/tag.js?id=' + config.id;
    if (element.nonce) script.nonce = element.nonce;
    document.head.appendChild(script);

    // Intent only; actual learning is reported from server grading below.
    document.addEventListener('DOMContentLoaded', function () {
        if (document.querySelector('[data-study-start]')) window.lltMetrikaGoal('study_start_view');
        // Defence in depth alongside the disabled field recording in Metrica.
        document.querySelectorAll('input, textarea').forEach(function (field) {
            field.classList.add('ym-disable-keys');
        });
    });
    document.addEventListener('click', function (event) {
        if (event.target.closest && event.target.closest('[data-study-start] .study-start__cta')) {
            window.lltMetrikaGoal('study_start_click');
        }
    });

    // Existing exercise scripts keep receiving the original Response, even if
    // analytics fails. We read only our server's allowlisted goal names.
    if (typeof window.fetch === 'function') {
        var originalFetch = window.fetch;
        window.fetch = function () {
            return originalFetch.apply(this, arguments).then(function (response) {
                try {
                    if (response.ok && new URL(response.url).origin === window.location.origin) {
                        (response.headers.get('X-LLT-Learning-Goals') || '').split(',').forEach(function (goal) {
                            window.lltMetrikaGoal(goal);
                        });
                    }
                } catch (_) { /* never affect grading or navigation */ }
                return response;
            });
        };
    }
}());
