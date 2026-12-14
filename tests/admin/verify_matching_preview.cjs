const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function element() {
  return {
    style: {}, dataset: {}, children: [], events: {},
    addEventListener(event, callback) { this.events[event] = callback; },
    appendChild(child) { this.children.push(child); },
    setAttribute() {},
  };
}

const elements = new Map();
const document = {
  createElement: element,
  querySelectorAll: () => [],
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
};
const requests = [];
const alerts = [];
const context = vm.createContext({
  document, console,
  alert(message) { alerts.push(message); },
  confirm: () => true,
  fetch: async url => { requests.push(url); throw new Error('Blocked by preview CSP'); },
  window: {LessonSave: {request: async url => { requests.push(url); throw new Error('Unexpected save'); }}},
  setInterval: () => 1,
  clearInterval() {},
});
vm.runInContext(fs.readFileSync(0, 'utf8'), context);

(async () => {
  await elements.get('start-game-btn').events.click();
  assert.equal(elements.get('game-container').style.display, 'block');
  const cards = elements.get('cards-grid').children;
  assert.equal(cards.length, 4);
  for (const word of ['cat', 'кот', 'dog', 'собака']) {
    assert.ok(cards.some(card => card.innerHTML.includes(`>${word}<`)), `Missing card ${word}`);
  }
  vm.runInContext('gameState.matchedPairs = gameState.totalPairs; completeGame()', context);
  assert.equal(elements.get('game-setup').style.display, '');
  assert.deepEqual(requests, []);
  assert.deepEqual(alerts, []);
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
