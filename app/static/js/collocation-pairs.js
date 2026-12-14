(() => {
  'use strict';

  const root = document.getElementById('collocation-pairs');
  if (!root) return;
  const find = selector => root.querySelector(selector);
  const preview = find('#collocation-preview-groups');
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

  const paintPairs = window.LLTMatchingPairs.create(board, {
    surface: root, mode: 'practice', canInteract: () => !busy,
    decorateLeft: addAudio, completeFocus: preview ? '[data-cp-preview-next]' : '[data-cp-check]',
    languages: {en: 'en', ru: 'ru'},
    onChange: (matches, selected, focus) => {
      selection = matches;
      active = selected;
      if (preview) {
        renderPreview(focus);
        return;
      }
      saveDraft();
      render(focus);
    },
  });

  const previewGroups = preview ? JSON.parse(preview.textContent) : null;
  let previewIndex = 0;
  function renderPreview(focus) {
    find('[data-cp-group]').textContent = 'Группа ' + (previewIndex + 1) + ' из ' + previewGroups.length;
    find('[data-cp-preview-previous]').disabled = previewIndex === 0;
    find('[data-cp-preview-next]').disabled = previewIndex === previewGroups.length - 1;
    paintPairs({...previewGroups[previewIndex], locked: {}, verdicts: {}, selection, active});
    if (focus) find(focus)?.focus({preventScroll: true});
  }

  if (preview) {
    function movePreview(offset) {
      previewIndex += offset;
      selection = {};
      active = null;
      currentAudio?.pause();
      audioByItem.clear();
      renderPreview('[data-cp-group]');
    }
    find('[data-cp-preview-previous]').addEventListener('click', () => movePreview(-1));
    find('[data-cp-preview-next]').addEventListener('click', () => movePreview(1));
    status.hidden = true;
    retry.hidden = true;
    body.hidden = false;
    exercise.setAttribute('aria-busy', 'false');
    renderPreview();
    return;
  }

  function render(focus) {
    body.hidden = false;
    const progress = find('[data-cp-group]');
    progress.textContent = 'Группа ' + round.group + ' из ' + round.groups;
    find('[data-cp-progress]').textContent = 'Верных пар: ' + round.solved + ' из ' + round.total;
    const percent = 100 * round.solved / round.total;
    find('#cp-progress-fill').style.width = percent + '%';
    find('#cp-progress-track').setAttribute('aria-valuenow', Math.round(percent));
    const correct = new Set(Object.values(round.locked));
    paintPairs({...round, selection, active, readOnly: Boolean(advance)});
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
