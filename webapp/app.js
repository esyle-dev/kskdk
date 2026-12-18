// MP3ier · Mini App client
'use strict';

const $ = (id) => document.getElementById(id);
const qs = (sel, root = document) => root.querySelector(sel);
const qsa = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const REDUCED = (() => {
  try { return matchMedia('(prefers-reduced-motion: reduce)').matches; } catch { return false; }
})();

const LS = {
  get(key, fallback) {
    try { const v = localStorage.getItem('mp3ier_' + key); return v === null ? fallback : v; } catch { return fallback; }
  },
  set(key, value) { try { localStorage.setItem('mp3ier_' + key, String(value)); } catch {} },
  del(key) { try { localStorage.removeItem('mp3ier_' + key); } catch {} },
};

const esc = (value) => String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));
const escAttr = esc;

const VIEWS = ['home', 'search', 'library', 'profile'];

const MOODS = [
  { t: 'Энергия', s: 'Бодрый бит', c: '#8a6a45', icon: 'i-bolt', q: 'dance' },
  { t: 'Спокойствие', s: 'Тихий вечер', c: '#5f6b7a', icon: 'i-moon', q: 'chill' },
  { t: 'Вечеринка', s: 'Громче!', c: '#6e5a78', icon: 'i-party', q: 'party' },
  { t: 'В дорогу', s: 'Долгая поездка', c: '#56705f', icon: 'i-car', q: 'road trip' },
  { t: 'Романтика', s: 'Для двоих', c: '#7c6a5e', icon: 'i-heart-fill', q: 'love songs' },
  { t: 'Хиты', s: 'Популярное', c: '#5c6470', icon: 'i-fire', q: 'hits' },
];

const SUGGESTIONS = ['Хиты', 'Chill', 'Phonk', 'Рэп', 'Инди', 'Рок'];

const THEME_COLORS = { light: '#f4f5f7', dark: '#0f1115' };

const settings = {
  theme: LS.get('theme', 'light') === 'dark' ? 'dark' : 'light',
  anim: LS.get('anim', '1') !== '0',
  progress: LS.get('progress', '1') !== '0',
  autonext: LS.get('autonext', '1') !== '0',
  shuffle: LS.get('shuffle', '0') === '1',
  repeat: false,
};

const state = {
  me: null,
  view: 'home',
  tracks: new Map(),
  queue: [],
  queueName: '',
  index: -1,
  current: null,
  lists: { homeTrending: [], homeRecent: [], search: [], wave: [], likes: [], recent: [], playlist: [] },
  settings,
  recentSearches: (() => {
    try { const v = JSON.parse(LS.get('recent', '[]')); return Array.isArray(v) ? v : []; } catch { return []; }
  })(),
  leaderboard: [],
  lbTs: 0,
  lbLoading: false,
  searchController: null,
  searchTimer: 0,
  searchMeta: null,
  searchMisspell: '',
  searchLimit: 60,
  sheetTrack: null,
  libTab: 'likes',
  libPlaylist: null,
  settingsTab: 0,
  config: {},
  trendingLoading: false,
  pollTimer: 0,
  pollDeadline: 0,
  playerOpen: false,
  settingsOpen: false,
  sheetOpen: false,
  duration: 0,
  listenedSince: 0,
  progressRaf: 0,
};

const audio = new Audio();
audio.preload = 'auto';

function loadRepeatMode() {
  const stored = LS.get('repeat-mode', '');
  if (stored === 'off' || stored === 'all' || stored === 'one') return stored;
  if (LS.get('repeat-one', '0') === '1') return 'one';
  if (LS.get('repeat', '0') === '1') return 'all';
  return 'off';
}

let repeatMode = loadRepeatMode();
audio.loop = repeatMode === 'one';
settings.repeat = repeatMode !== 'off';

function saveRepeatMode() {
  LS.set('repeat-mode', repeatMode);
  LS.set('repeat', repeatMode !== 'off' ? '1' : '0');
  LS.set('repeat-one', repeatMode === 'one' ? '1' : '0');
  state.settings.repeat = repeatMode !== 'off';
  audio.loop = repeatMode === 'one';
}

function cycleRepeatMode() {
  repeatMode = repeatMode === 'off' ? 'all' : repeatMode === 'all' ? 'one' : 'off';
  saveRepeatMode();
  haptic();
  syncSettingsUI();
  toast(repeatMode === 'off'
    ? 'Повтор выключен'
    : repeatMode === 'all' ? 'Повтор очереди включён' : 'Повтор текущего трека включён');
}

const lottieInstances = new Map();
const lottieData = new Map();
let lottieRuntime = null;

function haptic(style = 'light') {
  try { window.Telegram?.WebApp?.HapticFeedback?.impactOccurred(style); } catch {}
}

let toastTimer = 0;
function toast(message) {
  const el = $('toast');
  if (!el) return;
  el.textContent = message;
  el.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('on'), 2400);
}

function fmtTime(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  const m = Math.floor(s / 60);
  return m + ':' + String(s % 60).padStart(2, '0');
}

function fmtLong(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h) return h + ' ч ' + m + ' мин';
  if (m) return m + ' мин';
  return s + ' сек';
}

function fmtStat(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s >= 3600) {
    const h = s / 3600;
    return (h >= 10 ? Math.round(h) : h.toFixed(1).replace('.0', '')) + 'ч';
  }
  if (s >= 60) return Math.round(s / 60) + 'м';
  return s ? s + 'с' : '0';
}

function initials(name) {
  const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return '?';
  return parts.slice(0, 2).map((p) => p[0]).join('').toUpperCase();
}

function trackSeconds(track) {
  if (!track) return 0;
  if (Number(track.duration_ms) > 0) return Number(track.duration_ms) / 1000;
  if (typeof track.dur === 'number' && track.dur > 0) return track.dur > 1000 ? track.dur / 1000 : track.dur;
  if (typeof track.duration === 'number' && track.duration > 0) return track.duration > 1000 ? track.duration / 1000 : track.duration;
  if (typeof track.duration === 'string' && track.duration.includes(':')) {
    const parts = track.duration.split(':').map(Number);
    if (parts.every((n) => Number.isFinite(n))) return parts.reduce((a, b) => a * 60 + b, 0);
  }
  return 0;
}

function trackDuration(track) {
  const s = trackSeconds(track);
  return s ? fmtTime(s) : '';
}

function coverMarkup(track) {
  const url = track?.cover || '';
  const image = url ? '<img src="' + escAttr(url) + '" alt="" loading="lazy" decoding="async">' : '';
  return '<span class="cover' + (url ? ' has-img' : '') + '">' + image + '<svg class="ic" aria-hidden="true"><use href="#i-music"/></svg></span>';
}

function setIcon(el, href) {
  const use = el?.querySelector('use');
  if (use) use.setAttribute('href', href);
}

class ApiError extends Error {
  constructor(message, status = 0, data = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

async function api(path, { method = 'GET', body, signal, timeoutMs = 0 } = {}) {
  const controller = !signal && timeoutMs > 0 ? new AbortController() : null;
  const requestSignal = signal || controller?.signal;
  const timeoutId = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : 0;
  const init = { method, credentials: 'include', signal: requestSignal };
  if (body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' };
    init.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (err && err.name === 'AbortError') throw new ApiError(timeoutMs ? 'Операция занимает больше времени. Попробуй ещё раз.' : 'Запрос отменён', 408);
    throw new ApiError('Нет соединения', 0);
  } finally {
    if (timeoutId) window.clearTimeout(timeoutId);
  }
  const type = res.headers.get('content-type') || '';
  let data = null;
  try { data = type.includes('json') ? await res.json() : await res.text(); } catch { data = null; }
  if (res.status === 401) throw new ApiError((data && data.error) || 'Требуется вход', 401, data);
  if (!res.ok) throw new ApiError((data && data.error) || 'Ошибка запроса', res.status, data);
  return data;
}

function registerTrack(track) {
  if (track && track.id != null) state.tracks.set(String(track.id), track);
  return track;
}

function registerList(list) {
  (list || []).forEach(registerTrack);
  return list || [];
}

function trackById(id) {
  return state.tracks.get(String(id));
}

function isLiked(track) {
  if (!track || !state.me) return false;
  return (state.me.likes || []).some((x) => String(x.id) === String(track.id));
}

function applyAvatar(el, url, name) {
  if (!el) return;
  const span = el.querySelector('span');
  if (span) span.textContent = initials(name);
  if (url) {
    el.style.backgroundImage = 'url("' + url + '")';
    el.classList.add('has-img');
  } else {
    el.style.backgroundImage = '';
    el.classList.remove('has-img');
  }
}

function updateAvatars() {
  const me = state.me;
  if (!me) return;
  applyAvatar($('homeAvatar'), me.avatar, me.name);
  applyAvatar($('tabAvatar'), me.avatar, me.name);
  applyAvatar($('profileAvatar'), me.avatar, me.name);
  applyAvatar($('setAvatar'), me.avatar, me.name);
}

async function getLottie() {
  if (!lottieRuntime) {
    lottieRuntime = import('./assets/lottie_light-CdtajSv0.js')
      .then((mod) => mod.l || mod.default)
      .catch((err) => { lottieRuntime = null; throw err; });
  }
  return lottieRuntime;
}

function fetchAnimation(url) {
  if (!lottieData.has(url)) {
    const request = fetch(url).then((res) => {
      if (!res.ok) throw new Error('animation ' + res.status);
      return res.json();
    }).catch((error) => {
      // Не кешируем отказавшийся запрос: иначе все последующие retries
      // получают тот же rejected Promise и иконка навсегда остаётся пустой.
      lottieData.delete(url);
      throw error;
    });
    lottieData.set(url, request);
  }
  return lottieData.get(url);
}

const LOTTIE_SHAPE_SELECTOR = 'svg path, svg rect, svg circle, svg ellipse, svg polygon, svg polyline, svg line';

// Lottie JSON stores hard-coded RGB colors. Recolor the rendered SVG to
// currentColor so icons always follow the active tab/theme/settings color.
function recolorLottieSvg(container) {
  if (!container) return;
  container.querySelectorAll(LOTTIE_SHAPE_SELECTOR).forEach((node) => {
    const fill = node.getAttribute('fill');
    if (fill && fill !== 'none' && fill !== 'transparent' && fill !== 'currentColor') {
      node.setAttribute('fill', 'currentColor');
    }
    const stroke = node.getAttribute('stroke');
    if (stroke && stroke !== 'none' && stroke !== 'transparent' && stroke !== 'currentColor') {
      node.setAttribute('stroke', 'currentColor');
    }
    if (node.style) {
      if (node.style.fill && node.style.fill !== 'none' && node.style.fill !== 'transparent' && node.style.fill !== 'currentColor') {
        node.style.fill = 'currentColor';
      }
      if (node.style.stroke && node.style.stroke !== 'none' && node.style.stroke !== 'transparent' && node.style.stroke !== 'currentColor') {
        node.style.stroke = 'currentColor';
      }
    }
  });
}

function restAnimation(animation) {
  if (!animation) return;
  try {
    const total = Number(animation.totalFrames) || 0;
    animation.goToAndStop(total > 1 ? total - 1 : 0, true);
  } catch {
    try { animation.goToAndStop(0, true); } catch {}
  }
}

async function mountLottie(el, url) {
  if (!el || lottieInstances.has(el) || el.dataset.lottieBusy) return;
  el.dataset.lottieBusy = '1';
  try {
    const [lottie, data] = await Promise.all([getLottie(), fetchAnimation(url)]);
    if (!document.contains(el)) return;
    const animation = lottie.loadAnimation({
      container: el,
      renderer: 'svg',
      loop: true,
      autoplay: state.settings.anim && !REDUCED,
      animationData: data,
      rendererSettings: { preserveAspectRatio: 'xMidYMid meet', progressiveLoad: true },
    });
    lottieInstances.set(el, animation);
    el.dataset.mounted = '1';
    pauseScreenLottie();
  } catch {
    /* fallback stays visible */
  } finally {
    delete el.dataset.lottieBusy;
  }
}

const DUCK_NAMES = new Set(['fair', 'send', 'vote', 'moderation']);

async function mountDuckCycle(el) {
  if (!el || !document.contains(el) || el.dataset.duckBusy || el.dataset.mounted) return;
  el.dataset.duckBusy = '1';
  const requested = String(el.dataset.duck || 'fair').toLowerCase();
  const name = DUCK_NAMES.has(requested) ? requested : 'fair';
  try {
    const [lottie, data] = await Promise.all([getLottie(), fetchAnimation('ducks/' + name + '.json')]);
    if (!document.contains(el)) return;
    const animation = lottie.loadAnimation({
      container: el, renderer: 'svg', loop: true, autoplay: false,
      animationData: data,
      rendererSettings: { preserveAspectRatio: 'xMidYMid meet', progressiveLoad: true },
    });
    lottieInstances.set(el, animation);
    el.dataset.mounted = '1';
    const totalFrames = Math.max(1, Math.floor(Number(animation.totalFrames) || 1));
    // Each duck starts at its own point in the cycle so multiple empty states
    // never move in lockstep.
    const startFrame = Math.floor(Math.random() * totalFrames);
    const screen = el.closest('.screen'), sheet = el.closest('.sheet'), player = el.closest('.player');
    const visible = (!screen || screen.classList.contains('on'))
      && (!sheet || sheet.classList.contains('on'))
      && (!player || player.classList.contains('on')) && !el.closest('[hidden]');
    if (state.settings.anim && !REDUCED && visible) {
      try { animation.goToAndPlay(startFrame, true); } catch { animation.play(); }
    } else {
      try { animation.goToAndStop(startFrame, true); } catch {}
    }
  } catch {
    /* Keep the empty-state layout usable if an animation fails. */
  } finally { delete el.dataset.duckBusy; }
}

function mountDucks(root = document) {
  const nodes = [];
  if (root?.nodeType === 1 && root.matches?.('[data-duck]')) nodes.push(root);
  if (root?.querySelectorAll) nodes.push(...root.querySelectorAll('[data-duck]'));
  nodes.forEach((el) => { if (!el.dataset.mounted && !el.dataset.duckBusy) mountDuckCycle(el); });
}

async function playIconAnimation(el, replay = false) {
  if (!el) return;
  const isSettingsIcon = el.classList.contains('settings-icon');
  const canAnimate = state.settings.anim && !REDUCED;
  const shouldReplay = replay && !isSettingsIcon && canAnimate;
  if (el.dataset.iconBusy === '1') return;
  if (!shouldReplay && el.dataset.iconPlayed === '1') return;
  el.dataset.iconBusy = '1';
  try {
    let animation = lottieInstances.get(el);
    if (!animation) {
      const [lottie, data] = await Promise.all([getLottie(), fetchAnimation(el.dataset.iconLottie)]);
      if (!document.contains(el)) return;
      animation = lottie.loadAnimation({
        container: el, renderer: 'svg', loop: false, autoplay: false,
        animationData: data,
        rendererSettings: { preserveAspectRatio: 'xMidYMid meet', progressiveLoad: true },
      });
      lottieInstances.set(el, animation);
      el.dataset.mounted = '1';
      animation.addEventListener('DOMLoaded', () => {
        recolorLottieSvg(el);
        if (el.dataset.iconPlaying !== '1') restAnimation(animation);
      });
      animation.addEventListener('complete', () => {
        delete el.dataset.iconPlaying;
        recolorLottieSvg(el);
        restAnimation(animation);
      });
    }
    recolorLottieSvg(el);
    el.dataset.iconPlayed = '1';
    delete el.dataset.iconRetries;
    if (shouldReplay) {
      el.dataset.iconPlaying = '1';
      try { animation.goToAndPlay(0, true); } catch { try { animation.play(); } catch {} }
    } else {
      restAnimation(animation);
    }
  } catch {
    const retries = Number(el.dataset.iconRetries || 0);
    if (retries < 3 && document.contains(el)) {
      el.dataset.iconRetries = String(retries + 1);
      window.setTimeout(() => {
        if (document.contains(el) && !el.dataset.iconPlayed) playIconAnimation(el, false);
      }, 700 * (retries + 1));
    }
  } finally { delete el.dataset.iconBusy; }
}

function mountIconLotties(root = document) {
  if (!root) return;
  const nodes = [];
  if (root.nodeType === 1 && root.matches?.('[data-icon-lottie]')) nodes.push(root);
  if (root.querySelectorAll) nodes.push(...root.querySelectorAll('[data-icon-lottie]'));
  nodes.forEach((el) => {
    // Не проигрываем иконки скрытой панели настроек при старте страницы.
    if (el.closest('#settings') && !state.settingsOpen) return;
    if (!el.dataset.iconPlayed && !el.dataset.iconBusy) playIconAnimation(el, false);
  });
}

const iconLottieObserver = new MutationObserver((records) => {
  records.forEach((record) => {
    record.addedNodes.forEach((node) => {
      if (node.nodeType === 1) mountIconLotties(node);
    });
  });
});
iconLottieObserver.observe(document.documentElement, { childList: true, subtree: true });

function resetTabIcon(view) {
  const button = qs('.tabbar button[data-go="' + view + '"]');
  const icon = button?.querySelector('[data-icon-lottie]');
  const animation = icon && lottieInstances.get(icon);
  if (animation) {
    delete icon.dataset.iconPlaying;
    restAnimation(animation);
    recolorLottieSvg(icon);
  }
}
function playTabIcon(view) {
  const button = qs('.tabbar button[data-go="' + view + '"]');
  const icon = button?.querySelector('[data-icon-lottie]');
  if (icon) playIconAnimation(icon, true);
}

function pauseScreenLottie() {
  lottieInstances.forEach((animation, el) => {
    if (!document.contains(el)) {
      try { animation.destroy(); } catch {}
      lottieInstances.delete(el);
      return;
    }
    const screen = el.closest('.screen');
    const sheet = el.closest('.sheet');
    const player = el.closest('.player');
    const settingsPanel = el.closest('#settings');
    const hidden = (screen && !screen.classList.contains('on'))
      || (sheet && !sheet.classList.contains('on'))
      || (player && !player.classList.contains('on'))
      || (settingsPanel && !state.settingsOpen)
      || el.closest('[hidden]')
      || !state.settings.anim;
    try {
      if (el.dataset.iconLottie) {
        if (hidden) animation.pause();
        return;
      }
      if (el.dataset.duck) {
        if (hidden) animation.pause();
        else if (!REDUCED) animation.play();
        return;
      }
      hidden ? animation.pause() : animation.play();
    } catch {}
  });
}

function destroyLottie(el) {
  const animation = lottieInstances.get(el);
  if (animation) {
    try { animation.destroy(); } catch {}
    lottieInstances.delete(el);
  }
  if (el) el.dataset.mounted = '';
}

function normalizeUser(user) {
  return {
    id: user.id,
    name: user.name || user.first_name || 'Слушатель',
    username: user.username || '',
    avatar: user.avatar || user.photo_url || '',
    seconds: Number(user.seconds || 0),
    likes: Array.isArray(user.likes) ? user.likes : [],
    playlists: Array.isArray(user.playlists) ? user.playlists : [],
    history: Array.isArray(user.history) ? user.history : [],
  };
}

function showLogin() {
  const login = $('login');
  const app = $('app');
  if (login) login.classList.remove('off');
  if (app) app.setAttribute('aria-hidden', 'true');
}

function enter(user) {
  if (!user || user.id == null) return;
  state.me = normalizeUser(user);
  state.lists.likes = registerList(state.me.likes);
  state.lists.recent = registerList(state.me.history);
  $('login')?.classList.add('off');
  $('app')?.setAttribute('aria-hidden', 'false');
  updateAvatars();
  renderAll();
  loadTrending();
  loadLeaderboard();
  mountDucks($('home'));
  updateBackButton();
}

async function authenticate() {
  const tg = window.Telegram?.WebApp;
  if (tg && tg.initData) {
    try {
      const r = await api('api/auth/webapp', { method: 'POST', body: { initData: tg.initData } });
      if (r && r.user) { enter(r.user); return; }
    } catch {}
  }
  try {
    const user = await api('api/me');
    if (user && user.id != null) { enter(user); return; }
  } catch {}
  showLogin();
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = 0;
  }
}

async function pollLogin(code, expires) {
  stopPolling();
  state.pollDeadline = Date.now() + Math.max(30, Number(expires) || 300) * 1000;
  state.pollTimer = setInterval(async () => {
    if (Date.now() > state.pollDeadline) {
      stopPolling();
      const note = $('loginNote');
      if (note) note.textContent = 'Ссылка устарела — попробуй снова';
      return;
    }
    try {
      const r = await api('api/auth/poll?code=' + encodeURIComponent(code));
      if (r && r.user) { stopPolling(); enter(r.user); }
    } catch (err) {
      if (err.status === 404) {
        stopPolling();
        const note = $('loginNote');
        if (note) note.textContent = 'Ссылка устарела — попробуй снова';
      }
    }
  }, 2500);
}

async function startLogin() {
  haptic();
  const tg = window.Telegram?.WebApp;
  if (tg && tg.initData) { await authenticate(); return; }
  try {
    const r = await api('api/auth/start', { method: 'POST', body: {} });
    if (!r || !r.url) { toast('Вход временно недоступен'); return; }
    const note = $('loginNote');
    if (note) note.textContent = 'Открой бота в Telegram и вернись сюда — вход произойдёт сам';
    pollLogin(r.code, r.expires_in);
    const win = window.open(r.url, '_blank', 'noopener');
    if (!win && note) {
      note.innerHTML = 'Открой бота: <a href="' + escAttr(r.url) + '" target="_blank" rel="noopener">открыть Telegram</a>';
    }
  } catch (err) {
    toast(err.message || 'Не удалось начать вход');
  }
}

async function loadConfig() {
  try {
    const config = await api('api/config');
    state.config = config || {};
    applyConfig();
  } catch {}
}

function applyConfig() {
  const bot = String(state.config.bot_username || 'mp3ier_bot').replace(/^@/, '');
  const label = '@' + bot;
  if ($('botLabel')) $('botLabel').textContent = label;
  if ($('botLabel2')) $('botLabel2').textContent = label;
  renderWaveCard();
}

function renderAll() {
  if (!state.me) return;
  renderHome();
  renderLibrary();
  renderProfile();
  renderSettingsProfile();
  syncSettingsUI();
  updateMini();
  updatePlayer();
  renderSearchChips();
}

function renderHome() {
  if (!state.me) return;
  const name = String(state.me.name || '').trim();
  const heroSub = $('heroSub');
  if (heroSub) heroSub.textContent = name ? 'Привет, ' + name.split(/\s+/)[0] : 'Музыка из открытых источников';
  updateStats();
  renderMoods();
  renderWaveCard();
  renderHomeRecent();
  renderHomeTrending();
  renderHomeEmpty();
  mountDucks($('home'));
}

function updateStats() {
  const me = state.me;
  const el = $('heroStats');
  if (!el) return;
  const seconds = me ? me.seconds : 0;
  const likes = me ? me.likes.length : 0;
  const playlists = me ? me.playlists.length : 0;
  el.innerHTML =
    '<div class="stat"><b>' + esc(fmtStat(seconds)) + '</b><span>прослушано</span></div>' +
    '<div class="stat"><b>' + likes + '</b><span>любимых</span></div>' +
    '<div class="stat"><b>' + playlists + '</b><span>плейлистов</span></div>';
}

function renderMoods() {
  const wrap = $('moods');
  if (!wrap) return;
  wrap.innerHTML = MOODS.map((m, i) =>
    '<button class="ntile w-in" type="button" style="--c:' + m.c + ';--i:' + i + '" data-mood="' + i + '">' +
      '<span class="spark" style="width:16px;height:16px;right:14px;top:14px;--r:14deg;--d:' + (i * 0.2) + 's"><svg viewBox="0 0 24 24"><use href="#i-sparkle"/></svg></span>' +
      '<span class="ntile-icon"><svg class="ic" aria-hidden="true"><use href="#' + m.icon + '"/></svg></span>' +
      '<span class="ntile-t">' + esc(m.t) + '</span>' +
      '<span class="ntile-s">' + esc(m.s) + '</span>' +
    '</button>'
  ).join('');
}

function renderWaveCard() {
  const bars = $('waveBars');
  if (bars && !bars.children.length) {
    bars.innerHTML = Array.from({ length: 24 }, () => '<span></span>').join('');
  }
  const total = state.lists.wave.length;
  if (bars) {
    const active = total ? Math.min(24, Math.max(6, total * 2)) : 8;
    Array.from(bars.children).forEach((bar, i) => bar.classList.toggle('on', i < active));
  }
  const count = $('waveCount');
  if (count) count.textContent = state.config.wave_available === false ? '—' : (total ? String(total) : '∞');
  const hint = $('waveHint');
  if (hint) {
    hint.textContent = state.config.wave_available === false
      ? 'Волна скоро появится — пока слушай тренды'
      : 'Бесконечная музыка под твой вкус';
  }
}

function renderHomeRecent() {
  const list = registerList((state.me?.history || []).slice(0, 5));
  state.lists.homeRecent = list;
  const section = $('recentSection');
  const el = $('homeRecent');
  if (!list.length) {
    if (section) section.hidden = true;
    if (el) el.innerHTML = '';
    return;
  }
  if (section) section.hidden = false;
  if (el) el.innerHTML = list.map((t, i) => trackRow(t, 'homeRecent', i)).join('');
  syncPlayingRows();
}

function renderHomeTrending() {
  const el = $('homeTrending');
  if (!el) return;
  const list = state.lists.homeTrending.slice(0, 6);
  el.innerHTML = list.length ? list.map((t, i) => trackRow(t, 'homeTrending', i)).join('') : '';
  syncPlayingRows();
}

function renderHomeEmpty() {
  const el = $('homeEmpty');
  if (!el) return;
  const has = state.lists.homeTrending.length || (state.me?.history || []).length;
  el.hidden = !!has;
  if (!has) mountDucks(el);
  pauseScreenLottie();
}

async function loadTrending(force = false) {
  if (state.trendingLoading) return;
  state.trendingLoading = true;
  if (force) toast('Обновляю тренды…');
  const el = $('homeTrending');
  if (el && !state.lists.homeTrending.length) renderSkeleton(el, 4);
  try {
    const r = await api('api/trending');
    const list = Array.isArray(r) ? r : (r && Array.isArray(r.results) ? r.results : []);
    state.lists.homeTrending = registerList(list);
    renderHomeTrending();
    renderHomeEmpty();
    if (force) toast(list.length ? 'Тренды обновлены' : 'Пока пусто');
  } catch (err) {
    if (el && !state.lists.homeTrending.length) el.innerHTML = '<div class="empty-line">Не удалось загрузить тренды</div>';
    if (force) toast(err.message || 'Не удалось обновить');
  } finally {
    state.trendingLoading = false;
  }
}

async function loadLeaderboard(force = false) {
  const now = Date.now();
  if (!force && state.leaderboard.length && now - state.lbTs < 60000) {
    renderLeaderboard();
    return;
  }
  if (state.lbLoading) return;
  state.lbLoading = true;
  const el = $('leaderboard');
  if (el && (!state.leaderboard.length || force)) renderSkeleton(el, 3);
  try {
    const list = await api('api/leaderboard');
    if (Array.isArray(list)) {
      state.leaderboard = list;
      state.lbTs = Date.now();
      renderLeaderboard();
    }
  } catch {
    if (el && !state.leaderboard.length) el.innerHTML = '<div class="empty-line">Не удалось загрузить топ</div>';
  } finally {
    state.lbLoading = false;
  }
}

function trackRow(track, listKey, index) {
  const liked = isLiked(track);
  const meta = [track.artist, trackDuration(track)].filter(Boolean).join(' · ');
  return '<div class="track" role="button" tabindex="0" data-list="' + escAttr(listKey) + '" data-index="' + index + '" data-id="' + escAttr(track.id) + '">' +
    coverMarkup(track) +
    '<span class="track-main">' +
      '<span class="track-title">' + esc(track.title || 'Без названия') + '</span>' +
      '<span class="track-meta">' + esc(meta || 'Неизвестный исполнитель') + '</span>' +
    '</span>' +
    '<span class="track-side">' +
      '<span class="eq" aria-hidden="true"><i></i><i></i><i></i></span>' +
      '<button class="icon-btn like' + (liked ? ' on' : '') + '" type="button" data-like="' + escAttr(track.id) + '" aria-label="' + (liked ? 'Убрать из любимых' : 'В любимые') + '">' +
        '<svg class="ic" aria-hidden="true"><use href="#' + (liked ? 'i-heart-fill' : 'i-heart') + '"/></svg>' +
      '</button>' +
      '<button class="icon-btn" type="button" data-more="' + escAttr(track.id) + '" data-icon-button aria-label="Действия">' +
        '<span class="icon-lottie more-icon" data-icon-lottie="icons/tri.json?v=22" aria-hidden="true"></span>' +
      '</button>' +
    '</span>' +
  '</div>';
}

function renderSkeleton(el, count = 4) {
  if (!el) return;
  el.innerHTML = Array.from({ length: count }, () =>
    '<div class="skeleton"><i class="sk-cover"></i><div class="sk-lines"><i></i><i></i></div></div>'
  ).join('');
}

function emptyState(duck, title, text, buttonLabel, go = 'search') {
  return '<div class="empty-state">' +
    '<div class="duck" data-duck="' + escAttr(duck) + '"></div>' +
    '<h3>' + esc(title) + '</h3>' +
    '<p>' + esc(text) + '</p>' +
    (buttonLabel ? '<button class="btn primary sm" data-go="' + escAttr(go) + '" type="button">' + esc(buttonLabel) + '</button>' : '') +
  '</div>';
}

function syncPlayingRows() {
  const id = state.current ? String(state.current.id) : '';
  qsa('.track[data-id]').forEach((el) => {
    el.classList.toggle('playing', String(el.dataset.id) === id);
  });
}

function renderSearchChips() {
  const wrap = $('searchChips');
  if (!wrap) return;
  const recents = state.recentSearches.slice(0, 6);
  const items = recents.length ? recents : SUGGESTIONS;
  wrap.innerHTML = items.map((q) =>
    '<button class="chip" data-q="' + escAttr(q) + '" type="button">' + esc(q) + '</button>'
  ).join('') + (recents.length
    ? '<button class="chip ghost" data-action="clear-recent" type="button">Очистить</button>'
    : '');
}

function addRecentSearch(query) {
  const q = String(query || '').trim();
  if (!q) return;
  state.recentSearches = [q, ...state.recentSearches.filter((x) => x.toLowerCase() !== q.toLowerCase())].slice(0, 8);
  LS.set('recent', JSON.stringify(state.recentSearches));
  renderSearchChips();
}

function resetSearch() {
  if (state.searchController) {
    try { state.searchController.abort(); } catch {}
    state.searchController = null;
  }
  clearTimeout(state.searchTimer);
  const input = $('q');
  if (input) input.value = '';
  if ($('searchClear')) $('searchClear').hidden = true;
  if ($('searchStart')) $('searchStart').hidden = false;
  if ($('searchResults')) { $('searchResults').hidden = true; $('searchResults').innerHTML = ''; }
  if ($('searchEmpty')) $('searchEmpty').hidden = true;
  state.lists.search = [];
  state.searchMeta = null;
  state.searchMisspell = '';
  state.searchLimit = 60;
  renderSearchChips();
  mountDucks($('search'));
  pauseScreenLottie();
}

function searchMetaText(meta, total, shown) {
  if (!meta || typeof meta !== 'object') {
    return 'Показано ' + shown + ' из ' + total + ' · результаты могут быть неполными';
  }
  const artist = meta.artist && typeof meta.artist === 'object' ? meta.artist : null;
  const parts = [];
  if (meta.kind === 'artist' && artist) {
    if (artist.name) parts.push('Артист: ' + artist.name);
    const catalogTotal = Number(artist.catalog_total) || 0;
    if (artist.catalog_complete) {
      parts.push('Дискография: ' + (catalogTotal || total) + ' треков');
    } else if (catalogTotal) {
      parts.push('Показано ' + shown + ' из ' + catalogTotal + ' · каталог загружен частично');
    } else {
      parts.push('Показано ' + shown + ' · полный каталог получить не удалось');
    }
  } else {
    if (meta.complete) parts.push('Найдено: ' + total);
    else parts.push('Показано ' + shown + ' из ' + total + ' · выдача может быть неполной');
    if (artist && artist.name) parts.push('Артист: ' + artist.name);
  }
  if (meta.limited_reason === 'provider_timeout' || (Array.isArray(meta.timed_out) && meta.timed_out.length)) {
    parts.push('часть источников не ответила');
  }
  return parts.filter(Boolean).join(' · ');
}

function renderSearchResults() {
  const results = $('searchResults');
  const empty = $('searchEmpty');
  if (!results) return;
  const list = state.lists.search || [];
  if (!list.length) {
    results.hidden = true;
    results.innerHTML = '';
    if (empty) empty.hidden = false;
    return;
  }
  if (empty) empty.hidden = true;
  results.hidden = false;
  const shownCount = Math.min(state.searchLimit, list.length);
  const visible = list.slice(0, shownCount);
  const metaText = searchMetaText(state.searchMeta, list.length, shownCount);
  let html = '<div class="search-meta" role="status">' + esc(metaText) + '</div>';
  if (state.searchMisspell) {
    html += '<div class="search-hint">Возможно, вы имели в виду ' +
      '<button class="search-hint-link" type="button" data-q="' + escAttr(state.searchMisspell) + '">' +
      esc(state.searchMisspell) + '</button></div>';
  }
  html += visible.map((t, i) => trackRow(t, 'search', i)).join('');
  if (shownCount < list.length) {
    html += '<button class="btn secondary sm search-more" data-action="search-more" type="button">Показать ещё · осталось ' + (list.length - shownCount) + '</button>';
  }
  results.innerHTML = html;
  syncPlayingRows();
}

async function performSearch(query, { remember = true } = {}) {
  const q = String(query || '').trim();
  if (!q) { resetSearch(); return; }
  const results = $('searchResults');
  const start = $('searchStart');
  const empty = $('searchEmpty');
  if (start) start.hidden = true;
  if (empty) empty.hidden = true;
  if (results) { results.hidden = false; renderSkeleton(results, 5); }
  if (state.searchController) {
    try { state.searchController.abort(); } catch {}
  }
  const controller = new AbortController();
  state.searchController = controller;
  try {
    const r = await api('api/search?q=' + encodeURIComponent(q), { signal: controller.signal });
    if (controller !== state.searchController) return;
    const list = registerList(Array.isArray(r) ? r : (r && Array.isArray(r.results) ? r.results : []));
    state.lists.search = list;
    state.searchMeta = r && typeof r === 'object' && r.meta && typeof r.meta === 'object' ? r.meta : null;
    state.searchMisspell = r && typeof r === 'object' && typeof r.misspell === 'string' ? r.misspell : '';
    state.searchLimit = 60;
    if (list.length) {
      renderSearchResults();
      if (remember) addRecentSearch(q);
    } else {
      if (results) { results.hidden = true; results.innerHTML = ''; }
      if (empty) empty.hidden = false;
      mountDucks($('search'));
    }
    syncPlayingRows();
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    if (results) { results.hidden = true; results.innerHTML = ''; }
    if (empty) {
      empty.hidden = false;
      const p = empty.querySelector('p');
      if (p) p.textContent = err.status === 401 ? 'Войди заново, чтобы искать музыку.' : (err.message || 'Попробуй другое название.');
    }
    mountDucks($('search'));
    if (err.status === 401) toast('Сессия истекла — войди заново');
  } finally {
    if (controller === state.searchController) state.searchController = null;
    pauseScreenLottie();
  }
}

function searchFor(query, options = {}) {
  const q = String(query || '').trim();
  if (!q) return;
  const input = $('q');
  if (input) input.value = q;
  if ($('searchClear')) $('searchClear').hidden = false;
  setView('search');
  performSearch(q, options);
}

async function playWave(silent = false) {
  if (!state.me) { showLogin(); return; }
  const button = $('waveBtn');
  if (button?.disabled) return;
  if (!silent) haptic();
  if (button) { button.disabled = true; button.classList.add('loading'); }
  try {
    if (!silent) toast('Подбираю музыку…');
    const r = await api('api/wave');
    const list = registerList(Array.isArray(r) ? r : (r && Array.isArray(r.results) ? r.results : []));
    if (!list.length) {
      state.config.wave_available = !!(r && r.available !== false);
      renderWaveCard();
      if (!silent) toast(r && r.available === false ? 'Нужно немного послушать музыку для подбора' : 'Не удалось подобрать треки — попробуй позже');
      return;
    }
    state.lists.wave = list;
    renderWaveCard();
    playTrack(list[0], 'wave', list, 0);
    if (!silent) toast('Волна включена');
  } catch (err) {
    if (!silent) toast(err.message || 'Не удалось включить волну');
  } finally {
    if (button) { button.disabled = false; button.classList.remove('loading'); }
  }
}

function setLibTab(tab) {
  if (!['likes', 'recent', 'playlists'].includes(tab)) tab = 'likes';
  state.libTab = tab;
  state.libPlaylist = null;
  renderLibrary();
}

function renderLibrary() {
  if (!state.me) return;
  const tabs = $('libTabs');
  if (!tabs) return;
  const order = ['likes', 'recent', 'playlists'];
  const idx = order.indexOf(state.libTab);
  tabs.dataset.active = String(idx);
  qsa('button', tabs).forEach((b) => {
    const on = b.dataset.libtab === state.libTab;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  const title = $('libTitle');
  if (title) title.textContent = state.libTab === 'likes' ? 'Любимые' : state.libTab === 'recent' ? 'Недавние' : 'Плейлисты';
  const body = $('libBody');
  if (!body) return;
  pauseScreenLottie();
  if (state.libTab === 'playlists') {
    if (state.libPlaylist) renderPlaylistDetail();
    else renderPlaylistList();
    return;
  }
  const list = registerList(state.libTab === 'likes' ? state.me.likes : state.me.history);
  state.lists[state.libTab] = list;
  if (!list.length) {
    body.innerHTML = emptyState(
      'fair',
      state.libTab === 'likes' ? 'Пока нет любимых' : 'История пуста',
      state.libTab === 'likes' ? 'Нажимай на сердечко у трека — и он появится здесь.' : 'Включи любой трек, чтобы он остался в истории.',
      'Найти музыку'
    );
    mountDucks(body);
    return;
  }
  body.innerHTML = '<div class="list-card">' + list.map((t, i) => trackRow(t, state.libTab, i)).join('') + '</div>';
  syncPlayingRows();
}

function playlistSummary(playlist) {
  const tracks = Array.isArray(playlist && playlist.tracks) ? playlist.tracks : [];
  const seconds = tracks.reduce((sum, t) => sum + trackSeconds(t), 0);
  return tracks.length + ' треков' + (seconds ? ' · ' + fmtLong(seconds) : '');
}

function renderPlaylistList() {
  const body = $('libBody');
  if (!body) return;
  const playlists = state.me?.playlists || [];
  if (!playlists.length) {
    body.innerHTML = '<div class="empty-state">' +
      '<div class="duck" data-duck="fair"></div>' +
      '<h3>Нет плейлистов</h3>' +
      '<p>Создай первый плейлист и собирай в него любимые треки.</p>' +
      '<button class="btn primary sm" data-action="new-playlist" type="button">Создать плейлист</button>' +
    '</div>';
    mountDucks(body);
    return;
  }
  body.innerHTML = '<div class="list-card">' + playlists.map((p) =>
    '<button class="row playlist-row" data-playlist="' + escAttr(p.id) + '" type="button">' +
      (p.cover ? '<span class="playlist-thumb" style="background-image:url(&quot;' + escAttr(p.cover) + '&quot;)"></span>' : '<span class="row-ic blue"><svg class="ic" aria-hidden="true"><use href="#i-list"/></svg></span>') +
      '<span class="row-main"><span class="row-name">' + esc(p.name) + '</span><span class="row-meta">' + esc(playlistSummary(p)) + '</span></span>' +
      '<svg class="ic chev" aria-hidden="true"><use href="#i-chev-r"/></svg>' +
    '</button>'
  ).join('') + '</div>';
}

function renderPlaylistDetail() {
  const body = $('libBody');
  if (!body) return;
  const playlist = (state.me?.playlists || []).find((p) => String(p.id) === String(state.libPlaylist));
  if (!playlist) { state.libPlaylist = null; renderPlaylistList(); return; }
  const tracks = registerList(playlist.tracks || []);
  state.lists.playlist = tracks;
  const totalSeconds = tracks.reduce((sum, t) => sum + trackSeconds(t), 0);
  const coverStyle = playlist.cover ? ' style="background-image:url(&quot;' + escAttr(playlist.cover) + '&quot;)"' : '';
  const hero = '<section class="playlist-hero">' +
    '<div class="playlist-hero-bg"' + coverStyle + '></div><div class="playlist-hero-content">' +
    '<div class="playlist-cover-large"' + coverStyle + '>' + (playlist.cover ? '' : '<svg class="ic"><use href="#i-list"/></svg>') + '</div>' +
    '<div class="playlist-hero-copy"><h2>' + esc(playlist.name) + '</h2><p>' + tracks.length + ' треков · ' + fmtLong(totalSeconds) + '</p>' +
    '<button class="btn primary sm" data-action="playlist-cover-pick" type="button">Изменить обложку</button>' +
    '<input id="playlistCoverInput" type="file" accept="image/jpeg,image/png,image/webp" hidden>' +
    '</div></div></section>';
  const head = '<div class="lib-detail-head">' +
    '<button class="icon-btn" data-action="lib-back" type="button" aria-label="Назад"><svg class="ic"><use href="#i-chev-l"/></svg></button>' +
    '<span></span>' +
    '<button class="icon-btn" data-action="play-playlist" type="button" aria-label="Играть" ' + (!tracks.length ? 'disabled' : '') + '><svg class="ic"><use href="#i-play"/></svg></button>' +
  '</div>';
  body.innerHTML = head + hero + (tracks.length
    ? '<div class="list-card">' + tracks.map((t, i) => trackRow(t, 'playlist', i)).join('') + '</div>'
    : emptyState('fair', 'Плейлист пуст', 'Добавляй треки через меню «…» у любой песни.', 'Найти музыку'));
  if (!tracks.length) mountDucks(body);
  syncPlayingRows();
}

function openPlaylist(id) {
  state.libPlaylist = id;
  state.libTab = 'playlists';
  setView('library');
  renderLibrary();
  window.scrollTo({ top: 0, behavior: state.settings.anim ? 'smooth' : 'auto' });
}

function renderProfile() {
  if (!state.me) return;
  const me = state.me;
  applyAvatar($('profileAvatar'), me.avatar, me.name);
  if ($('profileName')) $('profileName').textContent = me.name || 'Слушатель';
  if ($('profileSub')) $('profileSub').textContent = me.username ? '@' + me.username : 'Telegram-аккаунт';
  if ($('profileStats')) {
    $('profileStats').innerHTML =
      '<div><b>' + esc(fmtStat(me.seconds)) + '</b><span>времени</span></div>' +
      '<div><b>' + me.likes.length + '</b><span>любимых</span></div>' +
      '<div><b>' + me.playlists.length + '</b><span>плейлистов</span></div>';
  }
  renderProfilePlaylists();
  renderLeaderboard();
  renderSettingsProfile();
  updateAvatars();
}

function renderProfilePlaylists() {
  const el = $('profilePlaylists');
  if (!el) return;
  const playlists = state.me?.playlists || [];
  if (!playlists.length) {
    el.innerHTML = '<div class="empty-line">Плейлистов пока нет — создай первый.</div>';
    return;
  }
  el.innerHTML = playlists.slice(0, 5).map((p) =>
    '<button class="row playlist-row" data-playlist="' + escAttr(p.id) + '" type="button">' +
      (p.cover ? '<span class="playlist-thumb" style="background-image:url(&quot;' + escAttr(p.cover) + '&quot;)"></span>' : '<span class="row-ic blue"><svg class="ic" aria-hidden="true"><use href="#i-list"/></svg></span>') +
      '<span class="row-main"><span class="row-name">' + esc(p.name) + '</span><span class="row-meta">' + esc(playlistSummary(p)) + '</span></span>' +
      '<svg class="ic chev" aria-hidden="true"><use href="#i-chev-r"/></svg>' +
    '</button>'
  ).join('');
}

function renderLeaderboard() {
  const el = $('leaderboard');
  if (!el) return;
  const list = state.leaderboard.slice(0, 10);
  if (!list.length) {
    el.innerHTML = '<div class="empty-line">Пока никого нет — слушай музыку и будь первым</div>';
    return;
  }
  el.innerHTML = list.map((user, i) => {
    const avatar = user.avatar ? ' style="background-image:url(&quot;' + escAttr(user.avatar) + '&quot;)"' : '';
    return '<div class="li">' +
      '<span class="rank">' + (i + 1) + '</span>' +
      '<span class="avatar"' + avatar + '>' + esc(initials(user.name)) + '</span>' +
      '<span class="li-main"><span class="li-name">' + esc(user.name || 'Слушатель') + '</span><span class="li-time">' + esc(fmtLong(user.seconds)) + '</span></span>' +
    '</div>';
  }).join('');
}

function renderSettingsProfile() {
  const me = state.me;
  if (!me) return;
  if ($('setName')) $('setName').textContent = me.name || 'Гость';
  if ($('setSub')) $('setSub').textContent = me.username ? '@' + me.username : 'Telegram-аккаунт';
  applyAvatar($('setAvatar'), me.avatar, me.name);
}

function applySettings() {
  const theme = state.settings.theme === 'dark' ? 'dark' : 'light';
  const themeColor = THEME_COLORS[theme];
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
  document.body.classList.toggle('no-anim', !state.settings.anim);
  document.body.classList.toggle('no-progress', !state.settings.progress);
  const meta = qs('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', themeColor);
  const tg = window.Telegram?.WebApp;
  try {
    tg?.setHeaderColor?.(themeColor);
    tg?.setBackgroundColor?.(themeColor);
  } catch {}
  crystalWake();
  syncSettingsUI();
  pauseScreenLottie();
}

function syncSettingsUI() {
  const map = {
    theme: state.settings.theme === 'light',
    anim: state.settings.anim,
    progress: state.settings.progress,
    autonext: state.settings.autonext,
    shuffle: state.settings.shuffle,
    repeat: repeatMode !== 'off',
  };
  qsa('[data-setting]').forEach((b) => {
    const on = !!map[b.dataset.setting];
    b.classList.toggle('on', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
  $('playerShuffle')?.classList.toggle('on', state.settings.shuffle);
  const repeatBtn = $('playerRepeat');
  if (repeatBtn) {
    repeatBtn.classList.toggle('on', repeatMode !== 'off');
    repeatBtn.classList.toggle('one', repeatMode === 'one');
    repeatBtn.setAttribute('aria-label', repeatMode === 'off'
      ? 'Повтор выключен'
      : repeatMode === 'all' ? 'Повтор очереди включён' : 'Повтор текущего трека включён');
    repeatBtn.setAttribute('aria-pressed', repeatMode !== 'off' ? 'true' : 'false');
  }
  const badge = $('repeatBadge');
  if (badge) badge.hidden = repeatMode !== 'one';
  const repeatMeta = $('repeatMeta');
  if (repeatMeta) {
    repeatMeta.textContent = repeatMode === 'off'
      ? 'Выключен'
      : repeatMode === 'all' ? 'Вся очередь' : 'Текущий трек';
  }
}

function toggleSetting(key) {
  const s = state.settings;
  if (key === 'repeat') {
    repeatMode = repeatMode === 'off' ? 'all' : 'off';
    saveRepeatMode();
    haptic();
    applySettings();
    return;
  }
  if (key === 'theme') {
    s.theme = s.theme === 'light' ? 'dark' : 'light';
    LS.set('theme', s.theme);
  } else if (key in s) {
    s[key] = !s[key];
    LS.set(key, s[key] ? '1' : '0');
  } else {
    return;
  }
  haptic();
  applySettings();
  if (key === 'shuffle') updatePlayer();
}

function openSettings() {
  haptic();
  state.settingsOpen = true;
  const el = $('settings');
  if (!el) return;
  renderSettingsProfile();
  el.classList.add('on');
  el.setAttribute('aria-hidden', 'false');
  setSettingsTab(state.settingsTab, false);
  qsa('[data-icon-lottie]:not(.settings-icon)', el).forEach((icon) => playIconAnimation(icon, true));
  updateBodyLock();
  updateBackButton();
}

function closeSettings() {
  const el = $('settings');
  if (el) {
    el.classList.remove('on');
    el.setAttribute('aria-hidden', 'true');
  }
  state.settingsOpen = false;
  pauseScreenLottie();
  updateBodyLock();
  updateBackButton();
}

function setSettingsTab(index, animate = true) {
  const i = Math.max(0, Math.min(3, Number(index) || 0));
  state.settingsTab = i;
  const track = $('settingsTrack');
  if (track) {
    if (!animate) track.style.transition = 'none';
    track.style.transform = 'translateX(' + (-i * 100) + '%)';
    if (!animate) requestAnimationFrame(() => { track.style.transition = ''; });
  }
  qsa('#settingsTabs button').forEach((b) => {
    const on = Number(b.dataset.stab) === i;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
    if (on) b.scrollIntoView?.({ inline: 'center', block: 'nearest', behavior: animate ? 'smooth' : 'auto' });
  });
}

function applyCover(el, url) {
  if (!el) return;
  if (url) {
    el.style.backgroundImage = 'url("' + url + '")';
    el.classList.add('has-img');
  } else {
    el.style.backgroundImage = '';
    el.classList.remove('has-img');
  }
}

function updateMini() {
  const mini = $('mini');
  if (!mini) return;
  const track = state.current;
  if (!track) { mini.hidden = true; return; }
  mini.hidden = false;
  if ($('miniTitle')) $('miniTitle').textContent = track.title || 'Без названия';
  if ($('miniArtist')) $('miniArtist').textContent = track.artist || '';
  applyCover($('miniCover'), track.cover);
  updatePlayButtons();
  updateLikeUI(track.id);
}

function updatePlayer() {
  const track = state.current;
  if (!track) return;
  if ($('playerTitle')) $('playerTitle').textContent = track.title || 'Без названия';
  if ($('playerArtist')) $('playerArtist').textContent = track.artist || '';
  const bg = $('playerBg');
  if (bg) bg.style.backgroundImage = track.cover ? 'url("' + track.cover + '")' : '';
  applyCover($('playerArt'), track.cover);
  const liked = isLiked(track);
  const likeBtn = $('playerLike');
  if (likeBtn) {
    likeBtn.classList.toggle('on', liked);
    const span = likeBtn.querySelector('span');
    if (span) span.textContent = liked ? 'В любимых' : 'Нравится';
  }
  updatePlayButtons();
  updateProgress();
  renderQueue();
}

function updatePlayButtons() {
  const paused = audio.paused;
  const icon = paused ? '#i-play' : '#i-pause';
  setIcon($('miniPlay'), icon);
  setIcon($('playerPlay'), icon);
  if ($('miniPlay')) $('miniPlay').setAttribute('aria-label', paused ? 'Играть' : 'Пауза');
  if ($('playerPlay')) $('playerPlay').setAttribute('aria-label', paused ? 'Играть' : 'Пауза');
}

function updateProgress() {
  const fallback = state.duration || trackSeconds(state.current);
  const duration = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : fallback;
  const current = Math.min(Number(audio.currentTime) || 0, duration || 0);
  const progress = duration ? current / duration : 0;
  const mini = $('miniProgress');
  if (mini) mini.style.transform = 'scaleX(' + progress.toFixed(4) + ')';
  const seek = $('seek');
  if (seek) {
    seek.value = String(Math.round(progress * 1000));
    seek.style.setProperty('--p', (progress * 100).toFixed(2) + '%');
  }
  if ($('timeNow')) $('timeNow').textContent = fmtTime(current);
  if ($('timeAll')) $('timeAll').textContent = fmtTime(duration);
}

function startProgress() {
  if (state.progressRaf) return;
  const tick = () => {
    if (audio.paused) { state.progressRaf = 0; return; }
    updateProgress();
    state.progressRaf = requestAnimationFrame(tick);
  };
  state.progressRaf = requestAnimationFrame(tick);
}

function stopProgress() {
  if (state.progressRaf) {
    cancelAnimationFrame(state.progressRaf);
    state.progressRaf = 0;
  }
}

function addHistory(track) {
  if (!state.me || !track) return;
  const history = (state.me.history || []).filter((x) => String(x.id) !== String(track.id));
  history.unshift(track);
  state.me.history = history.slice(0, 30);
  state.lists.recent = registerList(state.me.history);
}

function playTrack(track, listKey = '', list = null, index = 0) {
  if (!track) return;
  flushListen();
  track = registerTrack(track);
  state.current = track;
  state.queue = registerList(list && list.length ? list.slice() : [track]);
  state.queueName = listKey || '';
  state.index = index >= 0 ? index : 0;
  if (state.index < 0) state.index = 0;
  state.duration = trackSeconds(track);
  audio.loop = repeatMode === 'one';
  audio.src = 'api/stream/' + encodeURIComponent(track.id);
  const promise = audio.play();
  if (promise && promise.catch) promise.catch(() => toast('Не удалось включить трек'));
  addHistory(track);
  updateMini();
  updatePlayer();
  syncPlayingRows();
  renderQueue();
  updateProgress();
}

function playIndex(index) {
  const track = state.queue[index];
  if (track) playTrack(track, state.queueName, state.queue, index);
}

function togglePlay() {
  if (!state.current) {
    const list = state.lists.homeTrending.length ? state.lists.homeTrending : state.lists.recent;
    if (list.length) playTrack(list[0], state.lists.homeTrending.length ? 'homeTrending' : 'recent', list, 0);
    else playWave();
    return;
  }
  if (audio.paused) {
    const promise = audio.play();
    if (promise && promise.catch) promise.catch(() => toast('Не удалось включить'));
  } else {
    audio.pause();
  }
}

function nextTrack(auto = false) {
  if (!state.current || !state.queue.length) return;
  if (state.settings.shuffle && state.queue.length > 1) {
    let i = state.index;
    while (i === state.index) i = Math.floor(Math.random() * state.queue.length);
    playIndex(i);
    return;
  }
  if (state.index + 1 < state.queue.length) { playIndex(state.index + 1); return; }
  if (repeatMode === 'all') { playIndex(0); return; }
  if (auto && state.queueName === 'wave') { playWave(true); return; }
  if (!auto) toast('Это был последний трек');
}

function prevTrack() {
  if (!state.current) return;
  if (audio.currentTime > 3) { audio.currentTime = 0; return; }
  if (state.settings.shuffle && state.queue.length > 1) {
    let i = state.index;
    while (i === state.index) i = Math.floor(Math.random() * state.queue.length);
    playIndex(i);
    return;
  }
  if (state.index > 0) { playIndex(state.index - 1); return; }
  if (repeatMode === 'all') { playIndex(state.queue.length - 1); return; }
  audio.currentTime = 0;
}

function renderQueue() {
  const el = $('playerQueue');
  if (!el) return;
  if (!state.queue.length) { el.innerHTML = ''; return; }
  const names = { homeTrending: 'Тренды', homeRecent: 'Недавние', search: 'Поиск', wave: 'Волна', likes: 'Любимые', recent: 'История', playlist: 'Плейлист' };
  const title = names[state.queueName] || 'Сейчас';
  el.innerHTML = '<div class="queue-title">Очередь · ' + esc(title) + '</div><div class="list-card">' +
    state.queue.map((track, i) => {
      const playing = state.current && String(state.current.id) === String(track.id);
      return '<div class="track' + (playing ? ' playing' : '') + '" role="button" tabindex="0" data-queue-index="' + i + '">' +
        coverMarkup(track) +
        '<span class="track-main"><span class="track-title">' + esc(track.title || 'Без названия') + '</span><span class="track-meta">' + esc(track.artist || '') + '</span></span>' +
      '</div>';
    }).join('') + '</div>';
}

function pingListen(seconds) {
  const track = state.current;
  if (!track) return;
  api('api/listen', { method: 'POST', body: { seconds, track } }).then((r) => {
    if (r && r.seconds != null && state.me) {
      state.me.seconds = r.seconds;
      if (state.view === 'home') updateStats();
    }
  }).catch(() => {});
}

function flushListen() {
  if (!state.current || !state.listenedSince) return;
  const seconds = Math.round((Date.now() - state.listenedSince) / 1000);
  state.listenedSince = 0;
  if (seconds >= 5) pingListen(Math.min(120, seconds));
}

audio.addEventListener('play', () => {
  state.listenedSince = Date.now();
  updatePlayButtons();
  startProgress();
  document.body.classList.remove('audio-paused');
});

audio.addEventListener('pause', () => {
  updatePlayButtons();
  stopProgress();
  document.body.classList.add('audio-paused');
  flushListen();
});

audio.addEventListener('timeupdate', () => {
  if (!state.progressRaf) updateProgress();
});

audio.addEventListener('loadedmetadata', () => {
  if (Number.isFinite(audio.duration) && audio.duration > 0) state.duration = audio.duration;
  updateProgress();
});

audio.addEventListener('ended', () => {
  flushListen();
  if (repeatMode === 'one') {
    try { audio.currentTime = 0; audio.play(); } catch {}
    return;
  }
  if (state.settings.autonext) nextTrack(true);
});

audio.addEventListener('error', () => {
  if (state.current) toast('Не удалось воспроизвести трек');
});

function updateLikeUI(id) {
  const liked = isLiked({ id });
  qsa('[data-like]').forEach((b) => {
    if (String(b.dataset.like) !== String(id)) return;
    b.classList.toggle('on', liked);
    b.setAttribute('aria-label', liked ? 'Убрать из любимых' : 'В любимые');
    setIcon(b, liked ? '#i-heart-fill' : '#i-heart');
  });
  if (state.current && String(state.current.id) === String(id)) {
    const mini = $('miniLike');
    if (mini) {
      mini.classList.toggle('on', liked);
      setIcon(mini, liked ? '#i-heart-fill' : '#i-heart');
    }
    const player = $('playerLike');
    if (player) {
      player.classList.toggle('on', liked);
      const span = player.querySelector('span');
      if (span) span.textContent = liked ? 'В любимых' : 'Нравится';
    }
  }
  if (state.sheetTrack && String(state.sheetTrack.id) === String(id)) {
    const sheetLike = qs('#sheetBody [data-action="sheet-like"]');
    if (sheetLike) {
      const icon = sheetLike.querySelector('.row-ic');
      if (icon) icon.className = 'row-ic ' + (liked ? 'red' : 'indigo');
      setIcon(sheetLike, liked ? '#i-heart-fill' : '#i-heart');
      const main = sheetLike.querySelector('.sheet-action-main');
      if (main) {
        const textNode = Array.from(main.childNodes).find((node) => node.nodeType === 3);
        if (textNode) textNode.textContent = liked ? 'В любимых' : 'В любимые';
      }
    }
  }
}

function updateLikesLocal(track, on) {
  if (!state.me) return;
  const likes = state.me.likes || [];
  state.me.likes = on
    ? [track, ...likes.filter((x) => String(x.id) !== String(track.id))]
    : likes.filter((x) => String(x.id) !== String(track.id));
  state.lists.likes = registerList(state.me.likes);
}

async function toggleLike(track) {
  if (!state.me) { showLogin(); return; }
  track = registerTrack(track);
  if (!track) return;
  haptic();
  const wasLiked = isLiked(track);
  updateLikesLocal(track, !wasLiked);
  updateLikeUI(track.id);
  updateStats();
  if (state.view === 'library' && state.libTab === 'likes') renderLibrary();
  try {
    const r = await api('api/like', { method: 'POST', body: { track } });
    const nowLiked = !!(r && r.liked);
    if (nowLiked !== !wasLiked) {
      updateLikesLocal(track, nowLiked);
      updateLikeUI(track.id);
      updateStats();
      if (state.view === 'library' && state.libTab === 'likes') renderLibrary();
    }
    toast(nowLiked ? 'Добавлено в любимые' : 'Убрано из любимых');
  } catch (err) {
    updateLikesLocal(track, wasLiked);
    updateLikeUI(track.id);
    updateStats();
    if (state.view === 'library' && state.libTab === 'likes') renderLibrary();
    toast(err.message || 'Не удалось обновить');
  }
}

function openSheet(title, html) {
  const sheet = $('sheet');
  if (!sheet) return;
  state.sheetOpen = true;
  if ($('sheetTitle')) $('sheetTitle').textContent = title || '';
  if ($('sheetBody')) $('sheetBody').innerHTML = html || '';
  sheet.classList.add('on');
  sheet.setAttribute('aria-hidden', 'false');
  updateBodyLock();
  updateBackButton();
  pauseScreenLottie();
}

function closeSheet() {
  const sheet = $('sheet');
  if (sheet) {
    sheet.classList.remove('on');
    sheet.setAttribute('aria-hidden', 'true');
  }
  state.sheetOpen = false;
  updateBodyLock();
  updateBackButton();
  pauseScreenLottie();
}

function actionBtn(action, color, icon, label, meta = '') {
  return '<button class="sheet-action" data-action="' + action + '" type="button">' +
    '<span class="row-ic ' + color + '"><svg class="ic" aria-hidden="true"><use href="#' + icon + '"/></svg></span>' +
    '<span class="sheet-action-main">' + esc(label) + (meta ? '<small>' + esc(meta) + '</small>' : '') + '</span>' +
    '<svg class="ic chev" aria-hidden="true"><use href="#i-chev-r"/></svg>' +
  '</button>';
}

function openTrackActions(track) {
  if (!track) return;
  haptic();
  state.sheetTrack = track;
  const liked = isLiked(track);
  openSheet(track.title || 'Трек',
    '<div class="share-preview">' + coverMarkup(track) +
      '<span class="track-main"><span class="track-title">' + esc(track.title || 'Без названия') + '</span><span class="track-meta">' + esc(track.artist || '') + '</span></span>' +
    '</div>' +
    '<div class="sheet-actions">' +
      actionBtn('sheet-like', liked ? 'red' : 'indigo', liked ? 'i-heart-fill' : 'i-heart', liked ? 'В любимых' : 'В любимые') +
      actionBtn('sheet-add', 'blue', 'i-plus', 'В плейлист') +
      actionBtn('sheet-lyrics', 'purple', 'i-lyrics', 'Текст песни') +
      actionBtn('sheet-share', 'green', 'i-share', 'Поделиться') +
      actionBtn('sheet-download', 'gray', 'i-download', 'Скачать MP3') +
    '</div>'
  );
}

function openAddToPlaylist(track) {
  if (!track) { toast('Сначала включи трек'); return; }
  haptic();
  state.sheetTrack = track;
  const playlists = state.me?.playlists || [];
  let html;
  if (playlists.length) {
    html = '<div class="sheet-actions">' + playlists.map((p) =>
      '<button class="sheet-action" data-playlist-add="' + escAttr(p.id) + '" type="button">' +
        '<span class="row-ic blue"><svg class="ic" aria-hidden="true"><use href="#i-list"/></svg></span>' +
        '<span class="sheet-action-main">' + esc(p.name) + '<small>' + ((p.tracks && p.tracks.length) || 0) + ' треков</small></span>' +
        '<svg class="ic chev" aria-hidden="true"><use href="#i-chev-r"/></svg>' +
      '</button>'
    ).join('') + '</div>' +
    '<button class="btn secondary mt12" data-action="new-playlist" type="button">Новый плейлист</button>';
  } else {
    html = emptyState('fair', 'Нет плейлистов', 'Создай плейлист — и добавляй в него этот трек.') +
      '<button class="btn primary" data-action="new-playlist" type="button">Создать плейлист</button>';
  }
  openSheet('В плейлист', html);
  mountDucks($('sheetBody'));
}

function openNewPlaylist(track = null) {
  haptic();
  state.sheetTrack = track || null;
  openSheet('Новый плейлист',
    '<form class="playlist-form" id="plForm">' +
      '<input id="newPlInput" maxlength="50" placeholder="Название плейлиста" autocomplete="off" enterkeyhint="done">' +
      '<button class="btn primary" type="submit">Создать</button>' +
    '</form>'
  );
}

async function addToPlaylist(playlistId, track) {
  if (!playlistId || !track) return;
  try {
    const playlist = await api('api/playlists/add', { method: 'POST', body: { playlist: playlistId, track } });
    if (playlist && playlist.id) {
      state.me.playlists = (state.me.playlists || []).map((p) => String(p.id) === String(playlist.id) ? playlist : p);
      closeSheet();
      renderProfile();
      if (state.view === 'library') renderLibrary();
      toast('Добавлено в «' + playlist.name + '»');
    }
  } catch (err) {
    toast(err.message || 'Не удалось добавить');
  }
}

async function createPlaylist(name) {
  const title = String(name || '').trim();
  if (!title) { toast('Введи название плейлиста'); return; }
  const track = state.sheetTrack;
  try {
    const playlist = await api('api/playlists', { method: 'POST', body: { name: title } });
    if (!playlist || !playlist.id) throw new Error('Не удалось создать плейлист');
    state.me.playlists.push(playlist);
    if (track) {
      const updated = await api('api/playlists/add', { method: 'POST', body: { playlist: playlist.id, track } });
      if (updated && updated.id) {
        state.me.playlists = state.me.playlists.map((p) => String(p.id) === String(updated.id) ? updated : p);
      }
    }
    closeSheet();
    renderProfile();
    if (state.view === 'library') renderLibrary();
    toast(track ? 'Добавлено в «' + playlist.name + '»' : 'Плейлист создан');
  } catch (err) {
    toast(err.message || 'Не удалось создать плейлист');
  }
}

async function openLyrics(track) {
  if (!track) { toast('Сначала включи трек'); return; }
  haptic();
  openSheet('Текст песни', '<div class="spinner"></div>');
  try {
    const r = await api('api/lyrics?artist=' + encodeURIComponent(track.artist || '') + '&title=' + encodeURIComponent(track.title || ''));
    const body = $('sheetBody');
    if (!body) return;
    if (r && r.lyrics) {
      body.innerHTML = '<div class="lyrics">' + esc(r.lyrics) + (r.source ? '<span class="src">' + esc(r.source) + '</span>' : '') + '</div>';
    } else {
      body.innerHTML = emptyState('moderation', 'Текст не найден', (r && r.error) || 'Попробуй другой трек.');
      mountDucks(body);
    }
  } catch (err) {
    const body = $('sheetBody');
    if (body) {
      body.innerHTML = emptyState('moderation', 'Текст не найден', err.message || 'Не удалось загрузить текст.');
      mountDucks(body);
    }
  }
}

function openShare(track) {
  if (!track) { toast('Сначала включи трек'); return; }
  haptic();
  state.sheetTrack = track;
  openSheet('Поделиться',
    '<div class="share-preview">' + coverMarkup(track) +
      '<span class="track-main"><span class="track-title">' + esc(track.title || 'Без названия') + '</span><span class="track-meta">' + esc(track.artist || '') + '</span></span>' +
    '</div>' +
    '<div class="empty-state" style="padding:4px 0 0"><div class="duck" data-duck="send"></div></div>' +
    '<div class="sheet-actions">' +
      actionBtn('share-send', 'cyan', 'i-telegram', 'Отправить в Telegram', 'Бот пришлёт аудио в чат') +
      actionBtn('share-download', 'blue', 'i-download', 'Скачать MP3', 'Файл с обложкой и тегами') +
    '</div>'
  );
  mountDucks($('sheetBody'));
}

function triggerDownload(url, filename) {
  if (!url) return;
  const a = document.createElement('a');
  a.href = url;
  if (filename) a.download = filename;
  a.target = '_blank';
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function prepareDownload(track) {
  if (!track) { toast('Сначала включи трек'); return; }
  haptic();
  toast('Готовлю файл…');
  try {
    const r = await api('api/prepare', { method: 'POST', body: { id: track.id }, timeoutMs: 4 * 60 * 1000 });
    if (r && r.url) {
      triggerDownload(r.url, r.filename);
      toast('Файл готов');
      closeSheet();
    } else {
      toast((r && r.error) || 'Не удалось скачать');
    }
  } catch (err) {
    toast(err.message || 'Не удалось скачать');
  }
}

function handleShareResult(r) {
  if (!r) { toast('Не удалось отправить'); return; }
  if (r.mode === 'message') {
    toast('Отправлено в чат');
    closeSheet();
  } else if (r.url) {
    triggerDownload(r.url, r.filename);
    closeSheet();
  } else if (r.error) {
    toast(r.error);
  } else {
    toast('Готово');
  }
}

async function shareTrack(track) {
  if (!track) { toast('Сначала включи трек'); return; }
  haptic();
  toast('Готовлю трек…');
  try {
    const r = await api('api/share', { method: 'POST', body: { id: track.id } });
    if (r && r.mode === 'share' && r.share_id) {
      const tg = window.Telegram?.WebApp;
      if (tg && typeof tg.shareMessage === 'function') {
        tg.shareMessage(r.share_id, (ok) => toast(ok ? 'Отправлено' : 'Отменено'));
        closeSheet();
      } else {
        const fallback = await api('api/share', { method: 'POST', body: { id: track.id, direct: true } });
        handleShareResult(fallback);
      }
      return;
    }
    handleShareResult(r);
  } catch (err) {
    toast(err.message || 'Не удалось отправить');
  }
}

function openBot() {
  const bot = String(state.config.bot_username || 'mp3ier_bot').replace(/^@/, '');
  const url = 'https://t.me/' + bot;
  const tg = window.Telegram?.WebApp;
  try {
    if (tg && typeof tg.openTelegramLink === 'function') { tg.openTelegramLink(url); return; }
  } catch {}
  window.open(url, '_blank', 'noopener');
}

async function shareApp() {
  const bot = String(state.config.bot_username || 'mp3ier_bot').replace(/^@/, '');
  const url = 'https://t.me/' + bot;
  const text = 'Слушаю музыку в MP3ier';
  const tg = window.Telegram?.WebApp;
  try {
    if (tg && typeof tg.openTelegramLink === 'function') {
      tg.openTelegramLink('https://t.me/share/url?url=' + encodeURIComponent(url) + '&text=' + encodeURIComponent(text));
      return;
    }
  } catch {}
  if (navigator.share) {
    try { await navigator.share({ title: 'MP3ier', text, url }); return; } catch {}
  }
  try {
    await navigator.clipboard.writeText(url);
    toast('Ссылка скопирована');
  } catch {
    toast(url);
  }
}

async function checkHealth() {
  haptic();
  const val = $('healthVal');
  const label = $('healthLabel');
  if (val) val.textContent = '…';
  try {
    const r = await api('api/yt/health');
    const ok = !!(r && r.ok);
    if (val) val.textContent = ok ? 'OK' : 'Сбой';
    if (label) {
      const providers = Array.isArray(r && r.providers) ? r.providers.join(', ') : '';
      label.textContent = ok ? (providers || 'Источники доступны') : 'Источники недоступны';
    }
    toast(ok ? 'Источники в порядке' : 'Источники недоступны');
  } catch (err) {
    if (val) val.textContent = 'Сбой';
    toast(err.message || 'Не удалось проверить');
  }
}

function clearRecent() {
  state.recentSearches = [];
  LS.del('recent');
  renderSearchChips();
  toast('История поиска очищена');
}

function clearCache() {
  try {
    Object.keys(localStorage).filter((k) => k.startsWith('mp3ier_')).forEach((k) => localStorage.removeItem(k));
  } catch {}
  state.recentSearches = [];
  repeatMode = 'off';
  saveRepeatMode();
  Object.assign(state.settings, { theme: 'light', anim: true, progress: true, autonext: true, shuffle: false, repeat: false });
  applySettings();
  renderSearchChips();
  updateMini();
  toast('Кэш и настройки очищены');
}

async function doLogout() {
  haptic();
  stopPolling();
  try { await api('api/auth/logout', { method: 'POST', body: {} }); } catch {}
  try { audio.pause(); } catch {}
  location.reload();
}

function openAbout() {
  haptic();
  openSheet('О MP3ier',
    '<div class="about-card"><img src="assets/mp3ier-mark.svg?v=22" alt="" width="72" height="72"><b>MP3ier</b><span>Версия 8 · музыка из открытых источников</span></div>' +
    '<div class="empty-state"><div class="duck" data-duck="vote"></div><h3>Спасибо, что слушаешь</h3><p>Музыка из VK и других источников. Собирай плейлисты и делись треками.</p></div>'
  );
  mountDucks($('sheetBody'));
}

function setView(id) {
  if (!VIEWS.includes(id)) id = 'home';
  const previousView = state.view;
  if (id !== previousView) { resetTabIcon(previousView); playTabIcon(id); }
  state.view = id;
  qsa('.screen').forEach((screen) => screen.classList.toggle('on', screen.id === id));
  const index = VIEWS.indexOf(id);
  const lens = qs('.tabbar .lens');
  if (lens) lens.style.transform = 'translateX(' + (index * 100) + '%)';
  qsa('.tabbar button').forEach((b) => {
    const on = b.dataset.go === id;
    b.classList.toggle('on', on);
    if (on) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
  if (id === 'library') {
    renderLibrary();
  } else if (id === 'profile') {
    renderProfile();
    loadLeaderboard();
  } else if (id === 'search') {
    renderSearchChips();
    mountDucks($('search'));
  } else {
    renderHome();
  }
  window.scrollTo({ top: 0, behavior: state.settings.anim ? 'smooth' : 'auto' });
  updateTopScrolled();
  if (id === 'home') crystalWake();
  pauseScreenLottie();
  updateBackButton();
}

function updateTopScrolled() {
  const scrolled = window.scrollY > 8;
  qsa('.screen.on .top').forEach((top) => top.classList.toggle('scrolled', scrolled));
}

function updateBodyLock() {
  document.body.style.overflow = (state.playerOpen || state.settingsOpen || state.sheetOpen) ? 'hidden' : '';
}

function updateBackButton() {
  const tg = window.Telegram?.WebApp;
  if (!tg || !tg.BackButton) return;
  const visible = state.playerOpen || state.settingsOpen || state.sheetOpen || state.view !== 'home' || !!state.libPlaylist;
  try { visible ? tg.BackButton.show() : tg.BackButton.hide(); } catch {}
}

function handleBack() {
  if (state.sheetOpen) { closeSheet(); return; }
  if (state.playerOpen) { closePlayer(); return; }
  if (state.settingsOpen) { closeSettings(); return; }
  if (state.libPlaylist) {
    state.libPlaylist = null;
    renderLibrary();
    updateBackButton();
    return;
  }
  if (state.view !== 'home') { setView('home'); return; }
  try { window.Telegram?.WebApp?.close?.(); } catch {}
}

function openPlayer() {
  if (!state.current) { toast('Сначала включи трек'); return; }
  haptic();
  state.playerOpen = true;
  const el = $('player');
  if (!el) return;
  el.classList.add('on');
  el.setAttribute('aria-hidden', 'false');
  updatePlayer();
  updateBodyLock();
  updateBackButton();
}

function closePlayer() {
  const el = $('player');
  if (el) {
    el.classList.remove('on');
    el.setAttribute('aria-hidden', 'true');
  }
  state.playerOpen = false;
  updateBodyLock();
  updateBackButton();
}

function playPlaylist() {
  const playlist = (state.me?.playlists || []).find((p) => String(p.id) === String(state.libPlaylist));
  const tracks = registerList(playlist ? (playlist.tracks || []) : state.lists.playlist);
  if (!tracks.length) { toast('В плейлисте пока нет треков'); return; }
  playTrack(tracks[0], 'playlist', tracks, 0);
}

function initTelegram() {
  const tg = window.Telegram?.WebApp;
  if (!tg) return;
  try {
    tg.ready();
    tg.expand();
    tg.disableVerticalSwipes?.();
  } catch {}
  try {
    if (tg.BackButton) tg.BackButton.onClick(handleBack);
  } catch {}
  try {
    if (tg.onEvent) tg.onEvent('themeChanged', () => {});
  } catch {}
}

function handleAction(action) {
  switch (action) {
    case 'refresh-trending':
      loadTrending(true);
      break;
    case 'search-more':
      state.searchLimit += 60;
      renderSearchResults();
      break;
    case 'bot':
      openBot();
      break;
    case 'clear-recent':
      clearRecent();
      break;
    case 'clear-cache':
      clearCache();
      break;
    case 'health':
      checkHealth();
      break;
    case 'logout':
      doLogout();
      break;
    case 'new-playlist':
      openNewPlaylist(state.sheetOpen ? state.sheetTrack : null);
      break;
    case 'lib-back':
      state.libPlaylist = null;
      renderLibrary();
      updateBackButton();
      break;
    case 'play-playlist':
      playPlaylist();
      break;
    case 'playlist-cover-pick':
      $('playlistCoverInput')?.click();
      break;
    case 'sheet-play': {
      const track = state.sheetTrack;
      if (!track) break;
      closeSheet();
      if (state.current && String(state.current.id) === String(track.id)) togglePlay();
      else playTrack(track, 'playlist', [track], 0);
      break;
    }
    case 'sheet-like':
      if (state.sheetTrack) toggleLike(state.sheetTrack);
      break;
    case 'sheet-add':
      openAddToPlaylist(state.sheetTrack);
      break;
    case 'sheet-share':
      openShare(state.sheetTrack);
      break;
    case 'sheet-lyrics':
      openLyrics(state.sheetTrack);
      break;
    case 'sheet-download':
      prepareDownload(state.sheetTrack);
      break;
    case 'share-send':
      shareTrack(state.sheetTrack);
      break;
    case 'share-download':
      prepareDownload(state.sheetTrack);
      break;
    default:
      break;
  }
}

function onSearchInput(event) {
  const value = String(event.target.value || '').trim();
  if ($('searchClear')) $('searchClear').hidden = !value;
  clearTimeout(state.searchTimer);
  if (!value) { resetSearch(); return; }
  state.searchTimer = setTimeout(() => performSearch(value), 240);
}

function onSeek(event) {
  const duration = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : state.duration;
  if (!duration) return;
  audio.currentTime = (Number(event.target.value) / 1000) * duration;
  updateProgress();
}


document.addEventListener('change', async (event) => {
  const input = event.target;
  if (!input || input.id !== 'playlistCoverInput') return;
  const file = input.files && input.files[0];
  if (!file) return;
  const allowed = ['image/jpeg', 'image/png', 'image/webp'];
  if (!allowed.includes(file.type) || file.size > 8 * 1024 * 1024) {
    toast('Выбери JPEG, PNG или WebP до 8 МБ');
    input.value = '';
    return;
  }
  const playlist = (state.me?.playlists || []).find((p) => String(p.id) === String(state.libPlaylist));
  if (!playlist) { toast('Плейлист не найден'); input.value = ''; return; }
  const form = new FormData();
  form.append('playlist', String(playlist.id));
  form.append('file', file, 'cover');
  toast('Проверяем и загружаем обложку…');
  try {
    const response = await fetch('api/playlists/cover', {
      method: 'POST', credentials: 'include', body: form,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || 'Не удалось загрузить обложку');
    playlist.cover = data.cover;
    renderLibrary();
    renderProfilePlaylists();
    toast('Обложка плейлиста обновлена');
  } catch (error) {
    toast(error.message || 'Ошибка загрузки обложки');
  } finally {
    input.value = '';
  }
});

const IOS_PRESS_SELECTOR = '.btn,.chip,.ntile,.icon-btn,.player-small,.player-mid,.player-play,.player-action,.mini-btn,.tabbar button,.segmented button,.sheet-action,.link-btn';
document.addEventListener('pointerdown', (event) => {
  const target = event.target.closest(IOS_PRESS_SELECTOR);
  if (target && !target.disabled) target.classList.add('is-pressed');
});
const clearIOSPress = () => {
  document.querySelectorAll('.is-pressed').forEach((el) => el.classList.remove('is-pressed'));
};
document.addEventListener('pointerup', clearIOSPress);
document.addEventListener('pointercancel', clearIOSPress);
window.addEventListener('blur', clearIOSPress);

document.addEventListener('click', (event) => {
  const iconButton = event.target.closest('[data-icon-button]');
  const icon = iconButton?.querySelector('[data-icon-lottie]') || event.target.closest('[data-icon-lottie]');
  if (icon && !icon.closest('.tabbar')) playIconAnimation(icon, false);

  const closer = event.target.closest('[data-close]');
  if (closer) {
    if (closer.dataset.close === 'sheet') closeSheet();
    return;
  }

  const go = event.target.closest('[data-go]');
  if (go) {
    haptic();
    if (go.dataset.libtab) {
      state.libTab = go.dataset.libtab;
      state.libPlaylist = null;
    }
    setView(go.dataset.go);
    return;
  }

  const setting = event.target.closest('[data-setting]');
  if (setting) { toggleSetting(setting.dataset.setting); return; }

  const stab = event.target.closest('[data-stab]');
  if (stab) { haptic(); setSettingsTab(Number(stab.dataset.stab)); return; }

  const libtab = event.target.closest('[data-libtab]');
  if (libtab) { haptic(); setLibTab(libtab.dataset.libtab); return; }

  const q = event.target.closest('[data-q]');
  if (q) { searchFor(q.dataset.q); return; }

  const mood = event.target.closest('[data-mood]');
  if (mood) {
    const item = MOODS[Number(mood.dataset.mood)];
    if (item) searchFor(item.q);
    return;
  }

  const playlistAdd = event.target.closest('[data-playlist-add]');
  if (playlistAdd) {
    haptic();
    addToPlaylist(playlistAdd.dataset.playlistAdd, state.sheetTrack);
    return;
  }

  const playlist = event.target.closest('[data-playlist]');
  if (playlist) { haptic(); openPlaylist(playlist.dataset.playlist); return; }

  const like = event.target.closest('[data-like]');
  if (like) {
    event.stopPropagation();
    toggleLike(trackById(like.dataset.like));
    return;
  }

  const more = event.target.closest('[data-more]');
  if (more) {
    event.stopPropagation();
    const track = trackById(more.dataset.more);
    if (track) openTrackActions(track);
    return;
  }

  const action = event.target.closest('[data-action]');
  if (action) { haptic(); handleAction(action.dataset.action); return; }

  const queueIndex = event.target.closest('[data-queue-index]');
  if (queueIndex) { playIndex(Number(queueIndex.dataset.queueIndex)); return; }

  const row = event.target.closest('.track[data-list]');
  if (row) {
    const list = state.lists[row.dataset.list];
    const track = list && list[Number(row.dataset.index)];
    if (track) playTrack(track, row.dataset.list, list, Number(row.dataset.index));
  }
});

document.addEventListener('error', (event) => {
  const image = event.target;
  if (image && image.matches && image.matches('.cover img')) {
    const cover = image.closest('.cover');
    image.remove();
    cover?.classList.remove('has-img');
  }
}, true);

document.addEventListener('submit', (event) => {
  if (event.target && event.target.id === 'plForm') {
    event.preventDefault();
    createPlaylist($('newPlInput')?.value);
  }
});

document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  if (state.sheetOpen) closeSheet();
  else if (state.playerOpen) closePlayer();
  else if (state.settingsOpen) closeSettings();
  else if (state.libPlaylist) { state.libPlaylist = null; renderLibrary(); }
  else if (state.view !== 'home') setView('home');
});

$('loginBtn')?.addEventListener('click', startLogin);
$('homeSettings')?.addEventListener('click', openSettings);
$('searchSettings')?.addEventListener('click', openSettings);
$('libSettings')?.addEventListener('click', openSettings);
$('profileSettings')?.addEventListener('click', openSettings);
$('homeAvatar')?.addEventListener('click', () => { haptic(); setView('profile'); });
$('waveBtn')?.addEventListener('click', () => playWave());
$('waveCard')?.addEventListener('click', () => playWave());
$('searchBtn')?.addEventListener('click', () => {
  haptic();
  setView('search');
  setTimeout(() => $('q')?.focus(), 260);
});
$('allMoods')?.addEventListener('click', () => { haptic(); setView('search'); });
$('libAdd')?.addEventListener('click', () => openNewPlaylist(null));
$('newPlaylistBtn')?.addEventListener('click', () => openNewPlaylist(null));
$('profileShare')?.addEventListener('click', shareApp);
$('profileLogout')?.addEventListener('click', doLogout);
$('refreshBoard')?.addEventListener('click', () => { haptic(); loadLeaderboard(true); });
$('aboutBtn')?.addEventListener('click', openAbout);
$('searchClear')?.addEventListener('click', resetSearch);
$('q')?.addEventListener('input', onSearchInput);
$('miniOpen')?.addEventListener('click', openPlayer);
$('miniPlay')?.addEventListener('click', togglePlay);
$('miniNext')?.addEventListener('click', () => nextTrack(false));
$('miniLike')?.addEventListener('click', () => { if (state.current) toggleLike(state.current); });
$('playerClose')?.addEventListener('click', closePlayer);
$('playerMore')?.addEventListener('click', () => { if (state.current) openTrackActions(state.current); });
$('playerPlay')?.addEventListener('click', togglePlay);
$('playerPrev')?.addEventListener('click', prevTrack);
$('playerNext')?.addEventListener('click', () => nextTrack(false));
$('playerShuffle')?.addEventListener('click', () => toggleSetting('shuffle'));
$('playerRepeat')?.addEventListener('click', cycleRepeatMode);
$('playerLike')?.addEventListener('click', () => { if (state.current) toggleLike(state.current); });
$('playerLyrics')?.addEventListener('click', () => openLyrics(state.current));
$('playerAdd')?.addEventListener('click', () => openAddToPlaylist(state.current));
$('playerShare')?.addEventListener('click', () => openShare(state.current));
$('seek')?.addEventListener('input', onSeek);
$('sheetClose')?.addEventListener('click', closeSheet);
$('settingsBack')?.addEventListener('click', closeSettings);

(function wireSettingsSwipe() {
  const viewport = qs('.settings-viewport');
  if (!viewport) return;
  let startX = 0;
  let startY = 0;
  let drag = false;
  viewport.addEventListener('touchstart', (event) => {
    const touch = event.touches[0];
    startX = touch.clientX;
    startY = touch.clientY;
    drag = false;
  }, { passive: true });
  viewport.addEventListener('touchmove', (event) => {
    const touch = event.touches[0];
    if (Math.abs(touch.clientX - startX) > Math.abs(touch.clientY - startY) + 8) drag = true;
  }, { passive: true });
  viewport.addEventListener('touchend', (event) => {
    if (!drag) return;
    const touch = event.changedTouches[0];
    const dx = touch.clientX - startX;
    if (Math.abs(dx) > 55) setSettingsTab(state.settingsTab + (dx < 0 ? 1 : -1));
  });
})();

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    flushListen();
    crystalCtl?.pause?.();
  } else {
    pauseScreenLottie();
    crystalWake();
  }
});

window.addEventListener('pagehide', flushListen);
window.addEventListener('scroll', updateTopScrolled, { passive: true });
window.addEventListener('resize', updateTopScrolled, { passive: true });

setInterval(() => {
  if (!audio.paused && state.current) {
    pingListen(15);
    state.listenedSince = Date.now();
  }
}, 15000);

function renderCrystalMesh(rotationX = 0, rotationY = 0) {
  const canvas = $('heroCrystalMesh');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  const size = canvas.width;
  const center = size / 2;
  const dark = document.documentElement.dataset.theme !== 'light';
  const vertices = [[0, 1.28, 0], [0, -1.28, 0]];
  for (let i = 0; i < 8; i++) {
    const a = (Math.PI * 2 * i / 8) + Math.PI / 8;
    vertices.push([Math.cos(a) * 0.94, Math.sin(i * 2.399) * 0.10, Math.sin(a) * 0.94]);
  }
  const faces = [];
  for (let i = 0; i < 8; i++) {
    const a = 2 + i, b = 2 + ((i + 1) % 8);
    faces.push([0, a, b], [1, b, a]);
  }
  const sx = Math.sin(rotationX), cx = Math.cos(rotationX);
  const sy = Math.sin(rotationY), cy = Math.cos(rotationY);
  const projected = vertices.map(([x, y, z]) => {
    const y1 = y * cx - z * sx;
    const z1 = y * sx + z * cx;
    const x2 = x * cy + z1 * sy;
    const z2 = -x * sy + z1 * cy;
    const perspective = 3.35 / (3.7 - z2);
    return { x: center + x2 * perspective * 74, y: center - y1 * perspective * 74, z: z2 };
  });
  const rendered = faces.map((face) => {
    const [a, b, c] = face.map((n) => projected[n]);
    const ux = b.x - a.x, uy = b.y - a.y, uz = b.z - a.z;
    const vx = c.x - a.x, vy = c.y - a.y, vz = c.z - a.z;
    let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
    const length = Math.hypot(nx, ny, nz) || 1;
    nx /= length; ny /= length; nz /= length;
    const light = Math.max(0, nx * -0.35 + ny * 0.55 + nz * 0.76);
    return { points: [a, b, c], depth: (a.z + b.z + c.z) / 3, light };
  }).sort((a, b) => a.depth - b.depth);
  ctx.clearRect(0, 0, size, size);
  ctx.save();
  ctx.lineJoin = 'round';
  for (const face of rendered) {
    const [a, b, c] = face.points;
    const tone = Math.round(150 + face.light * 84);
    const gradient = ctx.createLinearGradient(a.x, a.y, c.x, c.y);
    if (dark) {
      gradient.addColorStop(0, 'rgba(248,250,253,' + (0.58 + face.light * 0.34) + ')');
      gradient.addColorStop(0.5, 'rgba(' + tone + ',' + (tone + 5) + ',' + (tone + 14) + ',0.9)');
      gradient.addColorStop(1, 'rgba(38,44,54,0.94)');
    } else {
      gradient.addColorStop(0, 'rgba(255,255,255,0.98)');
      gradient.addColorStop(0.55, 'rgba(' + (tone - 20) + ',' + (tone - 14) + ',' + (tone - 4) + ',0.95)');
      gradient.addColorStop(1, 'rgba(74,82,94,0.9)');
    }
    ctx.beginPath();
    ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.lineTo(c.x, c.y); ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();
    ctx.strokeStyle = dark ? 'rgba(246,249,255,0.68)' : 'rgba(255,255,255,0.94)';
    ctx.lineWidth = 1.35;
    ctx.stroke();
  }
  ctx.restore();
}

let crystalCtl = null;

function crystalWake() {
  if (crystalCtl) crystalCtl.wake();
  else renderCrystalMesh();
}

function setupCrystalControl() {
  const wrap = qs('.crystal-wrap');
  if (!wrap) return;
  if (wrap.dataset.dragReady === '1') { crystalCtl?.wake?.(); return; }
  wrap.dataset.dragReady = '1';
  let x = -0.12, y = 0, vx = 0, vy = 0, active = false, raf = 0, lastX = 0, lastY = 0, lastTime = 0;
  const render = () => renderCrystalMesh(x, y);
  const canAnimate = () => state.settings.anim && !REDUCED && !document.hidden;
  const isVisible = () => {
    if (!document.contains(wrap)) return false;
    const screen = wrap.closest('.screen');
    return (!screen || screen.classList.contains('on')) && wrap.getClientRects().length > 0;
  };
  const stop = () => {
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    lastTime = 0;
  };
  const frame = (ts) => {
    raf = 0;
    if (active || !isVisible()) { lastTime = 0; return; }
    const dt = lastTime ? Math.min(64, Math.max(1, ts - lastTime)) : 16;
    lastTime = ts;
    let spinning = false;
    if (Math.abs(vx) + Math.abs(vy) > 0.00015) {
      x += vx * dt / 16;
      y += vy * dt / 16;
      vx *= 0.94;
      vy *= 0.94;
      spinning = true;
    } else {
      vx = 0;
      vy = 0;
      if (canAnimate()) {
        y += dt * 0.00018;
        spinning = true;
      }
    }
    render();
    if (spinning && isVisible()) raf = requestAnimationFrame(frame);
    else lastTime = 0;
  };
  const schedule = () => {
    if (active || raf || !isVisible()) return;
    if (!canAnimate() && Math.abs(vx) + Math.abs(vy) <= 0.00015) return;
    lastTime = 0;
    raf = requestAnimationFrame(frame);
  };
  wrap.addEventListener('pointerdown', (event) => {
    active = true;
    stop();
    vx = 0; vy = 0;
    lastX = event.clientX; lastY = event.clientY;
    wrap.classList.add('dragging');
    try { wrap.setPointerCapture(event.pointerId); } catch {}
  });
  wrap.addEventListener('pointermove', (event) => {
    if (!active) return;
    const dx = event.clientX - lastX, dy = event.clientY - lastY;
    lastX = event.clientX; lastY = event.clientY;
    y += dx * 0.012;
    x = Math.max(-1.25, Math.min(1.25, x - dy * 0.012));
    vx = dx * 0.0007;
    vy = -dy * 0.0007;
    render();
  });
  const release = () => {
    if (!active) return;
    active = false;
    wrap.classList.remove('dragging');
    schedule();
  };
  wrap.addEventListener('pointerup', release);
  wrap.addEventListener('pointercancel', release);
  wrap.addEventListener('lostpointercapture', release);
  crystalCtl = {
    render,
    wake() {
      render();
      schedule();
    },
    pause: stop,
  };
  render();
  schedule();
}

async function boot() {
  applySettings();
  mountIconLotties(document);
  setupCrystalControl();
  initTelegram();
  renderSearchChips();
  loadConfig();
  await authenticate();
  updateBackButton();
}

boot();
