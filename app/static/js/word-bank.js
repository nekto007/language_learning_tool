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
    let additionOrder = [...values];
    let reordering = false, picked = null;
    root.classList.add('word-bank');

    const instruction = element('p', (window.I18N?.word_bank_press_the_words_in_the_right || "Нажимайте на слова в правильном порядке."), 'word-bank__hint');
    const area = element('div', null, 'word-bank__answer');
    const heading = element('div', null, 'word-bank__heading');
    const count = element('span', null, 'word-bank__count');
    count.setAttribute('role', 'status');
    heading.append(element('strong', (window.I18N?.word_bank_your_proposal || "Ваше предложение")), count);
    const sentence = element('div', null, 'word-bank__tiles');
    sentence.setAttribute('role', 'group');
    sentence.setAttribute('aria-label', (window.I18N?.word_bank_your_proposal || "Ваше предложение"));
    const tools = element('div', null, 'word-bank__tools');
    const pool = element('div', null, 'word-bank__tiles');
    pool.setAttribute('role', 'group');
    pool.setAttribute('aria-label', (window.I18N?.word_bank_available_words || "Доступные слова"));

    const bank = new Map(options.map(({value, label}, index) => {
      const pick = button(label, 'word-bank__tile', () => {
        if (locked || values.includes(value)) return;
        additionOrder.push(value);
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
      additionOrder = additionOrder.filter(added => added !== value);
      if (picked === value) picked = null;
      update(values.filter(selected => selected !== value));
      focusTile(bank.get(value));
    }

    function focusSelected(value) {
      focusTile([...sentence.querySelectorAll('[data-selected-word]')].find(tile => tile.dataset.selectedWord === value));
    }

    function move(value, offset) {
      const index = values.indexOf(value);
      const destination = index + offset;
      if (index < 0 || destination < 0 || destination >= values.length) return;
      const next = [...values];
      [next[index], next[destination]] = [next[destination], next[index]];
      update(next);
      focusSelected(value);
    }

    const undo = button((window.I18N?.word_bank_cancelled || "Отменить"), 'word-bank__tool', () => remove(additionOrder.at(-1)));
    const clear = button((window.I18N?.word_bank_cleaning || "Очистить"), 'word-bank__tool', () => {
      additionOrder = [];
      picked = null;
      update([]);
      focusTile(bank.values().next().value);
    });
    const reorder = button((window.I18N?.word_bank_transfer_to || "Переставить"), 'word-bank__tool', () => {
      reordering = !reordering;
      picked = reordering ? values[0] : null;
      render();
      if (picked !== null) focusSelected(picked);
    });
    const earlier = button((window.I18N?.word_bank_earlier || "← Раньше"), 'word-bank__tool', () => move(picked, -1));
    const later = button((window.I18N?.word_bank_later || "Позже →"), 'word-bank__tool', () => move(picked, 1));
    tools.append(reorder, earlier, later, undo, clear);
    area.append(heading, sentence, tools);
    root.replaceChildren(instruction, area, element('strong', (window.I18N?.word_bank_available_words || "Доступные слова"), 'word-bank__pool-heading'), pool);

    function render() {
      if (values.length < 2) reordering = false;
      count.textContent = savedText ? '' : values.length + " " + (window.I18N?.placement_of || "из") + " " + options.length;
      count.hidden = !!savedText;
      const selection = values.map(value => {
        const label = labels.get(value);
        if (locked) return element('span', label, 'word-bank__tile word-bank__selected');
        const chip = button(label, 'word-bank__tile word-bank__selected', () => {
          if (!reordering) { remove(value); return; }
          picked = value;
          render();
          focusSelected(value);
        });
        chip.dataset.selectedWord = value;
        chip.setAttribute('aria-label', (reordering ? (window.I18N?.word_bank_transfer_to_2 || "Переставить «") : (window.I18N?.word_bank_remove || "Убрать «")) + label + '»');
        if (reordering) chip.setAttribute('aria-pressed', String(picked === value));
        chip.addEventListener('keydown', event => {
          if (!event.altKey || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
          event.preventDefault();
          move(value, event.key === 'ArrowLeft' ? -1 : 1);
        });
        const icon = element('span', reordering ? '↔' : '×');
        icon.setAttribute('aria-hidden', 'true');
        chip.append(icon);
        return chip;
      });
      if (savedText) selection.push(element('span', savedText, 'word-bank__saved'));
      if (!selection.length) selection.push(element('p', (window.I18N?.word_bank_the_chosen_words_will_appear_here || "Выбранные слова появятся здесь."), 'word-bank__hint'));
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
      reorder.disabled = values.length < 2;
      reorder.setAttribute('aria-pressed', String(reordering));
      const position = values.indexOf(picked);
      earlier.hidden = later.hidden = !reordering;
      earlier.disabled = position <= 0;
      later.disabled = position < 0 || position >= values.length - 1;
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
        additionOrder = [];
        reordering = false;
        picked = null;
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
