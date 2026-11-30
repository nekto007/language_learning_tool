/* Server-owned first attempt and assisted corrections. No answers are graded here. */
(() => {
  'use strict';
  const root = document.getElementById('guided-practice');
  if (!root) return;
  const screen = root.querySelector('#practice-screen');
  const errorBox = root.querySelector('#practice-error');
  const storageWarning = root.querySelector('#practice-storage-warning');
  const endpoint = root.dataset.endpoint;
  const readingPreview = root.dataset.readingPreview === 'true';
  const coursePractice = root.dataset.coursePractice === 'true';
  const readingLayout = root.dataset.readingLayout === 'true';
  const readingPassage = readingLayout ? root.querySelector('.reading-passage') : null;
  const listeningLayout = root.dataset.listeningLayout === 'true';
  const grammarLayout = root.dataset.grammarLayout === 'true';
  const quizLayout = root.dataset.quizLayout === 'true';
  const pairLayout = root.dataset.pairLayout === 'true';
  const completionLayout = root.dataset.completionLayout === 'true';
  const lessonCardLayout = grammarLayout || quizLayout || completionLayout;
  const audioBlankLayout = root.dataset.audioBlankLayout === 'true';
  const dictationLayout = root.dataset.dictationLayout === 'true';
  const translationLayout = root.dataset.translationLayout === 'true';
  const orderingLayout = root.dataset.orderingLayout === 'true';
  const dialogueLayout = root.dataset.dialogueLayout === 'true';
  const translationQuizLayout = root.dataset.translationQuizLayout === 'true';
  const compactLayout = readingLayout || listeningLayout || dialogueLayout || translationQuizLayout;
  const finalLayout = root.dataset.finalLayout === 'true';
  const compactHeader = compactLayout || finalLayout;
  const grammarReference = root.querySelector('[data-grammar-reference]');
  const grammarTheoryConfirm = grammarReference?.querySelector('[data-grammar-theory-confirm]');
  const grammarBar = root.querySelector('[data-grammar-practice-bar]');
  const drafts = !readingPreview && window.LLTPracticeDrafts ? new window.LLTPracticeDrafts.Store(window, root.dataset.account, root.dataset.lesson) : null;
  const draftStorage = () => drafts || window.sessionStorage;
  const lessonKey = `llt:practice:${root.dataset.account}:${root.dataset.lesson}:`;
  const draftPrefix = coursePractice ? lessonKey + 'course:' : lessonKey;
  const activeKey = draftPrefix + 'active';
  let lesson, state, busy = false, accountInvalid = false, storageKey, refreshButton, focusAfterDraw = false;
  let browserDraftAvailable = true, storageReadable = true, unloadGuarded = false;
  let resultPlan, resultActions;
  const retryLayout = grammarLayout || Boolean(root.dataset.practiceRetryUrl);
  const practicePageUrl = retryLayout ? new URL(window.location.href) : null;
  const grammarPracticeHash = '#practice-screen';
  let grammarPracticeRequested = grammarLayout && practicePageUrl?.hash === grammarPracticeHash;
  let retryRequested = ['retry', 'reset'].some(key => practicePageUrl?.searchParams.get(key) === 'true');
  const node = (tag, text, css = '') => {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    el.className = css;
    return el;
  };
  const grammarIcon = name => {
    const icon = node('i', null, 'fas fa-' + name);
    icon.setAttribute('aria-hidden', 'true');
    return icon;
  };
  const answerVerdict = (correct, title, css = 'grammar-verdict') => {
    const box = node('section', null, css);
    box.dataset.verdict = correct ? 'correct' : 'incorrect';
    box.setAttribute('role', 'status');
    const headline = node('h3');
    headline.append(grammarIcon(correct ? 'check-circle' : 'times-circle'), document.createTextNode(title));
    box.append(headline);
    return box;
  };
  const button = (text, action, primary = false) => {
    const el = node('button', text, primary ? 'btn btn-primary btn-lg my-2' : 'btn btn-outline-secondary btn-lg my-2');
    el.type = 'button'; el.disabled = busy;
    el.addEventListener('click', action); return el;
  };
  const blocks = (parent, rows, sectionTitle, blockClass = 'card card-body my-3') => (rows || []).forEach(row => {
    const box = node('article', null, blockClass);
    if (row.title && row.title.trim() !== sectionTitle?.trim()) {
      box.append(node('h2', row.title, 'h5'));
    }
    const body = node('p', row.body || '', 'mb-0'); body.style.whiteSpace = 'pre-wrap';
    box.append(body); parent.append(box);
  });
  const story = parent => {
    let section, heading;
    for (const row of lesson.theory || []) {
      if (!section || row.title !== heading) {
        heading = row.title;
        section = node('section', null, 'practice-story');
        if (heading) section.append(node('h2', heading, 'h5'));
        parent.append(section);
      }
      if (row.body) section.append(node('p', row.body));
      if (row.translation) {
        const translation = node('details', null, 'mb-2');
        translation.append(node('summary', 'Показать перевод'), node('p', row.translation));
        section.append(translation);
      }
    }
  };
  const jumpTo = (target, block = 'start') => {
    target.focus({preventScroll: true});
    target.scrollIntoView({block});
  };
  let readingReturn, lastReadingControl, readingHighlight;
  const clearReadingHighlight = () => {
    if (readingHighlight) delete readingHighlight.line.dataset.readingEvidence;
    readingHighlight = null;
  };
  const jumpToPassage = feedback => {
    readingReturn = screen.getBoundingClientRect().top;
    if (feedback) {
      clearReadingHighlight();
      const citation = feedback.web_reading_evidence;
      const lines = citation ? [...readingPassage.querySelectorAll('.reading-passage__original')]
        .filter(line => line.textContent === citation) : [];
      if (lines.length === 1) {
        const line = lines[0].closest('.reading-passage__line');
        line.dataset.readingEvidence = 'true';
        readingHighlight = {line, feedback};
        jumpTo(line, 'center');
        return;
      }
    }
    jumpTo(readingPassage);
  };
  if (readingPassage) {
    screen.addEventListener('focusin', event => {
      if (event.target.matches('input, textarea, select, button')) lastReadingControl = event.target;
    });
    readingPassage.querySelector('[data-reading-jump]').addEventListener('click', event => {
      event.preventDefault();
      if (readingReturn == null) {
        jumpTo(screen);
        return;
      }
      const target = lastReadingControl && screen.contains(lastReadingControl) && !lastReadingControl.disabled
        ? lastReadingControl : screen;
      target.focus({preventScroll: true});
      window.scrollBy(0, screen.getBoundingClientRect().top - readingReturn);
      readingReturn = null;
    });
  }
  const warnBeforeUnload = event => { event.preventDefault(); event.returnValue = ''; };
  const updateStorageWarning = () => {
    const warn = !browserDraftAvailable && state && !state.result && !accountInvalid;
    const note = root.querySelector('#practice-draft-note');
    if (note) {
      note.hidden = Boolean(state?.result || accountInvalid || (lessonCardLayout && !screen.querySelector('.grammar-lesson-card')));
      const durableNote = grammarLayout || completionLayout ? 'Черновик сохраняется в этом браузере.' : coursePractice
          ? 'Черновик сохраняется в этом браузере. Чтобы продолжить, снова открой урок в модуле.'
          : 'Черновик сохраняется в этом браузере. Можно закрыть вкладку и продолжить через план дня.';
      note.textContent = warn ? 'Текущие изменения остаются только в этой вкладке.' : drafts?.durable ? durableNote
        : grammarLayout || completionLayout ? 'Черновик сохраняется только в этой вкладке.'
          : 'Черновик сохраняется только в этой вкладке. Чтобы продолжить позже, оставь её открытой.';
    }
    if (storageWarning) {
      storageWarning.hidden = !warn;
      storageWarning.textContent = state?.pendingSubmission
        ? 'Результат мог сохраниться на сервере. Черновик не записан в браузере. Не закрывай вкладку; повтори отправку здесь — будет использована та же попытка.'
        : 'Не удалось записать черновик в браузере. Ответы остаются в этой вкладке; не закрывай и не обновляй её до завершения.';
    }
    const dirty = warn && (state.pendingSubmission || Object.values(state.answers || {}).some(value => String(value).trim())
      || Object.values(state.previousRevision?.answers || {}).some(value => String(value).trim()));
    if (dirty && !unloadGuarded) { window.addEventListener('beforeunload', warnBeforeUnload); unloadGuarded = true; }
    else if (!dirty && unloadGuarded) { window.removeEventListener('beforeunload', warnBeforeUnload); unloadGuarded = false; }
  };
  const stored = key => {
    if (readingPreview) return null;
    try { const value = draftStorage().getItem(key); storageReadable = true; return value; }
    catch (_) { storageReadable = false; browserDraftAvailable = false; updateStorageWarning(); return null; }
  };
  const save = () => {
    if (readingPreview) return;
    try {
      const storedState = state.roundView?.result
        ? {revision: state.revision, lessonType: state.lessonType, roundId: state.roundId}
        : state;
      draftStorage().setItem(storageKey, JSON.stringify(storedState));
      draftStorage().setItem(activeKey, storageKey);
      browserDraftAvailable = storageReadable;
    } catch (_) { browserDraftAvailable = false; }
    updateStorageWarning();
  };
  const retryNotice = () => !state || !Object.keys(state.answers || {}).length ? 'Попробуй ещё раз.'
    : browserDraftAvailable ? 'Ответы сохранены — попробуй ещё раз.' : 'Ответы остались в этой вкладке. Не закрывай её и попробуй ещё раз.';
  const perform = async action => {
    if (busy) return;
    focusAfterDraw = screen.contains(document.activeElement);
    busy = true; errorBox.hidden = true;
    refreshButton.hidden = true;
    screen.setAttribute('aria-busy', 'true');
    root.querySelectorAll('button').forEach(b => {
      if (b === grammarTheoryConfirm || !grammarLayout
          || !b.closest('[data-grammar-reference], [data-grammar-drawer], [data-grammar-practice-bar]')) {
        b.disabled = true;
      }
    });
    try { await action(); } catch (error) {
      if (['access_denied','authentication_required','csrf_error'].includes(error.code)) {
        lesson = null; state = null; accountInvalid = true; screen.replaceChildren();
      }
      if (!lesson && error.code === 'lesson_locked') screen.querySelector('[data-practice-loading]')?.remove();
      errorBox.textContent = error.message; errorBox.hidden = false;
      refreshButton.hidden = accountInvalid || ['lesson_locked', 'plan_paused'].includes(error.code);
      errorBox.scrollIntoView({block: 'nearest'});
    } finally {
      busy = false; screen.setAttribute('aria-busy', 'false'); draw();
      if (state?.result) screen.scrollIntoView({block: 'start', behavior: 'instant'});
      if (refreshButton) refreshButton.disabled = accountInvalid;
    }
  };
  const fetchJson = async (url, body, signal) => {
    let response;
    try { response = await fetch(url, {
      method: body ? 'POST' : 'GET', credentials: 'same-origin', signal,
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content},
      body: body ? JSON.stringify(body) : undefined
    }); } catch (_) { throw new Error('Связь прервалась. ' + retryNotice()); }
    if (response.redirected || response.status === 401) {
      const error = new Error('Сессия завершилась. Войди в аккаунт заново.');
      error.code = 'authentication_required'; throw error;
    }
    let value;
    try { value = await response.json(); } catch (_) {
      const error = new Error(response.status === 400 ? 'Сессия изменилась. Открой план заново.'
        : 'Сервер временно недоступен. ' + retryNotice());
      if (response.status === 400) error.code = 'authentication_required';
      throw error;
    }
    if (!response.ok || value.success === false) {
      const messages = {lesson_changed: 'Материал или попытка изменились. Открой актуальное задание.',
        lesson_locked: coursePractice
          ? 'Этот урок пока недоступен. Проверь предыдущие уроки и условия доступа в модуле.'
          : 'Сначала заверши предыдущий шаг плана.',
        invalid_input: 'Проверь, что ответ заполнен полностью.',
        round_step_changed: 'Попытка уже продвинулась. Обнови задание, чтобы продолжить.',
        plan_paused: 'План на паузе. Вернись к плану дня, чтобы продолжить.',
        authentication_required: 'Сессия завершилась. Войди в аккаунт заново.',
        unsupported_lesson: 'Материал пока недоступен. Вернись к плану дня или попробуй открыть задание позже.',
        access_denied: 'Аккаунт изменился. Открой план заново.', rate_limit_exceeded: 'Слишком много запросов. Попробуй немного позже.'};
      const error = new Error(messages[value.error] || 'Не удалось сохранить ответ. Попробуй ещё раз.');
      error.code = value.error; throw error;
    }
    return value;
  };
  const request = (suffix = '', body, signal) => fetchJson(endpoint + suffix, body, signal);
  const isCorrection = () => lesson.quiz_phase === 'correction';
  const isFinal = () => lesson.type === 'final_test';
  const completedResult = result => result?.completed === true
    || (result?.completed == null && result?.passed === true && result?.total_count === 0);
  const canContinueFrom = result => Boolean(root.dataset.resultPlan && lesson?.study_day && root.dataset.reviewOnly !== 'true'
    && (completedResult(result) || result?.correction_pending === true));
  const historyResultKey = 'lltPracticeResult';
  const readHistoryResult = () => window.history?.state?.[historyResultKey];
  const replaceHistoryResult = result => {
    try {
      const entry = {...window.history.state};
      if (result) entry[historyResultKey] = result;
      else delete entry[historyResultKey];
      window.history.replaceState(entry, '');
    } catch (_) {} // A rejected history write leaves the live result intact.
  };
  const finishRetry = () => {
    if (!retryRequested) return;
    retryRequested = false;
    practicePageUrl.searchParams.delete('retry');
    practicePageUrl.searchParams.delete('reset');
    window.history.replaceState(window.history.state, '', practicePageUrl);
  };
  const resultFields = (source, fields) => Object.fromEntries(
    fields.filter(key => Object.hasOwn(source, key)).map(key => [key, source[key]])
  );
  const rememberResult = result => {
    if (result.web_weighted) return; // Resumes with the server's round ID and full review.
    if (!(canContinueFrom(result) || (coursePractice && (completedResult(result) || result?.correction_pending)))
        || result.success !== true || String(result.lesson_id) !== root.dataset.lesson
        || !lesson.content_revision || (isCorrection() && !completedResult(result))) return;
    replaceHistoryResult({
      account: root.dataset.account, lesson: root.dataset.lesson, coursePractice,
      revision: lesson.content_revision, type: lesson.type,
      studyDay: lesson.study_day, phase: lesson.quiz_phase,
      correction: resultFields(lesson.correction || {}, ['first_score', 'first_correct_count', 'first_total_count', 'first_units_correct', 'first_units_total', 'first_unit_label']),
      result: resultFields(result, [
        'score', 'passed', 'completed', 'correction_pending', 'correct_count', 'total_count',
        'units_correct', 'units_total', 'unit_label', 'web_weighted'
      ])
    });
  };
  const restoreHistoryResult = async () => {
    const saved = readHistoryResult();
    if (!saved) return false;
    if (saved.account !== root.dataset.account || saved.lesson !== root.dataset.lesson || !saved.revision
        || Boolean(saved.coursePractice) !== coursePractice
        || !(completedResult(saved.result) || saved.result?.correction_pending === true)) {
      replaceHistoryResult(null);
      return false;
    }
    const identity = await request('?result_identity=1');
    if (String(identity.account_id) !== root.dataset.account) {
      const error = new Error('Аккаунт изменился. Открой план заново.');
      error.code = 'access_denied'; throw error;
    }
    const current = identity.lesson;
    if (String(current?.id) !== saved.lesson || current?.content_revision !== saved.revision || current?.type !== saved.type
        || (grammarLayout && !current.completed)) {
      replaceHistoryResult(null); lesson = null; state = null;
      return false;
    }
    if (state?.result) await updateResultPlan(true);
    else {
      lesson = {...current, quiz_phase: saved.phase, correction: saved.correction, study_day: saved.studyDay};
      state = {result: saved.result};
    }
    return true;
  };
  const appendPracticeRetry = controls => {
    const retry = node('a', 'Пройти урок ещё раз', 'lesson-result__return');
    const url = new URL(root.dataset.practiceRetryUrl || root.dataset.grammarRetryUrl, window.location.origin);
    if (!coursePractice) {
      url.searchParams.set('from', 'linear_plan');
      const slot = practicePageUrl.searchParams.get('slot');
      if (slot) url.searchParams.set('slot', slot);
    }
    retry.href = url;
    controls.append(retry);
  };
  const renderResultActions = () => {
    if (!resultActions || !state?.result) return;
    const brandedReceipt = retryLayout && resultActions.classList.contains('lesson-result__actions');
    const exitHref = root.dataset.resultExit;
    if (coursePractice) {
      resultActions.replaceChildren();
      if (completedResult(state.result) && root.dataset.courseNext) {
        const next = node('a', 'Следующий урок', brandedReceipt ? 'lesson-result__primary' : 'btn btn-primary me-2');
        next.href = root.dataset.courseNext;
        resultActions.append(next);
        window.LessonCompletion?.presentNext?.(next, root.dataset.courseNextTitle, Number(root.dataset.courseNextNumber) || null);
      }
      if (brandedReceipt || !compactLayout || (readingLayout && resultActions.closest('.lesson-result') && !resultActions.childElementCount)) {
        const back = brandedReceipt ? node('a', 'К списку уроков', 'lesson-result__return')
          : node('a', 'К урокам модуля', 'btn btn-outline-secondary');
        back.href = exitHref;
        resultActions.append(back);
      }
      if (retryLayout && brandedReceipt && completedResult(state.result)) appendPracticeRetry(resultActions);
      return;
    }
    const plan = resultPlan?.result === state.result ? resultPlan : {};
    const showNext = plan.status === 'next' && typeof plan.title === 'string' && plan.title.trim()
      && typeof plan.url === 'string' && plan.url.startsWith('/') && !plan.url.startsWith('//')
      && !plan.url.includes('\\');
    const focused = resultActions.contains(document.activeElement);
    resultActions.replaceChildren();
    const copy = {
      loading: 'Уточняем следующий шаг плана…',
      secured: 'План на сегодня выполнен. Можно отдохнуть.',
      paused: 'План на паузе. Чтобы продолжить, открой план дня.',
      day_changed: 'Начался новый учебный день. Открой актуальный план.',
      unavailable: 'Не удалось обновить план. Следующий шаг можно посмотреть в плане дня.'
    };
    if (!showNext && copy[plan.status]) resultActions.append(node('p', copy[plan.status], 'mb-1'));
    const controls = brandedReceipt ? resultActions : node('div', null, 'd-flex flex-wrap gap-2 my-3');
    if (showNext) {
      const presentNext = window.LessonCompletion?.presentNext;
      const next = node('a', presentNext ? 'Дальше по плану' : plan.title, brandedReceipt ? 'lesson-result__primary' : 'btn btn-primary');
      next.href = plan.url; controls.append(next);
      presentNext?.(next, plan.title, null, true);
    }
    if (brandedReceipt || !compactLayout || ((dialogueLayout || translationQuizLayout) && !showNext) || (readingLayout && resultActions.closest('.lesson-result') && !showNext)) {
      const exit = node('a', 'К плану дня', brandedReceipt ? 'lesson-result__return' : showNext ? 'btn btn-outline-secondary' : 'btn btn-primary');
      exit.href = exitHref; controls.append(exit);
    }
    if (retryLayout && brandedReceipt && completedResult(state.result)) appendPracticeRetry(controls);
    if (!brandedReceipt) resultActions.append(controls);
    if (focused) (controls.querySelector('a') || root.querySelector('a'))?.focus({preventScroll: true});
  };
  const updateResultPlan = async (force = false) => {
    const result = state?.result;
    if (!canContinueFrom(result) || (!force && resultPlan?.result === result)) return;
    const lookup = {result, status: 'loading'};
    resultPlan = lookup;
    renderResultActions();
    const isCurrent = () => resultPlan === lookup && state?.result === result;
    try {
      const plan = await fetchJson(root.dataset.resultPlan + '?result_day=' + encodeURIComponent(lesson.study_day));
      if (!isCurrent()) return;
      if (String(plan.account_id) !== root.dataset.account) {
        const error = new Error('Аккаунт изменился. Открой план заново.');
        error.code = 'access_denied'; throw error;
      }
      if (plan.status === 'next' && String(plan.lesson_id) === root.dataset.lesson
          && (plan.quiz_phase !== 'correction' || result.correction_pending !== true)) {
        plan.status = 'plan';
      }
      Object.assign(lookup, {status: plan.status, title: plan.title, url: plan.url});
    } catch (error) {
      if (!isCurrent()) return;
      if (['access_denied', 'authentication_required'].includes(error.code)) {
        lesson = null; state = null; accountInvalid = true;
        screen.replaceChildren();
        errorBox.textContent = error.message; errorBox.hidden = false;
        if (refreshButton) refreshButton.disabled = true;
        return;
      }
      lookup.status = 'unavailable';
    }
    renderResultActions();
  };
  const dispute = (parent, q, feedback) => {
    if (feedback.correct || !['quiz', 'grammar'].includes(lesson.type) || root.dataset.reviewOnly === 'true') return;
    const answer = state.answers[q.id];
    if (typeof answer !== 'string' || !answer.trim()) return;
    const previous = state.disputes?.[q.id];
    const entry = previous?.answer === answer ? previous : null;
    const status = node('p', entry?.status === 'sent' ? 'Ответ передан на проверку'
      : entry?.status === 'pending' ? (busy ? 'Передаём ответ на проверку…' : 'Статус отправки неизвестен. Можно повторить запрос.')
      : entry?.status === 'failed' ? entry.message : '', 'small mb-2');
    status.setAttribute('role', 'status'); status.dataset.disputeStatus = 'true'; parent.append(status);
    if (entry?.status === 'sent') return;
    const send = button(entry ? 'Повторить запрос' : 'Мой ответ тоже верный', () => perform(async () => {
      const record = {answer, status: 'pending'};
      state.disputes ||= {}; state.disputes[q.id] = record;
      save(); draw();
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      try {
        const response = await request(lesson.web_round ? '/dispute?weighted=1' : '/dispute', {session_token: lesson.session_token, question_id: q.id, answer}, controller.signal);
        if (response.success !== true) throw new Error('Unconfirmed dispute');
        record.status = 'sent';
      } catch (error) {
        if (['access_denied', 'authentication_required', 'csrf_error'].includes(error.code)) throw error;
        record.status = 'failed';
        record.message = error.code === 'lesson_changed' ? 'Материал изменился. Обнови задание перед повторным запросом.'
          : 'Не удалось подтвердить отправку. Можно повторить запрос.';
        if (error.code === 'lesson_changed') {
          save();
          throw error;
        }
      } finally { clearTimeout(timer); }
      save();
    }));
    send.dataset.dispute = 'true'; parent.append(send);
  };
  // Basic grammar and quiz documents can supply options without an input type.
  const isChoiceQuestion = q => q.input === 'choice' ||
    (q.input == null && Array.isArray(q.options) && q.options.length > 0);
  const readingBoolean = question => question?.options?.length === 2
    && question.options.every(option => ['true', 'false'].includes(option.value));
  const readingAnswerLabel = (question, answer) => {
    if (!readingBoolean(question)) return answer;
    if (['true', 'Правда', 'Верно / True'].includes(answer)) return 'Верно';
    if (['false', 'Ложь', 'Неверно / False'].includes(answer)) return 'Неверно';
    return answer;
  };
  const correctReadingOption = (question, answer, feedback) => {
    if (!feedback) return undefined;
    if (feedback.correct) return answer;
    const expected = feedback.expected?.trim();
    if (!expected) return undefined;
    const matches = question.options.filter(option => option.label.trim() === expected);
    if (matches.length === 1) return matches[0].value;
    // The shared true/false grader reports «Правда» or «Ложь», while the
    // two authored answer controls have stable wire IDs and bilingual labels.
    if (readingBoolean(question)) {
      if (expected === 'Правда') return 'true';
      if (expected === 'Ложь') return 'false';
    }
    return undefined;
  };
  const appendReadingFeedback = (parent, question, feedback, {title, reference} = {}) => {
    const inlineReading = title == null && reference && reference === readingPassage;
    const box = inlineReading
      ? answerVerdict(feedback.correct, feedback.correct
        ? (state.roundPhase === 'correction' || isCorrection() ? 'Ошибка исправлена!' : 'Верно!') : 'Пока неверно',
      'practice-reading-feedback reading-answer-verdict')
      : node('section', null, 'practice-reading-feedback');
    const checkedChoice = title == null && question && isChoiceQuestion(question);
    if (title == null) box.setAttribute('role', 'status');
    const verdict = checkedChoice
      ? (feedback.correct ? 'Твой выбор верный' : 'Твой выбор неверный')
      : (feedback.correct ? 'Верно' : 'Разберём ответ');
    if (!inlineReading) box.append(node('h3', title ?? verdict, 'h5'));
    const answer = (feedback.answer_display || feedback.answer || '').trim();
    const expected = (feedback.expected || '').trim();
    const explanation = (feedback.explanation || '').trim();
    if (!checkedChoice) {
      const resolution = feedback.web_resolution;
      if ((listeningLayout || completionLayout || dictationLayout) && title != null && resolution) {
        box.dataset.verdict = resolution.rank > 1 ? 'corrected' : 'correct';
        if (resolution.rank === 1) box.append(node('p', 'Верно с первой попытки', 'fw-semibold'));
      }
      if (answer) box.append(node('p', (resolution ? 'Первый ответ: ' : inlineReading ? 'Ваш выбор: ' : 'Мой ответ: ') + readingAnswerLabel(question, answer)));
      if (resolution?.rank > 1) {
        const of = resolution.rank === 2 ? 'со' : 'с';
        box.append(node('p', `Исправлено ${of} ${resolution.rank}-й попытки`, 'fw-semibold'),
          node('p', 'Верный ответ: ' + readingAnswerLabel(question, resolution.answer)));
      } else if (expected && !feedback.correct && !resolution) {
        box.append(node('p', (inlineReading ? 'Правильный вариант: ' : 'Верный ответ: ') + readingAnswerLabel(question, expected)));
      }
    }
    if (explanation && explanation !== expected && explanation !== answer
        && explanation !== 'Сравни свой ответ с образцом: ' + expected) {
      box.append(node('p', 'Пояснение: ' + explanation));
    }
    if (!feedback.correct && reference) {
      const link = node('a', 'Посмотреть в тексте', 'small text-decoration-underline');
      link.href = '#' + reference.id;
      link.addEventListener('click', event => {
        event.preventDefault();
        if (reference === readingPassage) jumpToPassage(feedback);
        else {
          reference.open = true;
          jumpTo(reference.querySelector('summary'), 'center');
        }
      });
      box.append(link);
    }
    parent.append(box);
  };
  const orderValues = answer => {
    try { const ids = JSON.parse(answer || '[]'); return Array.isArray(ids) ? ids : []; }
    catch (_) { return []; }
  };
  const orderTiles = (q, ids) => ids.filter(id => id !== q.order_terminal?.value);
  const completeOrder = (q, ids) => {
    const tiles = orderTiles(q, ids);
    return tiles.length === q.options.length && new Set(tiles).size === tiles.length &&
      tiles.every(id => q.options.some(option => option.value === id)) &&
      ids.length - tiles.length <= 1;
  };
  const display = (q, answer) => {
    if (isChoiceQuestion(q)) return q.options.find(o => o.value === answer)?.label || answer || '';
    if (q.input === 'order') {
      const ids = orderValues(answer);
      const terminal = q.order_terminal;
      const word = id => q.options.find(option => option.value === id)?.label ||
        (id === terminal?.value ? terminal.label : '');
      if (terminal && ids.at(-1) === terminal.value) return ids.slice(0, -1).map(word).join(' ') + terminal.label;
      const assembled = ids.map(word).join(' ');
      return terminal && !ids.includes(terminal.value) && completeOrder(q, ids) ? assembled + terminal.label : assembled;
    }
    if (q.input === 'match') {
      try { const pairs = JSON.parse(answer || '{}'); return (q.left_options || []).map(o => o.label + ' → ' + (q.options.find(r => r.value === pairs[o.value])?.label || '…')).join('\n'); } catch (_) { return ''; }
    }
    return answer || '';
  };
  const accepted = q => {
    const answer = state.answers[q.id] || '';
    const help = state.help[q.id] || q.correction_help;
    if (isCorrection() && help?.segments?.length) {
      const values = state.fragments[q.id] || help.segments.map(s => s.text);
      return help.segments.every((segment, index) => !segment.editable || (values[index] || '').trim());
    }
    try {
      if (q.input === 'order') return completeOrder(q, orderValues(answer));
      if (q.input === 'match') { const values = Object.values(JSON.parse(answer)); return values.length === q.options.length && new Set(values).size === values.length; }
    } catch (_) { return false; }
    return answer.trim().length > 0;
  };
  const audio = (source, parent = screen) => {
    if (!source) return;
    const player = node('audio'); player.controls = true; player.preload = 'metadata'; player.src = source;
    player.className = 'w-100 my-3';
    if (completionLayout) {
      player.hidden = true;
      player.setAttribute('aria-label', 'Аудиозапись');
      player.addEventListener('loadedmetadata', () => { player.hidden = false; });
      player.addEventListener('error', () => { player.hidden = true; });
    }
    parent.append(player);
    if (listeningLayout || audioBlankLayout) {
      player.setAttribute('aria-label', 'Аудиозапись');
      const failure = node('div', null, 'practice-audio-error');
      const status = node('p', 'Не удалось загрузить аудиозапись.', 'text-secondary');
      status.setAttribute('role', 'status');
      failure.append(status);
      if (audioBlankLayout) {
        failure.append(button('Загрузить аудио ещё раз', () => {
          failure.hidden = true;
          player.load();
          player.focus();
        }));
      }
      failure.hidden = true;
      player.after(failure);
      player.addEventListener('error', () => {
        failure.hidden = false;
      });
    }
  };
  const input = (q, parent = screen) => {
    const box = node('div', null, 'my-3 practice-answer-input');
    if (state.roundPending) box.inert = true;
    const checked = state.checks[q.id];
    const set = value => { state.answers[q.id] = value; save(); const check = screen.querySelector('[data-check]'); if (check) check.disabled = !accepted(q) || busy; };
    const help = state.help[q.id] || q.correction_help;
    if (isCorrection() && help?.segments?.length) {
      const values = help.segments.map(s => s.text);
      help.segments.forEach((segment, index) => {
        if (!segment.editable) { box.append(node('span', segment.text + ' ', 'me-1')); return; }
        const field = node('input'); field.type = 'text'; field.className = 'form-control d-inline-block my-1'; field.style.maxWidth = '12rem';
        field.setAttribute('aria-label', 'Пропущенное слово ' + (index + 1)); field.autocomplete = 'off'; field.disabled = !!checked;
        field.style.minHeight = '44px';
        field.value = (state.fragments[q.id] || values)[index] || '';
        field.addEventListener('input', () => { const next = [...(state.fragments[q.id] || values)]; next[index] = field.value; state.fragments[q.id] = next; set(next.join(' ')); });
        box.append(field);
      });
      if (help.choices?.length) box.append(node('p', 'Варианты: ' + help.choices.join(' · '), 'text-secondary mt-2'));
    } else if (isChoiceQuestion(q)) {
      const styledChoice = compactLayout || lessonCardLayout;
      const correctValue = styledChoice ? correctReadingOption(q, state.answers[q.id], checked) : undefined;
      q.options.forEach(option => {
        const label = node('label', null, compactHeader || lessonCardLayout ? 'practice-reading-choice' : 'card card-body mb-2');
        const field = node('input'); field.type = 'radio'; field.name = 'answer'; field.value = option.value;
        field.checked = state.answers[q.id] === option.value; field.disabled = !!checked;
        field.addEventListener('change', () => set(option.value));
        if (styledChoice) {
          const content = node('span', readingAnswerLabel(q, readingBoolean(q) ? option.value : option.label));
          if (checked) {
            const correct = option.value === correctValue;
            if (correct || field.checked) {
              const status = readingPassage ? (correct ? (field.checked ? 'Ваш выбор · верно' : 'Правильный вариант') : 'Ваш выбор')
                : correct ? (field.checked ? 'Мой ответ · верно' : 'Верный ответ') : 'Мой ответ · неверно';
              label.dataset.verdict = correct ? 'correct' : 'incorrect';
              content.append(node('small', status));
              if (readingPassage) {
                field.hidden = true;
                const marker = grammarIcon(correct ? 'check-circle' : 'times-circle');
                marker.classList.add('reading-answer-marker');
                label.append(marker);
              }
            }
          }
          label.append(field, content);
        } else {
          label.append(field, document.createTextNode(' ' + option.label));
        }
        box.append(label);
      });
    } else if (q.input === 'order') {
      const values = orderTiles(q, orderValues(state.answers[q.id]));
      const assembled = node('p', display(q, state.answers[q.id]) || 'Нажимай слова в правильном порядке.', 'fw-bold');
      const tiles = orderingLayout ? node('div', null, 'practice-order__tiles') : box;
      if (orderingLayout) {
        assembled.classList.add('practice-order__answer');
        assembled.setAttribute('role', 'status');
      }
      box.append(assembled);
      if (orderingLayout) box.append(tiles);
      q.options.forEach((option, index) => {
        const pick = button(option.label, () => {
          set(JSON.stringify([...values, option.value]));
          draw();
          if (orderingLayout) {
            const available = [...screen.querySelectorAll('.practice-order__tiles button')];
            const next = available.slice(index + 1).find(tile => !tile.disabled)
              || available.find(tile => !tile.disabled) || screen.querySelector('[data-check]:enabled');
            next?.focus();
          }
          if (q.order_terminal && !isFinal()) {
            const check = screen.querySelector('[data-check]:enabled');
            if (check) {
              check.style.scrollMarginBottom = 'calc(6rem + env(safe-area-inset-bottom))';
              check.scrollIntoView({block: 'nearest'});
            }
          }
        });
        pick.classList.add('me-2');
        pick.disabled = !!checked || values.includes(option.value);
        tiles.append(pick);
      });
      if (!checked) {
        const undo = button('Убрать последнее слово', () => {
          set(JSON.stringify(values.slice(0, -1)));
          draw();
          if (orderingLayout) {
            const index = q.options.findIndex(option => option.value === values.at(-1));
            screen.querySelectorAll('.practice-order__tiles button')[index]?.focus();
          }
        });
        if (orderingLayout) undo.disabled = busy || !values.length;
        box.append(undo);
      }
    } else if (q.input === 'match') {
      let values; try { values = JSON.parse(state.answers[q.id] || '{}'); } catch (_) { values = {}; }
      const options = pairLayout ? [...q.options].sort((a, b) => a.label.localeCompare(b.label)) : q.options;
      (q.left_options || []).forEach((left, index) => {
        const label = node('label', left.label, 'd-block mb-3'); const select = node('select', null, 'form-select mt-2');
        select.style.minHeight = '44px';
        const empty = node('option', 'Выбери пару'); empty.value = ''; select.append(empty);
        options.forEach(right => { const option = node('option', right.label); option.value = right.value; select.append(option); });
        select.value = values[left.value] || ''; select.disabled = !!checked;
        select.addEventListener('change', () => { values[left.value] = select.value; if (!select.value) delete values[left.value]; set(JSON.stringify(values)); });
        label.append(select);
        if (pairLayout) {
          label.className = 'practice-pair';
          const verdict = checked?.pair_results?.[index];
          const status = node('small', null, 'practice-pair__status');
          status.setAttribute('aria-live', 'polite');
          const updateStatus = () => {
            label.dataset.pairState = verdict === true ? 'correct'
              : verdict === false ? 'incorrect' : checked ? 'checked'
              : select.value ? 'selected' : 'empty';
            status.textContent = {
              correct: 'Верная пара', incorrect: 'Неверная пара', checked: 'Пара проверена',
              selected: 'Пара выбрана', empty: '',
            }[label.dataset.pairState];
          };
          updateStatus();
          select.addEventListener('change', updateStatus);
          label.append(status);
        }
        box.append(label);
      });
    } else {
      const sizedAnswer = grammarLayout || completionLayout;
      const shortAnswer = sizedAnswer && q.web_answer_size === 'word';
      const phraseAnswer = sizedAnswer && q.web_answer_size === 'phrase';
      const field = node(audioBlankLayout || shortAnswer ? 'input' : 'textarea', null, 'form-control');
      if (audioBlankLayout || shortAnswer) {
        field.type = 'text';
        field.enterKeyHint = 'done';
        field.addEventListener('keydown', event => {
          const check = screen.querySelector('[data-check]:enabled');
          if (event.key !== 'Enter' || event.isComposing || !check) return;
          event.preventDefault();
          check.focus();
          check.click();
        });
      } else {
        field.rows = q.input === 'long_text' ? 8 : translationLayout ? 3 : phraseAnswer ? 1 : 2;
        if (phraseAnswer) field.classList.add('grammar-phrase-input');
      }
      if (lessonCardLayout) {
        field.id = 'grammar-answer';
        const label = node('label', 'Ваш ответ', 'grammar-answer-label');
        label.htmlFor = field.id;
        box.append(label);
      } else field.setAttribute('aria-label', 'Твой ответ');
      field.autocomplete = 'off'; field.spellcheck = false;
      if (completionLayout) {
        field.setAttribute('autocorrect', 'off');
        field.autocapitalize = 'none';
      }
      field.value = state.answers[q.id] || ''; field.disabled = !!checked;
      field.addEventListener('input', () => set(field.value)); box.append(field);
      if (phraseAnswer && !CSS.supports('field-sizing', 'content')) {
        const resize = () => {
          field.style.height = 'auto';
          field.style.height = field.scrollHeight + (field.offsetHeight - field.clientHeight) + 'px';
        };
        field.addEventListener('input', resize);
        requestAnimationFrame(resize);
      }
    }
    parent.append(box);
  };
  const grammarPrompt = (q, feedback) => {
    const phrase = node('p', q.prompt, 'grammar-prompt');
    const pieces = q.prompt.split(/_{2,}/);
    const answer = feedback?.correct && (feedback.answer_display || feedback.answer)?.trim();
    if (answer && pieces.length === 2) {
      const original = answer.toLocaleLowerCase('en-US');
      const prefix = pieces[0].trim().toLocaleLowerCase('en-US');
      const suffix = pieces[1].trim().replace(/[.!?]$/, '').toLocaleLowerCase('en-US');
      const filled = (!prefix || original.startsWith(prefix)) && (!suffix || original.includes(suffix));
      if (filled && answer.includes(' ')) {
        phrase.textContent = answer;
        const end = suffix ? original.lastIndexOf(suffix) : answer.length;
        const fragment = answer.slice(prefix.length, end).trim();
        if (fragment && prefix && suffix && original.startsWith(prefix + ' ')
            && original.replace(/[.!?]$/, '').trimEnd().endsWith(' ' + suffix)) {
          const start = answer.indexOf(fragment, prefix.length);
          phrase.replaceChildren(document.createTextNode(answer.slice(0, start)),
            node('strong', fragment, 'grammar-prompt__filled'),
            document.createTextNode(answer.slice(start + fragment.length)));
        }
      }
      else phrase.replaceChildren(document.createTextNode(pieces[0]), node('strong', answer, 'grammar-prompt__filled'),
        document.createTextNode(pieces[1]));
    }
    return phrase;
  };
  const completionPrompt = (q, feedback) => {
    const phrase = node('p', q.prompt, 'grammar-prompt');
    phrase.lang = 'en';
    const parts = q.prompt.split(/_{2,}/);
    if (parts.length !== 2) return phrase;
    const answer = feedback?.correct && (feedback.accepted_form || feedback.answer)?.trim();
    const gap = answer ? node('strong', answer, 'grammar-prompt__filled')
      : node('span', null, 'sentence-practice-gap');
    if (!answer) gap.setAttribute('aria-label', 'blank');
    phrase.replaceChildren(document.createTextNode(parts[0]), gap, document.createTextNode(parts[1]));
    return phrase;
  };
  const completionHint = q => {
    const details = node('details', null, 'grammar-question-help sentence-practice-hint');
    const summary = node('summary');
    const label = node('span', null, 'grammar-question-help__label');
    const icon = root.querySelector('[data-sentence-hint-icon]');
    if (icon) label.append(icon.content.cloneNode(true));
    label.append(node('span', 'Подсказка'));
    summary.append(label);
    const status = node('p', null, 'grammar-question-help__body');
    status.setAttribute('role', 'status');
    details.append(summary, status);
    let loaded = false;
    let loading = false;
    details.addEventListener('toggle', async () => {
      if (!details.open || loaded || loading) return;
      loading = true;
      status.textContent = 'Загружаем подсказку…';
      const params = new URLSearchParams({hint: q.id, revision: lesson.content_revision});
      if (coursePractice) params.set('mode', 'course');
      try {
        const value = await request('?' + params);
        if (String(value.account_id) !== root.dataset.account) throw new Error('Аккаунт изменился.');
        status.textContent = value.hint;
        status.lang = 'en';
        loaded = true;
      } catch (_) {
        status.textContent = 'Не удалось открыть подсказку. Закройте и откройте её ещё раз.';
      } finally {
        loading = false;
      }
    });
    return details;
  };
  const sentenceMetrics = (parent, result) => {
    const round = result.web_weighted;
    const total = result.total_count;
    const first = round?.first_correct_count;
    const score = node('div', null, 'sentence-result-overview');
    const presented = window.LessonCompletion.presentScore?.(score, result.score,
      round?.completed === true ? 'С учётом исправлений' : undefined);
    if (presented) parent.append(score);
    if (round?.completed !== true || !Number.isInteger(total) || total <= 0
        || !Number.isInteger(first) || first < 0 || first > total) return presented;

    const firstPass = node('dl', null, 'sentence-result-first');
    firstPass.append(node('dt', 'Верно с первого раза'), node('dd', `${first} из ${total}`));
    if (presented) {
      const caption = score.querySelector('.lesson-result__score p');
      const details = node('div', null, 'sentence-result-score-copy');
      caption.replaceWith(details);
      details.append(caption, firstPass);
    } else {
      score.append(firstPass);
      parent.append(score);
    }
    // A completed weighted round has a verified resolution for every assignment.
    const tiles = node('dl', null, 'sentence-result-tiles');
    for (const [label, value] of [['Заданий решено', `${total} из ${total}`],
      ['Ошибок исправлено', String(total - first)]]) {
      const tile = node('div');
      tile.append(node('dt', label), node('dd', value));
      tiles.append(tile);
    }
    parent.append(tiles);
    return presented;
  };
  const grammarRuleBlocks = (rows, questions) => {
    const templates = questions.map(question => question.prompt.toLowerCase().split(/_{2,}/))
      .filter(parts => parts.length === 2 && parts[0].trim() && parts[1].trim());
    const isExercise = example => templates.some(([left, right]) => example.startsWith(left) && example.endsWith(right));
    const examples = Array.from(grammarReference?.querySelectorAll('.usage-chip .examples-list li') || [],
      item => item.textContent.trim());
    return (rows || []).map(row => {
      const body = (row.body || '').split('\n').map(line => {
        const example = line.split(/\s+[—–]\s+/)[0].trim().toLowerCase();
        if (!isExercise(example)) return line;
        const opening = example.split(/\s+/).slice(0, 2).join(' ') + ' ';
        return examples.find(candidate => {
          const phrase = candidate.split(/\s+[-—–]\s+/)[0].trim().toLowerCase();
          return phrase.startsWith(opening) && !isExercise(phrase) && phrase.includes(' ');
        }) || null;
      }).filter(line => line !== null).join('\n');
      return {...row, body: body.trim() ? body : row.body};
    });
  };
  const grammarRuleExample = (english, translation, highlights) => {
    const item = node('li');
    const example = node('span', null, 'grammar-rule-examples__english');
    example.lang = 'en';
    for (const word of english.split(/(\b[A-Za-z]+\b)/)) {
      example.append(highlights.has(word.toLowerCase()) ? node('strong', word) : document.createTextNode(word));
    }
    item.append(example, node('span', translation, 'grammar-rule-examples__translation'));
    return item;
  };
  const presentGrammarForms = (body, forms) => {
    if (!forms?.length) return;
    const paragraph = body.querySelector('.grammar-question-help__rule > p');
    if (!paragraph) return;
    const notes = [];
    const verbs = new Set(forms.map(row => row.form));
    const examples = node('ul', null, 'grammar-rule-examples');
    for (const line of paragraph.textContent.split('\n')) {
      if (line.trim().toLowerCase() === 'he/she/it + is; you/we/they + are.') continue;
      const example = line.match(/^([A-Za-z].*?)\s+[—–-]\s+([А-Яа-яЁё].*)$/);
      if (!example) { notes.push(line); continue; }
      examples.append(grammarRuleExample(example[1], example[2], verbs));
    }
    paragraph.textContent = notes.join('\n').trim();
    const formula = node('dl', null, 'grammar-rule-formula');
    for (const {pronouns, form} of forms) {
      const row = node('div');
      const subject = node('dt', pronouns.join(' / '));
      subject.lang = 'en';
      const verb = node('dd');
      verb.lang = 'en';
      verb.append(grammarIcon('arrow-right'), node('strong', form));
      row.append(subject, verb);
      formula.append(row);
    }
    paragraph.after(formula);
    if (!paragraph.textContent) paragraph.remove();
    if (examples.childElementCount) formula.after(examples);
  };
  const presentBeNegation = (body, examples) => {
    const rule = node('article', null, 'grammar-question-help__rule');
    const pattern = node('p', null, 'grammar-negation-pattern');
    pattern.append(document.createTextNode('Подлежащее + форма be + '), node('strong', 'not'));
    rule.append(node('h2', 'Как сказать «не»'), pattern);
    if (examples.length) {
      const list = node('ul', null, 'grammar-rule-examples');
      const highlights = new Set(['not']);
      for (const {english, translation} of examples) list.append(grammarRuleExample(english, translation, highlights));
      rule.append(list);
    }
    rule.append(node('p', 'Сокращения: is not → isn’t, are not → aren’t. В I am not сокращается I am: I’m not.',
      'grammar-negation-note'));
    body.append(rule);
  };
  const showCheckedBeNegation = (box, answer) => {
    const line = node('p', null, 'grammar-prompt grammar-verdict__accepted');
    line.lang = 'en';
    for (const fragment of answer.split(/(\b(?:not|isn['’ʼ]?t)\b)/i)) {
      line.append(/^(?:not|isn['’ʼ]?t)$/i.test(fragment) ? node('strong', fragment, 'grammar-prompt__filled')
        : document.createTextNode(fragment));
    }
    box.append(line, node('p', 'Он не устал.', 'grammar-verdict__translation'),
      node('p', 'Для отрицания используем not после is либо сокращённую форму isn’t.'));
  };
  const grammarMetrics = (parent, result, steps, correction) => {
    const weighted = result.web_weighted;
    const total = correction ? correction.first_total_count : result.total_count;
    const first = correction ? correction.first_correct_count : weighted ? weighted.first_correct_count : result.correct_count;
    const hasCounts = Number.isInteger(total) && total > 0 && Number.isInteger(first) && first >= 0 && first <= total;
    const stats = node('section', null, 'grammar-result-stats');
    stats.append(node('h3', 'Итоговый результат'));

    const ratio = hasCounts ? first / total : !weighted && Number.isFinite(result.score) ? result.score / 100 : null;
    if (ratio != null) {
      const percent = new Intl.NumberFormat('ru', {style: 'percent', maximumFractionDigits: 2}).format(ratio);
      const ring = node('div', null, 'lesson-result__ring');
      ring.style.setProperty('--known-ratio', ratio * 100 + '%');
      ring.setAttribute('role', 'img');
      ring.setAttribute('aria-label', (hasCounts ? 'Задания без ошибок: ' : 'Итоговый результат: ') + percent);
      ring.append(node('span', percent));
      const score = node('div', null, 'grammar-result-score');
      score.append(ring);
      if (hasCounts) score.append(node('p', 'Доля заданий без ошибок'));
      stats.append(score);
    }

    if (hasCounts && completedResult(result)) {
      const tiles = node('dl', null, 'grammar-result-stats__tiles');
      for (const [label, value] of [['Заданий решено', `${total} из ${total}`], ['Заданий с ошибками', String(total - first)]]) {
        const tile = node('div');
        tile.append(node('dt', label), node('dd', value));
        tiles.append(tile);
      }
      stats.append(tiles);
    }

    if (weighted && Number.isFinite(result.xp_awarded) && result.xp_awarded > 0) {
      const xp = node('p', null, 'grammar-result-stats__xp');
      xp.append(grammarIcon('bolt'), node('span', 'Получено за урок'), node('strong', `+${result.xp_awarded} XP`));
      stats.append(xp);
    }

    const reviewed = new Set(result.feedback?.map(item => item.id));
    const topics = new Set(steps?.filter(step => step.question_ids?.some(id => reviewed.has(id)))
      .map(step => step.title?.trim()).filter(Boolean));
    if (topics.size) {
      const worked = node('div', null, 'grammar-result-stats__topics');
      const list = node('ul');
      for (const title of topics) {
        const item = node('li');
        item.append(grammarIcon('check'), node('span', title));
        list.append(item);
      }
      worked.append(node('h4', 'Что вы отработали'), list);
      stats.append(worked);
    }
    if (stats.childElementCount > 1) parent.append(stats);
  };
  const advanceRound = round => {
    state.roundId = round.id;
    state.roundView = round;
    state.roundPhase = round.phase;
    state.roundRemaining = round.remaining;
    state.checks = {};
    if (round.result) {
      state.result = round.result;
      rememberResult(state.result);
      return;
    }
    state.index = lesson.questions.findIndex(q => q.id === round.question_id);
    state.intro &&= round.step === 0;
  };
  const nextRoundQuestion = () => {
    const q = lesson.questions[state.index];
    delete state.answers[q.id];
    advanceRound(state.roundView);
    save(); draw();
    screen.scrollIntoView({block: 'start'});
  };
  const checkRoundAnswer = async q => {
    state.roundPending ||= {
      step: state.roundView.step, question_id: q.id, answer: state.answers[q.id]
    };
    screen.querySelector('.practice-answer-input').inert = true;
    save();
    const body = state.roundPending;
    const response = await request('/round-check', {session_token: lesson.session_token, ...body});
    delete state.roundPending;
    state.answers[q.id] = body.answer;
    state.checks[q.id] = response.feedback;
    if (state.roundPhase === 'first') state.first[q.id] = body.answer;
    state.roundView = response.round;
    save();
  };
  const submitCurrentAnswers = async () => {
    const answers = isCorrection() || isFinal() ? state.answers : state.first;
    // Keep the original nonce across timeouts and a full page reload.
    state.pendingSubmission ||= {session_token: lesson.session_token, answers: {...answers}};
    state.pendingLesson ||= lesson;
    save();
    try { state.result = await request('/submit', state.pendingSubmission); }
    catch (error) {
      if (['access_denied','authentication_required'].includes(error.code)) {
        lesson = null; state = null; screen.replaceChildren();
      }
      throw error;
    }
    delete state.pendingSubmission; delete state.pendingLesson;
    rememberResult(state.result);
    if (state.result.correction_pending || state.result.completed || (grammarLayout && completedResult(state.result))) {
      try { draftStorage().removeItem(storageKey); } catch (_) {}
    } else save();
  };
  const drawContent = () => {
    if (readingPassage) readingPassage.hidden = accountInvalid || completedResult(state?.result);
    if (readingHighlight && (readingPassage.hidden || state?.checks?.[lesson?.questions?.[state.index]?.id] !== readingHighlight.feedback)) {
      clearReadingHighlight();
    }
    if (!lesson || !state) return;
    const q = lesson.questions?.[state.index];
    const step = q && !isFinal() && lesson.learning_steps?.find(item => item.question_ids.includes(q.id));
    const unreadStep = !grammarLayout && !completionLayout && step && !state.readSteps.includes(step.id);
    const correctionRule = !grammarLayout && !completionLayout && isCorrection() && lesson.correction?.theory_required && !state.theoryRead;
    const showGrammarTheory = grammarReference && !state.result && (
      !lesson.questions?.length || (!state.grammarTheorySeen && !state.index && !state.readSteps?.length
        && !state.roundView?.step && !isCorrection() && !state.pendingSubmission && !Object.keys(state.answers || {}).length)
    );
    if (grammarReference) {
      grammarReference.hidden = !showGrammarTheory;
      if (!showGrammarTheory) grammarReference.open = false;
      screen.hidden = Boolean(showGrammarTheory);
    }
    if (grammarTheoryConfirm) grammarTheoryConfirm.disabled = busy || !showGrammarTheory;
    if (grammarBar) {
      const total = lesson.questions?.length || 0;
      const showPractice = Boolean(!state.result && !showGrammarTheory && q
        && (grammarLayout || !state.intro && !correctionRule && !unreadStep));
      const showReference = Boolean(grammarReference && !showGrammarTheory && !state.result);
      const positionLabel = grammarBar.querySelector('[data-grammar-position]');
      const track = grammarBar.querySelector('#grammar-progress-track');
      grammarBar.hidden = !showPractice && !showReference;
      grammarBar.classList.toggle('grammar-practice-bar--reference', !showPractice);
      positionLabel.hidden = !showPractice;
      track.hidden = !showPractice;
      if (showPractice) {
        const correcting = state.roundPhase === 'correction';
        const position = Math.min(state.index + 1, total);
        const solved = state.roundView?.solved_count ?? Object.values(state.checks).filter(feedback => feedback.correct).length;
        const percent = Math.round(100 * solved / total);
        positionLabel.textContent = correcting
          ? `Исправление · осталось ${state.roundView?.remaining ?? state.roundRemaining}` : `Задание ${position} из ${total}`;
        track.setAttribute('aria-valuenow', String(percent));
        grammarBar.querySelector('#grammar-progress-fill').style.width = percent + '%';
      }
    }
    resultActions = null;
    if (finalLayout) screen.classList.remove('exam-question');
    screen.replaceChildren();
    if (showGrammarTheory) return;
    if (state.result) {
      const r = state.result, first = lesson.correction;
      const renderer = window.LessonCompletion?.showReceipt;
      const panel = renderer && completedResult(r)
        ? root.querySelector('template[data-practice-result]')?.content.firstElementChild.cloneNode(true)
        : null;
      const summary = panel ? panel.querySelector('[data-result-summary]') : screen;
      const theoryFinished = grammarLayout && completedResult(r) && !r.total_count && r.score == null;
      if (panel) {
        if (retryLayout) panel.classList.add('lesson-result--completion');
        screen.append(panel);
      }
      else screen.append(node('h2', r.correction_pending ? 'Первая попытка сохранена'
        : completedResult(r) ? 'Занятие завершено' : finalLayout ? 'Тест не пройден' : 'Есть что повторить', 'h4'));
      if (finalLayout && !completedResult(r)) summary.append(node('p', `Для зачёта — ${lesson.passing_score}%.`, 'text-secondary'));
      const grammarFinished = grammarLayout && completedResult(r);
      const brandedScored = Boolean(panel && retryLayout && !grammarLayout && !pairLayout);
      const scorePresented = brandedScored && (completionLayout ? sentenceMetrics(summary, r)
        : window.LessonCompletion.presentScore?.(summary, r.score));
      if (grammarFinished && !theoryFinished) {
        grammarMetrics(summary, r, r.web_weighted ? lesson.learning_steps : [], isCorrection() ? first : null);
      } else if (r.web_weighted && !brandedScored) {
        summary.append(node('p', `Итог: ${r.score}%`, 'fs-3 fw-bold practice-reading-result'));
        if (pairLayout && r.units_total != null) {
          summary.append(node('p', `С первого раза: ${r.units_correct} из ${r.units_total} пар`));
          const corrected = r.units_total - r.units_correct;
          if (corrected > 0) summary.append(node('p', `Исправлено пар: ${corrected}`));
        } else {
          summary.append(node('p', `С первого раза: ${r.web_weighted.first_correct_count} из ${r.total_count} · ${Math.trunc(r.web_weighted.first_score)}%`));
          const corrected = r.total_count - r.web_weighted.first_correct_count;
          if (corrected > 0) summary.append(node('p', `Исправлено: ${corrected}`));
        }
      } else if (!brandedScored && readingLayout && !isCorrection() && r.total_count > 0) {
        summary.append(node('p', `Верных ответов: ${r.correct_count}/${r.total_count}`, 'fs-4 fw-bold practice-reading-result'));
      }
      if (!grammarFinished && !scorePresented && !r.web_weighted && r.score != null) summary.append(node('p', (isFinal() ? 'Результат теста: ' : 'Результат первой попытки: ') + Math.trunc(r.score) + '%', 'fs-4 fw-bold'));
      if (theoryFinished) summary.append(node('p', 'Теория изучена', 'fs-5'));
      const units = isCorrection() ? {correct: first.first_units_correct, total: first.first_units_total, label: first.first_unit_label}
        : {correct: r.units_correct, total: r.units_total, label: r.unit_label};
      if (!grammarFinished && !brandedScored && units.total != null && !(pairLayout && r.web_weighted)) {
        const label = dictationLayout && r.web_weighted ? 'Слов верно с первого раза' : units.label;
        summary.append(node('p', `${label}: ${units.correct} из ${units.total}`));
      }
      if (isCorrection() && !grammarFinished && !brandedScored) summary.append(node('p', `Исправлено: ${r.correct_count} из ${r.total_count}. Исходный результат ${Math.trunc(first.first_score)}% сохранён.`));
      if (r.correction_pending) summary.append(node('p', 'В первой попытке были ошибки.'));
      const actions = panel?.querySelector('.lesson-result__actions');
      resultActions = retryLayout && actions ? actions : node('div', null, 'practice-result-actions');
      if (resultActions !== actions) (actions || screen).append(resultActions);
      if (readingLayout && r.correction_pending) {
        screen.append(button('Перейти к исправлению ошибок', () => perform(async () => {
          await load();
          replaceHistoryResult(null);
        }), true));
      } else {
        renderResultActions();
        updateResultPlan();
      }
      if (panel) renderer(panel, {version: 1, ...((!grammarLayout || !r.web_weighted) && {xp_awarded: r.xp_awarded})});
      if (!grammarLayout && !(retryLayout && panel) && (!readingLayout || !completedResult(r)) && !theoryFinished && !r.web_weighted && !r.correction_pending && !isCorrection() && root.dataset.reviewOnly !== 'true') {
        screen.append(button(finalLayout ? 'Повторить тест' : 'Повторить урок', () => perform(async () => {
          if (drafts && !await drafts.acquire()) throw new Error('Занятие открыто в другой вкладке.');
          replaceHistoryResult(null);
          try { draftStorage().removeItem(storageKey); } catch (_) {}
          await load(true);
        })));
      }
      if (!r.feedback?.length) return;
      const review = node('details', null, 'my-3');
      review.append(node('summary', 'Разбор ответов'));
      (panel?.querySelector('[data-result-review]') || screen).append(review);
      let previousTheme;
      r.feedback.forEach(f => {
        if (grammarLayout && lesson.learning_steps?.length) {
          const theme = lesson.learning_steps.find(step => step.question_ids.includes(f.id))?.title;
          if (theme && theme !== previousTheme) review.append(node('h3', theme, 'grammar-review-topic'));
          previousTheme = theme;
        }
        if (readingLayout || r.web_weighted) {
          appendReadingFeedback(review, lesson.questions?.find(q => q.id === f.id), f, {title: f.prompt || 'Ответ к заданию'});
          return;
        }
        const card = node('article', null, 'card card-body my-3');
        const answer = node('p', 'Твой ответ: ' + (f.answer_display || f.answer)); answer.style.whiteSpace = 'pre-wrap';
        card.append(node('h3', f.correct ? 'Верно' : 'Разберём ответ', 'h5'), node('p', f.prompt), answer);
        if (!f.correct) {
          const expected = node('p', 'Образец: ' + f.expected); expected.style.whiteSpace = 'pre-wrap';
          card.append(expected, node('p', f.explanation));
        }
        review.append(card);
      });
      return;
    }
    if (correctionRule) {
      screen.append(node('h2', readingLayout ? 'Перечитай текст перед исправлениями' : 'Повторим правило перед исправлениями', 'h4'));
      if (readingLayout) {
        if (!readingPassage) story(screen);
      } else blocks(screen, lesson.theory);
      screen.append(button(readingLayout ? 'К исправлениям' : 'Правило повторил — к исправлениям', () => { state.theoryRead = true; save(); draw(); }, true)); return;
    }
    if (grammarLayout && !lesson.questions.length) {
      const rule = node('section', null, 'practice-grammar-rule');
      blocks(rule, lesson.theory);
      screen.append(rule, button(state.pendingSubmission ? 'Повторить сохранение' : 'Я понял(а) правило',
        () => perform(submitCurrentAnswers), true));
      return;
    }
    if (!grammarLayout && !completionLayout && !readingPassage && state.intro) {
      screen.append(node('p', isFinal()
        ? `Для зачёта — ${lesson.passing_score}%. Ответь на все вопросы. Ответы можно изменить до отправки. Результат и разбор появятся после завершения теста.`
        : lesson.web_round ? 'Ответь на все вопросы, затем исправь ошибки в этом же уроке. Чем раньше дан верный ответ, тем выше итог.'
        : `Для зачёта — ${lesson.passing_score}%. Ответь на все вопросы. После проверки каждого ответа можно идти дальше. Результат — по первым ответам.`));
      if (lesson.instruction) screen.append(node('p', lesson.instruction)); audio(lesson.audio_url);
      if (readingLayout) story(screen);
      else if (!isFinal()) blocks(screen, lesson.theory);
      screen.append(button(isFinal() ? 'Начать тест' : 'К заданиям', () => { state.intro = false; save(); draw(); }, true)); return;
    }
    if (state.roundPhase === 'ready') {
      screen.append(node('h2', 'Все ошибки исправлены', 'h4'),
        button('К итогу', () => perform(async () => {
          const response = await request('/round-check', {session_token: lesson.session_token,
            step: state.roundView.step, question_id: '', answer: ''});
          advanceRound(response.round); save();
        }), true));
      return;
    }
    if (state.index >= lesson.questions.length) {
      if (readingPreview) {
        const correct = Object.values(state.checks).filter(result => result.correct).length;
        screen.append(node('h2', 'Предпросмотр завершён', 'h4'),
          node('p', `Верных ответов: ${correct} из ${lesson.questions.length}`),
          button('Начать сначала', () => perform(() => load(true)), true));
        return;
      }
      screen.append(node('h2', isFinal() ? 'Проверь ответы перед отправкой' : isCorrection() ? 'Сохраним исправления' : 'Первый круг завершён', 'h4'));
      if (state.pendingSubmission) screen.append(node('p', 'Отправка начата. Пока результат не подтверждён, повторяем ту же попытку без изменения ответов.'));
      lesson.questions.forEach((q, index) => {
        const row = node('article', null, 'card card-body my-3');
        const answer = node('p', q.prompt + '\n' + display(q, isFinal() ? state.answers[q.id] : state.first[q.id] || state.answers[q.id]));
        answer.style.whiteSpace = 'pre-wrap'; row.append(answer);
        if (isFinal() && !state.pendingSubmission) row.append(button('Изменить ответ ' + (index + 1), () => { state.index = index; save(); draw(); }));
        screen.append(row);
      });
      screen.append(button('Сохранить результат', () => perform(submitCurrentAnswers), true)); return;
    }
    if (unreadStep) {
      screen.append(node('h2', step.title, 'h4'));
      blocks(screen, step.theory, step.title);
      screen.append(button('Правило понятно — к практике', () => {
        state.readSteps.push(step.id); save(); draw();
      }, true)); return;
    }
    const questionCard = readingPassage ? node('section', null, 'reading-question-card')
      : lessonCardLayout ? node('section', null, 'grammar-lesson-card') : screen;
    if (completionLayout && (state.roundPhase === 'correction' || isCorrection())) {
      questionCard.append(node('p', 'Исправьте задания, в которых были ошибки.', 'sentence-practice-correction'));
    }
    if (lessonCardLayout) screen.append(questionCard);
    const questionAction = (label, action, next = false) => {
      const control = button(label, action, true);
      if (lessonCardLayout) {
        control.classList.add('grammar-lesson-card__action');
        if (next) control.append(grammarIcon('arrow-right'));
      }
      questionCard.append(control);
      return control;
    };
    const position = node('p', state.roundPhase === 'correction'
      ? `Исправление · осталось заданий: ${state.roundRemaining}`
      : `${isCorrection() ? 'Исправление' : readingPassage ? 'Задание' : 'Вопрос'} ${state.index + 1} из ${lesson.questions.length}`, 'text-secondary');
    if (finalLayout) {
      screen.classList.add('exam-question');
      const track = node('progress');
      track.max = lesson.questions.length;
      track.value = state.index + 1;
      track.setAttribute('aria-hidden', 'true');
      position.className = 'exam-position';
      position.append(track);
    }
    if (readingPassage) {
      const progress = root.querySelector('[data-reading-question]').content.firstElementChild.cloneNode(true);
      progress.querySelector('a').addEventListener('click', event => {
        event.preventDefault();
        jumpToPassage();
      });
      const solved = state.roundView?.solved_count ?? Object.values(state.checks).filter(check => check.correct).length;
      const percentage = Math.round(100 * solved / lesson.questions.length);
      progress.querySelector('[data-reading-question-position]').append(position);
      progress.querySelector('[role="progressbar"]').setAttribute('aria-valuenow', String(percentage));
      progress.querySelector('.llt-lesson-progress__fill').style.width = percentage + '%';
      screen.append(progress, questionCard);
    } else if (!lessonCardLayout) screen.append(position);
    if (finalLayout) {
      if (q.instruction && q.instruction !== 'Выбери ответ') screen.append(node('p', q.instruction, 'text-secondary mb-1'));
      screen.append(node('h2', q.prompt, 'h4 mb-3'));
    } else if (dialogueLayout) {
      screen.append(node('h2', q.instruction, 'h5'));
      const dialogue = node('div', null, 'practice-dialogue');
      for (const line of q.prompt.split('\n').filter(text => text.trim())) {
        dialogue.append(node('p', line, 'practice-dialogue__turn'));
      }
      screen.append(dialogue);
    } else if (lessonCardLayout) {
      const prompt = node('div', null, 'grammar-question-heading');
      prompt.append(node('h2', q.web_instruction || q.instruction, 'grammar-instruction'),
        node('p', q.web_answer_format || '', 'grammar-answer-format'),
        completionLayout ? completionPrompt(q, state.checks[q.id]) : grammarPrompt(q, state.checks[q.id]));
      questionCard.append(prompt);
    } else {
      questionCard.append(node('h2', readingPassage && readingBoolean(q) ? 'Верно или неверно?' : q.instruction, 'h5'),
        node('p', q.prompt, 'fs-4 fw-bold'));
    }
    if (q.context) questionCard.append(node('p', q.context));
    const recording = q.audio_url || lesson.audio_url;
    if (recording) audio(recording, questionCard);
    else if (listeningLayout || audioBlankLayout) screen.append(node('p', 'К этому вопросу нет аудиозаписи.', 'text-secondary'));
    if (q.image_url) { const img = node('img'); img.src = q.image_url; img.alt = 'Иллюстрация к заданию'; img.className = 'img-fluid my-3'; questionCard.append(img); }
    if (q.video_url || lesson.video_url) { const video = node('video'); video.controls = true; video.src = q.video_url || lesson.video_url; video.className = 'w-100 my-3'; questionCard.append(video); }
    const feedback = state.checks[q.id];
    const beNegation = grammarLayout && Array.isArray(q.web_be_negation);
    const negativeAnswer = beNegation && feedback?.correct ? (feedback.answer_display || feedback.answer || '').trim() : '';
    const showNegativeAnswer = /^(he is not tired|he isnt tired)$/.test(
      negativeAnswer.toLowerCase().replace(/ʼ|\p{P}/gu, '').replace(/\s+/g, ' '));
    if (!isFinal() && !showNegativeAnswer && q.translation && lesson.support_mode === 'inline') questionCard.append(node('p', q.translation, 'text-secondary'));
    if (!isFinal() && !showNegativeAnswer && q.translation && lesson.support_mode === 'toggle') {
      const translation = node('details', null, 'my-2'); translation.append(node('summary', 'Показать перевод'), node('p', q.translation)); questionCard.append(translation);
    }
    let reference = readingPassage;
    if (!reference && ['reading','text','listening_immersion_quiz'].includes(lesson.type) && lesson.theory?.length) {
      reference = node('details', null, 'my-3');
      reference.id = 'practice-lesson-text';
      reference.append(node('summary', 'Текст урока'));
      if (readingLayout) story(reference);
      else blocks(reference, lesson.theory);
      screen.append(reference);
    }
    const helpBlocks = completionLayout || q.theory_help?.length ? q.theory_help : (grammarLayout && step?.theory) || lesson.theory;
    if (!isFinal() && (!readingLayout || q.theory_help?.length)
        && (grammarLayout || completionLayout || ['inline', 'toggle'].includes(lesson.support_mode)) && (beNegation || helpBlocks?.length)) {
      const details = node('details', null, lessonCardLayout ? 'grammar-question-help' : 'my-3');
      const summary = node('summary');
      if (lessonCardLayout) {
        const label = node('span', null, 'grammar-question-help__label');
        label.append(grammarIcon('book-open'), document.createTextNode('Правило к заданию'));
        summary.append(label);
        const body = node('div', null, 'grammar-question-help__body');
        if (beNegation) {
          presentBeNegation(body, q.web_be_negation);
        } else {
          blocks(body, grammarLayout ? grammarRuleBlocks(helpBlocks, [q]) : helpBlocks,
            'Правило к заданию', 'grammar-question-help__rule');
          if (grammarLayout) presentGrammarForms(body, q.web_grammar_forms);
        }
        details.append(summary, body);
      } else {
        summary.textContent = 'Правило к заданию';
        details.append(summary);
        blocks(details, helpBlocks);
      }
      questionCard.append(details);
    }
    const help = state.help[q.id] || q.correction_help;
    if (!isFinal() && help?.hint && (!readingLayout || !state.checks[q.id])) questionCard.append(node('p', help.hint, 'text-secondary'));
    if (completionLayout && q.web_has_hint && !feedback) questionCard.append(completionHint(q));
    input(q, questionCard);
    if (isFinal()) {
      const next = button(state.index === lesson.questions.length - 1 ? 'К проверке ответов' : 'Дальше', () => {
        state.index += 1; save(); draw(); screen.scrollIntoView({block: 'start'});
      }, true);
      next.dataset.check = 'true'; next.disabled = busy || !accepted(q); screen.append(next);
      if (state.index > 0) screen.append(button('Предыдущий вопрос', () => { state.index -= 1; save(); draw(); }));
      return;
    }
    if (feedback) {
      if (lessonCardLayout) {
        const correcting = state.roundPhase === 'correction' || isCorrection();
        const acceptedTypo = completionLayout && feedback.correct && feedback.accepted_typo;
        const box = answerVerdict(feedback.correct,
          feedback.correct ? (correcting ? 'Ошибка исправлена!' : acceptedTypo ? 'Ответ принят!' : 'Верно!') : 'Пока неверно');
        if (!feedback.correct && feedback.expected) {
          if (completionLayout) {
            box.append(node('p', 'Верный ответ: ' + feedback.expected));
          } else if (q.prompt.split(/_{2,}/).length === 2 && !feedback.expected.includes(' / ') && /[a-z]/i.test(feedback.expected)) {
            box.append(node('p', 'Верная фраза', 'grammar-verdict__label'),
              grammarPrompt(q, {correct: true, answer: feedback.expected}));
          } else box.append(node('p', 'Верный ответ: ' + (quizLayout ? readingAnswerLabel(q, feedback.expected) : feedback.expected)));
        }
        if (showNegativeAnswer) {
          showCheckedBeNegation(box, negativeAnswer);
        } else {
          if (feedback.explanation && feedback.explanation !== feedback.expected
              && (!completionLayout || feedback.explanation !== 'Сравни свой ответ с образцом: ' + feedback.expected)) box.append(node('p', feedback.explanation));
          if (grammarLayout && q.translation && !['inline', 'toggle'].includes(lesson.support_mode)) box.append(node('p', q.translation));
        }
        if (!feedback.correct && !correcting && lesson.web_round) box.append(node('p', 'К этому заданию вернёмся после первого круга.'));
        dispute(box, q, feedback);
        questionCard.append(box);
        if (acceptedTypo) {
          const spelling = node('aside', null, 'sentence-practice-spelling');
          spelling.append(node('strong', 'Обратите внимание на написание'),
            node('p', `${feedback.answer} → ${feedback.accepted_form}`));
          questionCard.append(spelling);
        }
      } else if (compactLayout || completionLayout || audioBlankLayout || dictationLayout || orderingLayout || translationLayout) {
        appendReadingFeedback(questionCard, q, feedback, {reference});
      } else {
        const box = node('div', null, feedback.correct ? 'alert alert-success' : 'alert alert-warning');
        box.setAttribute('role', 'status');
        box.append(node('h3', feedback.correct ? 'Верно' : 'Разберём ответ', 'h5'));
        if (!feedback.correct) { if (!isCorrection()) box.append(node('p', 'Образец: ' + feedback.expected)); box.append(node('p', feedback.explanation)); }
        dispute(box, q, feedback);
        screen.append(box);
      }
      if (lesson.web_round) {
        const label = state.roundView.result ? 'К итогу'
          : state.roundPhase === 'first' && state.roundView.phase === 'correction' ? 'К исправлениям' : 'Дальше';
        questionAction(label, nextRoundQuestion, true);
      } else if ((isCorrection() || root.dataset.reviewOnly === 'true') && !feedback.correct) {
        questionAction('Попробовать ещё раз', () => { delete state.checks[q.id]; delete state.fragments[q.id]; if (help?.segments?.length) state.answers[q.id] = help.segments.map(s => s.text).join(' '); save(); draw(); });
      } else questionAction('Дальше', () => { state.index += 1; save(); draw(); screen.scrollIntoView({block: 'start'}); }, true);
      // Keep the next action above the site's fixed mobile navigation.
      const action = questionCard.lastElementChild;
      const clearFeedbackOnMobile = (completionLayout || readingPassage) && window.innerWidth <= 768;
      action.style.scrollMarginBottom = clearFeedbackOnMobile
        ? 'calc(9rem + env(safe-area-inset-bottom))' : 'calc(6rem + env(safe-area-inset-bottom))';
      action.scrollIntoView(clearFeedbackOnMobile ? {block: 'end', behavior: 'instant'} : {block: 'nearest'});
    } else {
      const check = questionAction('Проверить ответ', () => perform(async () => {
        if (lesson.web_round) return checkRoundAnswer(q);
        const body = {session_token: lesson.session_token, question_id: q.id, answer: state.answers[q.id]};
        if (isCorrection()) body.help_level = Math.min(3, (state.levels[q.id] || 0) + 1);
        const response = await request('/check', body); const f = response.feedback;
        state.checks[q.id] = f;
        if (!(q.id in state.first)) state.first[q.id] = state.answers[q.id];
        if (f.correction_help) state.help[q.id] = f.correction_help;
        if (isCorrection() && !f.correct) state.levels[q.id] = Math.min(3, (state.levels[q.id] || 0) + 1);
        save();
      }));
      check.dataset.check = 'true'; check.disabled = busy || !accepted(q);
    }
  };
  const draw = () => {
    const restoreFocus = focusAfterDraw || screen.contains(document.activeElement);
    drawContent(); focusAfterDraw = false;
    updateStorageWarning();
    if (lesson && state?.previousRevision && !accountInvalid) {
      const previous = state.previousRevision;
      const details = node('details', null, 'card card-body my-3');
      details.append(node('summary', 'Предыдущие ответы к обновлённому материалу'));
      details.append(node('p', 'Материал изменился. Эти ответы сохранены отдельно и не отправляются в новой попытке.'));
      Object.entries(previous.answers || {}).forEach(([id, answer]) => {
        const question = (previous.questions || []).find(q => q.id === id);
        const text = node('p', (question?.prompt || 'Ответ ' + id) + '\n' + (question ? display(question, answer) : answer));
        text.style.whiteSpace = 'pre-wrap'; details.append(text);
      });
      screen.append(details);
    }
    if (restoreFocus) {
      const target = !errorBox.hidden ? errorBox : screen.querySelector('[role="status"] h3') || screen.querySelector('h2') || screen.firstElementChild;
      if (target) { target.tabIndex = -1; target.focus({preventScroll: true}); }
    }
  };
  const clearGrammarPracticeRequest = () => {
    grammarPracticeRequested = false;
    if (practicePageUrl?.hash === grammarPracticeHash) {
      practicePageUrl.hash = '';
      window.history.replaceState(window.history.state, '', practicePageUrl);
    }
  };
  const openGrammarPractice = async () => {
    state.grammarTheorySeen = true;
    focusAfterDraw = true;
    if (!lesson.questions.length) await submitCurrentAnswers();
    else save();
    clearGrammarPracticeRequest();
  };
  const load = async (fresh = false) => {
    let expiredDraft;
    const memoryDraft = state;
    const newPracticeAttempt = retryLayout && !grammarLayout && retryRequested;
    if (!fresh && !newPracticeAttempt) {
      // If storage is blocked, the in-memory outbox still owns the original
      // nonce. Refresh must retry it before asking for another document.
      let key = storageKey, pending = state?.pendingSubmission ? state : null;
      if (!pending) { key = stored(activeKey); try { pending = JSON.parse(stored(key)); } catch (_) {} }
      if (pending?.pendingSubmission && pending.pendingLesson) {
        lesson = pending.pendingLesson; state = pending; storageKey = key;
        try {
          state.result = await request('/submit', state.pendingSubmission);
          delete state.pendingSubmission; delete state.pendingLesson;
          rememberResult(state.result);
          try { draftStorage().removeItem(storageKey); } catch (_) {}
          clearGrammarPracticeRequest();
          finishRetry();
          draw(); return;
        } catch (error) {
          if (error.code === 'lesson_changed') {
            expiredDraft = pending;
            // A changed authored revision cannot reuse checked answers. Keep
            // the old draft separately and let Refresh open the current copy.
            try {
              draftStorage().setItem(storageKey + ':expired:' + Date.now(), JSON.stringify(state));
              draftStorage().removeItem(storageKey); draftStorage().removeItem(activeKey);
            } catch (_) {}
          } else {
            if (['access_denied','authentication_required'].includes(error.code)) {
              lesson = null; state = null; screen.replaceChildren();
            }
            throw error;
          }
        }
      }
    }
    const firstDraftKey = draftPrefix + 'first';
    let browserFirst;
    try { browserFirst = JSON.parse(stored(firstDraftKey)); } catch (_) {}
    const existing = state?.roundId ? state : browserFirst;
    const legacy = !newPracticeAttempt && existing && !existing.roundId && (
      Object.keys(existing.answers || {}).length || Object.keys(existing.checks || {}).length
    );
    const params = coursePractice ? ['mode=course'] : [];
    if (retryRequested) params.push('retry=true');
    if (root.dataset.weightedPractice === 'true' && root.dataset.reviewOnly !== 'true' && !legacy) {
      params.push('weighted=1');
      if (!fresh && existing?.roundId) params.push('round=' + encodeURIComponent(existing.roundId));
    }
    const document = root.dataset.startId
      ? await request('/start', {item_id: root.dataset.startId, request_id: root.dataset.requestId})
      : await request(params.length ? '?' + params.join('&') : '');
    if (String(document.account_id) !== root.dataset.account) {
      const error = new Error('Аккаунт изменился. Открой план заново.');
      error.code = 'access_denied'; throw error;
    }
    lesson = document.lesson;
    const goal = root.querySelector('#practice-goal');
    if (goal) { goal.textContent = lesson.learning_goal ? 'Цель: ' + lesson.learning_goal : ''; goal.hidden = !lesson.learning_goal; }
    const attempt = lesson.correction?.attempt_id || 'first';
    storageKey = draftPrefix + attempt;
    const revision = lesson.content_revision || JSON.stringify(lesson.questions);
    let draft; try { draft = JSON.parse(stored(storageKey)); } catch (_) {}
    if (!draft && !fresh && coursePractice && !retryRequested) {
      // Pre-upgrade browser drafts came from the plan-gated editor. Copy
      // input, but replay any signed pending submission only in that mode.
      let previous; try { previous = JSON.parse(stored(lessonKey + attempt)); } catch (_) {}
      if (!previous?.pendingSubmission) draft = previous;
    }
    if (!draft && !fresh && !browserDraftAvailable && !expiredDraft) draft = memoryDraft;
    const compatibleDraft = draft?.revision === revision && (!draft.lessonType || draft.lessonType === lesson.type)
      // This editor did not previously support finals. An untyped legacy
      // draft cannot be carried into an assessment without feedback.
      && (!isFinal() || draft.lessonType === 'final_test');
    const previous = expiredDraft || (!fresh && draft && !compatibleDraft ? draft : null);
    if (previous && !expiredDraft) {
      try { draftStorage().setItem(storageKey + ':expired:' + Date.now(), JSON.stringify(previous)); } catch (_) { browserDraftAvailable = false; }
    }
    // A stored receipt can identify a server round but has no editable state.
    const editableDraft = (!retryLayout || draft?.answers) && (!newPracticeAttempt || draft?.roundId);
    state = !fresh && !expiredDraft && compatibleDraft && !draft.result && editableDraft ? draft : {
      revision, lessonType: lesson.type, index: 0, answers: {...(isFinal() && !fresh && !newPracticeAttempt ? lesson.resume_answers : lesson.correction?.previous_answers || {})}, first: {}, checks: {},
      help: {}, fragments: {}, levels: {}, readSteps: [], theoryRead: false,
      intro: !grammarLayout && !completionLayout && !readingPassage && !isCorrection() && (isFinal() || !(lesson.learning_steps || []).length),
      previousRevision: previous ? {questions: previous.draftQuestions || [], answers: {...previous.first, ...previous.answers}}
        : !fresh ? draft?.previousRevision : undefined
    };
    if (lesson.web_round) {
      const round = lesson.web_round;
      const sameCursor = state.roundId === round.id && state.roundView?.step === round.step
        && state.roundView?.question_id === round.question_id && state.roundView?.phase === round.phase;
      if (!sameCursor) {
        const safeUnsent = !newPracticeAttempt && round.step === 0 && state.roundView?.step === 0;
        delete state.roundPending;
        if (!safeUnsent) state.answers = {};
        advanceRound(round);
      } else if (round.result && !state.checks[lesson.questions[state.index]?.id]) {
        advanceRound(round);
      }
    }
    state.lessonType = lesson.type;
    state.draftQuestions ||= lesson.questions.map(q => ({id: q.id, input: q.input, prompt: q.prompt, options: q.options, left_options: q.left_options}));
    if (isFinal() && !draft && !fresh && !newPracticeAttempt && lesson.resume_answers && Object.keys(lesson.resume_answers).length) {
      const firstOpen = lesson.questions.findIndex(q => !state.answers[q.id]);
      state.index = firstOpen < 0 ? lesson.questions.length : firstOpen; state.intro = false;
    }
    if (grammarPracticeRequested && grammarReference && !state.result && lesson.questions.length) {
      await openGrammarPractice();
    } else {
      clearGrammarPracticeRequest();
      save(); draw();
    }
    finishRetry();
  };
  refreshButton = button('Повторить загрузку', () => openEditor());
  refreshButton.hidden = true;
  root.append(refreshButton);
  grammarReference?.querySelectorAll('[data-grammar-practice-link]').forEach(link => {
    link.addEventListener('click', event => {
      event.preventDefault();
      if (!lesson || !state) {
        grammarPracticeRequested = true;
        practicePageUrl.hash = grammarPracticeHash;
        window.history.replaceState(window.history.state, '', practicePageUrl);
        return;
      }
      perform(openGrammarPractice).then(() => {
        if (!screen.hidden && !state?.result) screen.scrollIntoView({block: 'start'});
      });
    });
  });
  grammarTheoryConfirm?.addEventListener('click', () => perform(openGrammarPractice));
  let opening = false;
  const openEditor = async (fromHistory = false) => {
    if (opening || accountInvalid || busy) return;
    if (fromHistory && state?.result && !readHistoryResult() && !grammarLayout) { await updateResultPlan(true); return; }
    opening = true;
    let keepEditorLocked = false;
    try {
      await perform(async () => {
        if (retryRequested) replaceHistoryResult(null);
        else if (await restoreHistoryResult()) return;
        if (drafts && !await drafts.acquire()) {
          lesson = null; state = null; screen.replaceChildren();
          screen.append(node('h2', 'Занятие открыто в другой вкладке', 'h4'));
          screen.append(node('p', 'Продолжи там или закрой ту вкладку, затем нажми «Продолжить здесь». Это защищает ответы от перезаписи.'));
          screen.append(button('Продолжить здесь', () => openEditor(), true));
          keepEditorLocked = true;
          return;
        }
        await load();
      });
    } finally {
      opening = false;
      if (keepEditorLocked) {
        refreshButton.disabled = true;
        screen.querySelector('button').disabled = false;
      }
    }
  };
  window.addEventListener('pagehide', () => { if (drafts) drafts.close(); });
  window.addEventListener('pageshow', event => { if (event.persisted) openEditor(true); });
  window.addEventListener('focus', () => { if (state?.result) updateResultPlan(true); });
  openEditor();
})();
