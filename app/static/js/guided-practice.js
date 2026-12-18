/* Server-owned first attempt and assisted corrections. No answers are graded here. */
(() => {
  'use strict';
  const root = document.getElementById('guided-practice');
  if (!root) return;
  // A page without its own exit (placement review) must not resolve "undefined" against its own URL.
  const resultExit = root.dataset.resultExit || '/dashboard';
  const screen = root.querySelector('#practice-screen');
  const errorBox = root.querySelector('#practice-error');
  const storageWarning = root.querySelector('#practice-storage-warning');
  const endpoint = root.dataset.endpoint;
  const previewDocument = root.querySelector('#lesson-preview-document');
  let requestId = root.dataset.requestId;
  const readingPreview = root.dataset.readingPreview === 'true';
  const errorReview = root.dataset.errorReview === 'true';
  const coursePractice = root.dataset.coursePractice === 'true';
  const readingLayout = root.dataset.readingLayout === 'true';
  const readingPassage = readingLayout ? root.querySelector('.reading-passage') : null;
  const listeningLayout = root.dataset.listeningLayout === 'true';
  const grammarLayout = root.dataset.grammarLayout === 'true';
  const quizLayout = root.dataset.quizLayout === 'true';
  const pairLayout = root.dataset.pairLayout === 'true';
  const completionLayout = root.dataset.completionLayout === 'true';
  const quizFamily = root.dataset.quizFamily === 'true';
  const audioBlankLayout = root.dataset.audioBlankLayout === 'true';
  const dictationLayout = root.dataset.dictationLayout === 'true';
  const translationLayout = root.dataset.translationLayout === 'true';
  const discretePractice = audioBlankLayout || dictationLayout || translationLayout;
  const lessonCardLayout = grammarLayout || quizLayout || completionLayout || quizFamily || audioBlankLayout || translationLayout;
  const listenedRecordings = new Set();
  let practiceAudio;
  const orderingLayout = root.dataset.orderingLayout === 'true';
  const dialogueLayout = root.dataset.dialogueLayout === 'true';
  const translationQuizLayout = root.dataset.translationQuizLayout === 'true';
  const translationPractice = translationLayout || translationQuizLayout;
  const compactLayout = readingLayout || listeningLayout || dialogueLayout || translationQuizLayout;
  const finalLayout = root.dataset.finalLayout === 'true';
  let examHistory, examHistoryReturn, refreshExamProgress, examReviewFocus, examOutdatedDraft, examDraftArchives = [];
  const examAttempt = () => new URL(location.href).searchParams.get('attempt');
  const compactHeader = compactLayout || finalLayout;
  const grammarReference = root.querySelector('[data-grammar-reference]');
  const grammarTheoryConfirm = grammarReference?.querySelector('[data-grammar-theory-confirm]');
  const grammarBar = root.querySelector('[data-grammar-practice-bar]');
  const drafts = !previewDocument && !readingPreview && window.LLTPracticeDrafts ? new window.LLTPracticeDrafts.Store(window, root.dataset.account, root.dataset.lesson) : null;
  const draftStorage = () => drafts || window.sessionStorage;
  const lessonKey = `llt:practice:${root.dataset.account}:${root.dataset.lesson}:`;
  const draftPrefix = coursePractice ? lessonKey + 'course:' : lessonKey;
  const activeKey = draftPrefix + 'active';
  const examDraftArchiveKey = draftPrefix + 'final-archives';
  let lesson, state, busy = false, accountInvalid = false, storageKey, refreshButton, focusAfterDraw = false;
  const lessonText = (russian, english) => lesson?.explanation_locale === 'en' ? english : russian;
  let browserDraftAvailable = true, storageReadable = true, unloadGuarded = false;
  let resultPlan, resultActions, quizPlayer;
  let quizSpeed = 100, quizDraftTimer;
  let quizDraftWrite = Promise.resolve(), quizDraftGeneration = 0;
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
    box.append(body);
    if (row.audio_url) audio(row.audio_url, box);
    for (const example of row.examples || []) {
      if (example.audio_url) audio(example.audio_url, box);
    }
    parent.append(box);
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
      if (row.audio_url) audio(row.audio_url, section);
      if (row.translation) {
        const translation = node('details', null, 'mb-2');
        translation.append(node('summary', (window.I18N?.guided_practice_show_translation || "Показать перевод")), node('p', row.translation));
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
      const durableNote = grammarLayout || completionLayout ? (window.I18N?.guided_practice_the_blacklist_is_stored_in_this || "Черновик сохраняется в этом браузере.") : coursePractice
          ? (window.I18N?.guided_practice_this_is_stored_in_this_browser || "Черновик сохраняется в этом браузере. Чтобы продолжить, снова открой урок в модуле.")
          : (window.I18N?.guided_practice_you_can_close_the_tab_and || "Черновик сохраняется в этом браузере. Можно закрыть вкладку и продолжить через план дня.");
      note.textContent = warn ? (window.I18N?.guided_practice_current_changes_remain_only_in_this || "Текущие изменения остаются только в этой вкладке.") : drafts?.durable ? durableNote
        : grammarLayout || completionLayout ? (window.I18N?.guided_practice_the_black_is_only_kept_in || "Черновик сохраняется только в этой вкладке.")
          : (window.I18N?.guided_practice_the_blackjack_is_only_kept_in || "Черновик сохраняется только в этой вкладке. Чтобы продолжить позже, оставь её открытой.");
    }
    if (storageWarning) {
      storageWarning.hidden = !warn;
      storageWarning.textContent = state?.pendingSubmission
        ? (window.I18N?.guided_practice_the_result_could_be_saved_on || "Результат мог сохраниться на сервере. Черновик не записан в браузере. Не закрывай вкладку; повтори отправку здесь — будет использована та же попытка.")
        : (window.I18N?.guided_practice_answers_remain_in_this_folder_don || "Не удалось записать черновик в браузере. Ответы остаются в этой вкладке; не закрывай и не обновляй её до завершения.");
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
    if (previewDocument || readingPreview) return;
    try {
      const storedState = state.roundView?.result
        ? {revision: state.revision, lessonType: state.lessonType, roundId: state.roundId,
          ...(state.dictationReviewPending ? {dictationReviewPending: true} : {})}
        : state;
      draftStorage().setItem(storageKey, JSON.stringify(storedState));
      draftStorage().setItem(activeKey, storageKey);
      browserDraftAvailable = storageReadable;
    } catch (_) { browserDraftAvailable = false; }
    updateStorageWarning();
  };
  const retryNotice = () => !state || !Object.keys(state.answers || {}).length ? (window.I18N?.guided_practice_try_again || "Попробуй ещё раз.")
    : browserDraftAvailable ? (window.I18N?.guided_practice_the_answers_are_preserved_try_again || "Ответы сохранены — попробуй ещё раз.") : (window.I18N?.guided_practice_the_answers_remain_in_this_folder || "Ответы остались в этой вкладке. Не закрывай её и попробуй ещё раз.");
  const cancelQuizDraft = () => {
    clearTimeout(quizDraftTimer);
    quizDraftGeneration += 1;
  };
  const perform = async action => {
    if (busy) return;
    cancelQuizDraft();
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
      refreshButton.hidden = (quizFamily && !!lesson) || accountInvalid || ['lesson_locked', 'plan_paused'].includes(error.code);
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
    }); } catch (_) { throw new Error((window.I18N?.guided_practice_the_connection_was_broken || "Связь прервалась.") + " " + retryNotice()); }
    if (response.redirected || response.status === 401) {
      const error = new Error((window.I18N?.guided_practice_the_session_is_over_enter_the || "Сессия завершилась. Войди в аккаунт заново."));
      error.code = 'authentication_required'; throw error;
    }
    let value;
    try { value = await response.json(); } catch (_) {
      const error = new Error(response.status === 400 ? (window.I18N?.guided_practice_the_session_has_changed_open_the || "Сессия изменилась. Открой план заново.")
        : (window.I18N?.guided_practice_the_server_is_temporarily_unavailable || "Сервер временно недоступен.") + " " + retryNotice());
      if (response.status === 400) error.code = 'authentication_required';
      throw error;
    }
    if (!response.ok || value.success === false) {
      const messages = {lesson_changed: (window.I18N?.guided_practice_the_material_or_attempt_has_changed || "Материал или попытка изменились. Открой актуальное задание."),
        edition_unavailable: (window.I18N?.guided_practice_i_could_not_open_the_saved || "Не удалось открыть сохранённую версию. Повторите загрузку теста."),
        lesson_locked: coursePractice
          ? (window.I18N?.guided_practice_this_lesson_is_not_yet_available || "Этот урок пока недоступен. Проверь предыдущие уроки и условия доступа в модуле.")
          : (window.I18N?.guided_practice_finalize_the_previous_step_of_the || "Сначала заверши предыдущий шаг плана."),
        invalid_input: (window.I18N?.guided_practice_check_that_the_answer_is_full || "Проверь, что ответ заполнен полностью."),
        attempts_exhausted: (window.I18N?.guided_practice_the_limit_of_unrecognition_will_be || "Достигнут лимит незачётов. История и разбор остаются доступны."),
        exam_submission_conflict: (window.I18N?.guided_practice_this_attempt_has_already_been_sent || "Эта попытка уже отправлена с другими ответами."),
        exam_variant_already_reported: (window.I18N?.guided_practice_this_option_is_already_sent_to || "Этот вариант уже отправлен на рассмотрение из другой попытки. Откройте её в истории."),
        quiz_audio_required: (window.I18N?.guided_practice_listen_to_the_record_and_check || "Прослушайте запись целиком и проверьте ответ ещё раз."),
        quiz_audio_unavailable: (window.I18N?.guided_practice_the_recording_is_temporarily_unavailable_try || "Запись временно недоступна. Попробуйте загрузить её ещё раз."),
        round_step_changed: (window.I18N?.guided_practice_the_attempt_has_progressed_update_the || "Попытка уже продвинулась. Обнови задание, чтобы продолжить."),
        plan_paused: (window.I18N?.guided_practice_return_to_the_plan_of_the || "План на паузе. Вернись к плану дня, чтобы продолжить."),
        authentication_required: (window.I18N?.guided_practice_the_session_is_over_enter_the || "Сессия завершилась. Войди в аккаунт заново."),
        unsupported_lesson: (window.I18N?.guided_practice_return_to_the_schedule_or_try || "Материал пока недоступен. Вернись к плану дня или попробуй открыть задание позже."),
        access_denied: (window.I18N?.guided_practice_the_account_has_changed_open_the || "Аккаунт изменился. Открой план заново."), rate_limit_exceeded: (window.I18N?.guided_practice_too_many_requests_try_a_little || "Слишком много запросов. Попробуй немного позже.")};
      const error = new Error(messages[value.error] || (window.I18N?.guided_practice_i_could_not_keep_the_answer || "Не удалось сохранить ответ. Попробуй ещё раз."));
      error.code = value.error; error.retryAfter = value.retry_after; throw error;
    }
    return value;
  };
  const request = (suffix = '', body, signal) => fetchJson(endpoint + suffix, body, signal);
  const newRequestId = () => {
    const crypto = window.crypto;
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  };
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
      const error = new Error((window.I18N?.guided_practice_the_account_has_changed_open_the || "Аккаунт изменился. Открой план заново."));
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
    const retry = node('a', dictationLayout ? (window.I18N?.guided_practice_the_dictator_again || "Пройти диктант ещё раз") : (window.I18N?.retry_full_lesson || "Пройти урок ещё раз"), 'lesson-result__return');
    const url = new URL(root.dataset.practiceRetryUrl || root.dataset.grammarRetryUrl, window.location.origin);
    if (!coursePractice) {
      url.searchParams.set('from', 'linear_plan');
      const slot = practicePageUrl.searchParams.get('slot');
      if (slot) url.searchParams.set('slot', slot);
    }
    retry.href = url;
    controls.append(retry);
  };
  const nextLessonIcon = key => audioBlankLayout && key
    ? [...root.querySelectorAll('template[data-answer-review-next-icon]')]
      .find(template => template.dataset.answerReviewNextIcon === key)?.content.firstElementChild.cloneNode(true)
    : null;
  const renderResultActions = () => {
    if (!resultActions || !state?.result) return;
    const brandedReceipt = retryLayout && resultActions.classList.contains('lesson-result__actions');
    const exitHref = resultExit;
    if (coursePractice) {
      resultActions.replaceChildren();
      if (completedResult(state.result) && root.dataset.courseNext) {
        const next = node('a', (window.I18N?.next_lesson || "Следующий урок"), brandedReceipt ? 'lesson-result__primary' : 'btn btn-primary me-2');
        next.href = root.dataset.courseNext;
        resultActions.append(next);
        window.LessonCompletion?.presentNext?.(next, root.dataset.courseNextTitle, Number(root.dataset.courseNextNumber) || null,
          false, nextLessonIcon(root.dataset.courseNextIcon));
      }
      if (brandedReceipt || !compactLayout || (readingLayout && resultActions.closest('.lesson-result') && !resultActions.childElementCount)) {
        const back = brandedReceipt ? node('a', (window.I18N?.back_to_lessons || "К списку уроков"), 'lesson-result__return')
          : node('a', (window.I18N?.guided_practice_lessons_of_the_module || "К урокам модуля"), 'btn btn-outline-secondary');
        back.href = exitHref;
        resultActions.append(back);
      }
      if (!finalLayout && retryLayout && brandedReceipt && completedResult(state.result)) appendPracticeRetry(resultActions);
      return;
    }
    const plan = resultPlan?.result === state.result ? resultPlan : {};
    const showNext = plan.status === 'next' && typeof plan.title === 'string' && plan.title.trim()
      && typeof plan.url === 'string' && plan.url.startsWith('/') && !plan.url.startsWith('//')
      && !plan.url.includes('\\');
    const focused = resultActions.contains(document.activeElement);
    resultActions.replaceChildren();
    const copy = {
      loading: (window.I18N?.guided_practice_let_s_clarify_the_next_step || "Уточняем следующий шаг плана…"),
      secured: (window.I18N?.guided_practice_the_plan_for_today_is_done || "План на сегодня выполнен. Можно отдохнуть."),
      paused: (window.I18N?.guided_practice_planning_on_a_break_to_continue || "План на паузе. Чтобы продолжить, открой план дня."),
      day_changed: (window.I18N?.guided_practice_start_a_new_school_day_open || "Начался новый учебный день. Открой актуальный план."),
      unavailable: (window.I18N?.guided_practice_the_next_step_can_be_seen || "Не удалось обновить план. Следующий шаг можно посмотреть в плане дня.")
    };
    if (!showNext && copy[plan.status]) resultActions.append(node('p', copy[plan.status], 'mb-1'));
    const controls = brandedReceipt ? resultActions : node('div', null, 'd-flex flex-wrap gap-2 my-3');
    if (showNext) {
      const presentNext = window.LessonCompletion?.presentNext;
      const next = node('a', presentNext ? (window.I18N?.continue_plan || "Дальше по плану") : plan.title, brandedReceipt ? 'lesson-result__primary' : 'btn btn-primary');
      next.href = plan.url; controls.append(next);
      presentNext?.(next, plan.title, null, true, nextLessonIcon(plan.icon));
    }
    if (brandedReceipt || !compactLayout || !showNext) {
      const exitStyle = brandedReceipt
        ? (showNext ? 'lesson-result__return' : 'lesson-result__primary')
        : (showNext ? 'btn btn-outline-secondary' : 'btn btn-primary');
      const exit = node('a', (window.I18N?.back_to_daily_plan || "К плану дня"), exitStyle);
      exit.href = exitHref; controls.append(exit);
    }
    if (!finalLayout && retryLayout && brandedReceipt && completedResult(state.result)) appendPracticeRetry(controls);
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
      const plan = await fetchJson(root.dataset.resultPlan + '?result_day=' + encodeURIComponent(lesson.study_day)
        + (audioBlankLayout ? '&lesson_icon=1' : ''));
      if (!isCurrent()) return;
      if (String(plan.account_id) !== root.dataset.account) {
        const error = new Error((window.I18N?.guided_practice_the_account_has_changed_open_the || "Аккаунт изменился. Открой план заново."));
        error.code = 'access_denied'; throw error;
      }
      if (plan.status === 'next' && String(plan.lesson_id) === root.dataset.lesson
          && (plan.quiz_phase !== 'correction' || result.correction_pending !== true)) {
        plan.status = 'plan';
      }
      Object.assign(lookup, {status: plan.status, title: plan.title, url: plan.url, icon: plan.lesson_icon});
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
    if (feedback.correct || feedback.translation_needs_english || (root.dataset.reviewOnly === 'true' || errorReview)
        || (!q.web_translation_dispute && !['quiz', 'grammar', 'translation_quiz', 'listening_quiz', 'dialogue_completion_quiz', 'ordering_quiz', 'dictation', 'audio_fill_blank', 'sentence_correction', 'sentence_completion', 'collocation_matching', 'reading', 'text', 'listening_immersion', 'listening_immersion_quiz'].includes(lesson.type))) return;
    const answer = state.answers[q.id];
    if (typeof answer !== 'string' || !answer.trim()) return;
    const checkStep = lesson.web_round && Number.isInteger(feedback.check_step) ? feedback.check_step : undefined;
    const previous = state.disputes?.[q.id];
    const entry = previous?.answer === answer && previous.checkStep === checkStep ? previous : null;
    const status = node('p', entry?.status === 'sent' ? (entry.alreadyAccepted ? (window.I18N?.answer_dispute_already_accepted || "Этот ответ уже засчитывается — задание исправлено") : (window.I18N?.guided_practice_answer_sent_to_check || "Ответ передан на проверку"))
      : entry?.status === 'pending' ? (busy ? (window.I18N?.guided_practice_we_send_the_answer_to_the || "Передаём ответ на проверку…") : (window.I18N?.guided_practice_the_status_of_delivery_is_unknown || "Статус отправки неизвестен. Можно повторить запрос."))
      : entry?.status === 'failed' ? entry.message : '', 'small mb-2');
    status.setAttribute('role', 'status'); status.dataset.disputeStatus = 'true'; parent.append(status);
    if (entry?.status === 'sent') return;
    const note = window.LLTAnswerDispute?.field(entry?.comment || '');
    if (note) parent.append(note.element);
    const send = button(entry ? (window.I18N?.guided_practice_repeat_the_request || "Повторить запрос") : (window.I18N?.answer_dispute_action || "Оспорить ответ"), () => perform(async () => {
      const comment = note?.value() || '';
      const record = {answer, checkStep, status: 'pending', comment};
      state.disputes ||= {}; state.disputes[q.id] = record;
      save(); draw();
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      try {
        const response = await request(lesson.web_round ? '/dispute?weighted=1' : '/dispute', {session_token: lesson.session_token, question_id: q.id, answer, ...(checkStep !== undefined ? {check_step: checkStep} : {}), ...(comment ? {comment} : {})}, controller.signal);
        if (response.success !== true) throw new Error('Unconfirmed dispute');
        record.status = 'sent';
        record.alreadyAccepted = response.already_accepted === true;
      } catch (error) {
        if (['access_denied', 'authentication_required', 'csrf_error'].includes(error.code)) throw error;
        record.status = 'failed';
        record.message = error.code === 'lesson_changed' ? (window.I18N?.guided_practice_update_the_task_before_re_request || "Материал изменился. Обнови задание перед повторным запросом.")
          : (window.I18N?.guided_practice_i_cannot_confirm_the_request_i || "Не удалось подтвердить отправку. Можно повторить запрос.");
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
  const readingBooleanValue = answer => {
    if (['true', 'True', 'Правда', 'Верно / True'].includes(answer)) return 'true';
    if (['false', 'False', 'Ложь', 'Неверно / False'].includes(answer)) return 'false';
  };
  const readingAnswerLabel = (question, answer) => {
    if (!readingBoolean(question)) return answer;
    const value = readingBooleanValue(answer);
    if (value === 'true') return window.I18N?.guided_practice_true || 'Верно';
    if (value === 'false') return window.I18N?.guided_practice_wrongly || 'Неверно';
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
    if (readingBoolean(question)) return readingBooleanValue(expected);
    return undefined;
  };
  const correctedAttemptLabel = rank => rank === 2
    ? window.I18N?.corrected_on_second_attempt || 'Исправлено со 2-й попытки'
    : (window.I18N?.corrected_on_attempt || 'Исправлено с {rank}-й попытки').replace('{rank}', () => rank);
  const appendReadingFeedback = (parent, question, feedback, {title, reference} = {}) => {
    const inlineReading = title == null && reference && reference === readingPassage;
    const box = inlineReading
      ? answerVerdict(feedback.correct, feedback.correct
        ? (state.roundPhase === 'correction' || isCorrection() ? (window.I18N?.guided_practice_the_error_is_corrected || "Ошибка исправлена!") : (window.I18N?.guided_practice_it_is_true || "Верно!")) : (window.I18N?.guided_practice_until_wrong || "Пока неверно"),
      'practice-reading-feedback reading-answer-verdict')
      : node('section', null, 'practice-reading-feedback');
    const checkedChoice = title == null && question && isChoiceQuestion(question);
    if (title == null) box.setAttribute('role', 'status');
    const verdict = checkedChoice
      ? (feedback.correct ? (window.I18N?.guided_practice_your_choice_is_true || "Твой выбор верный") : (window.I18N?.guided_practice_your_choice_is_wrong || "Твой выбор неверный"))
      : (feedback.correct ? (window.I18N?.guided_practice_true || "Верно") : (window.I18N?.guided_practice_we_understand_the_answer || "Разберём ответ"));
    if (!inlineReading) box.append(node('h3', title ?? verdict, 'h5'));
    const answer = (feedback.answer_display || feedback.answer || '').trim();
    const expected = (feedback.expected || '').trim();
    const explanation = (feedback.explanation || '').trim();
    if (!checkedChoice) {
      const resolution = feedback.web_resolution;
      if ((listeningLayout || completionLayout || dictationLayout) && title != null && resolution) {
        box.dataset.verdict = resolution.rank > 1 ? 'corrected' : 'correct';
        if (resolution.rank === 1) box.append(node('p', (window.I18N?.guided_practice_true_from_the_first_attempt || "Верно с первой попытки"), 'fw-semibold'));
      }
      if (answer) box.append(node('p', (resolution ? (window.I18N?.guided_practice_the_first_answer || "Первый ответ:") + " " : inlineReading ? (window.I18N?.guided_practice_your_choice || "Ваш выбор:") + " " : (window.I18N?.guided_practice_my_answer || "Мой ответ:") + " ") + readingAnswerLabel(question, answer)));
      if (resolution?.rank > 1) {
        box.append(node('p', correctedAttemptLabel(resolution.rank), 'fw-semibold'),
          node('p', (window.I18N?.guided_practice_the_correct_answer || "Верный ответ:") + " " + readingAnswerLabel(question, resolution.answer)));
      } else if (expected && !feedback.correct && !resolution) {
        box.append(node('p', (inlineReading ? (window.I18N?.guided_practice_the_right_option || "Правильный вариант:") + " " : (window.I18N?.guided_practice_the_correct_answer || "Верный ответ:") + " ") + readingAnswerLabel(question, expected)));
      }
    }
    if (explanation && explanation !== expected && explanation !== answer
        && explanation !== lessonText('Сравни свой ответ с образцом:' + " ", 'Compare your answer with the example: ') + expected) {
      box.append(node('p', (window.I18N?.guided_practice_the_clarification || "Пояснение:") + " " + explanation));
    }
    if (!feedback.correct && reference) {
      const link = node('a', (window.I18N?.guided_practice_see_in_the_text || "Посмотреть в тексте"), 'small text-decoration-underline');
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
  const examOptionLabel = label => {
    if (label === 'Верно / True') return (window.I18N?.guided_practice_true || "Верно");
    if (label === 'Неверно / False') return (window.I18N?.guided_practice_wrongly || "Неверно");
    return label;
  };
  const examDisplay = (q, answer) => {
    const option = isChoiceQuestion(q) && q.options.find(item => item.value === answer);
    return option ? examOptionLabel(option.label) : display(q, answer);
  };
  const examInstructions = new Map(Object.entries({
    'Подбери соответствия': (window.I18N?.guided_practice_choose_the_conformity || "Подберите соответствия"),
    'Подбери пары': (window.I18N?.guided_practice_choose_a_couple || "Подберите пары"),
    'Собери предложение': (window.I18N?.guided_practice_gather_an_offer || "Соберите предложение"),
    'Расположи слова по порядку': (window.I18N?.guided_practice_set_the_words_in_order || "Расположите слова по порядку"),
    'Выбери ответ': (window.I18N?.guided_practice_choose_the_answer || "Выберите ответ"),
    'Введи ответ': (window.I18N?.guided_practice_enter_the_answer || "Введите ответ"),
  }));
  const examInstruction = value => examInstructions.get(value) ?? value;
  const accepted = q => {
    const answer = state.answers[q.id] || '';
    const help = state.help[q.id] || q.correction_help;
    if (isCorrection() && help?.segments?.length) {
      const values = state.fragments[q.id] || help.segments.map(s => s.text);
      return help.segments.every((segment, index) => !segment.editable || (values[index] || '').trim());
    }
    try {
      if (q.input === 'order') return completeOrder(q, orderValues(answer));
      if (q.input === 'match') {
        const pairs = JSON.parse(answer);
        const values = Object.values(pairs);
        const complete = values.length === q.options.length && new Set(values).size === values.length;
        return complete && (!finalLayout || (q.left_options.every(item => Object.hasOwn(pairs, item.value))
          && values.every(value => q.options.some(option => option.value === value))));
      }
    } catch (_) { return false; }
    if (finalLayout && isChoiceQuestion(q)) return q.options.some(option => option.value === answer);
    return answer.trim().length > 0;
  };
  const examPairCount = q => {
    try {
      const pairs = JSON.parse(state.answers[q.id] || '{}');
      const tiles = options => options.map(({value}) => ({id: value}));
      return Object.keys(window.LLTMatchingPairs.selectionFor(tiles(q.left_options), tiles(q.options), pairs)).length;
    } catch (_) { return 0; }
  };
  const examAnswerStatus = q => {
    if (accepted(q)) return 'filled';
    const partial = q.input === 'match' && examPairCount(q) > 0
      || q.input === 'order' && orderValues(state.answers[q.id])
        .some(value => q.options.some(option => option.value === value));
    return partial ? 'partial' : 'empty';
  };
  const examArchivedRows = previous => {
    const questions = previous.draftQuestions || previous.pendingLesson?.questions || previous.questions || [];
    return Object.entries(previous.answers || {}).filter(([, answer]) => String(answer).trim()).map(([id, answer]) => {
      const question = questions.find(q => String(q.id) === id);
      const label = question?.prompt || (Number.isFinite(Number(id)) ? (window.I18N?.placement_the_task || "Задание") + " " + (Number(id) + 1) : (window.I18N?.guided_practice_answer || "Ответ"));
      return {prompt: label, answer: question ? display(question, answer) : answer};
    });
  };
  const archiveExamRows = rows => {
    if (!rows.length) return;
    const snapshot = JSON.stringify(rows);
    if (examDraftArchives.some(archive => JSON.stringify(archive) === snapshot)) return;
    const archives = [...examDraftArchives, rows];
    draftStorage().setItem(examDraftArchiveKey, JSON.stringify(archives));
    examDraftArchives = archives;
  };
  const audio = (source, parent = screen) => {
    if (!source) return;
    const player = node('audio'); player.controls = true; player.preload = 'metadata'; player.src = source;
    player.className = 'w-100 my-3';
    if (completionLayout) {
      player.hidden = true;
      player.setAttribute('aria-label', (window.I18N?.guided_practice_audio_recording || "Аудиозапись"));
      player.addEventListener('loadedmetadata', () => { player.hidden = false; });
      player.addEventListener('error', () => { player.hidden = true; });
    }
    parent.append(player);
    if (listeningLayout || audioBlankLayout) {
      player.setAttribute('aria-label', (window.I18N?.guided_practice_audio_recording || "Аудиозапись"));
      const failure = node('div', null, 'practice-audio-error');
      const status = node('p', (window.I18N?.guided_practice_i_could_not_download_the_audio || "Не удалось загрузить аудиозапись."), 'text-secondary');
      status.setAttribute('role', 'status');
      failure.append(status);
      if (audioBlankLayout) {
        failure.append(button((window.I18N?.guided_practice_download_the_audio_again || "Загрузить аудио ещё раз"), () => {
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
  const mayCheck = q => accepted(q)
    && (!audioBlankLayout || listenedRecordings.has(q.audio_url || lesson.audio_url)
      || (state.roundPending?.question_id === q.id))
    && (!listeningLayout || !lesson.web_round || Boolean(state.roundPending?.playback || quizPlayer?.proof));

  const mountPracticeAudio = (source, parent, onListened, {replay = false} = {}) => {
    const playerRoot = root.querySelector('[data-quiz-audio]').content.firstElementChild.cloneNode(true);
    const media = playerRoot.querySelector('audio');
    parent.append(playerRoot);
    playerRoot.dataset.replayLabel = (window.I18N?.guided_practice_listen_again || "Прослушать ещё раз");
    if (!source) {
      playerRoot.querySelector('[data-audio-reload]').hidden = true;
      playerRoot.querySelector('[data-audio-rate-menu]').hidden = true;
      return;
    }
    if (replay || listenedRecordings.has(source)) {
      playerRoot.querySelector('[data-audio-duration-label]').textContent = playerRoot.dataset.replayLabel;
      playerRoot.querySelector('[data-audio-play]').dataset.labelPlay = playerRoot.dataset.replayLabel;
    }
    media.src = source;
    playerRoot.querySelector('[data-audio-reload]').hidden = true;
    const status = playerRoot.querySelector('[data-audio-status]');
    status.textContent = status.dataset.loading;
    practiceAudio = media;
    import(root.dataset.compactAudioModule).then(({mountLessonAudio}) => {
      if (!playerRoot.isConnected) return;
      mountLessonAudio(playerRoot, () => {
        listenedRecordings.add(source);
        onListened?.();
      }, {seekFrom: 15, inlineRates: dictationLayout});
    }).catch(() => {
      status.textContent = status.dataset.error;
      const retry = playerRoot.querySelector('[data-audio-reload]');
      retry.hidden = false;
      retry.addEventListener('click', draw, {once: true});
    });
  };

  const audioBlankPrompt = (q, feedback) => {
    const phrase = node('p', null, 'practice-audio-phrase');
    phrase.lang = 'en';
    const parts = q.prompt.split(/(_{2,})/);
    const answer = feedback?.expected;
    parts.forEach((text, index) => {
      if (index % 2 === 0) phrase.append(text);
      else {
        const gap = node('span', answer && parts.length === 3 ? answer : '', 'practice-audio-phrase__gap');
        if (!gap.textContent) gap.setAttribute('aria-label', (window.I18N?.guided_practice_passing || "Пропуск"));
        phrase.append(gap);
      }
    });
    return phrase;
  };

  const translationSupport = (q, parent) => {
    if (!q.web_translation_help_label) return;
    const hint = state.translationHelp?.[q.id] || q.web_untracked_translation_help;
    const details = node('details', null, 'translation-word-help');
    const summary = node('summary', q.web_translation_help_label);
    details.append(summary);
    if (hint) {
      details.open = Boolean(state.translationHelpOpen?.[q.id]);
      details.append(window.TranslationFeedback.helpContent(hint));
      details.addEventListener('toggle', () => {
        if (!details.isConnected || state.translationHelpOpen?.[q.id] === details.open) return;
        state.translationHelpOpen ||= {};
        state.translationHelpOpen[q.id] = details.open;
        save();
      });
    } else if (lesson.web_round) {
      summary.addEventListener('click', event => {
        event.preventDefault();
        if (busy) return;
        perform(async () => {
          const value = await request('/translation-help', {
            session_token: lesson.session_token,
            question_id: q.id,
            step: state.roundView.step,
          });
          state.translationHelp ||= {};
          state.translationHelpOpen ||= {};
          state.translationHelp[q.id] = value.hint;
          state.translationHelpOpen[q.id] = true;
          save();
        });
      });
    } else return;
    parent.append(details);
  };

  const mountQuizAudio = (q, parent, feedback) => {
    const playerRoot = root.querySelector('[data-quiz-audio]').content.firstElementChild.cloneNode(true);
    const media = playerRoot.querySelector('audio');
    const status = playerRoot.querySelector('[data-audio-status]');
    const playbackLabel = playerRoot.querySelector('[data-audio-duration-label]');
    const rateMenu = playerRoot.querySelector('[data-audio-rate-menu]');
    rateMenu.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || !rateMenu.open || playerRoot.dataset.longClip === 'true') return;
      rateMenu.open = false;
      rateMenu.querySelector('summary').focus();
    });
    const instruction = node('p', lessonText((window.I18N?.guided_practice_listen_to_the_full_record_to || "Прослушайте запись полностью, чтобы отправить ответ."),
      'Listen to the entire recording before submitting your answer.'), 'quiz-family__audio-instruction');
    if (!feedback && !state.roundPending) instruction.setAttribute('role', 'status');
    const access = node('div', null, 'quiz-family__audio-failure');
    const report = button((window.I18N?.guided_practice_reporting_the_problem || "Сообщить о проблеме"), () => document.getElementById('feedback-popup-new')?.click());
    const leave = node('a', (window.I18N?.guided_practice_continued_later || "Продолжить позже"));
    leave.href = resultExit;
    access.append(report, leave);
    access.hidden = Boolean(q.audio_url);
    parent.append(playerRoot, access);
    if (!feedback && !state.roundPending) parent.append(instruction);
    const playButton = playerRoot.querySelector('[data-audio-play]');
    media.addEventListener('ended', () => {
      playbackLabel.textContent = (window.I18N?.guided_practice_listen_again || "Прослушать ещё раз");
      playButton.dataset.labelPlay = (window.I18N?.guided_practice_listen_again || "Прослушать ещё раз");
      playButton.setAttribute('aria-label', playButton.dataset.labelPlay);
    });
    if (!q.audio_url) {
      playerRoot.querySelector('[data-audio-reload]').addEventListener('click', () => openEditor());
      return;
    }

    const cursor = {step: state.roundView?.step, question_id: q.id, session_token: lesson.session_token};
    const roundKey = state.roundId + ':' + cursor.step;
    let receipt = state.quizPlayback?.key === roundKey ? state.quizPlayback.proof.receipt : null;
    let requesting = false;
    const container = {media, proof: receipt ? state.quizPlayback.proof : null};
    quizPlayer = container;
    playerRoot.querySelector('[data-audio-reload]').hidden = true;
    status.textContent = status.dataset.loading;
    import(root.dataset.audioModule).then(({LLTAudioPlayer, rangeDuration}) => {
      if (!playerRoot.isConnected) return;
      media.addEventListener('error', () => { access.hidden = false; });
      media.addEventListener('loadedmetadata', () => { access.hidden = true; });
      const player = new LLTAudioPlayer(playerRoot, {speed: quizSpeed, seek: false});
      media.addEventListener('loadedmetadata', () => {
        const longClip = media.duration > 5;
        playerRoot.dataset.rateAll = String(longClip);
        if (!longClip && media.playbackRate > 1) {
          const normal = rateMenu.querySelector('input[value="100"]');
          normal.checked = true;
          normal.dispatchEvent(new Event('change'));
        }
      });
      player.enable(true);
      const syncAction = () => {
        if (feedback || !playerRoot.isConnected) return;
        const check = screen.querySelector('[data-check]');
        if (check) check.disabled = busy || !mayCheck(q);
        instruction.hidden = !lesson.web_round || !!container.proof;
      };
      const saveCoverage = () => {
        if (!player.ready || !playerRoot.isConnected || feedback || !lesson.web_round || !receipt) return;
        const {ranges} = player.snapshot();
        if (player.duration - rangeDuration(ranges) > 25) return;
        container.proof = {receipt, ranges};
        state.quizPlayback = {key: roundKey, proof: container.proof};
        save();
        syncAction();
      };
      playerRoot.addEventListener('llt-audio:rate', event => { quizSpeed = event.detail; });
      playerRoot.addEventListener('llt-audio:position', saveCoverage);
      playerRoot.addEventListener('llt-audio:checkpoint', saveCoverage);
      playerRoot.querySelector('[data-audio-play]').addEventListener('click', async () => {
        if (!lesson.web_round || feedback || receipt || requesting) return;
        requesting = true;
        try {
          ({receipt} = await request('/listen', cursor));
          saveCoverage();
        } catch (error) {
          status.textContent = error.message;
          if (error.code === 'quiz_audio_unavailable') access.hidden = false;
        } finally {
          requesting = false;
        }
      }, {capture: true});
      media.src = q.audio_url;
      syncAction();
    }).catch(() => {
      status.textContent = status.dataset.error;
      access.hidden = false;
    });
  };

  const showDialogueGap = (gap, answer, checked) => {
    gap.dataset.state = checked ? 'checked' : answer ? 'selected' : 'empty';
    gap.lang = answer ? 'en' : 'ru';
    gap.textContent = answer || (window.I18N?.guided_practice_select_the_replica_below || "Выберите реплику ниже");
  };

  const quizDialogue = (question, feedback) => {
    const dialogue = node('div', null, 'quiz-family__dialogue');
    for (const line of question.prompt.split('\n').filter(text => text.trim())) {
      const match = line.match(/^([^:]{1,60}):\s*(.*)$/);
      const turn = node('div', null, 'quiz-family__turn');
      const text = match ? match[2] : line;
      if (match) turn.append(node('span', match[1], 'quiz-family__speaker'));
      const phrase = node('p');
      phrase.lang = 'en';
      const parts = text.split(/(_{2,})/);
      for (const [index, part] of parts.entries()) {
        if (index % 2 === 0) phrase.append(document.createTextNode(part));
        else {
          const selected = question.options.find(option => option.value === state.answers[question.id])?.label;
          const fill = feedback ? feedback.expected || feedback.answer_display || selected : selected;
          const fragment = node('span', null, 'quiz-family__gap');
          if (/^_{2,}$/.test(text.trim())) fragment.classList.add('quiz-family__gap--turn');
          showDialogueGap(fragment, fill, Boolean(feedback));
          phrase.append(fragment);
        }
      }
      turn.append(phrase);
      dialogue.append(turn);
    }
    return dialogue;
  };

  const quizContext = (parent, feedback) => {
    for (const [key, label, lang] of [
      ['transcript', (window.I18N?.guided_practice_text_of_recording || "Текст записи"), 'en'],
      ['transcript_translation', (window.I18N?.guided_practice_translation_of_records || "Перевод записи"), 'ru'],
      ['answer_translation', (window.I18N?.guided_practice_translation || "Перевод"), 'ru'],
    ]) {
      if (!feedback[key]) continue;
      const line = node('p', null, 'quiz-family__context');
      const value = node('span', feedback[key], key === 'transcript' ? 'quiz-family__transcript' : null);
      value.lang = lang;
      line.append(node('strong', label), value);
      parent.append(line);
    }
    if (feedback.review_audio_url) {
      parent.append(node('p', (window.I18N?.guided_practice_full_dialogue || "Полный диалог")));
      audio(feedback.review_audio_url, parent);
    }
  };

  const syncQuizDraft = (q, answer) => {
    if (!quizFamily || !lesson?.web_round || busy || state?.result || state?.roundView?.result
        || state?.roundView?.question_id !== q.id) return;
    cancelQuizDraft();
    const generation = quizDraftGeneration;
    const value = {session_token: lesson.session_token, step: state.roundView.step, question_id: q.id, answer};
    quizDraftTimer = setTimeout(() => {
      quizDraftWrite = quizDraftWrite.then(() => {
        if (generation === quizDraftGeneration && !busy) return request('/round-draft', value);
      }).catch(() => {
        // The local draft stays available when server sync fails.
      });
    }, 350);
  };

  const examMatchingInput = (q, box, set, answer) => {
    const tiles = options => options.map(({value, label}) => ({id: value, label}));
    const left = tiles(q.left_options), right = tiles(q.options);
    const language = items => {
      if (items.every(item => /[a-z]/i.test(item.label) && !/[а-яё]/i.test(item.label))) return 'en';
      if (items.every(item => /[а-яё]/i.test(item.label) && !/[a-z]/i.test(item.label))) return 'ru';
      return '';
    };
    const languages = {en: language(left), ru: language(right)};
    const names = {en: 'English', ru: (window.I18N?.guided_practice_russian || "Русский")};
    const board = node('div', null, 'cp-board');
    const counter = node('span', null, 'cp-selected-count');
    counter.setAttribute('role', 'status');
    const clear = button((window.I18N?.guided_practice_leave_the_choice || "Сбросить выбор"), () => update({}, null, '[data-en]'));
    clear.className = 'cp-quiet';
    const footer = node('div', null, 'cp-action-detail');
    footer.append(counter, clear);
    const labels = {en: names[languages.en] || (window.I18N?.guided_practice_left || "Слева"), ru: names[languages.ru] || (window.I18N?.guided_practice_right || "Справа")};
    box.classList.add('cp-shell', 'cp-assessment');
    box.append(board, footer);

    let stored;
    try { stored = JSON.parse(answer || '{}'); } catch (_) { stored = {}; }
    let selection = window.LLTMatchingPairs.selectionFor(left, right, stored);
    const paint = window.LLTMatchingPairs.create(board, {
      surface: box, mode: 'assessment', languages, labels, canInteract: () => !busy,
      onChange: update, completeFocus: '.exam-step-actions .btn-primary',
    });
    function update(matches, active, focus) {
      selection = matches;
      set(JSON.stringify(selection));
      render(active);
      const target = box.parentElement.querySelector(focus);
      target?.focus({preventScroll: true});
      if (target?.matches(':focus-visible') && getComputedStyle(board).gridTemplateColumns.split(' ').length === 1) {
        target.scrollIntoView({block: 'center', behavior: 'instant'});
      }
    }
    function render(active) {
      paint({left, right, selection, active, locked: {}});
      const selected = Object.keys(selection).length;
      counter.textContent = (window.I18N?.guided_practice_compared_to || "Сопоставлено:") + " " + selected + " " + (window.I18N?.placement_of || "из") + " " + left.length;
      clear.disabled = !active && selected === 0;
      const hint = box.parentElement?.querySelector('[data-exam-match-skip]');
      if (hint) hint.hidden = selected === left.length;
    }
    render(null);
  };

  const input = (q, parent = screen) => {
    const box = node('div', null, 'my-3 practice-answer-input');
    if (state.roundPending) box.inert = true;
    const checked = state.checks[q.id];
    const edit = finalLayout && state.examEdit?.questionId === q.id ? state.examEdit : null;
    const answer = edit ? edit.answer : state.answers[q.id];
    const set = value => {
      if (edit) edit.answer = value;
      else state.answers[q.id] = value;
      save();
      syncQuizDraft(q, value);
      if (dialogueLayout && !checked) {
        const selected = q.options.find(option => option.value === value)?.label;
        parent.querySelectorAll('.quiz-family__gap').forEach(gap => showDialogueGap(gap, selected, false));
      }
      const check = screen.querySelector('[data-check]');
      if (check) check.disabled = !mayCheck(q) || busy;
      if (finalLayout) refreshExamProgress?.();
    };
    const help = state.help[q.id] || q.correction_help;
    if (isCorrection() && help?.segments?.length) {
      const values = help.segments.map(s => s.text);
      help.segments.forEach((segment, index) => {
        if (!segment.editable) { box.append(node('span', segment.text + ' ', 'me-1')); return; }
        const field = node('input'); field.type = 'text'; field.className = 'form-control d-inline-block my-1'; field.style.maxWidth = '12rem';
        field.setAttribute('aria-label', (window.I18N?.guided_practice_the_missed_word || "Пропущенное слово") + " " + (index + 1)); field.autocomplete = 'off'; field.disabled = !!checked;
        field.style.minHeight = '44px';
        field.value = (state.fragments[q.id] || values)[index] || '';
        field.addEventListener('input', () => { const next = [...(state.fragments[q.id] || values)]; next[index] = field.value; state.fragments[q.id] = next; set(next.join(' ')); });
        box.append(field);
      });
      if (help.choices?.length) box.append(node('p', (window.I18N?.guided_practice_the_options || "Варианты:") + " " + help.choices.join(' · '), 'text-secondary mt-2'));
    } else if (isChoiceQuestion(q)) {
      const styledChoice = compactLayout || lessonCardLayout;
      const correctValue = styledChoice ? correctReadingOption(q, state.answers[q.id], checked) : undefined;
      q.options.forEach(option => {
        const label = node('label', null, compactHeader || lessonCardLayout ? 'practice-reading-choice' : 'card card-body mb-2');
        const field = node('input'); field.type = 'radio'; field.name = 'answer'; field.value = option.value;
        field.checked = answer === option.value; field.disabled = !!checked;
        field.addEventListener('change', () => set(option.value));
        if (styledChoice) {
          const labelText = finalLayout ? examOptionLabel(option.label) : readingAnswerLabel(q, readingBoolean(q) ? option.value : option.label);
          const content = node('span', labelText);
          if (checked) {
            const correct = option.value === correctValue;
            if (correct || field.checked) {
              const status = readingPassage ? (correct ? (field.checked ? (window.I18N?.guided_practice_your_choice_is_right || "Ваш выбор · верно") : (window.I18N?.guided_practice_the_right_option_2 || "Правильный вариант")) : (window.I18N?.guided_practice_your_choice_2 || "Ваш выбор"))
                : correct ? (field.checked ? (window.I18N?.guided_practice_my_answer_is_right || "Мой ответ · верно") : (window.I18N?.guided_practice_the_true_answer || "Верный ответ")) : (window.I18N?.guided_practice_my_answer_is_wrong || "Мой ответ · неверно");
              label.dataset.verdict = correct ? 'correct' : 'incorrect';
              content.append(node('small', status));
              if (readingPassage || quizFamily) {
                field.hidden = true;
                const marker = grammarIcon(correct ? 'check-circle' : 'times-circle');
                marker.classList.add('reading-answer-marker');
                label.append(marker);
              }
            }
          }
          label.append(field, content);
        } else {
          label.append(field, document.createTextNode(' ' + (finalLayout ? examOptionLabel(option.label) : option.label)));
        }
        box.append(label);
      });
    } else if (q.input === 'order') {
      const bank = node('div');
      window.LLTWordBank.mount(bank, {
        options: q.options,
        initial: orderTiles(q, orderValues(answer)),
        terminal: q.order_terminal?.label,
        locked: !!checked || busy,
        onChange: values => set(JSON.stringify(values)),
        action: () => screen.querySelector('[data-check]:enabled'),
      });
      if (checked && orderingLayout) bank.classList.add('quiz-family__bank--checked');
      box.append(bank);
    } else if (q.input === 'match' && finalLayout) {
      examMatchingInput(q, box, set, answer);
    } else if (q.input === 'match') {
      let values; try { values = JSON.parse(state.answers[q.id] || '{}'); } catch (_) { values = {}; }
      const options = pairLayout ? [...q.options].sort((a, b) => a.label.localeCompare(b.label)) : q.options;
      (q.left_options || []).forEach((left, index) => {
        const label = node('label', left.label, 'd-block mb-3'); const select = node('select', null, 'form-select mt-2');
        select.style.minHeight = '44px';
        const empty = node('option', (window.I18N?.guided_practice_choose_a_couple_2 || "Выбери пару")); empty.value = ''; select.append(empty);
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
              correct: (window.I18N?.guided_practice_the_faithful_couple || "Верная пара"), incorrect: (window.I18N?.guided_practice_the_wrong_couple || "Неверная пара"), checked: (window.I18N?.guided_practice_the_couple_checked || "Пара проверена"),
              selected: (window.I18N?.guided_practice_the_couple_are_chosen || "Пара выбрана"), empty: '',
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
        field.rows = q.input === 'long_text' ? 8 : translationLayout || translationQuizLayout ? 3 : phraseAnswer ? 1 : 2;
        if (phraseAnswer) field.classList.add('grammar-phrase-input');
      }
      if (lessonCardLayout) {
        field.id = 'grammar-answer';
        const label = node('label', translationPractice ? (window.I18N?.guided_practice_your_translation || "Ваш перевод") : (window.I18N?.guided_practice_your_answer || "Ваш ответ"), 'grammar-answer-label');
        label.htmlFor = field.id;
        box.append(label);
      } else field.setAttribute('aria-label', finalLayout ? (window.I18N?.guided_practice_your_answer || "Ваш ответ") : (window.I18N?.guided_practice_your_answer_2 || "Твой ответ"));
      field.autocomplete = 'off'; field.spellcheck = false;
      if (translationPractice) {
        field.placeholder = lessonText((window.I18N?.guided_practice_write_in_english || "Напишите на английском…"), 'Write in English…');
        field.lang = 'en';
      }
      if (completionLayout || translationPractice) {
        field.setAttribute('autocorrect', 'off');
        field.autocapitalize = 'none';
      }
      field.value = answer || ''; field.disabled = !!checked;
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
    label.append(node('span', lessonText((window.I18N?.guided_practice_the_clue || "Подсказка"), 'Hint')));
    summary.append(label);
    const status = node('p', null, 'grammar-question-help__body');
    status.setAttribute('role', 'status');
    details.append(summary, status);
    let loaded = false;
    let loading = false;
    details.addEventListener('toggle', async () => {
      if (!details.open || loaded || loading) return;
      loading = true;
      status.textContent = lessonText((window.I18N?.guided_practice_we_download_the_clue || "Загружаем подсказку…"), 'Loading the hint…');
      const params = new URLSearchParams({hint: q.id, revision: lesson.content_revision});
      if (coursePractice) params.set('mode', 'course');
      try {
        const value = await request('?' + params);
        if (String(value.account_id) !== root.dataset.account) throw new Error((window.I18N?.guided_practice_the_account_has_changed || "Аккаунт изменился."));
        status.textContent = value.hint;
        status.lang = 'en';
        loaded = true;
      } catch (_) {
        status.textContent = lessonText((window.I18N?.guided_practice_you_cannot_open_the_clue_closed || "Не удалось открыть подсказку. Закройте и откройте её ещё раз."),
          'The hint could not be opened. Close it and try again.');
      } finally {
        loading = false;
      }
    });
    return details;
  };
  const practiceMetrics = (parent, result, solvedLabel = (window.I18N?.guided_practice_tasks_resolved || "Заданий решено")) => {
    const round = result.web_weighted;
    const total = result.total_count;
    const first = round?.first_correct_count;
    const score = node('div', null, 'sentence-result-overview');
    const presented = window.LessonCompletion.presentScore?.(score, result.score,
      round?.completed === true ? (window.I18N?.guided_practice_considering_the_corrections || "С учётом исправлений") : undefined);
    if (presented) parent.append(score);
    if (round?.completed !== true || !Number.isInteger(total) || total <= 0
        || !Number.isInteger(first) || first < 0 || first > total) return presented;

    const firstPass = node('dl', null, 'sentence-result-first');
    firstPass.append(node('dt', (window.I18N?.guided_practice_true_from_the_first_time || "Верно с первого раза")), node('dd', (((window.I18N?.guided_practice_of || "{first} из {total}")).replace(/\{(\w+)\}/g, (_, name) => ({first: first, total: total})[name] ?? _))));
    if (presented) {
      const caption = score.querySelector('.lesson-result__score p');
      const details = node('div', null, 'sentence-result-score-copy');
      caption.replaceWith(details);
      if (audioBlankLayout) details.append(node('strong', (window.I18N?.result_score || "Итоговый результат"), 'audio-blank-result-title'));
      details.append(caption, firstPass);
    } else {
      score.append(firstPass);
      parent.append(score);
    }
    // A completed weighted round has a verified resolution for every assignment.
    const tiles = node('dl', null, 'sentence-result-tiles');
    for (const [label, value] of [[solvedLabel, (((window.I18N?.guided_practice_of_2 || "{total} из {value2}")).replace(/\{(\w+)\}/g, (_, name) => ({total: total, value2: total})[name] ?? _))],
      [(window.I18N?.guided_practice_error_corrected || "Ошибок исправлено"), String(total - first)]]) {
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
    pattern.append(document.createTextNode((window.I18N?.guided_practice_appropriate_form_be || "Подлежащее + форма be +") + " "), node('strong', 'not'));
    rule.append(node('h2', (window.I18N?.guided_practice_how_to_say_no || "Как сказать «не»")), pattern);
    if (examples.length) {
      const list = node('ul', null, 'grammar-rule-examples');
      const highlights = new Set(['not']);
      for (const {english, translation} of examples) list.append(grammarRuleExample(english, translation, highlights));
      rule.append(list);
    }
    rule.append(node('p', (window.I18N?.guided_practice_i_m_not_i_m_not || "Сокращения: is not → isn’t, are not → aren’t. В I am not сокращается I am: I’m not."),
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
    box.append(line, node('p', (window.I18N?.guided_practice_he_is_not_tired || "Он не устал."), 'grammar-verdict__translation'),
      node('p', (window.I18N?.guided_practice_to_deny_we_use_not_after || "Для отрицания используем not после is либо сокращённую форму isn’t.")));
  };
  const grammarMetrics = (parent, result, steps, correction) => {
    const weighted = result.web_weighted;
    const total = correction ? correction.first_total_count : result.total_count;
    const first = correction ? correction.first_correct_count : weighted ? weighted.first_correct_count : result.correct_count;
    const hasCounts = Number.isInteger(total) && total > 0 && Number.isInteger(first) && first >= 0 && first <= total;
    const stats = node('section', null, 'grammar-result-stats');
    stats.append(node('h3', (window.I18N?.result_score || "Итоговый результат")));

    const ratio = hasCounts ? first / total : !weighted && Number.isFinite(result.score) ? result.score / 100 : null;
    if (ratio != null) {
      const percent = new Intl.NumberFormat('ru', {style: 'percent', maximumFractionDigits: 2}).format(ratio);
      const ring = node('div', null, 'lesson-result__ring');
      ring.style.setProperty('--known-ratio', ratio * 100 + '%');
      ring.setAttribute('role', 'img');
      ring.setAttribute('aria-label', (hasCounts ? (window.I18N?.guided_practice_task_without_errors || "Задания без ошибок:") + " " : (window.I18N?.guided_practice_the_final_result || "Итоговый результат:") + " ") + percent);
      ring.append(node('span', percent));
      const score = node('div', null, 'grammar-result-score');
      score.append(ring);
      if (hasCounts) score.append(node('p', (window.I18N?.guided_practice_part_of_tasks_without_errors || "Доля заданий без ошибок")));
      stats.append(score);
    }

    if (hasCounts && completedResult(result)) {
      const tiles = node('dl', null, 'grammar-result-stats__tiles');
      for (const [label, value] of [[(window.I18N?.guided_practice_tasks_resolved || "Заданий решено"), (((window.I18N?.guided_practice_of_2 || "{total} из {value2}")).replace(/\{(\w+)\}/g, (_, name) => ({total: total, value2: total})[name] ?? _))], [(window.I18N?.guided_practice_tasks_with_errors || "Заданий с ошибками"), String(total - first)]]) {
        const tile = node('div');
        tile.append(node('dt', label), node('dd', value));
        tiles.append(tile);
      }
      stats.append(tiles);
    }

    if (weighted && Number.isFinite(result.xp_awarded) && result.xp_awarded > 0) {
      const xp = node('p', null, 'grammar-result-stats__xp');
      xp.append(grammarIcon('bolt'), node('span', (window.I18N?.lesson_completion_received_for_lesson || "Получено за урок")), node('strong', `+${result.xp_awarded} XP`));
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
      worked.append(node('h4', (window.I18N?.guided_practice_what_you_worked || "Что вы отработали")), list);
      stats.append(worked);
    }
    if (stats.childElementCount > 1) parent.append(stats);
  };
  const translationResult = (parent, result) => {
    const stats = result.web_weighted?.translation_help;
    const total = result.total_count;
    if (!stats || !Number.isInteger(total) || total < 1 || !Number.isFinite(result.score)) return false;
    const groups = [
      [(window.I18N?.guided_practice_independent_for_the_first_time || "Самостоятельно с первого раза"), stats.independent_first],
      [(window.I18N?.guided_practice_with_a_clue_for_the_first || "С подсказкой с первого раза"), stats.assisted_first],
      [(window.I18N?.guided_practice_after_the_correction || "После исправлений"), stats.corrected],
    ];
    if (groups.some(([, count]) => !Number.isInteger(count) || count < 0)
        || groups.reduce((sum, [, count]) => sum + count, 0) !== total) return false;

    const section = node('section', null, 'translation-result-stats');
    if (!window.LessonCompletion?.presentScore?.(section, result.score)) return false;
    const score = section.querySelector('.lesson-result__score');
    const caption = score?.querySelector('p');
    if (!caption || !score.querySelector('.lesson-result__ring')) return false;
    const summary = node('div', null, 'translation-result-stats__summary');
    score.append(summary);
    summary.append(caption, node('span', (window.I18N?.guided_practice_considering_the_corrections || "С учётом исправлений")),
      node('strong', (((window.I18N?.guided_practice_of_3 || "{assisted_first} из {total}")).replace(/\{(\w+)\}/g, (_, name) => ({assisted_first: stats.independent_first + stats.assisted_first, total: total})[name] ?? _))),
      node('span', (window.I18N?.guided_practice_true_from_the_first_time || "Верно с первого раза")));
    const distribution = node('section', null, 'translation-result-stats__distribution');
    distribution.append(node('h3', (window.I18N?.guided_practice_how_you_managed || "Как вы справились")));
    const bar = node('div', null, 'translation-result-stats__bar');
    bar.setAttribute('aria-hidden', 'true');
    const counts = node('dl', null, 'translation-result-stats__counts');
    for (const [label, count] of groups) {
      const segment = node('span');
      segment.style.flexGrow = String(count);
      bar.append(segment);
      const item = node('div');
      item.append(node('dt', label), node('dd', String(count)));
      counts.append(item);
    }
    const finished = node('p', (((window.I18N?.guided_practice_resolved_of || "Решено: {total} из {value2}")).replace(/\{(\w+)\}/g, (_, name) => ({total: total, value2: total})[name] ?? _)), 'translation-result-stats__solved');
    finished.prepend(grammarIcon('check-circle'));
    distribution.append(bar, counts, finished);
    section.append(distribution);
    parent.append(section);
    return true;
  };

  const quizResult = (summary, panel, result) => {
    const description = panel.querySelector('.lesson-result__description');
    if (description && !result.web_weighted) description.hidden = true;
    const first = result.web_weighted?.first_correct_count;
    const total = result.total_count;
    if (Number.isInteger(first) && Number.isInteger(total) && total > 0) {
      const firstScore = result.web_weighted.first_score ?? 100 * first / total;
      summary.querySelector('.lesson-result__score')?.append(
        node('p', (((window.I18N?.guided_practice_true_for_the_first_time_out || "Верно с первого раза: {first} из {total} · {value3}%")).replace(/\{(\w+)\}/g, (_, name) => ({first: first, total: total, value3: firstScore.toLocaleString(document.documentElement.lang || 'ru')})[name] ?? _)), 'quiz-family__first'));
      const metrics = node('dl', null, 'quiz-family__metrics');
      for (const [label, value] of [[(window.I18N?.guided_practice_tasks_resolved || "Заданий решено"), (((window.I18N?.guided_practice_of_2 || "{total} из {value2}")).replace(/\{(\w+)\}/g, (_, name) => ({total: total, value2: total})[name] ?? _))], [(window.I18N?.guided_practice_errors_corrected || "Ошибки исправлены"), total - first]]) {
        const item = node('div');
        item.append(node('dt', label), node('dd', String(value)));
        metrics.append(item);
      }
      summary.append(metrics);
    }
  };
  const practiceRewardParts = result => [
      [(window.I18N?.guided_practice_course || "Курс"), result.xp_breakdown?.course ?? result.xp_awarded],
      [(window.I18N?.guided_practice_listening || "Аудирование"), result.xp_breakdown?.listening],
    ];
  const practiceRewards = (panel, result) => {
    const rewards = practiceRewardParts(result).filter(([, value]) => Number.isFinite(value) && value > 0);
    if (!rewards.length) return;
    const xp = panel.querySelector('[data-result-xp]');
    xp.hidden = false;
    xp.classList.add('quiz-family__xp');
    const totalXp = rewards.reduce((sum, [, value]) => sum + value, 0);
    xp.replaceChildren(grammarIcon('bolt'), node('span', (window.I18N?.lesson_completion_received_for_lesson || "Получено за урок")), node('strong', `+${totalXp} XP`));
    const listeningXp = result.xp_breakdown?.listening;
    if (Number.isFinite(listeningXp) && listeningXp > 0) {
      xp.append(node('small', rewards.map(([label, value]) => `${label} +${value}`).join(' · ')));
    }
  };
  const audioBlankReview = result => window.AnswerReview?.render(result.feedback.map(feedback => {
    const question = lesson.questions?.find(q => q.id === feedback.id);
    const prompt = feedback.prompt || '';
    const [before, after, ...extra] = prompt.split(/_{2,}/);
    const answer = feedback.expected;
    const parts = after !== undefined && !extra.length && answer
      ? [{text: before}, {text: answer, highlight: true}, {text: after}]
      : [{text: prompt}];
    return {
      lang: 'en', parts,
      audio: question ? [question.audio_url, lesson.audio_url] : [],
      rank: feedback.web_resolution?.rank,
      wrong: result.web_answer_history?.[feedback.id],
      accepted: feedback.web_resolution?.answer,
    };
  }));
  const advanceRound = round => {
    state.roundId = round.id;
    state.roundView = round;
    if (state.quizPlayback?.key !== round.id + ':' + round.step) delete state.quizPlayback;
    state.roundPhase = round.phase;
    state.roundRemaining = round.remaining;
    state.checks = {};
    if (round.result) {
      state.result = round.result;
      rememberResult(state.result);
      return;
    }
    state.index = lesson.questions.findIndex(q => q.id === round.question_id);
    if (quizFamily && typeof round.draft_answer === 'string') state.answers[round.question_id] = round.draft_answer;
    state.intro &&= round.step === 0;
  };
  const nextRoundQuestion = () => {
    cancelQuizDraft();
    const q = lesson.questions[state.index];
    delete state.answers[q.id];
    advanceRound(state.roundView);
    save(); draw();
    screen.scrollIntoView({block: 'start'});
  };
  const checkRoundAnswer = async q => {
    state.roundPending ||= {
      step: state.roundView.step, question_id: q.id, answer: state.answers[q.id],
      ...(listeningLayout && quizPlayer?.proof ? {playback: quizPlayer.proof} : {}),
    };
    const editor = screen.querySelector('.practice-answer-input');
    if (editor) editor.inert = true;
    save();
    const body = state.roundPending;
    let response;
    try {
      response = await request('/round-check', {session_token: lesson.session_token, ...body});
    } catch (error) {
      if (['quiz_audio_required', 'quiz_audio_unavailable'].includes(error.code)) {
        delete state.roundPending;
        delete state.quizPlayback;
        save();
      }
      throw error;
    }
    delete state.roundPending;
    state.answers[q.id] = body.answer;
    state.checks[q.id] = response.feedback;
    if (state.roundPhase === 'first') state.first[q.id] = body.answer;
    state.roundView = response.round;
    save();
  };
  const submitExamOutbox = async () => {
    try {
      return await request('/submit', state.pendingSubmission);
    } catch (error) {
      if (error.code !== 'lesson_changed' || !state.pendingLesson?.exam?.edition_expires_at) throw error;
      const refreshed = await request('/resume', {session_token: state.pendingSubmission.session_token});
      examDocumentOwner(refreshed);
      if (refreshed.receipt) return refreshed.receipt;
      if (refreshed.lesson.exam.draft_revision !== state.pendingLesson.exam.draft_revision
          || refreshed.lesson.content_revision !== state.pendingLesson.content_revision) throw error;
      lesson = refreshed.lesson;
      state.pendingLesson = lesson;
      state.examEditionToken = lesson.session_token;
      state.pendingSubmission.session_token = lesson.session_token;
      save();
      return request('/submit', state.pendingSubmission);
    }
  };
  const submitCurrentAnswers = async () => {
    const answers = isCorrection() || isFinal() ? state.answers : state.first;
    // Keep the original nonce across timeouts and a full page reload.
    state.pendingSubmission ||= {session_token: lesson.session_token, answers: {...answers}};
    state.pendingLesson ||= lesson;
    save();
    try {
      state.result = await (exam ? submitExamOutbox() : request('/submit', state.pendingSubmission));
    }
    catch (error) {
      if (finalLayout && error.code === 'attempts_exhausted') {
        lesson.exam.retry_after = error.retryAfter;
        delete state.pendingSubmission; delete state.pendingLesson;
        state.intro = true;
        save();
      }
      if (['access_denied','authentication_required'].includes(error.code)) {
        lesson = null; state = null; screen.replaceChildren();
      }
      throw error;
    }
    delete state.pendingSubmission; delete state.pendingLesson;
    if (finalLayout && state.result.attempt_id) setExamAttempt(state.result.attempt_id);
    else rememberResult(state.result);
    if (state.result.correction_pending || state.result.completed || (grammarLayout && completedResult(state.result))) {
      try { draftStorage().removeItem(storageKey); } catch (_) {}
    } else if (finalLayout && state.result.attempt_id) {
      try { draftStorage().removeItem(storageKey); } catch (_) {}
    } else save();
  };
  const submitDictationRound = async () => {
    state.dictationReviewPending = true;
    if (!lesson.web_round) {
      state.first = {...state.answers};
      return submitCurrentAnswers();
    }
    const initialPhase = state.roundPhase;
    const checked = new Set();
    while (!state.result && state.roundPhase === initialPhase) {
      const question = lesson.questions.find(q => q.id === state.roundView.question_id);
      if (!question || checked.has(question.id)) break;
      checked.add(question.id);
      await checkRoundAnswer(question);
      advanceRound(state.roundView);
      save();
    }
  };

  const dictationResult = (parent, result) => {
    const feedback = new Map((result.feedback || []).map(item => [item.id, item]));
    const text = root.dataset.dictationText;
    const transcript = result.dictation_text || (text
      ? text.replace(/\{(\d+)\}/g, (original, index) => {
        const part = feedback.get(lesson.questions?.[Number(index)]?.id);
        return part?.expected || part?.web_resolution?.answer || original;
      })
      : feedback.values().next().value?.expected);
    const section = node('section', null, 'dictation-result-text');
    if (transcript) {
      section.append(node('h3', (window.I18N?.guided_practice_the_full_text_of_the_dictator || "Полный текст диктанта")), node('p', transcript, 'dictation-result-text__passage'));
      section.lastElementChild.lang = 'en';
    }
    const recording = lesson.audio_url || lesson.questions?.[0]?.audio_url;
    if (recording) mountPracticeAudio(recording, section, null, {replay: true});
    if (section.childElementCount) parent.append(section);
  };

  const drawDictation = () => {
    const rows = lesson.questions;
    const previous = state.roundView?.dictation_answers || {};
    const correcting = state.roundPhase === 'correction';
    const reviewingErrors = correcting && !state.roundPending
      && state.dictationCorrectionStep !== state.roundView.step;
    const reviewed = Boolean(state.result);
    const card = node('section', null, 'dictation-input-section practice-dictation');
    const full = rows.length === 1 && rows[0].input === 'long_text';
    card.append(node('p', reviewingErrors ? (window.I18N?.guided_practice_understand_the_errors_in_your_answers || "Разберите ошибки в своих ответах.")
      : correcting ? (window.I18N?.guided_practice_please_correct_the_recorded_answers_if || "Исправьте отмеченные ответы. При необходимости прослушайте запись ещё раз.")
      : full ? (window.I18N?.guided_practice_listen_to_the_record_and_record || "Прослушайте запись и запишите услышанное.")
      : (window.I18N?.guided_practice_listen_to_the_record_and_fill || "Прослушайте запись и заполните пропуски."), 'dictation-input-label'));
    const recording = lesson.audio_url || rows[0]?.audio_url;
    if (previewDocument) audio(recording, card);
    else mountPracticeAudio(recording, card, () => refreshCheck());
    const meta = node('div', null, 'dictation-input-meta');
    const filled = node('span'); filled.setAttribute('aria-live', 'polite');
    meta.append(node('strong', (window.I18N?.guided_practice_the_dictatorship_text || "Текст диктанта")), filled);
    card.append(meta);
    const passage = node('div', null, 'practice-dictation__passage');
    passage.lang = 'en';
    const fields = new Map();
    const editable = [];
    const hints = new Map();
    const allowHints = !reviewed && !Object.keys(previous).length;
    function refreshFilled() {
      const count = [...fields.values()].filter(wrap => wrap.firstElementChild.value.trim()).length;
      const solved = state.roundView?.solved_count ?? count;
      filled.textContent = correcting || reviewed ? (((window.I18N?.guided_practice_true_out_of || "Верно: {solved} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({solved: solved, length: rows.length})[name] ?? _))
        : (((window.I18N?.guided_practice_fulled_out_of || "Заполнено: {count} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({count: count, length: rows.length})[name] ?? _));
    }
    rows.forEach((q, index) => {
      const answer = previous[q.id];
      const readOnly = reviewed || reviewingErrors || (correcting ? answer?.correct === true
        : Boolean(answer && state.roundView?.question_id !== q.id));
      if (!readOnly) editable.push(q.id);
      const field = node(full ? 'textarea' : 'input', null, 'form-control practice-dictation__field');
      if (full) field.rows = 6;
      else {
        field.type = 'text';
        field.maxLength = 2000;
      }
      field.lang = 'en';
      field.spellcheck = false;
      field.autocomplete = 'off';
      field.setAttribute('autocapitalize', 'none');
      field.setAttribute('autocorrect', 'off');
      field.setAttribute('aria-label', full ? (window.I18N?.guided_practice_your_dictator || "Ваш диктант") : (window.I18N?.guided_practice_passing || "Пропуск") + " " + (index + 1));
      if (!full) {
        field.placeholder = '…';
        if (allowHints && q.dictation_hint) hints.set(field, q.dictation_hint);
      }
      field.value = readOnly ? (answer?.answer ?? state.answers[q.id] ?? '') : (state.answers[q.id] ?? answer?.answer ?? '');
      field.readOnly = readOnly;
      const wrap = node('span', null, 'practice-dictation__field-wrap');
      if (full) wrap.classList.add('practice-dictation__field-wrap--full');
      const mark = node('span', null, 'practice-dictation__mark');
      mark.setAttribute('aria-hidden', 'true');
      const announcement = node('span', null, 'visually-hidden');
      announcement.id = 'dictation-verdict-' + index;
      announcement.setAttribute('aria-live', 'polite');
      field.setAttribute('aria-describedby', announcement.id);
      wrap.append(field, mark, announcement);
      function showVerdict(correct) {
        if (typeof correct === 'boolean') {
          field.dataset.dictationVerdict = correct ? 'correct' : 'wrong';
          if (!correct) field.setAttribute('aria-invalid', 'true');
          else field.removeAttribute('aria-invalid');
          mark.textContent = correct ? '✓' : '×';
          announcement.textContent = correct ? (window.I18N?.guided_practice_true || "Верно") : (window.I18N?.guided_practice_until_wrong || "Пока неверно");
        } else {
          delete field.dataset.dictationVerdict;
          field.removeAttribute('aria-invalid');
          mark.textContent = '';
          announcement.textContent = '';
        }
      }
      if (answer && field.value === answer.answer) showVerdict(answer.correct);
      if (state.dictationHintsVisible && hints.has(field)) field.placeholder = hints.get(field) + '…';
      if (!readOnly) state.answers[q.id] = field.value;
      field.addEventListener('input', () => {
        state.answers[q.id] = field.value;
        showVerdict();
        refreshFilled();
        if (!previewDocument) refreshCheck();
        save();
      });
      fields.set(index, wrap);
    });
    const text = root.dataset.dictationText;
    const shown = new Set();
    if (text && !full) {
      text.split(/(\{\d+\})/).forEach(part => {
        const match = /^\{(\d+)\}$/.exec(part);
        const index = match ? Number(match[1]) : -1;
        if (fields.has(index) && !shown.has(index)) {
          passage.append(fields.get(index));
          shown.add(index);
        } else if (!match) passage.append(part);
      });
    }
    for (const [index, field] of fields) if (!shown.has(index)) passage.append(field, ' ');
    card.append(passage);
    if (hints.size) {
      const help = node('div', null, 'practice-dictation__hints');
      const toggle = button('', () => {
        state.dictationHintsVisible = !state.dictationHintsVisible;
        for (const [field, hint] of hints) field.placeholder = state.dictationHintsVisible ? hint + '…' : '…';
        refreshHints();
        save();
      });
      toggle.className = 'practice-dictation__hint-toggle';
      passage.id = 'dictation-passage';
      toggle.setAttribute('aria-controls', passage.id);
      function refreshHints() {
        toggle.replaceChildren(grammarIcon('lightbulb'),
          document.createTextNode(state.dictationHintsVisible
            ? lessonText((window.I18N?.guided_practice_hidden_the_suggestions || "Скрыть подсказки"), 'Hide hints') : lessonText((window.I18N?.guided_practice_showing_suggestions || "Показать подсказки"), 'Show hints')));
        toggle.setAttribute('aria-expanded', String(Boolean(state.dictationHintsVisible)));
      }
      refreshHints();
      help.append(toggle);
      card.append(help);
    }
    refreshFilled();
    if (previewDocument) {
      screen.append(card);
      return;
    }
    const wrong = rows.map((row, index) => ({...previous[row.id], index})).filter(answer => answer.correct === false);
    if ((correcting || reviewed) && state.roundView) {
      const progress = node('progress', null, 'practice-dictation__progress');
      progress.max = rows.length;
      progress.value = state.roundView.solved_count;
      progress.setAttribute('aria-label', (window.I18N?.guided_practice_well_filled_gap || "Верно заполненные пропуски"));
      card.append(progress);
    }
    if (reviewingErrors) {
      const verdict = answerVerdict(false, (window.I18N?.guided_practice_working_on_errors || "Работа над ошибками"), 'practice-reading-feedback dictation-corrections');
      verdict.append(node('p', (((window.I18N?.guided_practice_it_remains_to_be_corrected_out || "Осталось исправить: {length} из {value2}.")).replace(/\{(\w+)\}/g, (_, name) => ({length: wrong.length, value2: rows.length})[name] ?? _))));
      const list = node('ul');
      for (const answer of wrong) {
        if (!answer.expected) continue;
        const row = node('li');
        row.append(node('span', (window.I18N?.guided_practice_passing || "Пропуск") + " " + (answer.index + 1) + ': '),
          node('del', answer.answer), document.createTextNode(' → '), node('strong', answer.expected));
        list.append(row);
      }
      if (list.childElementCount) verdict.append(list);
      verdict.dataset.feedbackPanel = '';
      card.append(verdict);
    }
    const note = node('p', null, 'practice-audio__instruction');
    note.setAttribute('role', 'status');
    const check = reviewed ? button((window.I18N?.guided_practice_see_the_result || "Посмотреть результат"), () => {
      state.dictationReviewPending = false;
      save();
      draw();
      screen.scrollIntoView({block: 'start'});
    }, true) : reviewingErrors ? button((window.I18N?.guided_practice_to_correction || "К исправлениям"), () => {
      state.dictationCorrectionStep = state.roundView.step;
      save();
      draw();
      const field = screen.querySelector('.practice-dictation__field:not([readonly])');
      field?.focus();
      field?.select();
    }, true) : button(correcting ? (window.I18N?.guided_practice_check_the_correction || "Проверить исправления") : (window.I18N?.guided_practice_check_the_dictator || "Проверить диктант"),
      () => perform(submitDictationRound), true);
    check.classList.add('practice-dictation__check');
    check.dataset.check = 'true';
    function refreshCheck() {
      const played = correcting || listenedRecordings.has(recording) || Boolean(state.roundPending);
      note.textContent = reviewed ? (window.I18N?.guided_practice_the_dictatorship_is_checked_you_can || "Диктант проверен. Можете просмотреть свои ответы.")
        : !played ? (recording ? (window.I18N?.guided_practice_listen_to_the_record_completely_to || "Прослушайте запись полностью, чтобы проверить диктант.")
        : (window.I18N?.guided_practice_the_recording_is_temporarily_unavailable || "Запись временно недоступна.")) : '';
      note.hidden = !note.textContent;
      check.disabled = busy || (!reviewed && !reviewingErrors
        && (!played || !editable.length || editable.some(id => !state.answers[id]?.trim())));
    }
    refreshCheck();
    if (reviewed) note.dataset.feedbackPanel = '';
    if (reviewed || reviewingErrors) check.dataset.feedbackAction = '';
    card.append(note, check);
    const inputOrder = [...passage.querySelectorAll('input:not([readonly])')];
    inputOrder.forEach((field, index) => {
      const next = inputOrder[index + 1];
      field.enterKeyHint = next ? 'next' : 'done';
      field.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.isComposing) return;
        event.preventDefault();
        if (next) next.focus();
        else if (!check.disabled) check.focus();
      });
    });
    screen.append(card);
  };

  const setExamAttempt = value => {
    const url = new URL(location.href);
    value ? url.searchParams.set('attempt', value) : url.searchParams.delete('attempt');
    url.searchParams.delete('retry');
    url.searchParams.delete('retry_from');
    history.replaceState(history.state, '', url);
  };
  const showExamReceipt = async id => {
    const result = await request('/attempts/' + encodeURIComponent(id));
    examHistory = null;
    resultPlan = null;
    lesson ||= {type: 'final_test'};
    lesson.study_day = result.study_day;
    state = {result};
    setExamAttempt(id);
  };
  const openExamHistory = () => perform(async () => {
    examHistoryReturn = state?.result?.attempt_id;
    examHistory = await request('/attempts');
  });
  const examRetry = () => {
    const url = new URL(root.dataset.practiceRetryUrl, location.origin);
    const previous = state?.result?.attempt_id || examHistory?.attempts.find(item => item.attempt_id)?.attempt_id;
    if (previous) url.searchParams.set('retry_from', previous);
    location.assign(url);
  };
  const editExamAnswer = (index, origin) => {
    const control = screen.querySelector(`[data-exam-review-origin="${origin}-${index}"]`);
    const top = control?.getBoundingClientRect().top;
    const questionId = lesson.questions[index].id;
    state.examEdit = {index, origin, top, questionId, answer: state.answers[questionId]};
    state.index = index;
    save();
    draw();
    screen.scrollIntoView({block: 'start'});
  };
  const returnToExamReadiness = keepAnswer => {
    const {index, origin, top, questionId, answer} = state.examEdit;
    if (keepAnswer && answer !== undefined) state.answers[questionId] = answer;
    examReviewFocus = {index, origin, top};
    delete state.examEdit;
    state.index = lesson.questions.length;
    save();
    draw();
  };
  const examDocumentOwner = value => {
    if (String(value.account_id) !== root.dataset.account) {
      const error = new Error((window.I18N?.guided_practice_the_account_has_changed_open_the || "Аккаунт изменился. Открой план заново."));
      error.code = 'access_denied';
      throw error;
    }
  };
  const useResumedReceipt = (receipt, key) => {
    state = {result: receipt};
    lesson = {type: 'final_test', study_day: receipt.study_day};
    setExamAttempt(receipt.attempt_id);
    try { draftStorage().removeItem(key); } catch (_) {}
    finishRetry();
  };
  const pinExamEdition = async () => {
    if (!lesson.exam.edition_expires_at) {
      const value = await request('/start', {session_token: lesson.session_token});
      examDocumentOwner(value);
      if (value.receipt) { useResumedReceipt(value.receipt, storageKey); return; }
      lesson = value.lesson;
    }
    state.examEditionToken = lesson.session_token;
  };
  const exam = !previewDocument && finalLayout && window.LLTFinalExam?.({
    root, screen, node, button,
    onStart: () => perform(async () => {
      await pinExamEdition();
      if (state.result) return;
      state.examStarted = true;
      state.intro = false;
      save();
    }),
    onJump: index => {
      if (state.examEdit) return;
      state.index = index; save(); draw();
    },
    onReceipt: id => perform(() => showExamReceipt(id)),
    onBack: () => perform(async () => {
      examHistory = null;
      if (examHistoryReturn && !state?.result) await showExamReceipt(examHistoryReturn);
    }),
    onRetry: examRetry,
    onDispute: (id, comment) => perform(async () => {
      const current = state.result.attempt_id;
      await request('/attempts/' + encodeURIComponent(current) + '/disputes', {question_id: id, ...(comment ? {comment} : {})});
      await showExamReceipt(current);
    }),
    controls: mode => {
      const group = node('div', null, 'exam-result-controls');
      const historyLink = button((window.I18N?.guided_practice_history_of_attempts || "История попыток"), openExamHistory);
      historyLink.classList.add('exam-text-action');
      const progress = mode === 'result' && !coursePractice && state.result.navigation?.target;
      if (progress?.kind === 'progress') {
        const link = node('a', progress.label, 'lesson-result__return');
        link.href = progress.url;
        group.append(link);
      }
      if (mode === 'result' && !state.result.retry_after) {
        const retry = button((window.I18N?.guided_practice_go_the_test_again || "Пройти тест ещё раз"), examRetry);
        retry.classList.add('exam-text-action');
        group.append(retry);
      }
      if (mode !== 'result') {
        const back = node('a', coursePractice ? (window.I18N?.back_to_lessons || "К списку уроков") : (window.I18N?.back_to_daily_plan || "К плану дня"), 'lesson-result__return');
        back.href = resultExit;
        group.append(back);
      }
      group.append(historyLink);
      if (mode === 'result' && state.result.retry_after) {
        group.append(node('p', exam.limitMessage(state.result.retry_after), 'exam-limit'));
      }
      return group;
    },
    presentActions: (actions, receipt) => {
      if (receipt.english_explanation_offer_url) {
        const form = node('form', null, 'alert alert-info');
        form.method = 'post';
        form.action = receipt.english_explanation_offer_url;
        form.append(
          node('h3', (window.I18N?.guided_practice_want_to_learn_in_english || "Хотите учиться на английском?"), 'h5'),
          node('p', (window.I18N?.guided_practice_explanations_and_suggestions_will_be_in || "Объяснения и подсказки будут на английском. Вернуть русский можно в настройках.")),
        );
        const csrf = node('input');
        csrf.type = 'hidden';
        csrf.name = 'csrf_token';
        csrf.value = document.querySelector('meta[name="csrf-token"]').content;
        form.append(csrf);
        for (const [value, label, style] of [['yes', (window.I18N?.guided_practice_yes || "Да"), 'primary'], ['no', (window.I18N?.guided_practice_no || "Нет"), 'secondary']]) {
          const choice = node('button', label, 'btn btn-' + style);
          choice.type = 'submit';
          choice.name = 'accepted';
          choice.value = value;
          form.append(choice);
        }
        actions.before(form);
      }
      if (!coursePractice) {
        resultActions = actions;
        renderResultActions();
        resultActions.querySelector('a[href*="retry=true"]')?.remove();
        updateResultPlan();
        return;
      }
      const following = receipt.next_module;
      const target = receipt.navigation?.target || (following?.url ? {
        kind: 'module', label: following.next_level ? (window.I18N?.guided_practice_continue_to_the_next_level || "Продолжить на следующем уровне") : (window.I18N?.guided_practice_the_next_module || "Следующий модуль"),
        url: following.url,
      } : null);
      const continuation = receipt.navigation?.continuation;
      if (receipt.passed && continuation && target?.kind === 'module') {
        const lesson = continuation.lesson;
        if (lesson?.url) {
          const label = continuation.started ? (window.I18N?.guided_practice_continuing_the_module || "Продолжить модуль") : (window.I18N?.guided_practice_start_the_next_module || "Начать следующий модуль");
          const next = node('a', label, 'lesson-result__primary');
          next.href = lesson.url;
          actions.append(next);
          window.LessonCompletion.presentNext(next, lesson.title, lesson.number);
        }
        const label = target.number == null ? (window.I18N?.guided_practice_lessons_of_the_next_module || "Уроки следующего модуля") : (window.I18N?.guided_practice_lessons_of_the_module || "К урокам модуля") + " " + target.number;
        const overview = node('a', label, lesson?.url ? 'lesson-result__return' : 'lesson-result__primary');
        overview.href = target.url;
        actions.append(overview);
      } else if (target?.url) {
        const next = node('a', target.label, receipt.passed ? 'lesson-result__primary' : 'lesson-result__return');
        next.href = target.url;
        actions.append(next);
        if (receipt.passed && following && target.kind === 'module') {
          window.LessonCompletion.presentNext(next, following.title, null, false);
          const caption = actions.querySelector('.lesson-next__caption');
          if (caption) caption.textContent = following.level + " " + (window.I18N?.guided_practice_module || "· Модуль") + " " + following.number;
        }
      }
      const currentModule = root.dataset.finalModuleNumber;
      const backLabel = currentModule ? (window.I18N?.guided_practice_lessons_of_the_module || "К урокам модуля") + " " + currentModule :
        (receipt.passed ? (window.I18N?.guided_practice_lessons_of_the_module_2 || "Уроки пройденного модуля") : (window.I18N?.back_to_lessons || "К списку уроков"));
      const back = node('a', backLabel, 'lesson-result__return');
      back.href = resultExit;
      actions.append(back);
    },
  });
  const drawContent = () => {
    if (readingPassage) readingPassage.hidden = accountInvalid || completedResult(state?.result);
    if (readingHighlight && (readingPassage.hidden || state?.checks?.[lesson?.questions?.[state.index]?.id] !== readingHighlight.feedback)) {
      clearReadingHighlight();
    }
    quizPlayer?.media.pause();
    practiceAudio?.pause();
    practiceAudio = null;
    quizPlayer = null;
    if (!lesson || !state) return;
    if (quizFamily || discretePractice) state.intro = false;
    const q = lesson.questions?.[state.index];
    const step = q && !isFinal() && lesson.learning_steps?.find(item => item.question_ids.includes(q.id));
    const unreadStep = !discretePractice && !grammarLayout && !completionLayout && step && !state.readSteps.includes(step.id);
    const correctionRule = !discretePractice && !grammarLayout && !completionLayout && isCorrection() && lesson.correction?.theory_required && !state.theoryRead;
    const showGrammarTheory = grammarReference && !state.result && (
      !lesson.questions?.length || (!state.grammarTheorySeen && !state.index && !state.readSteps?.length
        && !state.roundView?.step && !isCorrection() && !state.pendingSubmission && !Object.keys(state.answers || {}).length)
    );
    if (grammarReference) {
      grammarReference.hidden = !showGrammarTheory;
      if (!showGrammarTheory) grammarReference.open = false;
      screen.hidden = Boolean(showGrammarTheory);
    }
    if (grammarTheoryConfirm) grammarTheoryConfirm.disabled = busy || !showGrammarTheory || Boolean(previewDocument && !q);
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
        const solvedLabel = grammarBar.querySelector('[data-quiz-solved]');
        if (solvedLabel) solvedLabel.textContent = (((window.I18N?.guided_practice_resolved_of_2 || "Решено: {solved} из {total}")).replace(/\{(\w+)\}/g, (_, name) => ({solved: solved, total: total})[name] ?? _));
        positionLabel.textContent = correcting
          ? (((window.I18N?.guided_practice_correction_remains || "Исправление · осталось {roundRemaining}")).replace("{roundRemaining}", () => state.roundView?.remaining ?? state.roundRemaining)) : (((window.I18N?.guided_practice_task_of || "Задание {position} из {total}")).replace(/\{(\w+)\}/g, (_, name) => ({position: position, total: total})[name] ?? _));
        track.setAttribute('aria-valuenow', String(percent));
        grammarBar.querySelector('#grammar-progress-fill').style.width = percent + '%';
      }
    }
    resultActions = null;
    if (finalLayout) {
      exam?.resetPlayer();
      refreshExamProgress = null;
      screen.classList.remove('exam-question');
    }
    if (audioBlankLayout) screen.querySelector('.answer-review')?.stopAudio();
    screen.querySelectorAll('audio').forEach(player => player.pause());
    screen.replaceChildren();
    if (showGrammarTheory && !finalLayout) return;
    if (dictationLayout && state.result && state.dictationReviewPending && lesson.questions.length) {
      drawDictation();
      return;
    }
    if (exam && examHistory) { exam.history(examHistory); return; }
    if (exam && state.result?.attempt_id) { exam.result(state.result); return; }
    if (exam && examOutdatedDraft) {
      const rows = examArchivedRows(examOutdatedDraft);
      exam.outdatedDraft(rows, () => perform(() => {
        try {
          archiveExamRows(rows);
        } catch (_) {
          throw new Error((window.I18N?.guided_practice_the_archive_was_not_recorded_the || "Не удалось записать архив. Прежние ответы остаются доступны на этом экране."));
        }
        examOutdatedDraft = null;
        save();
      }), lesson.exam.has_attempts || lesson.exam.retry_after ? openExamHistory : null);
      return;
    }
    if (exam && (state.intro || lesson.exam.retry_after)) {
      exam.intro(lesson, {started: state.examStarted, count: lesson.questions.filter(accepted).length,
        openHistory: openExamHistory, archives: examDraftArchives});
      return;
    }
    if (exam && state.index >= lesson.questions.length) {
      exam.submission(lesson.questions, {
        status: examAnswerStatus, display: examDisplay, answers: state.answers, pairCount: examPairCount,
        prompt: question => examInstruction(question.prompt || question.instruction),
        pending: state.pendingSubmission, previewOpen: Boolean(state.examPreviewOpen),
        onPreviewToggle: open => {
          if (open !== Boolean(state.examPreviewOpen)) { state.examPreviewOpen = open; save(); }
        },
        onEdit: editExamAnswer, submit: () => perform(submitCurrentAnswers),
      });
      return;
    }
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
        if (audioBlankLayout) panel.classList.add('lesson-result--audio-blank');
        screen.append(panel);
      }
      else screen.append(node('h2', r.correction_pending ? (window.I18N?.guided_practice_the_first_attempt_was_preserved || "Первая попытка сохранена")
        : completedResult(r) ? (window.I18N?.guided_practice_the_class_is_completed || "Занятие завершено") : finalLayout ? (window.I18N?.guided_practice_test_not_passed || "Тест не пройден") : (window.I18N?.guided_practice_there_is_something_to_repeat || "Есть что повторить"), 'h4'));
      if (finalLayout && !completedResult(r)) summary.append(node('p', (((window.I18N?.guided_practice_for_the_count || "Для зачёта — {passing_score}%.")).replace("{passing_score}", () => lesson.passing_score)), 'text-secondary'));
      const grammarFinished = grammarLayout && completedResult(r);
      const brandedScored = Boolean(panel && retryLayout && !grammarLayout && !pairLayout);
      const translationMetrics = translationPractice && translationResult(summary, r);
      const scorePresented = translationMetrics || brandedScored && (completionLayout || dictationLayout || audioBlankLayout
        ? practiceMetrics(summary, r, dictationLayout ? (window.I18N?.guided_practice_missing_is_filled || "Пропусков заполнено") : undefined)
        : window.LessonCompletion.presentScore?.(summary, r.score));
      if (grammarFinished && !theoryFinished) {
        grammarMetrics(summary, r, r.web_weighted ? lesson.learning_steps : [], isCorrection() ? first : null);
      } else if (r.web_weighted && !brandedScored && !translationMetrics) {
        summary.append(node('p', (((window.I18N?.guided_practice_results || "Итог: {score}%")).replace("{score}", () => r.score)), 'fs-3 fw-bold practice-reading-result'));
        if (pairLayout && r.units_total != null) {
          summary.append(node('p', (((window.I18N?.guided_practice_for_the_first_time_out_of || "С первого раза: {units_correct} из {units_total} пар")).replace(/\{(\w+)\}/g, (_, name) => ({units_correct: r.units_correct, units_total: r.units_total})[name] ?? _))));
          const corrected = r.units_total - r.units_correct;
          if (corrected > 0) summary.append(node('p', (((window.I18N?.guided_practice_corrected_by || "Исправлено пар: {corrected}")).replace("{corrected}", () => corrected))));
        } else {
          summary.append(node('p', (((window.I18N?.guided_practice_first_time_out_of || "С первого раза: {first_correct_count} из {total_count} · {value3}%")).replace(/\{(\w+)\}/g, (_, name) => ({first_correct_count: r.web_weighted.first_correct_count, total_count: r.total_count, value3: Math.trunc(r.web_weighted.first_score)})[name] ?? _))));
          const corrected = r.total_count - r.web_weighted.first_correct_count;
          if (corrected > 0) summary.append(node('p', (((window.I18N?.guided_practice_recommended_by || "Исправлено: {corrected}")).replace("{corrected}", () => corrected))));
        }
      } else if (!brandedScored && readingLayout && !isCorrection() && r.total_count > 0) {
        summary.append(node('p', (((window.I18N?.guided_practice_the_correct_answers || "Верных ответов: {correct_count}/{total_count}")).replace(/\{(\w+)\}/g, (_, name) => ({correct_count: r.correct_count, total_count: r.total_count})[name] ?? _)), 'fs-4 fw-bold practice-reading-result'));
      }
      if (!grammarFinished && !scorePresented && !r.web_weighted && r.score != null) summary.append(node('p', (isFinal() ? (window.I18N?.guided_practice_results_of_the_test || "Результат теста:") + " " : (window.I18N?.guided_practice_results_of_the_first_attempt || "Результат первой попытки:") + " ") + Math.trunc(r.score) + '%', 'fs-4 fw-bold'));
      if (theoryFinished) summary.append(node('p', (window.I18N?.guided_practice_theory_is_studied || "Теория изучена"), 'fs-5'));
      const units = isCorrection() ? {correct: first.first_units_correct, total: first.first_units_total, label: first.first_unit_label}
        : {correct: r.units_correct, total: r.units_total, label: r.unit_label};
      if (!grammarFinished && !brandedScored && units.total != null && !(pairLayout && r.web_weighted)) {
        const label = dictationLayout && r.web_weighted ? (window.I18N?.guided_practice_the_word_is_true_for_the || "Слов верно с первого раза") : units.label;
        summary.append(node('p', (((window.I18N?.guided_practice_of_4 || "{label}: {correct} из {total}")).replace(/\{(\w+)\}/g, (_, name) => ({label: label, correct: units.correct, total: units.total})[name] ?? _))));
      }
      if (isCorrection() && !grammarFinished && !brandedScored) summary.append(node('p', (((window.I18N?.guided_practice_corrected_out_of_the_outcome_result || "Исправлено: {correct_count} из {total_count}. Исходный результат {value3}% сохранён.")).replace(/\{(\w+)\}/g, (_, name) => ({correct_count: r.correct_count, total_count: r.total_count, value3: Math.trunc(first.first_score)})[name] ?? _))));
      if (r.correction_pending) summary.append(node('p', (window.I18N?.guided_practice_there_were_errors_in_the_first || "В первой попытке были ошибки.")));
      const actions = panel?.querySelector('.lesson-result__actions');
      resultActions = retryLayout && actions ? actions : node('div', null, 'practice-result-actions');
      if (resultActions !== actions) (actions || screen).append(resultActions);
      if (readingLayout && r.correction_pending) {
        screen.append(button((window.I18N?.guided_practice_go_to_the_correction_of_errors || "Перейти к исправлению ошибок"), () => perform(async () => {
          await load();
          replaceHistoryResult(null);
        }), true));
      } else {
        renderResultActions();
        updateResultPlan();
      }
      if (panel) {
        renderer(panel, {version: 1, ...((!grammarLayout || !r.web_weighted) && {xp_awarded: r.xp_awarded}),
          ...((audioBlankLayout || translationPractice) && {xp_rewards: practiceRewardParts(r)})});
        if (quizFamily && !translationMetrics) quizResult(summary, panel, r);
        if ((quizFamily && !translationPractice) || dictationLayout) practiceRewards(panel, r);
        if (dictationLayout) dictationResult(summary, r);
      }
      if (!grammarLayout && !(retryLayout && panel) && (!readingLayout || !completedResult(r)) && !theoryFinished && !r.web_weighted && !r.correction_pending && !isCorrection() && root.dataset.reviewOnly !== 'true') {
        screen.append(button(finalLayout ? (window.I18N?.guided_practice_repeat_the_test || "Повторить тест") : (window.I18N?.guided_practice_repeat_the_lesson || "Повторить урок"), () => perform(async () => {
          if (drafts && !await drafts.acquire()) throw new Error((window.I18N?.guided_practice_the_lesson_is_open_in_another || "Занятие открыто в другой вкладке."));
          replaceHistoryResult(null);
          try { draftStorage().removeItem(storageKey); } catch (_) {}
          await load(true);
        })));
      }
      if (!r.feedback?.length) return;
      if (audioBlankLayout && panel) {
        const review = audioBlankReview(r);
        if (review) panel.querySelector('[data-result-review]').append(review);
        return;
      }
      const review = node('details', null, 'my-3');
      review.append(node('summary', (window.I18N?.guided_practice_understanding_of_answers || "Разбор ответов")));
      (panel?.querySelector('[data-result-review]') || screen).append(review);
      let previousTheme;
      r.feedback.forEach(f => {
        if (grammarLayout && lesson.learning_steps?.length) {
          const theme = lesson.learning_steps.find(step => step.question_ids.includes(f.id))?.title;
          if (theme && theme !== previousTheme) review.append(node('h3', theme, 'grammar-review-topic'));
          previousTheme = theme;
        }
        if (translationPractice) {
          const question = lesson.questions?.find(q => q.id === f.id);
          const answer = readingAnswerLabel(question, f.answer_display || f.answer);
          const resolution = f.web_resolution;
          const corrected = resolution?.rank > 1 ? readingAnswerLabel(question, resolution.answer) : null;
          const reference = f.correct ? null : f.expected;
          const card = node('section', null, 'practice-reading-feedback');
          card.append(node('h3', f.prompt || (window.I18N?.guided_practice_answer_to_the_task || "Ответ к заданию"), 'h5'),
            node('p', `${resolution ? (window.I18N?.guided_practice_the_first_translation || "Первый перевод") : (window.I18N?.guided_practice_your_translation || "Ваш перевод")}: ${answer}`));
          if (corrected && corrected !== reference) card.append(node('p', (window.I18N?.guided_practice_your_correct_translation || "Ваш исправленный перевод:") + " " + corrected));
          card.append(window.TranslationFeedback.render(node('div'), {
            correct: f.correct,
            issue: !f.correct && question && isChoiceQuestion(question) ? 'choice' : null,
            reference,
            followup: corrected ? correctedAttemptLabel(resolution.rank) + '.' : null,
          }));
          review.append(card);
          return;
        }
        if (readingLayout || r.web_weighted) {
          appendReadingFeedback(review, lesson.questions?.find(q => q.id === f.id), f, {title: f.prompt || (window.I18N?.guided_practice_answer_to_the_task || "Ответ к заданию")});
          if (quizFamily || f.review_audio_url) quizContext(review.lastElementChild, f);
          return;
        }
        const card = node('article', null, 'card card-body my-3');
        const answer = node('p', (window.I18N?.guided_practice_your_answer_is || "Твой ответ:") + " " + (f.answer_display || f.answer)); answer.style.whiteSpace = 'pre-wrap';
        card.append(node('h3', f.correct ? (window.I18N?.guided_practice_true || "Верно") : (window.I18N?.guided_practice_we_understand_the_answer || "Разберём ответ"), 'h5'), node('p', f.prompt), answer);
        if (!f.correct) {
          const expected = node('p', (window.I18N?.guided_practice_the_sample || "Образец:") + " " + f.expected); expected.style.whiteSpace = 'pre-wrap';
          card.append(expected, node('p', f.explanation));
        }
        review.append(card);
      });
      return;
    }
    if (correctionRule) {
      screen.append(node('h2', readingLayout ? (window.I18N?.guided_practice_read_the_text_before_correction || "Перечитай текст перед исправлениями") : (window.I18N?.guided_practice_repeat_the_rule_before_correction || "Повторим правило перед исправлениями"), 'h4'));
      if (readingLayout) {
        if (!readingPassage) story(screen);
      } else blocks(screen, lesson.theory);
      screen.append(button(readingLayout ? (window.I18N?.guided_practice_to_correction || "К исправлениям") : (window.I18N?.guided_practice_the_rule_repeated_to_correction || "Правило повторил — к исправлениям"), () => { state.theoryRead = true; save(); draw(); }, true)); return;
    }
    if (grammarLayout && !lesson.questions.length) {
      const rule = node('section', null, 'practice-grammar-rule');
      blocks(rule, lesson.theory);
      screen.append(rule);
      if (!previewDocument) screen.append(button(state.pendingSubmission ? (window.I18N?.guided_practice_repeat_the_preservation || "Повторить сохранение") : (window.I18N?.guided_practice_i_understand_the_rule || "Я понял(а) правило"),
        () => perform(submitCurrentAnswers), true));
      return;
    }
    if (!grammarLayout && !completionLayout && !readingPassage && state.intro) {
      screen.append(node('p', isFinal()
        ? (((window.I18N?.guided_practice_for_counting_answer_all_questions_answers || "Для зачёта — {passing_score}%. Ответь на все вопросы. Ответы можно изменить до отправки. Результат и разбор появятся после завершения теста.")).replace("{passing_score}", () => lesson.passing_score))
        : lesson.web_round ? (window.I18N?.guided_practice_answer_all_questions_then_correct_the || "Ответь на все вопросы, затем исправь ошибки в этом же уроке. Чем раньше дан верный ответ, тем выше итог.")
        : (((window.I18N?.guided_practice_for_counting_answer_all_questions_after || "Для зачёта — {passing_score}%. Ответь на все вопросы. После проверки каждого ответа можно идти дальше. Результат — по первым ответам.")).replace("{passing_score}", () => lesson.passing_score))));
      if (lesson.instruction) screen.append(node('p', lesson.instruction)); audio(lesson.audio_url);
      if (readingLayout) story(screen);
      else if (!isFinal() && !errorReview) blocks(screen, lesson.theory);
      screen.append(button(isFinal() ? (window.I18N?.guided_practice_start_the_test || "Начать тест") : (window.I18N?.guided_practice_to_tasks || "К заданиям"), () => { state.intro = false; save(); draw(); }, true)); return;
    }
    if (state.roundPhase === 'ready') {
      screen.append(node('h2', (window.I18N?.guided_practice_all_errors_are_corrected || "Все ошибки исправлены"), 'h4'),
        button((window.I18N?.guided_practice_to_the_conclusion || "К итогу"), () => perform(async () => {
          const response = await request('/round-check', {session_token: lesson.session_token,
            step: state.roundView.step, question_id: '', answer: ''});
          advanceRound(response.round); save();
        }), true));
      return;
    }
    if (dictationLayout && lesson.questions.length) {
      drawDictation();
      return;
    }
    if (state.index >= lesson.questions.length) {
      if (readingPreview) {
        const correct = Object.values(state.checks).filter(result => result.correct).length;
        screen.append(node('h2', (window.I18N?.guided_practice_preview_is_completed || "Предпросмотр завершён"), 'h4'),
          node('p', (((window.I18N?.guided_practice_the_correct_answers_are_out_of || "Верных ответов: {correct} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({correct: correct, length: lesson.questions.length})[name] ?? _))),
          button((window.I18N?.guided_practice_starting_first || "Начать сначала"), () => perform(() => load(true)), true));
        return;
      }
      screen.append(node('h2', isFinal() ? (window.I18N?.guided_practice_check_the_answers_before_shipping || "Проверь ответы перед отправкой") : isCorrection() ? (window.I18N?.guided_practice_keep_the_correction || "Сохраним исправления") : (window.I18N?.guided_practice_the_first_round_is_completed || "Первый круг завершён"), 'h4'));
      if (state.pendingSubmission) screen.append(node('p', (window.I18N?.guided_practice_until_the_result_is_confirmed_we || "Отправка начата. Пока результат не подтверждён, повторяем ту же попытку без изменения ответов.")));
      lesson.questions.forEach((q, index) => {
        const row = node('article', null, 'card card-body my-3');
        const answer = node('p', q.prompt + '\n' + display(q, isFinal() ? state.answers[q.id] : state.first[q.id] || state.answers[q.id]));
        answer.style.whiteSpace = 'pre-wrap'; row.append(answer);
        if (isFinal() && !state.pendingSubmission) row.append(button((window.I18N?.guided_practice_change_the_answer || "Изменить ответ") + " " + (index + 1), () => { state.index = index; save(); draw(); }));
        screen.append(row);
      });
      screen.append(button((window.I18N?.guided_practice_preserve_the_result || "Сохранить результат"), () => perform(submitCurrentAnswers), true)); return;
    }
    if (unreadStep) {
      screen.append(node('h2', step.title, 'h4'));
      blocks(screen, step.theory, step.title);
      screen.append(button((window.I18N?.guided_practice_the_rule_is_clear_to_practice || "Правило понятно — к практике"), () => {
        state.readSteps.push(step.id); save(); draw();
      }, true)); return;
    }
    const questionCard = readingPassage ? node('section', null, 'reading-question-card')
      : finalLayout && exam ? node('section', null, 'exam-card')
      : lessonCardLayout ? node('section', null, 'grammar-lesson-card') : screen;
    if (completionLayout && (state.roundPhase === 'correction' || isCorrection())) {
      questionCard.append(node('p', lessonText((window.I18N?.guided_practice_fix_tasks_in_which_there_were || "Исправьте задания, в которых были ошибки."),
        'Correct the answers you got wrong.'), 'sentence-practice-correction'));
    }
    if (lessonCardLayout) screen.append(questionCard);
    const questionAction = (label, action, next = false) => {
      const control = button(label, action, true);
      if (lessonCardLayout) {
        control.classList.add('grammar-lesson-card__action');
        if (next) control.append(grammarIcon('arrow-right'));
      }
      if (state.checks[q.id]) {
        questionCard.lastElementChild.dataset.feedbackPanel = '';
        control.dataset.feedbackAction = '';
      }
      questionCard.append(control);
      return control;
    };
    let progress;
    if (state.roundPhase === 'correction') {
      progress = (window.I18N?.guided_practice_correction_remaining_tasks || 'Исправление · осталось заданий: {roundRemaining}')
        .replace('{roundRemaining}', () => state.roundRemaining);
    } else {
      const translations = window.I18N || {};
      const message = isCorrection()
        ? translations.guided_practice_correction_progress || 'Исправление {current} из {total}'
        : readingPassage
          ? translations.guided_practice_task_progress || 'Задание {current} из {total}'
          : translations.guided_practice_question_progress || 'Вопрос {current} из {total}';
      progress = message.replace('{current}', () => state.index + 1).replace('{total}', () => lesson.questions.length);
    }
    const position = node('p', progress, 'text-secondary');
    if (exam) {
      screen.classList.add('exam-question');
      refreshExamProgress = exam.navigator(lesson.questions, state.index, examAnswerStatus, state.examEdit);
      screen.append(questionCard);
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
    } else if (!lessonCardLayout && !exam) screen.append(position);
    const feedback = state.checks[q.id];
    const orderPrompt = q.input === 'order' && (q.prompt === q.instruction ||
      q.prompt === lessonText('Собери предложение', 'Put the sentence together'))
      ? '' : q.prompt;
    if (finalLayout) {
      if (q.input === 'match') {
        questionCard.append(node('h2', examInstruction(q.instruction || orderPrompt), 'exam-match-instruction'));
      } else {
        if (q.instruction && q.instruction !== orderPrompt &&
          !(orderPrompt && q.instruction === lessonText('Выбери ответ', 'Choose an answer'))) {
          questionCard.append(node('p', examInstruction(q.instruction), 'text-secondary mb-1'));
        }
        if (orderPrompt) questionCard.append(node('h2', examInstruction(orderPrompt), 'h4 mb-3'));
      }
    } else if (quizFamily) {
      const instruction = listeningLayout ? orderPrompt || q.instruction
        : translationQuizLayout ? q.instruction.split('\n')[0] : q.instruction;
      questionCard.append(node('h2', instruction, 'grammar-instruction quiz-family__instruction'));
      if (dialogueLayout) questionCard.append(quizDialogue(q, feedback));
      if (translationQuizLayout) {
        const source = node('div', null, 'quiz-family__source');
        source.append(node('span', lessonText((window.I18N?.guided_practice_russian || "Русский"), 'Prompt')), node('p', orderPrompt));
        questionCard.append(source);
        if (q.target_construction) questionCard.append(node('p',
          lessonText((window.I18N?.guided_practice_use_the_design || "Используйте конструкцию:") + " ", 'Use this construction: ') + q.target_construction, 'quiz-family__target'));
        if (!feedback) translationSupport(q, questionCard);
      }
    } else if (audioBlankLayout) {
      const instruction = q.input === 'choice' ? (window.I18N?.guided_practice_listen_to_the_phrase_and_select || "Прослушайте фразу и выберите пропущенное слово.")
        : (window.I18N?.guided_practice_listen_to_the_phrase_and_write || "Прослушайте фразу и напишите пропущенное слово.");
      questionCard.append(node('h2', lessonText(instruction, q.instruction), 'grammar-instruction'));
    } else if (translationLayout) {
      questionCard.append(node('h2', lessonText((window.I18N?.guided_practice_translate_into_english || "Переведите на английский."), q.instruction), 'grammar-instruction'));
      const source = node('div', null, 'practice-translation-source');
      source.append(node('span', lessonText((window.I18N?.guided_practice_russian || "Русский"), 'Prompt')), node('p', orderPrompt));
      questionCard.append(source);
      if (!feedback) translationSupport(q, questionCard);
    } else if (lessonCardLayout) {
      const prompt = node('div', null, 'grammar-question-heading');
      prompt.append(node('h2', q.web_instruction || q.instruction, 'grammar-instruction'),
        node('p', q.web_answer_format || '', 'grammar-answer-format'));
      if (orderPrompt) prompt.append(completionLayout
        ? completionPrompt(q, state.checks[q.id]) : grammarPrompt(q, state.checks[q.id]));
      questionCard.append(prompt);
    } else {
      questionCard.append(node('h2', readingPassage && readingBoolean(q)
        ? lessonText((window.I18N?.guided_practice_true_or_wrong || "Верно или неверно?"), 'True or false?') : q.instruction, 'h5'));
      if (orderPrompt) questionCard.append(node('p', orderPrompt, 'fs-4 fw-bold'));
    }
    if (q.context && !audioBlankLayout) questionCard.append(node('p', q.context));
    const recording = q.audio_url || (!readingPassage && lesson.audio_url);
    if (listeningLayout && !previewDocument) mountQuizAudio(q, questionCard, feedback);
    else if (audioBlankLayout) {
      mountPracticeAudio(recording, questionCard, () => {
        const check = questionCard.querySelector('[data-check]');
        if (check) check.disabled = busy || !mayCheck(q);
        const note = questionCard.querySelector('[data-audio-blank-note]');
        if (note) note.hidden = true;
      });
      questionCard.append(audioBlankPrompt(q, feedback));
    } else if (recording) { if (exam) exam.audio(recording, questionCard); else audio(recording, questionCard); }
    if (q.image_url) { const img = node('img'); img.src = q.image_url; img.alt = (window.I18N?.guided_practice_illustration_of_the_task || "Иллюстрация к заданию"); img.className = 'img-fluid my-3'; questionCard.append(img); }
    if (q.video_url || lesson.video_url) { const video = node('video'); video.controls = true; video.src = q.video_url || lesson.video_url; video.className = 'w-100 my-3'; questionCard.append(video); }
    const beNegation = grammarLayout && Array.isArray(q.web_be_negation);
    const negativeAnswer = beNegation && feedback?.correct ? (feedback.answer_display || feedback.answer || '').trim() : '';
    const showNegativeAnswer = /^(he is not tired|he isnt tired)$/.test(
      negativeAnswer.toLowerCase().replace(/ʼ|\p{P}/gu, '').replace(/\s+/g, ' '));
    if (!isFinal() && !translationPractice && !audioBlankLayout && !showNegativeAnswer && q.translation && lesson.support_mode === 'inline') questionCard.append(node('p', q.translation, 'text-secondary'));
    if (!isFinal() && !translationPractice && !audioBlankLayout && !showNegativeAnswer && q.translation && lesson.support_mode === 'toggle') {
      const translation = node('details', null, 'my-2'); translation.append(node('summary', (window.I18N?.guided_practice_show_translation || "Показать перевод")), node('p', q.translation)); questionCard.append(translation);
    }
    let reference = readingPassage;
    if (!reference && ['reading','text','listening_immersion_quiz'].includes(lesson.type) && lesson.theory?.length) {
      reference = node('details', null, 'my-3');
      reference.id = 'practice-lesson-text';
      reference.append(node('summary', (window.I18N?.guided_practice_text_of_lesson || "Текст урока")));
      if (readingLayout) story(reference);
      else blocks(reference, lesson.theory);
      screen.append(reference);
    }
    if (errorReview && Number.isInteger(q.passage_index)) {
      const passage = lesson.theory?.[q.passage_index];
      if (passage) blocks(questionCard, [passage]);
    }
    const helpBlocks = quizFamily || completionLayout || discretePractice || errorReview || q.theory_help?.length
      ? q.theory_help : (grammarLayout && step?.theory) || lesson.theory;
    if (!isFinal() && (!readingLayout || q.theory_help?.length)
        && (quizFamily || grammarLayout || completionLayout || ['inline', 'toggle'].includes(lesson.support_mode)) && (beNegation || helpBlocks?.length)) {
      const details = node('details', null, lessonCardLayout ? 'grammar-question-help' : 'my-3');
      const summary = node('summary');
      if (lessonCardLayout) {
        const label = node('span', null, 'grammar-question-help__label');
        label.append(grammarIcon('book-open'), document.createTextNode((window.I18N?.guided_practice_rule_to_task || "Правило к заданию")));
        summary.append(label);
        const body = node('div', null, 'grammar-question-help__body');
        if (beNegation) {
          presentBeNegation(body, q.web_be_negation);
        } else {
          blocks(body, grammarLayout ? grammarRuleBlocks(helpBlocks, [q]) : helpBlocks,
            (window.I18N?.guided_practice_rule_to_task || "Правило к заданию"), 'grammar-question-help__rule');
          if (grammarLayout) presentGrammarForms(body, q.web_grammar_forms);
        }
        details.append(summary, body);
      } else {
        summary.textContent = (window.I18N?.guided_practice_rule_to_task || "Правило к заданию");
        details.append(summary);
        blocks(details, helpBlocks);
      }
      questionCard.append(details);
    }
    const help = state.help[q.id] || q.correction_help;
    if (!isFinal() && help?.hint && (!readingLayout || !state.checks[q.id])) questionCard.append(node('p', help.hint, 'text-secondary'));
    if (!previewDocument && completionLayout && q.web_has_hint && !feedback) questionCard.append(completionHint(q));
    input(q, questionCard);
    if (previewDocument) {
      const back = button('Предыдущее задание', () => { state.index -= 1; draw(); });
      const next = button('Следующее задание', () => { state.index += 1; draw(); }, true);
      back.disabled = state.index === 0;
      next.disabled = state.index >= lesson.questions.length - 1;
      questionCard.append(back, next);
      return;
    }
    if (isFinal()) {
      const actions = node('div', null, 'exam-step-actions');
      if (exam && state.examEdit) {
        actions.classList.add('exam-edit-actions');
        actions.append(button((window.I18N?.guided_practice_cancellation || "Отмена"), () => returnToExamReadiness(false)),
          button((window.I18N?.guided_practice_save_the_answer || "Сохранить ответ"), () => returnToExamReadiness(true), true));
        questionCard.append(actions,
          node('p', (window.I18N?.guided_practice_after_saving_you_will_return_to || "После сохранения вы вернётесь к просмотру ответов."), 'exam-edit-position'));
        return;
      }
      const back = button((window.I18N?.guided_practice_back || "Назад"), () => { state.index -= 1; save(); draw(); });
      back.disabled = state.index === 0;
      const next = button(state.index === lesson.questions.length - 1 ? (window.I18N?.guided_practice_to_check_the_answers || "К проверке ответов") : (window.I18N?.guided_practice_further || "Дальше"), () => {
        state.index += 1; save(); draw(); screen.scrollIntoView({block: 'start'});
      }, true);
      actions.append(back, next);
      questionCard.append(actions);
      if (q.input === 'match') {
        const hint = node('p', (window.I18N?.guided_practice_this_task_can_be_completed_later || "Можно закончить это задание позже."), 'exam-match-skip');
        hint.dataset.examMatchSkip = '';
        hint.hidden = accepted(q);
        questionCard.append(hint);
      }
      return;
    }
    if (feedback) {
      if (!lessonCardLayout && !translationPractice) window.AnswerDiff?.append(questionCard, feedback);
      if (translationPractice) {
        const detail = feedback.web_translation_feedback || {};
        const issue = detail.issue || (feedback.translation_needs_english ? 'english_required'
          : !feedback.correct && isChoiceQuestion(q) ? 'choice' : null);
        const supportedReport = !errorReview && (translationQuizLayout || (q.web_translation_dispute && lesson.web_round
          && (feedback.answer || '').length <= 500 && !/[<>\x00-\x1f]/.test(feedback.answer || '')));
        const canReport = supportedReport && !feedback.correct && !feedback.translation_needs_english
          && (translationQuizLayout || (!issue && /[a-z]/i.test(feedback.answer || '')))
          && root.dataset.reviewOnly !== 'true';
        const box = window.TranslationFeedback.render(node('div'), {
          correct: feedback.correct, issue, punctuation: detail.punctuation, answer: feedback.answer,
          reference: !feedback.correct && !(isChoiceQuestion(q)
            && correctReadingOption(q, state.answers[q.id], feedback) !== undefined) ? feedback.expected : null,
          message: canReport ? (window.I18N?.guided_practice_you_may_also_accept_your_translation || "Возможно, ваш перевод тоже допустим.") : null,
          followup: !feedback.correct && state.roundPhase === 'first' && lesson.web_round
            ? (window.I18N?.guided_practice_we_will_return_to_this_task || "К этому заданию вернёмся после первого круга.") : null,
        });
        if (canReport) dispute(box, q, feedback);
        questionCard.append(box);
      } else if (lessonCardLayout) {
        const correcting = state.roundPhase === 'correction' || isCorrection();
        const acceptedTypo = feedback.correct && feedback.typo;
        const box = answerVerdict(feedback.correct,
          feedback.correct ? (correcting ? (window.I18N?.guided_practice_the_error_is_corrected || "Ошибка исправлена!") : acceptedTypo ? (window.I18N?.guided_practice_the_answer_is_accepted || "Ответ принят!") : (window.I18N?.guided_practice_it_is_true || "Верно!"))
            : (window.I18N?.guided_practice_until_wrong || "Пока неверно"));
        const hasDiff = window.AnswerDiff?.append(box, feedback);
        if (!hasDiff && !feedback.correct && feedback.expected && !dialogueLayout && !listeningLayout && !audioBlankLayout) {
          if (orderingLayout) {
            box.append(node('p', (window.I18N?.guided_practice_the_right_order || "Правильный порядок"), 'grammar-verdict__label'),
              node('p', feedback.expected));
          } else if (completionLayout) {
            box.append(node('p', (window.I18N?.guided_practice_the_correct_answer || "Верный ответ:") + " " + feedback.expected));
          } else if (q.prompt.split(/_{2,}/).length === 2 && !feedback.expected.includes(' / ') && /[a-z]/i.test(feedback.expected)) {
            box.append(node('p', (window.I18N?.guided_practice_true_phrase || "Верная фраза"), 'grammar-verdict__label'),
              grammarPrompt(q, {correct: true, answer: feedback.expected}));
          } else box.append(node('p', (window.I18N?.guided_practice_the_correct_answer || "Верный ответ:") + " " + (quizLayout ? readingAnswerLabel(q, feedback.expected) : feedback.expected)));
        }
        if (showNegativeAnswer) {
          showCheckedBeNegation(box, negativeAnswer);
        } else {
          if (feedback.explanation && feedback.explanation !== feedback.expected
              && (!(quizFamily || completionLayout)
                || ![lessonText('Сравни свой ответ с образцом:' + " ", 'Compare your answer with the example: '),
                  lessonText('Сравни свой ответ с правильным вариантом:' + " ", 'Compare your answer with the correct one: ')]
                  .some(prefix => feedback.explanation === prefix + feedback.expected))) box.append(node('p', feedback.explanation));
          if (grammarLayout && q.translation && !['inline', 'toggle'].includes(lesson.support_mode)) box.append(node('p', q.translation));
        }
        if (!feedback.correct && !correcting && lesson.web_round) box.append(node('p', (window.I18N?.guided_practice_we_will_return_to_this_task || "К этому заданию вернёмся после первого круга.")));
        if (quizFamily || feedback.review_audio_url) quizContext(box, feedback);
        dispute(box, q, feedback);
        questionCard.append(box);
      } else if (compactLayout || completionLayout || audioBlankLayout || dictationLayout || orderingLayout || translationLayout) {
        appendReadingFeedback(questionCard, q, feedback, {reference});
      } else {
        const box = node('div', null, feedback.correct ? 'alert alert-success' : 'alert alert-warning');
        box.setAttribute('role', 'status');
        box.append(node('h3', feedback.correct ? (window.I18N?.guided_practice_true || "Верно") : (window.I18N?.guided_practice_we_understand_the_answer || "Разберём ответ"), 'h5'));
        if (!feedback.correct) {
          if (!isCorrection() && !Array.isArray(feedback.diff)) box.append(node('p', (window.I18N?.guided_practice_the_sample || "Образец:") + " " + feedback.expected));
          if (feedback.explanation) box.append(node('p', feedback.explanation));
        }
        dispute(box, q, feedback);
        screen.append(box);
      }
      if (lesson.web_round) {
        const label = state.roundView.result ? (window.I18N?.guided_practice_to_the_conclusion || "К итогу")
          : state.roundPhase === 'first' && state.roundView.phase === 'correction' ? (window.I18N?.guided_practice_to_correction || "К исправлениям") : (window.I18N?.guided_practice_further || "Дальше");
        questionAction(label, nextRoundQuestion, true);
      } else if ((isCorrection() || root.dataset.reviewOnly === 'true') && !feedback.correct) {
        questionAction((window.I18N?.guided_practice_try_again_2 || "Попробовать ещё раз"), () => { delete state.checks[q.id]; delete state.fragments[q.id]; if (help?.segments?.length) state.answers[q.id] = help.segments.map(s => s.text).join(' '); save(); draw(); });
      } else questionAction((window.I18N?.guided_practice_further || "Дальше"), () => { state.index += 1; save(); draw(); screen.scrollIntoView({block: 'start'}); }, true);
      // Keep the next action above the site's fixed mobile navigation.
      const action = questionCard.lastElementChild;
      const clearFeedbackOnMobile = (quizFamily || completionLayout || discretePractice || readingPassage) && window.innerWidth <= 768;
      action.style.scrollMarginBottom = clearFeedbackOnMobile
        ? 'calc(9rem + env(safe-area-inset-bottom))' : 'calc(6rem + env(safe-area-inset-bottom))';
      action.scrollIntoView(clearFeedbackOnMobile ? {block: 'end', behavior: 'instant'} : {block: 'nearest'});
    } else {
      if (audioBlankLayout && !listenedRecordings.has(recording)) {
        const note = node('p', recording
          ? lessonText((window.I18N?.guided_practice_listen_to_the_record_completely_to_2 || "Прослушайте запись полностью, чтобы проверить ответ."), 'Listen to the entire recording before checking your answer.')
          : lessonText((window.I18N?.guided_practice_the_recording_is_temporarily_unavailable || "Запись временно недоступна."), 'The recording is temporarily unavailable.'), 'practice-audio__instruction');
        note.dataset.audioBlankNote = '';
        questionCard.append(note);
      }
      const check = questionAction((window.I18N?.guided_practice_check_the_answer || "Проверить ответ"), () => perform(async () => {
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
      check.dataset.check = 'true'; check.disabled = busy || !mayCheck(q);
    }
  };
  const draw = () => {
    const restoreFocus = focusAfterDraw || screen.contains(document.activeElement);
    drawContent(); focusAfterDraw = false;
    updateStorageWarning();
    if (examReviewFocus) {
      const {origin, index, top} = examReviewFocus;
      examReviewFocus = null;
      const target = screen.querySelector(`[data-exam-review-origin="${origin}-${index}"]`);
      if (target) {
        target.focus({preventScroll: true});
        const restorePosition = () => {
          if (!target.isConnected || document.activeElement !== target) return;
          if (Number.isFinite(top)) window.scrollBy({top: target.getBoundingClientRect().top - top, behavior: 'instant'});
          const bounds = target.getBoundingClientRect();
          if (bounds.top < 56 || bounds.bottom > window.innerHeight - (window.innerWidth <= 575 ? 120 : 60)) {
            target.scrollIntoView({block: 'center', behavior: 'instant'});
          }
        };
        restorePosition();
        requestAnimationFrame(() => requestAnimationFrame(restorePosition));
        return;
      }
    }
    if (lesson && state?.previousRevision && !accountInvalid && !finalLayout) {
      const previous = state.previousRevision;
      const details = node('details', null, 'card card-body my-3');
      details.append(node('summary', (window.I18N?.guided_practice_previous_responses_to_updated_materials || "Предыдущие ответы к обновлённому материалу")));
      details.append(node('p', (window.I18N?.guided_practice_these_answers_are_saved_separately_and || "Материал изменился. Эти ответы сохранены отдельно и не отправляются в новой попытке.")));
      Object.entries(previous.answers || {}).forEach(([id, answer]) => {
        const question = (previous.questions || []).find(q => q.id === id);
        const text = node('p', (question?.prompt || (window.I18N?.guided_practice_answer || "Ответ") + " " + id) + '\n' + (question ? display(question, answer) : answer));
        text.style.whiteSpace = 'pre-wrap'; details.append(text);
      });
      screen.append(details);
    }
    if (restoreFocus && !(finalLayout && document.activeElement?.closest('.exam-navigator-grid'))) {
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
    let expiredDraft, examLimit;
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
          if (finalLayout && !pending.pendingLesson.exam) {
            state.result = await fetchJson(root.dataset.finalLegacyEndpoint + '/submit', state.pendingSubmission);
          } else {
            state.result = await (exam ? submitExamOutbox() : request('/submit', state.pendingSubmission));
          }
          delete state.pendingSubmission; delete state.pendingLesson;
          if (finalLayout && state.result.attempt_id) setExamAttempt(state.result.attempt_id);
          else rememberResult(state.result);
          try { draftStorage().removeItem(storageKey); } catch (_) {}
          clearGrammarPracticeRequest();
          finishRetry();
          draw(); return;
        } catch (error) {
          if (exam && error.code === 'attempts_exhausted') {
            examLimit = error.retryAfter;
            expiredDraft = pending;
          } else if (error.code === 'lesson_changed' || finalLayout && error.code === 'edition_unavailable') {
            expiredDraft = pending;
            // A changed authored revision cannot reuse checked answers. Keep
            // the old draft separately and let Refresh open the current copy.
            if (!finalLayout) try {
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
    if (root.dataset.weightedPractice === 'true' && root.dataset.reviewOnly !== 'true' && (quizFamily || !legacy)) {
      params.push('weighted=1');
      if (translationPractice) params.push('translation_help=1');
      if (!fresh && existing?.roundId) {
        params.push('round=' + encodeURIComponent(existing.roundId));
        if ((quizFamily || audioBlankLayout) && existing.quizRetry) params.push('resume_retry=1');
      }
    }
    let document;
    if (exam && !fresh && !newPracticeAttempt) {
      const candidate = expiredDraft || browserFirst || (!browserDraftAvailable ? memoryDraft : null);
      if (candidate?.examEditionToken) {
        try {
          document = await request('/resume', {session_token: candidate.examEditionToken});
        } catch (error) {
          if (error.code === 'attempts_exhausted') examLimit = error.retryAfter;
          else if (error.code !== 'edition_unavailable') throw error;
        }
        if (document?.receipt) {
          examDocumentOwner(document);
          useResumedReceipt(document.receipt, firstDraftKey);
          draw();
          return;
        }
      }
    }
    // A retry after a failed /start must keep the ID of the attempt it was opening.
    if (fresh && requestId) requestId = newRequestId();
    document ||= root.dataset.startId
      ? await request('/start', {item_id: root.dataset.startId, request_id: requestId})
      : await request(params.length ? '?' + params.join('&') : '');
    examDocumentOwner(document);
    lesson = document.lesson;
    if (exam && examLimit) lesson.exam.retry_after ||= examLimit;
    const goal = root.querySelector('#practice-goal');
    if (goal) { goal.textContent = lesson.learning_goal ? (window.I18N?.guided_practice_the_goal || "Цель:") + " " + lesson.learning_goal : ''; goal.hidden = !lesson.learning_goal; }
    const attempt = lesson.correction?.attempt_id || 'first';
    storageKey = draftPrefix + attempt;
    const revision = lesson.exam?.draft_revision || lesson.content_revision || JSON.stringify(lesson.questions);
    let draft; try { draft = JSON.parse(stored(storageKey)); } catch (_) {}
    if (!draft && !fresh && coursePractice && !retryRequested) {
      // Pre-upgrade browser drafts came from the plan-gated editor. Copy
      // input, but replay any signed pending submission only in that mode.
      let previous; try { previous = JSON.parse(stored(lessonKey + attempt)); } catch (_) {}
      if (!previous?.pendingSubmission) draft = previous;
    }
    if (!draft && !fresh && !browserDraftAvailable && !expiredDraft) draft = memoryDraft;
    if (finalLayout && expiredDraft?.revision === revision) {
      draft = expiredDraft;
      delete draft.pendingSubmission; delete draft.pendingLesson;
      expiredDraft = null;
    }
    const compatibleDraft = draft?.revision === revision && (!draft.lessonType || draft.lessonType === lesson.type)
      // This editor did not previously support finals. An untyped legacy
      // draft cannot be carried into an assessment without feedback.
      && (!isFinal() || draft.lessonType === 'final_test');
    const previous = expiredDraft || (!fresh && draft && !compatibleDraft ? draft : null);
    if (previous && !expiredDraft && !finalLayout) {
      try { draftStorage().setItem(storageKey + ':expired:' + Date.now(), JSON.stringify(previous)); } catch (_) { browserDraftAvailable = false; }
    }
    // A stored receipt can identify a server round but has no editable state.
    const editableDraft = (!retryLayout || draft?.answers) && (!newPracticeAttempt || draft?.roundId);
    state = !fresh && !expiredDraft && compatibleDraft && !draft.result && editableDraft ? draft : {
      revision, lessonType: lesson.type, index: 0, answers: {...((isFinal() || quizFamily) && !fresh && !newPracticeAttempt ? lesson.resume_answers : lesson.correction?.previous_answers || {})}, first: {}, checks: {},
      help: {}, fragments: {}, levels: {}, readSteps: [], theoryRead: false,
      intro: !quizFamily && !grammarLayout && !completionLayout && !readingPassage && !isCorrection() && (isFinal() || !(lesson.learning_steps || []).length),
      previousRevision: !finalLayout && previous ? {questions: previous.draftQuestions || [], answers: {...previous.first, ...previous.answers}}
        : !fresh ? draft?.previousRevision : undefined
    };
    if (exam && !fresh && !newPracticeAttempt) {
      // Older drafts marked a started test by hiding the intro, or by storing
      // a cursor/answer. Preserve that intent even with no completed answers.
      state.examStarted = Boolean(state.examStarted || !state.intro || state.index > 0
        || Object.keys(state.answers).length);
      const openingDraft = (performance.getEntriesByType('navigation')[0]?.type ?? 'navigate') !== 'reload';
      if (lesson.exam.retry_after || (state.examStarted && openingDraft)) state.intro = true;
    }
    if (lesson.web_round) {
      if (quizFamily || audioBlankLayout) state.quizRetry = newPracticeAttempt || existing?.quizRetry === true;
      const round = lesson.web_round;
      if (translationPractice && state.roundId !== round.id) {
        delete state.translationHelp;
        delete state.translationHelpOpen;
      }
      if (dictationLayout && !fresh && compatibleDraft && draft.roundId === round.id && draft.dictationReviewPending) {
        state.dictationReviewPending = true;
      }
      const sameCursor = state.roundId === round.id && state.roundView?.step === round.step
        && state.roundView?.question_id === round.question_id && state.roundView?.phase === round.phase;
      if (!sameCursor) {
        const safeUnsent = !newPracticeAttempt && round.step === 0 && state.roundView?.step === 0;
        delete state.roundPending;
        if (!safeUnsent && !dictationLayout) {
          state.answers = quizFamily && !newPracticeAttempt
            ? {...lesson.resume_answers, ...(!existing?.roundId ? state.answers : {})} : {};
        }
        advanceRound(round);
      } else if (round.result && !state.checks[lesson.questions[state.index]?.id]) {
        advanceRound(round);
      }
    }
    state.lessonType = lesson.type;
    state.draftQuestions ||= lesson.questions.map(q => ({id: q.id, input: q.input, prompt: q.prompt,
      options: q.options, left_options: q.left_options, order_terminal: q.order_terminal}));
    if (isFinal() && !draft && !fresh && !newPracticeAttempt && lesson.resume_answers && Object.keys(lesson.resume_answers).length) {
      const firstOpen = lesson.questions.findIndex(q => !state.answers[q.id]);
      state.index = firstOpen < 0 ? lesson.questions.length : firstOpen;
      if (!exam) state.intro = false;
    }
    if (exam) {
      if (state.examEdit) {
        const q = lesson.questions[state.index];
        if (!q || state.examEdit.index !== state.index
            || (state.examEdit.questionId !== undefined && state.examEdit.questionId !== q.id)) delete state.examEdit;
        else if (state.examEdit.questionId === undefined) {
          state.examEdit.questionId = q.id;
          state.examEdit.answer = state.answers[q.id];
        }
      }
      try {
        const archives = JSON.parse(stored(examDraftArchiveKey) || '[]');
        examDraftArchives = Array.isArray(archives) ? archives : [];
      } catch (_) { examDraftArchives = []; }
      if (state.previousRevision && !previous) {
        const archived = examArchivedRows(state.previousRevision);
        try {
          archiveExamRows(archived);
          delete state.previousRevision;
        } catch (_) { examDraftArchives.push(archived); }
      }
      const old = previous?.lessonType === 'final_test' && !previous.result && previous.revision !== revision
        && (previous.examStarted || previous.index > 0 || Object.keys(previous.answers || {}).length);
      examOutdatedDraft = old && !lesson.exam.retry_after ? previous : null;
      if (!examOutdatedDraft) {
        if (lesson.exam.edition_expires_at) state.examEditionToken = lesson.session_token;
        else {
          delete state.examEditionToken;
          if (state.examStarted && !state.intro && !lesson.exam.retry_after) {
            await pinExamEdition();
            if (state.result) { draw(); return; }
          }
        }
      }
    }
    if (grammarPracticeRequested && grammarReference && !state.result && lesson.questions.length) {
      await openGrammarPractice();
    } else {
      clearGrammarPracticeRequest();
      if (!examOutdatedDraft && !(exam && lesson.exam.retry_after)) save();
      draw();
    }
    finishRetry();
  };
  if (previewDocument) {
    lesson = JSON.parse(previewDocument.textContent);
    state = {index: 0, answers: {}, checks: {}, help: {}, fragments: {}, levels: {}, readSteps: [], intro: false};
    const showPractice = event => {
      event.preventDefault();
      if (!lesson.questions.length) return;
      state.grammarTheorySeen = true;
      draw();
    };
    grammarReference?.querySelectorAll('[data-grammar-practice-link]').forEach(link => {
      link.addEventListener('click', showPractice);
    });
    grammarTheoryConfirm?.addEventListener('click', showPractice);
    draw();
    return;
  }
  refreshButton = button((window.I18N?.guided_practice_repeat_the_load || "Повторить загрузку"), () => openEditor());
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
        else if (finalLayout && examAttempt()) { await showExamReceipt(examAttempt()); return; }
        else if (!finalLayout && await restoreHistoryResult()) return;
        if (drafts && !await drafts.acquire()) {
          lesson = null; state = null; screen.replaceChildren();
          screen.append(node('h2', (window.I18N?.guided_practice_the_class_is_open_in_another || "Занятие открыто в другой вкладке"), 'h4'));
          screen.append(node('p', (window.I18N?.guided_practice_continue_there_or_close_that_tab || "Продолжи там или закрой ту вкладку, затем нажми «Продолжить здесь». Это защищает ответы от перезаписи.")));
          screen.append(button((window.I18N?.guided_practice_continue_here || "Продолжить здесь"), () => openEditor(), true));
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
  window.addEventListener('pagehide', () => { cancelQuizDraft(); if (drafts) drafts.close(); });
  window.addEventListener('pageshow', event => { if (event.persisted) openEditor(true); });
  window.addEventListener('focus', () => { if (state?.result) updateResultPlan(true); });
  openEditor();
})();
