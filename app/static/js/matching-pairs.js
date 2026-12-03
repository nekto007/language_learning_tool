/* Pair tiles shared by practice and assessment. No answer checking lives here. */
(() => {
  'use strict';

  function element(tag, value = '', className = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = value;
    return node;
  }

  function selectionFor(left, right, value) {
    const available = new Set(right.map(item => item.id));
    const selection = {};
    for (const item of left) {
      const match = value?.[item.id];
      if (available.delete(match)) selection[item.id] = match;
    }
    return selection;
  }

  function practiceRows({left, right, locked, verdicts, selection}) {
    const used = new Set([...Object.values(locked), ...Object.values(selection)]);
    const rows = left.map(item => {
      const fixed = locked[item.id];
      const draft = selection[item.id];
      const rejected = verdicts[item.id];
      const miss = !fixed && !draft && rejected?.correct === false ? rejected.right : null;
      const target = fixed || draft || (miss && !used.has(miss) ? miss : null);
      return {item, fixed, draft, miss, target};
    });
    const assigned = new Set(rows.map(row => row.target).filter(Boolean));
    const free = right.filter(item => !assigned.has(item.id));
    const byId = new Map(right.map(item => [item.id, item]));
    return rows.map(({item, fixed, draft, miss, target}) => {
      const state = fixed ? 'correct' : draft ? 'selected' : miss ? 'incorrect' : '';
      const note = fixed ? 'Верно' : draft ? 'Сопоставлено' : miss ? 'Неверно' : '';
      return {item, state, note, linked: Boolean(target), leftUnavailable: Boolean(fixed),
        option: target ? byId.get(target) : free.shift(), rightState: target ? state : '',
        rightNote: target ? note : '', rightUnavailable: Boolean(fixed || draft)};
    });
  }

  function create(board, {surface, mode, canInteract, onChange, decorateLeft, completeFocus, languages, labels}) {
    const assessment = mode === 'assessment';
    let view;
    const leftSelector = id => '[data-en="' + CSS.escape(id) + '"]';

    function tile(item, lane, state, note, unavailable, number) {
      const button = element('button', '', 'cp-tile');
      button.type = 'button';
      button.dataset[lane] = item.id;
      button.dataset.state = state;
      button.setAttribute('aria-pressed', String(lane === 'en' && view.active === item.id));
      button.setAttribute('aria-disabled', String(unavailable));
      const label = element('span', item.label, 'cp-label');
      if (languages?.[lane]) label.lang = languages[lane];
      button.append(label);
      if (note) button.append(element('span', note, 'cp-meta'));
      if (number) {
        const badge = element('span', String(number), 'cp-pair-number');
        badge.setAttribute('aria-label', 'Пара ' + number);
        button.append(badge);
      }
      return button;
    }

    board.addEventListener('click', event => {
      const button = event.target.closest('[data-en], [data-ru]');
      if (!button || !canInteract() || button.getAttribute('aria-disabled') === 'true') return;
      const selection = {...view.selection};
      const {active, left, locked} = view;
      if (button.dataset.en) {
        const id = button.dataset.en;
        const linked = Boolean(selection[id]);
        if (linked) delete selection[id];
        const next = active === id || (linked && !assessment) ? null : id;
        const focus = next && event.detail === 0 ? '[data-ru][aria-disabled="false"]' : leftSelector(id);
        onChange(selection, next, focus);
      } else if (active) {
        selection[active] = button.dataset.ru;
        const next = left.find(item => !locked[item.id] && !selection[item.id]);
        onChange(selection, null, next ? leftSelector(next.id) : completeFocus);
      }
    });

    return next => {
      view = next;
      surface.classList.toggle('cp-selecting', Boolean(view.active));
      surface.classList.toggle('cp-long', !assessment && [...view.left, ...view.right].some(item => item.label.length >= 36));
      if (assessment) {
        const numbers = new Map(view.left.map((item, index) => [view.selection[item.id], index + 1]));
        const columns = [['en', view.left], ['ru', view.right]].map(([lane, items]) => {
          const column = element('div', '', 'cp-assessment-lane');
          column.setAttribute('role', 'group');
          column.setAttribute('aria-label', labels[lane]);
          column.append(element('p', labels[lane], 'cp-assessment-label'));
          for (const [index, item] of items.entries()) {
            const number = lane === 'en'
              ? (view.selection[item.id] ? index + 1 : null) : numbers.get(item.id);
            const unavailable = lane === 'ru' && (!view.active || number);
            column.append(tile(item, lane, number ? 'selected' : '', '', Boolean(unavailable || view.readOnly), number));
          }
          return column;
        });
        board.replaceChildren(...columns);
        return;
      }
      board.replaceChildren(...practiceRows(view).map(data => {
        const row = element('div', '', 'cp-row');
        row.toggleAttribute('data-linked', data.linked);
        const phrase = element('div', '', 'cp-pair');
        phrase.classList.toggle('cp-pair--active', view.active === data.item.id);
        phrase.append(tile(data.item, 'en', data.state, data.note,
          Boolean(data.leftUnavailable || view.readOnly)));
        decorateLeft?.(phrase, data.item);
        row.append(phrase);
        if (data.option) row.append(tile(data.option, 'ru', data.rightState, data.rightNote,
          !view.active || Boolean(data.rightUnavailable || view.readOnly)));
        return row;
      }));
    };
  }

  window.LLTMatchingPairs = {create, selectionFor};
})();
