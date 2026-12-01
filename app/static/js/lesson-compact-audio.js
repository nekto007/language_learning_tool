import {LLTAudioPlayer, rangeDuration} from './llt-audio-player.js?v=20261202';

const mountedPlayers = new Set();

export function mountLessonAudio(root, onListened, {hideRatesThrough = null} = {}) {
  const media = root.querySelector('audio');
  if (!media?.getAttribute('src')) {
    root.querySelector('[data-audio-reload]').hidden = true;
    root.querySelector('[data-audio-rate-menu]').hidden = true;
    return;
  }
  const player = new LLTAudioPlayer(root, {seek: false});
  const menu = root.querySelector('[data-audio-rate-menu]');
  menu.hidden = hideRatesThrough !== null;
  let listened = false;

  function setRateMenu() {
    const hideRates = hideRatesThrough !== null
      && (!Number.isFinite(media.duration) || Math.round(media.duration) <= hideRatesThrough);
    const longClip = hideRatesThrough !== null ? !hideRates : media.duration > 5;
    menu.hidden = hideRates;
    root.dataset.ratesHidden = String(hideRates);
    root.dataset.longClip = String(longClip);
    menu.open = longClip;
  }

  media.addEventListener('loadedmetadata', setRateMenu);
  if (player.ready) setRateMenu();
  menu.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || root.dataset.longClip === 'true') return;
    menu.open = false;
    menu.querySelector('summary').focus();
  });

  media.addEventListener('play', () => {
    for (const other of mountedPlayers) {
      if (!other.isConnected) mountedPlayers.delete(other);
      if (other !== media && !other.paused) other.pause();
    }
  });
  media.addEventListener('ended', () => {
    const label = root.dataset.replayLabel;
    if (label) {
      root.querySelector('[data-audio-duration-label]').textContent = label;
      player.playButton.dataset.labelPlay = label;
      player.reflectPlay();
    }
    if (!listened && player.duration - rangeDuration(player.snapshot().ranges) <= 25) {
      listened = true;
      onListened();
    }
  });
  for (const other of mountedPlayers) if (!other.isConnected) mountedPlayers.delete(other);
  mountedPlayers.add(media);
  player.enable(true);
}
