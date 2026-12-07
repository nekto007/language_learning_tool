'use strict';

function normalizeText(text) {
    return text.trim().replace(/[‘’]/g, "'").replace(/\s+/gu, ' ')
        .toLowerCase().replace(/[?.]$/u, '').trimEnd();
}

function evaluateActivity(activity, answer, unlisted) {
    if (activity.kind === 'matching') {
        if (activity.pairs.some(pair => !answer[pair.left_id])) {
            return {verdict: 'incomplete', lines: [activity.match_incomplete || 'Выберите слово для каждого числа.']};
        }
        const differences = activity.pairs.filter(pair => answer[pair.left_id] !== pair.right_id);
        return differences.length
            ? {verdict: 'review', lines: ['Сверьте пары.', ...differences.map(pair => pair.explanation_ru)]}
            : {verdict: 'correct', lines: [activity.explanation_ru]};
    }
    if (activity.kind === 'single_choice') {
        if (!answer) return {verdict: 'incomplete', lines: ['Выберите один вариант.']};
        const option = activity.options.find(candidate => candidate.id === answer);
        return answer === activity.correct_option_id
            ? {verdict: 'correct', lines: [activity.explanation_ru]}
            : {verdict: 'review', lines: activity.default_feedback_in_explanation
                ? [activity.explanation_ru] : [option?.feedback_ru || unlisted, activity.explanation_ru]};
    }
    const normalize = activity.answer_format === 'single_word'
        ? text => text.trim().toLowerCase() : normalizeText;
    const normalized = normalize(answer);
    if (!normalized) return {verdict: 'incomplete', lines: ['Напишите ответ по-английски.']};
    if (activity.accepted.some(candidate => normalize(candidate) === normalized)) {
        return {verdict: 'correct', lines: [activity.explanation_ru]};
    }
    const example = activity.recheck_examples.find(candidate => normalizeText(candidate.input) === normalized);
    return {verdict: 'review', lines: [example?.feedback_ru || unlisted, activity.explanation_ru]};
}

function startPilot() {
    const byId = id => document.getElementById(id);
    const pack = JSON.parse(byId('school-package').textContent);
    const activities = pack.stages.flatMap(stage => stage.activities.map(activity => ({stage, activity})));
    const main = byId('school-activity');
    const heading = byId('school-heading');
    const input = byId('school-input');
    const feedback = byId('school-feedback');
    const previousReference = byId('school-reference');
    const check = byId('school-check');
    const next = byId('school-next');
    const finish = byId('school-finish');
    const lessonButtons = [...document.querySelectorAll('[data-starter-lesson]')];
    let index = 0;
    let readAnswer;

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function renderReference(stage, activity) {
        previousReference.replaceChildren();
        if (pack.starter) {
            if (activity.worked_example) {
                const details = element('details', '', 'school-reference');
                details.append(element('summary', 'Посмотреть пример'), element('p', activity.worked_example));
                previousReference.append(details);
            } else if (activity.id === 'transfer-1') {
                previousReference.append(element('p', 'Можно попробовать прочитать вслух. Здесь проверяется написание.'));
            }
            return;
        }
        const guideGoals = {
            'numbers-reference': 'num.',
            'objects-reference': 'lex.',
            'ownership-reference': 'own.',
        };
        for (const id of stage.reference_ids) {
            if (!activity.goals.some(goal => goal.startsWith(guideGoals[id]))) continue;
            const guide = pack.review_cards.find(card => card.id === id);
            const details = element('details', '', 'school-reference');
            details.open = index === 0;
            details.append(element('summary', guide.title_ru));
            details.append(...guide.body_ru.map(line => element('p', line)));
            if (guide.examples) {
                const list = element('ul');
                list.lang = 'en';
                list.append(...guide.examples.map(pair => element('li', pair.digit + ' · ' + pair.en)));
                details.append(list);
            }
            previousReference.append(details);
        }
    }

    function renderMatching(activity) {
        const rows = new Map();
        for (const number of activity.left) {
            const row = element('label', '', 'school-match');
            const select = element('select');
            select.lang = 'en';
            select.setAttribute('aria-label', (activity.match_label || 'Число') + ' ' + number.label);
            const placeholder = new Option(pack.starter ? 'Буква' : 'Выберите слово', '');
            placeholder.lang = 'ru';
            select.append(placeholder, ...activity.right.map(word => new Option(word.label, word.id)));
            row.append(element('span', number.label), select);
            rows.set(number.id, select);
            input.append(row);
        }
        return () => Object.fromEntries([...rows].map(([key, select]) => [key, select.value]));
    }

    function renderChoice(activity) {
        const group = element('div');
        group.setAttribute('role', 'radiogroup');
        group.setAttribute('aria-labelledby', 'school-heading');
        for (const option of activity.options) {
            const label = element('label', '', 'school-option');
            label.lang = activity.option_language || 'en';
            const radio = element('input');
            radio.type = 'radio';
            radio.name = 'school-choice';
            radio.value = option.id;
            label.append(radio, element('span', option.label));
            group.append(label);
        }
        input.append(group);
        return () => group.querySelector('input:checked')?.value || '';
    }

    function renderText() {
        const field = element('input');
        field.type = 'text';
        field.lang = 'en';
        field.autocomplete = 'off';
        field.autocapitalize = 'none';
        field.spellcheck = false;
        field.maxLength = 180;
        field.setAttribute('aria-label', 'Ответ по-английски');
        input.append(field);
        return () => field.value;
    }

    function render(focus) {
        const {stage, activity} = activities[index];
        heading.textContent = activity.prompt_ru;
        if (pack.starter) {
            const lessonNumber = pack.stages.indexOf(stage) + 1;
            const activityNumber = stage.activities.indexOf(activity) + 1;
            byId('school-stage').textContent = 'Урок ' + lessonNumber + ' из ' + pack.stages.length + ' · ' + stage.title_ru;
            byId('school-progress').textContent = 'Задание ' + activityNumber + ' из ' + stage.activities.length;
            for (const button of lessonButtons) {
                if (button.dataset.starterLesson === stage.id) button.setAttribute('aria-current', 'step');
                else button.removeAttribute('aria-current');
            }
        } else {
            byId('school-stage').textContent = stage.title_ru;
            byId('school-progress').textContent = 'Задание ' + (index + 1) + ' из ' + activities.length;
        }
        byId('school-scenario').textContent = stage.context_ru || '';
        renderReference(stage, activity);
        input.replaceChildren();
        if (activity.kind === 'matching') readAnswer = renderMatching(activity);
        else if (activity.kind === 'single_choice') readAnswer = renderChoice(activity);
        else readAnswer = renderText();
        feedback.replaceChildren();
        delete feedback.dataset.verdict;
        check.hidden = false;
        check.textContent = 'Проверить';
        next.hidden = true;
        next.textContent = index + 1 === activities.length ? 'Завершить' : 'Дальше';
        main.hidden = false;
        finish.hidden = true;
        if (focus) heading.focus();
    }

    function verify() {
        const {activity} = activities[index];
        const result = evaluateActivity(activity, readAnswer(), pack.checking.unlisted_ru);
        feedback.dataset.verdict = result.verdict;
        const lines = result.lines.map(line => element('p', line));
        if (result.verdict === 'correct') lines.unshift(element('strong', 'Верно'));
        feedback.replaceChildren(...lines);
        if (result.verdict === 'incomplete') return;
        next.hidden = false;
        if (result.verdict === 'correct') {
            input.querySelectorAll('input, select').forEach(field => { field.disabled = true; });
            check.hidden = true;
            next.focus();
        } else {
            check.textContent = 'Проверить снова';
        }
    }

    check.addEventListener('click', verify);
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter' && event.target.type === 'text' && !event.isComposing && !check.hidden) {
            event.preventDefault();
            verify();
        }
    });
    input.addEventListener('input', () => {
        if (!check.hidden) {
            feedback.replaceChildren();
            delete feedback.dataset.verdict;
        }
    });
    next.addEventListener('click', () => {
        index += 1;
        if (index < activities.length) {
            render(true);
            return;
        }
        input.replaceChildren();
        main.hidden = true;
        finish.hidden = false;
        byId('school-finish-heading').focus();
    });
    byId('school-reset').addEventListener('click', () => {
        index = 0;
        render(true);
    });
    for (const button of lessonButtons) {
        button.disabled = false;
        button.addEventListener('click', () => {
            index = activities.findIndex(({stage}) => stage.id === button.dataset.starterLesson);
            byId('starter-lessons').open = false;
            render(true);
        });
    }
    feedback.classList.add('school-feedback');
    render(false);
}

if (typeof module !== 'undefined') module.exports = {evaluateActivity, normalizeText};
else startPilot();
