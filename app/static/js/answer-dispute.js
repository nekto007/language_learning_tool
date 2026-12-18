/* Shared optional note field for verified answer disputes. */
(() => {
  const field = (initial = '') => {
    const wrapper = document.createElement('label');
    wrapper.className = 'd-block small mb-2';
    wrapper.textContent = (window.I18N?.answer_dispute_comment || 'Комментарий к ответу (необязательно)');
    const input = document.createElement('textarea');
    input.className = 'form-control';
    input.rows = 2;
    input.maxLength = 500;
    input.value = initial;
    wrapper.append(input);
    return {element: wrapper, value: () => input.value.trim()};
  };
  const attachLegacy = (parent, proof, answer, url) => {
    if (!parent || !proof) return;
    parent.querySelector('[data-legacy-dispute]')?.remove();
    const group = document.createElement('div');
    group.dataset.legacyDispute = 'true';
    const note = field();
    const action = document.createElement('button');
    action.type = 'button'; action.className = 'btn btn-outline-primary btn-sm';
    action.textContent = (window.I18N?.answer_dispute_action || 'Оспорить ответ');
    const status = document.createElement('p'); status.setAttribute('role', 'status');
    group.append(note.element, action, status); parent.append(group);
    action.addEventListener('click', async () => {
      action.disabled = true;
      try {
        const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
        const response = await fetch(url, {method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
          body: JSON.stringify({dispute_token: proof, answer, ...(note.value() ? {comment: note.value()} : {})})});
        if (!response.ok || (await response.json()).success !== true) throw new Error('dispute');
        status.textContent = (window.I18N?.guided_practice_answer_sent_to_check || 'Ответ передан на проверку');
        note.element.hidden = action.hidden = true;
      } catch (_) {
        status.textContent = (window.I18N?.guided_practice_i_cannot_confirm_the_request_i || 'Не удалось подтвердить отправку. Можно повторить запрос.');
        action.disabled = false;
      }
    });
  };
  window.LLTAnswerDispute = {field, attachLegacy};
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-answer-dispute-receipt]').forEach(parent => {
      try {
        attachLegacy(parent, parent.dataset.answerDisputeReceipt, JSON.parse(parent.dataset.disputedAnswer), parent.dataset.disputeUrl);
      } catch (_) { /* A missing saved receipt never creates an unverified report. */ }
    });
  });
})();
