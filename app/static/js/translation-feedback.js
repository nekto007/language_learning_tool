(() => {
  'use strict';

  const issueText = {
    missing_how_are_you: [(window.I18N?.translation_feedback_translation_incomplete || "Перевод неполный"), (window.I18N?.translation_feedback_you_translated_the_greeting_but_missed || "Вы перевели приветствие, но пропустили вопрос «Как дела?».")],
    missing_name_question: [(window.I18N?.translation_feedback_translation_incomplete || "Перевод неполный"), (window.I18N?.translation_feedback_you_translated_the_greeting_but_missed_2 || "Вы перевели приветствие, но пропустили вопрос «Как тебя зовут?».")],
    classmate_and_possessive: [(window.I18N?.guided_practice_until_wrong || "Пока неверно"), (window.I18N?.translation_feedback_teacher_is_a_teacher_classmate_is || "Teacher — учитель, classmate — одноклассница или одноклассник. В переводе также пропущено «моя».")],
    english_required: [(window.I18N?.guided_practice_until_wrong || "Пока неверно"), (window.I18N?.translation_feedback_write_the_translation_into_english || "Напишите перевод по-английски.")],
    choice: [(window.I18N?.guided_practice_until_wrong || "Пока неверно"), ''],
  };

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function punctuationByPosition(text) {
    const punctuation = new Map();
    let position = 0;
    for (const character of text) {
      if (/[.!?,;:]/.test(character)) {
        const key = position + character;
        punctuation.set(key, (punctuation.get(key) || 0) + 1);
      } else if (!/\s/.test(character)) position += 1;
    }
    return punctuation;
  }

  function formattedSample(recommendation, answer) {
    const sample = element('p');
    sample.lang = 'en';
    const original = typeof answer === 'string' ? punctuationByPosition(answer) : null;
    let position = 0;
    let fragment = '';
    for (const character of recommendation) {
      if (original && /[.!?,;:]/.test(character)) {
        const key = position + character;
        const remaining = original.get(key) || 0;
        original.set(key, remaining - 1);
        if (remaining <= 0) {
          sample.append(fragment, element('span', character, 'translation-feedback__punctuation'));
          fragment = '';
          continue;
        }
      } else if (!/\s/.test(character)) position += 1;
      fragment += character;
    }
    sample.append(fragment);
    return sample;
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
    render(panel, {correct, issue, punctuation, answer, reference, reviewed, message, followup} = {}) {
      const confirmedIssue = Object.hasOwn(issueText, issue) ? issueText[issue] : null;
      const state = correct ? 'correct' : reviewed ? 'reviewed'
        : issue === 'missing_how_are_you' || issue === 'missing_name_question' ? 'incomplete'
        : confirmedIssue ? 'incorrect' : 'unmatched';
      const [title, detail] = correct ? [(window.I18N?.guided_practice_it_is_true || "Верно!"), '']
        : reviewed ? [(window.I18N?.translation_feedback_sweetened_on_its_own || "Сверено самостоятельно"), (window.I18N?.translation_feedback_no_automatic_assessment || "Без автоматической оценки.")]
        : confirmedIssue || [(window.I18N?.final_exam_the_answer_does_not_match_the || "Ответ не совпал с эталоном"), ''];
      panel.classList.add('translation-feedback');
      panel.dataset.translationVerdict = state;
      panel.setAttribute('role', 'status');
      const heading = element('p', null, 'translation-feedback__title');
      const icon = element('i', null, 'fas ' + ({correct:'fa-check-circle', reviewed:'fa-book-open',
        incorrect:'fa-times-circle', incomplete:'fa-exclamation-circle', unmatched:'fa-exclamation-circle'}[state]));
      icon.setAttribute('aria-hidden', 'true');
      heading.append(icon, document.createTextNode(title));
      panel.replaceChildren(heading);
      if (detail) panel.append(element('p', detail));
      if (message) panel.append(element('p', message));
      if (correct && punctuation) {
        panel.append(element('p', (window.I18N?.translation_feedback_recommended_layout || "Рекомендуемое оформление"), 'translation-feedback__label'),
          formattedSample(punctuation, answer));
      } else if (reference) {
        const block = element('div', null, 'translation-feedback__reference');
        const sample = element('p', reference);
        sample.lang = 'en';
        block.append(element('p', (window.I18N?.translation_feedback_the_author_s_version || "Авторский вариант"), 'translation-feedback__label'), sample);
        panel.append(block);
      }
      if (followup) panel.append(element('p', followup, 'translation-feedback__label'));
      return panel;
    },
  };
})();
