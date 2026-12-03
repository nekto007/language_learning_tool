import {LLTAudioPlayer, audioTime, firstSkippedRange} from './llt-audio-player.js?v=20261203-shadow-final';

const root = document.querySelector('[data-shadow-web]');
if (root) setup(root);

function setup(root) {
  const config = JSON.parse(document.getElementById('shadow-web-config').textContent);
  const initialPlan = JSON.parse(document.getElementById('shadow-web-plan').textContent);
  const practice = root.querySelector('[data-shadow-practice]');
  const phases = [...root.querySelectorAll('[data-shadow-phase]')];
  const audioRoot = root.querySelector('[data-llt-audio]');
  audioRoot.dataset.replayLabel = 'Прослушать ещё раз';
  audioRoot.dataset.rateAll = 'true';
  const player = new LLTAudioPlayer(audioRoot, {
    duration: config.draft?.duration_ms,
    position: config.draft?.phases[config.draft.step - 1]?.position_ms || 0,
    seek: false, pitch: true, countFullPlays: true,
    mini: root.querySelector('[data-audio-mini]'),
  });
  const resultPanel = root.querySelector('#shadow-confirmed-result');
  const status = root.querySelector('[data-shadow-status]');
  const coverage = root.querySelector('[data-shadow-coverage]');
  const stepper = root.querySelector('.shadow-web__steps');
  const steps = [...stepper.children];
  const covered = coverage.querySelector('[data-shadow-covered]');
  const coverageBar = coverage.querySelector('progress');
  const finish = root.querySelector('[data-shadow-finish]');
  const reconnect = root.querySelector('[data-shadow-reconnect]');
  const gap = root.querySelector('[data-shadow-gap]');
  const restart = root.querySelector('[data-shadow-restart]');
  let snapshot = config.draft;
  let sequence = 0;
  let fullPlays = 0;
  let activity = null;
  let busy = false;
  let invalid = false;
  let finished = false;
  let lastSaved = '';
  let timer;
  let previousState;
  let pending = Promise.resolve();
  let selectedGap;
  const ratings = {easy:'Уверенно', ok:'С небольшими трудностями', hard:'Пока сложно'};

  async function post(data, keepalive = false) {
    const response = await fetch(root.dataset.endpoint, {
      method:'POST', credentials:'same-origin', keepalive,
      headers:{'Content-Type':'application/json',
        'X-CSRFToken':document.querySelector('meta[name="csrf-token"]')?.content || ''},
      body:JSON.stringify(data),
    });
    const dataOut = await response.json();
    if (!response.ok) throw new Error(dataOut.error || 'network');
    return dataOut;
  }

  function store(data) {
    try { localStorage.setItem(root.dataset.storageKey, JSON.stringify(data)); } catch (_) {}
  }

  function stored() {
    try { return JSON.parse(localStorage.getItem(root.dataset.storageKey)); } catch (_) { return null; }
  }

  function clear(body) {
    const previous = stored();
    if (previous?.stream !== body.stream || previous.sequence > body.sequence) return;
    try { localStorage.removeItem(root.dataset.storageKey); } catch (_) {}
  }

  function report(error) {
    invalid = error.message === 'playback_changed';
    if (invalid) {
      player.pause();
      player.enable(false);
    }
    status.textContent = invalid ? 'Практика продолжилась в другой вкладке. Обновите страницу.'
      : 'Не удалось сохранить практику. Попробуйте ещё раз.';
    reconnect.hidden = invalid || Boolean(snapshot?.stream && activity);
    display();
  }

  function display() {
    const step = snapshot?.step ?? 1;
    steps.forEach((element, index) => {
      const confirmed = Boolean(snapshot?.phases[index]?.ready);
      element.toggleAttribute('data-confirmed', confirmed);
      element.querySelector('[data-shadow-step-done]').hidden = !confirmed;
      if (step === index + 1) element.setAttribute('aria-current', 'step');
      else element.removeAttribute('aria-current');
    });
    const current = step <= 2 ? snapshot?.phases[step - 1] : null;
    coverage.hidden = !current;
    if (current) {
      const duration = Math.round(snapshot.duration_ms / 1000);
      const seconds = current.ready ? duration : Math.floor(current.covered_ms / 1000);
      coverageBar.value = current.covered_ms;
      covered.textContent = seconds + ' из ' + duration + ' сек.';
      coverageBar.setAttribute('aria-valuetext', covered.textContent);
    }
    selectedGap = current && !current.ready && player.seekEnabled
      ? firstSkippedRange(current.ranges, Math.round(player.audio.currentTime * 1000), snapshot.duration_ms, 50, 0)
      : null;
    gap.hidden = !selectedGap;
    for (const button of root.querySelectorAll('[data-shadow-move]')) {
      button.disabled = busy || invalid || !activity || (Number(button.dataset.shadowMove) > step && !current?.ready);
    }
    const rating = root.querySelector('[name="shadow-rating"]:checked')?.value;
    finish.disabled = busy || invalid || !activity || !snapshot?.phases.every(phase => phase.ready) || !rating;
    restart.hidden = rating !== 'hard';
    restart.disabled = busy || invalid;
  }

  function presentStep(focus = false) {
    const step = snapshot.step;
    player.pause();
    for (const phase of phases) phase.hidden = Number(phase.dataset.shadowPhase) !== step;
    const target = phases[step - 1];
    if (step <= 2) {
      target.querySelector('[data-shadow-player-slot]').append(audioRoot);
      target.querySelector('[data-shadow-coverage-slot]').append(coverage);
      player.duration = snapshot.duration_ms;
      player.setSeek(snapshot.duration_ms >= 15000);
      audioRoot.hidden = false;
      player.resetRecording(snapshot.phases[step - 1].position_ms);
      player.enable(true);
    } else {
      audioRoot.hidden = true;
      player.enable(false);
    }
    fullPlays = 0;
    sequence = 0;
    lastSaved = '';
    activity = snapshot.stream;
    display();
    if (focus) {
      const heading = target.querySelector('h2');
      heading.focus({preventScroll:true});
      stepper.scrollIntoView({block:'start', behavior:'instant'});
    }
  }

  function save(force = false, keepalive = false) {
    if (!activity || finished || invalid || snapshot.step > 2 || !player.ready) return Promise.resolve();
    const media = {...player.snapshot(), full_plays:fullPlays};
    const identity = JSON.stringify(media);
    if (!force && identity === lastSaved) return pending;
    const body = {action:'save', attempt:snapshot.attempt, stream:activity, step:snapshot.step, sequence:++sequence, ...media};
    const submit = async () => {
      if (activity !== body.stream || invalid) return;
      store(body);
      const response = await post(body, keepalive);
      clear(body);
      if (activity !== body.stream) return;
      snapshot = response;
      lastSaved = identity;
      status.textContent = '';
      display();
    };
    if (keepalive) return submit();
    pending = pending.catch(() => {}).then(submit);
    return pending;
  }

  async function connect() {
    if (busy) return;
    busy = true;
    const queued = stored();
    try {
      if (queued?.action === 'save' && queued.stream === config.draft?.stream) {
        try {
          await post(queued);
        } catch (error) {
          if (!['playback_changed','invalid_playback'].includes(error.message)) throw error;
        }
        clear(queued);
      }
      snapshot = await post({action:'open', replay:config.replay});
      presentStep();
      const url = new URL(location.href);
      url.searchParams.delete('retry');
      url.searchParams.delete('reset');
      history.replaceState(null, '', url);
      reconnect.hidden = true;
      status.textContent = '';
      timer ??= window.setInterval(() => {
        if (!busy) save().catch(report);
      }, 4000);
    } catch (error) {
      report(error);
    } finally {
      busy = false;
      display();
    }
  }

  async function move(target) {
    if (busy || invalid || !activity) return;
    busy = true;
    display();
    player.pause();
    try {
      await save(true);
      snapshot = await post({action:'move', attempt:snapshot.attempt, stream:activity, target});
      presentStep(true);
    } catch (error) {
      report(error);
    } finally {
      busy = false;
      display();
    }
  }

  function showResult(receipt, plan = initialPlan) {
    finished = true;
    window.clearInterval(timer);
    player.pause();
    player.enable(false);
    practice.hidden = true;
    const review = resultPanel.querySelector('[data-shadow-review]');
    review.querySelector('[data-shadow-review-player]').append(audioRoot);
    review.addEventListener('toggle', () => {
      if (!review.open) { player.pause(); return; }
      if (!player.enabled) {
        audioRoot.hidden = false;
        player.setLoop(false);
        player.setSeek((snapshot?.duration_ms || player.duration) >= 15000);
        player.resetRecording();
        player.enable(true);
      }
    });
    const metrics = resultPanel.querySelector('[data-shadow-metrics]');
    metrics.hidden = !Number.isInteger(receipt.played_ms);
    if (!metrics.hidden) {
      metrics.querySelector('[data-shadow-time]').textContent = audioTime(receipt.played_ms / 1000);
      metrics.querySelector('[data-shadow-full-plays]').textContent = receipt.full_plays;
    }
    const assessment = resultPanel.querySelector('[data-shadow-assessment]');
    const rating = ratings[receipt.rating];
    assessment.hidden = !rating;
    if (rating) assessment.querySelector('[data-shadow-rating-name]').textContent = rating;
    resultPanel.querySelector('[data-shadow-confirmed]').hidden = !receipt.attempt;
    const planMode = plan?.is_daily_plan === true;
    const next = planMode
      ? {href:plan.next_slot_url,title:plan.next_slot_title,label:'Дальше по плану',planned:true}
      : {href:root.dataset.next,title:root.dataset.nextTitle,number:Number(root.dataset.nextNumber) || null,label:'Следующий урок →',
        icon:root.querySelector('[data-shadow-next-icon]')?.content.firstElementChild.cloneNode(true)};
    const back = planMode ? {href:root.dataset.dashboard,label:'К плану дня',plan:true}
      : {href:root.dataset.exit,label:'К списку уроков'};
    const completion = window.LessonCompletion;
    completion?.setActions(resultPanel,next,back);
    completion?.showReceipt(resultPanel,{version:1,
      xp_rewards:[['Курс',receipt.xp_awarded],['Челлендж',receipt.challenge_bonus_xp]]});
    if (receipt.xp_awarded === 0 && !(receipt.challenge_bonus_xp > 0)) {
      const xp = resultPanel.querySelector('[data-result-xp]');
      xp.replaceChildren(resultPanel.querySelector('[data-shadow-zero-xp]').content.cloneNode(true));
      xp.classList.add('lesson-result__xp--summary', 'shadow-web__xp--zero');
      xp.hidden = false;
    }
  }

  for (const button of root.querySelectorAll('[data-shadow-move]')) {
    button.addEventListener('click', () => move(Number(button.dataset.shadowMove)));
  }
  restart.addEventListener('click', async () => {
    if (busy || invalid || !activity) return;
    busy = true;
    display();
    try {
      snapshot = await post({action:'restart', attempt:snapshot.attempt, stream:activity});
      root.querySelectorAll('[name="shadow-rating"]').forEach(radio => { radio.checked = false; });
      presentStep(true);
    } catch (error) {
      report(error);
    } finally {
      busy = false;
      display();
    }
  });
  finish.addEventListener('click', async () => {
    const rating = root.querySelector('[name="shadow-rating"]:checked')?.value;
    if (busy || invalid || !activity || !rating) return;
    busy = true;
    display();
    try {
      const result = await post({action:'finish', attempt:snapshot.attempt, stream:activity, rating});
      if (result.completed !== true) throw new Error('network');
      showResult(result,result.daily_plan_ctx);
    } catch (error) { report(error); }
    finally { busy = false; display(); }
  });
  root.querySelectorAll('[name="shadow-rating"]').forEach(radio => radio.addEventListener('change', display));
  reconnect.addEventListener('click', connect);
  gap.addEventListener('click', () => { if (selectedGap) player.seek(selectedGap[0] / 1000); });
  audioRoot.addEventListener('llt-audio:checkpoint', () => {
    if (!busy) queueMicrotask(() => { if (!busy) save().catch(report); });
  });
  audioRoot.addEventListener('llt-audio:full-play', () => { if (!finished) fullPlays += 1; });
  audioRoot.addEventListener('llt-audio:position', ({detail: time}) => {
    if (previousState === time) return;
    previousState = time;
    const words = root.querySelectorAll('[data-shadow-original] [data-start][data-end]');
    for (const word of words) {
      const active = time >= Number(word.dataset.start) && time < Number(word.dataset.end);
      if (active) word.setAttribute('aria-current', 'true');
      else word.removeAttribute('aria-current');
    }
  });
  if (config.draft?.duration_ms) player.setSeek(config.draft.duration_ms >= 15000);
  player.audio.addEventListener('loadedmetadata', () => {
    player.setSeek(player.duration >= 15000);
  });
  audioRoot.querySelector('[data-audio-rate-menu]').addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.currentTarget.open = false;
      event.currentTarget.querySelector('summary').focus();
    }
  });
  window.addEventListener('pagehide', () => save(true, true).catch(() => {}));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') save(true, true).catch(() => {});
  });
  if (config.completed) showResult(config.result);
  else connect();
}
