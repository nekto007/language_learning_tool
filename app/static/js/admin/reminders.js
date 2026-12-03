(() => {
  const root = document.querySelector('[data-reminders]');
  if (!root) return;

  const form = root.querySelector('#reminderSendForm');
  const selectAll = form.querySelector('#select-all');
  const boxes = Array.from(form.querySelectorAll('.user-checkbox:not(:disabled)'));
  const subject = form.querySelector('#custom_subject');
  const campaign = form.querySelector('#reminder-campaign');
  const preview = form.querySelector('#reminder-preview');
  const selectedCount = form.querySelector('#selected-count');
  const send = form.querySelector('#send-reminders');
  const dialog = form.querySelector('#reminder-confirmation');
  const sendLabel = send.textContent;
  let confirmed = false;
  let submitting = false;

  function updateSelection() {
    const count = boxes.filter(box => box.checked).length;
    selectedCount.textContent = 'Выбрано: ' + count;
    send.disabled = submitting || count === 0;
    if (selectAll) {
      selectAll.checked = count > 0 && count === boxes.length;
      selectAll.indeterminate = count > 0 && count < boxes.length;
    }
    return count;
  }

  selectAll?.addEventListener('change', () => {
    boxes.forEach(box => { box.checked = selectAll.checked; });
    updateSelection();
  });
  boxes.forEach(box => box.addEventListener('change', updateSelection));
  updateSelection();
  window.addEventListener('pageshow', () => {
    confirmed = false;
    submitting = false;
    send.textContent = sendLabel;
    updateSelection();
  });

  root.querySelector('#reminder-audience').addEventListener('change', event => {
    const audience = event.currentTarget.selectedOptions[0];
    const url = new URL(audience.dataset.url, window.location.origin);
    url.searchParams.set('campaign', campaign.value);
    window.location.assign(url);
  });

  function updateCampaign() {
    const option = campaign.selectedOptions[0];
    if (option) preview.href = option.dataset.preview;
    return option;
  }

  campaign.addEventListener('change', () => {
    const option = updateCampaign();
    if (option) subject.value = option.dataset.subject;
  });
  updateCampaign();

  form.addEventListener('submit', event => {
    if (submitting) {
      event.preventDefault();
      return;
    }
    const count = updateSelection();
    if (confirmed && count > 0) {
      confirmed = false;
      submitting = true;
      send.disabled = true;
      send.textContent = 'Отправляем…';
      return;
    }
    event.preventDefault();
    if (!count || dialog.open) return;

    const option = campaign.selectedOptions[0];
    if (typeof dialog.showModal !== 'function') {
      if (window.confirm('Отправить рассылку ' + count + ' получателям?')) {
        confirmed = true;
        form.requestSubmit();
      }
      return;
    }
    dialog.querySelector('[data-confirm-count]').textContent = count;
    dialog.querySelector('[data-confirm-campaign]').textContent = option.textContent.trim();
    dialog.querySelector('[data-confirm-subject]').textContent = subject.value.trim() || option.dataset.subject;
    dialog.showModal();
  });

  dialog.querySelector('[data-confirm-cancel]').addEventListener('click', () => dialog.close());
  dialog.querySelector('[data-confirm-send]').addEventListener('click', () => {
    confirmed = true;
    dialog.close();
    form.requestSubmit();
  });
})();
