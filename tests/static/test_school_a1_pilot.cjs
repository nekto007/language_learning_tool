'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {normalizeText, evaluateActivity} = require('../../app/static/js/school-a1-pilot.js');
const pack = require('../../app/landing/content/school-a1/school-lost-property.v0.1.0-draft.1.json');
const activities = pack.stages.flatMap(stage => stage.activities);
const grade = (activity, answer) => evaluateActivity(activity, answer, pack.checking.unlisted_ru);

test('authored spellings and semantic variants pass without broad matching', () => {
    for (const activity of activities.filter(item => item.kind === 'exact_text')) {
        const accepted = activity.accepted.map(normalizeText);
        assert.equal(new Set(accepted).size, accepted.length, activity.id);
        for (const answer of activity.accepted) {
            assert.equal(grade(activity, answer).verdict, 'correct', activity.id);
        }
        for (const example of activity.recheck_examples) {
            const result = grade(activity, example.input);
            assert.equal(result.verdict, 'review', activity.id);
            assert.equal(result.lines[0], example.feedback_ru, activity.id);
        }
    }
    const question = activities.find(item => item.id === 'art-club-question');
    assert.equal(grade(question, '  WHOSE  BLUE  BACKPACK  IS THIS  ').verdict, 'correct');
    assert.equal(grade(question, 'Whose school bag is this?').verdict, 'correct');
    assert.equal(grade(question, 'Whose schoolbag is this?').verdict, 'correct');
    const owner = activities.find(item => item.id === 'art-club-owner');
    assert.equal(grade(owner, "  IT'S NOOR'S BACKPACK.").verdict, 'correct');
    assert.equal(grade(owner, 'it’s noor’s school bag').verdict, 'correct');
    assert.equal(grade(owner, 'Not sure').lines[0], pack.checking.unlisted_ru);
});

test('matching covers all 10 numbers and distinguishes partial and wrong pairs', () => {
    const activity = activities.find(item => item.kind === 'matching');
    const values = Object.fromEntries(activity.pairs.map(row => [row.left_id, row.right_id]));
    assert.equal(Object.keys(values).length, 10);
    assert.equal(grade(activity, values).verdict, 'correct');
    assert.equal(grade(activity, {...values, 'n-12': ''}).verdict, 'incomplete');
    assert.equal(grade(activity, {...values, 'n-12': 'w-eleven'}).verdict, 'review');
});

test('each choice exposes exactly one canonical option and feedback', () => {
    for (const activity of activities.filter(item => item.kind === 'single_choice')) {
        assert.equal(grade(activity, '').verdict, 'incomplete');
        assert.equal(activity.options.filter(option => grade(activity, option.id).verdict === 'correct').length, 1);
    }
});
