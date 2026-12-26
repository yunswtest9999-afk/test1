'use strict';

// ===== 설정값 =====
const DATA_URL = 'data.enc';
const STORE_KEY = 'cards-state-v1';
const MIN_SEEN_MS = 700;      // 이보다 짧게 스치면 '안 본 것'으로 간주(빠르게 넘기는 중)
const QUICK_MS = 1800;        // 이보다 짧으면 '알고 넘김'
const MAX_DWELL_MS = 30000;   // 한 장당 머문 시간 상한(화면 켜두고 딴짓 대비)
const HOUR = 3600e3, DAY = 24 * HOUR;
const HOT_RATE = 0.5;         // 예상토픽(엑셀에서 토픽명이 빨간색)을 먼저 뽑을 확률
const RECENT_MAX = 80;        // 최근 본 카드는 이 장수 동안 다시 안 나옴

const $ = s => document.querySelector(s);
const esc = s => s.replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const rand = n => Math.floor(Math.random() * n);

// ===== 키 저장소 (IndexedDB, 복호화 키를 추출 불가 CryptoKey 로 보관) =====
const kdb = {
  open() {
    return new Promise((res, rej) => {
      const r = indexedDB.open('cards', 1);
      r.onupgradeneeded = () => r.result.createObjectStore('kv');
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  },
  async tx(mode, fn) {
    const db = await this.open();
    return new Promise((res, rej) => {
      const t = db.transaction('kv', mode);
      const q = fn(t.objectStore('kv'));
      t.oncomplete = () => res(q && q.result);
      t.onerror = () => rej(t.error);
    });
  },
  get(k) { return this.tx('readonly', s => s.get(k)); },
  set(k, v) { return this.tx('readwrite', s => s.put(v, k)); },
  del(k) { return this.tx('readwrite', s => s.delete(k)); },
};

// ===== 복호화 =====
const b64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));

async function deriveKey(pw, enc) {
  const base = await crypto.subtle.importKey('raw', new TextEncoder().encode(pw), 'PBKDF2', false, ['deriveKey']);
  return crypto.subtle.deriveKey(
    { name: 'PBKDF2', salt: b64(enc.salt), iterations: enc.iter, hash: 'SHA-256' },
    base, { name: 'AES-GCM', length: 256 }, false, ['decrypt']);
}

async function decrypt(enc, key) {
  const plain = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: b64(enc.iv) }, key, b64(enc.ct));
  const stream = new Blob([plain]).stream().pipeThrough(new DecompressionStream('gzip'));
  return JSON.parse(await new Response(stream).text());
}

// ===== 시작 =====
async function boot() {
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => {});
  if (navigator.storage && navigator.storage.persist) navigator.storage.persist().catch(() => {});

  let enc;
  try {
    enc = await (await fetch(DATA_URL)).json();
  } catch (e) {
    $('#msg').textContent = '데이터를 불러오지 못했습니다.\n처음 한 번은 인터넷 연결이 필요합니다.';
    return;
  }

  const saved = await kdb.get('key').catch(() => null);
  if (saved && saved.salt === enc.salt) {
    try { return start(await decrypt(enc, saved.key)); }
    catch (e) { await kdb.del('key').catch(() => {}); } // 비밀번호가 바뀐 경우
  }
  showLock(enc);
}

function showLock(enc) {
  $('#msg').hidden = true;
  $('#lock').hidden = false;
  $('#lock').onsubmit = async ev => {
    ev.preventDefault();
    const btn = $('#unlockBtn');
    btn.disabled = true; btn.textContent = '확인 중…'; $('#lockErr').textContent = '';
    try {
      const key = await deriveKey($('#pw').value, enc);
      const data = await decrypt(enc, key);
      await kdb.set('key', { salt: enc.salt, key }).catch(() => {}); // 저장 실패 시 다음에 다시 입력
      $('#lock').hidden = true;
      start(data);
    } catch (e) {
      $('#lockErr').textContent = '비밀번호가 맞지 않습니다.';
    } finally {
      btn.disabled = false; btn.textContent = '열기';
    }
  };
}

// ===== 학습 상태 =====
// S.c[id] = { n: 본 횟수, last: 마지막으로 본 시각, iv: 다음까지 간격(ms), h: 막힌 횟수 }
let S, CARDS, byId, SHEETS, pool;

function loadState() {
  try { S = JSON.parse(localStorage.getItem(STORE_KEY)) || {}; } catch (e) { S = {}; }
  S.c = S.c || {};
  S.recent = S.recent || [];
  S.sheets = S.sheets || null; // null = 전체
  S.day = S.day || { d: '', n: 0 };
}
function save() { try { localStorage.setItem(STORE_KEY, JSON.stringify(S)); } catch (e) {} }
function today() { const d = new Date(); return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`; }

function buildPool() {
  pool = S.sheets ? CARDS.filter(c => S.sheets.includes(c.s)) : CARDS;
  if (!pool.length) pool = CARDS;
}

// 중요도: 기출 표기 / 두음 있음 / 자주 막힘
function weight(c, st) {
  let w = 1;
  if (c.x) w += 0.6;
  if (c.k) w += 0.4;
  if (st && st.h) w += Math.min(st.h, 3) * 0.3;
  return w;
}

function wpick(list) {
  let sum = 0;
  for (const [, w] of list) sum += w;
  let r = Math.random() * sum;
  for (const [c, w] of list) { r -= w; if (r <= 0) return c; }
  return list[list.length - 1][0];
}

let shown = 0;          // 이번 실행에서 피드에 넣은 장수
const requeue = [];     // 막힌 카드: 이번 실행 중 몇 장 뒤에 다시 등장

function pick() {
  const now = Date.now();
  const qi = requeue.findIndex(q => q.at <= shown);
  if (qi >= 0) {
    const c = byId[requeue.splice(qi, 1)[0].id];
    if (c && pool.includes(c)) return c;
  }

  const recent = new Set(S.recent.slice(-Math.min(RECENT_MAX, Math.floor(pool.length / 3))));
  const due = [], fresh = [];
  let ahead = null, aheadLeft = Infinity;
  for (const c of pool) {
    if (recent.has(c.id)) continue;
    const st = S.c[c.id];
    if (!st) { fresh.push([c, weight(c)]); continue; }
    const r = (now - st.last) / st.iv;               // 1 이상이면 복습할 때가 됨
    if (r >= 1) due.push([c, weight(c, st) * Math.min(r, 4)]);
    else if (st.last + st.iv - now < aheadLeft) { aheadLeft = st.last + st.iv - now; ahead = c; }
  }
  // 예상토픽: 볼 때가 된 것(안 본 것 + 복습할 것)이 있으면 HOT_RATE 확률로 그 안에서만 고른다
  const hot = l => l.filter(([c]) => c.p);
  const hotDue = hot(due), hotFresh = hot(fresh);
  if ((hotDue.length || hotFresh.length) && Math.random() < HOT_RATE) return pickFrom(hotDue, hotFresh);
  if (due.length || fresh.length) return pickFrom(due, fresh);
  if (ahead) return ahead;                           // 전부 봤고 복습할 것도 없음 → 가장 임박한 것
  return pool[rand(pool.length)];
}

function pickFrom(due, fresh) {
  // 복습할 게 쌓일수록 복습 비중을 높인다(50%~85%)
  const pDue = !due.length ? 0 : !fresh.length ? 1 : Math.min(0.85, 0.5 + due.length / 200);
  return wpick(Math.random() < pDue ? due : fresh);
}

// 카드에서 벗어날 때 행동으로 자동 판단
function grade(card, dwell, opened) {
  if (!opened && dwell < MIN_SEEN_MS) return;      // 스쳐 지나감 → 기록 안 함
  const st = S.c[card.id] || { n: 0, last: 0, iv: 0, h: 0 };
  const expect = 2000 + (card.t.length + plainLen(card.d)) * 55; // 읽는 데 걸릴 예상 시간
  const imp = card.x ? 0.8 : 1;                    // 기출은 간격을 덜 늘림
  if (opened || dwell > Math.max(8000, expect * 1.8)) {        // 막힘
    st.h++;
    st.iv = st.n ? Math.max(4 * HOUR, st.iv * 0.4) : 6 * HOUR;
    requeue.push({ id: card.id, at: shown + 15 + rand(10) });
  } else if (dwell < QUICK_MS) {                   // 알고 넘김
    st.iv = st.n ? Math.min(180 * DAY, st.iv * 3 * imp) : 4 * DAY;
  } else {                                         // 보통
    st.iv = st.n ? Math.min(120 * DAY, st.iv * 2.2 * imp) : DAY;
  }
  st.n++;
  st.last = Date.now();
  S.c[card.id] = st;
  const t = today();
  if (S.day.d !== t) S.day = { d: t, n: 0 };
  S.day.n++;
  save();
  hud();
}

// ===== 피드 =====
let slots = [];          // { card, el, dwell, opened, graded }
let active = null;
const slotOf = new Map();
let io;

function hue(sheet) {
  const i = SHEETS.indexOf(sheet);
  return (i * 360 / Math.max(SHEETS.length, 1) + 220) % 360;
}

// atLineStart: 이 조각이 줄 첫머리에서 시작하는지(서식 구간으로 잘린 조각은 아닐 수 있음)
function hl(text, atLineStart = true) { // [정의] (개념) 같은 태그 강조
  return esc(text)
    .replace(/\[([^\]\n]{1,25})\]/g, '<span class="tag">[$1]</span>')
    .replace(/(^|\n)\(([^)\n]{1,12})\)/g, (m, p, t, off) =>
      off === 0 && p === '' && !atLineStart ? m : `${p}<span class="tag">(${t})</span>`);
}

// 엑셀 글자 서식 표시(\uE000{플래그}\uE002 … \uE001, build.py 참고) → span
const MARK = /\uE000([rbgBU]*)\uE002|\uE001/g;
const FCLS = { r: 'fr', b: 'fb', g: 'fg', B: 'fB', U: 'fU' };
const plainLen = s => s.replace(MARK, '').length;

function rich(s, tags = true) {
  let out = '', last = 0, open = false, lineStart = true, m;
  const put = t => {
    if (!t) return;
    out += tags ? hl(t, lineStart) : esc(t);
    lineStart = t.endsWith('\n');
  };
  MARK.lastIndex = 0;
  while ((m = MARK.exec(s))) {
    put(s.slice(last, m.index));
    if (open) { out += '</span>'; open = false; }
    if (m[1] !== undefined) {
      out += `<span class="${[...m[1]].map(f => FCLS[f]).join(' ')}">`;
      open = true;
    }
    last = MARK.lastIndex;
  }
  put(s.slice(last));
  if (open) out += '</span>';
  return out;
}

function renderCard(c) {
  const el = document.createElement('section');
  el.className = 'card';
  el.style.setProperty('--h', hue(c.s));
  const group = c.g && c.g !== c.t ? `<span>${esc(c.g)}</span>` : '';
  el.innerHTML =
    `<div class="meta"><span class="chip">${esc(c.s)}</span>${group}${c.p ? '<span class="badge hot">예상</span>' : ''}${c.x ? '<span class="badge">기출</span>' : ''}</div>` +
    `<h2 class="title">${esc(c.t)}</h2>` +
    (c.d ? `<p class="def">${rich(c.d)}</p>` : '') +
    (c.k ? `<div class="kw"><span class="kw-label">두음·키워드</span>${rich(c.k, false)}</div>` : '') +
    (c.b || c.n ? '<div class="more">탭해서 전체 보기</div>' : '');
  el.addEventListener('click', () => openDetail(slotOf.get(el)));
  return el;
}

function append(n) {
  const feed = $('#feed');
  for (let i = 0; i < n; i++) {
    const c = pick();
    S.recent.push(c.id);
    if (S.recent.length > 500) S.recent.splice(0, S.recent.length - 500);
    const el = renderCard(c);
    const slot = { card: c, el, dwell: 0, opened: false, graded: false };
    slotOf.set(el, slot);
    slots.push(slot);
    feed.appendChild(el);
    io.observe(el);
    shown++;
  }
  save();
}

function finish(slot) {
  if (!slot || slot.graded) return;
  if (!slot.opened && slot.dwell < MIN_SEEN_MS) return; // 아직 판단할 만큼 안 봄
  slot.graded = true;
  grade(slot.card, Math.min(slot.dwell, MAX_DWELL_MS), slot.opened);
}

function setActive(slot) {
  if (slot === active) return;
  finish(active);
  active = slot;
  const idx = slots.indexOf(slot);
  if (idx >= slots.length - 3) append(5);
  trim(idx);
}

// DOM 이 너무 길어지지 않게 지나간 카드 정리
function trim(idx) {
  if (slots.length < 70 || idx < 40) return;
  const feed = $('#feed');
  const h = feed.clientHeight;
  const gone = slots.splice(0, 20);
  for (const s of gone) { io.unobserve(s.el); slotOf.delete(s.el); s.el.remove(); }
  feed.scrollTop -= gone.length * h;
}

// 머문 시간 측정: 화면이 보이는 동안만
let lastTick = performance.now();
function tick() {
  const now = performance.now();
  const dt = Math.min(now - lastTick, 1000);
  lastTick = now;
  if (active && document.visibilityState === 'visible' && $('#menu').hidden) active.dwell += dt;
}

// ===== 전체 보기 =====
function openDetail(slot) {
  if (!slot) return;
  const c = slot.card;
  if (!c.b && !c.n && !c.k) return;
  slot.opened = true;
  $('#dMeta').textContent = [c.s, c.g].filter(Boolean).join(' · ');
  $('#dBody').innerHTML =
    `<h2>${esc(c.t)}</h2>` +
    (c.b ? `<div class="d-text">${rich(c.b)}</div>` : `<div class="d-text">${rich(c.d)}</div>`) +
    (c.n ? `<h3>비고</h3><div class="d-text">${rich(c.n)}</div>` : '') +
    (c.k ? `<h3>두음·키워드</h3><div class="d-text">${rich(c.k, false)}</div>` : '');
  $('#dBody').scrollTop = 0;
  $('#detail').hidden = false;
}
function closeDetail() { $('#detail').hidden = true; }

// ===== 메뉴 =====
function stats() {
  const now = Date.now();
  let seen = 0, due = 0, hard = 0;
  for (const c of pool) {
    const st = S.c[c.id];
    if (!st) continue;
    seen++;
    if (now - st.last >= st.iv) due++;
    if (st.h >= 2) hard++;
  }
  return { seen, due, hard, total: pool.length };
}

function openMenu() {
  const counts = {};
  for (const c of CARDS) counts[c.s] = (counts[c.s] || 0) + 1;
  $('#sheetList').innerHTML = SHEETS.map(s =>
    `<label><input type="checkbox" value="${esc(s)}" ${!S.sheets || S.sheets.includes(s) ? 'checked' : ''}>${esc(s)} <small>${counts[s]}</small></label>`
  ).join('');
  const st = stats();
  $('#stats').innerHTML =
    `본 카드 ${st.seen} / ${st.total}<br>복습할 때가 된 카드 ${st.due}<br>자주 막힌 카드 ${st.hard}<br>오늘 본 횟수 ${S.day.d === today() ? S.day.n : 0}`;
  $('#ver').textContent = '데이터: ' + (window.DATA_VERSION || '');
  $('#menu').hidden = false;
}

function closeMenu() {
  const checked = [...document.querySelectorAll('#sheetList input:checked')].map(i => i.value);
  const next = checked.length === SHEETS.length || !checked.length ? null : checked;
  $('#menu').hidden = true;
  if (JSON.stringify(next) === JSON.stringify(S.sheets)) return;
  S.sheets = next;
  save();
  buildPool();
  // 아직 안 본 다음 카드들은 버리고 새 과목 기준으로 다시 채움
  const idx = slots.indexOf(active);
  for (const s of slots.splice(idx + 1)) { io.unobserve(s.el); slotOf.delete(s.el); s.el.remove(); }
  append(5);
  hud();
}

async function exportState() {
  const blob = new Blob([JSON.stringify({ v: 1, exported: new Date().toISOString(), state: S })], { type: 'application/json' });
  const name = `cards-backup-${today()}.json`;
  const file = new File([blob], name, { type: 'application/json' });
  if (navigator.canShare && navigator.canShare({ files: [file] })) {
    try { await navigator.share({ files: [file] }); return; } catch (e) { if (e.name === 'AbortError') return; }
  }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

async function importState(file) {
  try {
    const j = JSON.parse(await file.text());
    if (!j.state || !j.state.c) throw new Error();
    if (!confirm('지금 기록을 백업 파일 내용으로 바꿉니다. 계속할까요?')) return;
    localStorage.setItem(STORE_KEY, JSON.stringify(j.state));
    location.reload();
  } catch (e) { alert('백업 파일을 읽지 못했습니다.'); }
}

function hud() {
  const st = stats();
  $('#hud').textContent = `오늘 ${S.day.d === today() ? S.day.n : 0}장 · 복습 ${st.due}`;
}

// ===== 실행 =====
function start(data) {
  CARDS = data.cards;
  window.DATA_VERSION = data.version;
  byId = Object.fromEntries(CARDS.map(c => [c.id, c]));
  SHEETS = [...new Set(CARDS.map(c => c.s))];
  loadState();
  // 엑셀에서 지워진 카드의 기록 정리
  for (const id of Object.keys(S.c)) if (!byId[id]) delete S.c[id];
  buildPool();

  $('#msg').hidden = true;
  const feed = $('#feed');
  feed.hidden = false;
  $('#hud').hidden = false;
  $('#menuBtn').hidden = false;

  io = new IntersectionObserver(entries => {
    for (const e of entries) if (e.isIntersecting) setActive(slotOf.get(e.target));
  }, { root: feed, threshold: 0.6 });

  append(6);
  hud();
  setInterval(tick, 250);

  document.addEventListener('visibilitychange', () => {
    lastTick = performance.now();
    if (document.visibilityState === 'hidden') { finish(active); save(); }
  });
  $('#dClose').onclick = closeDetail;
  $('#menuBtn').onclick = openMenu;
  $('#mClose').onclick = closeMenu;
  $('#exportBtn').onclick = exportState;
  $('#importFile').onchange = e => e.target.files[0] && importState(e.target.files[0]);
  $('#forgetBtn').onclick = async () => {
    if (!confirm('저장된 비밀번호를 지웁니다. 다음 실행 때 다시 입력해야 합니다.')) return;
    await kdb.del('key').catch(() => {});
    location.reload();
  };
}

boot();
