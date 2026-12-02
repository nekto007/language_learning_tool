import {LLTAudioPlayer, rangeDuration} from './llt-audio-player.js?v=20261203-shadow';

const mountedPlayers = new Set();

export function mountLessonAudio(root, onListened, {seekFrom = Infinity, inlineRates = false} = {}) {
  const media = root.querySelector('audio');
  if (!media?.getAttribute('src')) {
    root.querySelector('[data-audio-reload]').hidden = true;
    root.querySelector('[data-audio-rate-menu]').hidden = true;
    return;
  }
  const player = new LLTAudioPlayer(root, {seek: false, pitch: true});
  const menu = root.querySelector('[data-audio-rate-menu]');
  let listened = false;

  function setRateMenu() {
    root.dataset.longClip = String(inlineRates);
    root.dataset.rateAll = String(!inlineRates && media.duration > 5);
    menu.open = inlineRates;
    player.setSeek(media.duration >= seekFrom);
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
      if (other !== player) other.pause();
      if (!other.audio.isConnected) mountedPlayers.delete(other);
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
  for (const other of mountedPlayers) {
    if (!other.audio.isConnected) {
      other.pause();
      mountedPlayers.delete(other);
    }
  }
  mountedPlayers.add(player);
  player.enable(true);
}
