(() => {
  'use strict';

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function button(text, className, action) {
    const control = element('button', text, className);
    control.type = 'button';
    control.addEventListener('click', action);
    return control;
  }

  function revealAction(action) {
    if (!action || action.disabled || window.innerWidth > 768) return;
    action.scrollIntoView({block: 'end', behavior: 'instant'});
  }

  function focusTile(tile) {
    if (!tile) return;
    tile.focus({preventScroll: true});
    const bounds = tile.getBoundingClientRect();
    if (bounds.top < 0 || bounds.bottom > window.innerHeight) {
      tile.scrollIntoView({block: 'nearest', behavior: 'instant'});
    }
  }

  function mount(root, {options, initial = [], terminal = '', locked = false, onChange, action}) {
    const labels = new Map(options.map(({value, label}) => [value, label]));
    let values = [...new Set(initial.filter(value => labels.has(value)))];
    let savedText = '';
    root.classList.add('word-bank');

    const instruction = element('p', 'Нажимайте на слова в правильном порядке.', 'word-bank__hint');
    const area = element('div', null, 'word-bank__answer');
    const heading = element('div', null, 'word-bank__heading');
    const count = element('span', null, 'word-bank__count');
    count.setAttribute('role', 'status');
    heading.append(element('strong', 'Ваше предложение'), count);
    const sentence = element('div', null, 'word-bank__tiles');
    sentence.setAttribute('role', 'group');
    sentence.setAttribute('aria-label', 'Ваше предложение');
    const tools = element('div', null, 'word-bank__tools');
    const pool = element('div', null, 'word-bank__tiles');
    pool.setAttribute('role', 'group');
    pool.setAttribute('aria-label', 'Доступные слова');

    const bank = new Map(options.map(({value, label}, index) => {
      const pick = button(label, 'word-bank__tile', () => {
        if (locked || values.includes(value)) return;
        update([...values, value]);
        const buttons = [...bank.values()];
        const nextTile = buttons.slice(index + 1).find(tile => !tile.disabled)
          || buttons.find(tile => !tile.disabled);
        if (nextTile) focusTile(nextTile);
        else {
          const next = action?.();
          next?.focus({preventScroll: true});
          revealAction(next);
        }
      });
      pick.lang = 'en';
      pick.dataset.wordValue = value;
      return [value, pick];
    }));
    pool.append(...bank.values());

    function remove(value) {
      update(values.filter(selected => selected !== value));
      focusTile(bank.get(value));
    }

    const undo = button('Отменить', 'word-bank__tool', () => remove(values.at(-1)));
    const clear = button('Очистить', 'word-bank__tool', () => {
      update([]);
      focusTile(bank.values().next().value);
    });
    tools.append(undo, clear);
    area.append(heading, sentence, tools);
    root.replaceChildren(instruction, area, element('strong', 'Доступные слова', 'word-bank__pool-heading'), pool);

    function render() {
      count.textContent = savedText ? '' : values.length + ' из ' + options.length;
      count.hidden = !!savedText;
      const selection = values.map(value => {
        const label = labels.get(value);
        if (locked) return element('span', label, 'word-bank__tile word-bank__selected');
        const chip = button(label, 'word-bank__tile word-bank__selected', () => remove(value));
        chip.setAttribute('aria-label', 'Убрать «' + label + '»');
        const icon = element('span', '×');
        icon.setAttribute('aria-hidden', 'true');
        chip.append(icon);
        return chip;
      });
      if (savedText) selection.push(element('span', savedText, 'word-bank__saved'));
      if (!selection.length) selection.push(element('p', 'Выбранные слова появятся здесь.', 'word-bank__hint'));
      if (terminal && values.length && values.length === options.length) {
        const ending = element('span', null, 'word-bank__ending');
        ending.append(selection.pop(), element('span', terminal, 'word-bank__terminal'));
        selection.push(ending);
      }
      sentence.replaceChildren(...selection);
      for (const [value, tile] of bank) tile.disabled = locked || values.includes(value);
      instruction.hidden = locked;
      tools.hidden = locked;
      undo.disabled = clear.disabled = !values.length;
    }

    function update(next) {
      values = next;
      render();
      onChange?.(values);
    }

    render();
    root.hidden = false;
    return {
      get words() { return values.map(value => labels.get(value)); },
      get terminal() { return values.length === options.length ? terminal : ''; },
      lock(answer) {
        locked = true;
        savedText = values.length ? '' : answer || '';
        render();
      },
      reset() {
        locked = false;
        savedText = '';
        update([]);
      },
    };
  }

  const legacyBanks = new WeakMap();

  function restoreWords(options, answer, terminal) {
    let remaining = answer.trim();
    if (terminal && remaining.endsWith(terminal)) remaining = remaining.slice(0, -terminal.length).trimEnd();
    const available = [...options].sort((a, b) => b.label.length - a.label.length);
    const restored = [];
    while (remaining) {
      const index = available.findIndex(({label}) => remaining === label || remaining.startsWith(label + ' '));
      if (index < 0) return [];
      const [word] = available.splice(index, 1);
      restored.push(word.value);
      remaining = remaining.slice(word.label.length).trimStart();
    }
    return restored;
  }

  function legacy(root) {
    if (!root || legacyBanks.has(root)) return root && legacyBanks.get(root);
    const buttons = [...root.querySelectorAll('.word-button')];
    const options = buttons.map((tile, index) => ({
      value: String(index),
      label: tile.dataset.word,
    }));
    if (root.hasAttribute('data-word-bank-shuffle')) {
      for (let i = options.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [options[i], options[j]] = [options[j], options[i]];
      }
      if (options.every(({label}, index) => label === buttons[index].dataset.word)) {
        const different = options.findIndex(({label}) => label !== options[0]?.label);
        if (different > 0) [options[0], options[different]] = [options[different], options[0]];
      }
    }
    const terminal = root.querySelector('[data-order-terminal]')?.dataset.orderTerminal;
    const input = document.getElementById(root.dataset.wordBankInput);
    const locked = root.hasAttribute('data-word-bank-locked');
    const action = () => input ? document.getElementById('check-btn') : root.nextElementSibling;
    const initial = input ? restoreWords(options, input.value, terminal) : [];
    const bank = mount(root, {options, initial, terminal, action, locked,
      onChange: () => { if (input) input.value = bank.words.join(' ') + bank.terminal; },
    });
    if (locked) bank.lock(input?.value);
    legacyBanks.set(root, bank);
    return bank;
  }

  window.LLTWordBank = {mount, legacy, revealAction};
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-word-bank-legacy]').forEach(legacy);
  });
})();
