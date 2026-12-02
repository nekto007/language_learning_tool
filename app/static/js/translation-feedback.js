(() => {
  'use strict';

  const issueText = {
    missing_how_are_you: ['Перевод неполный', 'Вы перевели приветствие, но пропустили вопрос «Как дела?».'],
    classmate_and_possessive: ['Пока неверно', 'Teacher — учитель, classmate — одноклассница или одноклассник. В переводе также пропущено «моя».'],
    english_required: ['Пока неверно', 'Напишите перевод по-английски.'],
    choice: ['Пока неверно', ''],
  };

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  window.TranslationFeedback = {
    helpContent(hint) {
      const body = document.createDocumentFragment();
      if (hint.note) body.append(element('p', hint.note));
      if (hint.words?.length) {
        const chips = element('div', null, 'translation-word-help__chips');
        for (const word of hint.words) chips.append(element('span', word));
        body.append(chips);
      }
      return body;
    },
    render(panel, {correct, issue, punctuation, reference, reviewed, message, followup} = {}) {
      const confirmedIssue = Object.hasOwn(issueText, issue) ? issueText[issue] : null;
      const state = correct ? 'correct' : reviewed ? 'reviewed' : confirmedIssue ? 'incorrect' : 'unmatched';
      const [title, detail] = correct ? ['Верно!', '']
        : reviewed ? ['Сверено самостоятельно', 'Без автоматической оценки.']
        : confirmedIssue || ['Ответ не совпал с эталоном', ''];
      panel.classList.add('translation-feedback');
      panel.dataset.translationVerdict = state;
      panel.setAttribute('role', 'status');
      const heading = element('p', null, 'translation-feedback__title');
      const icon = element('i', null, 'fas ' + ({correct:'fa-check-circle', reviewed:'fa-book-open',
        incorrect:'fa-times-circle', unmatched:'fa-exclamation-circle'}[state]));
      icon.setAttribute('aria-hidden', 'true');
      heading.append(icon, document.createTextNode(title));
      panel.replaceChildren(heading);
      if (detail) panel.append(element('p', detail));
      if (message) panel.append(element('p', message));
      if (correct && punctuation) {
        const sample = element('p', punctuation);
        sample.lang = 'en';
        panel.append(element('p', 'Рекомендуемое оформление', 'translation-feedback__label'), sample);
      } else if (reference) {
        const block = element('div', null, 'translation-feedback__reference');
        const sample = element('p', reference);
        sample.lang = 'en';
        block.append(element('p', 'Авторский вариант', 'translation-feedback__label'), sample);
        panel.append(block);
      }
      if (followup) panel.append(element('p', followup, 'translation-feedback__label'));
      return panel;
    },
  };
})();
