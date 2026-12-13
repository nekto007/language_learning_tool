/* Guided editor presentation for the versioned, server-graded module exam. */
(() => {
  'use strict';
  const percent = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 2});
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
      ? 'Три незачёта за последние 24 часа. Следующая попытка доступна ' + new Intl.DateTimeFormat('ru-RU', {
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
        frame.replaceChildren(node('p', 'Не удалось открыть аудиоплеер. Обновите страницу, чтобы повторить загрузку.'));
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
      header.append(mark, node('h1', 'Итоговый тест модуля'),
        node('p', 'Вы изучили материал модуля. Теперь проверьте свои знания самостоятельно.'));
      shell.append(header);

      const metrics = node('div', null, 'exam-meters');
      metrics.append(meter('Заданий', exam.question_count), meter('Для зачёта', score(exam.passing_score)));
      shell.append(metrics);
      if (exam.retry_after) {
        const limit = node('p', limitMessage(exam.retry_after), 'exam-intro__context');
        limit.id = 'exam-intro-limit';
        shell.append(limit);
      }

      const rules = node('ul', null, 'exam-intro__rules');
      for (const [symbol, title, description] of [
        ['clock', 'Без ограничения времени', 'Выполняйте задания в комфортном темпе.'],
        ['lightbulb', 'Самостоятельная работа', 'Учебные подсказки недоступны.'],
        ['right-left', 'Ответы можно изменить', 'Возвращайтесь к заданиям до отправки теста.'],
        ['clipboard-list', 'Разбор после завершения', 'Результат и правильные ответы появятся после отправки.'],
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
      instructions.append(node('h2', 'Как проходит тест'), rules);
      shell.append(instructions);

      if (started) shell.append(node('p', `Заполнено: ${count} из ${exam.question_count}`, 'exam-intro__context'));
      const label = exam.retry_after || (!started && exam.has_attempts)
        ? 'Начать новую попытку' : started ? 'Продолжить тест' : 'Начать тест';
      const start = button(label, onStart, true);
      start.classList.add('exam-primary');
      if (exam.retry_after) {
        start.disabled = true;
        start.setAttribute('aria-describedby', 'exam-intro-limit');
      }
      start.append(document.createTextNode(' '), icon('arrow-right'));
      const links = node('div', null, 'exam-intro__links');
      if (exam.has_attempts || exam.retry_after) {
        links.append(buttonLink('История попыток', openHistory));
      }
      const back = node('a', root.dataset.coursePractice === 'true' ? 'К списку уроков' : 'К плану дня');
      back.href = root.dataset.resultExit;
      links.append(back);
      shell.append(start, links);
      if (archives.length) {
        const archive = node('details', null, 'exam-answer-preview exam-draft-archive');
        archive.append(node('summary', 'Черновики предыдущих версий'));
        archives.forEach((rows, index) => archive.append(savedAnswers(`Черновик ${index + 1}`, rows)));
        shell.append(archive);
      }
      screen.append(shell);
    }

    function questionGrid(questions, current, status, select) {
      const grid = node('div', null, 'exam-navigator-grid');
      const labels = {filled: 'заполнено', partial: 'частично заполнено', empty: 'без ответа'};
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
          tiles[index].setAttribute('aria-label', `Задание ${index + 1}, ${labels[value]}`);
        });
        return total;
      }

      refresh();
      return {grid, tiles, refresh};
    }

    function progress(total) {
      const track = node('progress');
      track.max = total;
      track.setAttribute('aria-label', 'Заполненные задания');
      return track;
    }

    function navigator(questions, index, status, editing) {
      if (editing) {
        screen.append(node('p', `Редактирование задания ${index + 1} из ${questions.length}`, 'exam-edit-position'));
        return null;
      }
      const head = node('div', null, 'exam-progress');
      const position = node('p', `Задание ${index + 1} из ${questions.length}`, 'exam-position-label');
      const count = node('p', '', 'exam-progress-count');
      const track = progress(questions.length);
      head.append(position, count, track);
      const nav = node('details', null, 'exam-navigator');
      nav.open = reopenNavigator;
      const label = node('summary', 'Все задания');
      const {grid, tiles, refresh} = questionGrid(questions, index, status, next => {
        reopenNavigator = nav.open;
        navigationFocus = true;
        onJump(next);
      });
      nav.append(label, grid, node('p', 'Текущее · Заполнено · Частично · Без ответа', 'exam-muted'));
      screen.append(head, nav);

      function update() {
        const total = refresh();
        count.textContent = `Заполнено: ${total} из ${questions.length}`;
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
      const summary = node('summary', previewOpen ? 'Скрыть ответы' : 'Просмотреть все ответы');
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
        toggle.setAttribute('aria-label', `Аудиозапись к заданию ${index + 1}`);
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
            pairs.append(node('summary', `Выбрано ${pairCount(question)} из ${question.left_options.length} пар`),
              node('p', display(question, value), 'exam-preserve'));
            content.append(pairs);
          } else {
            content.append(node('p', response === 'empty' ? 'Без ответа' : display(question, value),
              response === 'empty' ? 'exam-muted' : 'exam-preserve'));
          }
          const actions = node('div', null, 'exam-answer-preview__controls');
          const edit = buttonLink('', () => onEdit(index, 'row'));
          edit.setAttribute('aria-label', `Изменить ответ ${index + 1}`);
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
        summary.textContent = details.open ? 'Скрыть ответы' : 'Просмотреть все ответы';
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
      const title = node('h2', 'Отправить тест?');
      title.id = 'exam-send-title';
      const note = node('p', 'После отправки ответы этой попытки нельзя будет изменить.');
      note.id = 'exam-send-description';
      dialog.setAttribute('aria-labelledby', title.id);
      dialog.setAttribute('aria-describedby', note.id);
      const actions = node('div', null, 'exam-send-dialog__actions');
      const cancel = button('Отмена', () => dialog.close());
      const confirm = button('Отправить тест', () => {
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
      intro.append(node('h2', ready ? 'Тест готов к отправке' : 'Осталось ответить на задания'),
        node('p', ready ? 'Все задания заполнены.' : 'Заполните оставшиеся ответы перед отправкой теста.'));
      header.append(mark, intro);
      const summary = node('div', null, 'exam-ready-progress');
      const track = progress(questions.length);
      track.value = filled;
      summary.append(node('span', 'Заполнено заданий'), node('strong', `${filled} из ${questions.length}`), track);
      shell.append(header, summary);
      if (!ready) shell.append(node('p', `Осталось заданий: ${questions.length - filled}`, 'exam-ready-incomplete'));
      if (pending) shell.append(node('p', 'Результат ещё не подтверждён. Повторится та же отправка.'));
      else {
        const navigation = node('section', null, 'exam-ready-navigation');
        const {grid, tiles} = questionGrid(questions, null, status, index => onEdit(index, 'grid'));
        tiles.forEach((tile, index) => { tile.dataset.examReviewOrigin = `grid-${index}`; });
        navigation.append(node('h3', 'Задания теста'), grid);
        shell.append(navigation);
      }

      const actions = node('div', null, 'exam-ready-actions');
      if (ready && !pending) shell.append(node('p', 'После отправки изменить ответы этой попытки нельзя.', 'exam-muted'));
      if (!ready && !pending) {
        const incomplete = button('К незаполненным заданиям', () => onEdit(missing, 'grid'), true);
        incomplete.classList.remove('my-2');
        incomplete.classList.add('exam-primary');
        actions.append(incomplete);
      }
      const send = button(pending ? 'Повторить отправку' : 'Отправить тест',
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
      shell.append(node('h2', 'Материал теста обновился'),
        node('p', 'Ваши ответы остались в предыдущем черновике. Вы можете посмотреть их перед началом нового теста.'));
      if (rows.length) shell.append(savedAnswers('Посмотреть сохранённые ответы', rows));
      const start = button('Открыть новую версию', restart, true);
      start.classList.add('exam-primary');
      shell.append(start);
      if (openHistory) shell.append(buttonLink('История попыток', openHistory));
      screen.append(shell);
    }

    function review(rows) {
      const block = node('details', null, 'exam-review');
      const wrong = rows.filter(row => !row.correct);
      block.append(node('summary', `Разбор ответов · с ошибками: ${wrong.length}`));
      const filters = node('div', null, 'exam-review-filters');
      const list = node('div');
      const show = onlyWrong => {
        list.querySelectorAll('audio').forEach(media => media.pause());
        list.replaceChildren();
        errors.setAttribute('aria-pressed', String(onlyWrong));
        all.setAttribute('aria-pressed', String(!onlyWrong));
        for (const row of onlyWrong ? wrong : rows) {
          const card = node('article', null, 'exam-review-question');
          card.append(node('h3', `Задание ${Number(row.id) + 1}${row.section ? ' · ' + row.section : ''}`),
            node('p', row.prompt, 'exam-preserve'));
          if (row.review_audio_url || row.audio_url) audio(row.review_audio_url || row.audio_url, card);
          const context = row.passage && !row.prompt.includes(row.passage) ? row.passage : null;
          for (const value of [context, row.transcript, row.translation]) {
            if (value) card.append(node('p', value, 'exam-preserve'));
          }
          const pendingVariant = row.dispute_available || row.dispute_status === 'pending';
          card.append(node('p', 'Ваш ответ: ' + row.answer,
            row.correct ? 'exam-answer-good' : pendingVariant ? 'exam-answer-neutral' : 'exam-answer-miss'));
          if (pendingVariant) card.append(node('p', 'Ответ не совпал с эталоном', 'exam-muted'));
          if (row.original_correct === false && row.correct) {
            card.append(node('p', 'При сдаче ответ не был зачтён.', 'exam-muted'));
          }
          if (!window.AnswerDiff?.append(card, row) && (!row.correct || row.original_correct === false)) {
            const expected = row.pairs?.map(([left, right]) => left + ' → ' + right).join('\n') || row.expected;
            if (expected) {
              card.append(node('p', 'Авторский ответ: ' + expected, 'exam-preserve exam-answer-good'));
            }
          }
          if (row.explanation) card.append(node('p', row.explanation, 'exam-preserve'));
          if (row.dispute_status) card.append(node('p', ({
            pending: 'Ответ передан на рассмотрение.', accepted: 'Исходный ответ зачтён.',
            rejected: 'После рассмотрения исходный ответ не зачтён.',
            stale: 'Задание изменилось. Нужна проверка материала.',
          })[row.dispute_status], 'exam-muted'));
          if (row.dispute_available) card.append(buttonLink('Проверить мой вариант', () => onDispute(row.id)));
          list.append(card);
        }
      };
      const errors = buttonLink(`С ошибками · ${wrong.length}`, () => show(true));
      const all = buttonLink(`Все · ${rows.length}`, () => show(false));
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
      title.textContent = milestone?.title || (receipt.passed ? 'Итоговый тест пройден!' : 'Закрепим материал');
      title.after(node('p', milestone?.description || (receipt.passed ? 'Вы набрали необходимый балл.'
        : 'Разберите ответы и вернитесь к тесту, когда будете готовы.'), 'lesson-result__description'));
      const summary = panel.querySelector('[data-result-summary]');
      window.LessonCompletion.presentScore(summary, receipt.score, 'Итоговый результат', score);
      summary.querySelector('.lesson-result__score p').replaceChildren(
        node('strong', `${receipt.correct_count} из ${receipt.total_count}`),
        document.createTextNode(' правильных ответов'),
        node('small', receipt.passed ? 'Тест зачтён' : 'Тест пока не зачтён'));
      const metrics = node('div', null, 'exam-meters');
      metrics.append(meter('Верных ответов', receipt.correct_count), meter('Стоит повторить', receipt.total_count - receipt.correct_count));
      summary.append(metrics, node('p', `Для зачёта — ${score(receipt.passing_score)}.`, 'exam-muted'));
      const wrap = panel.querySelector('[data-result-review]');
      const breakdown = review(receipt.feedback);
      if (!receipt.passed) {
        const investigate = button('Разобрать ошибки', () => {
          breakdown.open = true;
          breakdown.querySelector('summary').focus();
          breakdown.scrollIntoView({block: 'nearest'});
        }, true);
        investigate.classList.add('exam-primary', 'exam-open-review');
        wrap.append(investigate);
      }
      wrap.append(breakdown);
      window.LessonCompletion.showReceipt(panel, {version: 1, xp_awarded: receipt.xp_awarded,
        xp_rewards: [['Итоговый тест', receipt.xp_awarded]]});
      const xp = panel.querySelector('[data-result-xp]');
      if (receipt.xp_awarded === 0) {
        xp.hidden = false;
        xp.classList.add('lesson-result__xp--summary', 'exam-zero-xp');
        const icon = node('i', null, 'fas fa-bolt');
        icon.setAttribute('aria-hidden', 'true');
        xp.replaceChildren(icon, node('span', 'Получено за тест'), node('strong', '0 XP'));
      } else if (xp.querySelector('span')) xp.querySelector('span').textContent = 'Получено за тест';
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
      shell.append(node('h2', 'История попыток'));
      if (value.attempts.length) {
        const metrics = node('div', null, 'exam-meters');
        metrics.append(meter('Лучший результат', score(value.best_score)), meter('Последний результат', score(value.last_score)));
        shell.append(metrics);
      } else shell.append(node('p', 'Сохранённых попыток пока нет.'));
      if (value.retry_after) shell.append(node('p', limitMessage(value.retry_after), 'exam-limit'));
      for (const item of value.attempts) {
        const row = node('article', null, 'exam-submission-row');
        row.append(node('h3', `Попытка №${item.attempt_number}`),
          node('p', `${score(item.score)} · ${item.correct_count} из ${item.total_count} · ${item.passed ? 'Зачтено' : 'Пока не зачтено'}`));
        if (item.review_available) row.append(buttonLink('Разбор попытки', () => onReceipt(item.attempt_id)));
        else row.append(node('p', 'Разбор этой попытки не сохранился.', 'exam-muted'));
        shell.append(row);
      }
      shell.append(buttonLink('Назад', onBack));
      if (!value.retry_after) shell.append(button('Начать новый тест', onRetry, true));
      screen.append(shell);
    }

    return {resetPlayer, audio, intro, navigator, submission, outdatedDraft, result, history, limitMessage};
  };
})();
