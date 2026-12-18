/* Guided editor presentation for the versioned, server-graded module exam. */
(() => {
  'use strict';
  const locale = document.documentElement.lang || 'ru-RU';
  const percent = new Intl.NumberFormat(locale, {maximumFractionDigits: 2});
  const score = value => Number.isFinite(value) ? percent.format(value) + '%' : '—';

  window.LLTFinalExam = ({root, screen, node, button, request, onJump, onStart, onReceipt, onBack, onRetry,
                           controls, presentActions, onDispute}) => {
    const buttonLink = (label, action) => {
      const control = button(label, action);
      control.classList.add('exam-text-action');
      return control;
    };
    const meter = (label, value) => {
      const tile = node('div', null, 'exam-meter');
      tile.append(node('strong', value), node('span', label));
      return tile;
    };
    const limitMessage = retryAt => retryAt
      ? (window.I18N?.final_exam_attempts_locked_until || "Три незачёта за последние 24 часа. Следующая попытка доступна") + " " + new Intl.DateTimeFormat(locale, {
        dateStyle: 'medium', timeStyle: 'short',
      }).format(new Date(retryAt)) + '.'
      : '';
    let reopenNavigator = false;
    let navigationFocus = false;
    let player;
    let reviewOpen = false;
    let reviewedAttempt;

    function resetPlayer() {
      player?.audio.pause();
      player = null;
      screen.querySelectorAll('audio').forEach(audio => audio.pause());
    }
    window.addEventListener('pagehide', resetPlayer);

    function audio(source, parent) {
      const frame = root.querySelector('[data-quiz-audio]').content.firstElementChild.cloneNode(true);
      const media = frame.querySelector('audio');
      frame.querySelector('[data-audio-rate-menu]').hidden = true;
      frame.querySelector('[data-audio-rate-menu]').open = false;
      parent.append(frame);
      import(root.dataset.audioModule).then(({LLTAudioPlayer}) => {
        if (!frame.isConnected) return;
        const current = new LLTAudioPlayer(frame, {seek: false, speed: 100, pitch: true});
        media.addEventListener('play', () => {
          if (player && player !== current) player.audio.pause();
          player = current;
        });
        current.enable(true);
        media.src = source;
      }).catch(() => {
        if (!frame.isConnected) return;
        frame.replaceChildren(node('p', (window.I18N?.final_exam_not_opened_the_audio_player_update || "Не удалось открыть аудиоплеер. Обновите страницу, чтобы повторить загрузку.")));
      });
    }

    function intro(lesson, {started, count, openHistory, archives = []}) {
      const exam = lesson.exam;
      const shell = node('section', null, 'exam-card exam-intro');
      const icon = key => {
        const glyph = node('i', null, 'fa-solid fa-' + key);
        glyph.setAttribute('aria-hidden', 'true');
        return glyph;
      };
      const header = node('header', null, 'exam-intro__header');
      const mark = node('span', null, 'exam-intro__mark');
      mark.append(icon('clipboard-check'));
      header.append(mark, node('h1', (window.I18N?.final_exam_final_test_of_the_module || "Итоговый тест модуля")),
        node('p', (window.I18N?.final_exam_you_have_studied_the_material_of || "Вы изучили материал модуля. Теперь проверьте свои знания самостоятельно.")));
      shell.append(header);

      const metrics = node('div', null, 'exam-meters');
      metrics.append(meter((window.I18N?.final_exam_tasks || "Заданий"), exam.question_count), meter((window.I18N?.final_exam_passing_score || "Для зачёта"), score(exam.passing_score)));
      shell.append(metrics);
      if (exam.retry_after) {
        const limit = node('p', limitMessage(exam.retry_after), 'exam-intro__context');
        limit.id = 'exam-intro-limit';
        shell.append(limit);
      }

      const rules = node('ul', null, 'exam-intro__rules');
      for (const [symbol, title, description] of [
        ['clock', (window.I18N?.final_exam_without_time_limit || "Без ограничения времени"), (window.I18N?.final_exam_do_your_tasks_at_a_comfortable || "Выполняйте задания в комфортном темпе.")],
        ['lightbulb', (window.I18N?.final_exam_self_working_work || "Самостоятельная работа"), (window.I18N?.final_exam_teaching_instructions_are_not_available || "Учебные подсказки недоступны.")],
        ['right-left', (window.I18N?.final_exam_answers_can_be_changed || "Ответы можно изменить"), (window.I18N?.final_exam_go_back_to_the_tasks_before || "Возвращайтесь к заданиям до отправки теста.")],
        ['clipboard-list', (window.I18N?.final_exam_discussions_after_completion || "Разбор после завершения"), (window.I18N?.final_exam_the_results_and_the_correct_answers || "Результат и правильные ответы появятся после отправки.")],
      ]) {
        const rule = node('li');
        const badge = node('span', null, 'exam-intro__rule-icon');
        badge.append(icon(symbol));
        const text = node('div');
        text.append(node('strong', title), node('p', description));
        rule.append(badge, text);
        rules.append(rule);
      }
      const instructions = node('section', null, 'exam-intro__instructions');
      instructions.append(node('h2', (window.I18N?.final_exam_how_is_the_test || "Как проходит тест")), rules);
      shell.append(instructions);

      if (started) shell.append(node('p', (((window.I18N?.final_exam_fulled_out_of || "Заполнено: {count} из {question_count}")).replace(/\{(\w+)\}/g, (_, name) => ({count: count, question_count: exam.question_count})[name] ?? _)), 'exam-intro__context'));
      const label = exam.retry_after || (!started && exam.has_attempts)
        ? (window.I18N?.final_exam_start_a_new_attempt || "Начать новую попытку") : started ? (window.I18N?.final_exam_continue_the_test || "Продолжить тест") : (window.I18N?.guided_practice_start_the_test || "Начать тест");
      const start = button(label, onStart, true);
      start.classList.add('exam-primary');
      if (exam.retry_after) {
        start.disabled = true;
        start.setAttribute('aria-describedby', 'exam-intro-limit');
      }
      start.append(document.createTextNode(' '), icon('arrow-right'));
      const links = node('div', null, 'exam-intro__links');
      if (exam.has_attempts || exam.retry_after) {
        links.append(buttonLink((window.I18N?.guided_practice_history_of_attempts || "История попыток"), openHistory));
      }
      const back = node('a', root.dataset.coursePractice === 'true' ? (window.I18N?.back_to_lessons || "К списку уроков") : (window.I18N?.back_to_daily_plan || "К плану дня"));
      back.href = root.dataset.resultExit;
      links.append(back);
      shell.append(start, links);
      if (archives.length) {
        const archive = node('details', null, 'exam-answer-preview exam-draft-archive');
        archive.append(node('summary', window.I18N?.final_exam_archived_drafts || 'Черновики предыдущих версий'));
        const draftLabel = window.I18N?.final_exam_numbered_draft || 'Черновик {value1}';
        archives.forEach((rows, index) => archive.append(savedAnswers(draftLabel.replace('{value1}', () => index + 1), rows)));
        shell.append(archive);
      }
      screen.append(shell);
    }

    function questionGrid(questions, current, status, select) {
      const grid = node('div', null, 'exam-navigator-grid');
      const labels = {filled: (window.I18N?.final_exam_filled || "заполнено"), partial: (window.I18N?.final_exam_partially_filled || "частично заполнено"), empty: (window.I18N?.final_exam_without_answer || "без ответа")};
      const tiles = questions.map((question, index) => {
        const tile = button(String(index + 1), () => select(index));
        tile.classList.remove('my-2');
        if (index === current) tile.setAttribute('aria-current', 'step');
        grid.append(tile);
        return tile;
      });

      function refresh() {
        let total = 0;
        questions.forEach((question, index) => {
          const value = status(question);
          total += Number(value === 'filled');
          tiles[index].dataset.filled = String(value === 'filled');
          tiles[index].dataset.answerState = value;
          tiles[index].setAttribute('aria-label', (((window.I18N?.final_exam_task || "Задание {value1}, {value2}")).replace(/\{(\w+)\}/g, (_, name) => ({value1: index + 1, value2: labels[value]})[name] ?? _)));
        });
        return total;
      }

      refresh();
      return {grid, tiles, refresh};
    }

    function progress(total) {
      const track = node('progress');
      track.max = total;
      track.setAttribute('aria-label', (window.I18N?.final_exam_completed_tasks || "Заполненные задания"));
      return track;
    }

    function navigator(questions, index, status, editing) {
      if (editing) {
        screen.append(node('p', (((window.I18N?.final_exam_editing_tasks_of || "Редактирование задания {value1} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({value1: index + 1, length: questions.length})[name] ?? _)), 'exam-edit-position'));
        return null;
      }
      const head = node('div', null, 'exam-progress');
      const position = node('p', (((window.I18N?.final_exam_task_of || "Задание {value1} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({value1: index + 1, length: questions.length})[name] ?? _)), 'exam-position-label');
      const count = node('p', '', 'exam-progress-count');
      const track = progress(questions.length);
      head.append(position, count, track);
      const nav = node('details', null, 'exam-navigator');
      nav.open = reopenNavigator;
      const label = node('summary', (window.I18N?.final_exam_all_tasks || "Все задания"));
      const {grid, tiles, refresh} = questionGrid(questions, index, status, next => {
        reopenNavigator = nav.open;
        navigationFocus = true;
        onJump(next);
      });
      nav.append(label, grid, node('p', (window.I18N?.final_exam_current_complete_partly_no_reply || "Текущее · Заполнено · Частично · Без ответа"), 'exam-muted'));
      screen.append(head, nav);

      function update() {
        const total = refresh();
        count.textContent = (((window.I18N?.final_exam_fulled_out_of_2 || "Заполнено: {total} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({total: total, length: questions.length})[name] ?? _));
        track.value = total;
      }

      update();
      if (navigationFocus) {
        navigationFocus = false;
        tiles[index].focus({preventScroll: true});
      }
      return update;
    }

    function answerPreview(questions, {status, display, answers, pairCount, prompt, previewOpen, onPreviewToggle, onEdit}) {
      const details = node('details', null, 'exam-answer-preview');
      details.open = previewOpen;
      const summary = node('summary', previewOpen ? (window.I18N?.final_exam_hidden_the_answers || "Скрыть ответы") : (window.I18N?.final_exam_view_all_answers || "Просмотреть все ответы"));
      const list = node('div', null, 'exam-answer-preview__list');
      details.append(summary, list);

      function audioControl(source, index, actions, row) {
        const clip = node('div', null, 'exam-answer-preview__clip');
        clip.id = `exam-preview-audio-${index}`;
        clip.hidden = true;
        const toggle = buttonLink('', () => {
          clip.hidden = !clip.hidden;
          toggle.setAttribute('aria-expanded', String(!clip.hidden));
          if (clip.hidden) {
            clip.querySelector('audio')?.pause();
            clip.replaceChildren();
          } else {
            for (const other of list.querySelectorAll('.exam-answer-preview__clip:not([hidden])')) {
              if (other !== clip) list.querySelector(`[aria-controls="${other.id}"]`).click();
            }
            audio(source, clip);
          }
        });
        toggle.setAttribute('aria-label', (((window.I18N?.final_exam_audio_recording_to_the_task || "Аудиозапись к заданию {value1}")).replace("{value1}", () => index + 1)));
        toggle.setAttribute('aria-controls', clip.id);
        toggle.setAttribute('aria-expanded', 'false');
        const glyph = node('i', null, 'fa-solid fa-headphones');
        glyph.setAttribute('aria-hidden', 'true');
        toggle.append(glyph);
        actions.prepend(toggle);
        row.append(clip);
      }

      function show() {
        if (list.childElementCount) return;
        for (const [index, question] of questions.entries()) {
          const row = node('article', null, 'exam-answer-preview__row');
          const number = node('span', String(index + 1), 'exam-answer-preview__number');
          number.setAttribute('aria-hidden', 'true');
          const content = node('div', null, 'exam-answer-preview__content');
          const value = answers[question.id];
          const response = status(question);
          content.append(node('p', prompt(question), 'exam-answer-preview__prompt exam-preserve'));
          if (question.input === 'match' && response !== 'empty') {
            const pairs = node('details', null, 'exam-answer-preview__pairs');
            pairs.append(node('summary', (((window.I18N?.final_exam_selected_out_of_pairs || "Выбрано {value1} из {length} пар")).replace(/\{(\w+)\}/g, (_, name) => ({value1: pairCount(question), length: question.left_options.length})[name] ?? _))),
              node('p', display(question, value), 'exam-preserve'));
            content.append(pairs);
          } else {
            content.append(node('p', response === 'empty' ? (window.I18N?.final_exam_no_answer || "Без ответа") : display(question, value),
              response === 'empty' ? 'exam-muted' : 'exam-preserve'));
          }
          const actions = node('div', null, 'exam-answer-preview__controls');
          const edit = buttonLink('', () => onEdit(index, 'row'));
          edit.setAttribute('aria-label', (((window.I18N?.final_exam_change_the_answer || "Изменить ответ {value1}")).replace("{value1}", () => index + 1)));
          edit.dataset.examReviewOrigin = `row-${index}`;
          const glyph = node('i', null, 'fa-solid fa-pen');
          glyph.setAttribute('aria-hidden', 'true');
          edit.append(glyph);
          actions.append(edit);
          row.append(number, content, actions);
          if (question.audio_url) audioControl(question.audio_url, index, actions, row);
          list.append(row);
        }
      }

      if (previewOpen) show();
      details.addEventListener('toggle', () => {
        if (!details.isConnected) return;
        summary.textContent = details.open ? (window.I18N?.final_exam_hidden_the_answers || "Скрыть ответы") : (window.I18N?.final_exam_view_all_answers || "Просмотреть все ответы");
        if (details.open) show();
        else {
          list.querySelectorAll('audio').forEach(media => media.pause());
          list.replaceChildren();
        }
        onPreviewToggle(details.open);
      });
      return details;
    }

    function confirmSubmission(shell, send, submit) {
      resetPlayer();
      const dialog = node('dialog', null, 'exam-send-dialog');
      const title = node('h2', (window.I18N?.final_exam_send_the_test || "Отправить тест?"));
      title.id = 'exam-send-title';
      const note = node('p', (window.I18N?.final_exam_after_sending_the_answer_this_attempt || "После отправки ответы этой попытки нельзя будет изменить."));
      note.id = 'exam-send-description';
      dialog.setAttribute('aria-labelledby', title.id);
      dialog.setAttribute('aria-describedby', note.id);
      const actions = node('div', null, 'exam-send-dialog__actions');
      const cancel = button((window.I18N?.guided_practice_cancellation || "Отмена"), () => dialog.close());
      const confirm = button((window.I18N?.final_exam_send_the_test_2 || "Отправить тест"), () => {
        confirm.disabled = true;
        send.disabled = true;
        dialog.close();
        submit();
      }, true);
      actions.append(cancel, confirm);
      dialog.append(title, note, actions);
      dialog.addEventListener('close', () => {
        dialog.remove();
        if (!send.disabled) send.focus();
      }, {once: true});
      shell.append(dialog);
      dialog.showModal();
      cancel.focus();
    }

    function submission(questions, options) {
      const {status, pending, onEdit, submit} = options;
      const shell = node('section', null, 'exam-card exam-submission');
      const missing = questions.findIndex(question => status(question) !== 'filled');
      const filled = questions.filter(question => status(question) === 'filled').length;
      const ready = missing < 0;
      const header = node('header', null, 'exam-ready-heading');
      const mark = node('span', null, 'exam-ready-heading__mark');
      const icon = node('i', null, 'fa-solid fa-clipboard-check');
      icon.setAttribute('aria-hidden', 'true');
      mark.append(icon);
      const intro = node('div');
      intro.append(node('h2', ready ? (window.I18N?.final_exam_prepared_for_delivery || "Тест готов к отправке") : (window.I18N?.final_exam_reply_to_tasks || "Осталось ответить на задания")),
        node('p', ready ? (window.I18N?.final_exam_all_tasks_are_filled || "Все задания заполнены.") : (window.I18N?.final_exam_complete_the_remaining_answers_before_sending || "Заполните оставшиеся ответы перед отправкой теста.")));
      header.append(mark, intro);
      const summary = node('div', null, 'exam-ready-progress');
      const track = progress(questions.length);
      track.value = filled;
      summary.append(node('span', (window.I18N?.final_exam_full_of_tasks || "Заполнено заданий")), node('strong', (((window.I18N?.final_exam_of || "{filled} из {length}")).replace(/\{(\w+)\}/g, (_, name) => ({filled: filled, length: questions.length})[name] ?? _))), track);
      shell.append(header, summary);
      if (!ready) shell.append(node('p', (((window.I18N?.final_exam_number_of_posts || "Осталось заданий: {value1}")).replace("{value1}", () => questions.length - filled)), 'exam-ready-incomplete'));
      if (pending) shell.append(node('p', (window.I18N?.final_exam_the_result_has_not_yet_been || "Результат ещё не подтверждён. Повторится та же отправка.")));
      else {
        const navigation = node('section', null, 'exam-ready-navigation');
        const {grid, tiles} = questionGrid(questions, null, status, index => onEdit(index, 'grid'));
        tiles.forEach((tile, index) => { tile.dataset.examReviewOrigin = `grid-${index}`; });
        navigation.append(node('h3', (window.I18N?.final_exam_task_of_test || "Задания теста")), grid);
        shell.append(navigation);
      }

      const actions = node('div', null, 'exam-ready-actions');
      if (ready && !pending) shell.append(node('p', (window.I18N?.final_exam_after_sending_the_answers_to_this || "После отправки изменить ответы этой попытки нельзя."), 'exam-muted'));
      if (!ready && !pending) {
        const incomplete = button((window.I18N?.final_exam_unfulfilled_tasks || "К незаполненным заданиям"), () => onEdit(missing, 'grid'), true);
        incomplete.classList.remove('my-2');
        incomplete.classList.add('exam-primary');
        actions.append(incomplete);
      }
      const send = button(pending ? (window.I18N?.final_exam_repeat_the_shipping || "Повторить отправку") : (window.I18N?.final_exam_send_the_test_2 || "Отправить тест"),
        () => pending ? submit() : confirmSubmission(shell, send, submit), true);
      send.classList.remove('my-2');
      send.classList.add('exam-primary');
      if (ready && !pending) {
        send.dataset.examSend = '';
        const arrow = node('span', ' →');
        arrow.setAttribute('aria-hidden', 'true');
        send.append(arrow);
      }
      send.disabled = !ready;
      actions.append(send);
      shell.append(actions);
      if (!pending) shell.append(answerPreview(questions, options));
      screen.append(shell);
    }

    function savedAnswers(label, rows) {
      const details = node('details', null, 'exam-answer-preview');
      details.append(node('summary', label));
      for (const {prompt, answer} of rows) {
        const row = node('div', null, 'exam-submission-row');
        row.append(node('h3', prompt, 'exam-preserve'), node('p', answer, 'exam-preserve'));
        details.append(row);
      }
      return details;
    }

    function outdatedDraft(rows, restart, openHistory) {
      const shell = node('section', null, 'exam-card exam-submission exam-outdated-draft');
      shell.append(node('h2', (window.I18N?.final_exam_the_test_material_is_updated || "Материал теста обновился")),
        node('p', (window.I18N?.final_exam_your_answers_remain_in_the_previous || "Ваши ответы остались в предыдущем черновике. Вы можете посмотреть их перед началом нового теста.")));
      if (rows.length) shell.append(savedAnswers((window.I18N?.final_exam_see_the_preserved_answers || "Посмотреть сохранённые ответы"), rows));
      const start = button((window.I18N?.final_exam_open_a_new_version || "Открыть новую версию"), restart, true);
      start.classList.add('exam-primary');
      shell.append(start);
      if (openHistory) shell.append(buttonLink((window.I18N?.guided_practice_history_of_attempts || "История попыток"), openHistory));
      screen.append(shell);
    }

    function review(rows) {
      const block = node('details', null, 'exam-review');
      const wrong = rows.filter(row => !row.correct);
      block.append(node('summary', (((window.I18N?.final_exam_answering_answers_with_errors || "Разбор ответов · с ошибками: {length}")).replace("{length}", () => wrong.length))));
      const filters = node('div', null, 'exam-review-filters');
      const list = node('div');
      const show = onlyWrong => {
        list.querySelectorAll('audio').forEach(media => media.pause());
        list.replaceChildren();
        errors.setAttribute('aria-pressed', String(onlyWrong));
        all.setAttribute('aria-pressed', String(!onlyWrong));
        for (const row of onlyWrong ? wrong : rows) {
          const card = node('article', null, 'exam-review-question');
          card.append(node('h3', (((window.I18N?.final_exam_task_2 || "Задание {value1}{value2}")).replace(/\{(\w+)\}/g, (_, name) => ({value1: Number(row.id) + 1, value2: row.section ? ' · ' + row.section : ''})[name] ?? _))),
            node('p', row.prompt, 'exam-preserve'));
          if (row.review_audio_url || row.audio_url) audio(row.review_audio_url || row.audio_url, card);
          const context = row.passage && !row.prompt.includes(row.passage) ? row.passage : null;
          for (const value of [context, row.transcript, row.translation]) {
            if (value) card.append(node('p', value, 'exam-preserve'));
          }
          const pendingVariant = row.dispute_available || row.dispute_status === 'pending';
          card.append(node('p', (window.I18N?.answer_given || "Ваш ответ:") + " " + row.answer,
            row.correct ? 'exam-answer-good' : pendingVariant ? 'exam-answer-neutral' : 'exam-answer-miss'));
          if (pendingVariant) card.append(node('p', (window.I18N?.final_exam_the_answer_does_not_match_the || "Ответ не совпал с эталоном"), 'exam-muted'));
          if (row.original_correct === false && row.correct) {
            card.append(node('p', (window.I18N?.final_exam_at_the_time_of_delivery_the || "При сдаче ответ не был зачтён."), 'exam-muted'));
          }
          if (!window.AnswerDiff?.append(card, row) && (!row.correct || row.original_correct === false)) {
            const expected = row.pairs?.map(([left, right]) => left + ' → ' + right).join('\n') || row.expected;
            if (expected) {
              card.append(node('p', (window.I18N?.final_exam_the_author_s_answer || "Авторский ответ:") + " " + expected, 'exam-preserve exam-answer-good'));
            }
          }
          if (row.explanation) card.append(node('p', row.explanation, 'exam-preserve'));
          if (row.dispute_status) card.append(node('p', ({
            pending: (window.I18N?.final_exam_the_answer_is_sent_to_consideration || "Ответ передан на рассмотрение."), accepted: (window.I18N?.answer_dispute_accepted || "Обращение принято. Результат попытки сохранён."),
            rejected: (window.I18N?.final_exam_after_examination_the_initial_answer_was || "После рассмотрения исходный ответ не зачтён."),
            stale: (window.I18N?.final_exam_the_task_has_changed_we_need || "Задание изменилось. Нужна проверка материала."),
          })[row.dispute_status], 'exam-muted'));
          if (row.dispute_available) {
            const note = window.LLTAnswerDispute?.field();
            if (note) card.append(note.element);
            card.append(buttonLink((window.I18N?.answer_dispute_action || 'Оспорить ответ'), () => onDispute(row.id, note?.value())));
          }
          list.append(card);
        }
      };
      const errors = buttonLink((((window.I18N?.final_exam_with_errors || "С ошибками · {length}")).replace("{length}", () => wrong.length)), () => show(true));
      const all = buttonLink((((window.I18N?.final_exam_all || "Все · {length}")).replace("{length}", () => rows.length)), () => show(false));
      filters.append(errors, all);
      block.append(filters, list);
      block.open = reviewOpen;
      if (reviewOpen) show(Boolean(wrong.length));
      block.addEventListener('toggle', () => {
        if (!block.isConnected) return;
        reviewOpen = block.open;
        if (block.open && !list.childElementCount) show(Boolean(wrong.length));
        if (!block.open) list.querySelectorAll('audio').forEach(media => media.pause());
      });
      return block;
    }

    function result(receipt) {
      if (receipt.attempt_id !== reviewedAttempt) {
        reviewedAttempt = receipt.attempt_id;
        reviewOpen = false;
      }
      const panel = root.querySelector('template[data-practice-result]').content.firstElementChild.cloneNode(true);
      panel.hidden = false;
      panel.classList.add('lesson-result--completion', 'exam-completion');
      const title = panel.querySelector('h2');
      const milestone = receipt.passed && ['level', 'course'].includes(receipt.navigation?.kind)
        ? receipt.navigation : null;
      if (milestone) panel.dataset.examMilestone = milestone.kind;
      const copy = window.I18N || {};
      let headline = receipt.passed ? copy.final_exam_the_final_test_is_passed || 'Итоговый тест пройден!'
        : copy.final_exam_fixing_the_material || 'Закрепим материал';
      let description = receipt.passed ? copy.final_exam_you_got_the_necessary_score || 'Вы набрали необходимый балл.'
        : copy.final_exam_understand_the_answers_and_go_back || 'Разберите ответы и вернитесь к тесту, когда будете готовы.';
      if (milestone?.kind === 'course') {
        headline = copy.final_exam_course_completed || 'Программа LLT завершена!';
        description = copy.final_exam_course_completed_description || 'Вы прошли все уроки учебной программы LLT English.';
      } else if (milestone?.level) {
        headline = (copy.final_exam_level_completed || 'Уровень {level} завершён!').replace('{level}', () => milestone.level);
        description = (copy.final_exam_level_completed_description || 'Вы прошли все уроки уровня {level}.').replace('{level}', () => milestone.level);
      }
      title.textContent = headline;
      title.after(node('p', description, 'lesson-result__description'));
      const summary = panel.querySelector('[data-result-summary]');
      window.LessonCompletion.presentScore(summary, receipt.score, (window.I18N?.result_score || "Итоговый результат"), score);
      summary.querySelector('.lesson-result__score p').replaceChildren(
        node('strong', (((window.I18N?.final_exam_of_2 || "{correct_count} из {total_count}")).replace(/\{(\w+)\}/g, (_, name) => ({correct_count: receipt.correct_count, total_count: receipt.total_count})[name] ?? _))),
        document.createTextNode(" " + (window.I18N?.final_exam_the_right_answers || "правильных ответов")),
        node('small', receipt.passed ? (window.I18N?.final_exam_the_test_is_recorded || "Тест зачтён") : (window.I18N?.final_exam_the_test_has_not_yet_been || "Тест пока не зачтён")));
      const metrics = node('div', null, 'exam-meters');
      metrics.append(meter((window.I18N?.final_exam_fidel_responses || "Верных ответов"), receipt.correct_count), meter((window.I18N?.final_exam_it_is_worth_repeating || "Стоит повторить"), receipt.total_count - receipt.correct_count));
      const passingScore = window.I18N?.final_exam_passing_score_value || 'Для зачёта — {value1}.';
      summary.append(metrics, node('p', passingScore.replace('{value1}', () => score(receipt.passing_score)), 'exam-muted'));
      const wrap = panel.querySelector('[data-result-review]');
      const breakdown = review(receipt.feedback);
      if (!receipt.passed) {
        const investigate = button((window.I18N?.final_exam_removing_the_errors || "Разобрать ошибки"), () => {
          breakdown.open = true;
          breakdown.querySelector('summary').focus();
          breakdown.scrollIntoView({block: 'nearest'});
        }, true);
        investigate.classList.add('exam-primary', 'exam-open-review');
        wrap.append(investigate);
      }
      wrap.append(breakdown);
      window.LessonCompletion.showReceipt(panel, {version: 1, xp_awarded: receipt.xp_awarded,
        xp_rewards: [[(window.I18N?.final_exam_the_final_test || "Итоговый тест"), receipt.xp_awarded]]});
      const xp = panel.querySelector('[data-result-xp]');
      if (receipt.xp_awarded === 0) {
        xp.hidden = false;
        xp.classList.add('lesson-result__xp--summary', 'exam-zero-xp');
        const icon = node('i', null, 'fas fa-bolt');
        icon.setAttribute('aria-hidden', 'true');
        xp.replaceChildren(icon, node('span', (window.I18N?.final_exam_received_for_the_test || "Получено за тест")), node('strong', '0 XP'));
      } else if (xp.querySelector('span')) xp.querySelector('span').textContent = (window.I18N?.final_exam_received_for_the_test || "Получено за тест");
      if (receipt.reaction) {
        const savedRating = receipt.reaction === 'up' ? '5' : '1';
        panel.querySelector(`[data-result-rating="${savedRating}"]`)?.setAttribute('aria-pressed', 'true');
      }
      screen.append(panel);
      presentActions(panel.querySelector('.lesson-result__actions'), receipt);
      const actions = controls('result');
      const reaction = panel.querySelector('.lesson-result__feedback');
      if (reaction) reaction.before(actions);
      else panel.append(actions);
    }

    function history(value) {
      const shell = node('section', null, 'exam-card exam-history');
      shell.append(node('h2', (window.I18N?.guided_practice_history_of_attempts || "История попыток")));
      if (value.attempts.length) {
        const metrics = node('div', null, 'exam-meters');
        metrics.append(meter((window.I18N?.final_exam_the_best_result || "Лучший результат"), score(value.best_score)), meter((window.I18N?.final_exam_the_last_result || "Последний результат"), score(value.last_score)));
        shell.append(metrics);
      } else shell.append(node('p', (window.I18N?.final_exam_there_are_no_preserved_attempts_yet || "Сохранённых попыток пока нет.")));
      if (value.retry_after) shell.append(node('p', limitMessage(value.retry_after), 'exam-limit'));
      for (const item of value.attempts) {
        const row = node('article', null, 'exam-submission-row');
        const status = item.passed ? window.I18N?.final_exam_attempt_passed || 'Зачтено'
          : window.I18N?.final_exam_attempt_not_passed || 'Пока не зачтено';
        row.append(node('h3', (((window.I18N?.final_exam_number_of_the_number || "Попытка №{attempt_number}")).replace("{attempt_number}", () => item.attempt_number))),
          node('p', (((window.I18N?.final_exam_of_3 || "{value1} · {correct_count} из {total_count} · {value4}")).replace(/\{(\w+)\}/g, (_, name) => ({value1: score(item.score), correct_count: item.correct_count, total_count: item.total_count, value4: status})[name] ?? _))));
        if (item.review_available) row.append(buttonLink((window.I18N?.final_exam_identification_of_attempts || "Разбор попытки"), () => onReceipt(item.attempt_id)));
        else row.append(node('p', (window.I18N?.final_exam_the_reasoning_of_this_attempt_did || "Разбор этой попытки не сохранился."), 'exam-muted'));
        shell.append(row);
      }
      shell.append(buttonLink((window.I18N?.guided_practice_back || "Назад"), onBack));
      if (!value.retry_after) shell.append(button((window.I18N?.final_exam_start_a_new_test || "Начать новый тест"), onRetry, true));
      screen.append(shell);
    }

    return {resetPlayer, audio, intro, navigator, submission, outdatedDraft, result, history, limitMessage};
  };
})();
