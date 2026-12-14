const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const [previewScript, learnerScript] = JSON.parse(fs.readFileSync(0, 'utf8'));
const records = new Map();
const storageCalls = [];
const sessionStorage = {
  getItem(key) {
    storageCalls.push('read');
    return records.get(key) ?? null;
  },
  setItem(key, value) {
    storageCalls.push('write');
    records.set(key, value);
  },
  removeItem(key) {
    storageCalls.push('remove');
    records.delete(key);
  },
};

function element() {
  const part = {
    value: '',
    classList: {toggle() {}},
    events: {},
    addEventListener(event, callback) { this.events[event] = callback; },
    querySelector() { return part; },
    replaceChildren() {},
  };
  return part;
}

function openEditor(script) {
  const elements = new Map();
  const events = {};
  const document = {
    documentElement: {lang: 'ru'},
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener(event, callback) { events[event] = callback; },
    createElement: element,
  };
  const context = vm.createContext({
    document, sessionStorage, window: {},
    CSS: {supports: () => true}, location: {search: ''}, URLSearchParams,
  });
  vm.runInContext(script, context);

  return {
    key: vm.runInContext('WRITING_DRAFT_KEY', context),
    revision: vm.runInContext('WRITING_DRAFT_REVISION', context),
    get pending() { return vm.runInContext('writingPending', context); },
    input: document.getElementById('writing-response'),
    submit: document.getElementById('submit-btn'),
    load: events.DOMContentLoaded,
  };
}

const preview = openEditor(previewScript);
const learner = openEditor(learnerScript);
assert.equal(preview.key, learner.key);
assert.equal(preview.revision, learner.revision);
const draft = JSON.stringify({
  revision: learner.revision,
  text: 'My saved work for the lesson.',
  pending: {body: {writing_submission_id: 'saved-submission'}},
});
records.set(learner.key, draft);
preview.load();
assert.equal(preview.input.value, '');
assert.equal(preview.pending, null);
preview.input.value = 'This preview text stays on screen.';
preview.input.events.input();
assert.equal(preview.submit.disabled, true);
assert.deepEqual(storageCalls, []);
assert.equal(records.get(learner.key), draft);

learner.load();
assert.equal(learner.input.value, 'My saved work for the lesson.');
assert.equal(learner.pending.body.writing_submission_id, 'saved-submission');
learner.input.value = 'Here is my updated lesson draft.';
learner.input.events.input();
assert.equal(JSON.parse(records.get(learner.key)).text, learner.input.value);
