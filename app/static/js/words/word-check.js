(() => {
    'use strict';

    const form = document.querySelector('[data-word-check]');
    if (!form) return;

    const questions = Array.from(form.querySelectorAll('fieldset'));
    const feedback = form.querySelector('[data-word-check-feedback]');
    const action = form.querySelector('[data-word-check-action]');
    const result = form.querySelector('[data-word-check-result]');
    const score = form.querySelector('[data-word-check-score]');
    const labels = (window.I18N || {}).word_check || {};
    let index = 0;
    let correctCount = 0;

    form.addEventListener('change', () => {
        action.disabled = !questions[index].querySelector('input:checked');
    });

    form.addEventListener('submit', (event) => {
        event.preventDefault();
        const question = questions[index];
        const selected = question.querySelector('input:checked');
        if (!selected || !result.hidden) return;

        if (question.disabled) {
            question.hidden = true;
            index += 1;
            questions[index].hidden = false;
            questions[index].querySelector('legend').focus();
            feedback.textContent = '';
            delete feedback.dataset.state;
            action.textContent = labels.check;
            action.disabled = true;
            return;
        }

        const correct = question.querySelector('[data-correct]');
        const correctAnswer = correct.labels[0].textContent.trim();
        const matched = selected === correct;
        if (matched) correctCount += 1;
        question.disabled = true;
        correct.closest('label').dataset.state = 'correct';
        if (!matched) selected.closest('label').dataset.state = 'incorrect';
        feedback.dataset.state = matched ? 'correct' : 'incorrect';
        feedback.textContent = (matched ? labels.correct : labels.incorrect).replace('{answer}', correctAnswer);

        if (index === 0) window.lltMetrikaGoal?.('word_check_started');
        if (index === questions.length - 1) {
            score.textContent = labels.score.replace('{correct}', correctCount).replace('{total}', questions.length);
            result.hidden = false;
            action.hidden = true;
            score.focus();
            window.lltMetrikaGoal?.('word_check_completed');
        } else {
            action.textContent = labels.next;
        }
    });

    form.querySelector('[data-word-check-register]').addEventListener('click', () => {
        window.lltMetrikaGoal?.('word_check_register_click');
    });

    questions[0].hidden = false;
    form.hidden = false;
})();
