const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname, '../../app/static/js/admin-course-audio-archives.js'), 'utf8');

test('each ZIP is sent separately and a rejected ZIP does not stop the queue', async () => {
    const files = ['A2.14.zip', 'A2.15.zip', 'A2.16.zip'].map(name => ({name}));
    const submit = {disabled: false};
    const results = {
        rows: [],
        replaceChildren() { this.rows = []; },
        appendChild(row) { this.rows.push(row); return row; },
    };
    const calls = [];
    let handler;
    let inFlight = false;
    const form = {
        action: '/admin/course-v2/modules/audio-archives',
        elements: {namedItem: () => ({files})},
        querySelector: () => submit,
        addEventListener(type, callback) {
            assert.equal(type, 'submit');
            handler = callback;
        },
    };
    vm.runInNewContext(source, {
        document: {
            querySelector: selector => selector === '[data-course-audio-archives]' ? form : results,
            createElement: () => ({replaceChildren(...children) { this.children = children; }}),
        },
        FormData: class {
            values = new Map([['csrf_token', 'test-csrf'], ['source', 'studio'], ['license', 'owned']]);
            set(key, value) { this.values.set(key, value); }
        },
        fetch: async (target, options) => {
            assert.equal(inFlight, false);
            inFlight = true;
            assert.equal(target, form.action);
            assert.equal(options.method, 'POST');
            assert.equal(options.body.values.get('csrf_token'), 'test-csrf');
            assert.equal(options.body.values.get('source'), 'studio');
            assert.equal(options.body.values.get('license'), 'owned');
            const name = options.body.values.get('file').name;
            calls.push(name);
            const ok = name !== 'A2.15.zip';
            return {
                ok,
                status: ok ? 200 : 400,
                json: async () => {
                    inFlight = false;
                    return ok ? {module: name.slice(0, -4), url: '/admin/course-v2/modules/1', uploaded: 12, missing: 0}
                        : {module: 'A2.15', error: 'Необъявленный файл'};
                },
            };
        },
    });
    let prevented = false;
    await handler({preventDefault: () => { prevented = true; }});
    assert.equal(prevented, true);
    assert.deepEqual(calls, files.map(file => file.name));
    assert.equal(results.rows.length, 3);
    assert.match(results.rows[1].textContent, /Необъявленный файл/);
    assert.match(results.rows[2].children[1], /загружено файлов: 12, не хватает 0/);
    assert.equal(submit.disabled, false);
});
