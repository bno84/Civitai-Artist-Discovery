import { api } from './api.js';
import { bindDialog } from './dialog.js';

// Music Scout: pick a video queue, then skim it one video at a time with sound. Two video
// elements take turns, so the next video is already buffering while the current one plays
// and → swaps instantly. Only the current and next videos ever hold a download.
const PAGE = 20;
// Ask for the next page while this many videos are still ahead of the reader.
const PREFETCH_AHEAD = 6;
// How long an item stays on screen before its reactions are asked for, and the wait after
// a failed ask.
const REACTION_DWELL_MS = 100;
const REACTION_RETRY_MS = 30000;
const STATE_KEY = 'civitaiMusicScout';
// A video counts as viewed once it has been the current one this long. Holding → to flick
// past a run of thumbnails should not mark them all.
const VIEWED_AFTER_MS = 600;
// How far a newly opened queue looks ahead for the first video not viewed yet.
const SKIP_VIEWED_PAGES = 10;
// Civitai's CDN sometimes hangs on a file rather than failing. A video or thumbnail that
// has not arrived by then is dropped instead of holding the player or a connection.
const LOAD_TIMEOUT_MS = 6000;
// The playing video restarts its download after each timeout, this many tries in all.
const LOAD_ATTEMPTS = 3;
// A saved place is only restored while recent; after that the queue opens fresh, since
// an old list misses what has been posted since.
const RESTORE_FRESH_MS = 5 * 60 * 1000;
const REACTIONS = [['Like', '👍', 'likeCount'], ['Heart', '❤️', 'heartCount'],
  ['Laugh', '😂', 'laughCount'], ['Cry', '😢', 'cryCount']];
const AUDIO_KEY = 'civitaiMusicScoutAudio';

const $ = id => document.getElementById(id);

function readJSON(storage, key) {
  try { return JSON.parse(storage.getItem(key) || 'null') || {}; } catch (_) { return {}; }
}

function formatCount(value) {
  const number = Math.max(0, Number(value) || 0);
  return number >= 1000 ? `${(number / 1000).toFixed(number >= 10000 ? 0 : 1)}k` : String(number);
}

function formatDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

export function mountMusicScout() {
  const saved = readJSON(sessionStorage, STATE_KEY);
  const audio = readJSON(localStorage, AUDIO_KEY);
  const state = {
    catalog: null, queue: null, perCreator: 3, items: [], index: 0, exhausted: false,
    loading: null, token: 0, active: false, refresh: false,
    // Reaction state is the account's own, so it is only known once signed in.
    auth: { connected: false, socialWrite: false },
    // Set by the server: only the collection's owner may add to it from here, while a
    // collection open to submissions takes them from anyone allowed to write.
    canAddFocus: false, canSubmit: new Set(),
    // Per collection key, the reader's submissions still waiting for the curator's review,
    // as Civitai reports them plus any made since: not in the collection until accepted.
    submitted: new Map(),
    // The account's reactions per video id: as last known, with local clicks applied at
    // once. `baseline` is what they were when the video's listing counts were read, so a
    // count shown is the listing's count adjusted by the reader's own change since.
    reacted: new Map(), baseline: new Map(), reactionQueue: new Map(),
    // Per collection key, whether each video is in it, by id; absent means unknown.
    members: new Map(), focusing: new Set(),
    muted: audio.muted === true, volume: Number.isFinite(audio.volume) ? audio.volume : 1,
  };
  let current = $('msVideoA');
  let spare = $('msVideoB');
  for (const video of [current, spare]) {
    video.controls = true;
    // Each video repeats until the reader moves on.
    video.loop = true;
    video.playsInline = true;
    video.preload = 'none';
    video.addEventListener('volumechange', () => {
      if (video !== current || video.dataset.forcedMute) return;
      state.muted = video.muted; state.volume = video.volume;
      localStorage.setItem(AUDIO_KEY, JSON.stringify({ muted: state.muted, volume: state.volume }));
    });
    video.addEventListener('error', () => {
      if (!video.getAttribute('src') || fallBack(video)) return;
      if (video !== current) return;
      clearTimeout(loadTimer);
      showVideoError('This video could not be played. Press → for the next one.');
    });
    // A browser without an HEVC decoder may load the file as sound over a blank picture.
    // A song has no picture by nature; its cover stays up as the poster.
    video.addEventListener('loadedmetadata', () => {
      const song = state.items.find(entry => String(entry.id) === video.dataset.itemId)?.kind === 'audio';
      if (video.getAttribute('src') && !video.videoWidth && !song) { fallBack(video); return; }
      if (resumePosition?.id === video.dataset.itemId) {
        if (Number.isFinite(video.duration) && video.duration > 0) {
          video.currentTime = Math.min(resumePosition.time, video.duration);
        }
        resumePosition = null;
      }
    });
    video.addEventListener('canplay', () => {
      if (video !== current) return;
      clearTimeout(loadTimer);
      if ($('msVideoError').dataset.kind === 'retry') showVideoError('');
    });
  }

  let resumePosition = null;
  let loadTimer = 0;
  // A stalled download is usually one hung connection; starting it again tends to work.
  function watchLoad(video, item, attempt = 1) {
    clearTimeout(loadTimer);
    if (video.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA) return;
    loadTimer = setTimeout(() => {
      if (video !== current || video.dataset.itemId !== String(item.id) ||
          video.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA) return;
      release(video);
      if (attempt >= LOAD_ATTEMPTS) {
        showVideoError(`This video did not load after ${LOAD_ATTEMPTS} tries. Press → for the next one.`);
        return;
      }
      showVideoError(`Still loading… retrying (${attempt + 1}/${LOAD_ATTEMPTS})`, 'retry');
      load(video, item, 'auto');
      play(video);
      watchLoad(video, item, attempt + 1);
    }, LOAD_TIMEOUT_MS);
  }

  // Some CDN JPEG URLs redirect to the original MP4. Decode just the first
  // frame for visible failures, keeping at most two extra decoders alive.
  const waitingFrames = new Set();
  const activeFrames = new Map();
  function loadFrames() {
    while (state.active && waitingFrames.size && activeFrames.size < 2) {
      const thumb = waitingFrames.values().next().value;
      waitingFrames.delete(thumb);
      if (!thumb.isConnected) continue;
      const video = document.createElement('video');
      video.muted = true;
      video.playsInline = true;
      video.preload = 'auto';
      const stop = () => {
        clearTimeout(timer);
        video.onloadeddata = video.onerror = null;
        video.removeAttribute('src');
        video.load();
        activeFrames.delete(thumb);
      };
      const finish = () => {
        frameLoader.unobserve(thumb);
        stop();
        loadFrames();
      };
      const timer = setTimeout(finish, LOAD_TIMEOUT_MS);
      activeFrames.set(thumb, stop);
      video.onerror = finish;
      video.onloadeddata = () => {
        const canvas = document.createElement('canvas');
        const scale = 192 / Math.max(video.videoWidth, video.videoHeight);
        canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
        canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        thumb.prepend(canvas);
        thumb.classList.remove('ms-thumb-missing');
        finish();
      };
      video.src = thumb.dataset.video;
    }
  }

  const frameLoader = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting) waitingFrames.add(target);
      else {
        waitingFrames.delete(target);
        activeFrames.get(target)?.();
      }
    }
    loadFrames();
  }, { root: $('msStrip') });

  // Thumbnails load as they scroll into the strip, each with the same time limit. Native
  // lazy loading gives no start time to measure that from.
  const thumbLoader = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      const image = entry.target;
      thumbLoader.unobserve(image);
      const fail = () => {
        const thumb = image.parentElement;
        if (!thumb?.isConnected) return;
        image.remove();
        thumb.classList.add('ms-thumb-missing');
        if (thumb.dataset.video) frameLoader.observe(thumb);
      };
      const timer = setTimeout(() => {
        if (image.complete && image.naturalWidth) return;
        image.removeAttribute('src');
        fail();
      }, LOAD_TIMEOUT_MS);
      image.addEventListener('load', () => clearTimeout(timer), { once: true });
      image.addEventListener('error', () => { clearTimeout(timer); fail(); }, { once: true });
      image.src = image.dataset.src;
    }
  }, { root: $('msStrip'), rootMargin: '0px 400px' });

  function remember() {
    sessionStorage.setItem(STATE_KEY, JSON.stringify({
      queue: state.queue, perCreator: state.perCreator, index: state.index, savedAt: Date.now(),
    }));
  }

  function message(text) { $('msMessage').textContent = text || ''; }
  function showVideoError(text, kind = 'error') {
    $('msVideoError').textContent = text || '';
    $('msVideoError').dataset.kind = kind;
    $('msVideoError').classList.toggle('hidden', !text);
  }

  // Dropping the source is what aborts a download; pausing alone keeps buffering it.
  function release(video) {
    video.pause();
    if (video.getAttribute('src')) { video.removeAttribute('src'); video.removeAttribute('poster'); video.load(); }
    delete video.dataset.itemId;
  }

  function load(video, item, preload) {
    if (video.dataset.itemId === String(item.id)) { video.preload = preload; return; }
    video.pause();
    video.poster = item.stillUrl || '';
    video.preload = preload;
    video.src = item.videoUrl;
    video.dataset.itemId = String(item.id);
  }

  // Originals are played as uploaded; one the browser cannot decode gets Civitai's
  // transcode instead, for the rest of this queue.
  function fallBack(video) {
    const item = state.items.find(entry => String(entry.id) === video.dataset.itemId);
    if (!item?.fallbackUrl || item.videoUrl === item.fallbackUrl) return false;
    item.videoUrl = item.fallbackUrl;
    const preload = video.preload;
    delete video.dataset.itemId;
    load(video, item, preload);
    if (video === current && state.active) { play(video); watchLoad(video, item); }
    return true;
  }

  function play(video) {
    video.volume = state.volume;
    video.muted = state.muted;
    delete video.dataset.forcedMute;
    $('msSound').classList.add('hidden');
    video.play().catch(error => {
      if (video !== current || !state.active || error?.name !== 'NotAllowedError') return;
      // The browser refused sound before any click on this page. Play silently and offer
      // one click to turn it on, rather than showing a frozen frame.
      video.dataset.forcedMute = '1';
      video.muted = true;
      $('msSound').classList.remove('hidden');
      video.play().catch(() => {});
    });
  }

  function renderQueues() {
    const host = $('msQueues');
    host.replaceChildren();
    for (const queue of state.catalog.queues) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'ms-queue';
      button.dataset.queue = queue.id;
      button.setAttribute('role', 'radio');
      button.setAttribute('aria-checked', String(queue.id === state.queue));
      const title = document.createElement('strong');
      title.textContent = queue.name;
      const note = document.createElement('small');
      note.textContent = queue.models ? `${queue.description} ${queue.models.join(', ')}.` : queue.description;
      button.append(title, note);
      button.title = 'Select again to start over from the top';
      button.addEventListener('click', () => selectQueue(queue.id, { force: true }));
      host.append(button);
    }
    // Queue options sit at the right end of the bar, apart from the queue choice itself.
    const capped = state.catalog.queues.filter(queue => queue.perCreator);
    const options = $('msOptions');
    options.replaceChildren();
    if (!capped.length) return;
    const label = document.createElement('label');
    label.className = 'ms-per-creator';
    label.textContent = 'Per creator ';
    const input = document.createElement('input');
    input.type = 'number'; input.min = '1'; input.max = String(state.catalog.perCreatorMax);
    input.value = String(state.perCreator); input.id = 'msPerCreator';
    input.setAttribute('aria-label', 'Videos per creator');
    input.title = `Used by ${capped.map(queue => `“${queue.name}”`).join(' and ')}`;
    input.addEventListener('change', () => {
      const value = Math.min(state.catalog.perCreatorMax, Math.max(1, Math.round(Number(input.value)) || 1));
      input.value = String(value);
      if (value === state.perCreator) return;
      state.perCreator = value;
      if (capped.some(queue => queue.id === state.queue)) selectQueue(state.queue, { force: true });
      else remember();
    });
    label.append(input);
    options.append(label);
  }

  function renderStrip() {
    const strip = $('msStrip');
    const have = strip.children.length;
    for (let index = have; index < state.items.length; index++) {
      const item = state.items[index];
      const thumb = document.createElement('button');
      thumb.type = 'button';
      thumb.className = 'ms-thumb';
      thumb.setAttribute('role', 'option');
      thumb.title = [item.title, item.username, formatDate(item.createdAt)].filter(Boolean).join(' · ');
      thumb.dataset.index = String(index);
      const number = document.createElement('span');
      number.textContent = String(index + 1);
      if (item.stillUrl) {
        const image = document.createElement('img');
        image.decoding = 'async';
        image.alt = item.username;
        image.referrerPolicy = 'no-referrer';
        image.dataset.src = item.stillUrl;
        if (item.kind !== 'audio' && item.videoUrl) thumb.dataset.video = item.videoUrl;
        thumbLoader.observe(image);
        thumb.append(image);
      } else {
        // A song without a cover it may show.
        thumb.classList.add('ms-thumb-missing');
        if (item.kind === 'audio') thumb.append(Object.assign(document.createElement('b'), { className: 'ms-thumb-note', textContent: '♪' }));
      }
      thumb.append(number);
      thumb.addEventListener('click', () => show(index));
      strip.append(thumb);
    }
    for (const thumb of strip.children) {
      const selected = Number(thumb.dataset.index) === state.index;
      thumb.classList.toggle('viewed', !!state.items[Number(thumb.dataset.index)]?.viewed);
      thumb.setAttribute('aria-selected', String(selected));
      if (selected) thumb.scrollIntoView({ block: 'nearest', inline: 'center', behavior: 'smooth' });
    }
  }

  function renderMeta() {
    const item = state.items[state.index];
    const more = state.exhausted ? '' : '+';
    $('msCounter').textContent = item ? `${state.index + 1} / ${state.items.length}${more}` : '';
    $('msPrev').disabled = state.index <= 0;
    $('msNext').disabled = state.exhausted && state.index >= state.items.length - 1;
    if (!item) return;
    $('msCreator').textContent = item.username;
    $('msCreator').href = item.profileUrl;
    $('msCivitai').href = item.civitaiUrl;
    $('msDetail').textContent = [item.title, formatDate(item.createdAt), item.source, item.baseModel !== 'Unknown' ? item.baseModel : '']
      .filter(Boolean).join(' · ');
    renderReactions();
  }

  // "Have I reacted?" is asked for the item on screen and the next one, once the reader
  // has stayed on it a moment, one request at a time. Civitai refuses reading many images
  // at once, and holding → would otherwise ask for every item flicked past.
  const reactionLoad = { timer: 0, busy: false, pausedUntil: 0 };
  function wantReactions(delay = REACTION_DWELL_MS) {
    clearTimeout(reactionLoad.timer);
    if (!state.auth.connected) return;
    const wait = Math.max(delay, reactionLoad.pausedUntil - Date.now());
    reactionLoad.timer = setTimeout(loadReactionState, wait);
  }
  function loadReactionState() {
    if (reactionLoad.busy || !state.auth.connected) return;
    if (reactionLoad.pausedUntil > Date.now()) { wantReactions(0); return; }
    const items = [state.items[state.index], state.items[state.index + 1]]
      .filter(item => item && !state.reacted.has(String(item.id)));
    if (!items.length) return;
    const params = new URLSearchParams();
    for (const item of items) params.append('imageId', String(item.id));
    reactionLoad.busy = true;
    api(`/api/reaction-status?${params}`).then(result => {
      for (const [id, value] of Object.entries(result.images || {})) {
        // A click made before this answer arrived is newer than it; keep the click.
        if (state.baseline.has(id)) continue;
        state.baseline.set(id, new Set(value.reactions || []));
        state.reacted.set(id, new Set(value.reactions || []));
      }
      if (result.retryAfter) reactionLoad.pausedUntil = Date.now() + result.retryAfter * 1000;
      renderReactions();
    }).catch(error => {
      console.warn('Music Scout reaction state could not be read', error);
      reactionLoad.pausedUntil = Date.now() + REACTION_RETRY_MS;
    }).finally(() => {
      reactionLoad.busy = false;
      // Whatever is still unknown, including where the reader moved meanwhile.
      const current = state.items[state.index];
      if (current && !state.reacted.has(String(current.id))) wantReactions();
    });
  }

  function setMember(key, id, value) {
    if (!state.members.has(key)) state.members.set(key, new Map());
    state.members.get(key).set(String(id), !!value);
  }
  const collections = () => state.catalog?.collections || [];
  // The collections hold videos, and their membership is read for videos alone, so a
  // song has no collection buttons and nothing to check.
  const membershipKnown = item => item.kind === 'audio' || collections().every(collection =>
    state.members.get(collection.key)?.has(String(item.id)));

  function loadCollectionState(items) {
    items = items.filter(item => item.kind !== 'audio');
    if (!state.auth.connected || !items.length) return;
    const params = new URLSearchParams();
    for (const item of items) params.append('imageId', String(item.id));
    api(`/api/music/collection-status?${params}`).then(result => {
      state.canAddFocus = !!result.canAdd;
      state.canSubmit = new Set(result.canSubmit || []);
      for (const [key, images] of Object.entries(result.collections || {})) {
        for (const [id, value] of Object.entries(images)) setMember(key, id, value);
      }
      for (const [key, ids] of Object.entries(result.pending || {})) {
        if (!state.submitted.has(key)) state.submitted.set(key, new Set());
        for (const id of ids) state.submitted.get(key).add(String(id));
      }
      renderReactions();
    }).catch(error => console.warn('Music Scout collection state could not be read', error));
  }

  // Music Focus can be added to by its owner alone. Adding always posts a comment, so it
  // goes through a confirmation; removing is left to Civitai, where a reason is given.
  // A collection open to submissions takes a video from anyone, for its curator to review.
  function collectionButton(collection, item) {
    const name = collection.name;
    const id = String(item.id);
    const known = state.members.get(collection.key)?.has(id);
    const inside = state.members.get(collection.key)?.get(id) === true;
    const addable = collection.key === state.catalog.musicFocus.key && state.canAddFocus;
    const submittable = state.canSubmit.has(collection.key);
    const pending = !inside && !!state.submitted.get(collection.key)?.has(id);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'ms-collection';
    button.dataset.collection = collection.key;
    button.classList.toggle('selected', inside);
    button.classList.toggle('pending', pending);
    button.textContent = collection.icon;
    button.setAttribute('aria-label', inside ? `In ${name}` : pending ? `Submitted to ${name}` : `Not in ${name}`);
    const readOnly = !state.auth.connected ? `Sign in to see what is in ${name}`
      : !known ? `Checking ${name}…`
      : pending && !addable ? `Submitted to ${name}, waiting for ${collection.curator || 'the curator'}’s review`
      : submittable ? (inside ? `In ${name}` : '')
      : !addable ? (inside ? `In ${name}` : `Not in ${name}`) : '';
    if (readOnly) {
      button.classList.add('read-only');
      button.setAttribute('aria-disabled', 'true');
      button.title = readOnly;
      return button;
    }
    if (submittable && !addable) {
      button.title = `Submit to ${name}…`;
      button.disabled = state.focusing.has(id);
      button.addEventListener('click', () => openSubmit(collection, item));
      return button;
    }
    button.title = inside ? `In ${name}. Removing is done on Civitai.` : `Add to ${name}…`;
    button.disabled = state.focusing.has(id);
    button.addEventListener('click', () => (inside ? openRemove(item) : openAdd(item)));
    return button;
  }

  const addDialog = $('msFocusDialog');
  const removeDialog = $('msRemoveDialog');
  const submitDialog = $('msSubmitDialog');
  bindDialog(submitDialog, { labelledBy: 'msSubmitTitle', closeButtons: [$('msSubmitClose'), $('msSubmitCancel')] });
  bindDialog(addDialog, { labelledBy: 'msFocusTitle', closeButtons: [$('msFocusClose'), $('msFocusCancel')] });
  bindDialog(removeDialog, { labelledBy: 'msRemoveTitle', closeButtons: [$('msRemoveClose'), $('msRemoveCancel')] });
  let addTarget = null;
  // A dialog pauses the video. Closing it resumes only if nothing on Civitai was opened
  // meanwhile, since that page could be playing the same audio in another tab.
  let resumeAfterDialog = false;
  function pauseForDialog() {
    resumeAfterDialog = !current.paused;
    current.pause();
  }
  for (const dialog of [addDialog, removeDialog, submitDialog]) {
    dialog.addEventListener('close', () => {
      if (resumeAfterDialog && state.active) play(current);
      resumeAfterDialog = false;
    });
  }
  $('msRemoveOpen').addEventListener('click', () => { resumeAfterDialog = false; });
  $('msCollectalytics').addEventListener('click', event => {
    event.preventDefault();
    const item = state.items[state.index];
    if (!item) return;
    window.CivitaiCollectalytics?.openCreator(state.catalog.musicFocus.collectionId, item.username);
    $('tabCollectalytics').click();
  });

  for (const id of ['msCreator', 'msCivitai']) $(id).addEventListener('click', () => current.pause());

  function showReviewNotice() {
    addTarget = null;
    $('msFocusError').classList.add('hidden');
    $('msFocusTitle').textContent = 'Waiting for review';
    $('msFocusSummary').textContent = 'This video is already in the Music Focus review queue. Review it in Collectalytics instead of adding it from Scout.';
    for (const element of addDialog.querySelectorAll('.ms-focus-comment, .ms-focus-note, #msFocusConfirm, #msFocusOpen')) {
      element.classList.add('hidden');
    }
    $('msFocusReview').classList.remove('hidden');
    $('msFocusReview').focus();
  }

  $('msFocusReview').addEventListener('click', () => {
    resumeAfterDialog = false;
    addDialog.close();
    window.CivitaiCollectalytics.openReview(state.catalog.musicFocus.collectionId);
    $('tabCollectalytics').click();
  });

  async function openAdd(item) {
    const target = { item };
    addTarget = target;
    $('msFocusReview').classList.add('hidden');
    $('msFocusTitle').textContent = 'Add to Music Focus?';
    $('msFocusSummary').textContent = 'Checking the Music Focus review queue…';
    $('msFocusError').classList.add('hidden');
    $('msFocusConfirm').disabled = true;
    const actions = addDialog.querySelectorAll('.ms-focus-comment, .ms-focus-note, #msFocusConfirm, #msFocusOpen');
    for (const element of actions) element.classList.add('hidden');
    pauseForDialog();
    addDialog.showModal();
    try {
      const result = await api('/api/music/focus/check', { method: 'POST', body: JSON.stringify({ imageId: item.id }) });
      if (target !== addTarget || !addDialog.open) return;
      if (result.pendingReview) return showReviewNotice();
    } catch (error) {
      if (target === addTarget) $('msFocusSummary').textContent = error.message;
      return;
    }
    $('msFocusSummary').textContent = `Either post the default comment on ${item.username}’s video and add it to ${state.catalog.musicFocus.name}, or open it on Civitai to do both yourself.`;
    $('msFocusComment').innerHTML = state.catalog.musicFocus.commentHtml || '';
    $('msFocusOpen').href = item.civitaiUrl;
    $('msFocusConfirm').disabled = false;
    $('msFocusCopy').textContent = 'Copy comment';
    for (const element of actions) element.classList.remove('hidden');
    $('msFocusConfirm').focus();
  }

  let submitTarget = null;
  function openSubmit(collection, item) {
    submitTarget = { collection, item };
    $('msSubmitEyebrow').textContent = collection.name.toUpperCase();
    $('msSubmitTitle').textContent = `Submit to ${collection.name}?`;
    $('msSubmitSummary').textContent = `Sends ${item.username}’s video to ${collection.name} for ${collection.curator || 'its curator'} to review. It is listed there once accepted.`;
    $('msSubmitOpen').href = item.civitaiUrl;
    $('msSubmitError').classList.add('hidden');
    $('msSubmitConfirm').disabled = false;
    pauseForDialog();
    submitDialog.showModal();
    $('msSubmitConfirm').focus();
  }

  $('msSubmitOpen').addEventListener('click', () => {
    resumeAfterDialog = false;
    submitDialog.close();
  });

  $('msSubmitConfirm').addEventListener('click', async () => {
    if (!submitTarget) return;
    const { collection, item } = submitTarget;
    const id = String(item.id);
    state.focusing.add(id);
    $('msSubmitConfirm').disabled = true;
    renderReactions();
    try {
      const result = await api('/api/music/submit', { method: 'POST',
        body: JSON.stringify({ imageId: item.id, collection: collection.key }) });
      if (result.inCollection) setMember(collection.key, id, true);
      else {
        if (!state.submitted.has(collection.key)) state.submitted.set(collection.key, new Set());
        state.submitted.get(collection.key).add(id);
      }
      submitDialog.close();
      message(result.alreadyIn ? `That video is already in ${collection.name}; nothing was submitted.`
        : result.alreadySubmitted ? `You already submitted that video to ${collection.name}; it is waiting for review.` : '');
    } catch (error) {
      $('msSubmitError').textContent = error.message;
      $('msSubmitError').classList.remove('hidden');
      $('msSubmitConfirm').disabled = false;
    } finally {
      state.focusing.delete(id);
      renderReactions();
    }
  });

  function openRemove(item) {
    $('msRemoveOpen').href = item.civitaiUrl;
    pauseForDialog();
    removeDialog.showModal();
  }

  // Copies the comment as formatted HTML as well as text, so pasting into Civitai's
  // comment editor keeps the link and the bold. The async clipboard needs a secure
  // context; a LAN address is not one, so that falls back to copying a selection.
  $('msFocusCopy').addEventListener('click', async () => {
    const preview = $('msFocusComment');
    const button = $('msFocusCopy');
    let copied = false;
    try {
      if (!window.ClipboardItem || !navigator.clipboard?.write) throw new Error('unavailable');
      await navigator.clipboard.write([new ClipboardItem({
        'text/html': new Blob([preview.innerHTML], { type: 'text/html' }),
        'text/plain': new Blob([preview.innerText], { type: 'text/plain' }),
      })]);
      copied = true;
    } catch (_) {
      const selection = getSelection();
      const range = document.createRange();
      range.selectNodeContents(preview);
      selection.removeAllRanges();
      selection.addRange(range);
      copied = document.execCommand('copy');
      selection.removeAllRanges();
    }
    button.textContent = copied ? 'Copied ✓' : 'Copy failed';
    setTimeout(() => { button.textContent = 'Copy comment'; }, 2000);
  });

  $('msFocusOpen').addEventListener('click', () => {
    // Civitai takes over from here, in another tab: stay paused and step aside.
    resumeAfterDialog = false;
    addDialog.close();
  });

  $('msFocusConfirm').addEventListener('click', async () => {
    const target = addTarget;
    const item = target?.item;
    if (!item) return;
    const id = String(item.id);
    state.focusing.add(id);
    $('msFocusConfirm').disabled = true;
    renderReactions();
    try {
      const result = await api('/api/music/focus', { method: 'POST', body: JSON.stringify({ imageId: item.id }) });
      if (result.pendingReview) {
        if (target === addTarget && addDialog.open) showReviewNotice();
        return;
      }
      setMember(state.catalog.musicFocus.key, id, result.inCollection);
      if (target !== addTarget) return;
      addDialog.close();
      message(result.alreadyIn ? 'That video was already in Music Focus; no comment was posted.'
        : result.inCollection ? '' : 'The comment was posted, but Civitai does not list the video in Music Focus yet.');
    } catch (error) {
      if (target !== addTarget) return;
      $('msFocusError').textContent = error.message;
      $('msFocusError').classList.remove('hidden');
      // A failure after the comment was posted must not invite a second comment.
      $('msFocusConfirm').disabled = /comment was posted/i.test(error.message);
    } finally {
      state.focusing.delete(id);
      renderReactions();
    }
  });

  function renderReactions() {
    const host = $('msReactions');
    const item = state.items[state.index];
    if (!item) { host.replaceChildren(); return; }
    const stats = item.stats || {};
    const mine = state.reacted.get(String(item.id));
    const base = state.baseline.get(String(item.id));
    // Civitai's own counts trail a reaction by a while, so the reader's change is applied
    // here instead of trusting a count read back moments after it.
    const count = (name, key) => Math.max(0, Number(stats[key] || 0) +
      (mine?.has(name) ? 1 : 0) - (base?.has(name) ? 1 : 0));
    const reason = !state.auth.connected ? 'Sign in to see and add your reactions'
      : !state.auth.socialWrite ? 'Civitai did not grant reaction access'
      : !mine && reactionLoad.pausedUntil > Date.now()
        ? `Civitai asked to slow down; your reactions load again around ${new Date(reactionLoad.pausedUntil).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`
      : !mine ? 'Checking your reactions…' : '';
    const buttons = REACTIONS.map(([name, icon, key]) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.reaction = name;
      const selected = !!mine?.has(name);
      button.classList.toggle('selected', selected);
      button.setAttribute('aria-pressed', String(selected));
      button.disabled = !!reason;
      button.title = reason || (selected ? `Remove your ${name}` : name);
      const number = document.createElement('b');
      number.textContent = formatCount(count(name, key));
      button.append(`${icon} `, number);
      button.addEventListener('click', () => toggleReaction(item, name, !selected));
      return button;
    });
    const total = document.createElement('span');
    total.className = 'total-reactions';
    total.title = mine ? 'Total reactions' : state.auth.connected ? 'Checking your reactions…' : 'Total reactions';
    total.textContent = `Total ${formatCount(REACTIONS.reduce((sum, [name, , key]) => sum + count(name, key), 0))}`;
    const held = item.kind === 'audio' ? [] : collections().map(collection => collectionButton(collection, item));
    host.replaceChildren(...buttons, total, ...held);
  }

  // A click shows at once. Requests for one video go one after another, in click order,
  // and each answer settles only its own reaction: an answer read while another click was
  // still in flight would otherwise undo that click.
  function toggleReaction(item, name, active) {
    const id = String(item.id);
    const mine = state.reacted.get(id);
    if (!mine) return;
    if (active) mine.add(name); else mine.delete(name);
    renderReactions();
    const previous = state.reactionQueue.get(id) || Promise.resolve();
    const next = previous.then(() => api('/api/reaction', { method: 'POST',
      body: JSON.stringify({ imageId: item.id, reaction: name, active }) }))
      .then(result => {
        const settled = state.reacted.get(id);
        if ((result.reactions || []).includes(name)) settled.add(name); else settled.delete(name);
      })
      .catch(error => {
        const settled = state.reacted.get(id);
        if (active) settled.delete(name); else settled.add(name);
        message(error.message);
      })
      .finally(() => {
        if (state.reactionQueue.get(id) === next) state.reactionQueue.delete(id);
        renderReactions();
      });
    state.reactionQueue.set(id, next);
  }

  async function fetchMore() {
    if (state.loading || state.exhausted || !state.queue) return state.loading;
    const token = state.token;
    const params = new URLSearchParams({ queue: state.queue, offset: String(state.items.length),
      limit: String(PAGE), perCreator: String(state.perCreator) });
    // Choosing a queue starts it fresh; restoring after a reload reuses the server's copy
    // so the saved position still points at the same video.
    if (!state.items.length && state.refresh) params.set('refresh', '1');
    state.loading = api(`/api/music/queue?${params}`).then(page => {
      if (token !== state.token) return;
      // The server answers by offset, so an answer is appended only where it starts.
      // A hub answers "still reading creators" until its first build is done.
      state.building = page.building ? page : null;
      if (page.building || page.offset !== state.items.length) return;
      state.items.push(...page.items);
      state.exhausted = !!page.exhausted && state.items.length >= page.total;
      loadCollectionState(page.items);
      wantReactions();
    }).finally(() => { if (token === state.token) state.loading = null; });
    return state.loading;
  }

  // Keep the queue a few videos ahead. A short answer that is not the end only means the
  // server stopped paging for this request, so ask again while still behind.
  async function topUp() {
    let guard = 0;
    while (state.queue && !state.exhausted && state.items.length - state.index <= PREFETCH_AHEAD && guard++ < 5) {
      const before = state.items.length;
      await fetchMore();
      if (state.items.length === before && guard > 1) break;
    }
    renderStrip(); renderMeta();
  }

  let viewedTimer = 0;
  function markViewedSoon(item) {
    clearTimeout(viewedTimer);
    if (!item || item.viewed || !state.active) return;
    viewedTimer = setTimeout(() => {
      if (!state.active || state.items[state.index] !== item) return;
      item.viewed = true;
      renderStrip();
      api('/api/music/viewed', { method: 'POST', body: JSON.stringify({ imageId: item.id }) })
        .catch(error => console.warn('Music Scout could not record a viewed video', error));
    }, VIEWED_AFTER_MS);
  }

  function show(index) {
    if (!state.items.length) return;
    index = Math.max(0, Math.min(state.items.length - 1, index));
    state.index = index;
    remember();
    showVideoError('');
    const item = state.items[index];
    if (resumePosition?.id !== String(item.id)) resumePosition = null;
    const next = state.items[index + 1];
    if (state.active) {
      // The spare element already buffering this item becomes the player.
      if (spare.dataset.itemId === String(item.id)) [current, spare] = [spare, current];
      load(current, item, 'auto');
      current.hidden = false; spare.hidden = true;
      spare.pause();
      play(current);
      watchLoad(current, item);
      if (next) load(spare, next, 'auto'); else release(spare);
      markViewedSoon(item);
    }
    renderStrip(); renderMeta();
    wantReactions();
    topUp().catch(error => message(error.message));
  }

  function step(delta) {
    const target = state.index + delta;
    if (target < 0) return;
    if (target < state.items.length) { show(target); return; }
    if (state.exhausted) { message('That is the end of this queue.'); return; }
    message('Loading more videos…');
    fetchMore().then(() => {
      message('');
      if (target < state.items.length) show(target);
      else if (state.exhausted) message('That is the end of this queue.');
    }).catch(error => message(error.message));
  }

  // Opening a queue starts at the first video not viewed yet; restoring after a reload
  // passes the saved position instead.
  async function selectQueue(id, { force = false, index = null, refresh = true } = {}) {
    if (id === state.queue && !force && state.items.length) return;
    state.token++;
    state.refresh = refresh;
    state.queue = id; state.items = []; state.index = 0; state.exhausted = false; state.loading = null;
    for (const button of $('msQueues').querySelectorAll('.ms-queue')) {
      button.setAttribute('aria-checked', String(button.dataset.queue === id));
    }
    // Once a queue is chosen the picker shrinks to one row of buttons.
    $('musicScout').classList.add('ms-selected');
    release(current); release(spare);
    thumbLoader.disconnect();
    frameLoader.disconnect();
    waitingFrames.clear();
    for (const stop of activeFrames.values()) stop();
    $('msStrip').replaceChildren();
    $('msPlayer').classList.add('hidden');
    remember();
    message('Finding videos…');
    const token = state.token;
    try {
      await fetchMore();
      while (state.building && token === state.token) {
        message(`Reading ${state.building.name} creators… ${state.building.done}/${state.building.total}`);
        await new Promise(resolve => setTimeout(resolve, 500));
        if (token === state.token) await fetchMore();
      }
      if (token !== state.token) return;
      // Either reach the saved position, or the first video not viewed yet.
      const reached = () => index !== null ? state.items.length > index
        : state.items.some(item => !item.viewed);
      let pages = 1;
      while (!reached() && !state.exhausted && state.items.length && pages < SKIP_VIEWED_PAGES) {
        const before = state.items.length;
        await fetchMore();
        pages++;
        if (token !== state.token || state.items.length === before) break;
      }
      if (token !== state.token) return;
      if (!state.items.length) {
        message(state.exhausted ? 'No videos are in this queue at the content levels you have selected.'
          : 'No videos were found yet. Select the queue again to keep looking.');
        return;
      }
      let start = index ?? state.items.findIndex(item => !item.viewed);
      if (start >= 0) message('');
      else {
        // Everything loaded so far was viewed: carry on from the end of it.
        start = state.items.length - 1;
        message(state.exhausted ? 'You have viewed every video in this queue.'
          : `The first ${state.items.length} videos were all viewed; carrying on from there.`);
      }
      $('msPlayer').classList.remove('hidden');
      fit();
      show(Math.min(start, state.items.length - 1));
    } catch (error) {
      if (token === state.token) message(error.message);
    }
  }

  // On desktop the page fits the window: the stage takes whatever height is left below
  // the app's own header, tabs and the queue bar, so nothing scrolls.
  function fit() {
    const section = $('musicScout');
    if (section.classList.contains('hidden')) return;
    const top = section.getBoundingClientRect().top + window.scrollY;
    section.style.setProperty('--ms-top', `${Math.round(top)}px`);
  }
  window.addEventListener('resize', fit);
  // The header grows when, say, an update notice appears, which moves the section down.
  const reflow = new ResizeObserver(() => fit());
  for (const selector of ['body > header', '.view-tabs']) {
    const element = document.querySelector(selector);
    if (element) reflow.observe(element);
  }

  async function ensureCatalog() {
    api('/api/auth-status').then(auth => {
      state.auth = { connected: !!auth.connected, socialWrite: !!auth.socialWrite };
      wantReactions(0);
      const unchecked = state.items.filter(item => !membershipKnown(item));
      for (let start = 0; start < unchecked.length; start += PAGE) loadCollectionState(unchecked.slice(start, start + PAGE));
      renderReactions();
    }).catch(() => {});
    if (state.catalog) return;
    state.catalog = await api('/api/music/queues');
    state.perCreator = Number(saved.perCreator) || state.catalog.perCreatorDefault;
    renderQueues();
    if (saved.queue && state.catalog.queues.some(queue => queue.id === saved.queue)) {
      const recent = Date.now() - (Number(saved.savedAt) || 0) < RESTORE_FRESH_MS;
      selectQueue(saved.queue, recent ? { index: Number(saved.index) || 0, refresh: false } : {});
    }
  }

  function setActive(value) {
    state.active = !!value;
    if (!state.active) {
      // Leaving the tab silences it and drops both downloads; coming back resumes the
      // video the reader was on.
      for (const [thumb, stop] of activeFrames) {
        stop();
        waitingFrames.add(thumb);
      }
      clearTimeout(viewedTimer);
      clearTimeout(loadTimer);
      if (current.dataset.itemId && current.currentTime > 0) {
        resumePosition = { id: current.dataset.itemId, time: current.currentTime };
      }
      release(current); release(spare);
      return;
    }
    fit();
    loadFrames();
    ensureCatalog().then(() => {
      if (state.active && state.items.length && !current.getAttribute('src')) show(state.index);
    }).catch(error => message(error.message));
  }

  $('msPrev').addEventListener('click', () => step(-1));
  $('msNext').addEventListener('click', () => step(1));
  $('msSound').addEventListener('click', () => {
    state.muted = false;
    play(current);
  });

  document.addEventListener('keydown', event => {
    if (!state.active || !state.items.length || event.defaultPrevented) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const target = event.target;
    if (target instanceof HTMLElement && (target.isContentEditable ||
        ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))) return;
    if (document.querySelector('dialog[open]')) return;
    if (event.key === 'ArrowRight') step(1);
    else if (event.key === 'ArrowLeft') step(-1);
    // The top of the queue, whatever has been viewed; opening a queue skips viewed ones.
    else if (event.key === 'Home') show(0);
    else if (event.key === ' ' || event.key === 'k') {
      // The focused native control would toggle playback a second time.
      if (target === current) return;
      if (current.paused) play(current); else current.pause();
    } else if (event.key === 'm' || event.key === 'M') {
      current.muted = !current.muted;
      $('msSound').classList.add('hidden');
      delete current.dataset.forcedMute;
      state.muted = current.muted;
      localStorage.setItem(AUDIO_KEY, JSON.stringify({ muted: state.muted, volume: state.volume }));
    } else return;
    event.preventDefault();
  });

  // The page controller can restore this tab before the module mounts.
  if (!$('musicScout').classList.contains('hidden')) setActive(true);
  return { setActive };
}
