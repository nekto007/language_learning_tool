(function () {
  'use strict';

  function node(tag, name, text) {
    const element = document.createElement(tag);
    if (name) element.className = name;
    if (text) element.textContent = text;
    return element;
  }

  function icon(name) {
    const element = node('i', 'fas fa-' + name);
    element.setAttribute('aria-hidden', 'true');
    return element;
  }

  function audioControls() {
    let active;

    function reset(button) {
      button.setAttribute('aria-pressed', 'false');
      button.replaceChildren(icon('volume-up'));
    }

    function stop() {
      if (!active) return;
      const {media, button} = active;
      active = null;
      media.pause();
      media.removeAttribute('src');
      media.load();
      reset(button);
    }

    function bind(button, urls, status) {
      const sources = [...new Set(urls.filter(Boolean))];
      button.addEventListener('click', async () => {
        if (active?.button === button) { stop(); return; }
        stop();
        status.textContent = '';
        const media = new Audio();
        const playback = {media, button};
        active = playback;
        button.setAttribute('aria-pressed', 'true');
        button.replaceChildren(icon('pause'));
        for (const source of sources) {
          media.src = source;
          try {
            await media.play();
            if (active !== playback) return;
            media.addEventListener('ended', () => {
              if (active === playback) stop();
            }, {once: true});
            media.addEventListener('error', () => {
              if (active !== playback) return;
              stop();
              status.textContent = (window.I18N?.answer_review_i_could_not_reproduce_the_record || "Не удалось воспроизвести запись.");
            }, {once: true});
            return;
          } catch (error) {
            if (active !== playback) return;
            if (error?.name === 'NotAllowedError') break;
          }
        }
        stop();
        status.textContent = (window.I18N?.answer_review_i_could_not_play_the_record || "Не удалось воспроизвести запись. Попробуйте ещё раз.");
      });
    }
    return {bind, stop};
  }

  function render(rows) {
    if (!rows.length) return null;
    const details = node('details', 'answer-review');
    const summary = node('summary', 'answer-review__heading');
    summary.append(icon('clipboard-list'), node('span', null, (window.I18N?.guided_practice_understanding_of_answers || "Разбор ответов")), icon('chevron-down'));
    details.append(summary);
    const counts = rows.filter(row => row.rank > 1).length;
    const filters = node('div', 'answer-review__filters');
    const list = node('ol', 'answer-review__list');
    const audio = audioControls();
    for (const row of rows) {
      const item = node('li', 'answer-review__item');
      item.dataset.corrected = String(row.rank > 1);
      const header = node('div', 'answer-review__row');
      const sentence = node('p', 'answer-review__sentence');
      if (row.lang) sentence.lang = row.lang;
      for (const part of row.parts) {
        sentence.append(part.highlight ? node('strong', 'answer-review__answer', part.text) : part.text);
      }
      header.append(sentence);
      if (row.audio?.some(Boolean)) {
        const sound = node('button', 'answer-review__audio');
        const label = (window.I18N?.answer_review_listening_to_the_task_record || "Прослушать запись к заданию") + " " + (list.childElementCount + 1);
        sound.setAttribute('aria-label', label);
        sound.setAttribute('aria-pressed', 'false');
        sound.type = 'button';
        sound.append(icon('volume-up'));
        const status = node('p', 'answer-review__audio-status');
        status.setAttribute('role', 'status');
        audio.bind(sound, row.audio, status);
        header.append(sound);
        item.append(header, status);
      } else item.append(header);
      const history = row.wrong?.length ? node('div', 'answer-review__history') : item;
      if (history !== item) {
        const answers = node('p', 'answer-review__attempts');
        row.wrong.forEach((value, index) => {
          if (index) answers.append(' → ');
          answers.append(node('s', null, value));
        });
        if (row.accepted) answers.append(' → ', node('strong', null, row.accepted));
        history.append(node('p', 'answer-review__history-label', row.wrong.length === 1 ? (window.I18N?.answer_review_the_first_answer || "Первый ответ") : (window.I18N?.answer_review_history_of_answers || "История ответов")), answers);
        item.append(history);
      }
      let status = row.status;
      if (row.rank === 1) {
        status = window.I18N?.guided_practice_true_from_the_first_time || 'Верно с первого раза';
      } else if (row.rank > 1) {
        status = row.rank === 2
          ? window.I18N?.corrected_on_second_attempt || 'Исправлено со 2-й попытки'
          : (window.I18N?.corrected_on_attempt || 'Исправлено с {rank}-й попытки').replace('{rank}', () => row.rank);
      }
      if (status) {
        const verdict = node('p', row.rank ? 'answer-review__success' : 'answer-review__status');
        if (row.rank) verdict.append(icon('check-circle'));
        verdict.append(status);
        history.append(verdict);
      }
      list.append(item);
    }
    const empty = node('p', 'answer-review__empty', (window.I18N?.answer_review_no_fixed_tasks || "Исправленных заданий нет."));
    empty.hidden = true;
    for (const [label, count, corrected] of [[(window.I18N?.answer_review_all || "Все"), rows.length, false], [(window.I18N?.answer_review_corrected || "Исправленные"), counts, true]]) {
      const filter = node('button', 'answer-review__filter', `${label} · ${count}`);
      filter.type = 'button';
      filter.setAttribute('aria-pressed', String(!corrected));
      filter.addEventListener('click', () => {
        audio.stop();
        Array.from(filters.children).forEach(button => button.setAttribute('aria-pressed', String(button === filter)));
        for (const item of list.children) item.hidden = corrected && item.dataset.corrected !== 'true';
        empty.hidden = !corrected || counts > 0;
      });
      filters.append(filter);
    }
    details.append(filters, list, empty);
    details.addEventListener('toggle', () => {
      if (!details.open) audio.stop();
    });
    details.stopAudio = audio.stop;
    return details;
  }

  window.AnswerReview = {render};
})();
