'use strict';
// Photocloud UI. Данные с сервера попадают в DOM только через textContent / атрибуты —
// никакого innerHTML с данными.

const $ = (id) => document.getElementById(id);

// Цвет строки браузера = цвет шапки. Встроенные браузеры (Telegram и т. п.) не понимают theme-color
// с media="(prefers-color-scheme…)" и оставляют строку прозрачной — ставим один тег без media
// с текущим цветом темы и меняем его, если тема переключилась.
(function themeColor() {
  const dark = window.matchMedia && matchMedia('(prefers-color-scheme: dark)');
  const set = () => {
    const c = dark && dark.matches ? '#111214' : '#f6f5f2';
    document.querySelectorAll('meta[name="theme-color"]').forEach((m) => m.remove());
    const m = document.createElement('meta'); m.name = 'theme-color'; m.content = c; document.head.append(m);
  };
  set();
  if (dark && dark.addEventListener) dark.addEventListener('change', set);
})();
const MONTHS = ['Январь','Февраль','Март','Апрель','Май','Июнь','Июль','Август','Сентябрь','Октябрь','Ноябрь','Декабрь'];
const MONTHS_SHORT = ['янв','фев','мар','апр','май','июн','июл','авг','сен','окт','ноя','дек'];
const HEAD_H = 46;          // высота заголовка месяца, px
const BUFFER = 1.2;         // сколько экранов рендерим сверху/снизу
const F_VIDEO = 1, F_TAKEN = 2, F_NAME = 4, F_NOPLAY = 8, F_LIVE = 16, F_FOLDER = 32;
// /hidden — та же галерея, но только скрытые фото (тем, кто может скрывать; сервер отдаёт их
// только из папок пользователя)
const HID = location.pathname === '/hidden';
// /starred — избранное пользователя (у каждого своё)
const STARRED = location.pathname === '/starred';
const HQ = HID ? '?hidden=1' : STARRED ? '?starred=1' : '';

const st = {
  me: null,
  baseLib: null, pendingItems: [], pendingKey: '', pendingSeq: 0,
  lib: null,          // {v, folders, photos:[[id, fidx, name, date, mtime, sizeKB, flags]]}
  children: null, totals: null, cover: null, folderIdx: null, parent: null,
  folder: '', sort: 'new', rec: true,
  list: [],           // текущий отсортированный список
  pc: 'unknown', pollTimer: 0, newVersion: null,
};
const Z = { cols: 3, pinch: null, wheel: 0, sizes: { s: 240, t: 400, m: 900 } };
const L = { rows: [], height: 0, tileH: 0, gap: 3, rendered: new Map(), lastY: 0, idleT: 0, fast: false, calmUntil: 0 };

function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (_) { return null; } }
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

async function api(path, opts = {}) {
  const init = { credentials: 'same-origin', cache: opts.cache || 'no-store', headers: {} };
  if (opts.timeout && window.AbortSignal && AbortSignal.timeout) init.signal = AbortSignal.timeout(opts.timeout);
  if (opts.poll) init.headers['X-Poll'] = '1';     // фоновый опрос: сессию не продлевает
  if (opts.method && opts.method !== 'GET') {
    init.method = opts.method;
    init.headers['X-Requested-With'] = 'photocloud';
    if (opts.body !== undefined) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(opts.body); }
  }
  const r = await fetch(path, init);
  if (r.status === 401 && !opts.allow401) { showLogin(); throw new Error('auth'); }
  return r;
}

// ================================================================== вход

const LOGIN_ERRORS = {
  'google': 'Не удалось войти через Google, попробуй ещё раз',
  'google-denied': 'Этот Google-аккаунт не привязан ни к одному пользователю',
  'google-cancel': 'Вход через Google отменён',
  'yandex': 'Не удалось войти через Яндекс ID, попробуй ещё раз',
  'yandex-denied': 'Этот аккаунт Яндекса не привязан ни к одному пользователю',
  'yandex-cancel': 'Вход через Яндекс ID отменён',
  'locked': 'Слишком много попыток входа, подожди 15 минут',
};

async function showLogin(msg) {
  $('up-modal').hidden = true;
  UP.abort?.abort();
  UP.files = [];
  UP.folderEdited = false;
  $('up-selected').replaceChildren();
  $('up-pending').replaceChildren();
  $('up-history').open = false;
  $('mark-panel').close('cancel');
  $('albums-panel').close(); $('album-links').replaceChildren();
  stopPoll(); closeViewer(true); $('pk-offer').hidden = true; PK.auto = false;
  $('main').hidden = true; $('login').hidden = false;
  $('login-form').hidden = false; $('tfa-form').hidden = true;
  $('lerr').textContent = msg || '';
  try { const r = await fetch('/api/auth/providers', { cache: 'no-store' }); const p = await r.json(); $('lgoogle').hidden = !p.google; $('lyandex').hidden = !p.yandex; googleHref(); } catch (_) {}
  pkLoginPrep();
  setTimeout(() => $('lu').focus(), 0);
}

// ---- вход по ключу (passkey, WebAuthn)
const PK_OK = !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);
const b64u = { dec: (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((s.length + 3) % 4)), (c) => c.charCodeAt(0)).buffer,
  enc: (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '') };
function pkCred(c) {      // ответ устройства -> JSON для сервера
  const r = c.response, o = { id: c.id, rawId: b64u.enc(c.rawId), type: c.type, response: { clientDataJSON: b64u.enc(r.clientDataJSON) },
    authenticatorAttachment: c.authenticatorAttachment || undefined, clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {} };
  if (r.attestationObject) { o.response.attestationObject = b64u.enc(r.attestationObject); if (r.getTransports) o.response.transports = r.getTransports(); }
  if (r.authenticatorData) { o.response.authenticatorData = b64u.enc(r.authenticatorData); o.response.signature = b64u.enc(r.signature);
    if (r.userHandle) o.response.userHandle = b64u.enc(r.userHandle); }
  return o;
}
// Safari (iPhone) разрешает ключ только сразу после нажатия: если перед вызовом ключа ждать ответа
// сервера, он отказывает. Поэтому вызов от сервера (challenge) готовим заранее, пока открыт вход.
const PK_NATIVE = !!window.PhotoCloudLogin;
$('lkey').hidden = !(PK_OK || PK_NATIVE);
const PK_WEBVIEW = PK_NATIVE || /Android.*; wv\)/i.test(navigator.userAgent);
const PK = { busy: false, login: null, at: 0, reg: null, cond: null, auto: false };
// на этом устройстве уже входили по ключу (или создали его) — при входе предлагаем ключ сразу.
// Значение — «Запомнить вход» с того раза: окно ключа появится раньше, чем успеешь нажать галочку.
const PK_HAS = 'pc.pk';
const pkHas = () => { try { return localStorage.getItem(PK_HAS); } catch (_) { return null; } };
const pkSet = (v) => { try { if (v) localStorage.setItem(PK_HAS, v); else localStorage.removeItem(PK_HAS); } catch (_) {} };
const pkStopCond = () => { if (PK.cond) { PK.cond.abort(); PK.cond = null; } };
function pkPrepOpts(opt) {
  opt.challenge = b64u.dec(opt.challenge);
  if (opt.user) opt.user.id = b64u.dec(opt.user.id);
  for (const k of ['allowCredentials', 'excludeCredentials']) if (opt[k]) opt[k] = opt[k].map((c) => ({ ...c, id: b64u.dec(c.id) }));
  return opt;
}
function pkLoginPrep(auto = true) {
  if (PK_WEBVIEW && PK.pending) return PK.pending;
  const task = pkFetchLogin(auto);
  if (!PK_WEBVIEW) return task;
  PK.pending = task.finally(() => { PK.pending = null; });
  return PK.pending;
}
async function pkFetchLogin(auto) {
  pkStopCond();                // новый вызов от сервера — старый (в подсказке поля) уже не подойдёт
  PK.login = null;
  if (!(PK_OK || PK_NATIVE) || $('login').hidden) return;
  try {
    const o = await api('/api/passkey/login/options', { method: 'POST', body: {}, allow401: true });
    if (o.ok) { PK.login = PK_NATIVE ? await o.json() : pkPrepOpts(await o.json()); PK.at = Date.now(); }
  } catch (_) {}
  if (auto && !PK_WEBVIEW) pkAuto();
}

// Без нажатия: 1) ключ на устройстве есть — сразу окно ключа (раз за показ входа; Safari на
// iPhone без нажатия не даёт — тогда тихо дальше); 2) ключ — в подсказке поля «Логин»
// (на iPhone — над клавиатурой), если браузер так умеет.
async function pkAuto() {
  if (!PK.login || $('login').hidden || PK.cond) return;
  const has = pkHas();
  if (has && !PK.auto) {
    PK.auto = true;
    const opt = PK.login; PK.login = null;
    let cred = null;
    try { cred = await navigator.credentials.get({ publicKey: opt }); } catch (_) {}   // отменили — без ошибки
    if (cred) { pkFinish(cred, has === 'r'); return; }
    pkLoginPrep(); return;
  }
  let ok = false;
  try { ok = !!(PublicKeyCredential.isConditionalMediationAvailable && await PublicKeyCredential.isConditionalMediationAvailable()); } catch (_) {}
  if (!ok || !PK.login || PK.cond) return;
  const ctl = new AbortController(); PK.cond = ctl;
  let cred = null;
  try { cred = await navigator.credentials.get({ publicKey: PK.login, mediation: 'conditional', signal: ctl.signal }); } catch (_) {}
  if (PK.cond === ctl) PK.cond = null;
  if (cred) { PK.login = null; pkFinish(cred, $('lr').checked); }
}

function pkNativeLogin(options) {
  return new Promise((resolve, reject) => {
    const bridge = window.PhotoCloudLogin;
    const timeout = setTimeout(() => done('Timeout'), 120000);
    function done(value) {
      clearTimeout(timeout);
      bridge.onmessage = null;
      try {
        const result = JSON.parse(value);
        if (!result?.response?.signature) throw Error();
        resolve(result);
      } catch (_) {
        reject(new Error(/^[A-Za-z0-9_]{1,90}$/.test(value) ? value : 'InvalidResponse'));
      }
    }
    bridge.onmessage = event => done(event.data);
    try { bridge.postMessage(JSON.stringify(options)); } catch (_) { done('BridgeUnavailable'); }
  });
}
async function pkFinish(cred, remember, native = false) {
  const btn = $('lkey'); btn.disabled = true; $('lerr').textContent = '';
  try {
    const r = await api('/api/passkey/login', { method: 'POST', body: { credential: native ? cred : pkCred(cred), r: remember }, allow401: true });
    if (r.ok) { pkSet(remember ? 'r' : '1'); await enter(); return; }
    if (r.status !== 429) pkSet(null);           // ключ удалили — больше не предлагаем сразу
    $('lerr').textContent = r.status === 429 ? 'Слишком много попыток, подожди 15 минут'
      : 'Этот ключ не подошёл (возможно, его удалил администратор)';
    pkLoginPrep();
  } catch (_) { $('lerr').textContent = 'Сервер недоступен'; }
  finally { btn.disabled = false; }
}
const pkFresh = () => PK.login && Date.now() - PK.at < 4 * 60 * 1000;   // сервер помнит вызов 5 минут
document.addEventListener('visibilitychange', () => { if (!PK.busy && !document.hidden && !$('login').hidden && !pkFresh()) pkLoginPrep(); });
$('lkey').addEventListener('click', async () => {
  if (PK.busy) return;
  PK.busy = true;
  try { await pkManualLogin(); } finally { PK.busy = false; $('lkey').disabled = false; }
});
async function pkManualLogin() {
  const btn = $('lkey'); $('lerr').textContent = '';
  if (!pkFresh()) {
    // вызов не готов (сеть) — получить и попросить нажать ещё раз: так Safari не откажет
    btn.disabled = true; await pkLoginPrep(false); btn.disabled = false;
    if (!PK.login) { $('lerr').textContent = 'Вход по ключу сейчас недоступен'; return; }
    if (/iPhone|iPad|Macintosh/.test(navigator.userAgent) && 'ontouchend' in document) { $('lerr').textContent = 'Нажми «Войти по ключу» ещё раз'; return; }
  }
  pkStopCond();                                                              // ключ в подсказке поля — убрать
  btn.disabled = true;
  const opt = PK.login; PK.login = null;
  if (PK_NATIVE) {
    try { await pkFinish(await pkNativeLogin(opt), $('lr').checked, true); }
    catch (e) {
      $('lerr').textContent = e.message === 'GetCredentialCancellationException' ? 'Вход отменён'
        : 'Android не вернул ключ (' + e.message + ')';
      await pkLoginPrep(false);
    }
    return;
  }
  let cred;
  try { cred = await navigator.credentials.get({ publicKey: opt }); }        // первым делом — сразу после нажатия
  catch (e) {
    $('lerr').textContent = e && e.name === 'NotAllowedError' ? 'Вход по ключу отменён (или на этом устройстве нет ключа для сайта)'
      : 'Вход по ключу не удался' + (e && e.name ? ` (${e.name})` : '');
    if (PK_WEBVIEW && e?.name === 'NotReadableError') {
      const detail = String(e.message || '').slice(0, 250);
      $('lerr').textContent = 'Android не смог прочитать ключ (NotReadableError). ' + detail;
    }
    await pkLoginPrep(false); return;
  }
  await pkFinish(cred, $('lr').checked);
}

// предложение админа создать ключ на этом устройстве — после входа
function pkOffer() {
  if (!PK_OK || !st.me || !st.me.passkey_offer || sessionStorageGet('pk-later')) return;
  $('pk-err').textContent = ''; $('pk-offer').hidden = false;
  pkRegPrep();
}
async function pkRegPrep() {          // как и со входом: всё от сервера — заранее, до нажатия «Создать ключ»
  PK.reg = null;
  try {
    const o = await api('/api/passkey/register/options', { method: 'POST', body: {} });
    const j = await o.json();
    if (o.ok) PK.reg = { opt: pkPrepOpts(j.options), ticket: j.ticket, at: Date.now() };
    else $('pk-err').textContent = j.error || ('Ошибка ' + o.status);
  } catch (_) { $('pk-err').textContent = 'Сервер недоступен'; }
}
function sessionStorageGet(k) { try { return sessionStorage.getItem(k); } catch (_) { return null; } }
$('pk-later').addEventListener('click', () => { try { sessionStorage.setItem('pk-later', '1'); } catch (_) {} $('pk-offer').hidden = true; });
$('pk-create').addEventListener('click', async () => {
  const btn = $('pk-create'); $('pk-err').textContent = '';
  if (!PK.reg || Date.now() - PK.reg.at > 4 * 60 * 1000) {
    btn.disabled = true; await pkRegPrep(); btn.disabled = false;
    if (PK.reg) $('pk-err').textContent = 'Готово — нажми «Создать ключ» ещё раз';
    return;
  }
  const { opt, ticket } = PK.reg; PK.reg = null;
  let cred;
  try { cred = await navigator.credentials.create({ publicKey: opt }); }      // сразу после нажатия
  catch (e) {
    $('pk-err').textContent = e && e.name === 'InvalidStateError' ? 'На этом устройстве ключ уже есть'
      : e && e.name === 'NotAllowedError' ? 'Создание ключа отменено' : 'Не удалось создать ключ' + (e && e.name ? ` (${e.name})` : '');
    pkRegPrep(); return;
  }
  btn.disabled = true;
  try {
    const name = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || '';
    const r = await api('/api/passkey/register', { method: 'POST', body: { ticket, credential: pkCred(cred), name } });
    const k = await r.json().catch(() => ({}));
    if (!r.ok) { $('pk-err').textContent = k.error || ('Ошибка ' + r.status); pkRegPrep(); return; }
    st.me.passkey_offer = false; $('pk-offer').hidden = true;
    if (!pkHas()) pkSet('1');
    banner('Ключ входа создан — в следующий раз он предложится сам');
    setTimeout(() => { if (/^Ключ входа создан/.test($('banner-text').textContent)) banner(null); }, 5000);
  } catch (_) { $('pk-err').textContent = 'Сервер недоступен'; }
  finally { btn.disabled = false; }
});

// «Запомнить вход» действует и на вход через Google
const googleHref = () => {
  const q = $('lr').checked ? '?r=1' : '';
  $('lgoogle').href = '/auth/google' + q; $('lyandex').href = '/auth/yandex' + q;
};
$('lr').addEventListener('change', googleHref);

$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = $('lbtn'); btn.disabled = true; $('lerr').textContent = '';
  try {
    const r = await api('/api/login', { method: 'POST', body: { u: $('lu').value.trim(), p: $('lp').value, r: $('lr').checked }, allow401: true });
    if (r.ok) {
      $('lp').value = '';
      const j = await r.json().catch(() => ({}));
      if (j.need === 'totp') { showTfaStep(); return; }
      await enter(); return;
    }
    if (r.status === 429) {
      const j = await r.json().catch(() => ({}));
      $('lerr').textContent = `Слишком много попыток. Подожди ${Math.ceil((j.retry || 900) / 60)} мин.`;
    } else if (r.status === 401) $('lerr').textContent = 'Неверный логин или пароль';
    else $('lerr').textContent = 'Ошибка входа (' + r.status + ')';
  } catch (_) { $('lerr').textContent = 'Сервер недоступен'; }
  finally { btn.disabled = false; }
});

// второй шаг входа
async function showTfaStep(msg) {
  $('main').hidden = true; $('login').hidden = false;
  $('login-form').hidden = true; $('tfa-form').hidden = false;
  $('tc').value = ''; $('terr').textContent = msg || ''; $('tsetup').hidden = true;
  $('thint').textContent = 'Введи 6 цифр из приложения-аутентификатора.';
  // админ включил двухфакторный вход, а приложение ещё не настроено — показать QR-код и ключ
  try {
    const r = await fetch('/api/login/2fa', { credentials: 'same-origin', cache: 'no-store' });
    const j = await r.json().catch(() => ({}));
    if (r.status === 401) { showLogin('Время на ввод кода вышло — войди заново'); return; }
    if (j.need === 'setup') {
      $('thint').textContent = 'Администратор включил двухфакторный вход. Добавь аккаунт в приложение '
        + '(Google Authenticator, Яндекс Ключ…): отсканируй QR-код или введи ключ вручную — и введи 6 цифр, которые оно покажет.';
      $('tqr').hidden = !j.qr; if (j.qr) $('tqr').src = j.qr;
      $('tkey').textContent = j.secret.replace(/(.{4})/g, '$1 ').trim();
      $('tsetup').hidden = false;
    }
  } catch (_) {}
  setTimeout(() => $('tc').focus(), 0);
}
$('tback').addEventListener('click', () => showLogin());
$('tfa-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = $('tbtn'); btn.disabled = true; $('terr').textContent = '';
  try {
    const r = await api('/api/login/2fa', { method: 'POST', body: { code: $('tc').value }, allow401: true });
    const j = await r.json().catch(() => ({}));
    if (r.ok) {
      $('tc').value = '';
      await enter();
      return;
    }
    if (r.status === 429) $('terr').textContent = `Слишком много попыток. Подожди ${Math.ceil((j.retry || 900) / 60)} мин.`;
    else if (j.error === 'expired') showLogin('Время на ввод кода вышло — войди заново');
    else $('terr').textContent = j.left ? `Код не подошёл (осталось попыток: ${j.left})` : 'Код не подошёл — войди заново';
    if (j.error === 'code' && !j.left) setTimeout(() => showLogin(), 1500);
  } catch (_) { $('terr').textContent = 'Сервер недоступен'; }
  finally { btn.disabled = false; }
});

$('logout').addEventListener('click', async () => {
  try { await api('/api/logout', { method: 'POST' }); } catch (_) {}
  st.lib = st.baseLib = null; st.pendingItems = []; st.pendingKey = ''; st.pendingSeq++; clearGrid(); $('folders').replaceChildren(); hideMenu();
  showLogin(); PK.auto = true;          // вышел сам — окно ключа сразу не открываем (кнопка и подсказка остаются)
});

async function enter() {
  let err = null;
  const m = location.hash.match(/^#err=([a-z-]+)$/);
  if (m) { err = LOGIN_ERRORS[m[1]] || 'Ошибка входа'; history.replaceState(null, '', location.pathname); }
  // список файлов запрашиваем сразу, параллельно с проверкой входа — на медленном канале
  // это экономит пару «туда-обратно» до первых эскизов
  st.libPromise = fetch('/api/library' + HQ, { credentials: 'same-origin', cache: 'no-cache' }).catch(() => null);
  const r = await api('/api/me', { allow401: true });
  if (r.status === 401) { st.libPromise = null; showLogin(err); return; }
  const me = await r.json(); st.me = me;
  st.lib = st.baseLib = null; st.pendingItems = []; st.pendingKey = ''; st.pendingSeq++;
  if (me.name) { $('title').textContent = me.name; document.title = me.name; }
  if (me.sizes) Z.sizes = me.sizes;
  $('phone-nav').hidden = !window.PhotoCloudApp;
  $('nav-sync').hidden = me.role !== 'admin';
  $('admin-link').hidden = me.role !== 'admin';
  $('up-button').hidden = me.role !== 'admin';
  $('menu-hidden').hidden = HID;
  $('menu-starred').hidden = STARRED || HID || me.role !== 'admin';
  $('menu-all').hidden = !HID && !STARRED;
  // «Удалить окончательно» доступно админу в основной галерее и на /hidden.
  // Сервер ставит пометку; физическое удаление делает клиент ПК.
  $('sel-hide').hidden = HID; $('sel-show').hidden = !HID; $('sel-del').hidden = STARRED || !me.can_delete;
  const canCurate = me.role === 'admin';
  $('sel-group').hidden = HID || !canCurate;
  $('sel-star').hidden = HID || STARRED || !canCurate;
  $('sel-unstar').hidden = !STARRED || !canCurate;
  $('v-star').hidden = HID || !canCurate;
  if (HID || STARRED) {
    document.title = (HID ? 'Скрытые — ' : 'Избранное — ') + (me.name || 'Галерея');
    // название сайта в шапке ведёт на основную страницу
    const brand = document.querySelector('.top .brand'); brand.href = '/'; brand.title = 'В галерею';
  }
  loadStars();
  if (HID && me.can_delete) loadMarks();
  pkOffer();
  $('login').hidden = true; $('main').hidden = false;
  readRoute(); initZoom();
  poll();
  const early = await st.libPromise; st.libPromise = null;
  // Если ранний запрос не удался, пробуем снова сразу, не дожидаясь опроса статуса.
  if (!st.lib) {
    try { await loadLibrary(early && early.ok ? early : undefined); }
    catch (e) { if (e.message === 'auth') throw e; }
  }
}

// Подтверждённые загрузки из Restored показываем обычными плитками в целевых папках.
const isPendingId = id => typeof id === 'string' && id.startsWith('upload:');
const pendingUrl = (ph, kind) => '/api/upload/' + encodeURIComponent(ph[0].slice(7)) + '/' + kind;
const PENDING_VIDEO = /\.(mp4|mov|m4v|3gp|webm|mts|m2ts|avi|mpg|mpeg|vob)$/i;
const PENDING_PLAYABLE = /\.(mp4|mov|m4v|3gp|webm)$/i;

function mergePending(base, items) {
  if (!items.length) return base;
  const folders = base.folders.slice(), folderIds = new Map(folders.map((f, i) => [f, i]));
  const ensureFolder = path => {
    if (folderIds.has(path)) return folderIds.get(path);
    const cut = path.lastIndexOf('/');
    if (cut >= 0) ensureFolder(path.slice(0, cut));
    const i = folders.length; folders.push(path); folderIds.set(path, i); return i;
  };
  // Если ПК уже перенёс файл и индекс его увидел, временная копия не нужна.
  const key = (folder, name, size, mtime) => JSON.stringify([folder.toLowerCase(), name.toLowerCase(), size, mtime]);
  const indexed = new Set(base.photos.map(p => key(base.folders[p[1]], p[2], p[5], p[4])));
  const added = [], live = {...base.live}, grp = {...base.grp}, cov = new Set(base.cov || []);
  for (const item of items) {
    if (!item.id || !item.name || !Number.isFinite(item.mtime) || !Number.isFinite(item.size)) continue;
    if (HID ? !(item.hidden || item.delete_at)
      : item.hidden_here || item.delete_at || (STARRED && !item.starred)) continue;
    const folder = item.folder || '', mtime = Math.floor(item.mtime), size = Math.ceil(item.size / 1024);
    // A name/size/mtime collision is not proof of identical contents.
    // The server removes the pending entry only after a verified transfer.
    const video = PENDING_VIDEO.test(item.name);
    let flags = video ? F_VIDEO | (PENDING_PLAYABLE.test(item.name) ? 0 : F_NOPLAY) : 0;
    let date = mtime;
    // IMG_20261121_123456 и аналогичные имена: дата съёмки, а не день загрузки.
    const m = item.name.match(/(?:^|[^0-9])((?:19|20)\d{2})[-_]?([01]\d)[-_]?([0-3]\d)(?:[T _-]?([0-2]\d)[-:]?([0-5]\d)[-:]?([0-5]\d))?(?!\d)/);
    if (m) {
      const y = +m[1], mo = +m[2], d = +m[3], h = +(m[4] || 0), mi = +(m[5] || 0), se = +(m[6] || 0);
      const t = new Date(y, mo - 1, d, h, mi, se);
      if (t.getFullYear() === y && t.getMonth() === mo - 1 && t.getDate() === d && h < 24) {
        date = Math.floor(t.getTime() / 1000); flags |= F_NAME;
      }
    }
    if (Number.isFinite(item.date) && Number.isInteger(item.flags)) { date = item.date; flags = item.flags; }
    if (item.live) {
      live['upload:' + item.id] = item.live;
      if (flags & F_VIDEO) continue;
    }
    const id = 'upload:' + item.id;
    if (item.group) grp[id] = item.group;
    if (item.cover) cov.add(id);
    added.push([id, ensureFolder(folder), item.name, date, mtime, size, flags]);
  }
  if (!added.length) return base;
  return { ...base, folders, live, grp, cov, photos: [...base.photos, ...added].sort((a,b) => b[3] - a[3]) };
}

async function refreshPendingGallery() {
  if (UP.busy) return;
  if (!st.baseLib || st.me?.role !== 'admin' || $('main').hidden || !$('viewer').hidden || SEL.on) return;
  const seq = ++st.pendingSeq;
  try {
    const r = await api('/api/upload/list', {poll: true, timeout: 15000});
    if (!r.ok) return;
    const data = await r.json();
    if (UP.busy || seq !== st.pendingSeq || !st.baseLib || $('main').hidden || !$('viewer').hidden || SEL.on) return;
    const items = data.items || [];
    const key = JSON.stringify(items.map(x => [x.id,x.sha,x.folder,x.name,x.size,x.mtime,x.date,x.flags,x.live,x.info_ready,x.delete_at,x.hidden,x.hidden_here,x.starred,x.group,x.cover]));
    if (key === st.pendingKey) return;
    const place = keepPlace();
    st.pendingItems = items; st.pendingKey = key;
    for (const id of [...MARK.ids]) if (isPendingId(id)) MARK.ids.delete(id);
    for (const id of [...STAR.ids]) if (isPendingId(id)) STAR.ids.delete(id);
    for (const item of items) {
      if (item.delete_at) MARK.ids.add('upload:' + item.id);
      if (item.starred) STAR.ids.add('upload:' + item.id);
    }
    installLibrary(mergePending(st.baseLib, items));
    restorePlace(place);
  } catch (_) {}
}

// ---------------------------------------------------------------- загрузка новых фото/видео в Restored через очередь ПК
const UP = { files: [], busy: false, abort: null, activeId: null, depth: 0, done: 0,
  available: false, offlineMessage: 'Проверяем доступность компьютера…', folderEdited: false };
const UP_EXT = new Set(['jpg','jpeg','png','webp','gif','bmp','tif','tiff','heic','heif','dng',
  'mp4','mov','m4v','3gp','webm','mts','m2ts','avi','mpg','mpeg','vob']);
const upMedia = file => UP_EXT.has(file.name.split('.').pop().toLowerCase());
function upSafeName(name) {
  return typeof name === 'string' && name.length > 0 && name.length <= 200
    && !/[\\/:*?"<>|\u0000-\u001f]/.test(name) && !/[. ]$/.test(name);
}

let uploadStep = 0;
function renderUploadStep() {
  const result = !$('up-result').hidden;
  const step = UP.busy ? 3 : result ? 4 : UP.files.length ? uploadStep : 0;
  const dialog = document.querySelector('.up-dialog');
  if (dialog.dataset.step !== String(step)) {
    dialog.dataset.step = step;
    dialog.scrollTop = 0;
  }
  $('up-title').textContent = ['Выберите фото и видео','Куда загрузить?','Подтвердите загрузку','Загрузка','Результат'][step];
  document.querySelector('.up-pick').hidden = step !== 0;
  document.querySelector('.up-field').hidden = step !== 1;
  $('up-selected').hidden = step !== 0 && step !== 2;
  $('up-history').hidden = step !== 0 && step !== 4;
  $('up-back').hidden = step !== 1 && step !== 2;
  $('up-next').hidden = step > 1 || !UP.files.length;
  $('up-next').textContent = step === 0 ? 'Выбрать папку · ' + UP.files.length : 'Далее';
  $('up-next').disabled = step === 1 && !UP.available;
  $('up-review').hidden = step !== 2;
  if (step === 2) $('up-review').textContent = 'Файлов: ' + UP.files.length + ' · ' +
    upByteSize(UP.files.reduce((sum, f) => sum + f.size, 0)) + ' → ' + ($('up-folder').value || 'Корень галереи');
  $('up-submit').hidden = step !== 2;
}
$('up-next').onclick = () => {
  if (uploadStep === 1) UP.folderEdited = true;
  uploadStep = Math.min(2, uploadStep + 1);
  renderUploadStep();
};
$('up-back').onclick = () => { uploadStep = Math.max(0, uploadStep - 1); renderUploadStep(); };
function upSyncSubmit() {
  renderUploadStep();
  $('up-submit').disabled = !UP.files.length || UP.busy || !UP.available || !$('up-result').hidden;
}
function upResetResult() {
  $('up-result').hidden = true;
  $('up-result').removeAttribute('data-state');
  $('up-progress-wrap').hidden = true;
  $('up-progress').value = 0;
  $('up-progress-caption').textContent = '';
  $('up-progress-stats').textContent = '';
  $('up-verification').open = false;
  $('up-verification').hidden = true;
  $('up-verification-text').textContent = 'Проверка SHA-256 на ПК. Сверяем содержимое полученного файла перед подтверждением загрузки.';
  upSyncSubmit();
}
function upShowResult(done, skipped, errors, stopped) {
  const anyErrors = errors.length > 0, anyUploaded = done > 0;
  const state = stopped ? 'stopped' : anyErrors || !anyUploaded ? 'warning' : 'success';
  const title = stopped ? 'Загрузка остановлена'
    : anyErrors ? 'Загрузка завершена с ошибками'
    : anyUploaded ? 'Загрузка завершена' : 'Файлы не загружены';
  $('up-progress-wrap').hidden = true;       // полоса 100 % больше не висит в интерфейсе
  $('up-result').hidden = false;
  $('up-result').dataset.state = state;
  upSyncSubmit();
  $('up-result-retry').hidden = !UP.files.length;
  $('up-result-retry').textContent = 'Повторить оставшиеся (' + UP.files.length + ')';
  $('up-result-icon').textContent = state === 'success' ? '✓' : '!';
  $('up-result-title').textContent = title;
  $('up-result-summary').textContent =
    'Загружено на ПК: ' + done + '. Пропущено: ' + skipped +
    (anyErrors ? '. Ошибок: ' + errors.length + '.' : '.');
  $('up-result-hint').textContent = anyErrors
    ? 'Ошибки: ' + errors.slice(0, 3).join(' · ')
    : anyUploaded ? ''
    : skipped && !stopped ? 'Дубли пропущены: файл с таким именем и не меньшим размером уже существует.'
    : 'Выберите файлы для загрузки.';
  $('up-status').textContent = '';
}
$('up-result-retry').addEventListener('click', () => upUpload());
$('up-result-again').addEventListener('click', () => {
  uploadStep = 0;
  upResetResult();
  $('up-files').click();
});
$('up-result-close').addEventListener('click', () => {
  if (!UP.busy) upClose();
});

function upPrepare(files) {
  if (!st.me || st.me.role !== 'admin' || UP.busy) return;
  upResetResult();
  const incoming = Array.from(files || []).filter(file => upMedia(file) && upSafeName(file.name)
    && file.size > 0 && file.size <= 4 * 1024 ** 3);
  const key = file => JSON.stringify([file.name, file.size, file.lastModified, file.webkitRelativePath || '']);
  const picked = [...UP.files], seen = new Set(picked.map(key));
  for (const file of incoming) {
    const id = key(file);
    if (!seen.has(id)) { seen.add(id); picked.push(file); }
  }
  uploadStep = 0;
  UP.files = picked;
  upRenderSelection();
  $('up-status').textContent = !UP.available ? UP.offlineMessage :
    incoming.length !== (files || []).length
    ? 'Часть файлов пропущена: неподдерживаемый формат, пустой файл или размер более 4,29 ГБ (4 294 967 296 Б).' : '';
}
function upRenderSelection() {
  const picked = UP.files;
  $('up-selected').replaceChildren(...picked.slice(0, 60).map(file => {
    const p = el('p'); p.textContent = file.name + ' · ' + upByteSize(file.size); return p;
  }));
  if (picked.length > 60) $('up-selected').append(el('p', null, '… ещё ' + (picked.length - 60)));
  upSyncSubmit();
  $('up-submit').textContent = picked.length ? 'Загрузить ' + picked.length : 'Загрузить';
}
function upSelectFolder(path) {
  const select = $('up-folder');
  if (![...select.options].some(option => option.value === path)) {
    const option = el('option', null, path || 'Корень галереи');
    option.value = path; select.append(option);
  }
  select.value = path;
}
let wakePending = false, folderSeq = 0;
function upOffline(pc, message) {
  UP.available = false;
  const waking = pc === 'waking' || wakePending;
  UP.offlineMessage = waking ? 'Компьютер просыпается…' : message;
  $('up-offline').hidden = false;
  $('up-offline-title').textContent = waking ? 'Пробуждение ПК' :
    pc === 'down' ? 'Компьютер выключен' : 'Загрузка недоступна';
  $('up-offline-text').textContent = UP.offlineMessage;
  $('up-recheck').hidden = waking || pc !== 'down' || st.me?.can_wake === false;
  $('up-status').textContent = '';
  upSyncSubmit();
}
function upPcStatus(pc, failed) {
  if ($('up-modal').hidden || UP.busy) return;
  if (pc === 'down' || pc === 'waking') {
    UP.storageDisabled = false;
    upOffline(pc, failed ? 'Не удалось разбудить ПК. Попробуйте ещё раз.' :
      'После пробуждения ПК загрузка станет доступна автоматически.');
  } else if (pc === 'up' && !UP.available && !UP.loadingFolders && !UP.storageDisabled) {
    upLoadFolders();
  }
}
async function upLoadFolders() {
  const request = ++folderSeq;
  UP.loadingFolders = true;
  UP.storageDisabled = false;
  UP.available = false;
  upSyncSubmit();
  $('up-status').textContent = 'Проверяю, включён ли компьютер с галереей…';
  try {
    const r = await api('/api/upload/folders');
    if (!r.ok) throw new Error('Не удалось проверить состояние ПК.');
    const data = await r.json();
    if (request !== folderSeq) return false;
    const selected = UP.folderEdited ? $('up-folder').value : (data.default_folder || '');
    $('up-folder').replaceChildren(...[...new Set(['', ...(data.folders || []), selected])].map(name => {
      const item = el('option', null, name || 'Корень галереи'); item.value = name; return item;
    }));
    upSelectFolder(selected);
    UP.available = !!data.ready;
    UP.storageDisabled = !UP.available && data.pc_online === true;
    if (UP.available) {
      $('up-offline').hidden = true;
      UP.offlineMessage = '';
      upSyncSubmit();
      $('up-status').textContent = UP.files.length ? 'ПК подключён. Файлы готовы к отправке.' : 'ПК подключён. Выберите файлы.';
    } else if (UP.storageDisabled) upOffline('up', data.message);
    else upOffline(st.pc === 'waking' ? 'waking' : 'down', 'После пробуждения ПК загрузка станет доступна автоматически.');
  } catch (_) {
    if (request !== folderSeq) return false;
    upOffline('error', 'Сервер недоступен. Повторяем проверку автоматически.');
  } finally {
    if (request === folderSeq) UP.loadingFolders = false;
  }
  return UP.available;
}
$('up-recheck').addEventListener('click', () => wake());
async function upLoadPending() {
  if (UP.busy || $('up-modal').hidden) return;
  try {
    const r = await api('/api/upload/list');
    if (!r.ok) return;
    const data = await r.json();
    if (UP.busy || $('up-modal').hidden) return;
    const container = $('up-pending');
    container.replaceChildren();
    const items = data.items || [];
    if (!items.length) { container.append(el('small', null, 'Новых загрузок пока нет.')); return; }
    for (const item of items.slice(0, 70)) {
      const row = el('div', 'up-pending-item');
      const thumb = el('span', 'up-pending-thumb');
      const fallback = el('span', 'up-pending-placeholder', PENDING_VIDEO.test(item.name) ? '▶' : '…');
      const image = el('img'); image.alt = ''; image.loading = 'lazy';
      const url = '/api/upload/' + encodeURIComponent(item.id) + '/thumb?v=' + Math.floor(item.mtime);
      let attempt = 0;
      const delays = [2000, 5000, 10000];
      image.onload = () => { image.style.visibility = 'visible'; fallback.hidden = true; };
      image.onerror = () => {
        image.style.visibility = 'hidden'; fallback.hidden = false;
        if (attempt >= delays.length) { thumb.title = 'Эскиз недоступен'; return; }
        const delay = delays[attempt++];
        setTimeout(() => {
          if (UP.busy || !row.isConnected || $('up-modal').hidden) return;
          image.src = url + '&retry=' + Date.now();
        }, delay);
      };
      image.style.visibility = 'hidden';
      thumb.append(fallback, image);
      image.src = url;
      const details = el('div');
      details.append(el('strong', null, item.name));
      if (item.folder) details.append(el('small', null, item.folder));
      row.append(thumb, details);
      container.append(row);
    }
    if (items.length > 70) container.append(el('small', null, 'Показаны первые 70 из ' + items.length));
  } catch (_) {}
}
function upOpen(files) {
  if (!st.me || st.me.role !== 'admin') return;
  if (!UP.busy) { uploadStep = 0; upResetResult(); }
  $('up-modal').hidden = false;
  if (!UP.files.length && !UP.busy) UP.folderEdited = false;
  const newestPhoto = st.lib?.photos.find(photo => !(photo[6] & F_VIDEO));
  if (!UP.folderEdited) upSelectFolder(newestPhoto ? (st.lib.folders[newestPhoto[1]] || '') : '');
  if (files) upPrepare(files);
  upLoadFolders();
  upLoadPending();
}
function upClose() {
  if (UP.busy) { if (!confirm('Остановить отправку файлов?')) return; UP.abort?.abort(); return; }
  $('up-modal').hidden = true;
}
$('up-button').addEventListener('click', () => upOpen());
$('up-close').addEventListener('click', upClose);
$('up-modal').addEventListener('click', event => {
  if (event.target === $('up-modal')) upClose();
});
$('up-files').addEventListener('change', event => {
  upPrepare(event.target.files);
  event.target.value = ''; // allow choosing the same file again after a completed batch
});
$('up-folder').addEventListener('change', () => { UP.folderEdited = true; });
$('up-refresh').addEventListener('click', () => { upLoadPending(); upLoadFolders(); });
$('up-new-folder').addEventListener('click', () => {
  const name = prompt('Название новой папки внутри выбранной:');
  if (!name) return;
  if (!upSafeName(name) || ['Restored','.photocloud','PhotoCloud-Uploads'].includes(name)) {
    $('up-status').textContent = 'Недопустимое имя папки'; return;
  }
  const parent = $('up-folder').value.trim().replace(/\/+$/, '');
  upSelectFolder((parent ? parent + '/' : '') + name);
  UP.folderEdited = true;
  $('up-status').textContent = 'Папка будет создана клиентом ПК при переносе.';
});
async function upPostJSON(path, body, signal) {
  const response = await fetch(path, { method: 'POST', credentials: 'same-origin', signal,
    headers: {'Content-Type':'application/json','X-Requested-With':'photocloud'},
    body: JSON.stringify(body || {}) });
  const json = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(json.detail || json.error || 'Ошибка сервера: ' + response.status);
  return json;
}
async function upSendOne(file, folder, signal, onProgress, allowLarger = false, onVerify = () => {}) {
  const task = await upPostJSON('/api/upload/start', {
    name: file.name, folder, size: file.size,
    allow_larger: allowLarger,
    mtime: Math.floor(file.lastModified / 1000) || Date.now() / 1000
  }, signal);
  UP.activeId = task.id;
  const max = 2 * 1024 * 1024;
  try {
    let sent = 0;
    while (sent < file.size) {
      const bytes = file.slice(sent, sent + max);
      const response = await fetch('/api/upload/' + task.id + '/chunk', { method:'POST',
        credentials:'same-origin', signal,
        headers: {'X-Requested-With':'photocloud','X-Upload-Offset':String(sent),
                  'Content-Type':'application/octet-stream'},
        body: bytes });
      if (!response.ok) {
        const j = await response.json().catch(() => ({}));
        throw new Error(j.detail || j.error || 'Ошибка передачи: ' + response.status);
      }
      sent += bytes.size;
      onProgress(sent / file.size);
    }
    onVerify();
    // Return the confirmation separately so the next file can be transmitted.
    // Always settle the promise, even if it fails before the caller drains it.
    const verification = upPostJSON('/api/upload/' + task.id + '/finish', {}, signal)
      .then(() => ({ok:true}), async error => {
        await upPostJSON('/api/upload/' + task.id + '/cancel', {}).catch(() => {});
        return {ok:false, error};
      });
    return {verification};
  } catch (error) {
    await upPostJSON('/api/upload/' + task.id + '/cancel', {}).catch(() => {});
    throw error;
  } finally {
    UP.activeId = null;
  }
}
function formatBitrate(bytesPerSecond) {
  const bits = Math.max(0, Number(bytesPerSecond) || 0) * 8;
  const mb = bits >= 1e6;
  return (bits / (mb ? 1e6 : 1e3)).toLocaleString('ru', {maximumFractionDigits: 1}) + (mb ? ' Мбит/с' : ' кбит/с');
}
function upByteSize(n) {
  if (!Number.isFinite(n)) return '?';
  for (const [unit, scale, digits] of [['ТБ', 1e12, 2], ['ГБ', 1e9, 2], ['МБ', 1e6, 1], ['КБ', 1e3, 1]]) {
    if (n >= scale) return (n / scale).toFixed(digits).replace('.', ',') + ' ' + unit;
  }
  return Math.round(n) + ' Б';
}

// Для конфликтов с БОЛЕЕ КРУПНЫМИ локальными файлами — отдельный выбор;
// кнопки без автоматического подтверждения, галочка распространяет выбор
// только на оставшиеся конфликты текущей выбранной партии.
function upAskLarger(file, existingSize, ordinal, total, signal) {
  const dialog = $('up-duplicate-dialog');
  $('up-duplicate-text').textContent = 'В папке уже есть «' + file.name + '» (' +
    upByteSize(existingSize) + '). Новый файл больше: ' + upByteSize(file.size) +
    '. Загрузить его как отдельную версию? Существующий файл не будет заменён.';
  $('up-duplicate-count').textContent = 'Конфликт ' + ordinal + ' из ' + total +
    ' в этой партии (' + UP.files.length + ' файлов выбрано).';
  const remaining = total - ordinal;
  $('up-duplicate-all-wrap').hidden = remaining === 0;
  $('up-duplicate-all-label').textContent = 'Применить это решение ко всем оставшимся ' +
    remaining + ' конфликтам из текущих ' + UP.files.length + ' файлов';
  $('up-duplicate-all').checked = false;
  dialog.hidden = false;
  return new Promise(resolve => {
    let settled = false;
    const yes = $('up-duplicate-yes'), no = $('up-duplicate-no');
    const finish = upload => {
      if (settled) return;
      settled = true;
      const applyAll = remaining > 0 && $('up-duplicate-all').checked;
      dialog.hidden = true;
      yes.onclick = null; no.onclick = null;
      signal.removeEventListener('abort', abort);
      resolve({ upload, applyAll });
    };
    const abort = () => finish(false);
    yes.onclick = () => finish(true);
    no.onclick = () => finish(false);
    signal.addEventListener('abort', abort, { once: true });
    if (signal.aborted) abort();
    else no.focus();
  });
}
// Статистика прогресса всей партии: считаем только байты реально передаваемых
// файлов; пропущенные дубли вычитаем из общего объёма.
function upEta(sec) {
  if (!Number.isFinite(sec) || sec < 0) return 'вычисляется';
  if (sec < 60) return Math.max(1, Math.ceil(sec)) + ' с';
  if (sec < 3600) return Math.ceil(sec / 60) + ' мин';
  return Math.floor(sec / 3600) + ' ч ' + Math.ceil((sec % 3600) / 60) + ' мин';
}
function upProgressTracker(totalBytes, count) {
  let ordinal = 0;
  let total = totalBytes, completed = 0;
  const samples = [];
  function render(current = 0, label = '', checking = false) {
    const now = performance.now(), sent = completed + current;
    if (!checking) {
      if (!samples.length || samples[samples.length - 1].bytes !== sent)
        samples.push({ time: now, bytes: sent });
      while (samples.length > 2 && now - samples[0].time > 12000) samples.shift();
    }
    const first = samples[0], last = samples[samples.length - 1];
    const seconds = first && last ? (last.time - first.time) / 1000 : 0;
    const speed = seconds >= 0.3 ? Math.max(0, (last.bytes - first.bytes) / seconds) : 0;
    const left = Math.max(0, total - sent);
    $('up-progress').value = total ? Math.min(100, sent * 100 / total) : 100;
    const update = (checking ? 'verify:' : 'send:') + Math.floor($('up-progress').value);
    if (window.PhotoCloudProgress) {
      try { window.PhotoCloudProgress.postMessage([update, ordinal, count, sent, total, Math.round(speed)].join(':')); } catch (_) {}
    } else androidUpload(update);
    $('up-verification').hidden = !checking;
    $('up-progress-caption').textContent = (checking ? 'Проверка файла на ПК' :
      'Передача файлов') + (label ? ' · ' + label : '');
    $('up-progress-stats').textContent =
      'Передано ' + upByteSize(sent) + ' из ' + upByteSize(total) +
      ' · осталось ' + upByteSize(left) +
      ' · скорость ' + (speed > 0 && !checking ? formatBitrate(speed) : '—') +
      ' · время до конца ' + (checking ? 'проверка файла' : speed > 0 ? '≈ ' + upEta(left / speed) : 'вычисляется');
  }
  return {
    render,
    file(index) { ordinal = index; },
    skip(bytes) { total = Math.max(completed, total - bytes); render(); },
    complete(bytes) { completed += bytes; render(); },
    get completed() { return completed; },
  };
}

// Read container metadata only. Never decode or re-encode the selected photo.
async function upHasExif(file) {
  const part = async (offset, length) =>
    new DataView(await file.slice(offset, offset + length).arrayBuffer());
  const head = await part(0, 65536);
  const u32 = n => head.getUint32(n);
  if (head.getUint16(0) === 0xffd8) {
    for (let p = 2; p < head.byteLength;) {
      if (head.getUint8(p++) !== 255) return null;
      while (head.getUint8(p) === 255) p++;
      const marker = head.getUint8(p++);
      if (marker === 0xda || marker === 0xd9) return false;
      const len = head.getUint16(p);
      if (len < 2 || p + len > file.size) return null;
      if (marker === 0xe1 && len >= 16 && u32(p+2) === 0x45786966 && !head.getUint16(p+6))
        return [0x49492a00,0x4d4d002a].includes(u32(p+8)) || null;
      p += len;
    }
    return null;
  }
  const png = u32(0) === 0x89504e47;
  if (png || (u32(0) === 0x52494646 && u32(8) === 0x57454250)) {
    let pos = png ? 8 : 12;
    for (let i=0; i<128 && pos+8<=file.size; i++) {
      const chunk = pos+8 <= head.byteLength ? new DataView(head.buffer,pos,8) : await part(pos,8);
      const n = chunk.getUint32(png ? 0 : 4,!png);
      const type = chunk.getUint32(png ? 4 : 0);
      pos += 8 + n + (png ? 4 : n%2);
      if (pos > file.size) return null;
      if (type === (png ? 0x65584966 : 0x45584946)) return n >= 8 || null;
      if (png && type === 0x49454e44) return false;
    }
    return pos === file.size ? false : null;
  }
  if (u32(4) === 0x66747970) {
    // HEIF item info declares Exif metadata, even if the payload is outside the header.
    const header = new TextDecoder('latin1').decode(head);
    if (/infe[\s\S]{8,10}Exif/.test(header)) return true;
    return header.includes('iinf') && header.includes('iloc') && header.includes('mdat') ? false : null;
  }
  if ([0x49492a00,0x4d4d002a].includes(u32(0))) {
    const le = u32(0) === 0x49492a00;
    const start = head.getUint32(4,le);
    const count = head.getUint16(start,le);
    for (let i=0; i<count; i++)
      if ([0x8769,0x9003,0x9004].includes(head.getUint16(start+2+12*i,le))) return true;
    return false;
  }
  return null;
}

async function upCheckExif(files, signal) {
  const photos = files.filter(f => /\.(jpe?g|png|webp|heic|heif|dng|tiff?)$/i.test(f.name));
  const names = [];
  let missing = 0, unknown = 0;
  for (const f of photos) {
    if (signal.aborted) return false;
    let found = null;
    try { found = await upHasExif(f); } catch { /* unreadable header */ }
    if (found === true) continue;
    if (found === false) missing++; else unknown++;
    if (names.length < 5) names.push(f.name + (found === null ? ' (не проверено)' : ''));
  }
  if (signal.aborted) return false;
  if (!missing && !unknown) return true;
  const dialog = $('up-duplicate-dialog').cloneNode(true);
  const find = suffix => dialog.querySelector('#up-duplicate-' + suffix);
  find('title').textContent = 'Проверка EXIF';
  find('text').textContent = 'Без EXIF — ' + missing + ' из ' + photos.length + ' фото.' +
    (unknown ? ' Не удалось проверить — ' + unknown + '.' : '') +
    ' Дата или место съёмки могут быть недоступны.';
  const list = find('count');
  for (const name of names) {
    const line = document.createElement('div');
    line.textContent = name;
    line.style.cssText = 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:70vw';
    list.append(line);
  }
  if (missing + unknown > names.length) list.append('…');
  find('all-wrap').remove();
  const yes = find('yes'), no = find('no');
  yes.textContent = 'Всё равно загрузить';
  no.textContent = 'Отмена';
  dialog.removeAttribute('id');
  dialog.querySelectorAll('[id]').forEach(el => { el.id = el.id.replace('duplicate','exif'); });
  dialog.setAttribute('aria-labelledby','up-exif-title');
  dialog.setAttribute('aria-describedby','up-exif-text up-exif-count');
  $('up-modal').append(dialog);
  dialog.hidden = false;
  no.focus();
  return new Promise(resolve => {
    const close = answer => {
      signal.removeEventListener('abort',cancel);
      dialog.remove();
      resolve(answer);
    };
    const cancel = () => close(false);
    no.onclick = cancel;
    yes.onclick = () => close(true);
    signal.addEventListener('abort',cancel,{once:true});
  });
}

function androidUpload(event) {
  try { window.PhotoCloudUpload?.postMessage(event); } catch (_) {}
}
async function upUpload() {
  if (!UP.files.length || UP.busy) return;
  const selection = UP.files, destination = $('up-folder').value;
  const retry = !$('up-result').hidden;
  if (!await upLoadFolders() || UP.busy || !UP.files.length || $('up-modal').hidden ||
      selection !== UP.files || destination !== $('up-folder').value ||
      (retry ? $('up-result').hidden : uploadStep !== 2)) return;
  const folder = $('up-folder').value.trim().replace(/\/+$/, '');
  if (folder && (!folder.split('/').every(upSafeName) || folder.split('/').some(
      x => ['restored','.photocloud','photocloud-uploads'].includes(x.toLowerCase())))) {
    $('up-status').textContent = 'Недопустимый путь папки'; return;
  }
  const files = [...UP.files], ctrl = new AbortController();
  const remaining = new Set(files.map((_, i) => i));
  if (files.length > 3000) {
    $('up-status').textContent = 'За раз можно проверить не более 3000 файлов.';
    return;
  }
  ++st.pendingSeq; // Ignore a gallery poll already in flight.
  UP.busy = true; UP.abort = ctrl; UP.done = 0;
  androidUpload('start');
  UP.folderEdited = true;
  upResetResult();
  $('up-submit').disabled = true;
  $('up-cancel').hidden = false;
  $('up-progress-wrap').hidden = false;
  $('up-progress').value = 0;
  $('up-progress-caption').textContent = 'Проверяю имена и размеры файлов на ПК…';
  const totalBytes = files.reduce((acc, f) => acc + f.size, 0);
  const tracker = upProgressTracker(totalBytes, files.length);
  let skips = [], errors = [], previewComplete = false, rejected = 0;
  const verifying = [];
  let offline = false;
  function uploadError(error, f, i) {
    if (ctrl.signal.aborted) return;
    if (/^Дубль:/.test(error.message)) {
      skips.push(f.name + ' — дубль обнаружен при повторной проверке');
      remaining.delete(i);
    } else errors.push(f.name + ': ' + error.message);
    if (/ПК выключ|ПК выключился|Restored не настроен|компьютер.*недоступ|Связь с ПК прервана/i.test(error.message)) {
      offline = true;
      UP.available = false;
      UP.offlineMessage = error.message;
      upOffline(/Restored/i.test(error.message) ? 'up' : 'down', error.message);
    }
  }
  async function drainVerification() {
    const pending = verifying.shift();
    if (!pending) return;
    const result = await pending.verification;
    if (result.ok) {
      UP.done++;
      remaining.delete(pending.i);
    } else uploadError(result.error, pending.f, pending.i);
  }
  tracker.render(0, 'подготовка партии');
  try {
    $('up-progress-caption').textContent = 'Проверяю EXIF…';
    if (!await upCheckExif(files,ctrl.signal) || ctrl.signal.aborted) {
      ctrl.abort();
      return;
    }
    $('up-progress-caption').textContent = 'Проверяю имена и размеры файлов на ПК…';
    const checked = await upPostJSON('/api/upload/check', {
      folder, files: files.map(f => ({ name: f.name, size: f.size }))
    }, ctrl.signal);
    if (!Array.isArray(checked.results) || checked.results.length !== files.length) {
      throw new Error('Сервер вернул некорректный результат проверки дублей.');
    }
    previewComplete = true;
    const largerCount = checked.results.filter(x => x.status === 'larger').length;
    let currentConflict = 0, batchAnswer = null;
    for (let i = 0; i < files.length; i++) {
      tracker.file(i + 1);
      if (ctrl.signal.aborted || offline) break;
      const f = files[i], check = checked.results[i];
      let allowed = true, allowLarger = false;
      if (check.status === 'duplicate') {
        allowed = false;
        const note = check.in_selection
          ? 'Дубль: в текущей партии есть файл с таким именем не меньшего размера'
          : 'Дубль: уже существует файл с таким именем (' + upByteSize(check.existing_size) + ')';
        skips.push(f.name + ' — ' + note);
      } else if (check.status === 'larger') {
        currentConflict++;
        let answer;
        if (batchAnswer === null) {
          answer = await upAskLarger(f, check.existing_size, currentConflict, largerCount, ctrl.signal);
          if (answer.applyAll) batchAnswer = answer.upload;
        } else {
          answer = { upload: batchAnswer };
        }
        if (!answer.upload) {
          allowed = false;
          rejected++;
          skips.push(f.name + ' — пропущен по решению администратора');
        } else {
          allowLarger = true;
        }
      } else if (check.status !== 'new') {
        throw new Error('Неизвестный результат проверки для ' + f.name);
      }
      if (ctrl.signal.aborted) break;
      if (allowed) {
        $('up-status').textContent = 'Передаю ' + (i + 1) + ' из ' + files.length + ': ' + f.name;
        let uploadedBytes = 0;
        try {
          const transfer = await upSendOne(f, folder, ctrl.signal, progress => {
            uploadedBytes = Math.round(progress * f.size);
            tracker.render(uploadedBytes, 'файл ' + (i + 1) + '/' + files.length + ' · ' + f.name +
              (verifying.length ? ' · проверяется предыдущий файл' : ''));
          }, allowLarger, () => {
            tracker.render(f.size, 'файл ' + (i + 1) + '/' + files.length + ' · ' + f.name, true);
          });
          tracker.complete(f.size);
          verifying.push({verification:transfer.verification, f, i});
          // Bound the pipeline to four unconfirmed files; the server verifies
          // one at a time and prioritizes incoming write requests.
          if (verifying.length >= 4) {
            $('up-status').textContent = 'Проверяю целостность переданных файлов на ПК…';
            tracker.render(0, 'ожидание проверки', true);
            await drainVerification();
          }
        } catch (error) {
          tracker.skip(f.size - uploadedBytes);
          tracker.complete(uploadedBytes);
          uploadError(error, f, i);
          if (ctrl.signal.aborted || offline) break;
        }
      } else {
        tracker.skip(f.size);
        remaining.delete(i);
      }
    }
  } catch (error) {
    if (!ctrl.signal.aborted) errors.push('Не удалось проверить дубликаты: ' + error.message);
  } finally {
    if (verifying.length) {
      $('up-status').textContent = 'Проверяю целостность переданных файлов на ПК…';
      tracker.render(0, 'ожидание проверки', true);
      while (verifying.length) await drainVerification();
    }
    $('up-duplicate-dialog').hidden = true;
    androidUpload([ctrl.signal.aborted ? 'stop' : 'done', UP.done, skips.length, errors.length].join(':'));
    UP.busy = false; UP.abort = null;
    $('up-cancel').hidden = true;
    UP.files = $('main').hidden ? [] : files.filter((_, i) => remaining.has(i));
    $('up-files').value = '';
    upRenderSelection();
    if (previewComplete) {
      upLoadPending();
      refreshPendingGallery();
    }
    upShowResult(UP.done, skips.length, errors, ctrl.signal.aborted);
  }
}
$('up-submit').addEventListener('click', upUpload);
$('up-cancel').addEventListener('click', () => UP.abort?.abort());
let upDragDepth = 0;
function upFileDrag(e) { return e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'); }
document.addEventListener('dragenter', e => {
  if (!st.me || st.me.role !== 'admin' || !upFileDrag(e)) return;
  e.preventDefault();
  upDragDepth++;
  $('up-drop').hidden = false;
});
document.addEventListener('dragover', e => {
  if (!st.me || st.me.role !== 'admin' || !upFileDrag(e)) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = 'copy';
});
document.addEventListener('dragleave', e => {
  if (!st.me || st.me.role !== 'admin') return;
  if (--upDragDepth <= 0) { upDragDepth = 0; $('up-drop').hidden = true; }
});
document.addEventListener('drop', e => {
  if (!st.me || st.me.role !== 'admin' || !upFileDrag(e)) return;
  e.preventDefault(); upDragDepth = 0; $('up-drop').hidden = true;
  if (e.dataTransfer.files.length) upOpen(e.dataTransfer.files);
});

// ================================================================== меню / настройки клиента

$('nav-home').onclick = () => {
  if (STARRED || HID) { location.assign('/'); return; }
  go('');
  window.scrollTo(0, 0);
};
// WebView sends both backdrop and inner padding clicks to the dialog itself.
function onDialogBackdrop(e) {
  if (e.target !== e.currentTarget) return false;
  const r = e.currentTarget.getBoundingClientRect();
  return e.clientX < r.left || e.clientX >= r.right || e.clientY < r.top || e.clientY >= r.bottom;
}
for (const panel of [$('albums-panel'), $('mark-panel')]) {
  let backdropDown = false;
  panel.addEventListener('pointerdown', e => { backdropDown = onDialogBackdrop(e); });
  panel.addEventListener('click', e => {
    if (backdropDown && onDialogBackdrop(e)) panel.close();
    backdropDown = false;
  });
}
$('nav-albums').onclick = () => {
  const panel = $('albums-panel'), links = $('album-links');
  links.replaceChildren();
  for (const [i, path] of (st.lib?.folders || []).entries()) {
    if (!path || !st.totals?.[i]) continue;
    const button = el('button', null, path + ' · ' + count(st.totals[i]));
    button.type = 'button';
    button.onclick = () => { panel.close(); go(path); window.scrollTo(0,0); };
    links.append(button);
  }
  if (!links.childElementCount) links.textContent = st.lib ? 'Нет доступных альбомов' : 'Загружаем альбомы…';
  panel.showModal();
};
for (const action of ['sync', 'settings']) {
  $('nav-' + action).onclick = () => $('phone-' + action).click();
  $('phone-' + action).onclick = () => {
    hideMenu();
    if (!UP.busy) window.PhotoCloudApp?.postMessage(action);
  };
}
function hideMenu() { $('menu').hidden = true; $('menu-btn').setAttribute('aria-expanded', 'false'); }
$('menu-btn').addEventListener('click', (e) => { e.stopPropagation(); $('phone-settings').hidden = !window.PhotoCloudApp;
  $('phone-sync').hidden = !window.PhotoCloudApp || st.me?.role !== 'admin';
  const h = !$('menu').hidden; $('menu').hidden = h; $('menu-btn').setAttribute('aria-expanded', String(!h)); });
document.addEventListener('click', (e) => { if (!$('menu').hidden && !e.target.closest('.menu-wrap')) hideMenu(); });


// ================================================================== статус / пробуждение

function stopPoll() { clearTimeout(st.pollTimer); st.pollTimer = 0; }

// Порог считаем от последней точки разворота, чтобы мелкие движения не дёргали плашку.
let bannerAnchor = 0;
let inGallery = false;
function scrollBanner(full, y) {
  const b = $('banner');
  const entering = full && !inGallery;
  inGallery = full;
  if (b.hidden) return;
  if (!full || entering) {
    b.classList.toggle('retracted', full && !b.querySelector(':focus-visible'));
    bannerAnchor = y;
    return;
  }
  y = clamp(y, 0, maxScroll());
  const tucked = b.classList.contains('retracted');
  bannerAnchor = tucked ? Math.max(bannerAnchor, y) : Math.min(bannerAnchor, y);
  if (tucked ? bannerAnchor - y >= 10 : y - bannerAnchor >= 18) {
    b.classList.toggle('retracted', !tucked && !b.querySelector(':focus-visible'));
    bannerAnchor = y;
  }
}

function banner(text, btnText, onClick, bad, kind = 'done') {
  const b = $('banner');
  if (!text) { b.hidden = true; return; }
  if (bad) kind = 'bad';
  // Новое сообщение показываем сразу. Обновление счётчика не меняет видимость.
  const btn = $('banner-btn');
  const newAction = btnText && (btn.hidden || btn.textContent !== btnText);
  if (b.hidden || newAction || b.dataset.kind !== kind || (kind !== 'busy' && $('banner-text').textContent !== text)) {
    b.classList.remove('retracted');
    bannerAnchor = window.scrollY;
  }
  b.dataset.kind = kind;
  b.hidden = false; b.classList.toggle('bad', !!bad);
  if ($('banner-text').textContent !== text) $('banner-text').textContent = text;
  if (btnText) {
    btn.hidden = false; btn.textContent = btnText; btn.disabled = false;
    // после нажатия — сразу свежее состояние с сервера (надпись меняется сразу, а не при
    // следующем опросе через 10–30 с)
    btn.onclick = async () => {
      btn.disabled = true;
      let r;
      try { r = await onClick(); } catch (_) { /* покажет опрос */ }
      btn.disabled = false;
      if (r !== false) poll();          // false — действие само показало ошибку, не затираем её
    };
  } else btn.hidden = true;
}

function busyBanner(text, btnText, onClick) {
  banner(text, btnText, onClick, false, 'busy');
}

async function wake() {
  if (wakePending || st.me?.can_wake === false) return false;
  wakePending = true;
  upPcStatus('waking');
  busyBanner('Отправляю команду пробуждения…');
  try {
    const r = await api('/api/wake', { method: 'POST' });
    if (!r.ok) throw new Error();
  } catch (_) {
    wakePending = false;
    upPcStatus('down', true);
    banner('Не удалось разбудить ПК', 'Разбудить ПК', wake, true);
    poll(10000); return false;
  }
  wakePending = false;
  poll(1500);
}

function indexBanner(ix) {
  const title = ix.v ? 'Обновляю список…' : 'Сканирую папки…';
  if (ix.progress == null) return title;
  const n = ix.progress.toLocaleString('ru');
  if (!ix.total || ix.progress > ix.total) return `${title} найдено ${n}`;
  return `${title} ${n} из ${ix.total.toLocaleString('ru')}`;
}

async function poll(delay) {
  stopPoll();
  if (delay) { st.pollTimer = setTimeout(() => poll(), delay); return; }
  let s;
  try { s = await (await api('/api/status' + HQ, { timeout: 15000, poll: true })).json(); }
  catch (e) {
    if (e.message !== 'auth') { banner('Сервер недоступен, пробую снова…', null, null, true); st.pollTimer = setTimeout(() => poll(), 5000); }
    return;
  }
  const prevPc = st.pc; st.pc = s.pc;
  upPcStatus(s.pc, s.wake_failed);
  const ix = s.index;
  let next = 30000;
  const metaBusy = ix.meta && ix.meta[1] > 0 && ix.meta[0] < ix.meta[1];

  if (s.pc === 'down') {
    // сами не будим: включает только пользователь по кнопке
    // эскизы сетки хранятся на сервере — без ПК не открываются только фото и видео целиком
    banner((s.wake_failed ? 'Не удалось разбудить ПК' : 'Компьютер выключен') +
      (ix.count ? '\nЭскизы доступны' : ''),
      st.me && st.me.can_wake === false ? null : 'Разбудить ПК', wake, !!s.wake_failed, 'pc');
    next = 10000;
  } else if (s.pc === 'waking') {
    busyBanner(`Компьютер просыпается… (ещё до ${s.wake_left} с)`); next = 2000;
  } else if (ix.state === 'building') {
    busyBanner(indexBanner(ix)); next = 1000;
  } else if (ix.state === 'error') {
    // пересканировать может только админ; остальным — просто сообщение (сервер повторит сам)
    const admin = st.me && st.me.role === 'admin';
    banner('Не удалось прочитать папку на компьютере' + (admin ? ' (проверь доступ)' : ''), admin ? 'Повторить' : null, reindex, true); next = 15000;
  } else if (metaBusy) {
    busyBanner(`Читаю даты съёмки: ${ix.meta[0].toLocaleString('ru')} из ${ix.meta[1].toLocaleString('ru')}`); next = 3000;
  } else if (ix.info && ix.info[2] === 'running') {
    // фоновый сбор подробностей (камера, размеры, место) — админ может остановить
    const admin = st.me && st.me.role === 'admin';
    busyBanner(`Сбор метаданных из файлов (${ix.info[0].toLocaleString('ru')} из ${ix.info[1].toLocaleString('ru')})`,
      admin ? 'Остановить' : null, stopInfo); next = 3000;
  } else if (st.newVersion && st.lib) {
    banner('Список файлов обновился', 'Показать', async () => { st.newVersion = null; banner(null); await loadLibrary(); });
  } else if (s.bg) {
    // фоновый подсчёт или проверка хешей (только админу) — читают файлы с ПК, эскизы медленнее
    const b = s.bg, sp = b.speed ? ` · ${formatBitrate(b.speed)}` + (b.eta ? ` · осталось ≈ ${leftTime(b.eta)}` : '') : '';
    busyBanner(`${b.kind === 'verify' ? 'Проверка хешей' : 'Считаю хеши для бэкапа'}: ${b.done.toLocaleString('ru')} из ${b.total.toLocaleString('ru')}${sp}`,
      'Остановить', () => api(`/api/admin/backup/${b.kind === 'verify' ? 'verify' : 'hashes'}/stop`, { method: 'POST' }));
    next = 3000;
  } else banner(null);

  if (ix.v && !st.lib && !st.libPromise) await loadLibrary();
  else if (!UP.busy && ix.v && st.lib && ix.v !== st.lib.v && ix.state !== 'building') {
    // молча обновляем, только если пользователь ещё не начал листать
    if (window.scrollY < 50 && $('viewer').hidden && !SEL.on && Date.now() > L.calmUntil) await loadLibrary();
    else if (!st.newVersion) { st.newVersion = ix.v; next = 100; }
  }
  if (prevPc !== 'up' && s.pc === 'up') retryBroken();
  if (!st.lib && ix.state !== 'error' && s.pc === 'up') next = Math.min(next, 1500);
  refreshPendingGallery();
  st.pollTimer = setTimeout(() => poll(), next);
}

function leftTime(sec) {
  if (sec < 60) return 'меньше минуты';
  const m = Math.round(sec / 60);
  if (m < 60) return `${m} мин`;
  const h = Math.floor(m / 60);
  return h >= 24 ? `${Math.floor(h / 24)} д ${h % 24} ч` : `${h} ч ${m % 60} мин`;
}

async function stopInfo() {
  try { await api('/api/admin/info/stop', { method: 'POST' }); } catch (_) {}
  poll(300);
}

async function reindex() {
  try { await api('/api/reindex', { method: 'POST' }); } catch (_) {}
  poll(500);
}

// ================================================================== библиотека

function decode(j) {
  // колоночный формат -> массив строк [id, fidx, name, date, mtime, sizeKB, flags]
  const n = j.n.length, out = new Array(n);
  let d = 0;
  for (let i = 0; i < n; i++) {
    d = i === 0 ? j.d[0] : d - j.d[i];
    out[i] = [j.id.substr(i * 8, 8), j.f[i], j.n[i], d, d + j.m[i], j.s[i], j.x[i]];
  }
  return { v: j.v, folders: j.folders, photos: out, live: j.live || {}, grp: j.grp || {}, cov: new Set(j.cov || []) };
}

async function loadLibrary(pre) {
  if (st.libLoading) return;
  st.libLoading = true;
  try { await loadLibraryInner(pre); } finally { st.libLoading = false; }
}
async function loadLibraryInner(pre) {
  if (!st.lib) busyBanner('Загружаю список файлов…');
  // cache:'no-cache' — браузер хранит копию и спрашивает сервер по ETag (304 = 0 байт)
  const r = pre || await api('/api/library' + HQ, { cache: 'no-cache' });
  if (!r.ok) return;
  const j = await r.json();
  if (!j.v) return;
  st.baseLib = decode(j); st.newVersion = null;
  installLibrary(mergePending(st.baseLib, st.pendingItems));
  refreshPendingGallery();
  if (!st.placed) { st.placed = true; restorePlace(loadPlace()); }   // первая загрузка — туда, где был
}

function installLibrary(lib) {
  st.lib = lib;
  const F = lib.folders.length;
  st.folderIdx = new Map(lib.folders.map((p, i) => [p, i]));
  st.children = Array.from({ length: F }, () => []);
  st.totals = new Uint32Array(F);
  st.cover = new Array(F);
  const parent = new Int32Array(F).fill(-1);
  lib.folders.forEach((p, i) => {
    if (i === 0) return;
    const cut = p.lastIndexOf('/');
    parent[i] = cut < 0 ? 0 : (st.folderIdx.get(p.slice(0, cut)) ?? 0);
    st.children[parent[i]].push(i);
  });
  for (const ph of lib.photos) {      // по дате ↓, предпочитаем фото, иначе берём кадр видео
    for (let f = ph[1]; f >= 0; f = parent[f]) {
      st.totals[f]++;
      if (!st.cover[f] || ((st.cover[f][6] & F_VIDEO) && !(ph[6] & F_VIDEO))) st.cover[f] = ph;
    }
  }
  const coll = new Intl.Collator('ru', { numeric: true, sensitivity: 'base' });
  for (const ch of st.children) ch.sort((a, b) => coll.compare(lib.folders[a], lib.folders[b]));
  st.parent = parent;
  if (!st.folderIdx.has(st.folder)) st.folder = '';
  render();
  // После первого layout браузер может уточнить положение сетки под папками.
  // Повторно запрашиваем видимые плитки без необходимости обновлять страницу.
  requestAnimationFrame(() => { if (st.lib === lib && !$('main').hidden) draw(false); });
  if ($('banner-text').textContent.startsWith('Загружаю')) banner(null);
}

function readRoute() {
  const h = location.hash.startsWith('#/') ? location.hash.slice(2) : '';
  try { st.folder = h ? h.split('/').map(decodeURIComponent).join('/') : ''; } catch (_) { st.folder = ''; }
  st.sort = ['new', 'old', 'name'].includes(store('pc.sort')) ? store('pc.sort') : 'new';
  st.rec = store('pc.rec') !== '0';
  $('sort').value = st.sort; $('rec').checked = st.rec;
}

function markNavigation() {
  const inAlbum = location.hash.startsWith('#/') && location.hash.length > 2;
  for (const id of ['nav-home', 'nav-albums']) {
    const current = !STARRED && !HID && (id === 'nav-albums') === inAlbum;
    if (current) $(id).setAttribute('aria-current','page');
    else $(id).removeAttribute('aria-current');
  }
}
window.addEventListener('hashchange', markNavigation);
markNavigation();
function go(folder) { location.hash = '#/' + folder.split('/').filter(Boolean).map(encodeURIComponent).join('/'); }

window.addEventListener('hashchange', () => { readRoute(); if (st.lib) { render(); window.scrollTo(0, 0); } });
$('sort').addEventListener('change', (e) => { st.sort = e.target.value; store('pc.sort', st.sort); render(); });
$('rec').addEventListener('change', (e) => { st.rec = e.target.checked; store('pc.rec', st.rec ? '1' : '0'); render(); });

// ================================================================== адреса картинок

const imgUrl = (kind, ph) => isPendingId(ph[0]) ? pendingUrl(ph, 'thumb') + '?kind=' + kind + '&v=' + ph[4] : `/img/${kind}/${encodeURIComponent(ph[0])}?v=${ph[4]}`;
const origUrl = (ph, dl) => isPendingId(ph[0]) ? pendingUrl(ph, 'media') + (dl ? '?dl=1' : '') : `/img/o/${encodeURIComponent(ph[0])}${dl ? '?dl=1' : ''}`;

function thumbKind() {
  // сколько реальных пикселей занимает плитка -> ближайший размер эскиза
  // плотность экрана больше 2 на глаз не видна в мелких плитках, а файлы и декод — в разы тяжелее
  const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
  const px = L.tileH * dpr;
  if (px <= Z.sizes.s * 1.15) return 's';
  if (px <= Z.sizes.t * 1.15) return 't';
  return 'm';
}
// на весь экран: быстрое превью 720, затем 2048 и оригинал параллельно
const previewKind = () => 'p';

// ================================================================== отрисовка: шапка, папки

function render() {
  const lib = st.lib; if (!lib) return;
  const fi = st.folderIdx.get(st.folder) ?? 0;

  const crumbs = [el('a', null, HID ? 'Скрытые' : STARRED ? 'Избранное' : 'Все файлы')]; crumbs[0].href = '#/';
  if (st.folder) {
    let acc = '';
    for (const part of st.folder.split('/')) {
      acc = acc ? acc + '/' + part : part;
      const a = el('a', null, part); const target = acc; a.href = '#/';
      a.onclick = (e) => { e.preventDefault(); go(target); };
      crumbs.push(el('span', null, '/'), a);
    }
  }
  $('crumbs').replaceChildren(...crumbs);

  const fwrap = $('folders'); fwrap.replaceChildren();
  // в избранном и скрытых — только папки, где что-то есть
  const kids = HID || STARRED ? st.children[fi].filter((c) => st.totals[c] > 0) : st.children[fi];
  // В приложении папки открываются через нижнюю вкладку «Альбомы».
  fwrap.hidden = !$('phone-nav').hidden;
  for (const c of fwrap.hidden ? [] : kids) {
    const path = lib.folders[c];
    const card = el('a', 'folder'); card.href = '#/'; card.title = path;
    card.onclick = (e) => { e.preventDefault(); go(path); };
    const cover = el('div', 'cover');
    if (st.cover[c]) { const im = el('img'); im.loading = 'lazy'; im.decoding = 'async'; im.alt = ''; im.onerror = () => im.remove(); im.src = imgUrl('s', st.cover[c]); cover.append(im); }
    const name = el('div', 'fname', path.slice(path.lastIndexOf('/') + 1));
    name.append(el('small', null, count(st.totals[c])));
    card.append(cover, name); fwrap.append(card);
  }

  let list;
  if (st.rec) {
    const inTree = new Uint8Array(lib.folders.length);
    const stack = [fi];
    while (stack.length) { const f = stack.pop(); inTree[f] = 1; for (const c of st.children[f]) stack.push(c); }
    list = fi === 0 ? lib.photos : lib.photos.filter((p) => inTree[p[1]]);
  } else list = lib.photos.filter((p) => p[1] === fi);
  if (st.sort === 'old') list = list.slice().reverse();
  else if (st.sort === 'name') { const coll = new Intl.Collator('ru', { numeric: true }); list = list.slice().sort((a, b) => coll.compare(a[2], b[2])); }
  st.list = groupList(list);

  const videos = list.reduce((n, p) => n + (p[6] & F_VIDEO ? 1 : 0), 0);
  $('summary').hidden = !!window.PhotoCloudApp;
  $('summary').textContent = !window.PhotoCloudApp && list.length ? count(list.length) + (videos ? `, из них видео: ${videos.toLocaleString('ru')}` : '') + (st.rec && kids.length ? ' — с подпапками' : '') : '';
  $('empty').hidden = list.length > 0 || (!fwrap.hidden && kids.length > 0);
  $('empty').textContent = fwrap.hidden && kids.length && !st.rec
    ? 'Файлы находятся в подпапках. Откройте «Альбомы» или включите «Файлы из подпапок» в меню.'
    : HID ? 'Скрытых файлов нет' : STARRED ? 'В избранном пока ничего нет — добавьте файлы в избранное ☆' : 'Здесь пусто';

  relayout(false);
}

// ================================================================== группы (стопки)
// В ленте от группы — одна обложка (её выбрали первой) со значком и числом; нажатие раскрывает
// группу на месте обложки (обратно — после перезагрузки). Фото группы, видимые пользователю
// меньше чем по два, показываются как обычно.
const GX = { open: new Set(), pop: new Set(), of: new Map(), byId: new Map(), cover: new Map() };
function groupList(list) {
  const grp = st.lib.grp || {};
  GX.of = new Map(); GX.byId = new Map(); GX.cover = new Map();
  for (const ph of list) { const g = grp[ph[0]]; if (g) { if (!GX.of.has(g)) GX.of.set(g, []); GX.of.get(g).push(ph); } }
  if (!GX.of.size) return list;
  for (const [g, m] of GX.of) {
    if (m.length < 2) { GX.of.delete(g); continue; }
    GX.cover.set(g, m.find((x) => st.lib.cov.has(x[0])) || m[0]);
    for (const x of m) GX.byId.set(x[0], g);
  }
  const out = [];
  for (const ph of list) {
    const g = GX.byId.get(ph[0]);
    if (!g) { out.push(ph); continue; }
    const cover = GX.cover.get(g);
    if (ph !== cover) continue;                       // члены группы встают за обложкой
    out.push(cover);
    if (GX.open.has(g)) for (const x of GX.of.get(g)) if (x !== cover) out.push(x);
  }
  return out;
}
// дата для заголовков месяцев: у раскрытой группы — дата обложки (группа не рвётся месяцами)
function gdate(i) { const ph = st.list[i], g = GX.byId.get(ph[0]); return g ? GX.cover.get(g)[3] : ph[3]; }
const groupCollapsed = (ph) => { const g = GX.byId.get(ph[0]); return !!g && !GX.open.has(g) && GX.cover.get(g) === ph; };
function openGroup(i) {
  const ph = st.list[i], g = GX.byId.get(ph[0]); if (!g) return;
  GX.open.add(g);
  GX.pop = new Set(GX.of.get(g).filter((x) => x !== ph).map((x) => x[0]));
  // фото встают после обложки, всё выше неё не двигается — прокрутку не трогаем
  render();
  setTimeout(() => { GX.pop.clear(); }, 800);
}
// выбранные с учётом свёрнутых групп: выбрал обложку — значит всю группу
function selIds() {
  const out = [];
  for (const ph of st.list) {
    if (!SEL.set.has(ph[0])) continue;
    if (groupCollapsed(ph)) for (const x of GX.of.get(GX.byId.get(ph[0]))) out.push(x[0]); else out.push(ph[0]);
  }
  return [...new Set(out)];
}

function count(n) { return `${n.toLocaleString('ru')} файл${n % 10 === 1 && n % 100 !== 11 ? '' : (n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14)) ? 'а' : 'ов'}`; }
const monthKey = (ts) => { const d = new Date(ts * 1000); return d.getFullYear() * 12 + d.getMonth(); };
const dayKey = (ts) => {
  const d = new Date(ts * 1000);
  return d.getFullYear() * 10000 + (d.getMonth() + 1) * 100 + d.getDate();
};
const monthName = (k) => `${MONTHS[k % 12]} ${Math.floor(k / 12)}`;
const WEEKDAYS_SHORT = ['Вс.', 'Пн.', 'Вт.', 'Ср.', 'Чт.', 'Пт.', 'Сб.'];
const dayName = (ts) => {
  const d = new Date(ts * 1000);
  return `${d.getDate()} ${MONTHS_SHORT[d.getMonth()]}, ${WEEKDAYS_SHORT[d.getDay()]}`;
};

// ================================================================== виртуальная сетка
// В DOM только строки около экрана: десятки тысяч фото не тормозят ни телефон, ни комп.

const gridW = () => $('grid').clientWidth || document.documentElement.clientWidth;
const gridTop = () => $('grid').getBoundingClientRect().top + window.scrollY;

function layout() {
  const W = gridW(), cols = Z.cols;
  L.gap = cols >= 7 ? 1 : cols >= 5 ? 2 : 3;
  L.tileH = (W - L.gap * (cols - 1)) / cols;
  const mobile = matchMedia('(max-width: 700px), (pointer: coarse)').matches;
  const scale = mobile ? clamp(L.tileH / 80, 0.78, 1.25) : clamp(L.tileH / 160, 0.55, 1);
  $('grid').style.setProperty('--bs', scale.toFixed(3));
  $('grid').classList.toggle('compact-badges', mobile && L.tileH < 100);
  const rowH = L.tileH + L.gap;
  const rows = []; let y = 0;
  const byMonth = st.sort !== 'name';
  const list = st.list;
  let i = 0;
  while (i < list.length) {
    let end = list.length, month = -1;
    if (byMonth) {
      month = monthKey(gdate(i));
      end = i + 1;
      while (end < list.length && monthKey(gdate(end)) === month) end++;
      rows.push({ h: true, kind: 'month', month, n: end - i, start: i, top: y, height: HEAD_H }); y += HEAD_H;
      // Подписи дней остаются над фото, пустые разделительные плитки больше не создаются.
      const days = new Map();
      for (let s = i; s < end;) {
        const day = dayKey(gdate(s));
        let last = s + 1;
        while (last < end && dayKey(gdate(last)) === day) last++;
        days.set(s, { dayTs: gdate(s), start: s, n: last - s });
        s = last;
      }
      let slots = [];
      const flush = (nextIndex) => {
        if (!slots.length) return;
        const cells = slots; slots = [];
        const start = cells[0];
        const last = cells[cells.length - 1] + 1;
        const labels = [];
        for (let col = 0; col < cells.length; col++) {
          const k = cells[col], label = days.get(k);
          if (!label) continue;
          let span = 0;
          for (let j = col; j < cells.length && dayKey(gdate(cells[j])) === dayKey(label.dayTs); j++) span++;
          labels.push({ ...label, col, span });
        }
        const band = labels.length ? 30 : 0;
        rows.push({ h: false, start, end: last, month, slots: cells, labels, band,
          top: y, height: rowH + band });
        y += rowH + band;
      };
      const push = (slot, nextIndex) => {
        slots.push(slot);
        if (slots.length === cols) flush(nextIndex);
      };
      // Фотографии соседних дней занимают последовательные ячейки без разделителей.
      for (let k = i; k < end; k++) push(k, k + 1);
      flush(end);
    } else {
      // Сортировка по имени остаётся без календарной группировки.
      for (let s = i; s < end; s += cols) {
        rows.push({ h: false, start: s, end: Math.min(end, s + cols), month, top: y, height: rowH }); y += rowH;
      }
    }
    i = end;
  }
  L.rows = rows; L.height = y + 8;
  $('grid').style.height = L.height + 'px';
  document.documentElement.style.setProperty('--cols', cols);
}

function clearGrid() {
  for (const [, node] of L.rendered) cancelImgs(node);
  L.rendered.clear(); $('grid').replaceChildren();
}

function relayout(keepAnchor) {
  // keepAnchor: сохраняем на экране ту же фотографию (смена масштаба/экономии/поворот)
  const anchor = keepAnchor ? topVisibleIndex() : null;
  clearGrid(); layout();
  if (anchor) scrollToIndex(anchor.i, anchor.offset);
  draw(true); updateScrub();
}

function firstRowAt(y) {           // бинпоиск по top
  let lo = 0, hi = L.rows.length - 1, ans = L.rows.length;
  while (lo <= hi) { const mid = (lo + hi) >> 1; const r = L.rows[mid]; if (r.top + r.height >= y) { ans = mid; hi = mid - 1; } else lo = mid + 1; }
  return ans;
}

function rowOfIndex(idx) {
  // последняя строка, начинающаяся не позже idx (у заголовка start = первый файл месяца)
  let lo = 0, hi = L.rows.length - 1, ans = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (L.rows[mid].start <= idx) { ans = mid; lo = mid + 1; } else hi = mid - 1;
  }
  return L.rows[ans] && L.rows[ans].h ? Math.min(ans + 1, L.rows.length - 1) : ans;
}

const galleryHeader = document.querySelector('.top');
function topVisibleIndex() {
  const y = window.scrollY - gridTop() + galleryHeader.offsetHeight;
  const ri = firstRowAt(Math.max(0, y));
  for (let k = ri; k < L.rows.length; k++) if (!L.rows[k].h && L.rows[k].end > L.rows[k].start) { return { i: L.rows[k].start, offset: L.rows[k].top - Math.max(0, y) }; }
  return null;
}

function scrollToIndex(i, offset = 0) {
  const r = L.rows[rowOfIndex(i)]; if (!r) return;
  window.scrollTo(0, gridTop() + r.top - offset - galleryHeader.offsetHeight);
}

// Скрыли, сгруппировали, пометили — лента пересобирается, но экран остаётся на месте:
// запоминаем первое фото у верха экрана, которое никуда не денется (skip — уходящие),
// и после пересборки ставим его строку на ту же высоту.
function keepPlace(skip) {
  if (window.scrollY < 10) return null;                   // в самом верху — и так на месте
  const vis = topVisibleIndex(); if (!vis) return null;
  for (let i = Math.max(0, vis.i - Z.cols); i < st.list.length; i++) {
    const ph = st.list[i];
    if (skip && skip.has(ph[0])) continue;
    const r = L.rows[rowOfIndex(i)]; if (!r) return null;
    const top = gridTop() + r.top - window.scrollY;
    if (top + r.height < galleryHeader.offsetHeight) continue;   // строка уже ушла под шапку
    return { id: ph[0], top };
  }
  return null;
}
function restorePlace(a) {
  if (!a || !st.list) return;
  let i = st.list.findIndex((p) => p[0] === a.id);
  if (i < 0) { const g = GX.byId.get(a.id); if (g) i = st.list.indexOf(GX.cover.get(g)); }   // ушло в свёрнутую группу
  if (i < 0) return;
  const r = L.rows[rowOfIndex(i)]; if (!r) return;
  window.scrollTo(0, gridTop() + r.top - a.top);
  draw(true); updateScrub();
}

function draw(force, tiles) {
  if ($('main').hidden || !st.lib) return;
  if (force) gridPrefetchSoon();
  const y = window.scrollY, gt = gridTop(), vh = window.innerHeight;
  L.lastY = y;
  // картинки грузим прямо во время прокрутки; пауза только пока тащат ползунок по датам
  // (там за кадр пролетают тысячи строк, и запросы были бы впустую)
  L.fast = L.scrubbing;
  clearTimeout(L.idleT);
  if (L.fast) L.idleT = setTimeout(() => { L.fast = false; loadVisible(true); }, 120);

  const y0 = y - gt - vh * BUFFER, y1 = y - gt + vh * (1 + BUFFER);
  const a = firstRowAt(Math.max(0, y0));
  const keep = new Set();
  for (let k = a; k < L.rows.length && L.rows[k].top <= y1; k++) {
    keep.add(k);
    if (!L.rendered.has(k)) { const node = buildRow(L.rows[k], tiles); L.rendered.set(k, node); $('grid').append(node); }
  }
  for (const [k, node] of L.rendered) if (!keep.has(k)) { cancelImgs(node); node.remove(); L.rendered.delete(k); }
  if (!L.fast) {
    loadVisible(false);
    clearTimeout(L.bufT); L.bufT = setTimeout(() => loadVisible(true), 200);
  }
  // недогруженные плитки, уехавшие далеко за экран, отменяем сразу — освобождаем очередь
  for (const [, node] of L.rendered) {
    const r = node.getBoundingClientRect();
    if (r.bottom < -vh * 0.5 || r.top > vh * 1.5) cancelImgs(node);
  }
  const full = L.rows.length > 0 && y > 1 && y >= gt - 20;
  scrollBanner(full, y);
  pill(a, full);
}

function buildRow(r, tiles) {
  if (r.h) {
    const h = el('div', 'mhead', monthName(r.month));
    h.append(el('span', null, r.n.toLocaleString('ru')));
    h.dataset.start = r.start; h.dataset.n = r.n;
    const c = el('button', 'mcheck'); c.type = 'button';
    c.setAttribute('aria-label', 'Выбрать весь месяц');
    c.title = 'Выбрать весь месяц';
    c.addEventListener('click', (e) => { e.stopPropagation(); selMonth(r.start, r.n); });
    h.prepend(c);
    if (SEL.on && monthAllSel(r.start, r.n)) h.classList.add('sel');
    h.style.transform = `translateY(${r.top}px)`;
    return h;
  }
  const row = el('div', 'trow');
  row.style.transform = `translateY(${r.top}px)`;
  row.style.height = (L.tileH + (r.band || 0)) + 'px';
  row.style.paddingTop = (r.band || 0) + 'px'; row.style.gap = L.gap + 'px';
  for (const label of r.labels || []) {
    const d = el('div', 'dhead');
    d.dataset.start = label.start; d.dataset.n = label.n;
    d.style.left = (label.col * (L.tileH + L.gap)) + 'px';
    d.style.width = (label.span * (L.tileH + L.gap) - L.gap) + 'px';
    d.title = dayName(label.dayTs);
    const c = el('button', 'mcheck'); c.type = 'button';
    c.setAttribute('aria-label', 'Выбрать весь день'); c.title = 'Выбрать весь день';
    c.addEventListener('click', e => { e.stopPropagation(); selMonth(label.start, label.n); });
    d.append(c, el('span', 'dhead-text', dayName(label.dayTs)));
    if (SEL.on && monthAllSel(label.start, label.n)) d.classList.add('sel');
    row.append(d);
  }
  const kind = thumbKind();
  for (const slot of r.slots || Array.from({ length: r.end - r.start }, (_, offset) => r.start + offset)) {
    const i = slot, ph = st.list[i];
    const previous = tiles?.get(i);
    if (previous) { row.append(previous); continue; }
    const b = el('button', 'tile'); b.type = 'button'; b.dataset.i = i; b.title = ph[2];
    if (SEL.set.has(ph[0])) b.classList.add('sel');
    const img = el('img'); img.alt = ''; img.decoding = 'async'; img.draggable = false; img.dataset.src = imgUrl(kind, ph);
    img.onload = () => { img.classList.add('ok'); img.dataset.loaded = '1'; b.classList.remove('broken'); };
    img.onerror = () => { if (img.getAttribute('src')) thumbFailed(img); };
    b.append(img);
    if (STAR.ids.has(ph[0])) b.append(el('span', 'sbadge', '★'));
    if (HID && MARK.ids.has(ph[0])) { b.classList.add('marked'); b.append(markBadge()); }
    const g = GX.byId.get(ph[0]);
    if (g) {
      // значок с числом — только на первом фото группы (и у свёрнутой, и у раскрытой); у остальных — без значка
      if (GX.cover.get(g) === ph) {
        b.classList.add('grouped');
        const gb = el('span', 'gbadge'); gb.append(GROUP_SVG.cloneNode(true), String(GX.of.get(g).length));
        b.append(gb);
        if (groupCollapsed(ph)) b.title = `${ph[2]} — группа из ${GX.of.get(g).length}, нажми, чтобы раскрыть`;
      }
      if (GX.pop.has(ph[0])) { b.classList.add('pop'); b.style.animationDelay = Math.min(300, (i - r.start) * 30) + 'ms'; }
    }
    if (ph[6] & F_VIDEO) b.append(el('span', 'vbadge', '▶'));
    else if (ph[6] & F_LIVE) b.append(el('span', 'lbadge'));
    row.append(b);
  }
  return row;
}

function screenPending() {
  // на экране есть эскизы, которые запрошены и ещё не пришли
  const vh = window.innerHeight;
  for (const [, node] of L.rendered) {
    const r = node.getBoundingClientRect();
    if (r.bottom <= 0 || r.top >= vh) continue;
    for (const img of node.querySelectorAll('img')) if (img.getAttribute('src') && !img.dataset.loaded) return true;
  }
  return false;
}

function loadVisible(withBuffer, wait = 0) {
  if (L.fast) return;
  // во время прокрутки запрашиваем только то, что на экране; запас сверху/снизу — когда
  // прокрутка замрёт на 200 мс И эскизы на экране догрузятся. Сервер отдаёт сетку «сначала
  // самые свежие запросы», и запас, запрошенный раньше времени, обгонял бы видимые плитки.
  if (withBuffer && wait < 40 && screenPending()) {
    loadVisible(false);
    clearTimeout(L.bufT); L.bufT = setTimeout(() => loadVisible(true, wait + 1), 150);
    return;
  }
  const vh = window.innerHeight, margin = withBuffer ? vh * BUFFER : vh * 0.25;
  for (const [, node] of L.rendered) {
    const r = node.getBoundingClientRect();
    if (r.bottom < -margin || r.top > vh + margin) continue;
    const onScreen = r.bottom > 0 && r.top < vh;
    for (const img of node.querySelectorAll('img')) {
      if (img.getAttribute('src')) continue;
      img.fetchPriority = onScreen ? 'high' : 'low';
      img.src = img.dataset.src;
    }
  }
}

function cancelImgs(node) {
  // недогруженные картинки отменяем, чтобы не тратить канал на то, что уже уехало с экрана
  for (const img of node.querySelectorAll('img')) if (!img.dataset.loaded && img.getAttribute('src')) img.removeAttribute('src');
}

// Эскиз не загрузился (компьютер был занят, сеть моргнула) — повторяем аккуратно:
// через 1 / 3 / 8 с, не больше двух повторов одновременно и только для плиток,
// которые всё ещё на экране. После трёх неудач показываем ⚠.
const RETRY_DELAYS = [1000, 3000, 8000];
const RQ = { queue: [], active: 0 };
let checkT = 0;
function checkPcSoon() {
  // эскиз не пришёл — возможно, компьютер выключили: проверяем сразу, а не через 30 с
  if (checkT || st.pc === 'down' || st.pc === 'waking') return;
  checkT = setTimeout(() => { checkT = 0; poll(); }, 300);
}
function thumbFailed(img) {
  const n = +(img.dataset.tries || 0);
  img.removeAttribute('src');
  if (st.pc === 'down' || st.pc === 'waking') {
    // компьютер выключен: не тратим попытки, перезапросим всё разом, когда он включится
    img.dataset.err = '1'; return;
  }
  checkPcSoon();
  if (n >= RETRY_DELAYS.length) { img.parentElement.classList.add('broken'); img.dataset.err = '1'; return; }
  img.dataset.tries = n + 1;
  setTimeout(() => { RQ.queue.push(img); pumpRetries(); }, RETRY_DELAYS[n]);
}
function pumpRetries() {
  while (RQ.active < 2 && RQ.queue.length) {
    const img = RQ.queue.shift();
    if (!img.isConnected || img.dataset.loaded) continue;       // плитка уже уехала из ленты
    const r = img.getBoundingClientRect();
    if (r.bottom < -innerHeight || r.top > innerHeight * 2) {    // далеко от экрана — загрузится, когда вернёмся
      continue;
    }
    RQ.active++;
    const done = () => { RQ.active--; img.removeEventListener('load', done); img.removeEventListener('error', done); pumpRetries(); };
    img.addEventListener('load', done); img.addEventListener('error', done);
    img.src = img.dataset.src;
  }
}

function retryBroken() {
  for (const [, node] of L.rendered) for (const img of node.querySelectorAll('img[data-err]')) {
    delete img.dataset.err; delete img.dataset.tries; img.parentElement.classList.remove('broken'); img.src = img.dataset.src;
  }
}

let rafPending = false;
// Обновил страницу — лента на том же месте: фото у верха экрана запоминаем во вкладке
// (sessionStorage — у каждой вкладки своё) и после загрузки списка ставим его туда же.
// Обычное восстановление прокрутки браузера тут не работает: лента строится уже после загрузки.
try { history.scrollRestoration = 'manual'; } catch (_) {}
const placeKey = () => location.pathname + location.hash + '|' + st.sort + '|' + (st.rec ? 1 : 0);
let placeT = 0;
function savePlace() {
  clearTimeout(placeT); placeT = 0;
  if (!st.list || $('main').hidden) return;
  try {
    const a = keepPlace(null);
    if (a) sessionStorage.setItem('pc.place', JSON.stringify({ k: placeKey(), ...a }));
    else sessionStorage.removeItem('pc.place');
  } catch (_) {}
}
function loadPlace() {
  try { const a = JSON.parse(sessionStorage.getItem('pc.place') || 'null'); return a && a.k === placeKey() ? a : null; }
  catch (_) { return null; }
}
window.addEventListener('pagehide', savePlace);
document.addEventListener('visibilitychange', () => { if (document.hidden) savePlace(); });

window.addEventListener('scroll', () => {
  if (!placeT) placeT = setTimeout(savePlace, 400);
  gridPrefetchSoon();
  if (rafPending) return; rafPending = true;
  requestAnimationFrame(() => { rafPending = false; draw(false); updateScrub(); });
}, { passive: true });

// Прокрутка остановилась на 0,2 с — заранее качаем быстрые превью видимых плиток (~10 КБ),
// чтобы тап сразу показывал «Превью». Только после того как догрузились эскизы на экране,
// по два запроса, с низким приоритетом; прокрутка или открытие фото всё обрывает.
const GP = { t: 0, ctl: null, tries: 0 };
const prefetched = new Set();         // быстрые превью, которые уже лежат в кэше браузера
function gridPrefetchSoon() {
  clearTimeout(GP.t);
  if (GP.ctl) { GP.ctl.abort(); GP.ctl = null; }
  GP.tries = 0;
  GP.t = setTimeout(gridPrefetch, 200);
}
async function gridPrefetch() {
  if ($('main').hidden || !$('viewer').hidden || !st.lib || L.fast) return;
  const vh = window.innerHeight, want = [];
  let pending = false;
  for (const [, node] of L.rendered) {
    for (const tile of node.querySelectorAll('.tile')) {
      const r = tile.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= vh) continue;
      const img = tile.querySelector('img');
      if (img && !img.dataset.loaded && !img.dataset.err) pending = true;
      const ph = st.list[+tile.dataset.i];
      if (!ph || (ph[6] & F_VIDEO)) continue;
      const u = imgUrl('q', ph) + '&n=p';
      if (!prefetched.has(u)) want.push(u);
    }
  }
  if (pending && GP.tries++ < 25) { GP.t = setTimeout(gridPrefetch, 200); return; }   // сначала эскизы
  if (!want.length) return;
  const ctl = GP.ctl = new AbortController();
  const worker = async () => {
    while (want.length && !ctl.signal.aborted) {
      const u = want.shift();
      try {
        const r = await fetch(u, { signal: ctl.signal, priority: 'low', headers: { 'X-PF': 'grid' }, credentials: 'same-origin' });
        await r.arrayBuffer();
        if (r.ok) prefetched.add(u);
      } catch (_) { return; }
    }
  };
  await Promise.all([worker(), worker()]);
  if (GP.ctl === ctl) GP.ctl = null;
}

$('grid').addEventListener('click', (e) => {
  const t = e.target.closest('.tile'); if (!t) return;
  if (Date.now() < SEL.ignoreClick) return;                 // клик после долгого нажатия
  if (SEL.on) { selClick(+t.dataset.i, e.shiftKey); return; }
  const ph = st.list[+t.dataset.i];
  if (ph && groupCollapsed(ph)) { openGroup(+t.dataset.i); return; }   // свёрнутая группа — раскрыть
  openViewer(+t.dataset.i);
});

// ================================================================== выбор фото (скрыть / вернуть)
// Телефон: долгое нажатие на фото — режим выбора и само фото; не отпуская палец, ведём —
// выбираются фото, через которые прошёл палец (по диагонали соседние не задеваем: считается
// только середина плитки); у края экрана лента прокручивается сама. Касание — выбрать/снять.
// Компьютер: меню ⋯ → «Выбрать фото», клик — выбрать/снять, Shift+клик — все между этим и
// предыдущим по порядку строк. Сверху — «✕ Выбрано N» и действие.
// anchor — последнее фото, по которому кликнули, anchorOn — выбрали его этим кликом или сняли
const SEL = { on: false, set: new Set(), anchor: -1, anchorOn: true, drag: null, press: null, ignoreClick: 0, raf: 0 };
const LONG_PRESS = 450;
const SEL_EDGE = 0.15;      // протягивание: у краёв плитки (доля стороны) фото не выбирается

function selUpdate() {
  const row = document.querySelector('.top > .row');
  // панель выбора — той же высоты, что строка, которую она заменяет: лента не сдвигается под пальцем
  if (SEL.on && !row.hidden) $('selbar').style.minHeight = row.offsetHeight + 'px';
  $('selbar').hidden = !SEL.on;
  row.hidden = SEL.on;
  $('grid').classList.toggle('selmode', SEL.on);
  $('sel-n').textContent = `Выбрано: ${SEL.set.size.toLocaleString('ru')}`;
  for (const id of ['sel-download', 'sel-hide', 'sel-show', 'sel-star', 'sel-unstar', 'sel-del']) $(id).disabled = !SEL.set.size;
  const ids = selIds();
  $('sel-group').disabled = ids.length < 2;
  // «Разгруппировать» — если среди выбранных есть фото из группы
  $('sel-ungroup').hidden = !st.me || st.me.role !== 'admin' || ![...SEL.set].some((id) => GX.byId.has(id));
  // «Не удалять» — когда среди выбранных есть помеченные на удаление
  $('sel-undel').hidden = !HID || !st.me || !st.me.can_delete || ![...SEL.set].some((id) => MARK.ids.has(id));
  for (const h of $('grid').querySelectorAll('.mhead, .dhead')) h.classList.toggle('sel', SEL.on && monthAllSel(+h.dataset.start, +h.dataset.n));
}
function selStart() { if (!st.me) return false; SEL.on = true; hideMenu(); selUpdate(); return true; }
function selEnd() {
  SEL.on = false; SEL.set.clear(); SEL.anchor = -1; SEL.drag = null;
  for (const t of $('grid').querySelectorAll('.tile.sel')) t.classList.remove('sel');
  selUpdate();
}
function selMark(i, on) {
  const ph = st.list[i]; if (!ph) return;
  if (on) SEL.set.add(ph[0]); else SEL.set.delete(ph[0]);
  const t = $('grid').querySelector(`.tile[data-i="${i}"]`);
  if (t) t.classList.toggle('sel', on);
}
function selClick(i, shift) {
  const ph = st.list[i]; if (!ph) return;
  if (shift && SEL.anchor >= 0 && SEL.anchor !== i) {
    // все между предыдущим и этим — по порядку в ленте, то есть по строкам; как с предыдущим:
    // его выбрали — выбираем, сняли — снимаем
    const [a, b] = SEL.anchor < i ? [SEL.anchor, i] : [i, SEL.anchor];
    for (let k = a; k <= b; k++) selMark(k, SEL.anchorOn);
  } else { SEL.anchorOn = !SEL.set.has(ph[0]); selMark(i, SEL.anchorOn); }
  SEL.anchor = i;
  selUpdate();
}
function monthAllSel(start, n) {
  for (let k = start; k < start + n; k++) if (!st.list[k] || !SEL.set.has(st.list[k][0])) return false;
  return n > 0;
}
function selMonth(start, n) {
  const on = !monthAllSel(start, n);                        // всё уже выбрано — снять, иначе — выбрать всё
  for (let k = start; k < start + n; k++) selMark(k, on);
  SEL.anchor = start + n - 1; SEL.anchorOn = on;
  selUpdate();
}
$('sel-x').addEventListener('click', () => selEnd());
// Скачиваем оригиналы, не превью. От 51 файла браузер получает один
// потоковый ZIP: POST выдаёт привязанный к сессии одноразовый адрес, GET
// скачивается самим браузером без буферизации всего архива в JS.
function clickDownload(url, filename) {
  const link = document.createElement('a');
  link.href = url;
  if (filename) link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
}
async function selDownload() {
  const ids = selIds();              // учесть скрытых участников свёрнутых групп
  if (!ids.length) return;
  const btn = $('sel-download');
  btn.disabled = true;
  try {
    if (ids.length <= 50) {
      const names = new Map(st.list.map((ph) => [ph[0], ph[2]]));
      for (const members of GX.of.values()) for (const ph of members) names.set(ph[0], ph[2]);
      // Все клики внутри исходного нажатия: браузер может попросить разрешить
      // несколько скачиваний подряд, поэтому не используем setTimeout.
      for (const id of ids) clickDownload(origUrl([id], true), names.get(id));
      busyBanner('Скачивание ' + count(ids.length) + ' отдельно. Если браузер спросит — разреши несколько загрузок.');
    } else {
      const response = await api('/api/download/prepare', { method: 'POST', body: { ids } });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        banner(error.detail || 'Не удалось подготовить ZIP (' + response.status + ')', null, null, true);
        return;
      }
      const data = await response.json();
      clickDownload(data.url);
      busyBanner('Создаётся ZIP-архив из ' + count(data.count) + '. Загрузка начнётся автоматически.');
    }
  } catch (_error) {
    banner('Не удалось начать скачивание', null, null, true);
  } finally {
    btn.disabled = false;
  }
}
$('sel-download').addEventListener('click', selDownload);

document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && SEL.on && gridActive()) selEnd(); });

async function selApply(hide) {
  const ids = selIds(); if (!ids.length) return;
  const n = ids.length.toLocaleString('ru');
  if (hide && !confirm(`Скрыть выбранные файлы (${n})? Они пропадут из галереи только у вас (у других останутся), файлы на компьютере не трогаются. Вернуть можно в меню ⋯ → «Скрытые».`)) return;
  const btn = hide ? $('sel-hide') : $('sel-show'); btn.disabled = true;
  try {
    const r = await api(hide ? '/api/hide' : '/api/unhide', { method: 'POST', body: { ids } });
    if (!r.ok) { banner(`Не получилось (${r.status})`, null, null, true); btn.disabled = false; return; }
    const place = keepPlace(new Set(ids));
    selEnd();
    await loadLibrary();
    if (HID) await loadMarks();                               // вернули в галерею — пометка снята
    banner(hide ? `Скрыто: ${n}` : `Возвращено в галерею: ${n}`);
    restorePlace(place);
    setTimeout(() => { if (/^(Скрыто|Возвращено)/.test($('banner-text').textContent)) banner(null); }, 3000);
  } catch (_) { btn.disabled = false; }
}
$('sel-hide').addEventListener('click', () => selApply(true));
$('sel-show').addEventListener('click', () => selApply(false));
$('sel-star').addEventListener('click', () => selStar(true));
$('sel-del').addEventListener('click', () => selMarkDelete(true));
$('sel-group').addEventListener('click', () => selGroup(true));
$('sel-ungroup').addEventListener('click', () => selGroup(false));
const GROUP_SVG = $('sel-group').querySelector('svg');
async function selGroup(make) {
  const ids = selIds();                                     // по порядку в ленте: первое — обложка
  if (make && ids.length < 2) return;
  const btn = make ? $('sel-group') : $('sel-ungroup'); btn.disabled = true;
  try {
    const r = await api(make ? '/api/group' : '/api/ungroup', { method: 'POST', body: { ids } });
    if (!r.ok) { const j = await r.json().catch(() => ({})); banner(j.error || `Не получилось (${r.status})`, null, null, true); btn.disabled = false; return; }
    const place = keepPlace(make ? new Set(ids.slice(1)) : null);   // обложка (первое) остаётся
    selEnd(); await loadLibrary();
    banner(make ? `Сгруппировано: ${ids.length}` : 'Группа разобрана');
    restorePlace(place);
    setTimeout(() => { if (/^(Сгруппировано|Группа разобрана)/.test($('banner-text').textContent)) banner(null); }, 3000);
  } catch (_) { btn.disabled = false; }
}
$('sel-undel').addEventListener('click', () => selMarkDelete(false));

// ================================================================== «удалить окончательно» (галерея и /hidden)
// Пока только пометка в базе: удалять с компьютера будет отдельный клиент на ПК, он и решает.
// Помеченные — с красной корзиной и бледнее; «Не удалять» или «вернуть в галерею» снимает пометку.
const MARK = { ids: new Set() };
const TRASH_SVG = $('sel-del').querySelector('svg');
function markBadge() { const s = el('span', 'dbadge'); s.append(TRASH_SVG.cloneNode(true)); s.title = 'Помечено на удаление'; return s; }
async function loadMarks() {
  try { const j = await (await api('/api/marks')).json(); MARK.ids = new Set(j.ids || []);
    for (const item of st.pendingItems) if (item.delete_at) MARK.ids.add('upload:' + item.id);
    paintMarks(); } catch (_) {}
}
function paintMarks() {
  for (const t of $('grid').querySelectorAll('.tile')) {
    const ph = st.list[+t.dataset.i]; if (!ph) continue;
    const on = MARK.ids.has(ph[0]), b = t.querySelector('.dbadge');
    t.classList.toggle('marked', on);
    if (on && !b) t.append(markBadge()); else if (!on && b) b.remove();
  }
}
function confirmMarkDelete(n) {
  const panel = $('mark-panel');
  if (panel.open) return false;
  $('mark-count').textContent = 'Выбрано файлов: ' + n;
  panel.returnValue = '';
  panel.showModal();
  return new Promise(resolve => {
    panel.addEventListener('close', () => resolve(panel.returnValue === 'mark'), { once: true });
  });
}
async function selMarkDelete(on) {
  const ids = selIds(); if (!ids.length) return;
  const n = ids.length.toLocaleString('ru');
  if (on && !(await confirmMarkDelete(n))) return;
  const btn = on ? $('sel-del') : $('sel-undel'); btn.disabled = true;
  try {
    const pending = ids.filter(isPendingId), archived = ids.filter(id => !isPendingId(id));
    for (const [url, part] of [['/api/upload/marks', pending], ['/api/marks', archived]]) {
      if (!part.length) continue;
      const r = await api(url, { method: 'POST', body: { ids: part, on } });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        banner(j.detail || j.error || `Не получилось (${r.status})`, null, null, true);
        selEnd(); await loadLibrary(); await refreshPendingGallery(); btn.disabled = false; return;
      }
    }
    const place = keepPlace(on ? new Set(ids) : null);
    selEnd(); await loadLibrary(); await refreshPendingGallery();
    banner(on ? `Помечено на удаление: ${n}` : `Пометка снята: ${n}`);
    restorePlace(place);
    setTimeout(() => { if (/^(Помечено|Пометка)/.test($('banner-text').textContent)) banner(null); }, 3000);
  } catch (_) { btn.disabled = false; }
}
$('sel-unstar').addEventListener('click', () => selStar(false));

// ================================================================== избранное
// У каждого пользователя своё: сервер хранит пути его избранных файлов. Здесь — id для
// звёздочек на плитках и в просмотре; /starred — та же галерея только с избранным.
const STAR = { ids: new Set(), dirty: false };
async function loadStars() {
  try { const j = await (await api('/api/starred')).json(); STAR.ids = new Set(j.ids || []); paintStars(); } catch (_) {}
}
function paintStars() {
  for (const t of $('grid').querySelectorAll('.tile')) {
    const ph = st.list[+t.dataset.i]; if (!ph) continue;
    const on = STAR.ids.has(ph[0]), b = t.querySelector('.sbadge');
    if (on && !b) t.append(el('span', 'sbadge', '★')); else if (!on && b) b.remove();
  }
  if (!$('viewer').hidden) starBtn();
}
function starBtn() {
  const ph = st.list[V.i], on = !!ph && STAR.ids.has(ph[0]);
  $('v-star').hidden = HID || st.me?.role !== 'admin';
  $('v-star').classList.toggle('on', on);
  $('v-star').title = $('v-star').ariaLabel = on ? 'Убрать из избранного' : 'В избранное';
}
async function setStar(ids, on) {
  const r = await api('/api/star', { method: 'POST', body: { ids, on } });
  if (!r.ok) { banner(`Не получилось (${r.status})`, null, null, true); return false; }
  for (const id of ids) { if (on) STAR.ids.add(id); else STAR.ids.delete(id); }
  paintStars();
  return true;
}
async function selStar(on) {
  const ids = selIds(); if (!ids.length) return;
  const btn = on ? $('sel-star') : $('sel-unstar'); btn.disabled = true;
  try {
    if (!(await setStar(ids, on))) { btn.disabled = false; return; }
    const n = ids.length.toLocaleString('ru');
    const place = STARRED && !on ? keepPlace(new Set(ids)) : null;
    selEnd();
    if (STARRED) { await loadLibrary(); await refreshPendingGallery(); }
    banner(on ? `В избранном: +${n}` : `Убрано из избранного: ${n}`);
    restorePlace(place);
    setTimeout(() => { if (/избранн/.test($('banner-text').textContent)) banner(null); }, 3000);
  } catch (_) { btn.disabled = false; }
}
$('v-star').addEventListener('click', async () => {
  const ph = st.list[V.i]; if (!ph) return;
  const on = !STAR.ids.has(ph[0]);
  if (await setStar([ph[0]], on).catch(() => false)) STAR.dirty = STAR.dirty || STARRED;
});

// --- палец: долгое нажатие и протягивание
function tileAt(cx, cy) {
  // плитка под точкой, только если точка в её середине (без 15 % у краёв): идя по диагонали
  // через угол, соседние плитки не цепляем
  const t = document.elementFromPoint(cx, cy); const tile = t && t.closest && t.closest('.tile');
  if (!tile || !$('grid').contains(tile)) return -1;
  const r = tile.getBoundingClientRect(), m = Math.min(r.width, r.height) * SEL_EDGE;
  return cx > r.left + m && cx < r.right - m && cy > r.top + m && cy < r.bottom - m ? +tile.dataset.i : -1;
}
function dragTo(cx, cy) {
  // путь пальца — в координатах страницы (с учётом прокрутки), шагами по 1/6 плитки
  const d = SEL.drag, px = cx, py = cy + window.scrollY;
  const dx = px - d.px, dy = py - d.py, len = Math.hypot(dx, dy);
  const steps = Math.max(1, Math.ceil(len / Math.max(4, L.tileH / 6)));
  for (let k = 1; k <= steps; k++) {
    const i = tileAt(d.px + dx * k / steps, d.py + dy * k / steps - window.scrollY);
    if (i >= 0 && i !== d.last) { selMark(i, d.add); d.last = i; }
  }
  d.px = px; d.py = py; d.cx = cx; d.cy = cy;
  selUpdate();
}
function autoScroll() {
  SEL.raf = 0;
  const d = SEL.drag; if (!d) return;
  const top = galleryHeader.offsetHeight, zone = 70;
  let v = 0;
  if (d.cy < top + zone) v = -Math.ceil((top + zone - d.cy) / 4);
  else if (d.cy > innerHeight - zone) v = Math.ceil((d.cy - innerHeight + zone) / 4);
  if (!v) return;
  window.scrollBy(0, clamp(v, -24, 24));
  dragTo(d.cx, d.cy);
  SEL.raf = requestAnimationFrame(autoScroll);
}
$('grid').addEventListener('touchstart', (e) => {
  if (e.touches.length !== 1 || !st.me) {
    clearTimeout(SEL.press && SEL.press.t); SEL.press = null;
    if (SEL.drag) { SEL.drag = null; cancelAnimationFrame(SEL.raf); SEL.raf = 0; }   // второй палец — щипок
    return;
  }
  const t0 = e.touches[0], tile = e.target.closest('.tile'); if (!tile) return;
  const i = +tile.dataset.i, x = t0.clientX, y = t0.clientY;
  clearTimeout(SEL.press && SEL.press.t);
  SEL.press = { x, y, t: setTimeout(() => {
    SEL.press = null;
    if (!gridActive() || Z.pinch) return;
    if (!SEL.on) selStart();
    const ph = st.list[i]; if (!ph) return;
    const add = !SEL.set.has(ph[0]);
    selMark(i, add); SEL.anchor = i; SEL.anchorOn = add;
    SEL.drag = { add, last: i, px: x, py: y + window.scrollY, cx: x, cy: y };
    if (navigator.vibrate) navigator.vibrate(20);
    selUpdate();
  }, LONG_PRESS) };
}, { passive: true });
$('grid').addEventListener('touchmove', (e) => {
  const t0 = e.touches[0];
  if (SEL.press && (e.touches.length > 1 || Math.hypot(t0.clientX - SEL.press.x, t0.clientY - SEL.press.y) > 10)) {
    clearTimeout(SEL.press.t); SEL.press = null;           // начали листать — это не долгое нажатие
  }
  if (!SEL.drag || e.touches.length !== 1) return;
  e.preventDefault();                                     // пока выбираем, лента сама не листается
  dragTo(t0.clientX, t0.clientY);
  if (!SEL.raf) SEL.raf = requestAnimationFrame(autoScroll);
}, { passive: false });
function touchDone(e) {
  if (SEL.press) { clearTimeout(SEL.press.t); SEL.press = null; }
  if (SEL.drag) {
    SEL.drag = null; cancelAnimationFrame(SEL.raf); SEL.raf = 0;
    // палец отпустили — это не касание (клик браузер шлёт сразу после touchend, если вообще шлёт)
    SEL.ignoreClick = Date.now() + 250;
    if (e.cancelable) e.preventDefault();
  }
}
$('grid').addEventListener('touchend', touchDone, { passive: false });
$('grid').addEventListener('touchcancel', touchDone, { passive: false });
// мышь: зажал левую кнопку на фото — то же, что долгое нажатие пальцем (выбор и протягивание)
$('grid').addEventListener('pointerdown', (e) => {
  if (e.pointerType !== 'mouse' || e.button !== 0 || !st.me) return;
  const tile = e.target.closest('.tile'); if (!tile) return;
  const i = +tile.dataset.i, x = e.clientX, y = e.clientY;
  clearTimeout(SEL.press && SEL.press.t);
  SEL.press = { x, y, mouse: true, t: setTimeout(() => {
    SEL.press = null;
    if (!gridActive()) return;
    if (!SEL.on) selStart();
    const ph = st.list[i]; if (!ph) return;
    const add = !SEL.set.has(ph[0]);
    selMark(i, add); SEL.anchor = i; SEL.anchorOn = add;
    SEL.drag = { add, last: i, px: x, py: y + window.scrollY, cx: x, cy: y, mouse: true };
    selUpdate();
  }, LONG_PRESS) };
});
document.addEventListener('pointermove', (e) => {
  if (e.pointerType !== 'mouse') return;
  if (SEL.press && SEL.press.mouse && Math.hypot(e.clientX - SEL.press.x, e.clientY - SEL.press.y) > 6) {
    clearTimeout(SEL.press.t); SEL.press = null;
  }
  if (!SEL.drag || !SEL.drag.mouse) return;
  e.preventDefault();
  dragTo(e.clientX, e.clientY);
  if (!SEL.raf) SEL.raf = requestAnimationFrame(autoScroll);
});
document.addEventListener('pointerup', (e) => {
  if (e.pointerType !== 'mouse') return;
  if (SEL.press && SEL.press.mouse) { clearTimeout(SEL.press.t); SEL.press = null; }
  if (SEL.drag && SEL.drag.mouse) {
    SEL.drag = null; cancelAnimationFrame(SEL.raf); SEL.raf = 0;
    SEL.ignoreClick = Date.now() + 250;                     // отпустили кнопку — это не клик
  }
});
document.addEventListener('selectstart', (e) => { if (SEL.drag) e.preventDefault(); });   // не выделять текст, пока ведём
$('grid').addEventListener('contextmenu', (e) => { if (e.target.closest('.tile') && (SEL.on || SEL.press)) e.preventDefault(); });

// плашка с текущим месяцем при прокрутке
let pillT = 0;
function pill(rowIdx, full) {
  const date = $('pill');
  clearTimeout(pillT);
  const r = full && st.sort !== 'name' && L.rows[Math.min(rowIdx + 1, L.rows.length - 1)];
  date.classList.toggle('retracted', !r);
  if (!r) return;
  const label = monthName(r.month);
  if (date.textContent !== label) date.textContent = label;
  pillT = setTimeout(() => date.classList.add('retracted'), 1200);
}

// ================================================================== ползунок по датам

const scrubH = 44;
function scrubRange() {
  const top = galleryHeader.offsetHeight, bottom = window.innerHeight - 8;
  return { top, span: Math.max(1, bottom - top - scrubH) };
}
function maxScroll() { return Math.max(1, document.documentElement.scrollHeight - window.innerHeight); }
function updateScrub() {
  const long = L.height > window.innerHeight * 4 && !$('main').hidden;
  $('scrub').hidden = !long; if (!long) return;
  const { top, span } = scrubRange();
  $('scrub-handle').style.transform = `translateY(${top + span * (window.scrollY / maxScroll())}px)`;
}
(() => {
  const h = $('scrub-handle'); let drag = false;
  h.addEventListener('pointerdown', (e) => { drag = true; L.scrubbing = true; h.setPointerCapture(e.pointerId); h.classList.add('drag'); e.preventDefault(); });
  h.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const { top, span } = scrubRange();
    const p = clamp((e.clientY - top - scrubH / 2) / span, 0, 1);
    window.scrollTo(0, p * maxScroll());
    const ri = firstRowAt(Math.max(0, window.scrollY - gridTop()));
    const r = L.rows[ri];
    $('scrub-label').textContent = r && st.sort !== 'name' ? `${MONTHS_SHORT[r.month % 12]} ${Math.floor(r.month / 12)}` : '';
  });
  const end = () => { drag = false; L.scrubbing = false; h.classList.remove('drag'); $('scrub-label').textContent = ''; L.fast = false; loadVisible(true); };
  h.addEventListener('pointerup', end); h.addEventListener('pointercancel', end);
})();

// ================================================================== масштаб сетки
// Щипок (телефон), жест трекпада / Ctrl+колесо (комп), кнопки −/+ или клавиши -/+.

const maxCols = () => Math.max(2, Math.floor(gridW() / 40));
function initZoom() {
  const tile = +store('pc.tile') || (window.innerWidth < 700 ? 125 : 180);
  Z.cols = clamp(Math.round(gridW() / tile), 1, maxCols());
}

// Даже между плитками и на полосе даты привязываемся к ближайшему снимку.
function zoomAnchor(cx, cy) {
  const box = $('grid').getBoundingClientRect();
  const y = cy - box.top;
  let k = firstRowAt(y);
  if (L.rows[k]?.h) k++;
  const r = L.rows[k] || L.rows.at(-1);
  if (!r || r.h) return null;
  const col = clamp(Math.floor((cx - box.left + L.gap / 2) / (L.tileH + L.gap)), 0, r.end - r.start - 1);
  const fraction = clamp((y - r.top - (r.band || 0)) / L.tileH, 0, 1);
  return { idx: r.start + col, fraction, screenY: box.top + r.top + (r.band || 0) + fraction * L.tileH };
}

function setCols(n, anchor) {
  n = clamp(n, 1, maxCols());
  if (n === Z.cols || !st.lib) return;
  const kind = thumbKind();
  Z.cols = n;
  store('pc.tile', String(Math.round(gridW() / n)));
  layout();
  // Переносим готовые плитки в новые строки без повторного появления из темноты.
  const tiles = new Map();
  if (kind === thumbKind()) {
    for (const tile of $('grid').querySelectorAll('.tile')) {
      if (tile.querySelector('img.ok')) tiles.set(+tile.dataset.i, tile);
    }
  }
  clearGrid();
  if (anchor) {
    const r = L.rows[rowOfIndex(anchor.idx)];
    if (r) window.scrollTo(0, gridTop() + r.top + (r.band || 0) + anchor.fraction * L.tileH - anchor.screenY);
  }
  draw(true, tiles); updateScrub();
}

const gridActive = () => !$('main').hidden && $('viewer').hidden && $('up-modal').hidden && !$('albums-panel').open && !$('mark-panel').open;
const dist = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);

document.addEventListener('touchstart', (e) => {
  // После перестройки DOM браузер может отправить touchend уже снятой плитке.
  if (e.touches.length === 1) Z.pinch = null;
  if (e.touches.length !== 2 || !gridActive() || Z.pinch) return;
  const [a, b] = e.touches;
  const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
  Z.pinch = { d0: dist(e.touches), anchor: zoomAnchor(cx, cy), stepped: false };
}, { passive: true });
document.addEventListener('touchmove', (e) => {
  const p = Z.pinch;
  if (!p || e.touches.length !== 2) return;
  if (!gridActive()) { Z.pinch = null; return; }
  if (e.cancelable) e.preventDefault();
  // Один шаг за весь щипок, включая жесты на пустом месте и на границе масштаба.
  if (p.stepped) return;
  const change = dist(e.touches) - p.d0;
  if (Math.abs(change) < Math.max(18, p.d0 * 0.12)) return;
  p.stepped = true;
  setCols(Z.cols - Math.sign(change), p.anchor);
}, { passive: false });
document.addEventListener('touchend', (e) => { if (e.touches.length < 2) Z.pinch = null; });
document.addEventListener('touchcancel', () => { Z.pinch = null; });
for (const ev of ['gesturestart', 'gesturechange']) document.addEventListener(ev, (e) => { if (gridActive()) e.preventDefault(); }, { passive: false });

window.addEventListener('wheel', (e) => {
  if (!e.ctrlKey || !gridActive()) return;          // трекпад-щипок приходит как Ctrl+колесо
  e.preventDefault();
  Z.wheel += e.deltaY;
  const step = Math.abs(e.deltaY) >= 50 ? 1 : 30;
  if (Math.abs(Z.wheel) >= step) { setCols(Z.cols + Math.sign(Z.wheel), zoomAnchor(e.clientX, e.clientY)); Z.wheel = 0; }
}, { passive: false });

// + / − и Ctrl(⌘) + / − / 0: вместо масштаба страницы браузером меняем размер плиток
const zoomKey = (e) => (e.key === '+' || e.key === '=' || e.code === 'NumpadAdd') ? 1
  : (e.key === '-' || e.key === '_' || e.code === 'NumpadSubtract') ? -1
  : (e.key === '0' || e.code === 'Numpad0') ? 0 : null;
document.addEventListener('keydown', (e) => {
  if (!gridActive() || e.altKey || /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) return;
  const k = zoomKey(e);
  if (k === null || (k === 0 && !(e.ctrlKey || e.metaKey))) return;
  e.preventDefault();
  if (k === 0) { store('pc.tile', null); initZoom(); relayout(true); return; }   // Ctrl+0 — размер по умолчанию
  setCols(Z.cols - k, zoomAnchor(innerWidth / 2, innerHeight / 2));
});
// На телефоне при прокрутке браузер прячет/показывает адресную строку — высота окна
// меняется, но сетка от высоты не зависит. Перестраиваем её только при смене ширины
// (поворот, окно на компе), иначе плитки пересоздавались бы и мигали.

// Ширина окна целиком (со скроллбаром): на компе скроллбар исчезает/появляется, когда
// открываешь фото или подгружается список, — сетку из-за этого перестраивать не надо.
// Перестраиваем только при настоящей смене ширины окна или повороте телефона.
const layoutW = () => window.innerWidth;
let resizeT = 0, lastW = layoutW();
window.addEventListener('resize', () => {
  clearTimeout(resizeT);
  resizeT = setTimeout(() => {
    if ($('main').hidden || !st.lib || !$('viewer').hidden) return;   // в просмотре — проверим при выходе
    if (layoutW() === lastW) { draw(false); updateScrub(); return; }
    lastW = layoutW();
    initZoom(); relayout(true);
  }, 150);
});

// ================================================================== просмотр

const V = { i: -1, token: 0, pushed: false, loads: [], ctl: null };
const fmt = new Intl.DateTimeFormat('ru', { dateStyle: 'long', timeStyle: 'short' });
// Existing compressed index stores units of 1024 bytes; keep protocol and dedup unchanged.
const sizeStr = (kb) => upByteSize(kb * 1024);

function openViewer(i) {
  if (!$('viewer').hidden) { show(i); return; }
  $('viewer').hidden = false; document.body.style.overflow = 'hidden'; Z.pinch = null;
  document.documentElement.classList.add('viewing');
  clearTimeout(GP.t); if (GP.ctl) { GP.ctl.abort(); GP.ctl = null; }
  // недогруженные эскизы под просмотрщиком не нужны — отменяем, весь канал отдаём фото
  for (const [, node] of L.rendered) cancelImgs(node);
  history.pushState({ viewer: 1 }, ''); V.pushed = true;
  show(i);
}

// вышли из видео / живого фото: сервер сразу бросает перекодирование этого файла,
// и процессор с чтением с ПК достаются эскизам
function stopServer(id) {
  fetch(`/vid/${encodeURIComponent(id)}/stop`, { method: 'POST', keepalive: true, credentials: 'same-origin',
    headers: { 'X-Requested-With': 'photocloud' } }).catch(() => {});
}
function stopVideo() {
  $('v-note').hidden = true; $('v-origwrap').hidden = true;
  if (V.hls) { V.hls.destroy(); V.hls = null; }
  if (V.vidPid) { stopServer(V.vidPid); V.vidPid = null; }
  const v = $('v-video'); v.onloadedmetadata = null; v.pause(); v.removeAttribute('src'); v.removeAttribute('poster'); v.load(); v.hidden = true;
  vzReset();
}

// HLS: Safari/iOS играют сами, остальным помогает hls.js (грузится только при первом видео)
let hlsLib = null;
function loadHls() {
  if (!hlsLib) hlsLib = new Promise((ok, fail) => {
    const s = document.createElement('script'); s.src = '/static/vendor/hls.light.min.js';
    s.onload = () => ok(window.Hls); s.onerror = fail; document.head.append(s);
  });
  return hlsLib;
}

async function playVideo(ph, tok, startAt, autoplay = true) {
  const v = $('v-video');
  const canTranscode = st.me && st.me.transcode;
  // Новый ключ: после обновления всем по умолчанию открываем исходный файл,
  // даже если раньше сохранялся выключенный «Оригинал». Явное выключение
  // «без сжатия» запоминаем для следующих видео.
  const orig = !canTranscode || store('pc.vraw') !== '0';
  $('v-origwrap').hidden = !canTranscode; $('v-origchk').checked = orig;
  $('v-note').hidden = !(orig && (ph[6] & F_NOPLAY));
  if (!$('v-note').hidden) {
    $('v-note').textContent = canTranscode
      ? 'Браузер может не воспроизвести этот формат без сжатия. Сними галочку «без сжатия» или скачай файл кнопкой ⤓.'
      : 'Этот формат видео браузер не воспроизводит — скачай файл кнопкой ⤓.';
  }
  const startPlayback = () => {
    if (!autoplay || tok !== V.token || v.hidden) return;
    v.play().catch(err => {
      if (err.name !== 'NotAllowedError' || tok !== V.token || v.hidden) return;
      v.muted = true;
      v.play().catch(() => {});
    });
  };
  v.onloadedmetadata = startAt ? () => {
    if (tok !== V.token) return;
    v.onloadedmetadata = null;
    v.currentTime = startAt;
  } : null;
  const setSource = src => {
    if (tok !== V.token) return;
    v.src = src;
    startPlayback();
  };
  if (orig) { setSource(origUrl(ph, false)); return; }
  const url = `/vid/${encodeURIComponent(ph[0])}/eco/index.m3u8?v=${ph[4]}`;   // сжатый HLS, если «без сжатия» выключено
  V.vidPid = ph[0];
  // Сначала hls.js (через MediaSource): новый Chrome на Android заявляет «родную»
  // поддержку HLS, но наш поток в ней не играет — шкала есть, видео нет. Родной HLS —
  // только там, где hls.js не работает (старые iPhone).
  try {
    const Hls = await loadHls();
    if (tok !== V.token) return;
    if (!Hls || !Hls.isSupported()) {
      setSource(v.canPlayType('application/vnd.apple.mpegurl') ? url : origUrl(ph, false));
      return;
    }
    V.hls = new Hls({ enableWorker: false, maxBufferLength: 20, backBufferLength: 30 });
    V.hls.on(Hls.Events.ERROR, (_e, d) => {
      if (!d.fatal || tok !== V.token) return;
      // перекодированный поток не пошёл — показываем оригинал, чтобы видео всё равно открылось
      if (V.hls) { V.hls.destroy(); V.hls = null; }
      setSource(origUrl(ph, false));
    });
    V.hls.on(Hls.Events.MANIFEST_PARSED, startPlayback);
    V.hls.loadSource(url); V.hls.attachMedia(v);
  } catch (_) { setSource(origUrl(ph, false)); }
}

$('v-origchk').addEventListener('change', (e) => {
  store('pc.vraw', e.target.checked ? '1' : '0');
  const ph = st.list[V.i]; if (!ph) return;
  const v = $('v-video'), t = v.currentTime, playing = !v.paused;
  if (V.hls) { V.hls.destroy(); V.hls = null; }
  v.removeAttribute('src'); v.load();
  playVideo(ph, ++V.token, t, playing);
});

function show(i) {
  if (i < 0 || i >= st.list.length) return;
  V.i = i; const ph = st.list[i]; const tok = ++V.token;
  const pending = isPendingId(ph[0]);
  const isVideo = !!(ph[6] & F_VIDEO) && (!(ph[6] & F_NOPLAY) || (st.me && st.me.transcode));
  $('v-name').textContent = ph[2];
  starBtn();
  const fromMeta = ph[6] & F_TAKEN, fromName = ph[6] & F_NAME;
  let meta = (ph[6] & F_FOLDER)
    ? `${new Date(ph[3] * 1000).getFullYear()} год (по названию папки) · ${sizeStr(ph[5])}`
    : (fromMeta ? 'Снято ' : fromName ? 'Снято (по имени файла) ' : 'Дата файла ') + fmt.format(new Date(ph[3] * 1000)) + ' · ' + sizeStr(ph[5]);
  $('v-date').textContent = meta;
  $('v-dl').href = origUrl(ph, true); $('v-dl').setAttribute('download', ph[2]);
  const low = $('v-low'), hi = $('v-img');
  stopVideo();
  resetZoom(false); VZ.shown = 0; VZ.zoomedOnce = false;
  cancelLoads();
  const liveVid = setupLive(ph);
  $('v-note').hidden = !(ph[6] & F_NOPLAY);
  hi.classList.remove('ok'); hi.removeAttribute('src');
  if (shownBlob) { URL.revokeObjectURL(shownBlob); shownBlob = ''; }
  low.style.visibility = ''; low.src = imgUrl(thumbKind(), ph);     // уже в кэше браузера — мгновенно
  // ПК выключен — лучше эскиза ничего не придёт: показываем его чётким, без размытия и загрузки
  const pcOff = st.pc === 'down';
  low.classList.toggle('sharp', pcOff);
  if (isVideo && !pcOff) {
    const v = $('v-video'); v.hidden = false; v.poster = imgUrl('m', ph);
    low.style.visibility = 'hidden'; $('v-spin').hidden = true;
    playVideo(ph, tok, 0);
  } else if (pcOff) {
    $('v-spin').hidden = true;
    prefetchInfo(ph, tok);
  } else {
    // Сначала быстрое превью. У живого фото сохраняем приоритет ролика.
    $('v-spin').hidden = false;
    const full = previewKind();
    loadStep(ph, tok, 'q', `&n=${full}`).then(() => {
      if (tok !== V.token) return;
      const rest = async () => {
        if (tok !== V.token || VZ.zoomedOnce) return;
        // Не ждём загрузки и декодирования 2048 перед запросом оригинала.
        const preview = loadStep(ph, tok, full, '');
        const original = canOriginal(ph) ? loadStep(ph, tok, 'o', '') : null;
        await preview;
        if (tok === V.token) prefetchInfo(ph, tok);
        await original;
        if (tok === V.token && !VZ.zoomedOnce) prefetchNear(i, tok);
      };
      if (liveVid) playLive(liveVid, tok, rest); else rest();
    });
  }
  $('v-prev').disabled = i === 0; $('v-next').disabled = i === st.list.length - 1;
  setSides();
  if (INFO.open) fillInfo();
}

const RANK = { q: 1, e: 2, p: 3, o: 4 };

function cancelLoads() {
  // фото пролистали / начали увеличивать — недогруженные версии и предзагрузка больше не
  // нужны. fetch + AbortController рвёт соединение надёжно (у new Image() — не всегда).
  for (const {ctl} of V.loads) ctl.abort();
  V.loads = [];
  if (V.ctl) { V.ctl.abort(); V.ctl = null; }
}

// одна ступень: грузим версию kind и показываем, если она подробнее уже показанной.
// Ждём (resolve) всегда: и при успехе, и при ошибке, и при обрыве — цепочка не зависает.
let shownBlob = '';
async function loadStep(ph, tok, kind, extra) {
  if (tok !== V.token) return false;
  const ctl = new AbortController();
  V.loads.push({ctl, kind});
  const url = (kind === 'o' ? origUrl(ph, false) : imgUrl(kind, ph)) + extra;
  let blobUrl = '';
  try {
    const r = await fetch(url, { signal: ctl.signal, priority: 'high', credentials: 'same-origin' });
    if (!r.ok) throw new Error(String(r.status));
    blobUrl = URL.createObjectURL(await r.blob());
    const im = new Image(); im.src = blobUrl;
    await im.decode();                                   // показываем уже раскодированное — без мигания
    if (ctl.signal.aborted || tok !== V.token || RANK[kind] <= VZ.shown) { URL.revokeObjectURL(blobUrl); return true; }
    const hi = $('v-img');
    hi.src = blobUrl; hi.classList.add('ok'); VZ.shown = RANK[kind];
    if (shownBlob) URL.revokeObjectURL(shownBlob);
    shownBlob = blobUrl;
    setLabel();
    if (kind === 'o') {
      // Прерываем превью только после успешного декодирования оригинала.
      for (const load of V.loads) if (load.kind !== 'o') load.ctl.abort();
      preloadOrigClip(ph, tok);
    }
    $('v-spin').hidden = true;
    setTimeout(() => { if (tok === V.token) $('v-low').style.visibility = 'hidden'; }, 200);
    return true;
  } catch (_) {
    if (blobUrl) URL.revokeObjectURL(blobUrl);
    return false;
  } finally {
    V.loads = V.loads.filter(load => load.ctl !== ctl);
    if (tok === V.token && kind !== 'q' && !V.loads.length) $('v-spin').hidden = true;
  }
}

// соседние фото: по одному и с низким приоритетом — открытое фото важнее
async function prefetchNear(i, tok) {
  const ctl = V.ctl = new AbortController();
  const full = previewKind();
  const urls = [];
  for (const j of [i + 1, i - 1]) {
    const n = st.list[j];
    if (n && !(n[6] & F_VIDEO)) urls.push(imgUrl('q', n) + `&n=${full}`);
  }
  for (const u of urls) {
    if (tok !== V.token || ctl.signal.aborted) return;
    try {
      // X-PF: сервер ставит это в очередь после фото, которое открыто сейчас
      const r = await fetch(u, { signal: ctl.signal, priority: 'low', headers: { 'X-PF': '1' }, credentials: 'same-origin' });
      await r.arrayBuffer();
      if (r.ok) { prefetched.add(u); if (prefetched.size > 2000) prefetched.clear(); setSides(); }
    } catch (_) { return; }
  }
}

// ---- подпись: «Превью •» пока показана быстрая версия (или играет превью-ролик),
// «Без сжатия •» — когда показан оригинал
function setLabel() {
  const ph = st.list[V.i]; if (!ph) return;
  let pre = '';
  if (V.clip && V.clip.el.classList.contains('on')) pre = V.clip.q === 'eco' ? 'Превью • ' : V.clip.q === 'orig' ? 'Без сжатия • ' : '';
  else if (VZ.shown === RANK.q) pre = 'Превью • ';
  else if (VZ.shown === RANK.o) pre = 'Без сжатия • ';
  $('v-name').textContent = pre + ph[2];
}

// ---- живые фото
// Три <video> друг над другом: лёгкий превью-ролик, хороший (до 1080p) и оригинал файла.
// Играет лучший из уже загруженных; как только догрузился лучший — подмена на том же
// кадре (если ролик сейчас играет) или просто он будет играть в следующий раз.
const liveEls = (() => {
  const a = $('v-live'), b = a.cloneNode(), c = a.cloneNode();
  b.id = 'v-live2'; c.id = 'v-live3'; a.after(b); b.after(c);
  return { eco: a, hq: b, orig: c };
})();
const CLIPQ = { eco: 1, hq: 2, orig: 3 };
function stopLive() {
  // ролик ещё не готов — значит, сервер его перекодирует: просим бросить
  const busy = new Set();
  for (const lv of Object.values(liveEls)) {
    const m = (lv.getAttribute('src') || '').match(/^\/vid\/([^/]+)\/live\.mp4/);
    if (m && lv.readyState < 4) busy.add(decodeURIComponent(m[1]));
  }
  for (const id of busy) stopServer(id);
  for (const lv of Object.values(liveEls)) {
    lv.oncanplay = lv.oncanplaythrough = lv.onended = lv.onerror = lv.onplaying = null;
    lv.classList.remove('on'); lv.pause(); lv.removeAttribute('src'); lv.load();
  }
  V.clip = null;
}
function setupLive(ph) {
  // -> id ролика, если его надо проиграть (сам запуск — после быстрой версии фото)
  stopLive();
  const vid = (ph[6] & F_LIVE) && st.lib.live[ph[0]];
  $('v-livewrap').hidden = !vid;
  if (!vid) return null;
  $('v-livechk').checked = liveOn();
  return $('v-livechk').checked ? vid : null;
}
// галочка Live: включена по умолчанию, выбор запоминается в браузере
const liveOn = () => store('pc.live') !== '0';
const liveUrl = (vid, q) => q === 'orig' ? origUrl([vid], false) : `/vid/${encodeURIComponent(vid)}/live.mp4?q=${q}`;
const startEl = (el) => el.play().catch(() => { el.muted = true; return el.play(); });  // без звука, если браузер не дал

// ролик качества q готов: становится текущим, если он лучше; играет — подменяем на том же кадре
function useClip(q, tok) {
  if (tok !== V.token) return;
  const el = liveEls[q], cur = V.clip;
  if (cur && CLIPQ[cur.q] >= CLIPQ[q]) return;
  el.onended = () => { el.classList.remove('on'); setLabel(); };
  if (cur && cur.el.classList.contains('on') && !cur.el.ended && !cur.el.paused) {
    el.currentTime = cur.el.currentTime; el.muted = cur.el.muted;
    el.onplaying = () => {
      el.onplaying = null;
      if (tok !== V.token) return;
      el.classList.add('on'); cur.el.classList.remove('on'); cur.el.pause();
      V.clip = { el, q }; setLabel();
    };
    startEl(el).catch(() => {});
  } else V.clip = { el, q };
}
// загрузить ролик качества q (если ещё не грузится); ready/fail — по готовности/ошибке
function loadClip(vid, q, tok, ready, fail) {
  const el = liveEls[q];
  if (el.getAttribute('src')) return false;
  el.preload = 'auto';
  el.oncanplaythrough = () => { el.oncanplaythrough = null; if (tok === V.token) { useClip(q, tok); if (ready) ready(); } };
  el.onerror = () => { el.removeAttribute('src'); if (tok === V.token && fail) fail(); };
  el.src = liveUrl(vid, q); el.load();
  return true;
}
function playClip(el) {
  el.muted = false; el.currentTime = 0;
  startEl(el).then(() => { el.classList.add('on'); setLabel(); }).catch(() => {});
}

// при открытии: превью-ролик (сразу играет) -> хороший ролик -> after (фото 2048)
function playLive(vid, tok, after) {
  let done = false;
  const next = () => { if (done) return; done = true; if (after && tok === V.token) after(); };
  setTimeout(next, 8000);
  const eco = liveEls.eco;
  eco.oncanplay = () => {
    eco.oncanplay = null;
    if (tok !== V.token) return;
    if (!V.clip) V.clip = { el: eco, q: 'eco' };
    if (V.clip.el === eco && !Object.values(liveEls).some((x) => x.classList.contains('on'))) playClip(eco);
  };
  const hq = () => loadClip(vid, 'hq', tok, next, next) || next();
  if (!loadClip(vid, 'eco', tok, hq, hq)) hq();
}

// Показан оригинал фото — грузим оригинал ролика. Пока он грузится, касание играет
// то, что уже есть; оригинал подменит его, как догрузится. Если браузер оригинал не
// играет (HEVC в .mov на части телефонов) — остаётся хороший пережатый.
function preloadOrigClip(ph, tok) {
  const vid = (ph[6] & F_LIVE) && st.lib.live[ph[0]];
  if (!vid || tok !== V.token || !liveOn()) return;            // галочка Live снята — ролики не грузим
  loadClip(vid, 'orig', tok, null, () => loadClip(vid, 'hq', tok));
}

// Касание живого фото (без сдвига; и в увеличении тоже) — проиграть ролик заново, со звуком.
// На телефоне двойное касание — увеличить в этой точке или вернуть как было, поэтому одиночное
// касание срабатывает с задержкой DOUBLE_TAP (только оно и ждёт; мышь — сразу).
const DOUBLE_TAP = 300, DOUBLE_TAP_ZOOM = 2.5;
let tapAt = null, lastTap = null, tapTimer = 0;
$('v-stage').addEventListener('pointerdown', (e) => { tapAt = e.isPrimary ? [e.clientX, e.clientY] : null; });
$('v-stage').addEventListener('pointerup', (e) => {
  if (!tapAt || Math.hypot(e.clientX - tapAt[0], e.clientY - tapAt[1]) > 10) return;
  tapAt = null;
  if (e.pointerType !== 'touch' || e.target.tagName === 'VIDEO' || !zoomActive()) { replayLive(); return; }
  const now = Date.now();
  if (now - (VZ.multiAt || 0) < 400) { lastTap = null; return; }   // это конец щипка, а не касание
  if (lastTap && now - lastTap.t < DOUBLE_TAP && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 40) {
    clearTimeout(tapTimer); lastTap = null;
    if (DR.busy) return;
    if (VZ.s > 1.02) resetZoom(true);
    else { const [fx, fy] = stagePoint(e.clientX, e.clientY); zoomAt(DOUBLE_TAP_ZOOM, fx, fy, true); }
    return;
  }
  lastTap = { t: now, x: e.clientX, y: e.clientY };
  clearTimeout(tapTimer); tapTimer = setTimeout(() => { lastTap = null; replayLive(); }, DOUBLE_TAP);
});
function replayLive() {
  const ph = st.list[V.i], vid = ph && (ph[6] & F_LIVE) && st.lib.live[ph[0]];
  if (!vid || !liveOn() || $('v-livewrap').hidden || $('viewer').hidden || DR.busy) return;
  if (V.clip) { for (const x of Object.values(liveEls)) if (x !== V.clip.el) { x.classList.remove('on'); x.pause(); } playClip(V.clip.el); return; }
  // ещё ничего не загружено: превью-ролик сыграет сам, как будет готов; лучшие подменят его
  playLive(vid, V.token, null);
  if (VZ.shown === RANK.o) preloadOrigClip(ph, V.token);
}
$('v-livechk').addEventListener('change', (e) => {
  store('pc.live', e.target.checked ? '1' : '0');
  const ph = st.list[V.i]; const vid = ph && st.lib.live[ph[0]];
  if (!vid) return;
  if (e.target.checked) { stopLive(); playLive(vid, V.token, null); if (VZ.shown === RANK.o) preloadOrigClip(ph, V.token); }
  else { stopLive(); setLabel(); }
});

// ================================================================== жесты в просмотре (как в Google Фото)
// Одним пальцем без увеличения: вбок — фото едет за пальцем, рядом следующее, отпустил —
// докатывается (или возвращается); вверх/вниз — фото уменьшается за пальцем, фон
// растворяется, отпустил дальше порога — фото улетает в свою плитку, иначе возвращается.
const pane = el('div', 'v-pane');
$('v-zoom').before(pane); pane.append($('v-zoom'));
const sidePrev = el('img', 'v-side prev'), sideNext = el('img', 'v-side next');
sidePrev.alt = sideNext.alt = ''; pane.append(sidePrev, sideNext);
const GAP = 24;
const DR = { axis: null, busy: false };
const EASE = 'cubic-bezier(.2,.8,.2,1)';

function setSides() {
  for (const [img, j] of [[sidePrev, V.i - 1], [sideNext, V.i + 1]]) {
    const n = st.list[j];
    if (!n) { img.removeAttribute('src'); continue; }
    // фото: быстрое превью, если уже в кэше браузера (соседей мы подгружаем), иначе эскиз из
    // сетки; видео — всегда эскиз (быстрое превью для видео — лишний кадр через ffmpeg)
    // (сами не запрашиваем: соседи грузятся после открытого фото, в prefetchNear)
    const q = imgUrl('q', n) + '&n=p';
    img.src = !(n[6] & F_VIDEO) && prefetched.has(q) ? q : imgUrl(thumbKind(), n);
  }
}
function paneTo(x, y, s, anim) {
  pane.style.transition = anim ? `transform .26s ${EASE}` : 'none';
  pane.style.transform = x || y || s !== 1 ? `translate(${x}px, ${y}px) scale(${s})` : '';
}
function backdrop(a, anim) {
  const t = anim ? `.26s ${EASE}` : '0s';
  $('viewer').style.transition = `background-color ${t}`;
  $('viewer').style.backgroundColor = a >= 1 ? '' : `rgba(0,0,0,${a})`;
  for (const n of [document.querySelector('.v-top'), $('v-prev'), $('v-next')]) {
    n.style.transition = `opacity ${t}`; n.style.opacity = a >= 1 ? '' : String(Math.max(0, a * 2 - 1));
  }
}
function sides(on) { sidePrev.style.visibility = sideNext.style.visibility = on ? '' : 'hidden'; }
function resetPane() { paneTo(0, 0, 1, false); backdrop(1, false); sides(true); DR.busy = false; }

function dragMove(dx, dy) {
  const W = stage.clientWidth, H = stage.clientHeight;
  if (DR.axis === 'x') {
    const edge = (dx > 0 && V.i === 0) || (dx < 0 && V.i === st.list.length - 1);
    paneTo(edge ? dx * 0.3 : dx, 0, 1, false);                 // у края — «резинка»
  } else if (dy < 0 || INFO.open) {
    // вверх — потянуть фото к панели «Подробнее»; при открытой панели вниз — к её закрытию
    sides(false);
    paneTo(0, dy * 0.25, 1, false);
  } else {
    sides(false);                                               // при выходе — только текущее фото
    const p = Math.min(1, Math.abs(dy) / H);
    paneTo(dx, dy, 1 - p * 0.4, false);
    backdrop(1 - Math.min(1, Math.abs(dy) / (H * 0.4)), false);
  }
  void W;
}

function dragEnd(dx, dy, dt) {
  const W = stage.clientWidth;
  if (DR.axis === 'x') {
    const dir = dx < 0 ? 1 : -1, target = V.i + dir;
    const fast = Math.abs(dx) / Math.max(dt, 1) > 0.6 && Math.abs(dx) > 40;
    if ((Math.abs(dx) > W * 0.3 || fast) && st.list[target]) {
      DR.busy = true;
      paneTo(-dir * (W + GAP), 0, 1, true);
      setTimeout(() => { resetPane(); show(target); }, 260);
    } else paneTo(0, 0, 1, true);
  } else {
    const fast = Math.abs(dy) / Math.max(dt, 1) > 0.6 && Math.abs(dy) > 40;
    if (dy < 0 || INFO.open) {
      // вверх — открыть «Подробнее» (фото не закрывается); вниз при открытой панели — закрыть её
      if (dy < -50 || (fast && dy < 0)) openInfo();
      else if (INFO.open && (dy > 50 || fast)) closeInfo();
      paneTo(0, 0, 1, true); setTimeout(() => sides(true), 270);
    } else if (Math.abs(dy) > 90 || fast) dismiss(dx, dy);
    else { paneTo(0, 0, 1, true); backdrop(1, true); setTimeout(() => { if (!DR.axis) sides(true); }, 270); }
  }
  DR.axis = null;
}

// фото улетает в свою плитку; сетка становится доступна только после полного выхода
function dismiss() {
  DR.busy = true;
  stopLive();
  let tile = document.querySelector(`.tile[data-i="${V.i}"]`);
  let t = tile && tile.getBoundingClientRect();
  if (!t || t.bottom < 0 || t.top > window.innerHeight) {
    scrollToIndex(V.i, window.innerHeight / 3); draw(true);
    tile = document.querySelector(`.tile[data-i="${V.i}"]`); t = tile && tile.getBoundingClientRect();
  }
  const sb = stage.getBoundingClientRect(), r = imgRect();
  if (t && r.w && r.h) {
    const k = Math.max(t.width / r.w, t.height / r.h);
    const ox = sb.width / 2, oy = sb.height / 2;                 // pane масштабируется от центра
    const cx = r.x + r.w / 2, cy = r.y + r.h / 2;
    const tx = (t.left + t.width / 2 - sb.left) - (ox + (cx - ox) * k);
    const ty = (t.top + t.height / 2 - sb.top) - (oy + (cy - oy) * k);
    pane.style.clipPath = '';
    paneTo(tx, ty, k, true);
  } else {
    paneTo(0, 0, 0.6, true); pane.style.transition += ', opacity .26s'; pane.style.opacity = '0';
  }
  backdrop(0, true);
  setTimeout(() => { closeViewer(); resetPane(); pane.style.opacity = ''; }, 270);
}

// ================================================================== «Подробнее»: дата, файл, камера, место
// Смахнуть фото вверх (или кнопка ⓘ) — снизу выезжает панель; вниз или ✕ на панели — скрыть.
const INFO = { open: false, map: null, seq: 0 };
function openInfo() {
  if ($('viewer').hidden || INFO.open) return;
  INFO.open = true;
  const el = $('v-info'); el.hidden = false; el.scrollTop = 0;
  requestAnimationFrame(() => { el.classList.add('open'); liftPhoto(); });
  fillInfo();
}
// фото уезжает вверх — в свободную над панелью часть экрана (на телефоне; на компе панель сбоку)
function liftPhoto() {
  const st2 = $('v-stage'), el = $('v-info');
  const narrow = window.innerWidth < 700;
  const h = INFO.open && narrow ? Math.min(el.offsetHeight, window.innerHeight * 0.58) : 0;
  st2.style.transition = 'transform .25s cubic-bezier(.2,.8,.2,1)';
  st2.style.transform = h ? `translateY(${-h / 2}px)` : '';
}
function closeInfo(now) {
  if (!INFO.open && $('v-info').hidden) return;
  INFO.open = false; INFO.seq++;
  const el = $('v-info'); el.classList.remove('open'); liftPhoto();
  if (INFO.map) { INFO.map.remove(); INFO.map = null; }
  if (now) el.hidden = true; else setTimeout(() => { if (!INFO.open) el.hidden = true; }, 260);
}
$('v-infobtn').addEventListener('click', () => (INFO.open ? closeInfo() : openInfo()));

let leaflet = null;
function loadLeaflet() {
  if (leaflet) return leaflet;
  leaflet = new Promise((ok, fail) => {
    const css = document.createElement('link'); css.rel = 'stylesheet'; css.href = '/static/vendor/leaflet.css';
    document.head.append(css);
    const sc = document.createElement('script'); sc.src = '/static/vendor/leaflet.js';
    sc.onload = () => ok(window.L); sc.onerror = () => { leaflet = null; fail(new Error('leaflet')); };
    document.head.append(sc);
  });
  return leaflet;
}

// подробности снимка: один запрос на фото за сеанс (сервер и сам хранит их в базе)
const infoCache = new Map();
function getInfo(ph) {
  let pr = infoCache.get(ph[0]);
  if (!pr) {
    pr = fetch(`/api/info/${encodeURIComponent(ph[0])}`, { credentials: 'same-origin', priority: 'low' })
      .then((r) => (r.ok ? r.json() : {})).catch(() => ({}))
      .then((j) => { if (!Object.keys(j).length) infoCache.delete(ph[0]); return j; });
    infoCache.set(ph[0], pr);
    if (infoCache.size > 500) infoCache.delete(infoCache.keys().next().value);
  }
  return pr;
}
// заранее (после фото 2048): к смахиванию вверх всё уже готово, при GPS — и карта
function prefetchInfo(ph, tok) {
  if (ph[6] & F_VIDEO) return;
  getInfo(ph).then((j) => { if (tok === V.token && j && j.lat != null) loadLeaflet().catch(() => {}); });
}

function infoRows(rows) {
  const dl = el('dl', 'kv');
  for (const [k, v] of rows) if (v) dl.append(el('dt', null, k), el('dd', null, v));
  return dl;
}

async function fillInfo() {
  const ph = st.list[V.i]; if (!ph) return;
  const seq = ++INFO.seq;
  if (INFO.map) { INFO.map.remove(); INFO.map = null; }
  const body = $('v-info-body');
  const src = (ph[6] & F_TAKEN) ? 'из метаданных' : (ph[6] & F_NAME) ? 'по имени файла' : (ph[6] & F_FOLDER) ? 'по названию папки' : 'дата файла, дата съёмки неизвестна';
  const when = (ph[6] & F_FOLDER) ? `${new Date(ph[3] * 1000).getFullYear()} год` : fmt.format(new Date(ph[3] * 1000));
  const folder = st.lib.folders[ph[1]] || 'корень';
  const extra = el('div'); extra.append(el('div', 'dim', 'Загружаю подробности…'));
  body.replaceChildren(el('h3', null, 'Подробнее'),
    infoRows([['Дата', `${when} (${src})`], ['Файл', ph[2]], ['Папка', folder], ['Размер', sizeStr(ph[5])],
    ]), extra);
  // Metadata may have been refreshed by the server since the last opening.
  infoCache.delete(ph[0]);
  const info = await getInfo(ph);
  if (seq !== INFO.seq || !INFO.open) return;
  extra.replaceChildren();
  const mp = info.width && info.height ? `${info.width} × ${info.height} (${(info.width * info.height / 1e6).toFixed(1)} Мп)` : '';
  if (mp || info.camera) extra.append(infoRows([['Разрешение', mp], ['Камера', info.camera]]));
  // админу — кто и когда скрыл (видит скрытые всех); остальным — когда скрыли сами
  if (info.hidden_by) extra.append(infoRows([['Скрыто', info.hidden_by.map((h) => `${h.user}, ${fmt.format(new Date(h.at * 1000))}`).join('; ')]]));
  else if (info.hidden_at) extra.append(infoRows([['Скрыто', fmt.format(new Date(info.hidden_at * 1000))]]));
  if (info.delete_by) extra.append(infoRows([['На удаление', `${info.delete_by}, ${fmt.format(new Date(info.delete_at * 1000))}`]]));
  if (info.lat == null) {
    extra.append(el('h3', null, 'Местоположение'), el('div', 'dim', 'Координаты не найдены.'));
    return;
  }
  const lat = info.lat, lon = info.lon;
  const coords = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
  const map = el('div', 'map'), addr = el('div', 'addr', info.address || coords);
  if (!info.address_known) {
    // адрес ещё не известен — карта показывается сразу, адрес подставится, как придёт
    addr.textContent = coords + ' · ищу адрес…';
    fetch(`/api/info/${encodeURIComponent(ph[0])}/address`, { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : {})).catch(() => ({}))
      .then((j) => {
        if (seq !== INFO.seq) return;
        addr.textContent = j.address || coords;
        if (j.address) { info.address = j.address; info.address_known = true; }   // в кэше сеанса
      });
  }
  const links = el('div', 'links');
  const ya = el('a', null, 'Яндекс Карты'); ya.href = `https://yandex.ru/maps/?pt=${lon},${lat}&z=16&l=map`;
  const gm = el('a', null, 'Google Карты'); gm.href = `https://www.google.com/maps?q=${lat},${lon}`;
  for (const a of [ya, gm]) { a.target = '_blank'; a.rel = 'noopener noreferrer'; links.append(a); }
  extra.append(el('h3', null, 'Местоположение'), map, addr, links);
  try {
    const L = await loadLeaflet();
    if (seq !== INFO.seq || !INFO.open) return;
    const m = L.map(map, { zoomControl: true, attributionControl: true }).setView([lat, lon], 15);
    m.attributionControl.setPrefix(false);
    // OpenStreetMap просит Referer — отдаём только адрес сайта, без пути
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
      { maxZoom: 19, attribution: '© OpenStreetMap', referrerPolicy: 'origin' }).addTo(m);
    const pin = document.createElement('div'); pin.className = 'map-pin';
    const im = document.createElement('img'); im.alt = ''; im.src = imgUrl('s', ph); pin.append(im);
    L.marker([lat, lon], { icon: L.divIcon({ html: pin, className: '', iconSize: [52, 52], iconAnchor: [26, 52] }) }).addTo(m);
    INFO.map = m;
    setTimeout(() => m.invalidateSize(), 280);      // панель доехала — пересчитать размер карты
  } catch (_) {
    map.replaceWith(el('div', 'dim', 'Карта не загрузилась.'));
  }
}

// панель: потянуть вниз от верха — закрыть
(() => {
  const p = $('v-info'); let y0 = null;
  p.addEventListener('touchstart', (e) => { y0 = p.scrollTop <= 0 && e.touches.length === 1 && !e.target.closest('.map') ? e.touches[0].clientY : null; }, { passive: true });
  p.addEventListener('touchmove', (e) => {
    if (y0 == null) return;
    const dy = e.touches[0].clientY - y0;
    if (dy > 0) p.style.transform = `translateY(${dy}px)`;
  }, { passive: true });
  p.addEventListener('touchend', (e) => {
    if (y0 == null) return;
    const dy = e.changedTouches[0].clientY - y0; y0 = null; p.style.transform = '';
    if (dy > 80) closeInfo();
  }, { passive: true });
})();

function closeViewer(silent) {
  if ($('viewer').hidden) return;
  closeInfo(true);
  stopVideo(); stopLive(); resetZoom(false); cancelLoads();
  $('viewer').hidden = true; document.body.style.overflow = ''; resetPane(); pane.style.opacity = '';
  document.documentElement.classList.remove('viewing');
  $('v-img').removeAttribute('src'); $('v-low').removeAttribute('src'); V.token++;
  if (shownBlob) { URL.revokeObjectURL(shownBlob); shownBlob = ''; }
  if (V.pushed && !silent) { V.pushed = false; history.back(); }
  V.pushed = false;
  // если пролистали далеко — возвращаем сетку к последнему просмотренному
  const t = document.querySelector(`.tile[data-i="${V.i}"]`);
  const r = t && t.getBoundingClientRect();
  if (!r || r.bottom < 0 || r.top > window.innerHeight) { scrollToIndex(V.i, window.innerHeight / 3); draw(true); }
  loadVisible(true);      // догружаем эскизы, отменённые при открытии
  gridPrefetchSoon();
  if (layoutW() !== lastW) { lastW = layoutW(); initZoom(); relayout(true); }   // повернули телефон в просмотре
  L.calmUntil = Date.now() + 2000;          // после выхода сетка пару секунд не перестраивается сама
  // на странице избранного: пока смотрели, сняли звёздочки — обновляем список при выходе
  if (STAR.dirty) { STAR.dirty = false; loadLibrary(); }
}

window.addEventListener('popstate', () => { if (!$('viewer').hidden) { V.pushed = false; closeViewer(true); } });
$('v-close').addEventListener('click', () => closeViewer());
$('v-prev').addEventListener('click', () => show(V.i - 1));
$('v-next').addEventListener('click', () => show(V.i + 1));
// ================================================================== масштаб в просмотре
// Щипок / растяжение, двойное касание (телефон), колесо мыши, Ctrl+колесо (жест трекпада), перетаскивание.
// Свайпы влево/вправо/вниз работают только при обычном масштабе.

const VZ = { s: 1, tx: 0, ty: 0, pinch: null, pan: null, moved: false, shown: 0 };
const MAX_ZOOM = 8;
const stage = $('v-stage'), zoomEl = $('v-zoom');

function zoomActive() { return !$('viewer').hidden && $('v-video').hidden; }

function imgRect() {
  // где лежит картинка внутри экрана при масштабе 1 (object-fit: contain)
  const W = stage.clientWidth, H = stage.clientHeight;
  const im = $('v-img').naturalWidth ? $('v-img') : $('v-low');
  const iw = im.naturalWidth || W, ih = im.naturalHeight || H;
  const k = Math.min(W / iw, H / ih);
  const w = iw * k, h = ih * k;
  return { x: (W - w) / 2, y: (H - h) / 2, w, h, W, H };
}

function clampPan() {
  const r = imgRect(), s = VZ.s;
  const fit = (t, pos, len, view) => {
    const size = len * s;
    if (size <= view) return (view - size) / 2 - pos * s;              // меньше экрана — по центру
    return clamp(t, view - (pos + len) * s, -pos * s);                  // больше — без пустых полей
  };
  VZ.tx = fit(VZ.tx, r.x, r.w, r.W);
  VZ.ty = fit(VZ.ty, r.y, r.h, r.H);
}

function applyZoom(anim) {
  if (VZ.s > 1.02 && !VZ.zoomedOnce && !$('viewer').hidden) goOriginal();
  zoomEl.classList.toggle('anim', !!anim);
  zoomEl.style.transform = VZ.s === 1 ? '' : `translate(${VZ.tx}px, ${VZ.ty}px) scale(${VZ.s})`;
  stage.classList.toggle('zoomed', VZ.s > 1);
}

function resetZoom(anim) { VZ.s = 1; VZ.tx = 0; VZ.ty = 0; applyZoom(anim); }

function zoomAt(s, fx, fy, anim) {
  // fx, fy — точка в координатах stage, которая остаётся под пальцем/курсором
  s = clamp(s, 1, MAX_ZOOM);
  VZ.tx = fx - (fx - VZ.tx) * (s / VZ.s);
  VZ.ty = fy - (fy - VZ.ty) * (s / VZ.s);
  VZ.s = s;
  if (s <= 1.01) { resetZoom(anim); return; }
  clampPan(); applyZoom(anim);
}

function stagePoint(cx, cy) { const b = stage.getBoundingClientRect(); return [cx - b.left, cy - b.top]; }

// Начали увеличивать: недогруженные картинки (версии фото, соседи) обрываем — браузер
// закрывает соединения, сервер снимает их запросы из очереди — и сразу грузим оригинал (ролик живого фото не трогаем).
// Если браузер не покажет оригинал (HEIC и т.п.) или он больше 25 МБ — версию 2048.
// оригинал, который браузер покажет сам (не HEIC и т.п.) и не больше 25 МБ
function canOriginal(ph) {
  const ext = ph[2].slice(ph[2].lastIndexOf('.')).toLowerCase();
  return ['.jpg', '.jpeg', '.png', '.webp', '.gif'].includes(ext) && ph[5] < 25 * 1024;
}
function goOriginal() {
  const ph = st.list[V.i];
  if (!ph || VZ.zoomedOnce || (ph[6] & F_VIDEO)) return;
  VZ.zoomedOnce = true;
  const want = canOriginal(ph) ? 'o' : 'p';
  if (V.loads.some(load => load.kind === want)) return;
  cancelLoads(); setLabel();
  if (RANK[want] > VZ.shown) loadStep(ph, V.token, want, '');
}

const tdist = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
const tmid = (t) => stagePoint((t[0].clientX + t[1].clientX) / 2, (t[0].clientY + t[1].clientY) / 2);

stage.addEventListener('touchstart', (e) => {
  VZ.lastTouch = Date.now();
  if (e.target.tagName === 'VIDEO') return;
  if (e.touches.length >= 2) VZ.multiAt = Date.now();          // щипок — не касание (двойное касание)
  if (e.touches.length === 2 && zoomActive()) {
    const [mx, my] = tmid(e.touches);
    VZ.pinch = { d0: tdist(e.touches) || 1, s0: VZ.s, mx, my, tx0: VZ.tx, ty0: VZ.ty };
    VZ.pan = null; VZ.moved = true;
    if (DR.axis) { DR.axis = null; paneTo(0, 0, 1, true); backdrop(1, true); sides(true); }   // второй палец — это щипок
  } else if (e.touches.length === 1) {
    const t = e.touches[0];
    VZ.pan = { x: t.clientX, y: t.clientY, tx0: VZ.tx, ty0: VZ.ty, t: Date.now() };
    VZ.moved = false; DR.axis = null;
  }
}, { passive: true });

stage.addEventListener('touchmove', (e) => {
  if (e.target.tagName === 'VIDEO') return;
  if (VZ.pinch && e.touches.length === 2) {
    e.preventDefault();
    const p = VZ.pinch, s = clamp(p.s0 * tdist(e.touches) / p.d0, 0.8, MAX_ZOOM);
    const [mx, my] = tmid(e.touches);
    // точка, бывшая под пальцами, остаётся под ними (и двигается вместе с ними)
    VZ.tx = mx - (p.mx - p.tx0) * (s / p.s0);
    VZ.ty = my - (p.my - p.ty0) * (s / p.s0);
    VZ.s = s; applyZoom(false);
  } else if (VZ.pan && e.touches.length === 1) {
    const t = e.touches[0], dx = t.clientX - VZ.pan.x, dy = t.clientY - VZ.pan.y;
    if (Math.abs(dx) + Math.abs(dy) > 8) VZ.moved = true;
    if (VZ.s > 1) { e.preventDefault(); VZ.tx = VZ.pan.tx0 + dx; VZ.ty = VZ.pan.ty0 + dy; clampPan(); applyZoom(false); }
    else if (!DR.busy) {
      // направление выбираем один раз: вбок — листание, вверх/вниз — выход
      if (!DR.axis && Math.abs(dx) + Math.abs(dy) > 10) DR.axis = Math.abs(dx) > Math.abs(dy) ? 'x' : 'y';
      if (DR.axis) { e.preventDefault(); dragMove(dx, dy); }
    }
  }
}, { passive: false });

stage.addEventListener('touchend', (e) => {
  if (e.target.tagName === 'VIDEO') return;
  if (VZ.pinch) {
    if (e.touches.length < 2) {
      VZ.pinch = null;
      if (VZ.s < 1.05) resetZoom(true); else { clampPan(); applyZoom(true); }
      // оставшийся палец продолжает двигать картинку, а не листать
      if (e.touches.length === 1) { const t = e.touches[0]; VZ.pan = { x: t.clientX, y: t.clientY, tx0: VZ.tx, ty0: VZ.ty, t: Date.now() }; VZ.moved = true; }
    }
    return;
  }
  if (!VZ.pan || e.touches.length) return;
  const t = e.changedTouches[0], dx = t.clientX - VZ.pan.x, dy = t.clientY - VZ.pan.y;
  const t0 = VZ.pan.t, quick = Date.now() - t0 < 300;
  VZ.pan = null;
  if (!VZ.moved && quick) return;                           // касание — его обрабатывает pointerup (живое фото)
  if (VZ.s > 1 || !DR.axis) { DR.axis = null; return; }   // при увеличении свайпы не листают
  dragEnd(dx, dy, Date.now() - t0);
}, { passive: true });

// ---- видео: щипок увеличивает, двумя пальцами — двигать; увеличенное — одним пальцем двигать,
// касание — пауза/воспроизведение. Пока увеличено, системные кнопки плеера спрятаны (иначе
// они увеличились бы вместе с кадром); вернул масштаб — кнопки на месте.
const VV = { s: 1, tx: 0, ty: 0, pinch: null, pan: null };
const vEl = $('v-video');
function vzApply() {
  const z = VV.s > 1.01;
  vEl.style.transformOrigin = '0 0';
  vEl.style.transform = z ? `translate(${VV.tx}px, ${VV.ty}px) scale(${VV.s})` : '';
  if (vEl.controls === z) vEl.controls = !z;
}
function vzReset() { VV.s = 1; VV.tx = 0; VV.ty = 0; VV.pinch = VV.pan = null; vzApply(); }
function vzClamp() {
  const W = vEl.clientWidth, H = vEl.clientHeight;
  VV.tx = clamp(VV.tx, W * (1 - VV.s), 0); VV.ty = clamp(VV.ty, H * (1 - VV.s), 0);
}
vEl.addEventListener('touchstart', (e) => {
  if (e.touches.length === 2) {
    e.preventDefault();
    const [mx, my] = tmid(e.touches);
    VV.pinch = { d0: tdist(e.touches) || 1, s0: VV.s, mx, my, tx0: VV.tx, ty0: VV.ty }; VV.pan = null;
  } else if (e.touches.length === 1 && VV.s > 1.01) {
    const t = e.touches[0]; VV.pan = { x: t.clientX, y: t.clientY, tx0: VV.tx, ty0: VV.ty, moved: false };
  }
}, { passive: false });
vEl.addEventListener('touchmove', (e) => {
  if (VV.pinch && e.touches.length === 2) {
    e.preventDefault();
    const p = VV.pinch, s = clamp(p.s0 * tdist(e.touches) / p.d0, 1, MAX_ZOOM);
    const [mx, my] = tmid(e.touches);
    VV.tx = mx - (p.mx - p.tx0) * (s / p.s0); VV.ty = my - (p.my - p.ty0) * (s / p.s0); VV.s = s;
    vzClamp(); vzApply();
  } else if (VV.pan && e.touches.length === 1) {
    e.preventDefault();
    const t = e.touches[0], dx = t.clientX - VV.pan.x, dy = t.clientY - VV.pan.y;
    if (Math.abs(dx) + Math.abs(dy) > 8) VV.pan.moved = true;
    VV.tx = VV.pan.tx0 + dx; VV.ty = VV.pan.ty0 + dy; vzClamp(); vzApply();
  }
}, { passive: false });
vEl.addEventListener('touchend', (e) => {
  if (VV.pinch && e.touches.length < 2) {
    VV.pinch = null;
    if (VV.s < 1.05) vzReset();
    if (e.touches.length === 1 && VV.s > 1.01) { const t = e.touches[0]; VV.pan = { x: t.clientX, y: t.clientY, tx0: VV.tx, ty0: VV.ty, moved: true }; }
    return;
  }
  if (VV.pan && !e.touches.length) {
    if (!VV.pan.moved) { if (vEl.paused) vEl.play().catch(() => {}); else vEl.pause(); }   // касание — пауза/пуск
    VV.pan = null;
  }
}, { passive: true });
vEl.addEventListener('dblclick', (e) => { if (VV.s > 1.01) { e.preventDefault(); vzReset(); } });

// мышь / трекпад
stage.addEventListener('wheel', (e) => {
  if (!zoomActive()) return;
  e.preventDefault();
  const [fx, fy] = stagePoint(e.clientX, e.clientY);
  // колесо мыши — щелчками по ~100 (или строками); тачпад — мелкими шагами и со сдвигом вбок
  const mouseWheel = e.deltaMode === 1 || (Math.abs(e.deltaY) >= 40 && e.deltaX === 0);
  if (e.ctrlKey) {                                          // щипок трекпада / Ctrl+колесо
    zoomAt(VZ.s * Math.exp(-e.deltaY * 0.01), fx, fy, false);
  } else if (mouseWheel) {
    // колесо мыши: вверх — увеличить (к курсору); вниз — уменьшить, а без увеличения —
    // открыть «Подробнее»; вверх при открытой панели — закрыть её
    if (e.deltaY < 0) { if (INFO.open) closeInfo(); else zoomAt(VZ.s * 1.25, fx, fy, true); }
    else if (VZ.s > 1.02) zoomAt(VZ.s * 0.8, fx, fy, true);
    else openInfo();
  } else if (VZ.s > 1) {                                    // прокрутка тачпадом двигает увеличенную картинку
    VZ.tx -= e.deltaX; VZ.ty -= e.deltaY; clampPan(); applyZoom(false);
  } else {
    // тачпад без увеличения: прокрутка вниз — открыть «Подробнее», вверх — закрыть
    wheelInfo(e.deltaY);
  }
}, { passive: false });

// накапливаем мелкие шаги тачпада: один жест — одно действие
let wheelAcc = 0, wheelT = 0, wheelLock = 0;
function wheelInfo(dy) {
  if (Date.now() < wheelLock) return;
  clearTimeout(wheelT); wheelT = setTimeout(() => { wheelAcc = 0; }, 250);
  wheelAcc += dy;
  if (wheelAcc > 60 && !INFO.open) { openInfo(); wheelAcc = 0; wheelLock = Date.now() + 500; }
  else if (wheelAcc < -60 && INFO.open) { closeInfo(); wheelAcc = 0; wheelLock = Date.now() + 500; }
}
// на самой панели: прокрутка вверх, когда она уже в самом верху, — закрыть
$('v-info').addEventListener('wheel', (e) => {
  if (e.deltaY < 0 && $('v-info').scrollTop <= 0 && !e.target.closest('.map')) {
    e.preventDefault();
    if (e.deltaMode === 1 || Math.abs(e.deltaY) >= 40) { if (Date.now() >= wheelLock) { closeInfo(); wheelLock = Date.now() + 500; } }
    else wheelInfo(e.deltaY);
  }
}, { passive: false });
stage.addEventListener('pointerdown', (e) => {
  if (e.pointerType !== 'mouse' || VZ.s <= 1 || e.button !== 0) return;
  VZ.drag = { x: e.clientX, y: e.clientY, tx0: VZ.tx, ty0: VZ.ty };
  stage.setPointerCapture(e.pointerId); stage.classList.add('drag');
});
stage.addEventListener('pointermove', (e) => {
  if (!VZ.drag) return;
  VZ.tx = VZ.drag.tx0 + e.clientX - VZ.drag.x; VZ.ty = VZ.drag.ty0 + e.clientY - VZ.drag.y; clampPan(); applyZoom(false);
});
const endDrag = () => { VZ.drag = null; stage.classList.remove('drag'); };
stage.addEventListener('pointerup', endDrag); stage.addEventListener('pointercancel', endDrag);
// Safari: свои жесты зума страницы в просмотрщике не нужны
for (const ev of ['gesturestart', 'gesturechange']) document.addEventListener(ev, (e) => { if (!$('viewer').hidden) e.preventDefault(); }, { passive: false });
window.addEventListener('resize', () => { if (VZ.s > 1) { clampPan(); applyZoom(false); } });

document.addEventListener('keydown', (e) => {
  if ($('viewer').hidden) return;
  const cx = stage.clientWidth / 2, cy = stage.clientHeight / 2;
  if (e.key === 'Escape') { if (VZ.s > 1) resetZoom(true); else closeViewer(); }
  else if (e.key === 'ArrowLeft' && VZ.s === 1) show(V.i - 1);
  else if (e.key === 'ArrowRight' && VZ.s === 1) show(V.i + 1);
  else if (zoomKey(e) !== null && zoomActive()) {
    e.preventDefault();                          // Ctrl + / − / 0 — масштаб фото, а не страницы
    const k = zoomKey(e);
    if (k === 1) zoomAt(VZ.s * 1.5, cx, cy, true);
    else if (k === -1) zoomAt(VZ.s / 1.5, cx, cy, true);
    else resetZoom(true);
  }
});

document.addEventListener('visibilitychange', () => { if (!document.hidden && !$('main').hidden) poll(); });

enter().catch(() => showLogin());
