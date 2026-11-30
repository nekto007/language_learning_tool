(() => {
  'use strict';

  const root = document.getElementById('collocation-pairs');
  if (!root) return;
  const find = selector => root.querySelector(selector);
  const exercise = find('#cp-exercise');
  const body = find('.cp-body');
  const board = find('[data-cp-board]');
  const status = find('[data-cp-status]');
  const help = find('[data-cp-help]');
  const retry = find('[data-cp-retry]');
  const clear = find('[data-cp-clear]');
  const check = find('[data-cp-check]');
  const result = find('#confirmed-lesson-result');
  const restart = find('[data-cp-restart]');
  const draftKey = 'llt:collocation-v1:' + root.dataset.account + ':' + root.dataset.open;
  let round, advance, restartFrom, active, selection = {}, busy = false, currentAudio;
  const audioByItem = new Map();

  async function post(endpoint, payload) {
    const response = await fetch(endpoint, {
      method: 'POST', credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '',
      },
      body: JSON.stringify(payload),
    });
    const value = await response.json();
    if (!response.ok || !value.success) {
      throw Object.assign(new Error(value.error || 'request_failed'), {status: response.status});
    }
    return value.round;
  }

  function clearDraft() {
    selection = {};
    active = null;
    try { localStorage.removeItem(draftKey); } catch (_) { /* Storage may be disabled. */ }
  }

  function saveDraft() {
    try {
      localStorage.setItem(draftKey, JSON.stringify({
        id: round.id, step: round.step, selection, active,
      }));
    } catch (_) { /* The confirmed server step stays resumable. */ }
  }

  function restoreDraft() {
    selection = {};
    active = null;
    try {
      const saved = JSON.parse(localStorage.getItem(draftKey));
      if (!saved || saved.id !== round.id || saved.step !== round.step) return;
      const pending = new Set(round.left.filter(tile => !round.locked[tile.id]).map(tile => tile.id));
      const options = new Set(round.right.map(tile => tile.id));
      const used = new Set(Object.values(round.locked));
      for (const [source, target] of Object.entries(saved.selection || {})) {
        if (pending.has(source) && options.has(target) && !used.has(target)) {
          selection[source] = target;
          used.add(target);
        }
      }
      if (pending.has(saved.active) && !selection[saved.active]) active = saved.active;
    } catch (_) { /* Ignore an invalid or inaccessible draft. */ }
  }

  function text(tag, value, className) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = value;
    return node;
  }

  function tile(item, lane, state, note, unavailable = false) {
    const button = text('button', '', 'cp-tile');
    button.type = 'button';
    button.dataset[lane] = item.id;
    button.dataset.state = state;
    button.setAttribute('aria-pressed', String(lane === 'en' && active === item.id));
    button.setAttribute('aria-disabled', String(unavailable));
    const label = text('span', item.label, 'cp-label');
    label.lang = lane === 'en' ? 'en' : 'ru';
    button.append(label);
    if (note) button.append(text('span', note, 'cp-meta'));
    return button;
  }

  function addAudio(container, item) {
    if (!item.audio) return;
    const key = item.id + ':' + item.audio;
    if (audioByItem.has(key)) {
      container.append(audioByItem.get(key));
      return;
    }
    const button = text('button', '', 'cp-audio');
    button.type = 'button';
    button.hidden = true;
    button.setAttribute('aria-label', 'Прослушать: ' + item.label);
    const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    icon.setAttribute('viewBox', '0 0 24 24');
    icon.setAttribute('fill', 'none');
    icon.setAttribute('stroke', 'currentColor');
    icon.setAttribute('aria-hidden', 'true');
    const waves = document.createElementNS(icon.namespaceURI, 'path');
    waves.setAttribute('d', 'M3 9v6h4l5 4V5L7 9H3Zm13 0a4 4 0 0 1 0 6m2-8a7 7 0 0 1 0 10');
    icon.append(waves);
    button.append(icon);
    const audio = new Audio();
    audio.preload = 'metadata';
    audio.addEventListener('loadedmetadata', () => { button.hidden = false; }, {once: true});
    audio.addEventListener('error', () => { button.hidden = true; });
    button.addEventListener('click', () => {
      if (currentAudio && currentAudio !== audio) currentAudio.pause();
      currentAudio = audio;
      audio.currentTime = 0;
      audio.play().catch(() => { if (audio.error) button.hidden = true; });
    });
    audioByItem.set(key, button);
    container.append(button);
    audio.src = item.audio;
  }

  function pairRows() {
    const used = new Set([...Object.values(round.locked), ...Object.values(selection)]);
    const rows = round.left.map(item => {
      const locked = round.locked[item.id];
      const draft = selection[item.id];
      const rejected = round.verdicts[item.id];
      const miss = !locked && !draft && rejected?.correct === false ? rejected.right : null;
      const target = locked || draft || (miss && !used.has(miss) ? miss : null);
      return {item, locked, draft, miss, target};
    });
    const assigned = new Set(rows.map(row => row.target).filter(Boolean));
    const free = round.right.filter(item => !assigned.has(item.id));
    const byId = new Map(round.right.map(item => [item.id, item]));
    return rows.map(row => ({
      ...row, option: row.target ? byId.get(row.target) : free.shift(),
    }));
  }

  function render(focus) {
    body.hidden = false;
    const progress = find('[data-cp-group]');
    progress.textContent = 'Группа ' + round.group + ' из ' + round.groups;
    find('[data-cp-progress]').textContent = 'Верных пар: ' + round.solved + ' из ' + round.total;
    const percent = 100 * round.solved / round.total;
    find('#cp-progress-fill').style.width = percent + '%';
    find('#cp-progress-track').setAttribute('aria-valuenow', Math.round(percent));
    root.classList.toggle('cp-long', [...round.left, ...round.right].some(item => item.label.length >= 36));
    root.classList.toggle('cp-selecting', Boolean(active));
    const correct = new Set(Object.values(round.locked));
    const rows = pairRows().map(({item, locked, draft, miss, target, option}) => {
      const state = locked ? 'correct' : draft ? 'selected' : miss ? 'incorrect' : '';
      const note = locked ? 'Верно' : draft ? 'Сопоставлено' : miss ? 'Неверно' : '';
      const row = text('div', '', 'cp-row');
      row.toggleAttribute('data-linked', Boolean(target));
      const phrase = text('div', '', 'cp-pair');
      phrase.classList.toggle('cp-pair--active', active === item.id);
      phrase.append(tile(item, 'en', state, note, Boolean(locked) || Boolean(advance)));
      addAudio(phrase, item);
      row.append(phrase);
      if (option) {
        row.append(tile(option, 'ru', target ? state : '', target ? note : '',
          !active || Boolean(locked || draft || advance)));
      }
      return row;
    });
    board.replaceChildren(...rows);
    help.textContent = advance ? 'Все пары в этой группе верны.'
      : active ? 'Выберите перевод для выделенной фразы.'
      : Object.values(round.verdicts).some(item => !item.correct) ? 'Исправьте ошибочные пары.'
      : '';
    find('[data-cp-group-count]').textContent = 'Сопоставлено: ' +
      (correct.size + Object.keys(selection).length) + ' из ' + round.left.length;
    check.textContent = advance ? 'К следующей группе' : 'Проверить пары';
    clear.disabled = Boolean(advance) || (!active && Object.keys(selection).length === 0);
    check.disabled = busy || (!advance &&
      Object.keys(selection).length !== round.left.length - correct.size);
    if (focus) find(focus)?.focus({preventScroll: true});
  }

  function reveal(value) {
    clearDraft();
    currentAudio?.pause();
    const receipt = value.result;
    restartFrom = value.restart_from;
    receipt.stats = Number.isFinite(receipt.score) ? {
      score: receipt.score, correct: receipt.first_correct, reviewed: receipt.total,
    } : null;
    result.querySelectorAll('[data-cp-first]').forEach(node => { node.hidden = receipt.legacy === true; });
    find('[data-cp-result-intro]').textContent = receipt.total
      ? 'Все фразы сопоставлены с переводами: ' + receipt.total + ' из ' + receipt.total + '.'
      : '';
    find('[data-cp-corrected]').hidden = !(receipt.first_correct < receipt.total);
    const distribution = find('[data-cp-distribution]');
    distribution.hidden = !receipt.attempts || receipt.first_correct === receipt.total;
    if (receipt.attempts) [...distribution.querySelectorAll('dd')].forEach((node, index) => {
      node.parentElement.hidden = receipt.attempts[index] === 0;
      const meter = node.querySelector('progress');
      meter.max = receipt.total;
      meter.value = receipt.attempts[index];
      node.querySelector('[data-cp-attempt-count]').textContent = receipt.attempts[index];
    });
    restart.disabled = false;
    find('[data-cp-result-status]').textContent = '';
    window.LessonCompletion.showReceipt(result, receipt, exercise);
  }

  function accept(value, fromCheck = false) {
    if (value.result) return reveal(value);
    result.hidden = true;
    exercise.hidden = false;
    if (fromCheck && value.checked_group?.group === round.group) {
      const verdicts = value.checked_group.verdicts;
      const solved = Object.fromEntries(Object.entries(verdicts).map(([source, item]) => [source, item.right]));
      round = {...round, locked: {...round.locked, ...solved}, solved: value.solved, verdicts};
      advance = value;
      clearDraft();
      render('[data-cp-check]');
      return;
    }
    if (!round || value.id !== round.id || value.group !== round.group) {
      currentAudio?.pause();
      audioByItem.clear();
    }
    round = value;
    advance = null;
    if (fromCheck) clearDraft();
    else restoreDraft();
    render(fromCheck ? '[data-cp-group]' : null);
  }

  function errorText(error) {
    if (error.status === 409) return 'Состояние урока изменилось. Откройте актуальный шаг.';
    if (error.status === 403 && error.message === 'lesson_locked') {
      return root.dataset.open.includes('mode=plan') ? 'Сначала завершите предыдущий шаг плана.' : 'Этот урок пока закрыт.';
    }
    if (error.status === 403 && error.message === 'plan_paused') return 'План дня на паузе.';
    return 'Не удалось получить подтверждение. Попробуйте ещё раз.';
  }

  async function open(payload = {}) {
    busy = true;
    retry.hidden = true;
    status.textContent = 'Открываем занятие…';
    exercise.setAttribute('aria-busy', 'true');
    try {
      const value = await post(root.dataset.open, payload);
      busy = false;
      status.textContent = '';
      accept(value);
    } catch (error) {
      busy = false;
      status.textContent = errorText(error);
      retry.hidden = [401, 403, 404].includes(error.status);
    } finally {
      exercise.setAttribute('aria-busy', 'false');
    }
  }

  board.addEventListener('click', event => {
    const button = event.target.closest('[data-en]');
    if (!button || busy || button.getAttribute('aria-disabled') === 'true') return;
    const id = button.dataset.en;
    if (selection[id]) {
      delete selection[id];
      active = null;
    } else {
      active = active === id ? null : id;
    }
    saveDraft();
    render(active && event.detail === 0 ? '[data-ru][aria-disabled="false"]' : '[data-en="' + id + '"]');
  });

  board.addEventListener('click', event => {
    const button = event.target.closest('[data-ru]');
    if (!active || !button || busy || button.getAttribute('aria-disabled') === 'true') return;
    selection[active] = button.dataset.ru;
    active = null;
    saveDraft();
    const next = round.left.find(item => !round.locked[item.id] && !selection[item.id]);
    render(next ? '[data-en="' + next.id + '"]' : '[data-cp-check]');
  });

  clear.addEventListener('click', () => { if (!busy) { clearDraft(); render('[data-cp-clear]'); } });
  retry.addEventListener('click', () => { if (!busy) open(); });
  check.addEventListener('click', async () => {
    if (busy || check.disabled) return;
    if (advance) {
      accept(advance);
      find('[data-cp-group]').focus({preventScroll: true});
      return;
    }
    busy = true;
    status.textContent = 'Проверяем пары…';
    exercise.setAttribute('aria-busy', 'true');
    check.disabled = true;
    clear.disabled = true;
    try {
      const view = await post(root.dataset.check, {id: round.id, step: round.step, matches: selection});
      busy = false;
      status.textContent = '';
      accept(view, true);
    } catch (error) {
      busy = false;
      status.textContent = errorText(error);
      render('[data-cp-check]');
      if (error.status === 409) { retry.hidden = false; check.disabled = true; }
    } finally {
      exercise.setAttribute('aria-busy', 'false');
    }
  });

  restart.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    restart.disabled = true;
    try {
      const view = await post(root.dataset.open, {restart_from: restartFrom});
      busy = false;
      accept(view);
      find('[data-cp-group]').focus({preventScroll: true});
    } catch (error) {
      busy = false;
      restart.disabled = false;
      find('[data-cp-result-status]').textContent = errorText(error);
    }
  });

  open();
})();
