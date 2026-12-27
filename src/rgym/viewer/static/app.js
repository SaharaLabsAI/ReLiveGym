/* rgym episode viewer: the page (API shapes in server.py).
 *
 * Vanilla JavaScript, no framework, no build step, no external resources (it is used offline
 * through an ssh tunnel). The page knows no agent CLI: it renders the item kinds of reader.py's KINDS.
 *
 * Record content is untrusted: every value from the API reaches the DOM as text only, through
 * h() (text nodes) or textContent. No HTML-parsing DOM API is used anywhere in this file, nothing
 * is rendered as Markdown, and no record value is put into an href or src. The only links are to
 * our own /api/ URLs, built from validated hashes; query values go through encodeURIComponent.
 */

const LINE_CAP = 200;          // long text: lines shown before "show all"
const CHAR_CAP = 40000;        // ... and characters, for very long lines
const DASH = '—';
const HEX64 = /^[0-9a-f]{64}$/;
const TABS = ['files', 'network', 'processes', 'record'];
const ROOTS = ['workspace', 'home', 'cron'];
// The container paths of the journal roots, to ask /api/lines about a selected file.
const ROOT_ABS = { workspace: '/workspace/', home: '/home/agent/' };
const KINDS = new Set(['session', 'context', 'instruction', 'turn_start', 'turn_end', 'prompt', 'message',
  'reasoning', 'tool_call', 'tool_output', 'command', 'file_change', 'model_call', 'other']);
const TRIGGERS = new Set(['cron', 'exec', 'agent']);
const PROBLEMS = new Set(['refused', 'failed', 'unjoined', 'no_session_log']);
const NET_WINDOW_NS = 15 * 60 * 1e9;   // "around the cursor" scope of the network tab: ±15 min
const STALE_S = 90;                    // live: a status or record age above this is shown amber

const S = {
  ep: null, epErr: null, epAt: 0, live: false, follow: false,
  sessions: [], byId: new Map(), sel: null, sessPolls: 0, sessPending: false,
  cursor: null, tab: 'files', dirty: new Set(TABS), wide: false,
  it: null, running: [],
  tl: null, tlErr: null, view: null, multiDay: false, tlCursor: null,
  clock: null, snaps: [],
  files: { root: 'workspace', at: 'auto', path: null, filter: '', key: null, box: null, tree: null },
  net: { leg: '', kind: '', scope: 'session', rows: [], before: null, sel: null, kinds: new Set(['llm', 'env', 'egress']),
    tbody: null, more: null, detail: null, count: null },
  tok: { files: 0, network: 0, processes: 0, record: 0, items: 0 },
  ages: [], sse: null, sseState: 'off', sseErr: false, tlTimer: null, tlLast: 0,
};

/* ---------------------------------------------------------------- DOM, text only */

const PROPS = new Set(['type', 'value', 'checked', 'disabled', 'hidden', 'open', 'placeholder', 'selected']);

function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  if (props) {
    for (const k of Object.keys(props)) {
      const v = props[k];
      if (v == null || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k === 'title') e.title = String(v);
      else if (k === 'click') e.addEventListener('click', v);
      else if (k === 'change') e.addEventListener('change', v);
      else if (k === 'input') e.addEventListener('input', v);
      else if (PROPS.has(k)) e[k] = v;
      else throw new Error('h(): unsupported property ' + k);
    }
  }
  add(e, kids);
  return e;
}

function add(e, kids) {
  for (const c of kids) {
    if (c == null || c === false) continue;
    if (Array.isArray(c)) add(e, c);
    else if (c instanceof Node) e.appendChild(c);
    else e.appendChild(document.createTextNode(String(c)));
  }
}

const $ = (id) => document.getElementById(id);
const cls = (...xs) => xs.filter(Boolean).join(' ');
const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const badge = (text, c, title) => h('span', { class: cls('b', c), title }, text);
const lab = (text) => h('span', { class: 'lab' }, text);
const mono = (text, c) => h('span', { class: cls('mono', c) }, text);
const muted = (text) => h('span', { class: 'muted' }, text);

/* ---------------------------------------------------------------- values */

function str(v) {
  if (v == null) return DASH;
  if (typeof v === 'string') return v;
  if (typeof v === 'object') { try { return JSON.stringify(v); } catch { return String(v); } }
  return String(v);
}

function jsonPretty(v) {
  if (typeof v === 'string') {
    try { return JSON.stringify(JSON.parse(v), null, 2); } catch { return v; }
  }
  try { return JSON.stringify(v, null, 2); } catch { return String(v); }
}

/** JSON for display: integers past 2^53 (container and wall ns) keep their exact digits, as strings,
 *  where the browser gives the reviver the source text; elsewhere they stay (rounded) numbers. */
function exactParse(text) {
  return JSON.parse(text, (k, v, ctx) => (typeof v === 'number' && Number.isInteger(v) && !Number.isSafeInteger(v)
    && ctx && typeof ctx.source === 'string' && /^-?\d+$/.test(ctx.source) ? ctx.source : v));
}

function oneLine(v, n = 400) {
  let s = typeof v === 'string' ? v : str(v);
  s = s.replace(/\s+/g, ' ').trim();
  return s.length > n ? s.slice(0, n) + '…' : s;
}

function countLines(s) {
  if (typeof s !== 'string' || !s) return 0;
  let n = 1, i = -1;
  while ((i = s.indexOf('\n', i + 1)) >= 0) n++;
  return s.endsWith('\n') ? n - 1 : n;
}

const short = (sha) => (typeof sha === 'string' && sha ? sha.slice(0, 8) : DASH);

function fmtInt(n) { return isNum(n) ? Math.round(n).toLocaleString('en-US') : DASH; }

function fmtK(n) {
  if (!isNum(n)) return DASH;
  const a = Math.abs(n);
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 0 : 1) + 'M';
  if (a >= 1e3) return (n / 1e3).toFixed(a >= 1e5 ? 0 : 1) + 'k';
  return String(Math.round(n));
}

const plural = (n, w) => `${fmtInt(n)} ${w}${n === 1 ? '' : 's'}`;

/** a budget: whole cents */
const fmtBudget = (x) => (isNum(x) ? '$' + x.toFixed(2) : DASH);

function fmtUsd(x) {
  if (!isNum(x)) return DASH;
  const a = Math.abs(x);
  if (a === 0) return '$0';
  if (a < 0.1) return '$' + x.toFixed(5);
  if (a < 10) return '$' + x.toFixed(3);
  return '$' + x.toFixed(2);
}

function fmtBytes(n) {
  if (!isNum(n)) return DASH;
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}

function fmtDur(sec) {
  if (!isNum(sec)) return DASH;
  const neg = sec < 0, s = Math.abs(sec);
  let out;
  if (s < 0.01) out = (s * 1000).toFixed(1) + ' ms';
  else if (s < 1) out = Math.round(s * 1000) + ' ms';
  else if (s < 60) out = s.toFixed(1) + ' s';
  else if (s < 3600) out = Math.floor(s / 60) + ' m ' + String(Math.floor(s % 60)).padStart(2, '0') + ' s';
  else if (s < 86400) out = Math.floor(s / 3600) + ' h ' + String(Math.floor((s % 3600) / 60)).padStart(2, '0') + ' m';
  else out = Math.floor(s / 86400) + ' d ' + String(Math.floor((s % 86400) / 3600)).padStart(2, '0') + ' h';
  return (neg ? '−' : '') + out;
}
const fmtMs = (ms) => (isNum(ms) ? fmtDur(ms / 1000) : DASH);

/* A session has two durations: on the run's clock, and in real time. The clock preset decides how much of a
   model call's real time the run's clock counts, so a session can be far shorter on the clock. */
const CLOCK_TITLE = 'how far the run’s clock moved; the run’s clock preset decides whether model calls move it';
const realTime = (s) => (s.model_wall_s > 0 ? ` in ${fmtDur(s.model_wall_s)} real` : '');

function fmtDrift(ms) {
  if (!isNum(ms)) return DASH;
  const sign = ms > 0 ? '+' : ms < 0 ? '−' : '';
  const a = Math.abs(ms);
  if (a < 1) return sign + Math.round(a * 1000) + ' µs';
  return sign + (a < 1000 ? a.toFixed(a < 10 ? 2 : 0) + ' ms' : fmtDur(a / 1000));
}

/* times: the record's *_iso strings are preferred; ns are container time */

function isoOf(iso, ns) {
  if (typeof iso === 'string' && iso) return iso;
  if (isNum(ns)) {
    const d = new Date(ns / 1e6);
    if (!Number.isNaN(d.getTime())) return d.toISOString();
  }
  return null;
}

const ISO_RE = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d+)?/;

/** "2026-10-07 07:33:17" */
function fmtTime(iso, ns) {
  const s = isoOf(iso, ns);
  if (!s) return DASH;
  const m = ISO_RE.exec(s);
  return m ? `${m[1]}-${m[2]}-${m[3]} ${m[4]}` : s;
}

/** "07:33:17" (with "10-07 " when the window spans days; with ".123" when ms) */
function fmtClock(iso, ns, ms) {
  const s = isoOf(iso, ns);
  if (!s) return DASH;
  const m = ISO_RE.exec(s);
  if (!m) return s;
  const frac = ms ? (m[5] || '.000').slice(0, 4).padEnd(4, '0') : '';
  return (S.multiDay ? `${m[2]}-${m[3]} ` : '') + m[4] + frac;
}

function nsToIso(ns) { return isoOf(null, ns); }

/** a command's string: for ["/bin/bash", "-lc", X] it is X */
function cmdString(argv) {
  if (argv == null) return DASH;
  if (typeof argv === 'string') return argv;
  if (!Array.isArray(argv)) return str(argv);
  const a = argv.map((x) => (typeof x === 'string' ? x : str(x)));
  if (a.length === 3 && /(^|\/)(ba|z|da|k|fi)?sh$/.test(a[0]) && /^-[a-z]*c$/.test(a[1])) return a[2];
  return a.map((x) => (/^[\w@%+=:,./-]+$/.test(x) ? x : "'" + x.replace(/'/g, "'\\''") + "'")).join(' ');
}

const cleanCwd = (c) => (typeof c === 'string' && c.startsWith('file://') ? c.slice(7) : str(c));

/* ---------------------------------------------------------------- HTTP */

function url(path, params) {
  if (!params) return path;
  const q = [];
  for (const k of Object.keys(params)) {
    const v = params[k];
    if (v == null || v === '') continue;
    q.push(encodeURIComponent(k) + '=' + encodeURIComponent(typeof v === 'number' ? numStr(v) : String(v)));
  }
  return q.length ? path + '?' + q.join('&') : path;
}

/** an integer as digits (container ns are ~1.8e18: never exponent notation below 1e21) */
function numStr(v) { return Number.isInteger(v) ? String(v) : String(Math.round(v)); }

async function getJSON(path, params) {
  let r;
  try { r = await fetch(url(path, params), { headers: { Accept: 'application/json' }, cache: 'no-store' }); }
  catch (e) { return { ok: false, status: 0, error: 'the viewer is not reachable' }; }
  let body = null;
  try { body = await r.json(); } catch { body = null; }
  if (!r.ok) return { ok: false, status: r.status, error: (body && typeof body.error === 'string' && body.error) || r.statusText };
  return { ok: true, status: r.status, data: body || {} };
}

async function getText(path, params) {
  let r;
  try { r = await fetch(url(path, params), { cache: 'no-store' }); }
  catch (e) { return { ok: false, status: 0, error: 'the viewer is not reachable' }; }
  if (!r.ok) {
    let j = null;
    try { j = await r.json(); } catch { j = null; }
    return { ok: false, status: r.status, error: (j && typeof j.error === 'string' && j.error) || r.statusText };
  }
  return { ok: true, status: r.status, text: await r.text(), truncated: r.headers.get('X-RGYM-Truncated') };
}

function errText(r) {
  if (!r) return 'error';
  if (r.status === 404) return 'not recorded in this episode' + (r.error ? ` (${r.error})` : '');
  if (r.status === 0) return r.error || 'the viewer is not reachable';
  return `error ${r.status}` + (r.error ? `: ${r.error}` : '');
}
const errBox = (r) => h('div', { class: cls('err', r && r.status === 404 && 'missing') }, errText(r));

/* ---------------------------------------------------------------- text blocks */

function clipText(s, lines, chars) {
  let i = -1, n = 0;
  while (n < lines) {
    const j = s.indexOf('\n', i + 1);
    if (j < 0) { i = -1; break; }
    i = j; n++;
  }
  let head = i >= 0 && i < s.length - 1 ? s.slice(0, i) : s;
  if (head.length > chars) head = head.slice(0, chars);
  return head;
}

/** monospace (or prose) pre-wrap text; the first LINE_CAP lines, then "show all" */
function longText(text, opt = {}) {
  const s = text == null ? '' : typeof text === 'string' ? text : jsonPretty(text);
  const pre = h('pre', { class: cls(opt.prose ? 'prose' : 'mono', opt.cls) });
  if (!s) {
    pre.classList.add('muted');
    pre.textContent = opt.empty || (text == null ? 'not recorded' : '(empty)');
    return pre;
  }
  const head = clipText(s, opt.lines || LINE_CAP, opt.chars || CHAR_CAP);
  pre.textContent = head;
  if (head.length >= s.length) return pre;
  const total = countLines(s);
  const btn = h('button', { type: 'button', class: 'link', click: () => { pre.textContent = s; btn.remove(); } },
    `show all (${fmtInt(total)} lines, ${fmtBytes(s.length)})`);
  return h('div', { class: 'long' }, pre, btn);
}

function diffCls(ln) {
  if (ln.startsWith('diff --git') || ln.startsWith('index ') || ln.startsWith('+++') || ln.startsWith('---')
    || ln.startsWith('new file') || ln.startsWith('deleted file') || ln.startsWith('similarity')
    || ln.startsWith('rename ') || ln.startsWith('old mode') || ln.startsWith('new mode')) return 'd-meta';
  if (ln.startsWith('@@')) return 'd-hunk';
  if (ln.startsWith('+')) return 'd-add';
  if (ln.startsWith('-')) return 'd-del';
  return null;
}

/** a unified diff, lines coloured (each line a text node in a span) */
function diffView(text) {
  const lines = (text || '').split('\n');
  if (lines.length && lines[lines.length - 1] === '') lines.pop();
  const pre = h('pre', { class: 'mono diff' });
  if (!lines.length) { pre.classList.add('muted'); pre.textContent = '(no differences)'; return pre; }
  const fill = (n) => {
    const frag = document.createDocumentFragment();
    for (const ln of lines.slice(0, n)) frag.appendChild(h('span', { class: diffCls(ln) }, ln + '\n'));
    pre.replaceChildren(frag);
  };
  const cap = LINE_CAP * 2;
  fill(cap);
  if (lines.length <= cap) return pre;
  const btn = h('button', { type: 'button', class: 'link', click: () => { fill(lines.length); btn.remove(); } },
    `show all (${fmtInt(lines.length)} lines)`);
  return h('div', { class: 'long' }, pre, btn);
}

/** a <details> whose body is built on first open */
function det(sumKids, bodyFn, open, c) {
  const d = h('details', { class: c });
  d.appendChild(h('summary', null, sumKids));
  let built = false;
  const build = () => {
    if (built) return;
    built = true;
    let body;
    try { body = bodyFn(); } catch (e) { body = h('div', { class: 'err' }, 'cannot render: ' + e.message); }
    d.appendChild(h('div', { class: 'det-b' }, body));
  };
  if (open) { d.open = true; build(); }
  d.addEventListener('toggle', () => { if (d.open) build(); });
  return d;
}

function valueNode(v) {
  if (v == null) return muted(DASH);
  if (typeof v === 'boolean') return h('span', { class: v ? 'green' : 'red' }, String(v));
  if (typeof v === 'object') {
    const c = str(v);
    return c.length <= 120 ? mono(c) : longText(jsonPretty(v), { lines: 40 });
  }
  return h('span', { class: typeof v === 'number' ? 'mono' : null }, String(v));
}

function kv(obj, keys) {
  const t = h('table', { class: 'kv' });
  if (!obj || typeof obj !== 'object') return h('div', { class: 'muted' }, obj == null ? DASH : String(obj));
  for (const k of keys || Object.keys(obj)) {
    if (!(k in obj)) continue;
    t.appendChild(h('tr', null, h('th', null, k), h('td', null, valueNode(obj[k]))));
  }
  return t;
}

/** cols: [{label, get(row) -> Node|scalar, c}] */
function table(cols, rows, rowCls) {
  const t = h('table', { class: 'grid' });
  t.appendChild(h('thead', null, h('tr', null, cols.map((c) => h('th', { class: c.c }, c.label)))));
  const tb = h('tbody');
  for (const r of rows) {
    tb.appendChild(h('tr', { class: rowCls ? rowCls(r) : null }, cols.map((c) => {
      let v;
      try { v = c.get(r); } catch { v = null; }
      return h('td', { class: c.c }, v instanceof Node ? v : v == null ? DASH : String(v));
    })));
  }
  t.appendChild(tb);
  return t;
}

/* ---------------------------------------------------------------- the hash: #s=&t=&tab= */

function readHash() {
  const p = new URLSearchParams(location.hash.replace(/^#/, ''));
  const t = p.get('t');
  return { s: p.get('s'), t: t != null && /^\d+$/.test(t) ? Number(t) : null, tab: p.get('tab') };
}

function writeHash() {
  const p = new URLSearchParams();
  if (S.sel != null) p.set('s', S.sel);
  if (isNum(S.cursor)) p.set('t', numStr(S.cursor));
  p.set('tab', S.tab);
  const next = '#' + p.toString();
  if (location.hash !== next) history.replaceState(null, '', next);
}

/* ---------------------------------------------------------------- header */

async function loadEpisode() {
  const r = await getJSON('api/episode');
  if (!r.ok) { S.epErr = r; renderHeader(); return false; }
  S.ep = r.data;
  S.epErr = null;
  S.epAt = Date.now();
  if (typeof S.ep.episode === 'string') document.title = S.ep.episode + ' · rgym viewer';
  renderHeader();
  return true;
}

function nowNs() {
  const n = S.ep && S.ep.now;
  if (!n || !isNum(n.container_ns)) return null;
  if (S.ep.mode === 'real') return n.container_ns + (Date.now() - S.epAt) * 1e6;   // real: rate 1
  return n.container_ns;
}

function cursorOrNow() {
  if (isNum(S.cursor)) return S.cursor;
  const n = nowNs();
  if (n != null) return n;
  return S.tl && isNum(S.tl.end_ns) ? S.tl.end_ns : null;
}

function hItem(k, v, title, c) {
  return h('span', { class: cls('h-item', c), title }, h('span', { class: 'h-k' }, k), h('span', { class: 'h-v' }, v));
}

function ageItem(label, base, title) {
  const v = h('span', { class: 'h-v' });
  const el = h('span', { class: 'h-item', title }, h('span', { class: 'h-k' }, label), v);
  S.ages.push({ el, v, base });
  return el;
}

function tickAges() {
  const dt = (Date.now() - S.epAt) / 1000;
  for (const a of S.ages) {
    if (!isNum(a.base)) { a.v.textContent = DASH; continue; }
    const age = a.base + dt;
    a.v.textContent = fmtDur(age) + ' ago';
    a.el.classList.toggle('stale', S.live && age > STALE_S);
  }
  if (S.live && S.ep && S.ep.mode === 'real' && S.nowEl) S.nowEl.textContent = fmtTime(null, nowNs());
}

function wallAt(c) {
  const pts = S.clock && Array.isArray(S.clock.points) ? S.clock.points : null;
  if (!pts || !pts.length || !isNum(c)) return null;
  let lo = 0, hi = pts.length - 1, k = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (isNum(pts[mid].container_ns) && pts[mid].container_ns <= c) { k = mid; lo = mid + 1; } else hi = mid - 1;
  }
  const p = pts[k];
  if (!isNum(p.wall_ns) || !isNum(p.container_ns)) return null;
  const rate = Array.isArray(p.rate) && p.rate.length === 2 ? p.rate : [1, 1];
  if (!rate[0]) return p.wall_ns;
  return p.wall_ns + ((c - p.container_ns) * rate[1]) / rate[0];
}

function spendItems(sp) {
  const out = [];
  if (!sp || typeof sp !== 'object') return out;
  const meter = (usd, budget) => {
    if (!isNum(usd) || !isNum(budget) || budget <= 0) return null;
    const f = Math.max(0, Math.min(1, usd / budget));
    const bar = h('span');
    bar.style.width = (f * 100).toFixed(1) + '%';
    return h('span', { class: cls('meter', f >= 0.9 && 'hot') }, bar);
  };
  const cross = sp.status_spend ? 'status.json spend (cross-check): ' + str(sp.status_spend) : '';
  for (const [name, r] of Object.entries(sp.routes || {})) {
    if (!r || typeof r !== 'object') continue;
    const title = [`route ${name}`, `usd ${str(r.usd)}`, `budget_usd ${str(r.budget_usd)}`,
      `budget_usd_per_day ${str(r.budget_usd_per_day)}`, r.usd_day != null ? `usd_day ${str(r.usd_day)}` : null, cross]
      .filter(Boolean).join('\n');
    out.push(h('span', { class: 'h-item', title }, h('span', { class: 'h-k' }, name),
      h('span', { class: 'h-v' }, fmtUsd(r.usd), ' / ', fmtBudget(r.budget_usd)), meter(r.usd, r.budget_usd)));
  }
  for (const [name, e] of Object.entries(sp.envs || {})) {
    if (!e || typeof e !== 'object') continue;
    const title = `environment ${name}\nusd ${str(e.usd)}, requests ${str(e.requests)}, budget_usd ${str(e.budget_usd)}`;
    out.push(h('span', { class: 'h-item', title }, h('span', { class: 'h-k' }, name),
      h('span', { class: 'h-v' }, fmtUsd(e.usd), e.budget_usd != null ? ' / ' + fmtBudget(e.budget_usd) : '',
        isNum(e.requests) ? ` · ${fmtInt(e.requests)} req` : ''), meter(e.usd, e.budget_usd)));
  }
  return out;
}

/** The sessions' joined USD by the wake their firing ran under; null when none. */
function wakeSpendItem(list) {
  const rows = Array.isArray(list) ? list.filter((x) => x && typeof x === 'object') : [];
  if (!rows.length) return null;
  const text = rows.map((x) => `${x.wake == null ? 'no wake' : str(x.wake)} ${fmtUsd(x.usd)}`).join(' · ');
  return hItem('by wake', text, 'the sessions’ joined USD by the wake their firing ran under;\n'
    + 'model calls joined to no session count only in the route totals');
}

function renderHeader() {
  const hd = $('hdr');
  S.ages = [];
  S.nowEl = null;
  const ep = S.ep;
  if (!ep) { hd.replaceChildren(h('div', { class: 'h-row' }, S.epErr ? errBox(S.epErr) : muted('loading…'))); return; }
  const state = ep.ended ? badge('ended', 'b-ok', 'end.json: ' + str(ep.end && ep.end.ended_wall_iso))
    : ep.follow ? badge('following', 'b-live', 'reading the volumes as they are written')
      : badge('not following', 'b-warn', 'neither ended nor followed: the record as it was when the viewer started');
  const sse = S.live ? h('span', { class: cls('sse', S.sseState === 'live' ? 'green' : 'amber') },
    S.sseState === 'live' ? 'events ●' : 'events: ' + S.sseState) : null;
  let follow = null;
  if (S.live) {
    const cb = h('input', { type: 'checkbox', checked: S.follow, change: (e) => { S.follow = e.target.checked; } });
    follow = h('label', { class: 'toggle', title: 'select new sessions when they start and keep the trajectory scrolled to its end' }, cb, ' follow');
  }
  const host = ep.host && typeof ep.host === 'object' ? ep.host.label || ep.host.hostname : ep.host;
  const row1 = h('div', { class: 'h-row' },
    h('span', { class: 'h-ep mono', title: 'project ' + str(ep.project) }, str(ep.episode)),
    badge(str(ep.mode), ep.mode === 'sim' ? 'b-sim' : 'b-real'),
    hItem('agent', str(ep.agent)),
    hItem('profile', str(ep.profile)),
    hItem('model', [ep.model, ep.effort].filter((x) => x != null).map(String).join(' / ') || DASH,
      'the newest model row’s llm.model / llm.reasoning_effort'),
    hItem('host', str(host), ep.host && typeof ep.host === 'object' ? str(ep.host) : null),
    hItem('created', fmtTime(ep.created_wall_iso), 'wall time'),
    hItem('clock end', fmtTime(ep.clock_end_iso)),
    hItem('layout', str(ep.layout)),
    ep.archived ? badge('archived', 'b-warn', 'opened from ' + str(ep.archived.run) + '/archive.tar.zst (archived '
      + fmtTime(ep.archived.archive_made) + ' wall); the viewer reads a checked copy, the run directory is not touched') : null,
    state,
    ep.pause && typeof ep.pause === 'object' ? badge('paused ' + fmtTime(ep.pause.t_iso)
      + (ep.pause.at_end ? ' at the window end' : ''), 'b-warn', 'pause.json: the episode is held in place') : null,
    isNum(ep.pauses) && ep.pauses > 0 ? hItem('pauses', String(ep.pauses), 'pauses that are over (pauses.jsonl)') : null,
    sse, h('span', { class: 'grow' }), follow);
  const fk = ep.fork && typeof ep.fork === 'object' ? ep.fork : null;
  const rowFork = fk ? h('div', { class: 'h-row muted' },
    `forked from ${str(fk.episode)} at ${str(fk.checkpoint)} (${fmtTime(fk.t_iso)})`) : null;

  const times = [];
  if (S.live && ep.now) {
    const n = ep.now;
    S.nowEl = h('span', { class: 'h-v mono' }, fmtTime(n.container_iso, n.container_ns));
    times.push(h('span', { class: 'h-item', title: 'container time now' }, h('span', { class: 'h-k' }, 'now'), S.nowEl));
    times.push(hItem('wall', fmtTime(null, n.wall_ns), 'wall time at the last header refresh'));
    times.push(hItem('drift', fmtDrift(n.drift_ms), 'container time minus wall time'));
  }
  if (isNum(S.cursor) || !S.live) {
    const c = cursorOrNow();
    const w = wallAt(c);
    const wt = w != null ? `\nwall ${fmtTime(null, w)} · drift ${fmtDrift((c - w) / 1e6)} (from the clock log)` : '';
    times.push(hItem('cursor', fmtTime(null, c), 'container time at the cursor' + wt));
    if (w != null && !S.live) {
      times.push(hItem('wall', fmtTime(null, w), 'wall time at the cursor, from the clock log'));
      times.push(hItem('drift', fmtDrift((c - w) / 1e6), 'container time minus wall time at the cursor'));
    }
  }
  const nf = Array.isArray(ep.next_firing) ? ep.next_firing.filter((x) => x && typeof x === 'object') : [];
  let next = null;
  if (nf.length) {
    const sorted = nf.slice().sort((a, b) => (a.next_ns ?? Infinity) - (b.next_ns ?? Infinity));
    const first = sorted[0];
    const n = nowNs();
    const rel = S.live && n != null && isNum(first.next_ns) ? ` (in ${fmtDur((first.next_ns - n) / 1e9)})` : '';
    const title = 'from the agent’s crontab (the agent may change it):\n'
      + sorted.map((x) => `${fmtTime(x.next_iso, x.next_ns)}  ${x.wake != null ? `[wake ${str(x.wake)}]  ` : ''}${str(x.line)}`).join('\n');
    next = hItem('next cron', fmtTime(first.next_iso, first.next_ns) + rel + (first.wake != null ? ` · wake ${str(first.wake)}` : '')
      + (sorted.length > 1 ? ` +${sorted.length - 1}` : ''), title);
  } else {
    next = hItem('next cron', DASH, 'no schedule line in the agent’s crontab, or no crontab recorded');
  }
  const row2 = h('div', { class: 'h-row' }, times, spendItems(ep.spend), wakeSpendItem(ep.spend_by_wake), next,
    ageItem('status.json', ep.status_age_s, 'age of status.json (the runner refreshes it every 30 s)'),
    ageItem('last record', ep.last_record_age_s, 'age of the newest record row: ' + fmtTime(ep.last_record_iso, ep.last_record_ns)));
  hd.replaceChildren(...[row1, rowFork, row2].filter(Boolean));
  tickAges();
}

/* ---------------------------------------------------------------- sessions */

function sortSessions() {
  S.sessions.sort((a, b) => {
    const x = isNum(a.start_ns) ? a.start_ns : -Infinity, y = isNum(b.start_ns) ? b.start_ns : -Infinity;
    if (x !== y) return y - x;
    return String(b.id).localeCompare(String(a.id));
  });
}

function upsertSession(s) {
  if (!s || typeof s !== 'object' || s.id == null) return false;
  s.id = String(s.id);
  const isNew = !S.byId.has(s.id);
  const i = isNew ? -1 : S.sessions.indexOf(S.byId.get(s.id));
  if (i >= 0) S.sessions[i] = s; else S.sessions.push(s);
  S.byId.set(s.id, s);
  return isNew;
}

async function loadSessions() {
  const r = await getJSON('api/sessions');
  if (!r.ok) { $('sess-list').replaceChildren(errBox(r)); return; }
  const list = Array.isArray(r.data.sessions) ? r.data.sessions : [];
  const known = new Set(S.byId.keys());
  S.sessions = [];
  S.byId.clear();
  for (const s of list) upsertSession(s);
  sortSessions();
  renderSessions();
  if (S.sel != null && S.byId.has(S.sel)) renderTrajHead();
  // follow: a session that is new on a refetch (not only on a `session` event) is selected too
  const fresh = S.booted && S.live && S.follow ? S.sessions.find((s) => !known.has(s.id)) : null;
  if (fresh) { selectSession(fresh.id, true); scheduleTimeline(); }
  // per-session summaries fill in after the list; poll until they are ready
  const pending = S.sessions.some((s) => s.summary_ready === false);
  if (pending && S.sessPolls++ < 400) setTimeout(loadSessions, 1500);
  if (S.sessPending && !pending) scheduleTimeline(0);
  S.sessPending = pending;
}

const FLAG_TITLES = {
  wake_config_differs: 'informational: the session’s model or effort differs from what the run declares for its wake',
};

function flagCls(f) {
  return f === 'failed_commands' || f === 'failed_requests' ? 'b-bad' : f === 'refused_requests' || f === 'no_session_log' || f === 'unjoined_requests' ? 'b-warn' : null;
}

function sessionRow(s) {
  const ready = s.summary_ready !== false;
  const tk = s.tokens && typeof s.tokens === 'object' ? s.tokens : {};
  const row = h('div', { class: cls('srow', s.id === S.sel && 'sel', s.running && 'run') });
  row.addEventListener('click', () => selectSession(s.id, true));
  const startTitle = `session ${s.id}\nstart ${fmtTime(s.start_iso, s.start_ns)}\nend ${fmtTime(s.end_iso, s.end_ns)}`
    + `\nfiring ${str(s.firing)}` + (s.parent ? `\nparent ${s.parent}` : '') + (s.prompt != null ? `\nprompt: ${oneLine(s.prompt, 300)}` : '');
  const l1 = h('div', { class: 'sr-1' },
    h('span', { class: 'mono sr-time', title: startTitle }, fmtTime(s.start_iso, s.start_ns)),
    s.trigger != null ? badge(str(s.trigger)) : null,
    s.wake != null ? badge('wake ' + str(s.wake)) : null,
    s.running ? badge('running', 'b-run') : null);
  const dots = '…';
  const failed = isNum(s.failed_commands) && s.failed_commands > 0;
  const l2 = h('div', { class: 'sr-2 muted' },
    s.running ? null : h('span', { title: CLOCK_TITLE }, fmtDur(s.duration_s) + ' on clock'),
    h('span', { title: 'model calls, and the real time they took' }, ready ? plural(s.model_calls, 'call') + realTime(s) : dots + ' calls'),
    h('span', { title: `tokens: input ${fmtInt(tk.input)}, cached ${fmtInt(tk.cached)}, output ${fmtInt(tk.output)}, reasoning ${fmtInt(tk.reasoning)}` },
      ready ? `${fmtK(tk.input)} in / ${fmtK(tk.output)} out` : dots),
    h('span', { title: 'USD' }, ready ? fmtUsd(s.usd) : dots),
    h('span', { title: 'commands (failed)', class: failed ? 'red' : null },
      ready ? fmtInt(s.commands) : dots, ' cmd', failed ? ` (${fmtInt(s.failed_commands)} failed)` : ''),
    h('span', { title: 'file changes' }, ready ? plural(s.file_changes, 'file') : dots + ' files'));
  const l3 = s.last_message != null && s.last_message !== ''
    ? h('div', { class: 'sr-3 ell', title: typeof s.last_message === 'string' ? s.last_message.slice(0, 4000) : str(s.last_message) }, oneLine(s.last_message, 300))
    : null;
  const flags = Array.isArray(s.flags) && s.flags.length
    ? h('div', { class: 'sr-flags' }, s.flags.map((f) => badge(String(f).replace(/_/g, ' '), flagCls(f), Object.hasOwn(FLAG_TITLES, f) ? FLAG_TITLES[f] : null))) : null;
  row.append(l1, l2);
  if (l3) row.appendChild(l3);
  if (flags) row.appendChild(flags);
  return row;
}

function renderSessions() {
  const box = $('sess-list');
  const usd = S.sessions.reduce((a, s) => a + (isNum(s.usd) ? s.usd : 0), 0);
  const calls = S.sessions.reduce((a, s) => a + (isNum(s.model_calls) ? s.model_calls : 0), 0);
  $('sess-head').replaceChildren(h('b', null, 'Sessions'),
    muted(`${S.sessions.length} · ${fmtInt(calls)} calls · ${fmtUsd(usd)}`));
  if (!S.sessions.length) { box.replaceChildren(h('div', { class: 'pad muted' }, 'no sessions in this record yet')); return; }
  let selRow = null;
  const frag = document.createDocumentFragment();
  for (const s of S.sessions) {
    const row = sessionRow(s);
    if (s.id === S.sel) selRow = row;
    frag.appendChild(row);
  }
  box.replaceChildren(frag);
  if (selRow) selRow.scrollIntoView({ block: 'nearest' });
}

function selectSession(id, moveCursor) {
  if (id == null) return;
  id = String(id);
  const changed = id !== S.sel;
  S.sel = id;
  const s = S.byId.get(id);
  if (moveCursor && s && isNum(s.start_ns)) S.cursor = s.start_ns;
  writeHash();
  renderSessions();
  renderTrajHead();
  renderTimeline();
  renderHeader();
  if (changed) { resetItems(); loadItems(); }
  invalidate('files', 'network', 'processes');
}

/* ---------------------------------------------------------------- trajectory */

function resetItems() {
  S.tok.items++;
  S.it = { after: null, maxSeq: null, count: 0, busy: false, again: false, raw: false, rawNext: 0, done: false };
  S.running = [];
  $('traj-items').replaceChildren(h('div', { class: 'pad muted' }, 'loading…'));
  $('traj-running').replaceChildren();
  $('traj-body').scrollTop = 0;
}

function renderTrajHead() {
  const hd = $('traj-head');
  const s = S.byId.get(S.sel);
  if (!s) {
    hd.replaceChildren(muted(S.sessions.length ? 'select a session' : 'no session'));
    return;
  }
  const tk = s.tokens && typeof s.tokens === 'object' ? s.tokens : {};
  const rawBtn = h('button', { type: 'button', title: 'the store’s own records', click: toggleRaw },
    S.it && S.it.raw ? 'items' : 'raw records');
  hd.replaceChildren(
    h('div', { class: 'th-line' },
      h('span', { class: 'mono th-id' }, s.id),
      s.running ? badge('running', 'b-run') : null,
      s.trigger != null ? badge(str(s.trigger)) : null,
      s.wake != null ? badge('wake ' + str(s.wake)) : null,
      s.parent != null ? muted('parent ' + str(s.parent)) : null,
      h('span', { class: 'grow' }), rawBtn),
    h('div', { class: 'th-line muted' },
      h('span', null, fmtTime(s.start_iso, s.start_ns), ' → ', s.running ? 'running' : fmtClock(s.end_iso, s.end_ns)),
      h('span', { title: CLOCK_TITLE }, fmtDur(s.duration_s), ' on the run’s clock'),
      h('span', null, 'firing ', mono(str(s.firing))),
      h('span', null, [s.model, s.effort].filter((x) => x != null).map(String).join(' / ') || null),
      h('span', null, fmtInt(s.model_calls), ' calls', realTime(s), ' · ', fmtUsd(s.usd)),
      h('span', null, `in ${fmtInt(tk.input)} (cached ${fmtInt(tk.cached)}) · out ${fmtInt(tk.output)} (reasoning ${fmtInt(tk.reasoning)})`),
      h('span', { class: isNum(s.failed_commands) && s.failed_commands > 0 ? 'red' : null },
        fmtInt(s.commands), ' commands', isNum(s.failed_commands) && s.failed_commands > 0 ? `, ${s.failed_commands} failed` : ''),
      h('span', null, fmtInt(s.file_changes), ' file changes')));
}

function itemsUrl(id, what) { return `api/sessions/${encodeURIComponent(id)}/${what}`; }

async function loadItems() {
  const id = S.sel, it = S.it;
  if (id == null || !it || it.raw) return;
  if (it.busy) { it.again = true; return; }
  it.busy = true;
  const tok = S.tok.items;
  try {
    for (let guard = 0; guard < 500; guard++) {
      const r = await getJSON(itemsUrl(id, 'items'), { after: it.after });
      if (tok !== S.tok.items) return;
      if (!r.ok) {
        if (!it.count) $('traj-items').replaceChildren(errBox(r));
        else $('traj-items').appendChild(errBox(r));
        break;
      }
      const items = Array.isArray(r.data.items) ? r.data.items : [];
      if (Array.isArray(r.data.running)) S.running = r.data.running;
      if (items.length) appendItems(items);
      const next = r.data.next;
      if (!items.length || next == null || next === it.after) break;
      it.after = next;
    }
    if (!it.count && tok === S.tok.items) {
      const box = $('traj-items');
      if (!box.querySelector('.err')) box.replaceChildren(h('div', { class: 'pad muted' }, 'no items in this session'));
    }
    renderRunning();
  } finally {
    if (tok === S.tok.items) {
      it.busy = false;
      if (it.again) { it.again = false; loadItems(); }
    }
  }
}

function atBottom(el) { return el.scrollTop + el.clientHeight >= el.scrollHeight - 40; }

function appendItems(items) {
  const box = $('traj-items'), body = $('traj-body'), it = S.it;
  const bottom = atBottom(body);
  if (!it.count) box.replaceChildren();
  const frag = document.createDocumentFragment();
  for (const item of items) {
    if (!item || typeof item !== 'object') continue;
    if (isNum(item.seq) && isNum(it.maxSeq) && item.seq <= it.maxSeq) continue;
    if (isNum(item.seq)) it.maxSeq = item.seq;
    frag.appendChild(renderItem(item));
    it.count++;
  }
  box.appendChild(frag);
  if (S.live && S.follow && bottom) body.scrollTop = body.scrollHeight;
}

function renderRunning() {
  const box = $('traj-running'), body = $('traj-body');
  const bottom = atBottom(body);
  const list = Array.isArray(S.running) ? S.running : [];
  box.replaceChildren(...list.map((r) => {
    const o = r && typeof r === 'object' ? r : { kind: 'other', text: r };
    let label;
    if (o.argv != null) label = cmdString(o.argv);
    else if (o.kind === 'file_change' && Array.isArray(o.changes)) {
      label = 'file change ' + o.changes.map((c) => `${str(c && c.op)} ${str(c && c.path)}`).join(', ');
    } else label = o.name != null ? str(o.name) : o.text != null ? str(o.text) : str(o.kind);
    const out = typeof o.output === 'string' && o.output ? det([lab('output so far'), muted(plural(countLines(o.output), 'line'))], () => longText(o.output)) : null;
    return h('div', { class: 'running' },
      h('div', null, h('span', { class: 'spin' }), lab('running:'), h('span', { class: 'mono' }, oneLine(label, 600)),
        muted(' · first seen ' + fmtClock(o.t_iso, o.t))), out);
  }));
  if (S.live && S.follow && bottom && list.length) body.scrollTop = body.scrollHeight;
}

async function toggleRaw() {
  if (!S.it || S.sel == null) return;
  const raw = !S.it.raw;
  resetItems();
  S.it.raw = raw;
  renderTrajHead();
  if (raw) loadRaw(); else loadItems();
}

async function loadRaw() {
  const id = S.sel, it = S.it, tok = S.tok.items, box = $('traj-items');
  const from = isNum(it.rawNext) ? it.rawNext : 0;
  const r = await getJSON(itemsUrl(id, 'raw'), { from, limit: 200 });
  if (tok !== S.tok.items) return;
  if (!it.count) box.replaceChildren();
  const old = box.querySelector('.more');
  if (old) old.remove();
  if (!r.ok) { box.appendChild(errBox(r)); return; }
  const recs = Array.isArray(r.data.records) ? r.data.records : [];
  recs.forEach((rec, i) => {
    const text = typeof rec === 'string' ? rec : str(rec);
    box.appendChild(h('div', { class: 'raw-rec' },
      det([h('span', { class: 'faint mono' }, '#' + (from + i) + ' '), mono(oneLine(text, 180))], () => longText(jsonPretty(text)))));
    it.count++;
  });
  if (!it.count) box.appendChild(h('div', { class: 'pad muted' }, 'no raw records'));
  it.rawNext = r.data.next;
  if (r.data.next != null && recs.length) {
    box.appendChild(h('div', { class: 'more' }, h('button', { type: 'button', click: loadRaw }, 'more records')));
  }
}

/* items */

const kindOf = (it) => (typeof it.kind === 'string' && KINDS.has(it.kind) ? it.kind : 'other');

function renderItem(it) {
  const kind = typeof it.kind === 'string' ? it.kind : null;
  let body;
  try {
    body = (kind && KINDS.has(kind) ? RENDER[kind] : renderUnknown)(it);
  } catch (e) {
    body = renderUnknown(it);
  }
  const tTitle = `${fmtTime(it.t_iso, it.t)} · seq ${str(it.seq)} · ${str(kind)}`;
  return h('div', { class: cls('item', 'k-' + kindOf(it)) },
    h('span', { class: 'it-t mono', title: tTitle }, fmtClock(it.t_iso, it.t)),
    h('div', { class: 'it-b' }, body));
}

function renderUnknown(it) {
  return det([lab(it.kind != null ? str(it.kind) : 'item'), muted(' (unknown kind)')], () => longText(jsonPretty(it)));
}

function inputText(v) { return typeof v === 'string' ? v : v == null ? null : jsonPretty(v); }

function fileChanges(ch) {
  if (Array.isArray(ch)) return ch.filter((c) => c && typeof c === 'object');
  if (ch && typeof ch === 'object') {
    return Object.keys(ch).map((p) => {
      const v = ch[p] && typeof ch[p] === 'object' ? ch[p] : {};
      return { path: p, op: v.op ?? v.type ?? v.kind, text: v.text ?? v.content };
    });
  }
  return [];
}

const RENDER = {
  session: (it) => det([lab('session'), mono(str(it.id)),
    it.cli != null ? muted(' · ' + [it.cli, it.cli_version].filter((x) => x != null).map(String).join(' ')) : null,
    it.cwd != null ? muted(' · ' + cleanCwd(it.cwd)) : null],
  () => kv(it, ['id', 'parent', 'cli', 'cli_version', 'source', 'cwd'])),

  context: (it) => det([lab('context'), [it.model, it.effort].filter((x) => x != null).map(String).join(' / ') || DASH,
    it.approval_policy != null ? muted(' · approval ' + oneLine(it.approval_policy, 40)) : null,
    it.sandbox != null ? muted(' · sandbox ' + oneLine(it.sandbox, 60)) : null],
  () => kv(it, ['turn_id', 'model', 'effort', 'approval_policy', 'sandbox'])),

  instruction: (it) => det([lab('instruction'), mono(str(it.path)), muted(' · ' + plural(countLines(it.text), 'line'))],
    () => longText(it.text)),

  turn_start: (it) => h('div', { class: 'sep' }, 'turn start', it.turn_id != null ? h('span', { class: 'faint mono' }, ' ' + str(it.turn_id)) : null),

  turn_end: (it) => h('div', { class: 'sep ell', title: typeof it.last_message === 'string' ? it.last_message.slice(0, 4000) : null },
    'turn end', isNum(it.duration_ms) ? ' · ' + fmtMs(it.duration_ms) + ' on the run’s clock' : '',
    it.last_message != null && it.last_message !== '' ? ' · ' + oneLine(it.last_message, 300) : ''),

  prompt: (it) => h('div', null, lab('prompt'), longText(it.text, { prose: true })),

  message: (it) => h('div', null, h('div', null, lab('message'), it.phase != null ? h('span', { class: 'phase' }, str(it.phase)) : null),
    longText(it.text, { prose: true })),

  reasoning: (it) => {
    const sum = Array.isArray(it.summary)
      ? it.summary.map((x) => (typeof x === 'string' ? x : x && typeof x.text === 'string' ? x.text : str(x))).filter((x) => x !== '')
      : [];
    if (sum.length) return h('div', { class: 'reason' }, lab('reasoning'), sum.map((t) => longText(t, { prose: true })));
    return h('div', { class: 'muted small' }, it.encrypted ? 'reasoning (encrypted)' : 'reasoning (no summary)');
  },

  tool_call: (it) => det([lab('tool call'), h('b', null, str(it.name)), it.server != null ? muted(' @ ' + str(it.server)) : null,
    ' ', h('span', { class: 'mono muted small' }, oneLine(inputText(it.input) ?? '', 140))],
  () => [longText(inputText(it.input)), it.call_id != null ? h('div', { class: 'faint small mono' }, 'call ' + str(it.call_id)) : null]),

  tool_output: (it) => det([lab('tool output'), it.error ? badge('error', 'b-bad') : null, ' ',
    h('span', { class: 'mono muted small' }, oneLine(it.text ?? '', 140))],
  () => [it.error ? h('div', { class: 'red' }, 'error: ' + oneLine(it.error, 2000)) : null, longText(it.text),
    it.call_id != null ? h('div', { class: 'faint small mono' }, 'call ' + str(it.call_id)) : null]),

  command: (it) => {
    const ec = it.exit_code;
    const bad = (isNum(ec) && ec !== 0) || it.status === 'failed' || (it.error != null && it.error !== '');
    const meta = [it.cwd != null ? 'in ' + cleanCwd(it.cwd) : null, isNum(it.duration_ms) ? fmtMs(it.duration_ms) : null,
      it.status != null ? str(it.status) : null].filter(Boolean).join(' · ');
    const out = it.output;
    const n = typeof out === 'string' ? countLines(out) : 0;
    const outEl = out == null ? h('div', { class: 'muted small' }, 'output not recorded')
      : out === '' ? h('div', { class: 'muted small' }, 'no output')
        : det([lab('output'), muted(plural(n, 'line'))], () => longText(out), n <= 10);
    return h('div', { class: cls('cmd', bad && 'bad') },
      h('div', { class: 'cmd-h' }, lab('command'),
        isNum(ec) ? badge('exit ' + ec, ec === 0 ? 'b-ok' : 'b-bad') : badge('exit ' + DASH, bad ? 'b-bad' : null), ' ', muted(meta)),
      longText(cmdString(it.argv), { lines: 12, cls: 'cmd-line' }),
      it.error != null && it.error !== '' ? h('div', { class: 'red small' }, 'error: ' + oneLine(it.error, 2000)) : null,
      outEl);
  },

  file_change: (it) => {
    const list = fileChanges(it.changes);
    return h('div', { class: 'fc' },
      h('div', null, lab('file change'), it.status != null ? muted(str(it.status)) : null),
      list.length ? list.map((c) => {
        const op = c.op != null ? String(c.op) : DASH;
        const n = typeof c.text === 'string' ? countLines(c.text) : 0;
        return h('div', { class: 'fc-1' },
          h('div', null, badge(op, ['add', 'update', 'delete'].includes(op) ? 'op-' + op : null), ' ', mono(str(c.path))),
          c.text != null ? det([lab('text'), muted(plural(n, 'line'))], () => longText(c.text), n <= 30) : null);
      }) : h('div', { class: 'muted small' }, 'no changes listed'));
  },

  model_call: (it) => {
    const u = it.usage && typeof it.usage === 'object' ? it.usage : {};
    const parts = [`in ${fmtInt(u.input)}`, u.cached != null ? `cached ${fmtInt(u.cached)}` : null,
      u.cache_write != null ? `cache write ${fmtInt(u.cache_write)}` : null, `out ${fmtInt(u.output)}`,
      u.reasoning != null ? `reasoning ${fmtInt(u.reasoning)}` : null].filter(Boolean).join(' · ');
    const st = it.status;
    return h('div', { class: 'mc', title: 'response ' + str(it.response_id) },
      lab('model call'), mono(parts), ' · ', fmtUsd(it.usd), ' · ',
      st != null ? badge(String(st), isNum(st) && st >= 400 ? 'b-bad' : isNum(st) && st < 300 ? 'b-ok' : null) : 'status ' + DASH,
      ' · ', fmtMs(it.dur_wall_ms), ' real · ',
      isNum(it.ledger_seq) ? h('button', { type: 'button', class: 'link', click: () => openRequest(it.ledger_seq) }, 'ledger #' + it.ledger_seq) : null);
  },

  other: (it) => det([lab('other'), mono(str(it.type))], () => longText(jsonPretty(it.raw))),
};

/* ---------------------------------------------------------------- timeline */

async function loadTimeline() {
  const r = await getJSON('api/timeline');
  S.tlLast = Date.now();
  if (!r.ok) { S.tl = null; S.tlErr = r; renderTimeline(); return; }
  S.tl = r.data;
  S.tlErr = null;
  const full = fullRange();
  if (full) {
    const a = nsToIso(full[0]), b = nsToIso(full[1]);
    S.multiDay = !!(a && b && a.slice(0, 10) !== b.slice(0, 10));
  }
  renderTimeline();
}

function scheduleTimeline(delay = 1000) {
  if (S.tlTimer) return;
  S.tlTimer = setTimeout(() => { S.tlTimer = null; loadTimeline(); }, delay);
}

function tlList(k) { return S.tl && Array.isArray(S.tl[k]) ? S.tl[k].filter((x) => x && typeof x === 'object') : []; }

function fullRange() {
  if (!S.tl) return null;
  let a = isNum(S.tl.start_ns) ? S.tl.start_ns : null, b = isNum(S.tl.end_ns) ? S.tl.end_ns : null;
  if (a == null || b == null) {
    const ts = [];
    for (const f of tlList('firings')) ts.push(f.start_ns, f.end_ns);
    for (const s of tlList('sessions')) ts.push(s.start_ns, s.end_ns);
    for (const m of tlList('model_calls')) ts.push(m.t);
    for (const p of tlList('problems')) ts.push(p.t);
    for (const c of tlList('checkpoints')) ts.push(c.t_ns);
    const ok = ts.filter(isNum);
    if (!ok.length) return null;
    if (a == null) a = Math.min(...ok);
    if (b == null) b = Math.max(...ok);
  }
  const n = nowNs();
  if (S.live && n != null && n > b) b = n;
  if (!(b > a)) b = a + 3600e9;
  return [a, b];
}

const AXIS_STEPS = [1, 5, 10, 30, 60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800].map((s) => s * 1e9);

function axisTicks(from, to) {
  const span = to - from;
  let st = AXIS_STEPS[AXIS_STEPS.length - 1];
  for (const s of AXIS_STEPS) if (span / s <= 7) { st = s; break; }
  const out = [];
  for (let t = Math.ceil(from / st) * st; t <= to && out.length < 40; t += st) out.push(t);
  return { st, out };
}

function tickLabel(t, st) {
  const s = nsToIso(t);
  if (!s) return '';
  const m = ISO_RE.exec(s);
  if (!m) return s;
  if (st >= 86400e9) return `${m[2]}-${m[3]}`;
  const hm = st < 60e9 ? m[4] : m[4].slice(0, 5);
  return S.multiDay && m[4] === '00:00:00' ? `${m[2]}-${m[3]} ${hm}` : hm;
}

function renderTimeline() {
  const box = $('timeline');
  S.tlCursor = null;
  if (!S.tl) {
    box.replaceChildren(h('div', { class: 'tl-empty muted' }, S.tlErr ? errText(S.tlErr) : 'loading the timeline…'));
    return;
  }
  const full = fullRange();
  if (!full) { box.replaceChildren(h('div', { class: 'tl-empty muted' }, 'nothing on the timeline yet')); return; }
  if (S.view && !(S.view[1] > S.view[0])) S.view = null;
  const [from, to] = S.view || full;
  const span = to - from;
  const pct = (t) => ((t - from) / span) * 100;
  const pos = (el, t) => { el.style.left = pct(t).toFixed(3) + '%'; return el; };
  const inView = (t) => isNum(t) && t >= from && t <= to;

  const track = h('div', { class: 'tl-track' });
  const { st, out } = axisTicks(from, to);
  const axis = h('div', { class: 'tl-axis' });
  for (const t of out) {
    axis.appendChild(pos(h('span', { class: 'tl-tick' }, tickLabel(t, st)), t));
    track.appendChild(pos(h('div', { class: 'tl-grid' }), t));
  }
  track.appendChild(axis);

  const lanes = [0, 1, 2, 3].map((i) => h('div', { class: 'tl-lane tl-l' + i }));
  const n = nowNs();
  const bar = (a, b, c, title, onClick) => {
    if (!isNum(a)) return;
    if (!isNum(b)) b = n != null && n > a ? n : a;
    if (b < from || a > to) return;
    const l = Math.max(0, pct(a)), r = Math.min(100, pct(b));
    const el = h('div', { class: c, title });
    el.style.left = l.toFixed(3) + '%';
    el.style.width = Math.max(0, r - l).toFixed(3) + '%';
    if (onClick) el.addEventListener('click', (e) => { e.stopPropagation(); onClick(); });
    lanes[0].appendChild(el);
  };
  const withFiring = new Set();
  for (const f of tlList('firings')) {
    if (f.session != null) withFiring.add(String(f.session));
    const trig = TRIGGERS.has(f.trigger) ? 'trig-' + f.trigger : null;
    const sid = f.session != null ? String(f.session) : null;
    const title = `firing ${str(f.id)} · ${str(f.trigger)}` + (f.wake != null ? ` · wake ${str(f.wake)}` : '') + '\n'
      + `${fmtTime(null, f.start_ns)} → ${isNum(f.end_ns) ? fmtClock(null, f.end_ns) : 'open'}`
      + (isNum(f.start_ns) && isNum(f.end_ns) ? ` (${fmtDur((f.end_ns - f.start_ns) / 1e9)})` : '') + `\nsession ${str(f.session)}`;
    bar(f.start_ns, f.end_ns, cls('tl-bar', trig, sid && sid === S.sel && 'sel', !isNum(f.end_ns) && 'open'), title,
      sid && S.byId.has(sid) ? () => selectSession(sid, true) : () => setCursor(f.start_ns));
  }
  for (const s of tlList('sessions')) {
    const sid = s.id != null ? String(s.id) : null;
    if (!sid || withFiring.has(sid)) continue;
    bar(s.start_ns, s.end_ns, cls('tl-bar sess', sid === S.sel && 'sel'), `session ${sid} (no firing)`,
      S.byId.has(sid) ? () => selectSession(sid, true) : null);
  }
  for (const m of tlList('model_calls')) {
    if (!inView(m.t)) continue;
    // 426 is the gate's standard answer to a WebSocket upgrade on a model route: not a problem
    const bad = isNum(m.status) && m.status >= 400 && m.status !== 426;
    lanes[1].appendChild(pos(h('div', { class: cls('tl-mc', bad && 'bad', m.status === 426 && 'ws'),
      title: `model call ${fmtClock(null, m.t)} · ${fmtUsd(m.usd)} · status ${str(m.status)}\nsession ${str(m.session)}` }), m.t));
  }
  for (const p of tlList('problems')) {
    if (!inView(p.t)) continue;
    const k = PROBLEMS.has(p.kind) ? p.kind : 'other';
    const el = pos(h('div', { class: cls('tl-pb', 'k-' + k), title: `${str(p.kind)} · ${fmtClock(null, p.t)}\n${str(p.detail)}` + (isNum(p.seq) ? `\nledger #${p.seq}` : '') }), p.t);
    el.addEventListener('click', (e) => { e.stopPropagation(); setCursor(p.t); if (isNum(p.seq)) openRequest(p.seq); });
    lanes[2].appendChild(el);
  }
  for (const c of tlList('checkpoints')) {
    if (!inView(c.t_ns)) continue;
    lanes[3].appendChild(pos(h('div', { class: cls('tl-ck', c.ok === false && 'bad'),
      title: `checkpoint ${str(c.id)} · ${str(c.kind)} · ok ${str(c.ok)}\n${fmtTime(null, c.t_ns)}` }), c.t_ns));
  }
  for (const e of tlList('infra')) {
    if (!inView(e.t)) continue;
    lanes[3].appendChild(pos(h('div', { class: 'tl-inf', title: `infra ${str(e.ev)}\n${fmtTime(e.wall_iso)} wall` }), e.t));
  }
  for (const l of lanes) track.appendChild(l);
  if (S.live && n != null && inView(n)) track.appendChild(pos(h('div', { class: 'tl-now', title: 'container time now' }), n));
  S.tlCursor = h('div', { class: 'tl-cursor' });
  track.appendChild(S.tlCursor);
  S.tlRange = [from, to];
  placeCursor();

  track.addEventListener('click', (e) => {
    const r = track.getBoundingClientRect();
    if (r.width <= 0) return;
    const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    setCursor(Math.round(from + f * span));
  });
  track.addEventListener('wheel', (e) => {
    e.preventDefault();
    const r = track.getBoundingClientRect();
    const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    const k = e.deltaY > 0 ? 1.3 : 1 / 1.3;
    const centre = from + f * span;
    let a = centre - (centre - from) * k, b = centre + (to - centre) * k;
    if (b - a < 10e9) return;
    if (a < full[0]) { b += full[0] - a; a = full[0]; }
    if (b > full[1]) { a -= b - full[1]; b = full[1]; }
    S.view = a <= full[0] && b >= full[1] ? null : [Math.max(a, full[0]), Math.min(b, full[1])];
    renderTimeline();
  }, { passive: false });

  const ctl = h('span', { class: 'tl-ctl' });
  if (S.view) ctl.appendChild(h('button', { type: 'button', title: 'show the whole window', click: () => { S.view = null; renderTimeline(); } }, 'all'));
  const s = S.byId.get(S.sel);
  if (s && isNum(s.start_ns)) {
    ctl.appendChild(h('button', { type: 'button', title: 'zoom to the selected session (the mouse wheel zooms too)', click: () => {
      const a = s.start_ns, b = isNum(s.end_ns) ? s.end_ns : (nowNs() ?? a + 60e9);
      const pad = Math.max((b - a) * 0.15, 5e9);
      S.view = [Math.max(full[0], a - pad), Math.min(full[1], b + pad)];
      renderTimeline();
    } }, 'session'));
  }
  const labels = h('div', { class: 'tl-labels' }, ctl,
    ...['firings', 'model calls', 'problems', 'checkpoints'].map((t, i) => {
      const el = h('span', null, t);
      el.style.top = 22 + i * 14 + 'px';
      return el;
    }));
  box.replaceChildren(labels, track);
}

function placeCursor() {
  const el = S.tlCursor;
  if (!el || !S.tlRange) return;
  const [from, to] = S.tlRange;
  if (!isNum(S.cursor) || S.cursor < from || S.cursor > to) { el.hidden = true; return; }
  el.hidden = false;
  el.style.left = (((S.cursor - from) / (to - from)) * 100).toFixed(3) + '%';
  el.title = 'cursor ' + fmtTime(null, S.cursor);
}

function setCursor(t) {
  if (!isNum(t)) return;
  S.cursor = t;
  writeHash();
  placeCursor();
  renderHeader();
  const tabs = ['processes'];
  if (S.files.at === 'auto' && filesKey() !== S.files.key) tabs.push('files');
  if (S.net.scope === 'cursor') tabs.push('network');
  invalidate(...tabs);
}

/* ---------------------------------------------------------------- side tabs */

function invalidate(...tabs) {
  for (const t of tabs) S.dirty.add(t);
  if (S.dirty.has(S.tab)) renderTab();
}

function showTab(t) {
  if (!TABS.includes(t)) return;
  S.tab = t;
  for (const x of TABS) $('tab-' + x).hidden = x !== t;
  for (const b of document.querySelectorAll('#tabs .tab')) b.classList.toggle('on', b.dataset.tab === t);
  writeHash();
  if (S.dirty.has(t)) renderTab();
}

function renderTab() {
  const t = S.tab;
  S.dirty.delete(t);
  if (t === 'files') renderFiles();
  else if (t === 'network') renderNetwork();
  else if (t === 'processes') renderProcs();
  else renderRecord();
}

/* ---------------------------------------------------------------- files */

async function loadSnapshots() {
  const r = await getJSON('api/snapshots');
  S.snaps = r.ok && Array.isArray(r.data.snapshots) ? r.data.snapshots.filter((x) => x && typeof x === 'object') : [];
  S.snapsErr = r.ok ? null : r;
}

function commitOf(sn, root) {
  const r = sn && sn.roots && sn.roots[root];
  return r && typeof r.commit === 'string' && r.commit && r.present !== false ? r.commit : null;
}

/** the `at` of the files tab: {at: commit | 'live', snap} or null */
function resolveAt() {
  const f = S.files;
  if (f.at === 'live') return { at: 'live', snap: null };
  if (f.at !== 'auto') return { at: f.at, snap: S.snaps.find((sn) => commitOf(sn, f.root) === f.at) || null };
  const cands = S.snaps.filter((sn) => commitOf(sn, f.root));
  const c = S.cursor;
  if (S.live && (!cands.length || (isNum(c) && isNum(cands[cands.length - 1].t) && c > cands[cands.length - 1].t))) return { at: 'live', snap: null };
  if (!cands.length) return null;
  let best = cands[cands.length - 1];
  if (isNum(c)) {
    best = cands[0];
    for (const sn of cands) if (isNum(sn.t) && sn.t <= c) best = sn;
  }
  return { at: commitOf(best, f.root), snap: best };
}

function filesKey() {
  const a = resolveAt();
  return [S.files.root, a ? a.at : '-', S.sel].join('|');
}

/** the commit before `at` for the root that differs from it (for "diff vs previous") */
function prevCommit(root, at) {
  let idx = -1;
  S.snaps.forEach((sn, i) => { if (commitOf(sn, root) === at) idx = i; });
  for (let i = idx - 1; i >= 0; i--) {
    const c = commitOf(S.snaps[i], root);
    if (c && c !== at) return c;
  }
  return null;
}

function rootLabel(r) {
  const st = S.ep && S.ep.streams;
  const missing = st && typeof st === 'object' && st['journal:' + r] === false;
  return r + (missing ? ' (not recorded)' : '');
}

function snapLabel(sn) {
  return `${fmtTime(sn.t_iso, sn.t)} · ${str(sn.reason)}${sn.id != null ? ' ' + str(sn.id) : ''}`;
}

async function renderFiles() {
  const tok = ++S.tok.files;
  const panel = $('tab-files'), f = S.files;
  const rootSel = h('select', { change: (e) => { f.root = e.target.value; f.path = null; if (f.at !== 'live') f.at = 'auto'; renderFiles(); } },
    ROOTS.map((r) => h('option', { value: r, selected: r === f.root }, rootLabel(r))));
  const opts = [h('option', { value: 'auto', selected: f.at === 'auto' }, 'at the cursor')];
  if (S.live) opts.push(h('option', { value: 'live', selected: f.at === 'live' }, 'live (now)'));
  const seen = new Set();
  for (const sn of S.snaps.slice().reverse()) {
    const c = commitOf(sn, f.root);
    const changed = sn.roots && sn.roots[f.root] && sn.roots[f.root].changed;
    opts.push(h('option', { value: c || '', disabled: !c, selected: c && f.at === c && !seen.has(c) },
      snapLabel(sn) + (c ? ` · ${short(c)}` : ' · not recorded') + (c && changed === false ? ' (unchanged)' : '')));
    if (c) seen.add(c);
  }
  if (f.at !== 'auto' && f.at !== 'live' && !seen.has(f.at)) opts.push(h('option', { value: f.at, selected: true }, 'commit ' + short(f.at)));
  const atSel = h('select', { change: (e) => { f.at = e.target.value || 'auto'; renderFiles(); } }, opts);
  const filter = h('input', { type: 'search', placeholder: 'filter paths', value: f.filter });
  const treeBox = h('div', { class: 'tree' }, h('div', { class: 'pad muted' }, 'loading…'));
  const fileBox = h('div', { class: 'fileview' });
  f.box = fileBox;
  f.tree = treeBox;
  const resolved = resolveAt();
  f.key = filesKey();
  panel.replaceChildren(
    h('div', { class: 'toolbar' }, 'root', rootSel, 'at', atSel, filter),
    sessionChanges(),
    h('div', { class: 'sect' }, h('div', { class: 'sect-h' }, 'Tree ',
      muted(resolved ? (resolved.at === 'live' ? '(live)' : `(${short(resolved.at)}${resolved.snap ? ', ' + snapLabel(resolved.snap) : ''})`) : ''))),
    treeBox, fileBox);
  if (S.snapsErr && S.snapsErr.status !== 404) treeBox.before(errBox(S.snapsErr));
  if (!resolved) { treeBox.replaceChildren(h('div', { class: 'pad muted' }, `the ${f.root} root is not recorded in any snapshot of this episode`)); return; }
  const r = await getJSON('api/files', { root: f.root, at: resolved.at });
  if (tok !== S.tok.files) return;
  if (!r.ok) { treeBox.replaceChildren(errBox(r)); return; }
  const entries = (Array.isArray(r.data.entries) ? r.data.entries : []).filter((e) => e && typeof e.path === 'string');
  entries.sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0));
  const draw = () => drawTree(treeBox, entries, f.filter.toLowerCase(), r.data.truncated);
  filter.addEventListener('input', () => { f.filter = filter.value; draw(); });
  draw();
  if (f.path != null) openFile(f.path);
}

function drawTree(box, entries, q, truncated) {
  const frag = document.createDocumentFragment();
  let prev = [], shown = 0;
  const MAX = 5000;
  for (const e of entries) {
    if (q && !e.path.toLowerCase().includes(q)) continue;
    if (shown >= MAX) { shown++; continue; }
    const parts = e.path.split('/');
    const dirs = parts.slice(0, -1);
    let k = 0;
    while (k < dirs.length && k < prev.length && dirs[k] === prev[k]) k++;
    for (let d = k; d < dirs.length; d++) {
      const row = h('div', { class: 'trow dir' }, h('span', { class: 't-name' }, dirs[d] + '/'));
      row.style.paddingLeft = 10 + d * 14 + 'px';
      frag.appendChild(row);
    }
    prev = dirs;
    const name = parts[parts.length - 1];
    const row = h('div', { class: cls('trow file', e.path === S.files.path && 'sel'), title: `${e.path}\nmode ${str(e.mode)} · sha ${str(e.sha)}` },
      h('span', { class: 't-name' }, name, e.symlink != null ? muted(' → ' + str(e.symlink)) : null),
      e.large ? badge('large', 'b-warn', 'a large file: the journal keeps no content') : null,
      h('span', { class: 't-size' }, fmtBytes(e.size)));
    row.style.paddingLeft = 10 + dirs.length * 14 + 'px';
    row.addEventListener('click', () => {
      for (const x of box.querySelectorAll('.trow.sel')) x.classList.remove('sel');
      row.classList.add('sel');
      openFile(e.path);
    });
    frag.appendChild(row);
    shown++;
  }
  box.replaceChildren(frag);
  if (!shown) box.appendChild(h('div', { class: 'pad muted' }, q ? 'no path matches the filter' : 'no files'));
  if (shown > MAX) box.appendChild(h('div', { class: 'pad muted' }, `${fmtInt(shown - MAX)} more entries: narrow the filter`));
  if (truncated) box.appendChild(h('div', { class: 'note' }, 'the listing stopped at the server’s entry limit'));
}

async function openFile(path) {
  const f = S.files, box = f.box;
  if (!box) return;
  f.path = path;
  const tok = S.tok.files;
  const resolved = resolveAt();
  if (!resolved) return;
  box.replaceChildren(muted('loading ' + path + '…'));
  const r = await getJSON('api/file', { root: f.root, path, at: resolved.at });
  if (tok !== S.tok.files || f.path !== path) return;
  if (!r.ok) { box.replaceChildren(h('div', { class: 'fv-h' }, mono(path)), errBox(r)); return; }
  const d = r.data;
  const diffBox = h('div');
  const s = S.byId.get(S.sel);
  const pair = s && s.changed && s.changed[f.root];
  const from = pair && pair.to === resolved.at && pair.from ? pair.from : resolved.at !== 'live' ? prevCommit(f.root, resolved.at) : null;
  const diffBtn = from ? h('button', { type: 'button', class: 'link', click: async () => {
    diffBox.replaceChildren(muted('loading the diff…'));
    const dr = await getText('api/diff', { root: f.root, from, to: resolved.at, path });
    diffBox.replaceChildren(dr.ok ? h('div', null, h('div', { class: 'sub-h' }, `diff ${short(from)} → ${short(resolved.at)}`), diffView(dr.text)) : errBox(dr));
  } }, pair && pair.to === resolved.at ? 'diff in the selected session' : 'diff vs the previous snapshot') : null;
  let content;
  if (d.symlink != null) content = h('div', null, 'symlink → ', mono(str(d.symlink)), muted(' (never followed)'));
  else if (d.binary) content = h('div', { class: 'muted' }, `binary file, ${fmtBytes(d.size)}`);
  else if (d.text == null) content = h('div', { class: 'muted' }, 'no text recorded for this file' + (isNum(d.size) ? ` (${fmtBytes(d.size)})` : ''));
  else content = longText(d.text);
  box.replaceChildren(
    h('div', { class: 'fv-h' }, h('b', { class: 'mono' }, str(d.path ?? path)), muted(fmtBytes(d.size)), diffBtn),
    d.truncated ? h('div', { class: 'note' }, 'truncated: the server sends at most 1 MB of a file') : null,
    diffBox, content);
  const abs = ROOT_ABS[f.root];
  if (abs) {
    const lr = await getJSON('api/lines', { file: abs + path });
    if (tok !== S.tok.files || f.path !== path) return;
    const rows = lr.ok && Array.isArray(lr.data.rows) ? lr.data.rows.filter((x) => x && typeof x === 'object') : [];
    if (rows.length) box.appendChild(lineHistory(lr.data.file ?? abs + path, rows));
  }
}

function lineHistory(file, rows) {
  return h('div', { class: 'sect' }, h('div', { class: 'sect-h' }, 'Line history (graded file) ', muted(str(file))),
    table([
      { label: 'time', c: 'nw mono', get: (r) => fmtClock(r.t_iso, r.t) },
      { label: 'ev', c: 'nw', get: (r) => str(r.ev) },
      { label: 'n', c: 'num', get: (r) => (r.n != null ? str(r.n) : null) },
      { label: 'line', c: 'mono', get: (r) => h('span', null, r.line != null ? str(r.line) : '',
        r.after != null ? muted(` (gap after ${str(r.after)})`) : null,
        r.ev !== 'line' && r.ev != null ? muted(' ' + oneLine(Object.fromEntries(Object.entries(r).filter(([k]) => !['t', 't_iso', 'ev', 'file', 'n', 'line', 'after'].includes(k))), 300)) : null) },
    ], rows, (r) => (r.ev === 'rewrite' ? 'amber' : null)));
}

function diffFiles(text) {
  const out = [];
  let cur = null;
  for (const ln of (text || '').split('\n')) {
    if (ln.startsWith('diff --git ')) {
      if (cur != null) out.push(cur);
      const m = /^diff --git a\/(.*) b\/(.*)$/.exec(ln);
      cur = m ? m[2] : ln.slice(11);
    } else if (cur != null && ln.startsWith('+++ b/')) cur = ln.slice(6);
  }
  if (cur != null) out.push(cur);
  return [...new Set(out)];
}

function sessionChanges() {
  const s = S.byId.get(S.sel);
  if (!s) return null;
  const sec = h('div', { class: 'sect' }, h('div', { class: 'sect-h' }, 'Changed in the selected session'));
  const ch = s.changed && typeof s.changed === 'object' ? s.changed : {};
  const roots = Object.keys(ch);
  if (!roots.length) { sec.appendChild(h('div', { class: 'muted small' }, 'no snapshot pair for this session')); return sec; }
  const tok = S.tok.files;
  for (const root of roots) {
    const p = ch[root] && typeof ch[root] === 'object' ? ch[root] : {};
    const body = h('div', { class: 'muted small' }, 'loading the diff…');
    sec.appendChild(h('div', { class: 'chg' }, h('div', null, h('b', null, root), ' ', mono(`${short(p.from)} → ${short(p.to)}`, 'muted')), body));
    if (!p.from || !p.to) { body.textContent = 'no snapshot before this session’s firing'; continue; }
    if (p.from === p.to) { body.textContent = 'unchanged'; continue; }
    getText('api/diff', { root, from: p.from, to: p.to }).then((r) => {
      if (tok !== S.tok.files) return;
      if (!r.ok) { body.replaceWith(errBox(r)); return; }
      const files = diffFiles(r.text);
      const list = h('div', { class: 'chg-files' }, files.length ? files.map((fp) => h('button', { type: 'button', class: 'link mono', click: () => {
        S.files.root = root; S.files.at = p.to; S.files.path = fp; renderFiles();
      } }, fp)) : muted('no changes'));
      body.replaceWith(h('div', null, list, files.length ? det([lab('diff'), muted(plural(countLines(r.text), 'line'))], () => diffView(r.text)) : null));
    });
  }
  return sec;
}

/* ---------------------------------------------------------------- network */

function netScope() {
  const n = S.net, s = S.byId.get(S.sel);
  if (n.scope === 'session' && s) return s.firing != null ? { firing: s.firing } : { session: s.id };
  if (n.scope === 'cursor') {
    const c = cursorOrNow();
    if (isNum(c)) return { from: Math.round(c - NET_WINDOW_NS), to: Math.round(c + NET_WINDOW_NS) };
  }
  return {};
}

function netMatches(r) {
  const n = S.net, sc = netScope();
  if (n.leg && r.leg !== n.leg) return false;
  if (n.kind && r.kind !== n.kind) return false;
  if (sc.firing != null && r.firing !== sc.firing) return false;
  if (sc.session != null && r.session !== sc.session) return false;
  if (sc.from != null && !(isNum(r.t) && r.t >= sc.from && r.t <= sc.to)) return false;
  return true;
}

const reqFailed = (r) => (isNum(r.status) && r.status >= 500) || (r.outcome != null && r.outcome !== 'ok' && r.outcome !== 'ws_refused');

function reqRow(r) {
  const tr = h('tr', { class: cls('req', r.inflight && 'inflight', reqFailed(r) && 'bad', r.decision === 'refuse' && 'refused', r.seq === S.net.sel && 'sel') },
    h('td', { class: 'nw mono', title: `${fmtTime(r.t_iso, r.t)}\nledger #${str(r.seq)} (${str(r.ev)})\nfiring ${str(r.firing)}\nsession ${str(r.session)}` }, fmtClock(r.t_iso, r.t, true)),
    h('td', { class: 'nw' }, str(r.leg)),
    h('td', { class: 'nw' }, str(r.kind)),
    h('td', { class: 'c-host', title: str(r.host) }, str(r.host)),
    h('td', { class: 'nw' }, str(r.method)),
    h('td', { class: 'c-path mono', title: str(r.path) }, str(r.path)),
    h('td', { class: 'nw' }, str(r.env)),
    h('td', { class: 'nw', title: r.provenance != null ? 'provenance ' + str(r.provenance) : null }, str(r.decision)),
    h('td', { class: 'num' }, r.inflight ? 'in flight' : str(r.status)),
    h('td', { class: 'nw' }, str(r.outcome)),
    h('td', { class: 'num', title: 'in / out' }, `${fmtBytes(r.bytes_in)} / ${fmtBytes(r.bytes_out)}`),
    h('td', { class: 'num' }, fmtMs(r.dur_wall_ms)));
  tr._seq = r.seq;
  tr._row = r;
  tr.addEventListener('click', () => showRequest(r.seq));
  return tr;
}

function renderNetwork() {
  const n = S.net, panel = $('tab-network');
  const s = S.byId.get(S.sel);
  const scopeSel = h('select', { change: (e) => { n.scope = e.target.value; renderNetwork(); } },
    h('option', { value: 'session', selected: n.scope === 'session', disabled: !s }, s ? (s.firing != null ? 'this session’s firing' : 'this session') : 'session (none selected)'),
    h('option', { value: 'cursor', selected: n.scope === 'cursor' }, 'around the cursor (±15 min)'),
    h('option', { value: 'all', selected: n.scope === 'all' }, 'all'));
  const legSel = h('select', { change: (e) => { n.leg = e.target.value; renderNetwork(); } },
    ['', 'agent', 'world'].map((v) => h('option', { value: v, selected: n.leg === v }, v || 'all legs')));
  const kindSel = h('select', { change: (e) => { n.kind = e.target.value; renderNetwork(); } });
  n.kindSel = kindSel;
  kindOptions();
  n.count = muted('');
  const tbody = h('tbody');
  n.tbody = tbody;
  n.rows = [];
  n.before = null;
  n.more = h('div', { class: 'more' });
  const head = h('thead', null, h('tr', null, ['time', 'leg', 'kind', 'host', 'method', 'path', 'env', 'decision', 'status', 'outcome', 'bytes', 'dur']
    .map((x, i) => h('th', { class: i >= 8 && i !== 9 ? 'num' : null }, x))));
  n.detail = h('div', { class: 'net-detail', hidden: n.sel == null });
  panel.replaceChildren(
    h('div', { class: 'toolbar' }, scopeSel, legSel, kindSel, h('button', { type: 'button', click: () => renderNetwork() }, 'reload'), n.count),
    h('div', { class: 'net-table' }, h('table', { class: 'grid' }, head, tbody), n.more),
    n.detail);
  if (n.sel != null) showRequest(n.sel);
  loadRequests(true);
}

async function loadRequests(reset) {
  const n = S.net, tok = reset ? ++S.tok.network : S.tok.network;
  const p = Object.assign({ limit: 200, leg: n.leg, kind: n.kind, before: reset ? null : n.before }, netScope());
  n.more.replaceChildren(muted('loading…'));
  const r = await getJSON('api/requests', p);
  if (tok !== S.tok.network) return;
  if (!r.ok) { n.more.replaceChildren(errBox(r)); return; }
  const rows = (Array.isArray(r.data.rows) ? r.data.rows : []).filter((x) => x && typeof x === 'object');
  const frag = document.createDocumentFragment();
  let newKind = false;
  for (const row of rows) {
    if (typeof row.kind === 'string' && !n.kinds.has(row.kind)) { n.kinds.add(row.kind); newKind = true; }
    n.rows.push(row);
    frag.appendChild(reqRow(row));
  }
  n.tbody.appendChild(frag);
  n.before = r.data.next_before;
  n.count.textContent = `${fmtInt(n.rows.length)} rows` + (n.before != null ? ' (more older)' : '');
  n.more.replaceChildren();
  if (!n.rows.length) n.more.appendChild(muted('no requests in this scope'));
  if (n.before != null) n.more.appendChild(h('button', { type: 'button', click: () => loadRequests(false) }, 'older'));
  if (newKind) kindOptions();     // the kind filter offers what this record has
}

function kindOptions() {
  const n = S.net;
  if (!n.kindSel) return;
  n.kindSel.replaceChildren(h('option', { value: '', selected: !n.kind }, 'all kinds'),
    ...[...n.kinds].sort().map((v) => h('option', { value: v, selected: n.kind === v }, v)));
}

function scheduleSessions(delay = 800) {
  if (S.sessTimer) return;
  S.sessTimer = setTimeout(() => { S.sessTimer = null; loadSessions(); }, delay);
}

function onRequestEvent(row) {
  if (!row || typeof row !== 'object') return;
  // a request of a session the list does not have yet (e.g. a firing without a session log)
  if (row.session != null && !S.byId.has(String(row.session))) scheduleSessions();
  if (row.kind === 'llm' || reqFailed(row) || row.decision === 'refuse') {
    if (Date.now() - S.tlLast > 5000) scheduleTimeline(500); else scheduleTimeline(5000);
  }
  const n = S.net;
  if (!n.tbody || S.dirty.has('network') || !netMatches(row)) return;
  if (n.rows.some((x) => x.seq === row.seq)) return;
  if (!row.inflight) {
    // the finished row replaces its in-flight row (same rid, else same leg/host/method/path)
    const key = (x) => (x.rid != null ? 'rid:' + x.rid : [x.leg, x.host, x.method, x.path].join(' '));
    const k = key(row);
    for (const tr of [...n.tbody.children].reverse()) {
      if (tr._row && tr._row.inflight && key(tr._row) === k) { n.rows = n.rows.filter((x) => x !== tr._row); tr.remove(); break; }
    }
  }
  n.rows.unshift(row);
  n.tbody.insertBefore(reqRow(row), n.tbody.firstChild);
  if (n.count) n.count.textContent = `${fmtInt(n.rows.length)} rows` + (n.before != null ? ' (more older)' : '');
}

function openRequest(seq) {
  if (!isNum(seq)) return;
  S.net.sel = seq;
  const willRender = S.dirty.has('network');     // renderNetwork() shows S.net.sel itself
  showTab('network');
  if (!willRender) showRequest(seq);
}

async function showRequest(seq) {
  const n = S.net;
  if (!isNum(seq) || !n.detail) return;
  n.sel = seq;
  if (n.tbody) for (const tr of n.tbody.children) tr.classList.toggle('sel', tr._seq === seq);
  const box = n.detail;
  box.hidden = false;
  const close = h('button', { type: 'button', click: () => { n.sel = null; box.hidden = true; if (n.tbody) for (const tr of n.tbody.children) tr.classList.remove('sel'); } }, 'close');
  box.replaceChildren(h('div', { class: 'closebar' }, h('b', null, 'ledger #' + seq), close), muted('loading…'));
  // as text: JSON numbers lose digits past 2^53 (ns times), so the raw view shows the response text
  const r = await getText('api/requests/' + Math.trunc(seq));
  if (n.sel !== seq || box !== n.detail) return;
  let body = null;
  if (r.ok) { try { body = exactParse(r.text); } catch { body = null; } }
  const row = body && typeof body === 'object' ? (body.row ?? body) : null;
  box.replaceChildren(h('div', { class: 'closebar' }, h('b', null, 'ledger #' + seq), close),
    !r.ok ? errBox(r) : row ? requestDetail(row, r.text) : h('div', { class: 'err' }, 'not JSON'));
}

function requestDetail(row, rawText) {
  if (!row || typeof row !== 'object') return muted('no row');
  const scal = {}, nested = [], headers = [], bodies = [];
  for (const k of Object.keys(row)) {
    const v = row[k];
    if (/headers/.test(k) && Array.isArray(v)) headers.push([k, v]);
    else if (/^(req|resp)_sha256$/.test(k)) bodies.push([k, v]);
    else if (v !== null && typeof v === 'object') nested.push([k, v]);
    else scal[k] = v;
  }
  const t = row.v_realtime_iso ?? row.t_iso;
  const out = h('div', null,
    h('div', { class: 'reqd-h mono' }, [row.method, row.host, row.path].filter((x) => x != null).map(String).join(' ') || str(row.ev)),
    t != null ? h('div', { class: 'muted small' }, 'container time ', fmtTime(t)) : null);
  for (const [k, v] of bodies) out.appendChild(bodyBlock(k === 'req_sha256' ? 'request body' : 'response body', v));
  out.appendChild(kv(scal));
  for (const [k, v] of nested) out.append(h('div', { class: 'sub-h' }, k), Array.isArray(v) ? longText(jsonPretty(v), { lines: 40 }) : kv(v));
  for (const [k, v] of headers) {
    const t2 = h('table', { class: 'hdrs' });
    for (const p of v) {
      const name = Array.isArray(p) ? p[0] : p && typeof p === 'object' ? p.name : p;
      const val = Array.isArray(p) ? p[1] : p && typeof p === 'object' ? p.value : '';
      t2.appendChild(h('tr', null, h('td', null, str(name)), h('td', null, typeof val === 'string' ? val : str(val))));
    }
    out.append(h('div', { class: 'sub-h' }, `${k} (${v.length})`), t2);
  }
  out.appendChild(det([lab('the response as sent')], () => longText(rawText ?? jsonPretty(row))));
  return out;
}

function bodyBlock(label, sha) {
  const wrap = h('div', { class: 'body-b' });
  if (typeof sha !== 'string' || !HEX64.test(sha)) {
    wrap.appendChild(muted(`${label}: ${sha == null ? 'not stored' : 'not a body hash'}`));
    return wrap;
  }
  const box = h('div', { class: 'body-v' });
  const a = document.createElement('a');
  a.href = 'api/body/' + sha;       // our own API; sha is 64 hex characters
  a.target = '_blank';
  a.rel = 'noopener noreferrer';
  a.textContent = 'open raw';
  wrap.append(h('div', null, h('b', null, label), ' ', mono(short(sha), 'muted'), ' ',
    h('button', { type: 'button', class: 'link', click: () => loadBody(sha, false, box) }, 'show as text'), muted(' · '), a), box);
  return wrap;
}

async function loadBody(sha, full, box) {
  box.replaceChildren(muted('loading…'));
  const r = await getText('api/body/' + sha, full ? { full: 1 } : null);
  if (!r.ok) { box.replaceChildren(errBox(r)); return; }
  const text = r.text;
  const view = h('div', null, longText(text));
  let pretty = false;
  const canPretty = text.length < 4e6 && /^\s*[[{]/.test(text);
  const prettyBtn = canPretty ? h('button', { type: 'button', class: 'link', click: () => {
    pretty = !pretty;
    let t = text;
    if (pretty) { try { t = JSON.stringify(JSON.parse(text), null, 2); } catch { t = text; prettyBtn.textContent = 'not JSON'; } }
    view.replaceChildren(longText(t));
    if (prettyBtn.textContent !== 'not JSON') prettyBtn.textContent = pretty ? 'as sent' : 'pretty JSON';
  } }, 'pretty JSON') : null;
  const note = r.truncated ? h('div', { class: 'note' }, `truncated by the server (X-RGYM-Truncated: ${r.truncated}). `,
    !full ? h('button', { type: 'button', class: 'link', click: () => loadBody(sha, true, box) }, 'load up to 8 MB') : null) : null;
  box.replaceChildren(note, h('div', { class: 'small muted' }, `${fmtBytes(text.length)} of text `, prettyBtn), view);
}

/* ---------------------------------------------------------------- processes */

async function renderProcs() {
  const tok = ++S.tok.processes, panel = $('tab-processes');
  const at = cursorOrNow();
  if (!isNum(at)) { panel.replaceChildren(h('div', { class: 'pad muted' }, 'no time selected: click the timeline')); return; }
  panel.replaceChildren(h('div', { class: 'toolbar' }, 'processes at ', mono(fmtTime(null, at))), h('div', { class: 'pad muted' }, 'loading…'));
  const r = await getJSON('api/procs', { at: Math.round(at) });
  if (tok !== S.tok.processes) return;
  if (!r.ok) { panel.replaceChildren(h('div', { class: 'toolbar' }, 'processes at ', mono(fmtTime(null, at))), errBox(r)); return; }
  const d = r.data;
  const procs = (Array.isArray(d.procs) ? d.procs : []).filter((p) => p && typeof p === 'object');
  const firings = Array.isArray(d.firings_open) ? d.firings_open : [];
  const byPid = new Map(), kids = new Map();
  for (const p of procs) byPid.set(p.pid, p);
  for (const p of procs) {
    const parent = byPid.has(p.ppid) && p.ppid !== p.pid ? p.ppid : null;
    if (!kids.has(parent)) kids.set(parent, []);
    kids.get(parent).push(p);
  }
  for (const l of kids.values()) l.sort((a, b) => (a.pid ?? 0) - (b.pid ?? 0));
  const list = h('div');
  list.appendChild(h('div', { class: 'prow head' }, h('span', { class: 'p-pid' }, 'pid'), h('span', null, 'uid'), h('span', null, 'command')));
  const seen = new Set();
  const walk = (parent, depth) => {
    for (const p of kids.get(parent) || []) {
      if (seen.has(p)) continue;
      seen.add(p);
      const argv = Array.isArray(p.cmdline) ? p.cmdline.map((x) => (typeof x === 'string' ? x : str(x))).join(' ') : str(p.cmdline);
      const cmd = h('span', { class: 'p-cmd' }, h('span', { class: 'p-comm' }, str(p.comm)), h('span', { class: 'p-argv' }, argv));
      cmd.style.paddingLeft = depth * 16 + 'px';
      list.appendChild(h('div', { class: 'prow', title: `pid ${str(p.pid)} · ppid ${str(p.ppid)} · starttime ${str(p.starttime)}` },
        h('span', { class: 'p-pid' }, str(p.pid)), h('span', { class: 'p-uid' }, str(p.uid)), cmd));
      if (depth < 64) walk(p.pid, depth + 1);
    }
  };
  walk(null, 0);
  for (const p of procs) if (!seen.has(p)) { seen.add(p); list.appendChild(h('div', { class: 'prow' }, h('span', { class: 'p-pid' }, str(p.pid)), h('span', { class: 'p-uid' }, str(p.uid)), h('span', { class: 'p-cmd' }, str(p.comm)))); }
  panel.replaceChildren(
    h('div', { class: 'toolbar' }, 'processes at ', mono(fmtTime(d.t_iso, isNum(d.t) ? d.t : at)), muted(`${procs.length} processes`)),
    h('div', { class: 'sect' }, h('div', { class: 'sect-h' }, 'Firings open'),
      firings.length ? h('div', null, firings.map((f) => h('div', { class: 'mono' }, str(f)))) : muted('none')),
    procs.length ? list : h('div', { class: 'pad muted' }, 'no process sample at or before this time'));
}

/* ---------------------------------------------------------------- record */

function section(title, ...body) { return h('div', { class: 'sect' }, h('div', { class: 'sect-h' }, title), body); }

function listOf(xs, empty = 'none') {
  if (!Array.isArray(xs) || !xs.length) return muted(empty);
  return h('ul', { class: 'rec-list' }, xs.map((x) => h('li', null, typeof x === 'string' ? x : valueNode(x))));
}

function streamBadges(st) {
  if (!st || typeof st !== 'object') return muted(DASH);
  return h('div', { class: 'streams' }, Object.keys(st).map((k) => badge(k + (st[k] ? '' : ' (missing)'), st[k] ? 'b-ok' : 'b-warn')));
}

async function renderRecord() {
  const tok = ++S.tok.record, panel = $('tab-record');
  panel.replaceChildren(h('div', { class: 'pad muted' }, 'loading…'));
  const r = await getText('api/record');
  if (tok !== S.tok.record) return;
  if (!r.ok) { panel.replaceChildren(errBox(r)); return; }
  let d, dx;
  try { d = JSON.parse(r.text); dx = exactParse(r.text); } catch { panel.replaceChildren(h('div', { class: 'err' }, 'not JSON')); return; }
  if (!d || typeof d !== 'object') d = dx = {};
  const rows = (k) => (Array.isArray(d[k]) ? d[k].filter((x) => x && typeof x === 'object') : []);
  const others = (o, skip) => oneLine(Object.fromEntries(Object.entries(o).filter(([k]) => !skip.includes(k))), 300);
  const problems = Array.isArray(d.problems) ? d.problems : [];
  const unjoined = d.unjoined_requests;
  panel.replaceChildren(
    section('Problems (runner)', problems.length ? h('div', { class: 'red' }, listOf(problems)) : h('span', { class: 'green' }, 'none')),
    section('Detector', dx.detector && typeof dx.detector === 'object' ? kv(dx.detector) : muted(DASH)),
    section('Connection notices', dx.conn_notices && typeof dx.conn_notices === 'object' ? kv(dx.conn_notices) : muted(DASH)),
    section('Unjoined requests', h('span', { class: isNum(unjoined) && unjoined > 0 ? 'red' : null }, str(unjoined)),
      muted(' requests whose connection matched no firing')),
    section('Firings without a session log', listOf(d.firings_without_session_log)),
    section('Checkpoints', rows('checkpoints').length ? table([
      { label: 'id', c: 'nw mono', get: (x) => str(x.id) },
      { label: 'kind', c: 'nw', get: (x) => str(x.kind) },
      { label: 'time', c: 'nw', get: (x) => fmtTime(x.t_iso, x.t_ns) },
      { label: 'late', get: (x) => str(x.late) },
      { label: 'ok', get: (x) => h('span', { class: x.ok === false ? 'red' : x.ok ? 'green' : null }, str(x.ok)) },
      { label: 'errors', get: (x) => (Array.isArray(x.errors) && x.errors.length ? h('span', { class: 'red' }, x.errors.map(str).join('; ')) : null) },
      { label: 'ledger seq', c: 'num', get: (x) => str(x.ledger_seq) },
    ], rows('checkpoints')) : muted('none')),
    section('Infra events', rows('infra').length ? table([
      { label: 'wall', c: 'nw mono', get: (x) => fmtTime(x.wall_iso) },
      { label: 'container', c: 'nw mono', get: (x) => (isNum(x.t) ? fmtClock(null, x.t) : null) },
      { label: 'ev', c: 'nw', get: (x) => str(x.ev) },
      { label: 'detail', c: 'mono', get: (x) => others(x, ['wall_iso', 't', 'ev']) },
    ], rows('infra')) : muted('none')),
    section('The driver’s execs', rows('execs').length ? table([
      { label: 'n', c: 'num', get: (x) => str(x.n) },
      { label: 'command', c: 'mono', get: (x) => cmdString(x.cmd) },
      { label: 'user', c: 'nw', get: (x) => (x.user != null ? str(x.user) : null) },
      { label: 'exit', c: 'num', get: (x) => h('span', { class: isNum(x.exit_code) && x.exit_code !== 0 ? 'red' : null }, str(x.exit_code)) },
      { label: 'wall s', c: 'num', get: (x) => (isNum(x.wall_s) ? x.wall_s.toFixed(2) : null) },
    ], rows('execs')) : muted('none')),
    section('Collect errors', d.collect_errors == null ? muted('none') : valueNode(d.collect_errors)),
    section('Streams', streamBadges(d.streams)));
}

/* ---------------------------------------------------------------- live: Server-Sent Events */

function parseData(ev) {
  try { return JSON.parse(ev.data); } catch { return null; }
}

function setSse(state) {
  if (S.sseState === state) return;
  S.sseState = state;
  renderHeader();
}

function openEvents() {
  if (S.sse) S.sse.close();
  const es = new EventSource('api/events');
  S.sse = es;
  let opened = false;
  es.addEventListener('open', () => {
    setSse('live');
    if (opened || S.sseErr) refetchView();       // a reconnect: events carry no replay buffer
    opened = true;
    S.sseErr = false;
  });
  es.addEventListener('error', () => {
    S.sseErr = true;
    setSse('reconnecting');
    if (es.readyState === EventSource.CLOSED) setTimeout(() => { if (S.sse === es) openEvents(); }, 3000);
  });
  const on = (type, fn) => es.addEventListener(type, (ev) => { const d = parseData(ev); try { fn(d || {}); } catch (e) { console.error(type, e); } });
  on('session', (d) => {
    const isNew = upsertSession(d);
    if (d.id == null) return;
    sortSessions();
    renderSessions();
    if (String(d.id) === S.sel) renderTrajHead();
    if (isNew) {
      scheduleTimeline();
      if (S.follow) selectSession(d.id, true);
    }
  });
  on('items', (d) => { if (d.id != null && String(d.id) === S.sel) loadItems(); });
  on('running', (d) => {
    if (d.id == null || String(d.id) !== S.sel) return;
    S.running = Array.isArray(d.items) ? d.items : d.command != null ? [d.command] : [];
    renderRunning();
  });
  on('request', onRequestEvent);
  on('firing', () => { scheduleTimeline(); scheduleSessions(1500); });
  on('checkpoint', () => { scheduleTimeline(); if (S.tab === 'record') invalidate('record'); else S.dirty.add('record'); });
  on('snapshot', async () => {
    scheduleTimeline();
    await loadSnapshots();
    if (S.files.key !== filesKey()) invalidate('files');
  });
  on('status', () => { loadEpisode(); S.dirty.add('record'); });
  on('ended', () => location.reload());
  on('ping', () => { S.lastPing = Date.now(); });
}

async function refetchView() {
  await Promise.all([loadEpisode(), loadSessions(), loadTimeline(), loadSnapshots(), loadClock()]);
  if (S.sel != null && S.it && !S.it.raw) loadItems();
  for (const t of TABS) S.dirty.add(t);
  renderTab();
}

/* ---------------------------------------------------------------- boot */

async function loadClock() {
  const r = await getJSON('api/clock');
  S.clock = r.ok ? r.data : null;
}

function wire() {
  for (const b of document.querySelectorAll('#tabs .tab')) b.addEventListener('click', () => showTab(b.dataset.tab));
  $('wide').addEventListener('click', () => {
    S.wide = !S.wide;
    $('main').classList.toggle('wide', S.wide);
    $('wide').textContent = S.wide ? 'narrower' : 'wider';
    try { localStorage.setItem('rgym.viewer.wide', S.wide ? '1' : '0'); } catch { /* storage may be blocked */ }
  });
  try {
    if (localStorage.getItem('rgym.viewer.wide') === '1') { S.wide = true; $('main').classList.add('wide'); $('wide').textContent = 'narrower'; }
  } catch { /* storage may be blocked */ }
  window.addEventListener('hashchange', () => {
    const hs = readHash();
    if (hs.tab && TABS.includes(hs.tab) && hs.tab !== S.tab) showTab(hs.tab);
    if (hs.s != null && hs.s !== S.sel && S.byId.has(hs.s)) selectSession(hs.s, hs.t == null);
    if (hs.t != null && hs.t !== S.cursor) setCursor(hs.t);
  });
}

async function boot() {
  wire();
  renderTrajHead();
  if (!(await loadEpisode())) {
    $('sess-list').replaceChildren(h('div', { class: 'pad muted' }, 'the episode could not be read'));
    return;
  }
  S.live = S.ep.follow === true;
  S.follow = S.live;
  renderHeader();
  await Promise.all([loadSessions(), loadTimeline(), loadClock(), loadSnapshots()]);
  const hs = readHash();
  if (hs.t != null) S.cursor = hs.t;
  const tab = hs.tab && TABS.includes(hs.tab) ? hs.tab : 'files';
  S.tab = tab;
  for (const x of TABS) $('tab-' + x).hidden = x !== tab;
  for (const b of document.querySelectorAll('#tabs .tab')) b.classList.toggle('on', b.dataset.tab === tab);
  if (hs.s != null && S.byId.has(hs.s)) selectSession(hs.s, hs.t == null);
  else if (S.sessions.length) selectSession(S.sessions[0].id, hs.t == null);
  else { writeHash(); renderTab(); }
  renderHeader();
  S.booted = true;
  setInterval(tickAges, 1000);
  if (S.live) {
    openEvents();
    setInterval(() => { if (!document.hidden) loadEpisode(); }, 3000);
    setInterval(() => { if (!document.hidden && S.live) placeNow(); }, 5000);
  }
}

/** live: keep the "now" marker and the open firing bars moving without refetching */
function placeNow() {
  if (!S.tl || S.view) return;
  renderTimeline();
}

boot();
