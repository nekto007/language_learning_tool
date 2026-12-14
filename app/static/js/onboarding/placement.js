(function () {
  'use strict';
  var root = document.getElementById('placement-root');
  if (!root) return;
  var base = root.dataset.api, account = root.dataset.account, guest = root.dataset.guest === 'true';
  var compact = root.dataset.simple === 'true', forceStart = root.dataset.forceStart === 'true';
  var continueAfterApply = compact || root.dataset.continueAfterApply === 'true';
  var compactChoice = '', lastChoiceAt = 0, simpleQuiz = false;
  var openRetry = document.getElementById('placement-open-retry');
  var prefix = 'llt-placement-v1:' + account + ':';
  var statusNode = document.getElementById('placement-status');
  var chooser = document.getElementById('placement-chooser');
  var test = document.getElementById('placement-test');
  var result = document.getElementById('placement-result');
  var resume = document.getElementById('placement-resume');
  var retry = document.getElementById('placement-retry');
  var pause = document.getElementById('placement-pause');
  var change = document.getElementById('placement-change');
  var text = document.getElementById('placement-text');
  var audio = document.getElementById('placement-audio');
  var submit = document.getElementById('placement-answer');
  var unknown = document.getElementById('placement-unknown');
  var draftStatus = document.getElementById('placement-draft-status');
  var dialog = document.getElementById('placement-change-dialog');
  var current = null, latest = null, active = null, pending = read('pending');
  var busy = false, sequence = 0, draftTimer = null, nextMode = null, draftDurable = true;
  var skillLabels = new Map(Object.entries(window.I18N?.placement_skill_labels || {}));
  var messages = {
    bank_unavailable: (window.I18N?.placement_the_test_is_still_prepared_you || "Тест пока готовится. Можно начать обучение с выбранного вручную уровня."),
    bank_incomplete: (window.I18N?.placement_some_of_the_tasks_are_temporarily || "Часть заданий временно недоступна. Попробуй продолжить позже."),
    active_attempt: (window.I18N?.placement_you_have_already_started_the_test || "У тебя уже есть начатый тест. Продолжи его или выбери другой вариант."),
    stale_question: (window.I18N?.placement_the_task_has_already_changed_on || "Задание уже изменилось на другом устройстве. Обновим состояние."),
    answer_already_saved: (window.I18N?.placement_the_answer_is_already_saved_on || "Ответ уже сохранён на другом устройстве. Продолжим с текущего задания."),
    attempt_closed: (window.I18N?.placement_the_test_is_already_completed_on || "Попытка уже завершена на другом устройстве. Обновим состояние теста."),
    newer_result_applied: (window.I18N?.placement_the_level_has_already_been_selected || "Уже выбран уровень из более нового результата."),
    empty_answer: (window.I18N?.placement_enter_the_answer_or_click_i || "Введи ответ или нажми «Не знаю»."),
    guest_expired: (window.I18N?.placement_the_guest_attempt_time_is_the || "Срок гостевой попытки истёк. Обнови страницу, чтобы начать новый тест."),
    access_denied: (window.I18N?.placement_the_account_has_changed_open_the || "Аккаунт изменился. Открой страницу снова."),
    not_found: (window.I18N?.placement_the_test_is_not_available_for || "Попытка недоступна для этого аккаунта."),
    invalid_option: (window.I18N?.placement_choose_one_of_the_proposed_options || "Выбери один из предложенных вариантов.")
  };
  function read(key) {
    try { return JSON.parse(localStorage.getItem(prefix + key) || 'null'); } catch (_) { return null; }
  }
  function write(key, value) {
    try { localStorage.setItem(prefix + key, JSON.stringify(value)); return true; } catch (_) { return false; }
  }
  function remove(key) { try { localStorage.removeItem(prefix + key); } catch (_) {} }
  if (pending && (typeof pending.attempt !== 'string' || typeof pending.question_id !== 'string' ||
      typeof pending.answer !== 'string' || typeof pending.dont_know !== 'boolean')) pending = null;
  var pendingDurable = !!pending;
  function say(value) { statusNode.textContent = value || ''; }
  function request(path, body) {
    var headers = {'Accept': 'application/json'};
    if (guest) headers['X-LLT-Placement-Guest'] = '1'; else headers['X-LLT-Account-ID'] = account;
    var options = {headers: headers, credentials: 'same-origin', cache: 'no-store'};
    var controller = new AbortController(); options.signal = controller.signal;
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      headers['X-CSRFToken'] = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
      options.method = 'POST'; options.body = JSON.stringify(body);
    }
    var timer;
    var deadline = new Promise(function (_, reject) {
      timer = setTimeout(function () {
        var error = new Error((window.I18N?.placement_exceeding_the_waiting_time_check_the || "Превышено время ожидания. Проверь соединение и повтори запрос."));
        error.code = 'request_timeout';
        reject(error); controller.abort();
      }, 15000);
    });
    var responsePromise = Promise.resolve().then(function () { return fetch(base + path, options); }).then(function (response) {
      return response.json().then(function (data) {
        if (!response.ok || !data || data.success !== true) {
          var error = new Error(messages[data && data.error] || (window.I18N?.placement_i_could_not_keep_the_answer || "Не получилось сохранить ответ. Попробуй снова."));
          error.code = data && data.error;
          if (!response.ok) error.status = response.status;
          throw error;
        }
        return data;
      });
    });
    return Promise.race([responsePromise, deadline]).catch(function (error) {
      if (error.code || error.status) throw error;
      var failure = new Error((window.I18N?.placement_i_did_not_get_confirmation_from || "Не удалось получить подтверждение от сервера. Проверь соединение и повтори запрос."));
      failure.code = 'request_failed'; throw failure;
    }).finally(function () { clearTimeout(timer); });
  }
  function selected() {
    if (!current || !current.question) return '';
    if (current.question.input === 'text') return text.value;
    if (simpleQuiz) return compactChoice;
    var checked = document.querySelector('input[name="placement-option"]:checked');
    return checked ? checked.value : '';
  }
  function availability() {
    submit.disabled = busy || !!pending || !selected().trim(); unknown.disabled = busy || !!pending;
    text.disabled = busy || !!pending;
    document.querySelectorAll('input[name="placement-option"]').forEach(function (e) { e.disabled = busy || !!pending; });
    root.querySelectorAll('[data-placement-choice]').forEach(function (e) { e.disabled = busy || !!pending; });
    openRetry.disabled = busy;
    pause.disabled = busy || !!pending;
    change.disabled = busy || !!pending;
    root.setAttribute('aria-busy', String(busy));
  }
  function run(operation) {
    if (busy) return Promise.resolve();
    busy = true; var token = ++sequence; availability();
    document.querySelectorAll('[data-mode]').forEach(function (button) { button.disabled = true; });
    return operation().catch(function (error) {
      say((error.message || (window.I18N?.placement_no_connection_try_again || "Нет связи. Попробуй ещё раз.")) + (pending && !pendingDurable
        ? " " + (window.I18N?.placement_repeat_sending_after_the_page_is || "Отправляемый ответ хранится только в этой вкладке. Повтори отправку; после обновления страницы сверим состояние с сервером.") : ''));
      retry.hidden = !pending;
      openRetry.hidden = !!pending || !!current;
      if (error.code === 'stale_question' || error.code === 'answer_already_saved' || error.code === 'attempt_closed') {
        pending = null; remove('pending'); retry.hidden = true; return loadStatus(compact);
      }
      if (pending && error.status && error.status < 500 && error.status !== 429 && error.status !== 401 && error.status !== 403) {
        pending = null; remove('pending'); retry.hidden = true;
      }
    }).finally(function () {
      if (token !== sequence) return;
      busy = false; availability();
      document.querySelectorAll('[data-mode]').forEach(function (button) { button.disabled = !root.dataset.available || !!pending; });
    });
  }
  function stopAudio() { audio.pause(); audio.removeAttribute('src'); audio.load(); }
  function localKey(attempt, question) { return 'draft:' + attempt + ':' + question; }
  function edit() {
    availability();
    if (!current || !current.question || busy || pending) return;
    var qid = current.question.id, id = current.id, value = selected();
    var local = write(localKey(id, qid), value);
    draftDurable = false; draftStatus.textContent = (window.I18N?.placement_we_keep_the_answer || "Сохраняем ответ…");
    clearTimeout(draftTimer);
    draftTimer = setTimeout(function () { saveDraft(id, qid, value, local); }, 500);
  }
  function saveDraft(id, qid, value, local) {
    return request('/' + encodeURIComponent(id) + '/draft', {question_id: qid, answer: value}).then(function () {
      if (current && current.id === id && current.question && current.question.id === qid && selected() === value) {
        draftDurable = true; draftStatus.textContent = (window.I18N?.placement_the_answer_is_retained_can_be || "Ответ сохранён. Можно продолжить позже.");
        remove(localKey(id, qid));
      }
    }).catch(function () {
      if (current && current.id === id && current.question && current.question.id === qid) {
        draftStatus.textContent = local ? (window.I18N?.placement_no_connection_the_answer_is_saved || "Нет связи. Ответ сохранён на этом устройстве.") : (window.I18N?.placement_leave_the_page_open_and_try || "Не удалось сохранить ответ. Оставь страницу открытой и попробуй снова.");
      }
      return false;
    });
  }
  function render(attempt, focus) {
    clearTimeout(draftTimer); stopAudio(); current = attempt; chooser.hidden = true;
    test.hidden = attempt.status !== 'active'; result.hidden = attempt.status !== 'completed';
    pause.hidden = attempt.status !== 'active'; retry.hidden = !pending;
    change.hidden = attempt.status !== 'active' || (compact && attempt.scope === 'starter');
    change.textContent = compact ? (window.I18N?.placement_start_a_short_check || "Начать короткую проверку") : (window.I18N?.placement_choose_another_option || "Выбрать другой вариант");
    openRetry.hidden = true;
    simpleQuiz = compact && attempt.scope === 'starter';
    root.querySelector('.placement-header').hidden = compact && attempt.status === 'completed';
    if (attempt.status === 'completed') {
      var info = attempt.result;
      document.getElementById('placement-apply').hidden = guest;
      document.getElementById('placement-result-title').textContent = (compact ? (window.I18N?.placement_your_starting_level || "Твой стартовый уровень —") + " " : (window.I18N?.placement_we_recommend_starting_with || "Рекомендуем начать с") + " ") + info.recommended_level;
      document.getElementById('placement-result-summary').textContent = compact ? (window.I18N?.placement_we_will_take_lessons_under_your || "Подберём уроки под твой результат.") : (window.I18N?.placement_it_is_true || "Верно:") + " " + info.correct_count + " " + (window.I18N?.placement_of || "из") + " " + info.total + (window.I18N?.placement_the_choice_of_level_will_not || ". Выбор уровня не удалит пройденные уроки.");
      var list = document.getElementById('placement-domains'); list.replaceChildren();
      info.domains.forEach(function (domain) {
        var li = document.createElement('li'), strong = document.createElement('strong');
        strong.textContent = skillLabels.get(domain.id) || domain.title; li.appendChild(strong);
        li.appendChild(document.createTextNode(domain.total ? domain.correct + " " + (window.I18N?.placement_of || "из") + " " + domain.total + " " + (window.I18N?.placement_exercises || "заданий") : (window.I18N?.placement_this_option_was_not_checked || "В этом варианте не проверялось")));
        list.appendChild(li);
      });
      var topics = document.getElementById('placement-topics-list'); topics.replaceChildren();
      (info.weak_topics || []).forEach(function (topic) { var li = document.createElement('li'); li.textContent = topic; topics.appendChild(li); });
      document.getElementById('placement-topics').hidden = !info.weak_topics.length;
      var apply = document.getElementById('placement-apply');
      apply.textContent = compact || (continueAfterApply && attempt.applied) ? (window.I18N?.placement_keep_learning || "Продолжить обучение")
        : (window.I18N?.placement_choose_the_level || "Выбрать уровень") + " " + info.recommended_level + (continueAfterApply ? " " + (window.I18N?.placement_and_continue || "и продолжить") : '');
      var note = document.getElementById('placement-simple-note');
      if (note) note.textContent = attempt.scope === 'starter' ? (window.I18N?.placement_preliminary_assessment_in_vocabulary_and_grammar || "Предварительная оценка по словарю и грамматике.") : (window.I18N?.placement_pre_recommendation_for_the_choice_of || "Предварительная рекомендация для выбора первых уроков.");
      apply.disabled = attempt.applied && !continueAfterApply;
      document.getElementById('placement-apply-status').textContent = attempt.applied ?
        (info.effective_on ? (window.I18N?.placement_the_level_is_selected_the_new || "Уровень выбран. Новые планы будут учитывать его с") + " " + info.effective_on + (window.I18N?.placement_today_s_plan_remains || ". Сегодняшний план сохраняется.") : (window.I18N?.placement_the_level_is_selected_you_can || "Уровень выбран. Можно перейти к обучению.")) : '';
      if (focus) document.getElementById('placement-result-title').focus({preventScroll: compact});
      if (compact) window.scrollTo({top: 0, behavior: 'instant'});
      return;
    }
    if (attempt.status !== 'active') return;
    if (compact) {
      root.querySelector('.placement-header .placement-eyebrow').textContent = simpleQuiz ? (window.I18N?.placement_about_2_minutes_10_questions || "Около 2 минут · 10 вопросов") : (window.I18N?.placement_we_will_continue_the_inspection || "Продолжим начатую проверку");
      root.querySelector('.placement-header h1').textContent = simpleQuiz ? (window.I18N?.placement_let_s_check_your_english || "Проверим твой английский") : (window.I18N?.placement_your_test_is_preserved || "Твой тест сохранён");
      root.querySelector('.placement-header > div > p:last-child').textContent = simpleQuiz ? (window.I18N?.placement_press_the_answer_if_you_don || "Нажми на ответ. Если не знаешь — так и отвечай.") : (window.I18N?.placement_you_can_choose_a_short_check || "Продолжим с того же задания. Можно выбрать короткую проверку вместо этой.");
    }
    var question = attempt.question, total = attempt.question_count || attempt.max_questions;
    submit.hidden = simpleQuiz;
    document.getElementById('placement-counter').textContent = simpleQuiz ? (attempt.answered + 1) + " " + (window.I18N?.placement_of || "из") + " " + total : (window.I18N?.placement_the_task || "Задание") + " " + (attempt.answered + 1) + " " + (window.I18N?.placement_to || "· до") + " " + total;
    document.getElementById('placement-skill').textContent = skillLabels.get(question.skill) || question.skill_title;
    var progress = root.querySelector('.placement-progress');
    progress.setAttribute('aria-valuemax', total); progress.setAttribute('aria-valuenow', attempt.answered);
    document.getElementById('placement-progress-fill').style.width = (attempt.answered / total * 100) + '%';
    var passage = document.getElementById('placement-passage'); passage.hidden = !question.passage; passage.textContent = question.passage || '';
    document.getElementById('placement-audio-wrap').hidden = !question.audio_url;
    document.getElementById('placement-audio-retry').hidden = true;
    if (question.audio_url) audio.src = question.audio_url;
    var heading = document.getElementById('placement-question-title'); heading.textContent = question.prompt;
    var draft = read(localKey(attempt.id, question.id)); if (typeof draft !== 'string') draft = question.draft || '';
    var options = document.getElementById('placement-options-list'); options.replaceChildren();
    document.getElementById('placement-options').hidden = question.input !== 'choice';
    document.getElementById('placement-text-wrap').hidden = question.input !== 'text';
    compactChoice = draft;
    if (simpleQuiz) question.options.forEach(function (option) {
      var pick = document.createElement('button'); pick.type = 'button'; pick.className = 'placement-option';
      pick.dataset.placementChoice = 'true'; pick.textContent = option;
      pick.addEventListener('click', function () {
        if (busy || pending || Date.now() - lastChoiceAt < 300) return;
        lastChoiceAt = Date.now(); compactChoice = option; send(false);
      });
      options.appendChild(pick);
    });
    else if (question.input === 'choice') question.options.forEach(function (option, index) {
      var label = document.createElement('label'), input = document.createElement('input'), span = document.createElement('span');
      label.className = 'placement-option'; input.type = 'radio'; input.name = 'placement-option'; input.value = option;
      input.checked = draft === option; input.addEventListener('change', edit); span.textContent = option;
      label.append(input, span); options.appendChild(label);
    });
    text.value = question.input === 'text' ? draft : '';
    draftDurable = draft === (question.draft || '');
    draftStatus.textContent = pending ? (window.I18N?.placement_we_check_the_answer_sent_the || "Проверяем отправленный ответ. Повторная отправка сохранит тот же ответ.") : '';
    if (focus) { heading.focus({preventScroll: compact}); if (!compact) heading.scrollIntoView({block: 'start'}); }
    if (compact) window.scrollTo({top: 0, behavior: 'instant'});
    availability();
  }
  function sendPending() {
    if (!pending) return Promise.resolve();
    var body = pending;
    return request('/' + encodeURIComponent(body.attempt) + '/answer', {question_id: body.question_id, answer: body.answer, dont_know: body.dont_know}).then(function (data) {
      pending = null; pendingDurable = false; remove('pending'); remove(localKey(body.attempt, body.question_id));
      say(''); retry.hidden = true; draftDurable = true; render(data.attempt, true);
    });
  }
  function send(dontKnow) {
    if (!current || !current.question || pending) return;
    clearTimeout(draftTimer);
    var value = {attempt: current.id, question_id: current.question.id, answer: dontKnow ? '' : selected(), dont_know: dontKnow};
    pending = value; pendingDurable = write('pending', value);
    if (!pendingDurable) say((window.I18N?.placement_the_sent_reply_is_only_stored || "Отправляемый ответ хранится только в этой вкладке. После обновления страницы сверим состояние с сервером."));
    run(sendPending);
  }
  function start(mode) {
    var body = {mode: mode};
    if (compact) { body.scope = 'starter'; history.replaceState(null, '', location.pathname + '?simple=1'); }
    return request('/start', body).then(function (data) { active = data.attempt; say(''); render(active, true); });
  }
  function loadStatus(restore) {
    return request('/status').then(function (data) {
      root.dataset.available = data.available ? 'true' : '';
      active = data.active; latest = data.latest;
      if (restore && pending) return sendPending();
      if (restore && latest && new URLSearchParams(location.search).get('result') === '1') { render(latest, false); say(''); return; }
      if (restore && active) { render(active, false); say((window.I18N?.placement_we_will_continue_with_the_preserved || "Продолжим с сохранённого задания.")); return; }
      if (restore && latest && ((!forceStart && (guest || compact)) || new URLSearchParams(location.search).get('result') === '1')) { render(latest, false); say(''); return; }
      if (restore && compact && data.available) return start('quick');
      stopAudio(); current = null; test.hidden = true; result.hidden = true; chooser.hidden = compact; pause.hidden = true; change.hidden = true;
      resume.replaceChildren(); resume.hidden = !active;
      if (active) {
        var p = document.createElement('p'); p.textContent = (window.I18N?.placement_there_is_begun || "Есть начатый") + " " + (active.mode === 'quick' ? (window.I18N?.placement_fastly || "быстрый") : (window.I18N?.placement_detailed || "подробный")) + " " + (window.I18N?.placement_the_answers_are_preserved || "тест. Ответов сохранено:") + " " + active.answered + '.';
        var button = document.createElement('button'); button.type = 'button'; button.className = 'placement-secondary'; button.textContent = (window.I18N?.placement_continuing_the_beginning_test || "Продолжить начатый тест");
        button.addEventListener('click', function () { render(active, true); }); resume.append(p, button);
      }
      document.getElementById('placement-latest').hidden = !latest;
      say(data.available ? '' : messages.bank_unavailable);
    });
  }
  document.querySelectorAll('[data-mode]').forEach(function (button) {
    button.addEventListener('click', function () {
      if (active && active.mode !== button.dataset.mode) { nextMode = button.dataset.mode; dialog.showModal(); }
      else run(function () { return start(button.dataset.mode); });
    });
  });
  document.getElementById('placement-change-cancel').addEventListener('click', function () { dialog.close(); if (active) render(active, true); });
  document.getElementById('placement-change-confirm').addEventListener('click', function () {
    dialog.close(); run(function () { return request('/' + active.id + '/abandon', {}).then(function () { active = null; return start(nextMode); }); });
  });
  document.getElementById('placement-latest').addEventListener('click', function () { if (latest) render(latest, true); });
  document.getElementById('placement-retake').addEventListener('click', function () { run(function () { return loadStatus(false); }); });
  change.addEventListener('click', function () {
    if (pending) return;
    if (compact) { nextMode = 'quick'; dialog.showModal(); }
    else run(function () { return loadStatus(false); });
  });
  document.getElementById('placement-apply').addEventListener('click', function () {
    if (!current || current.status !== 'completed') return;
    if (current.applied && continueAfterApply) {
      window.location.assign(root.dataset.learnReturn);
      return;
    }
    var button = this; button.disabled = true;
    run(function () { return request('/' + current.id + '/apply', {}).then(function (data) {
      if (continueAfterApply) { window.location.assign(root.dataset.learnReturn); return; }
      current.applied = true; current.result.effective_on = data.attempt.effective_on; render(current, false);
    }).catch(function (error) { button.disabled = false; throw error; }); });
  });
  submit.addEventListener('click', function () { send(false); }); unknown.addEventListener('click', function () { send(true); });
  openRetry.addEventListener('click', function () {
    run(function () { return loadStatus(true).then(function () { openRetry.hidden = !!current || root.dataset.available === 'true'; }); });
  });
  text.addEventListener('input', edit); retry.addEventListener('click', function () { run(sendPending); });
  pause.addEventListener('click', function () {
    if (!current || !current.question || pending) return;
    clearTimeout(draftTimer); var id = current.id, qid = current.question.id, value = selected();
    var local = write(localKey(id, qid), value);
    run(function () { return saveDraft(id, qid, value, local).then(function (ok) {
      if (ok === false) { say((window.I18N?.placement_i_could_not_save_the_answer || "Не удалось сохранить ответ на сервере. Попробуй ещё раз перед выходом.")); return; }
      window.location.assign(root.dataset.return);
    }); });
  });
  audio.addEventListener('error', function () {
    if (current && current.question && current.question.audio_url) {
      say((window.I18N?.placement_repeat_the_download_or_continue_the || "Не получилось загрузить аудио. Повтори загрузку или продолжи тест позже."));
      document.getElementById('placement-audio-retry').hidden = false;
    }
  });
  document.getElementById('placement-audio-retry').addEventListener('click', function () { audio.load(); audio.play().catch(function () {}); });
  document.addEventListener('visibilitychange', function () { if (document.hidden) audio.pause(); });
  window.addEventListener('beforeunload', function (event) {
    if (pending || (current && current.status === 'active' && !draftDurable)) { event.preventDefault(); event.returnValue = ''; }
  });
  run(function () { return loadStatus(true); });
})();
