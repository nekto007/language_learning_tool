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

for (const [mode, statuses, endpoint] of [
    ['request', [502, 503], '/curriculum/submit'],
    ['snapshot', [502, 503, 504], '/curriculum/progress'],
]) {
    for (const status of statuses) {
        test(`${mode} retries HTTP ${status} just once with the same request`, async () => {
            const calls = [];
            const answer = {status};
            const {save, timers} = harness(async (url, opts) => {
                calls.push([url, opts]);
                return answer;
            });
            const pending = save[mode](endpoint, params);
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
}

test('snapshot retries a network failure and returns the successful response', async () => {
    let count = 0;
    const answer = {status: 201};
    const {save, timers} = harness(async () => {
        if (++count === 1) throw new TypeError('network failure');
        return answer;
    });
    const pending = save.snapshot('/curriculum/progress', params);
    await fireRetry(timers);
    assert.equal(await pending, answer);
    assert.equal(count, 2);
});

test('snapshot passes through a second network failure without starting a third request', async () => {
    const failure = new TypeError('network failure');
    const {save, timers} = harness(async () => { throw failure; });
    const pending = save.snapshot('/curriculum/progress', params);
    const rejected = assert.rejects(pending, error => error === failure);
    await fireRetry(timers);
    await rejected;
    assert.equal(timers.length, 0);
});

test('request passes through success, 4xx, 500 and 504 without retrying', async () => {
    for (const status of [200, 400, 409, 422, 429, 500, 504]) {
        const response = {status};
        let count = 0;
        const {save, timers} = harness(async () => { count += 1; return response; });
        const pending = save.request('/curriculum/submit', params);
        await new Promise(setImmediate);
        assert.equal(timers.length, 0, `unexpected retry for HTTP ${status}`);
        assert.equal(await pending, response);
        assert.equal(count, 1);
    }
});

test('request propagates the original network failure without retrying', async () => {
    const failure = new TypeError('network failure');
    let count = 0;
    const {save, timers} = harness(async () => { count += 1; throw failure; });
    const rejected = assert.rejects(save.request('/curriculum/submit', params), error => error === failure);
    await new Promise(setImmediate);
    assert.equal(timers.length, 0);
    await rejected;
    assert.equal(count, 1);
});

test('neither mode retries an intentional abort', async () => {
    const failure = new DOMException('Aborted', 'AbortError');
    const {save, timers} = harness(async () => { throw failure; });
    for (const mode of ['request', 'snapshot']) {
        await assert.rejects(save[mode]('/curriculum/save', params), error => error === failure);
    }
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
