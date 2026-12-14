const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const scripts = JSON.parse(fs.readFileSync(0, 'utf8'));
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

function element(dataset = {}) {
  const handlers = {};
  return {
    dataset, handlers, hidden: true, style: {}, parentElement: {setAttribute() {}},
    addEventListener(event, callback) { handlers[event] = callback; },
    querySelector() { return null; },
    setAttribute() {},
    focus() {},
    getBoundingClientRect: () => ({top: 0}),
  };
}

function openDeck(script) {
  const ids = new Map();
  const events = {};
  const cards = ['hello', 'bye'].map((term, index) => {
    const card = element({term, index: String(index)});
    const rating = element({familiarity: 'known'});
    const answer = element();
    const reveal = element();
    const word = {...element(), textContent: term};
    answer.querySelector = () => element();
    card.querySelector = selector => ({
      '.vocab-answer': answer, '.vocab-reveal': reveal, '.word-english': word,
      '.vocab-reveal:not([hidden]), .vocab-answer:not([hidden]) .vocab-return':
        answer.hidden ? reveal : answer.querySelector('.vocab-return'),
    })[selector] ?? null;
    card.querySelectorAll = selector => selector === '[data-familiarity]' ? [rating] : [];
    return card;
  });
  const document = {
    querySelectorAll: selector => selector === '.vocabulary-card' ? cards : [],
    getElementById(id) {
      if (!ids.has(id)) ids.set(id, element());
      return ids.get(id);
    },
    addEventListener(event, callback) { events[event] = callback; },
  };
  const writes = [];
  const windowEvents = {};
  const context = vm.createContext({
    document, sessionStorage,
    window: {
      addEventListener(event, callback) { windowEvents[event] = callback; },
      matchMedia: () => ({matches: true}),
      LessonSave: {
        snapshot() { writes.push('snapshot'); return Promise.resolve(); },
        request() { writes.push('submit'); return Promise.resolve({ok: false}); },
      },
    },
    Audio: class { pause() {} },
    setTimeout: () => 1,
    clearTimeout() {},
  });
  vm.runInContext(script, context);

  return {
    key: vm.runInContext('draftKey', context),
    terms: vm.runInContext('deckTerms', context),
    snapshot: () => JSON.parse(vm.runInContext('JSON.stringify(snapshotPayload().data)', context)),
    load: events.DOMContentLoaded,
    flip: () => vm.runInContext('flipCurrentCard()', context),
    rate: index => cards[index].querySelectorAll('[data-familiarity]')[0].handlers.click(),
    leave: windowEvents.pagehide,
    finish: () => vm.runInContext('completeLesson()', context),
    writes,
  };
}

const [preview, retryPreview, learner] = scripts.map(openDeck);
const draft = JSON.stringify({
  deckTerms: learner.terms,
  data: {card_index: 1, presented: [0, 1], flipped: [1], vocabulary_choices: {bye: 'new'}},
});
records.set(learner.key, draft);
(async () => {
  for (const deck of [preview, retryPreview]) {
    assert.equal(deck.key, learner.key);
    deck.load();
    assert.equal(deck.snapshot().card_index, 0);
    assert.deepEqual(deck.snapshot().vocabulary_choices, {});
    deck.flip();
    deck.rate(0);
    deck.leave();
    await deck.finish();
    assert.deepEqual(deck.writes, []);
    assert.deepEqual(storageCalls, []);
    assert.equal(records.get(learner.key), draft);
  }

  learner.load();
  assert.equal(learner.snapshot().card_index, 1);
  assert.deepEqual(learner.snapshot().vocabulary_choices, {bye: 'new'});
  learner.rate(1);
  learner.leave();
  assert.equal(JSON.parse(records.get(learner.key)).data.vocabulary_choices.bye, 'known');
  assert.deepEqual(learner.writes, ['snapshot']);
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
