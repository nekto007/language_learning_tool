/* Shared written-answer feedback for practice and review. */
window.AnswerDiff = {
  async checkLegacyGap(endpoint, token, index, answer) {
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
    const response = await fetch(endpoint, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify({token, index, answer}),
    });
    if (!response.ok) throw new Error('answer_check_failed');
    return response.json();
  },
  append(container, feedback) {
    if (!container || !Array.isArray(feedback.diff) || (feedback.correct && !feedback.typo)) return false;
    const i18n = window.I18N;
    const block = document.createElement('div');
    block.className = 'answer-diff';
    if (feedback.typo) {
      const note = document.createElement('strong');
      note.textContent = i18n.answer_typo;
      block.append(note);
    }
    const answer = document.createElement('p');
    answer.append(i18n.answer_given + ' ');
    for (const segment of feedback.diff) {
      const kind = segment.kind;
      if (!['equal', 'missing', 'extra', 'wrong'].includes(kind)) continue;
      const span = document.createElement(kind === 'missing' ? 'ins' : kind === 'extra' ? 'del' : 'span');
      span.className = 'answer-diff__' + kind;
      span.textContent = segment.text;
      if (kind !== 'equal') span.title = i18n['answer_diff_' + kind];
      answer.append(span);
    }
    const expected = document.createElement('p');
    expected.textContent = i18n.answer_expected + ' ' + feedback.expected;
    block.append(answer, expected);
    container.append(block);
    return true;
  },
};
