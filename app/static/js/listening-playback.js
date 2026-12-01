import {LLTAudioPlayer, audioTime, firstSkippedRange, mergePlayedRanges, rangeDuration} from './llt-audio-player.js?v=3';

const root = document.querySelector('[data-listening-playback]');
if (root) setupListening(root);

function setupListening(root) {
  const config = JSON.parse(document.getElementById('listening-playback-config').textContent);
  const draft = config.draft;
  const audioRoot = root.querySelector('[data-llt-audio]');
  const finish = root.querySelector('[data-li-finish]');
  const progress = root.querySelector('progress');
  const coverageTrack = root.querySelector('[data-li-coverage-track]');
  const marks = root.querySelector('[data-li-time-marks]');
  const gaps = root.querySelector('[data-li-gaps]');
  const gapTime = gaps.querySelector('[data-li-gap-time]');
  const gapJump = gaps.querySelector('[data-li-gap-jump]');
  const ahead = gaps.querySelector('[data-li-coverage-ahead]');
  const status = root.querySelector('[data-li-status]');
  const hint = root.querySelector('[data-li-hint]');
  const initialHint = hint.textContent.trim();
  const options = [...root.querySelectorAll('input[name="listening-mode"]')];
  let mode = draft?.mode || 'audio';
  let saved = draft;
  let stream = null;
  let sequence = 0;
  let accepted = 0;
  let finishing = false;
  let stopped = false;
  let time = null;
  let lastSave = '';
  let speedSave = Promise.resolve();
  let openRequest;
  let gap;
  const stage = root.querySelector('[data-li-reader-stage]');
  const player = new LLTAudioPlayer(audioRoot, {
    duration: draft?.duration_ms,
    position: draft?.position_ms,
    speed: config.speed,
    mini: stage?.querySelector('[data-audio-mini]'),
  });

  if (draft) {
    [...marks.children].forEach((tick, index) => {
      tick.textContent = audioTime(draft.duration_ms / 1000 * index / (marks.children.length - 1));
    });
  }
  gapJump.addEventListener('click', () => {
    if (gap) player.seek(gap[0] / 1000);
    if (gaps.hidden) player.playButton.focus({preventScroll:true});
  });

  function applyMode() {
    const option = options.find(input => input.value === mode);
    if (!option) mode = 'audio';
    options.forEach(input => { input.checked = input.value === mode; });
    if (stage) stage.hidden = mode === 'audio';
    root.querySelectorAll('[data-li-translation]').forEach(node => { node.hidden = mode !== 'translation'; });
    player.updateMini();
  }

  function displayProgress() {
    if (!draft) return;
    const ranges = mergePlayedRanges([...(saved?.ranges || []), ...player.played]);
    const covered = rangeDuration(ranges);
    const duration = draft.duration_ms;
    progress.max = duration;
    progress.value = covered;
    const position = Math.round((player.audio?.currentTime || 0) * 1000);
    const tolerance = config.coverage_tolerance;
    gap = saved?.ready ? undefined : firstSkippedRange(ranges, position, duration, tolerance.edge_ms, tolerance.tail_ms);
    const horizon = 100 * Math.min(duration, Math.max(position, ranges.at(-1)?.[1] || 0)) / duration;
    const unplayed = gap ? 'var(--li-gap)' : 'var(--li-line)';
    const stops = ranges.flatMap(([start, end]) => {
      const startPercent = `${100 * start / duration}%`;
      const endPercent = `${100 * end / duration}%`;
      return [`${unplayed} ${startPercent}`, `var(--li-accent) ${startPercent} ${endPercent}`, `${unplayed} ${endPercent}`];
    });
    const track = [`${unplayed} 0%`, ...stops, `${unplayed} ${horizon}%`, `var(--li-line) ${horizon}%`];
    coverageTrack.style.backgroundImage = gap || stops.length ? `linear-gradient(to right, ${track.join(', ')})` : '';
    root.querySelector('[data-li-covered]').textContent =
      `${Math.min(Math.floor(covered / 1000), Math.round(duration / 1000))} из ${Math.round(duration / 1000)} сек.`;
    if (!gap && gapJump === document.activeElement) player.playButton.focus({preventScroll:true});
    gaps.hidden = marks.hidden = !gap;
    ahead.hidden = horizon >= 100;
    gapJump.disabled = !player.ready || !stream || stopped;
    if (gap) {
      const start = Math.round(gap[0] / 1000);
      gapTime.textContent = audioTime(start) + '–' + audioTime(Math.max(start + 1, Math.round(gap[1] / 1000)));
    }
    hint.textContent = saved?.ready ? hint.dataset.ready : initialHint;
    finish.disabled = stopped || finishing || !saved?.ready;
  }

  async function post(url, body, keepalive = false) {
    const reply = await fetch(url, {
      method: 'POST', credentials: 'same-origin', keepalive,
      headers: {'Content-Type': 'application/json',
        'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || ''},
      body: JSON.stringify(body),
    });
    const payload = await reply.json();
    if (!reply.ok) throw new Error(payload.error || 'request_failed');
    return payload;
  }

  function report(error) {
    status.textContent = error.message === 'playback_changed' ? status.dataset.changed : status.dataset.failed;
    if (error.message === 'playback_changed') {
      stopped = true;
      player.audio?.pause();
      player.enable(false);
    }
    displayProgress();
  }

  function pending(body) {
    try { localStorage.setItem(config.storage_key, JSON.stringify(body)); } catch (_) { }
  }

  function acknowledge(sent) {
    try {
      const current = JSON.parse(localStorage.getItem(config.storage_key));
      if (current?.stream === sent.stream && current.sequence <= sent.sequence) {
        localStorage.removeItem(config.storage_key);
      }
    } catch (_) { }
  }

  async function restorePending() {
    let body;
    try { body = JSON.parse(localStorage.getItem(config.storage_key)); } catch (_) { }
    if (!body || body.stream !== draft?.stream) return;
    try {
      await post(config.endpoint, body);
      acknowledge(body);
    } catch (error) {
      if (!['playback_changed', 'invalid_playback'].includes(error.message)) throw error;
      acknowledge(body);
    }
  }

  function open() {
    if (openRequest) return openRequest;
    openRequest = restorePending().then(() => post(config.endpoint, {action:'open', replay:config.replay})).then(response => {
      saved = response;
      stream = response.stream;
      mode = response.mode;
      const url = new URL(window.location.href);
      if (url.searchParams.has('retry') || url.searchParams.has('reset')) {
        url.searchParams.delete('retry');
        url.searchParams.delete('reset');
        window.history.replaceState(null, '', url);
      }
      if (!player.audio || Math.abs(player.audio.currentTime * 1000 - response.position_ms) > 250) {
        if (player.ready) player.seek(response.position_ms / 1000);
        else player.position = response.position_ms;
      }
      applyMode();
      displayProgress();
      player.enable(true);
      time = window.setInterval(() => save().catch(report), 4000);
    }).catch(error => {
      openRequest = null;
      report(error);
      audioRoot.querySelector('[data-audio-reload]').hidden = false;
    });
    return openRequest;
  }

  async function save({keepalive = false, force = false} = {}) {
    if (!stream || stopped) return saved;
    const snapshot = {...player.snapshot(), mode};
    const identity = JSON.stringify(snapshot);
    if (!force && identity === lastSave) return saved;
    const submitted = ++sequence;
    const body = {action:'save', stream, sequence:submitted, ...snapshot};
    pending(body);
    const reply = await post(config.endpoint, body, keepalive);
    acknowledge(body);
    if (submitted >= accepted) {
      accepted = submitted;
      lastSave = identity;
      saved = reply;
      status.textContent = '';
      displayProgress();
    }
    return reply;
  }

  function showResult(result, dailyPlan, silent) {
    stopped = true;
    window.clearInterval(time);
    player.audio?.pause();
    player.enable(false);
    root.hidden = true;
    const panel = document.querySelector('[data-li-result]');
    if (result) {
      const covered = audioTime(result.covered_ms / 1000);
      const duration = audioTime(result.duration_ms / 1000);
      panel.hidden = false;
      panel.querySelector('[data-li-result-coverage]').textContent = covered + ' из ' + duration;
      const practiceTime = panel.querySelector('[data-li-result-time]');
      const seconds = Math.round(result.played_ms / 1000);
      const minutes = Math.floor(seconds / 60);
      practiceTime.textContent = [minutes && `${minutes} ${practiceTime.dataset.minutes}`,
        (seconds % 60 || !minutes) && `${seconds % 60} ${practiceTime.dataset.seconds}`].filter(Boolean).join(' ');
      const xp = result.course_xp + result.listening_xp;
      if (xp > 0) {
        const parts = [];
        if (result.course_xp > 0) parts.push('Курс: +' + result.course_xp);
        if (result.listening_xp > 0) parts.push('Аудирование: +' + result.listening_xp);
        panel.querySelector('[data-li-result-xp]').hidden = false;
        panel.querySelector('[data-li-result-xp-parts]').textContent = parts.join(' · ');
        panel.querySelector('[data-li-result-xp-total]').textContent = '+' + xp + ' XP';
      }
    }
    window.showLessonCompletion({
      allowRetry:true, brandedRetryLabel:root.dataset.replayLabel, reviewResults:true,
      daily_plan_ctx:dailyPlan, silent,
    });
  }

  options.forEach(input => input.addEventListener('change', () => {
    mode = input.value;
    applyMode();
    save().catch(report);
  }));
  audioRoot.addEventListener('llt-audio:rate', event => {
    const speed = event.detail;
    speedSave = speedSave.catch(() => {}).then(() => post(config.endpoint, {action:'speed', speed}));
    speedSave.catch(report);
  });
  audioRoot.addEventListener('llt-audio:position', displayProgress);
  audioRoot.addEventListener('llt-audio:checkpoint', () => save().catch(report));
  audioRoot.querySelector('[data-audio-reload]').addEventListener('click', () => {
    if (player.audio && !stream) open();
  });
  window.addEventListener('pagehide', () => save({keepalive:true, force:true}).catch(() => {}));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') save({keepalive:true}).catch(() => {});
  });
  finish.addEventListener('click', async () => {
    if (finishing || !stream) return;
    finishing = true;
    finish.disabled = true;
    try {
      player.audio.pause();
      await save({force:true});
      const result = await post(config.submit, {playback_stream:stream, lesson_type:'listening_immersion'});
      if (!result.completed) throw new Error('incomplete');
      showResult(result.listening_playback, result.daily_plan_ctx, false);
    } catch (error) {
      report(error);
    } finally {
      finishing = false;
      displayProgress();
    }
  });

  if (config.existing) {
    showResult(config.result, undefined, true);
    return;
  }
  applyMode();
  displayProgress();
  if (player.audio) open();
}
