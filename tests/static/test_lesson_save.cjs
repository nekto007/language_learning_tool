const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../app/static/js/lesson-save.js'), 'utf8');

function harness(fetch) {
    const timers = [];
    const window = {fetch};
    vm.runInNewContext(source, {
        window, Headers, TypeError,
        setTimeout(callback, ms) { timers.push({callback, ms}); },
    });
    return {save: window.LessonSave, timers};
}

async function fireRetry(timers) {
    await new Promise(setImmediate);
    assert.equal(timers.length, 1);
    const timer = timers.shift();
    assert.equal(timer.ms, 3000);
    timer.callback();
}

const params = {method: 'POST', headers: {'X-CSRFToken': 'test-token'}, body: '{"answer":42}'};

for (const status of [502, 503, 504]) {
    test(`retries HTTP ${status} just once with the same request`, async () => {
        const calls = [];
        const answer = {status};
        const {save, timers} = harness(async (url, opts) => {
            calls.push([url, opts]);
            return answer;
        });
        const pending = save.request('/curriculum/submit', params);
        await fireRetry(timers);
        assert.equal(await pending, answer);
        assert.equal(calls.length, 2);
        assert.equal(calls[0][0], calls[1][0]);
        assert.equal(calls[0][1].headers.get('X-LLT-Lesson-Retry'), null);
        assert.equal(calls[1][1].headers.get('X-LLT-Lesson-Retry'), '1');
        assert.equal(calls[1][1].body, params.body);
        assert.equal(calls[1][1].headers.get('X-CSRFToken'), 'test-token');
        assert.equal(calls[1][1].headers.get('Accept'), 'application/json');
        assert.equal(timers.length, 0);
    });
}

test('retries a network failure and returns the successful response', async () => {
    let count = 0;
    const answer = {status: 201};
    const {save, timers} = harness(async () => {
        if (++count === 1) throw new TypeError('network failure');
        return answer;
    });
    const pending = save.request('/curriculum/submit', params);
    await fireRetry(timers);
    assert.equal(await pending, answer);
    assert.equal(count, 2);
});

test('passes through second network failure without starting a third request', async () => {
    const failure = new TypeError('network failure');
    const {save, timers} = harness(async () => { throw failure; });
    const pending = save.request('/curriculum/submit', params);
    const rejected = assert.rejects(pending, error => error === failure);
    await fireRetry(timers);
    await rejected;
    assert.equal(timers.length, 0);
});

test('leaves successes, client errors, 500 responses and aborts alone', async () => {
    for (const status of [200, 400, 409, 422, 429, 500]) {
        const response = {status};
        const {save, timers} = harness(async () => response);
        assert.equal(await save.request('/curriculum/submit', params), response);
        assert.equal(timers.length, 0);
    }
    const error = new DOMException('Aborted', 'AbortError');
    const {save, timers} = harness(async () => { throw error; });
    await assert.rejects(save.request('/curriculum/submit', params), error);
    assert.equal(timers.length, 0);
});

test('superseding a progress snapshot cancels its pending retry', async () => {
    const requests = [];
    const {save, timers} = harness(async (url, options) => {
        requests.push(options.body);
        return {status: requests.length === 1 ? 503 : 200};
    });
    const old = save.snapshot('/curriculum/progress', {...params, body: 'old'});
    await new Promise(setImmediate);
    assert.equal((await save.snapshot('/curriculum/progress', {...params, body: 'new'})).status, 200);
    await fireRetry(timers);
    assert.equal((await old).status, 503);
    assert.deepEqual(requests, ['old', 'new']);
});
