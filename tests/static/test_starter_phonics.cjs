const assert = require('node:assert/strict');
const test = require('node:test');
const {evaluateActivity} = require('../../app/static/js/school-a1-pilot.js');

test('Starter transfer reveals the written answer only after nonempty input', () => {
    const activity = {
        kind: 'exact_text', answer_format: 'single_word', accepted: ['map'], recheck_examples: [],
        explanation_ru: 'map — карта.',
    };
    for (const empty of ['', ' \t ']) {
        const verdict = evaluateActivity(activity, empty, 'Сверьте ответ.');
        assert.equal(verdict.verdict, 'incomplete');
        assert.equal(verdict.lines.some(line => line.includes('map')), false);
    }
    for (const valid of ['map', ' MAP ']) {
        assert.equal(evaluateActivity(activity, valid, '').verdict, 'correct');
    }
    for (const wrong of ['ma', 'm ap', 'm-ap', 'map.', 'mар', 'pam']) {
        const verdict = evaluateActivity(activity, wrong, 'Сверьте ответ.');
        assert.equal(verdict.verdict, 'review');
        assert.equal(verdict.lines.includes('map — карта.'), true);
    }
});

test('Starter case matching requires all pairs and shows the right forms after checking', () => {
    const activity = {
        kind: 'matching', match_incomplete: 'Выберите букву для каждой пары.',
        pairs: [{left_id: 'M', right_id: 'm', explanation_ru: 'M → m'}, {left_id: 'S', right_id: 's'}],
        explanation_ru: 'Все пары совпали.',
    };
    assert.deepEqual(evaluateActivity(activity, {M: 'm'}, ''), {
        verdict: 'incomplete', lines: ['Выберите букву для каждой пары.'],
    });
    assert.equal(evaluateActivity(activity, {M: 's', S: 's'}, '').verdict, 'review');
    assert.equal(evaluateActivity(activity, {M: 'm', S: 's'}, '').verdict, 'correct');
});
