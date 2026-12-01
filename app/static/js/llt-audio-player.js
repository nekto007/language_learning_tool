export function audioTime(value) {
  const seconds = Math.max(0, Math.round(Number(value) || 0));
  return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
}

export function mergePlayedRanges(ranges) {
  const ordered = [...ranges].sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const [start, end] of ordered) {
    const tail = merged.at(-1);
    if (tail && start <= tail[1]) tail[1] = Math.max(end, tail[1]);
    else if (end > start) merged.push([start, end]);
  }
  return merged;
}

export function rangeDuration(ranges) {
  return ranges.reduce((sum, [start, end]) => sum + end - start, 0);
}

export function firstSkippedRange(ranges, position, duration, edge, tail) {
  const end = Math.min(duration, Math.max(position, ranges.at(-1)?.[1] || 0));
  const gaps = [];
  let checkpoint = 0;
  for (const [start, finish] of ranges) {
    if (start > checkpoint) gaps.push([checkpoint, start]);
    checkpoint = finish;
  }
  if (end > checkpoint) gaps.push([checkpoint, end]);
  const required = gaps.find(([start, finish]) => finish - start > (finish === duration ? tail : edge));
  if (required || end < duration || duration - rangeDuration(ranges) <= tail + edge) return required;
  return gaps.reduce((longest, gap) => !longest || gap[1] - gap[0] > longest[1] - longest[0] ? gap : longest, undefined);
}

export class LLTAudioPlayer {
  constructor(root, {duration, position = 0, speed = 100, seek = true, mini = null} = {}) {
    this.root = root;
    this.audio = root.querySelector('audio');
    this.duration = duration || 0;
    this.position = position;
    this.seekEnabled = seek;
    this.status = root.querySelector('[data-audio-status]');
    this.playButton = root.querySelector('[data-audio-play]');
    this.mini = mini;
    this.playButtons = [this.playButton];
    if (mini) this.playButtons.push(mini.querySelector('[data-audio-play]'));
    this.slider = root.querySelector('[data-audio-slider]');
    this.skipButtons = [...root.querySelectorAll('[data-audio-skip]')];
    if (mini) this.skipButtons.push(...mini.querySelectorAll('[data-audio-skip]'));
    this.retry = root.querySelector('[data-audio-reload]');
    this.rateInputs = [...root.querySelectorAll('input[data-audio-rate], input[name="audio-playback-rate"]')];
    this.played = [];
    this.elapsed = 0;
    this.anchor = 0;
    this.tracking = false;
    this.rate = speed / 100;
    this.reconciled = false;
    this.ready = false;
    this.enabled = false;
    this.retry.addEventListener('click', () => {
      if (!this.audio) { window.location.reload(); return; }
      this.capture();
      this.position = Math.round(this.audio.currentTime * 1000) || this.position;
      this.ready = false;
      this.reconciled = false;
      this.refreshControls();
      this.status.textContent = this.status.dataset.loading;
      this.retry.hidden = true;
      this.audio.load();
    });
    this.rateInputs.forEach(input => {
      input.checked = Number(input.value) === speed;
      input.addEventListener('change', () => {
        if (!input.checked) return;
        this.capture();
        this.rate = Number(input.value) / 100;
        if (this.audio) this.audio.playbackRate = this.rate;
        this.reflectMiniPosition();
        this.emit('rate', Number(input.value));
      });
    });
    if (!this.audio) return;
    this.audio.playbackRate = this.rate;
    this.bindVolume(root.querySelector('[data-audio-volume]'));
    if (mini) this.bindMini();
    this.bind();
    if (this.audio.readyState >= 1) this.loaded();
    else if (this.audio.error) this.error();
  }

  emit(name, detail) {
    this.root.dispatchEvent(new CustomEvent('llt-audio:' + name, {detail}));
  }

  bindVolume(control) {
    if (!control) return;
    const audio = this.audio;
    const key = 'llt:audio:volume';
    try {
      const saved = localStorage.getItem(key);
      if (saved !== null && Number(saved) >= 0 && Number(saved) <= 100) audio.volume = Number(saved) / 100;
    } catch (_) { }
    const reflectVolume = () => {
      control.value = Math.round(audio.volume * 100);
      control.setAttribute('aria-valuetext', control.value + '%');
      control.previousElementSibling.className = audio.volume === 0 ? 'fas fa-volume-mute' : 'fas fa-volume-up';
    };
    reflectVolume();
    audio.addEventListener('volumechange', reflectVolume);
    control.addEventListener('input', () => {
      audio.volume = Number(control.value) / 100;
      reflectVolume();
      try { localStorage.setItem(key, control.value); } catch (_) { }
    });
  }

  bindMini() {
    const host = this.mini.parentElement;
    const observer = new IntersectionObserver(() => this.updateMini());
    observer.observe(this.root);
    observer.observe(host);
    this.mini.querySelector('[data-audio-mini-return]').addEventListener('click', () => {
      this.playButton.focus({preventScroll:true});
      this.root.scrollIntoView({block:'start', behavior:'smooth'});
    });
  }

  updateMini() {
    if (!this.mini) return;
    const host = this.mini.parentElement;
    const visible = this.enabled && this.ready && !host.hidden &&
      this.root.getBoundingClientRect().bottom <= 0 && host.getBoundingClientRect().bottom > 0;
    if (!visible && this.mini.contains(document.activeElement)) {
      this.playButton.focus({preventScroll:true});
    }
    this.mini.hidden = !visible;
  }

  bind() {
    const audio = this.audio;
    let seekCheckpoint;
    audio.addEventListener('loadedmetadata', () => this.loaded());
    audio.addEventListener('error', () => this.error());
    audio.addEventListener('waiting', () => {
      this.capture();
      this.tracking = false;
      this.status.textContent = this.status.dataset.buffering;
    });
    audio.addEventListener('playing', () => {
      this.anchor = audio.currentTime;
      this.tracking = true;
      this.status.textContent = '';
      this.reflectPlay();
    });
    audio.addEventListener('seeking', () => {
      this.tracking = false;
    });
    audio.addEventListener('seeked', () => {
      this.anchor = audio.currentTime;
      this.tracking = !audio.paused && audio.readyState >= 3;
      this.reflectPosition();
      window.clearTimeout(seekCheckpoint);
      seekCheckpoint = window.setTimeout(() => this.emit('checkpoint'), 250);
    });
    audio.addEventListener('timeupdate', () => {
      this.capture();
      this.reflectPosition();
    });
    for (const name of ['pause', 'ended']) {
      audio.addEventListener(name, () => {
        this.capture();
        this.tracking = false;
        this.reflectPosition();
        this.reflectPlay();
        this.emit('checkpoint');
      });
    }
    this.playButtons.forEach(button => {
      button.addEventListener('click', () => {
        if (!audio.paused) { audio.pause(); return; }
        audio.play().catch(() => this.error());
      });
    });
    this.slider.addEventListener('input', () => this.seek(Number(this.slider.value)));
    this.skipButtons.forEach(button => button.addEventListener('click', () => {
      this.seek(audio.currentTime + Number(button.dataset.audioSkip));
    }));
  }

  capture() {
    const audio = this.audio;
    if (!audio) return;
    const time = audio.currentTime;
    if (this.tracking && !audio.seeking && time > this.anchor) {
      this.elapsed += ((time - this.anchor) * 1000) / this.rate;
    }
    this.anchor = time;
    const ranges = [];
    for (let i = 0; i < audio.played.length; i++) {
      ranges.push([Math.round(audio.played.start(i) * 1000), Math.min(this.duration, Math.round(audio.played.end(i) * 1000))]);
    }
    this.played = mergePlayedRanges([...this.played, ...ranges]);
  }

  snapshot() {
    this.capture();
    return {
      ranges: this.played,
      position_ms: Math.min(this.duration, Math.round(this.audio.currentTime * 1000)),
      elapsed_ms: Math.ceil(Math.max(this.elapsed, rangeDuration(this.played) / 1.5)),
    };
  }

  loaded() {
    const audio = this.audio;
    if (!Number.isFinite(audio.duration) || audio.duration <= 0) { this.error(); return; }
    if (!this.duration) this.duration = Math.round(audio.duration * 1000);
    this.ready = true;
    if (!this.reconciled) {
      this.reconciled = true;
      if (this.position > 0) audio.currentTime = Math.min(this.position / 1000, audio.duration);
    }
    this.slider.max = audio.duration;
    const duration = audioTime(this.duration / 1000);
    this.root.querySelector('[data-audio-duration]').textContent = duration;
    const label = this.root.querySelector('[data-audio-duration-label]');
    label.textContent = label.textContent.split(' · ')[0] + ' · ' + duration;
    this.retry.hidden = true;
    this.status.textContent = '';
    this.reflectPosition();
    this.refreshControls();
  }

  error() {
    this.capture();
    this.tracking = false;
    this.ready = false;
    this.refreshControls();
    this.status.textContent = this.status.dataset.error;
    this.retry.hidden = false;
  }

  enable(active) {
    this.enabled = active;
    this.refreshControls();
  }

  refreshControls() {
    const active = this.ready && this.enabled;
    this.playButtons.forEach(button => { button.disabled = !active; });
    this.slider.disabled = !active || !this.seekEnabled;
    this.skipButtons.forEach(button => { button.disabled = this.slider.disabled; });
    this.reflectPlay();
    this.updateMini();
  }

  seek(time) {
    if (!this.ready || !this.seekEnabled) return;
    this.capture();
    this.tracking = false;
    this.audio.currentTime = Math.max(0, Math.min(this.audio.duration, time));
    this.reflectPosition();
  }

  reflectPlay() {
    const playing = this.audio && !this.audio.paused && !this.audio.ended;
    this.playButtons.forEach(button => {
      button.querySelector('i').className = playing ? 'fas fa-pause' : 'fas fa-play';
      button.setAttribute('aria-label', playing ? button.dataset.labelPause : button.dataset.labelPlay);
    });
  }

  reflectMiniPosition() {
    if (!this.mini || !this.audio) return;
    const time = audioTime(this.audio.currentTime);
    const duration = audioTime(this.audio.duration);
    const rate = String(this.rate).replace('.', ',') + '×';
    this.mini.querySelector('[data-audio-mini-time]').textContent = time + ' / ' + duration + ' · ' + rate;
    const fill = this.audio.duration ? 100 * this.audio.currentTime / this.audio.duration : 0;
    this.mini.style.setProperty('--audio-mini-position', fill + '%');
  }

  reflectPosition() {
    const position = this.audio.currentTime;
    this.slider.value = position;
    this.slider.setAttribute('aria-valuetext', audioTime(position));
    const fill = this.audio.duration ? 100 * position / this.audio.duration : 0;
    this.slider.style.setProperty('--audio-position', fill + '%');
    this.root.querySelector('[data-audio-current]').textContent = audioTime(position);
    this.reflectMiniPosition();
    this.emit('position', position);
  }
}
