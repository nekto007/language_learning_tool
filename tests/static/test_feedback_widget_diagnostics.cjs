const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../app/static/js/components/feedback_widget.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function loadWidget() {
    const nodes = new Map();
    const makeNode = () => ({
        listeners: {},
        style: {},
        value: 'Синтетический отзыв',
        addEventListener(name, fn) { this.listeners[name] = fn; },
        querySelectorAll: () => [],
        querySelector(selector) {
            if (selector === '#feedback-message') return getNode(selector);
            if (selector.includes(':checked')) return {value: 'bug'};
            return null;
        },
    });
    function getNode(id) {
        if (!nodes.has(id)) nodes.set(id, makeNode());
        return nodes.get(id);
    }
    const feedback = [];
    const responses = [];
    const shown = [];
    const networkError = new Error('test network error');
    const nativeFetch = (input, init) => {
        const url = new URL(input.url || input, 'http://example.test/learn/1/');
        const make = (data, status) => new Response(JSON.stringify(data), {
            status,
            headers: {'Content-Type': 'application/json', 'X-Request-ID': 'a'.repeat(32)},
        });
        if (url.pathname === '/network') return Promise.reject(networkError);
        if (url.pathname === '/api/feedback') feedback.push(JSON.parse(init.body.get('context')));
        const response = url.pathname.includes('/fail')
            ? make({error: 'x'.repeat(64), secret: 'private-response'}, 409)
            : url.pathname === '/logical'
                ? make({success: false, error: 'invalid_session'}, 200)
                : make({success: true, count: 0}, 200);
        responses.push(response);
        return Promise.resolve(response);
    };
    const location = new URL('http://example.test/learn/1/');
    const window = {
        fetch: nativeFetch, location, alert: message => { shown.push(message); return 42; },
        addEventListener: () => {},
    };
    const context = {
        window, URL, TextEncoder, TextDecoder, FormData, navigator: {language: 'ru'},
        document: {getElementById: getNode, addEventListener: () => {}, querySelector: () => null},
        setInterval: () => {}, setTimeout: () => {},
        get fetch() { return window.fetch; },
    };
    vm.runInNewContext(source, context);
    return {
        window, feedback, responses, shown, networkError,
        submit() { getNode('feedback-form').listeners.submit({preventDefault() {}}); },
    };
}

test('recent failed fetches and alerts are bounded, private and keep the original response', async () => {
    const {window, feedback, responses, shown, networkError, submit} = loadWidget();
    for (let i = 0; i < 12; i++) {
        const response = await window.fetch(new Request('http://example.test/fail-' + i + '?secret=omit', {
            method: 'PUT', body: 'private-request',
        }));
        assert.equal(response, responses.at(-1));
        assert.equal(response.status, 409);
        assert.equal((await response.json()).secret, 'private-response');
    }
    await window.fetch('http://other.test/fail-domains');
    await window.fetch('/logical');
    await assert.rejects(window.fetch('/network'), e => e === networkError);
    for (let i = 0; i < 7; i++) assert.equal(window.alert('Сообщение ' + i), 42);
    assert.equal(shown.length, 7);
    await tick();
    submit();

    const context = feedback[0];
    assert.equal(context.failed_requests.length, 10);
    assert.equal(context.shown_alerts.length, 5);
    assert.equal(context.shown_alerts[0], 'Сообщение 2');
    assert.equal(context.failed_requests.find(item => item.path === '/fail-11').method, 'PUT');
    assert.ok(context.failed_requests.some(item => item.status === 200 && item.error === 'invalid_session'));
    assert.ok(context.failed_requests.some(item => item.status === 0 && item.path === '/network'));
    assert.ok(context.failed_requests.some(item => item.request_id === 'a'.repeat(32)));
    assert.doesNotMatch(JSON.stringify(context), /fail-domains|secret|private-request|private-response/);
});

test('multibyte diagnostics retain recent entries within 8 KiB', async () => {
    const {window, feedback, submit} = loadWidget();
    for (let i = 0; i < 13; i++) {
        await window.fetch('/fail' + i + '/' + 'ы'.repeat(240));
        window.alert('😺'.repeat(125) + i);
    }
    await tick();
    submit();
    const context = feedback[0];
    assert.ok(Buffer.byteLength(JSON.stringify(context)) <= 8192);
    assert.ok(context.failed_requests.some(event => event.path.startsWith('/fail12/')));
    assert.ok(context.shown_alerts.at(-1).endsWith('12'));
});
