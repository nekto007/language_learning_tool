(() => {
  'use strict';

  let currentAudio;
  const setAudioState = (audio, playing) => {
    const button = audio.closest('[data-grammar-clip]')?.querySelector('button');
    button?.setAttribute('aria-pressed', String(playing));
    button?.querySelector('i').classList.toggle('fa-volume-up', !playing);
    button?.querySelector('i').classList.toggle('fa-pause', playing);
  };

  document.querySelectorAll('[data-grammar-clip]').forEach(clip => {
    const audio = clip.querySelector('audio');
    const button = clip.querySelector('button');
    button.addEventListener('click', async () => {
      if (!audio.paused) {
        audio.pause();
        return;
      }
      if (currentAudio !== audio) currentAudio?.pause();
      currentAudio = audio;
      try {
        await audio.play();
        if (currentAudio !== audio) audio.pause();
      } catch (_) {
        setAudioState(audio, false);
      }
    });
    audio.addEventListener('play', () => setAudioState(audio, true));
    for (const event of ['pause', 'ended', 'error']) {
      audio.addEventListener(event, () => setAudioState(audio, false));
    }
    audio.addEventListener('error', () => { button.disabled = true; });
  });

  const root = document.getElementById('guided-practice');
  const reference = root?.querySelector('[data-grammar-reference]');
  if (!reference) return;
  const body = reference.querySelector('[data-grammar-reference-body]');
  const afterBody = body.nextElementSibling;
  const drawer = root.querySelector('[data-grammar-drawer]');
  const open = root.querySelector('[data-grammar-open]');
  const key = `llt:grammar-section:${root.dataset.account}:${root.dataset.lesson}`;
  let lastSection;
  try { lastSection = sessionStorage.getItem(key); } catch (_) {}

  const jump = (id, focus) => {
    const section = document.getElementById(id);
    if (!section || !body.contains(section)) return;
    lastSection = section.id;
    try { sessionStorage.setItem(key, lastSection); } catch (_) {}
    if (focus) section.focus({preventScroll: true});
    section.scrollIntoView({block: 'start'});
  };

  body.querySelectorAll('[data-grammar-jump]').forEach(link => {
    link.addEventListener('click', event => {
      event.preventDefault();
      jump(link.hash.slice(1), true);
    });
  });

  open.addEventListener('click', () => {
    if (drawer.open) return;
    drawer.append(body);
    drawer.showModal();
    drawer.scrollTop = 0;
    if (lastSection) jump(lastSection, false);
  });
  drawer.addEventListener('close', () => {
    if (currentAudio && body.contains(currentAudio)) currentAudio.pause();
    reference.insertBefore(body, afterBody);
    if (!open.closest('[hidden]')) open.focus({preventScroll: true});
  });
  reference.addEventListener('toggle', () => {
    if (!reference.open && currentAudio && reference.contains(currentAudio)) currentAudio.pause();
  });
})();
