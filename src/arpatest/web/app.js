// arpa web: the page.  Vanilla JavaScript, no libraries, no requests to
// anything but the server that served it (doc/web.md has the API).
'use strict';

const TOKEN = document.querySelector('meta[name="arpa-token"]').content;
const $ = (id) => document.getElementById(id);
const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (s) => String(s === undefined || s === null ? '' : s).replace(/[&<>"']/g, (c) => ESC[c]);

// --- errors of the page go to the server (arpa test --web looks at them)
let reported = 0;
function reportError(e) {
  if (reported++ > 20) return;
  try {
    fetch('/api/clienterror', {
      method: 'POST',
      headers: { 'X-Arpa-Token': TOKEN, 'Content-Type': 'application/json' },
      body: JSON.stringify(e),
    }).catch(() => {});
  } catch (x) { /* nothing more to do */ }
}
window.addEventListener('error', (ev) => reportError({
  kind: 'error', message: ev.message, source: ev.filename, line: ev.lineno, column: ev.colno,
  stack: ev.error && ev.error.stack,
}));
window.addEventListener('unhandledrejection', (ev) => reportError({
  kind: 'rejection', message: String((ev.reason && ev.reason.message) || ev.reason),
  stack: ev.reason && ev.reason.stack,
}));

async function api(method, path, body) {
  const opt = { method, headers: { 'X-Arpa-Token': TOKEN } };
  if (body !== undefined) {
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  let d = null;
  try { d = await r.json(); } catch (x) { d = null; }
  if (!r.ok) {
    const err = new Error((d && d.error) || (r.status + ' ' + r.statusText));
    err.status = r.status;
    if (d && d.conflicts) err.conflicts = d.conflicts;
    throw err;
  }
  return d;
}
const sleep = (ms) => new Promise((res) => setTimeout(res, ms));
// innerHTML only when it changed (the periodic refresh): tooltips stay up,
// and a focused button keeps the focus (found again by its data-act/-term)
function setHTML(el, html) {
  if (el._html === html) return;
  const a = document.activeElement;
  const key = a && el.contains(a) ? ['data-act', 'data-term', 'data-tact', 'data-job', 'data-ftp'].find((k) => a.hasAttribute(k)) : null;
  const val = key ? a.getAttribute(key) : null;
  el.innerHTML = html;
  el._html = html;
  if (key) {
    const b = [...el.querySelectorAll(`[${key}]`)].find((x) => x.getAttribute(key) === val);
    if (b) b.focus({ preventScroll: true });
  }
}

// --- state of the page
const S = {
  topo: null,          // GET /api/topology
  st: null,            // GET /api/state
  sel: null,           // selected node id
  tabs: [],            // open terminal ids, in order
  term: null,          // shown terminal id
  screen: null,        // its last screen
  imp: null,           // GET /api/imp/N of the IMP panel
  log: [], logSeq: 0,
  follow: true,
  jobOpen: null,       // job id whose output is shown in full
  jobFull: {},         // job id -> full json
  tab: 'hosts',
  lastOk: 0,
};
try {
  const saved = JSON.parse(localStorage.getItem('arpa-web') || '{}');
  if (saved.sel) S.sel = saved.sel;
} catch (x) { /* storage not available */ }
function save() {
  try { localStorage.setItem('arpa-web', JSON.stringify({ sel: S.sel })); } catch (x) { /* ignore */ }
}

// --- the map's view (zoom and pan) and the positions dragged by hand
// view: null = fit the whole network into the panel (follows resizes and
// refreshes); else {x, y, s}: the map point at the panel's top left corner
// and the scale (screen pixels per map unit).  ref: the panel size the
// automatic layout is computed for: the live one while the view fits and
// nothing was moved, else frozen, so that a zoomed or hand-placed map does
// not reflow under the reader's eyes.
const G = {
  view: null, ref: null, lastRef: [600, 300], content: { x0: 0, y0: 0, x1: 600, y1: 300 },
  html: '', key: null, pos: {}, geo: null, dragIds: null,
};
// S.layout: {ref: [w, h], n: {node id: [x, y]}} of the current profile
// (host: its box's top left corner; IMP: its centre), in localStorage
S.layout = { ref: null, n: {} };
function layoutKey() {
  const P = S.profiles;
  const prof = P ? (P.current || (P.arpa_network ? 'env:' + P.arpa_network : '')) : '';
  return 'arpa-web-layout:' + (S.topo ? S.topo.name : '') + ':' + prof;
}
function loadLayout() {
  const k = layoutKey();
  if (k === G.key) return;
  G.key = k;
  G.view = null;            // another profile: the whole of it in view
  G.ref = null;
  S.layout = { ref: null, n: {} };
  try {
    const l = JSON.parse(localStorage.getItem(k) || 'null');
    if (l && l.n && typeof l.n === 'object') S.layout = { ref: Array.isArray(l.ref) ? l.ref : null, n: l.n };
  } catch (x) { /* storage not available */ }
}
function saveLayout() {
  try {
    if (Object.keys(S.layout.n).length) localStorage.setItem(G.key || layoutKey(), JSON.stringify(S.layout));
    else localStorage.removeItem(G.key || layoutKey());
  } catch (x) { /* ignore */ }
}

// --- the description and the status, joined
function topoNode(id) {
  if (!S.topo) return null;
  return S.topo.imps.find((n) => n.id === id) || S.topo.hosts.find((n) => n.id === id) || null;
}
function statusOf(id) {
  const st = S.st && S.st.status;
  if (!st) return null;
  return st.imps.find((n) => n.id === id) || st.hosts.find((n) => n.id === id) || null;
}
function lineStatus(a, b) {
  const st = S.st && S.st.status;
  if (!st) return null;
  return st.lines.find((l) => (l.imps[0] === a && l.imps[1] === b) || (l.imps[0] === b && l.imps[1] === a)) || null;
}
function busyOf(id) { return S.st && S.st.busy ? S.st.busy[id] : null; }
function consoleOf(id) {
  return S.st ? S.st.terminals.find((t) => t.kind === 'console' && t.node === id) : null;
}

const WORDS = {
  up: 'UP', starting: 'BOOTING', halted: 'HALTED', down: 'DOWN', planned: 'PLANNED',
  offline: 'OFFLINE', unknown: 'UNKNOWN', stopping: 'HALTING', unreachable: 'UNREACHABLE',
  foreign: 'FOREIGN', seen: 'SEEN', silent: 'SILENT',
};
// on the map: our active nodes and the foreign ones (somebody else's segment)
const onMap = (n) => n.config === 'active' || n.config === 'foreign';
const lineOn = (l) => l.config === 'active' || l.config === 'foreign';
const multi = () => !!(S.topo && (S.topo.machines.length > 1 || S.topo.segments.length));
// where a node is: its machine, or [segment] for a foreign one
function whereOf(n) {
  if (!n) return '';
  if (n.segment) return '[' + n.segment + ']';
  // (only with several machines: with one, everything of ours is here)
  return S.topo && S.topo.machines.length > 1 && n.config === 'active' ? n.machine || '' : '';
}
// what a node is, as colour class and word
function view(id) {
  const t = topoNode(id);
  const s = statusOf(id);
  const b = busyOf(id);
  let state = s ? s.state : (t && t.config !== 'active' ? t.config : 'unknown');
  let word = s ? (WORDS[state] || state.toUpperCase()) : (t && t.config !== 'active' ? WORDS[t.config] : '…');
  let cls = state;
  if (b && (b.action === 'down' || b.action === 'down-all') && s && s.pid) {
    cls = 'stopping'; word = 'HALTING';
  } else if (b && (b.action === 'up' || b.action === 'up-all') && state === 'down') {
    cls = 'starting'; word = 'BOOTING';
  } else if (b && b.action === 'install') {
    cls = 'starting'; word = 'INSTALLING';
  }
  if (state === 'up' && s && s.kind === 'host' && s.net === 'off') { cls = 'warn'; word = 'UP, NET OFF'; }
  if (state === 'down' && s && s.installed === false && !(b && b.action === 'install')) word = 'NOT INSTALLED';
  if (!s && !(t && t.config !== 'active')) cls = 'unknown';
  if (t && t.config === 'foreign') {
    // only what our IMPs see of it
    cls = state === 'seen' ? 'seen' : state === 'silent' ? 'silent' : 'foreign';
    word = s ? (state === 'unknown' ? 'FOREIGN' : WORDS[state] || state.toUpperCase()) : 'FOREIGN';
  }
  return { state, cls, word, s, t, busy: b };
}

// --- short texts
function shortOs(h) {
  return (h.os || h.type || '').replace(/\s*\(.*$/, '');
}
function shortMachine(h) {
  return (h.hardware || '').replace(/\s*\(.*$/, '').split(',')[0];
}
function fit(s, n) {
  s = String(s || '');
  return s.length > n ? s.slice(0, Math.max(1, n - 1)) + '…' : s;
}
function ago(iso) {
  if (!iso) return '';
  const t = new Date(iso).getTime();
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 90) return s + ' s';
  if (s < 5400) return Math.round(s / 60) + ' min';
  return Math.floor(s / 3600) + ' h ' + Math.round((s % 3600) / 60) + ' min';
}

// =====================================================================
// The network graph: computed from the topology, drawn as SVG.
//
// Rule: the active IMPs stand on one line, in the order of a walk along
// their modem lines (from an IMP at an end of the net, depth first, the
// lines in the order of the description).  A line between IMPs that are
// not neighbours in that order (a ring closing, a branch) runs in a lane
// below.  Each IMP's hosts hang above it, the second half below.  Planned
// IMPs with their hosts, and hosts not on the net, stand in a band below.
const CW = { 14: 8.4, 11.5: 6.9, 11: 6.6, 10: 6.0, 13: 7.8 };   // char widths of the mono font
// the fill classes of states that style.css defines: anything else (a state
// word added later) is drawn as UNKNOWN is, never in SVG's default black
const FCLS = new Set(['up', 'starting', 'warn', 'halted', 'stopping', 'unknown', 'down', 'planned', 'offline',
  'inactive', 'accent', 'unreachable', 'seen', 'foreign', 'silent', 'unjoined']);
const fcls = (st) => 'f-' + (st === 'half' ? 'warn' : FCLS.has(st) ? st : 'unknown');
const miTitle = (imp, k, peer) => `<title>mi${k}: modem interface ${k} of IMP ${imp}${peer !== undefined ? ', its line to IMP ' + peer : ''}</title>`;

function impOrder(active, lines) {
  const adj = {};
  active.forEach((i) => { adj[i.number] = []; });
  lines.forEach((l) => {
    if (lineOn(l) && adj[l.imps[0]] && adj[l.imps[1]]) {
      adj[l.imps[0]].push(l.imps[1]);
      adj[l.imps[1]].push(l.imps[0]);
    }
  });
  const order = [];
  const seen = new Set();
  const all = active.map((i) => i.number);
  const dfs = (n) => {
    seen.add(n);
    order.push(n);
    adj[n].forEach((m) => { if (!seen.has(m)) dfs(m); });
  };
  while (order.length < all.length) {
    const rest = all.filter((n) => !seen.has(n));
    const end = rest.find((n) => adj[n].filter((m) => !seen.has(m)).length <= 1);
    dfs(end !== undefined ? end : rest[0]);
  }
  return order;
}

function routes() {
  // TELNET/FTP sessions of the page, alive: [{from, to, label}]
  if (!S.st || !S.topo) return [];
  return S.st.terminals.filter((t) => t.route && t.alive).map((t) => ({
    from: t.route[0], to: t.route[1],
    label: t.kind === 'telnet' ? 'TELNET, socket 23' : 'FTP, socket 3',
  }));
}

function impPath(a, b) {
  // IMP numbers from a to b along active lines (breadth first)
  if (a === b) return [a];
  const prev = { [a]: null };
  const q = [a];
  while (q.length) {
    const n = q.shift();
    for (const l of S.topo.lines) {
      if (!lineOn(l)) continue;
      let m = null;
      if (l.imps[0] === n) m = l.imps[1];
      else if (l.imps[1] === n) m = l.imps[0];
      if (m === null || m in prev) continue;
      prev[m] = n;
      if (m === b) {
        const p = [b];
        let x = b;
        while (prev[x] !== null) { x = prev[x]; p.unshift(x); }
        return p;
      }
      q.push(m);
    }
  }
  return null;
}

function drawGraph() {
  const svg = $('graph');
  const wrap = $('graph-wrap');
  if (!S.topo) return;
  // nothing running: invite "up all"
  const emp = $('graph-empty');
  const st = S.st && S.st.status;
  if (st) {
    const act = st.imps.concat(st.hosts).filter((n) => n.config === 'active');
    const running = act.filter((n) => n.pid);
    const busy = S.st.busy && Object.keys(S.st.busy).length;
    if (act.length && !running.length && !busy) {
      const ni = st.imps.filter((n) => n.config === 'active').length;
      const nh = act.length - ni;
      const notInst = act.filter((n) => n.installed === false).map((n) => n.name);
      emp.innerHTML = `<div><b>Everything is down.</b> UP ALL starts the ${ni} IMP${ni === 1 ? '' : 's'}, then the ${nh} host${nh === 1 ? '' : 's'}; a minute or two until they are on the net.`
        + (notInst.length ? ` <span class="muted">Not installed (skipped): ${esc(notInst.join(', '))}.</span>` : '')
        + '</div><button type="button" class="primary" id="empty-upall">UP ALL</button>';
      emp.hidden = false;
      $('empty-upall').onclick = upAll;
    } else {
      emp.hidden = true;
    }
  }
  const T = S.topo;
  // the panel's size, and the size the layout is made for (see G)
  G.lastRef = [Math.max(600, wrap.clientWidth), Math.max(200, wrap.clientHeight - (emp.hidden ? 0 : emp.offsetHeight + 8))];
  const moved = Object.keys(S.layout.n).length > 0;
  const ref = (moved && S.layout.ref) || G.ref || G.lastRef;
  const Wpanel = ref[0];
  const Hpanel = ref[1];
  const active = T.imps.filter(onMap);
  const order = impOrder(active, T.lines);
  const impBy = {};
  T.imps.forEach((i) => { impBy[i.number] = i; });
  const hostsOf = (n) => T.hosts.filter((h) => h.address.imp === n && h.config !== 'offline')
    .sort((a, b) => ((!onMap(a)) - (!onMap(b))) || (a.address.host - b.address.host));
  const cols = order.map((n) => {
    const hs = hostsOf(n);
    const k = Math.ceil(hs.length / 2);
    return { n, imp: impBy[n], above: hs.slice(0, k), below: hs.slice(k), slots: Math.max(k, hs.length - k, 1),
      transit: hs.length === 0 };
  });
  const seq = {};
  order.forEach((n, i) => { seq[n] = i; });

  // sizes.  The IMPs stand in the order of the walk, in one row or, when
  // that makes everything small, in two or three rows that snake (the second
  // runs right to left), so that neighbours in the walk stay neighbours.  The
  // number of rows is the one that leaves the text largest in this panel.
  // An IMP without hosts (a transit IMP) gets a narrow column.
  const GAPX = 14;   // between boxes of a column
  const COLGAP = 26; // between columns
  const TW = 156;    // a transit IMP's column (its label is centred under it)
  const BH = 74;
  const PBH = 44;    // a planned host: a smaller box
  const hb = (h) => (onMap(h) ? BH : PBH);
  const sideH = (r, side) => Math.max(0, ...r.map((c) => Math.max(0, ...c[side].map(hb))));
  const colW = (c, bw) => (c.transit ? TW : c.slots * bw + (c.slots - 1) * GAPX);
  const split = (k) => {
    const nom = cols.map((c) => colW(c, 200) + COLGAP);
    const total = nom.reduce((a, b) => a + b, 0);
    const rows = [];
    let cur = [];
    let acc = 0;
    cols.forEach((c, i) => {
      if (cur.length && rows.length < k - 1 && acc + nom[i] / 2 > total / k * (rows.length + 1)) { rows.push(cur); cur = []; }
      cur.push(c);
      acc += nom[i];
    });
    rows.push(cur);
    return rows;
  };
  const geometry = (k) => {
    const rows = split(k);
    const MX = rows.length > 1 ? 26 : 14;
    let bw = 260;
    rows.forEach((r) => {
      const slots = r.filter((c) => !c.transit).reduce((a, c) => a + c.slots, 0);
      const fixed = 2 * MX + (r.length - 1) * COLGAP + r.reduce((a, c) => a + (c.transit ? TW : (c.slots - 1) * GAPX), 0);
      if (slots) bw = Math.min(bw, Math.floor((Wpanel - fixed) / slots));
    });
    bw = Math.max(168, bw);
    let w = Wpanel;
    rows.forEach((r) => {
      const ww = 2 * MX + (r.length - 1) * COLGAP + r.reduce((a, c) => a + colW(c, bw), 0);
      w = Math.max(w, ww);
    });
    const anyBand = T.imps.some((i) => !onMap(i)) || T.hosts.some((h) => h.config === 'offline');
    const h = rows.reduce((a, r) => a + 10 + sideH(r, 'above') + 48 + (r.some((c) => c.below.length) ? 78 + sideH(r, 'below') : 50) + 28, 0)
      + (anyBand ? 50 : 0);
    return { rows, MX, BW: bw, W: w, scale: Math.min(1, Wpanel / w, Hpanel / h) };
  };
  let GM = geometry(1);
  for (let k = 2; k <= Math.min(3, cols.length); k++) {
    const g = geometry(k);
    if (g.scale > GM.scale * 1.06) GM = g;
  }
  const { rows, MX, BW, W } = GM;
  const rowOf = {};
  rows.forEach((r, ri) => r.forEach((c) => { rowOf[c.n] = ri; }));

  // modem lines: neighbours in the walk on one row run along its bus; from
  // the end of a row to the start of the next, around the side ("turn");
  // others in lanes below their row, or straight across rows
  const busEdges = [];
  const turnEdges = [];
  const crossEdges = [];
  const lanes = rows.map(() => []);
  T.lines.forEach((l) => {
    const [a, b] = l.imps;
    if (!(a in seq) || !(b in seq)) return;          // not between IMPs on the map
    const same = rowOf[a] === rowOf[b];
    if (Math.abs(seq[a] - seq[b]) === 1) (same ? busEdges : turnEdges).push(l);
    else if (same) lanes[rowOf[a]].push(l);
    else crossEdges.push(l);
  });

  // rows, top to bottom; columns left to right, or right to left on odd rows
  const ximp = {};
  const yimp = {};
  let y0 = 0;
  rows.forEach((r, ri) => {
    const g = { lanes: lanes[ri] };
    g.yTop = y0 + 10;
    g.aboveH = sideH(r, 'above');
    g.combA = g.yTop + g.aboveH + 22;
    g.yBus = g.combA + 26;
    g.combB = g.yBus + 56 + 13 * g.lanes.length;
    g.yB = g.combB + 22;
    const anyBelow = r.some((c) => c.below.length);
    g.bottom = anyBelow ? g.yB + sideH(r, 'below') : g.yBus + 50 + 13 * g.lanes.length;
    r.forEach((c) => { c.w = colW(c, BW); c.g = g; });
    const ww = r.reduce((a, c) => a + c.w, 0) + (r.length - 1) * COLGAP;
    let x = MX + Math.max(0, (W - 2 * MX - ww) / 2);
    (ri % 2 ? r.slice().reverse() : r).forEach((c) => {
      c.x = x;
      ximp[c.n] = Math.round(x + c.w / 2);
      yimp[c.n] = g.yBus;
      const place = (hs, y) => {
        const hw = hs.length * BW + (hs.length - 1) * GAPX;
        let hx = x + (c.w - hw) / 2;
        hs.forEach((h) => { h._x = hx; h._y = y; h._g = g; hx += BW + GAPX; });
      };
      place(c.above, g.yTop);
      place(c.below, g.yB);
      c.above.forEach((h) => { h._h = hb(h); h._y = g.yTop + g.aboveH - h._h; });
      c.below.forEach((h) => { h._h = hb(h); });
      x += c.w + COLGAP;
    });
    y0 = g.bottom + 28;
  });
  // (no IMP on the map at all: only the band below)
  const lastRow = rows.filter((r) => r.length).pop();
  let bottom = lastRow ? lastRow[0].g.bottom : 10;

  // positions dragged by hand (S.layout) replace the automatic ones; what
  // touches a moved node is drawn freely (straight lines, elbow wires)
  const L = S.layout.n;
  const movedImp = {};
  G.pos = {};
  G.hostsOn = {};
  cols.forEach((c) => {
    const o = L[c.imp.id];
    if (o) { ximp[c.n] = o[0]; yimp[c.n] = o[1]; movedImp[c.n] = true; }
    G.pos[c.imp.id] = [ximp[c.n], yimp[c.n]];
    G.hostsOn[c.imp.id] = [];
    c.above.concat(c.below).forEach((h) => {
      h._moved = false;
      const oh = L[h.id];
      if (oh) { h._x = oh[0]; h._y = oh[1]; h._moved = true; }
      G.pos[h.id] = [h._x, h._y];
      G.hostsOn[c.imp.id].push(h.id);
    });
  });
  const freeLine = (l) => !!(movedImp[l.imps[0]] || movedImp[l.imps[1]]);
  const ext = { x0: 0, y0: 0, x1: W, y1: bottom };
  cols.forEach((c) => {
    c.above.concat(c.below).filter((h) => h._moved).forEach((h) => {
      ext.x0 = Math.min(ext.x0, h._x - 4); ext.x1 = Math.max(ext.x1, h._x + BW + 4);
      ext.y0 = Math.min(ext.y0, h._y - 4); ext.y1 = Math.max(ext.y1, h._y + h._h + 16);
    });
    if (movedImp[c.n]) {
      ext.x0 = Math.min(ext.x0, ximp[c.n] - 90); ext.x1 = Math.max(ext.x1, ximp[c.n] + 150);
      ext.y0 = Math.min(ext.y0, yimp[c.n] - 20); ext.y1 = Math.max(ext.y1, yimp[c.n] + 62);
    }
  });
  if (moved) bottom = Math.max(bottom, ext.y1);
  G.geo = { BW, BH, PBH, GAPX, MX, W, Wpanel, Hpanel, cols, hb };

  const rts = routes();
  const routeHosts = new Set();
  const routeEdges = new Set();
  const routeLabels = {};
  rts.forEach((r) => {
    const a = T.hosts.find((h) => h.id === r.from);
    const b = T.hosts.find((h) => h.id === r.to);
    if (!a || !b) return;
    const p = impPath(a.address.imp, b.address.imp);
    if (!p) return;
    routeHosts.add(a.id); routeHosts.add(b.id);
    for (let i = 0; i + 1 < p.length; i++) {
      const k = [p[i], p[i + 1]].sort((u, v) => u - v).join('-');
      routeEdges.add(k);
      if (!routeLabels[k]) routeLabels[k] = r.label;
    }
    if (p.length === 1) routeLabels['host-' + b.id] = r.label;
  });
  const ekey = (l) => [l.imps[0], l.imps[1]].sort((u, v) => u - v).join('-');

  const out = [];
  const wires = [];
  const labels = [];

  // host wires
  const hostWire = (h, above) => {
    const v = view(h.id);
    const g = h._g;
    const cx = Math.round(h._x + BW / 2);
    const xi = ximp[h.address.imp];
    let cls = 'wire';
    if (h.config === 'foreign') cls += ' foreign';
    else if (h.config !== 'active') cls += ' planned';
    else if (v.s && v.s.imp_sees_ready) cls += ' ready';
    if (routeHosts.has(h.id)) cls += ' route';
    const yi = yimp[h.address.imp];
    let d;
    let ly;
    if (!h._moved && !movedImp[h.address.imp]) {
      d = above
        ? `M${cx} ${h._y + h._h} V${g.combA} H${xi} V${g.yBus - 9}`
        : `M${xi} ${g.yBus + 9} V${g.combB} H${cx} V${h._y}`;
      ly = above ? h._y + h._h + 12 : g.combB + 14;
    } else if (h._y + h._h <= yi - 14) {
      // placed by hand: an elbow from the box's edge to the IMP
      const ym = Math.round((h._y + h._h + yi - 9) / 2);
      d = `M${cx} ${h._y + h._h} V${ym} H${xi} V${yi - 9}`;
      ly = h._y + h._h + 12;
    } else if (h._y >= yi + 14) {
      const ym = Math.round((h._y + yi + 9) / 2);
      d = `M${xi} ${yi + 9} V${ym} H${cx} V${h._y}`;
      ly = h._y - 5;
    } else {
      const left = cx < xi;
      const sx = left ? h._x + BW : h._x;
      const yc = Math.round(h._y + h._h / 2);
      d = Math.abs(yc - yi) < 9 ? `M${sx} ${yi} H${xi + (left ? -9 : 9)}` : `M${sx} ${yc} H${xi} V${yc < yi ? yi - 9 : yi + 9}`;
      ly = h._y + h._h + 12;
    }
    wires.push(`<path class="${cls}" d="${d}"/>`);
    if (h.config === 'active' && v.s && v.s.pid) {
      const ready = v.s.imp_sees_ready;
      const txt = ready === true ? 'ready' : ready === false ? 'not ready' : '';
      if (txt) {
        labels.push(`<text class="small ${ready ? 'f-up' : 'f-warn'}" x="${cx + 5}" y="${ly}"><title>${esc(h.name)}'s ready line as IMP ${h.address.imp} sees it (host interface ${h.address.host})</title>${txt}</text>`);
      }
    }
  };
  cols.forEach((c) => {
    c.above.forEach((h) => hostWire(h, true));
    c.below.forEach((h) => hostWire(h, false));
  });

  // modem lines
  const lineWord = (l) => {
    const s = lineStatus(l.imps[0], l.imps[1]);
    const st = s ? s.state : (l.config === 'active' ? 'unknown' : l.config);
    let word = ({ up: 'UP', half: 'HALF', down: 'DOWN', planned: 'PLANNED', inactive: 'INACTIVE',
      unreachable: 'UNREACHABLE', unjoined: 'NOT JOINED', foreign: 'THEIRS' })[st] || '…';
    // a line through bridges (doc/design.md, Joining lines through NAT): what the bridges say
    const bs = s && s.bridges ? Object.values(s.bridges) : [];
    if (st === 'up' && s.path === 'relayed') word = 'UP, RELAYED';
    else if (st === 'up' && s.path === 'direct' && s.family) word = `UP, IPv${s.family}`;
    else if (st === 'down' && bs.length) {
      const bad = bs.find((b) => b.state !== 'direct' && b.state !== 'relayed') || bs[0];
      word = ({ punching: 'PUNCHING', 'waiting for peer': 'WAITING FOR PEER', dead: 'BRIDGE DEAD',
        'no common family': 'NO COMMON FAMILY', conflict: 'SIDE CONFLICT' })[bad.state] || word;
    }
    return { st: st === 'up' && s.path === 'relayed' ? 'half' : st, word };
  };
  const lineCls = (lw, rt) => (rt ? 'f-accent' : fcls(lw.st));
  const across = (l) => {
    const ia = impBy[l.imps[0]]; const ib = impBy[l.imps[1]];
    const via = l.via ? (l.via.rendezvous ? ', rendezvous' : l.via.listen ? ', listening' : ', connecting') : '';
    return l.border ? ' (to ' + (ia.segment || ib.segment) + via + ')'
      : (multi() && l.machines && l.machines[0] !== l.machines[1] ? ' (LAN' + via + ')' : via ? ' (' + via.slice(2) + ')' : '');
  };
  busEdges.filter((l) => !freeLine(l)).forEach((l) => {
    const [a, b] = l.imps;
    const yBus = yimp[a];
    const x1 = Math.min(ximp[a], ximp[b]);
    const x2 = Math.max(ximp[a], ximp[b]);
    const lw = lineWord(l);
    const rt = routeEdges.has(ekey(l));
    wires.push(`<path class="ln l-${lw.st}${rt ? ' route' : ''}" d="M${x1 + 9} ${yBus} H${x2 - 9}"/>`);
    const mid = (x1 + x2) / 2;
    const room = Math.floor((x2 - x1 - 30) / CW[11]);
    let text = 'modem line ' + lw.word + across(l);
    if (text.length > room) text = lw.word + across(l);
    if (rt) text = routeLabels[ekey(l)] + ' · ' + lw.word;
    if (text.length > room) text = rt ? fit(routeLabels[ekey(l)], room) : fit(lw.word, room);
    const tw = text.length * CW[11];
    labels.push(`<rect class="lbl-bg" x="${mid - tw / 2 - 4}" y="${yBus - 20}" width="${tw + 8}" height="14"/>`);
    labels.push(`<text class="stw ${lineCls(lw, rt)}" x="${mid}" y="${yBus - 9}" text-anchor="middle">${esc(text)}</text>`);
    const left = ximp[a] < ximp[b] ? a : b;
    const mL = l.mi[l.imps[0] === left ? 0 : 1];
    const mR = l.mi[l.imps[0] === left ? 1 : 0];
    const right = left === a ? b : a;
    if (mL !== null) labels.push(`<text class="small" x="${x1 + 17}" y="${yBus + 13}">${miTitle(left, mL, right)}mi${mL}</text>`);
    if (mR !== null) labels.push(`<text class="small" x="${x2 - 17}" y="${yBus + 13}" text-anchor="end">${miTitle(right, mR, left)}mi${mR}</text>`);
  });
  turnEdges.filter((l) => !freeLine(l)).forEach((l) => {
    // from the end of one row to the start of the next, around the side
    const [a, b] = rowOf[l.imps[0]] < rowOf[l.imps[1]] ? l.imps : [l.imps[1], l.imps[0]];
    const right = rowOf[a] % 2 === 0;
    const xs = right ? W - 9 : 9;
    const d = right ? 9 : -9;
    const lw = lineWord(l);
    const rt = routeEdges.has(ekey(l));
    wires.push(`<path class="ln l-${lw.st}${rt ? ' route' : ''}" d="M${ximp[a] + d} ${yimp[a]} H${xs} V${yimp[b]} H${ximp[b] + d}"/>`);
    const ym = (yimp[a] + yimp[b]) / 2;
    const text = (rt ? routeLabels[ekey(l)] + ' · ' : 'modem line ') + lw.word + across(l);
    const lx = right ? xs - 5 : xs + 5;
    labels.push(`<text class="stw ${lineCls(lw, rt)}" x="${lx}" y="${ym}" text-anchor="middle" transform="rotate(${right ? -90 : 90} ${lx} ${ym})">${esc(text)}</text>`);
    const ma = l.mi[l.imps[0] === a ? 0 : 1];
    const mb = l.mi[l.imps[0] === a ? 1 : 0];
    const anc = right ? 'end' : 'start';
    if (ma !== null) labels.push(`<text class="small" x="${right ? xs - 6 : xs + 6}" y="${yimp[a] + 13}" text-anchor="${anc}">${miTitle(a, ma, b)}mi${ma}</text>`);
    if (mb !== null) labels.push(`<text class="small" x="${right ? xs - 6 : xs + 6}" y="${yimp[b] - 5}" text-anchor="${anc}">${miTitle(b, mb, a)}mi${mb}</text>`);
  });
  crossEdges.filter((l) => !freeLine(l)).forEach((l) => {
    const [a, b] = l.imps;
    const lw = lineWord(l);
    const rt = routeEdges.has(ekey(l));
    wires.push(`<path class="ln l-${lw.st}${rt ? ' route' : ''}" d="M${ximp[a]} ${yimp[a] + 9} L${ximp[b]} ${yimp[b] - 9}"/>`);
  });
  rows.filter((r) => r.length).forEach((r) => {
    const g = r[0].g;
    g.lanes.forEach((l, i) => {
      if (freeLine(l)) return;
      const [a, b] = l.imps;
      const x1 = Math.min(ximp[a], ximp[b]) - 6;
      const x2 = Math.max(ximp[a], ximp[b]) - 6;
      const y = g.yBus + 58 + 13 * i;
      const lw = lineWord(l);
      const rt = routeEdges.has(ekey(l));
      wires.push(`<path class="ln l-${lw.st}${rt ? ' route' : ''}" d="M${x1} ${g.yBus + 9} V${y} H${x2} V${g.yBus + 9}"/>`);
      const text = `line ${a}–${b} ${lw.word}`;
      const tw = text.length * CW[10];
      const mid = (x1 + x2) / 2;
      labels.push(`<rect class="lbl-bg" x="${mid - tw / 2 - 3}" y="${y - 6}" width="${tw + 6}" height="12"/>`);
      labels.push(`<text class="small ${lineCls(lw, rt)}" x="${mid}" y="${y + 4}" text-anchor="middle">${esc(text)}</text>`);
    });
  });
  // lines with an end placed by hand: straight, the label along the line
  T.lines.filter((l) => l.imps[0] in seq && l.imps[1] in seq && freeLine(l)).forEach((l) => {
    const [a, b] = l.imps;
    const x1 = ximp[a]; const y1 = yimp[a]; const x2 = ximp[b]; const y2 = yimp[b];
    const len = Math.hypot(x2 - x1, y2 - y1) || 1;
    const ux = (x2 - x1) / len; const uy = (y2 - y1) / len;
    const lw = lineWord(l);
    const rt = routeEdges.has(ekey(l));
    const r = (v) => Math.round(v * 10) / 10;
    wires.push(`<path class="ln l-${lw.st}${rt ? ' route' : ''}" d="M${r(x1 + ux * 11)} ${r(y1 + uy * 11)} L${r(x2 - ux * 11)} ${r(y2 - uy * 11)}"/>`);
    const room = Math.floor((len - 60) / CW[11]);
    let text = (rt ? routeLabels[ekey(l)] + ' · ' : 'modem line ') + lw.word + across(l);
    if (text.length > room) text = lw.word + across(l);
    if (text.length > room) text = fit(lw.word, Math.max(3, room));
    let ang = Math.atan2(y2 - y1, x2 - x1) * 180 / Math.PI;
    if (ang > 90) ang -= 180;
    if (ang <= -90) ang += 180;
    const mx = r((x1 + x2) / 2); const my = r((y1 + y2) / 2);
    const tw = text.length * CW[11];
    labels.push(`<g transform="rotate(${r(ang)} ${mx} ${my})"><rect class="lbl-bg" x="${r(mx - tw / 2 - 4)}" y="${my - 8}" width="${r(tw + 8)}" height="14"/>`
      + `<text class="stw ${lineCls(lw, rt)}" x="${mx}" y="${my + 3}" text-anchor="middle">${esc(text)}</text></g>`);
    // the modem interfaces at the ends, beside the line
    [[a, b, x1, y1, 1, l.mi[0]], [b, a, x2, y2, -1, l.mi[1]]].forEach(([p, q, x, y, dir, k]) => {
      if (k === null) return;
      const px = r(x + dir * ux * 26 - uy * 10); const py = r(y + dir * uy * 26 + ux * 10 + 4);
      labels.push(`<text class="small" x="${px}" y="${py}" text-anchor="middle">${miTitle(p, k, q)}mi${k}</text>`);
    });
  });

  // host boxes
  const hostBox = (h, w, h4) => {
    const v = view(h.id);
    const sel = S.sel === h.id;
    const foreign = h.config === 'foreign';
    const planned = h.config !== 'active' && !foreign;
    let bcls = 'box';
    if (foreign) bcls += ' foreign';
    else if (planned) bcls += ' ' + h.config;
    else if (!v.s || !v.s.pid) bcls += ' down';
    if (v.busy && (v.busy.action === 'up' || v.busy.action === 'down')) bcls += ' busy';
    if (sel) bcls += ' sel';
    const nchar = Math.floor((w - 24) / CW[11.5]);
    const stw = v.word.length * CW[11];
    const nameMax = Math.floor((w - 30 - stw) / CW[14]);
    const tx = h._x + 12;
    const p = [`<g class="g-node drag${G.dragIds && G.dragIds.includes(h.id) ? ' dragging' : ''}" data-id="${esc(h.id)}" data-drag="1"><title>${esc(h.name)}: ${esc(v.word)}${v.s ? ' — ' + esc(v.s.evidence.join('; ')) : ''}</title>`];
    p.push(`<rect class="${bcls}" x="${h._x}" y="${h._y}" width="${w}" height="${h4}"/>`);
    p.push(`<text class="name${sel ? ' sel' : ''}${planned ? ' dim' : ''}" x="${tx}" y="${h._y + 21}">${esc(fit(h.name, nameMax))}</text>`);
    p.push(`<text class="stw ${fcls(v.cls)}" x="${h._x + w - 10}" y="${h._y + 20}" text-anchor="end">${esc(v.word)}</text>`);
    let addr = `host ${h.address.number} = ${h.address.octal} octal`;
    if (addr.length > nchar) addr = `host ${h.address.number} = ${h.address.octal}₈`;
    p.push(`<text class="det${planned ? ' dim' : ''}" x="${tx}" y="${h._y + 38}"><title>host number ${h.address.number} (decimal) = ${h.address.octal} octal: IMP ${h.address.imp}, host interface ${h.address.host} (64 × ${h.address.host} + ${h.address.imp})</title>${esc(addr)}</text>`);
    if (h4 > 50) {
      const wh = foreign ? `segment ${h.segment} · not ours` : whereOf(h) ? `on ${whereOf(h)} · ${shortMachine(h) || '—'}` : shortMachine(h) || '—';
      p.push(`<text class="det${planned ? ' dim' : ''}${foreign ? ' f-foreign' : ''}" x="${tx}" y="${h._y + 53}">${esc(fit(wh, nchar))}</text>`);
      p.push(`<text class="det${planned ? ' dim' : ''}" x="${tx}" y="${h._y + 68}">${esc(fit(shortOs(h), nchar))}</text>`);
    }
    if (v.s && v.s.net && v.state === 'up' && v.cls !== 'warn') {
      // the net as the system sees it, on the address line
      const nt = 'net ' + v.s.net;
      if (addr.length + nt.length + 2 <= nchar) {
        p.push(`<text class="stw ${v.s.net === 'on' ? 'f-up' : 'f-warn'}" x="${h._x + w - 10}" y="${h._y + 38}" text-anchor="end">${nt}</text>`);
      }
    }
    p.push('</g>');
    return p.join('');
  };

  // IMPs
  const impMark = (imp, cx, cy, labelRight, onBus, room) => {
    const v = view(imp.id);
    const sel = S.sel === imp.id;
    const p = [`<g class="g-node drag${G.dragIds && G.dragIds.includes(imp.id) ? ' dragging' : ''}" data-id="${esc(imp.id)}" data-drag="1"><title>${esc(imp.name)}${imp.site ? ' (' + esc(imp.site) + ')' : ''}: ${esc(v.word)}${v.s ? ' — ' + esc(v.s.evidence.join('; ')) : ''}</title>`];
    p.push(`<rect x="${cx - 16}" y="${cy - 16}" width="32" height="32" fill="transparent"/>`);
    if (sel) p.push(`<rect class="imp-sel" x="${cx - 13}" y="${cy - 13}" width="26" height="26"/>`);
    p.push(`<rect class="imp-sq s-${v.cls === 'warn' ? 'up' : v.cls}${imp.segment ? ' foreign' : ''}" x="${cx - 9}" y="${cy - 9}" width="18" height="18"/>`);
    const label = onBus || labelRight ? `IMP ${imp.number}` : `IMP ${imp.number}${imp.site ? ' (' + imp.site + ')' : ''}`;
    // the site, the state and where it runs go under the name
    let vword = (imp.site && (onBus || labelRight) ? imp.site + ' · ' : '') + v.word;
    // a label to the right must not run into the next IMP's: the site goes
    // first (it is in the tooltip and the host list), then the word is cut
    if (labelRight && room !== undefined && vword.length * CW[11] > room) {
      vword = v.word.length * CW[11] <= room ? v.word : fit(v.word, Math.max(4, Math.floor(room / CW[11])));
    }
    // where it runs: a third line (only with several machines, or [segment])
    const wh = whereOf(imp);
    if (labelRight && cx + 14 + Math.max(label.length * CW[13], vword.length * CW[11]) > svgW - 4) {
      // the last IMP on the right: its label to the left of it
      p.push(`<text class="name${sel ? ' sel' : ''}${imp.segment ? ' f-foreign' : ''}" x="${cx - 14}" y="${cy + 26}" font-size="13" text-anchor="end">${esc(label)}</text>`);
      p.push(`<text class="stw ${fcls(v.cls)}" x="${cx - 14}" y="${cy + 42}" text-anchor="end">${esc(vword)}</text>`);
      if (wh) p.push(`<text class="small" x="${cx - 14}" y="${cy + 55}" text-anchor="end">${esc(wh)}</text>`);
    } else if (labelRight) {
      p.push(`<text class="name${sel ? ' sel' : ''}${!onMap(imp) ? ' dim' : ''}${imp.segment ? ' f-foreign' : ''}" x="${cx + 14}" y="${cy + 26}" font-size="13">${esc(label)}</text>`);
      p.push(`<text class="stw ${fcls(v.cls)}" x="${cx + 14}" y="${cy + 42}">${esc(vword)}</text>`);
      if (wh) p.push(`<text class="small" x="${cx + 14}" y="${cy + 55}">${esc(wh)}</text>`);
    } else if (onBus) {
      // a transit IMP (no hosts): its label under it, as large as the others
      p.push(`<text class="name${sel ? ' sel' : ''}${imp.segment ? ' f-foreign' : ''}" x="${cx}" y="${cy + 26}" font-size="13" text-anchor="middle">${esc(label)}</text>`);
      p.push(`<text class="stw ${fcls(v.cls)}" x="${cx}" y="${cy + 42}" text-anchor="middle">${esc(vword)}</text>`);
      if (wh) p.push(`<text class="small" x="${cx}" y="${cy + 55}" text-anchor="middle">${esc(wh)}</text>`);
    } else {
      p.push(`<text class="det${sel ? ' f-accent' : ''}" x="${cx}" y="${cy + 26}" text-anchor="middle">${esc(label)}</text>`);
      p.push(`<text class="stw ${fcls(v.cls)}" x="${cx}" y="${cy + 40}" text-anchor="middle">${esc(v.word)}</text>`);
    }
    p.push('</g>');
    return p.join('');
  };

  const nodes = [];
  const svgW = W;
  cols.forEach((c) => {
    c.above.concat(c.below).forEach((h) => nodes.push(hostBox(h, BW, h._h)));
    // room for a label on the right: up to the next IMP on the same level (its label, if centred under it)
    let room;
    if (!c.transit) {
      const x = ximp[c.n];
      const nx = cols.filter((d) => d !== c && Math.abs(yimp[d.n] - yimp[c.n]) < 40 && ximp[d.n] > x)
        .sort((a, b) => ximp[a.n] - ximp[b.n])[0];
      if (nx) {
        const vw = view(nx.imp.id);
        const half = nx.transit ? Math.max(`IMP ${nx.n}`.length * CW[13], ((nx.imp.site ? nx.imp.site.length + 3 : 0) + vw.word.length) * CW[11]) / 2 : 12;
        room = ximp[nx.n] - half - (x + 14) - 8;
      }
    }
    nodes.push(impMark(c.imp, ximp[c.n], yimp[c.n], !c.transit, c.transit, room));
  });
  // a host whose route has both ends on one IMP: label near it
  Object.keys(routeLabels).filter((k) => k.startsWith('host-')).forEach((k) => {
    const h = T.hosts.find((x) => 'host-' + x.id === k);
    if (h && h._x !== undefined) {
      labels.push(`<text class="small f-accent" x="${h._x + BW / 2 + 6}" y="${h._g && h._y > h._g.yBus ? h._y - 6 : h._y + BH + 26}">${esc(routeLabels[k])}</text>`);
    }
  });

  // the band below: planned IMPs with their hosts, and hosts not on the net,
  // as one line of small marks (the host list has the details)
  const planned = T.imps.filter((i) => !onMap(i));
  const lost = T.hosts.filter((h) => h.config === 'offline' || !impBy[h.address.imp]
    || (!onMap(impBy[h.address.imp]) && !planned.includes(impBy[h.address.imp])));
  const band = [];
  if (planned.length || lost.length) {
    const items = [];
    planned.forEach((imp) => {
      items.push({ id: imp.id, text: `IMP ${imp.number}${imp.site ? ' (' + imp.site + ')' : ''} ${imp.config}`, cls: imp.config, imp: true });
      hostsOf(imp.number).forEach((h) => items.push({ id: h.id, text: `${h.name} ${h.address.octal} ${h.config}`, cls: h.config }));
    });
    lost.forEach((h) => items.push({ id: h.id, text: `${h.name} ${h.address.octal} ${h.config === 'offline' ? 'offline' : 'not on the net'}`, cls: h.config }));
    let by = bottom + 26;
    let bx = MX;
    const CH = 20;
    band.push(`<text class="small" x="${bx}" y="${by - 6}">not on the net</text>`);
    items.forEach((it) => {
      const w = it.text.length * CW[10] + 16;
      if (bx + w > W - MX) { bx = MX; by += CH + 8; }
      const sel = S.sel === it.id;
      band.push(`<g class="g-node" data-id="${esc(it.id)}"><title>${esc(it.text)}</title>`
        + `<rect class="box ${esc(it.cls)}${sel ? ' sel' : ''}" x="${bx}" y="${by}" width="${w}" height="${CH}"/>`
        + `<text class="small${sel ? ' f-accent' : ' dim'}" x="${bx + 8}" y="${by + 14}">${esc(it.text)}</text></g>`);
      bx += w + (it.imp ? 4 : 10);
    });
    bottom = by + CH;
  }

  const H = Math.max(bottom + 14, 100);
  G.content = { x0: Math.min(0, ext.x0), y0: Math.min(0, ext.y0), x1: Math.max(W, ext.x1), y1: H };
  // the markup only when it changed: hover tooltips and the drag stay put
  const html = wires.join('') + nodes.join('') + band.join('') + labels.join('');
  if (html !== G.html) {
    svg.innerHTML = html;
    G.html = html;
  }
  applyView();
  drawGraphTools();
}

// --- zoom and pan: the SVG's viewBox (the text stays sharp at any zoom)
function fitView() {
  const svg = $('graph');
  const pw = Math.max(1, svg.clientWidth);
  const ph = Math.max(1, svg.clientHeight);
  const c = G.content;
  const bw = Math.max(1, c.x1 - c.x0);
  const bh = Math.max(1, c.y1 - c.y0);
  const s = Math.min(1, pw / bw, ph / bh);
  return { x: c.x0 - (pw / s - bw) / 2, y: c.y0, s };
}
function curView() { return G.view || fitView(); }
function applyView() {
  const svg = $('graph');
  const v = curView();
  const pw = Math.max(1, svg.clientWidth);
  const ph = Math.max(1, svg.clientHeight);
  const r = (x) => Math.round(x * 100) / 100;
  svg.setAttribute('viewBox', `${r(v.x)} ${r(v.y)} ${r(pw / v.s)} ${r(ph / v.s)}`);
  svg.setAttribute('preserveAspectRatio', 'xMinYMin meet');
  const z = $('g-zoom');
  if (z) z.textContent = Math.round(v.s * 100) + '%';
}
function setView(v) {
  // leaving "fit": the layout keeps the size it has now (G.ref)
  if (!G.ref) G.ref = G.lastRef;
  G.view = v;
  applyView();
  drawGraphTools();
}
function zoomAt(px, py, f) {
  const v = curView();
  const s = Math.min(6, Math.max(0.12, v.s * f));
  const lx = v.x + px / v.s;
  const ly = v.y + py / v.s;
  setView({ x: lx - px / s, y: ly - py / s, s });
}
function zoomCentre(f) {
  const svg = $('graph');
  zoomAt(svg.clientWidth / 2, svg.clientHeight / 2, f);
}
function panBy(dx, dy) {
  const v = curView();
  setView({ x: v.x + dx / v.s, y: v.y + dy / v.s, s: v.s });
}
function fitGraph() {
  G.view = null;
  G.ref = null;
  drawGraph();
}
function drawGraphTools() {
  const n = Object.keys(S.layout.n).length;
  $('g-moved').hidden = !n;
  $('g-moved').textContent = `${n} placed by hand`;
  $('g-reset').disabled = !n;
  $('g-fit').disabled = !G.view && !(n && G.ref);
  const anyPos = !!(S.topo && S.topo.imps.some((i) => onMap(i) && Array.isArray(i.pos)));
  $('g-map').disabled = !anyPos;
  if (!anyPos) $('g-map').title = 'the description has no pos hints for the IMPs on the map';
}

// MAP: the IMPs where their pos hints say (Oscar's 60x20 map: x scaled to a
// wide canvas, y a little stretched), their hosts above
// and below them as in the automatic layout; then groups that overlap are
// pushed apart (sideways, unless that is much further than up or down) until
// none do, so that the geography stays recognisable.  Then dragged to taste.
function mapLayout() {
  const g = G.geo;
  if (!g || !S.topo) return;
  const withPos = g.cols.filter((c) => Array.isArray(c.imp.pos) && c.imp.pos.length === 2);
  if (!withPos.length) return;
  const xs = withPos.map((c) => +c.imp.pos[0]);
  const ys = withPos.map((c) => +c.imp.pos[1]);
  const [minx, maxx, miny, maxy] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  const span = Math.max(g.Wpanel, 260 * withPos.length);
  const k = maxx > minx ? span / (maxx - minx) : 1;
  const ky = k * 1.2;
  const groups = withPos.map((c) => {
    const w = c.transit ? 156 : c.slots * g.BW + (c.slots - 1) * g.GAPX;
    const up = c.above.length ? 48 + Math.max(...c.above.map(g.hb)) : 20;
    const down = c.below.length ? 78 + Math.max(...c.below.map(g.hb)) : 62;
    return { c, w, up, down, x: (c.imp.pos[0] - minx) * k, y: (c.imp.pos[1] - miny) * ky };
  });
  const GAP = 24;
  for (let it = 0; it < 400; it++) {
    let moved = false;
    for (let i = 0; i < groups.length; i++) {
      for (let j = i + 1; j < groups.length; j++) {
        const a = groups[i]; const b = groups[j];
        const ox = (a.w + b.w) / 2 + GAP - Math.abs(a.x - b.x);
        const top = Math.max(a.y - a.up, b.y - b.up); const bot = Math.min(a.y + a.down, b.y + b.down);
        const oy = bot - top + GAP;
        if (ox <= 0 || oy <= 0) continue;
        moved = true;
        if (ox < oy * 2) {             // sideways rather than up or down: the panel is wide
          const d = (ox / 2 + 1) * (a.x <= b.x ? 1 : -1);
          a.x -= d; b.x += d;
        } else {
          const d = (oy / 2 + 1) * (a.y <= b.y ? 1 : -1);
          a.y -= d; b.y += d;
        }
      }
    }
    if (!moved) break;
  }
  const x0 = Math.min(...groups.map((q) => q.x - q.w / 2)) - g.MX;
  const y0 = Math.min(...groups.map((q) => q.y - q.up)) - 10;
  const n = {};
  groups.forEach((q) => {
    const x = Math.round(q.x - x0);
    const y = Math.round(q.y - y0);
    n[q.c.imp.id] = [x, y];
    const put = (hs, above) => {
      const hw = hs.length * g.BW + (hs.length - 1) * g.GAPX;
      let hx = x - hw / 2;
      hs.forEach((h) => {
        n[h.id] = [Math.round(hx), above ? y - 48 - g.hb(h) : y + 78];
        hx += g.BW + g.GAPX;
      });
    };
    put(q.c.above, true);
    put(q.c.below, false);
  });
  S.layout = { ref: [g.Wpanel, g.Hpanel], n };
  saveLayout();
  fitGraph();
}

// pointer input on the map: drag the background to pan, drag a node to move
// it (an IMP takes its hosts along, unless SHIFT is held), click to select,
// wheel or pinch to zoom around the pointer, double-click the background to fit
const P = { ptrs: new Map(), mode: null, lastUp: 0 };
function setupGraph() {
  const svg = $('graph');
  const wrap = $('graph-wrap');
  const local = (e) => {
    const r = svg.getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  };
  let raf = 0;
  const redraw = () => {
    if (!raf) raf = requestAnimationFrame(() => { raf = 0; drawGraph(); });
  };
  svg.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    try { svg.setPointerCapture(e.pointerId); } catch (x) { /* ignore */ }
    P.ptrs.set(e.pointerId, local(e));
    if (document.activeElement !== wrap && !wrap.contains(document.activeElement)) wrap.focus({ preventScroll: true });
    if (P.ptrs.size === 2) {
      // two fingers: pinch (and pan with their middle)
      const [a, b] = [...P.ptrs.values()];
      P.mode = 'pinch';
      P.pinch = { d: Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, m: [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2], v: curView() };
      G.dragIds = null;
      return;
    }
    if (P.ptrs.size > 2) return;
    const g = e.target.closest && e.target.closest('[data-id]');
    P.mode = 'press';
    P.start = local(e);
    P.id = g ? g.dataset.id : null;
    P.canDrag = !!(g && g.dataset.drag);
    P.shift = e.shiftKey;
    P.v0 = curView();
    e.preventDefault();
  });
  svg.addEventListener('pointermove', (e) => {
    if (!P.ptrs.has(e.pointerId)) return;
    P.ptrs.set(e.pointerId, local(e));
    if (P.mode === 'pinch' && P.ptrs.size === 2) {
      const [a, b] = [...P.ptrs.values()];
      const d = Math.hypot(a[0] - b[0], a[1] - b[1]) || 1;
      const m = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
      const v = P.pinch.v;
      const s = Math.min(6, Math.max(0.12, v.s * d / P.pinch.d));
      const lx = v.x + P.pinch.m[0] / v.s;
      const ly = v.y + P.pinch.m[1] / v.s;
      setView({ x: lx - m[0] / s, y: ly - m[1] / s, s });
      return;
    }
    const [x, y] = local(e);
    const dx = x - P.start[0];
    const dy = y - P.start[1];
    if (P.mode === 'press' && Math.hypot(dx, dy) > 4) {
      if (P.canDrag && G.pos[P.id]) {
        P.mode = 'node';
        const ids = [P.id];
        if (!P.shift && G.hostsOn[P.id]) ids.push(...G.hostsOn[P.id]);
        P.from = ids.filter((i) => G.pos[i]).map((i) => [i, G.pos[i].slice()]);
        G.dragIds = ids;
        if (!S.layout.ref || !Object.keys(S.layout.n).length) {
          // the first node placed by hand: the layout keeps its present size
          S.layout.ref = [G.geo.Wpanel, G.geo.Hpanel];
        }
      } else {
        P.mode = 'pan';
        svg.classList.add('panning');
      }
    }
    if (P.mode === 'pan') {
      setView({ x: P.v0.x - dx / P.v0.s, y: P.v0.y - dy / P.v0.s, s: P.v0.s });
    } else if (P.mode === 'node') {
      const s = P.v0.s;
      P.from.forEach(([i, p]) => { S.layout.n[i] = [Math.round(p[0] + dx / s), Math.round(p[1] + dy / s)]; });
      redraw();
    }
  });
  const up = (e, cancel) => {
    if (!P.ptrs.has(e.pointerId)) return;
    P.ptrs.delete(e.pointerId);
    if (P.mode === 'pinch') {
      if (P.ptrs.size === 0) P.mode = null;
      else P.mode = 'done';            // the other finger lifts later
      return;
    }
    if (P.ptrs.size) return;
    if (P.mode === 'press' && !cancel && P.id) select(P.id);
    if (P.mode === 'node') {
      G.dragIds = null;
      saveLayout();
      drawGraph();
    }
    svg.classList.remove('panning');
    P.mode = null;
    P.lastUp = Date.now();
  };
  svg.addEventListener('pointerup', (e) => up(e, false));
  svg.addEventListener('pointercancel', (e) => up(e, true));
  // a click from a program (or the keyboard) still selects
  svg.addEventListener('click', (e) => {
    if (Date.now() - P.lastUp < 400) return;
    const g = e.target.closest('[data-id]');
    if (g) select(g.dataset.id);
  });
  svg.addEventListener('dblclick', (e) => {
    if (!e.target.closest('[data-id]')) fitGraph();
  });
  wrap.addEventListener('wheel', (e) => {
    e.preventDefault();
    const [x, y] = local(e);
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
    // a trackpad's pinch comes as a wheel with control held, in small steps
    const f = Math.exp(-e.deltaY * unit * (e.ctrlKey ? 0.01 : 0.0015));
    zoomAt(x, y, f);
  }, { passive: false });
  wrap.addEventListener('keydown', (e) => {
    if (e.target !== wrap || e.ctrlKey || e.altKey || e.metaKey) return;
    const step = e.shiftKey ? 200 : 60;
    const k = e.key;
    if (k === '+' || k === '=') zoomCentre(1.25);
    else if (k === '-' || k === '_') zoomCentre(0.8);
    else if (k === '0') fitGraph();
    else if (k === 'ArrowLeft') panBy(-step, 0);
    else if (k === 'ArrowRight') panBy(step, 0);
    else if (k === 'ArrowUp') panBy(0, -step);
    else if (k === 'ArrowDown') panBy(0, step);
    else return;
    e.preventDefault();
  });
  $('g-in').addEventListener('click', () => zoomCentre(1.25));
  $('g-out').addEventListener('click', () => zoomCentre(0.8));
  $('g-fit').addEventListener('click', fitGraph);
  $('g-reset').addEventListener('click', async () => {
    const n = Object.keys(S.layout.n).length;
    if (!(await confirmBox('Reset the layout?', `The ${n} position${n === 1 ? '' : 's'} placed by hand in this profile are forgotten: the automatic layout again.`, 'RESET LAYOUT'))) return;
    resetLayout();
  });
  $('g-map').addEventListener('click', async () => {
    if (Object.keys(S.layout.n).length
      && !(await confirmBox('Place by the map?', 'The IMPs go where their pos hints in the description say, their hosts around them; the positions placed by hand so far are replaced.', 'MAP'))) return;
    mapLayout();
  });
  new ResizeObserver(() => redraw()).observe(wrap);
}

function resetLayout() {
  S.layout = { ref: null, n: {} };
  saveLayout();
  fitGraph();
}

// =====================================================================
// Header, host table, selected node, jobs

function drawHeader() {
  const T = S.topo;
  const st = S.st && S.st.status;
  if (T) {
    let nm = `${T.name} · port offset ${T.portoffset}`;
    if (T.machines.length > 1) nm += ` · machines ${T.machines.map((m) => m.name + (m.control ? ' (control)' : '')).join(', ')}`;
    if (T.segments.length) nm += ` · foreign ${T.segments.map((g) => g.name).join(', ')}`;
    $('netname').textContent = nm;
    $('netname').title = nm;
  }
  if (!st) return;
  const all = st.imps.concat(st.hosts);
  const c = {};
  all.forEach((n) => { const v = view(n.id); c[v.cls] = (c[v.cls] || 0) + 1; });
  const parts = [];
  [['up', 'up'], ['warn', 'net off'], ['starting', 'booting'], ['stopping', 'halting'], ['halted', 'halted'],
    ['down', 'down'], ['unreachable', 'unreachable'], ['unknown', 'unknown'], ['planned', 'planned'],
    ['offline', 'offline'], ['seen', 'foreign seen'], ['silent', 'foreign silent'], ['foreign', 'foreign']].forEach(([k, w]) => {
    if (c[k]) parts.push(`<b class="st-${k}">${c[k]} ${w}</b>`);
  });
  const ms = S.st.machines || {};
  Object.keys(ms).filter((m) => !ms[m].reachable).forEach((m) => {
    parts.push(`<b class="st-unreachable" title="${esc(ms[m].error || '')}">machine ${esc(m)} unreachable</b>`);
  });
  setHTML($('summary'), parts.join(' · '));
  $('summary').title = $('summary').textContent;
  const busy = S.st.busy || {};
  const anyBusy = Object.keys(busy).length > 0;
  const act = all.filter((n) => n.config === 'active');
  $('btn-upall').disabled = anyBusy || act.every((n) => n.pid || n.state === 'unreachable');
  $('btn-downall').disabled = anyBusy || !act.some((n) => n.pid);
  $('btn-test').disabled = anyBusy || !act.some((n) => n.pid);
}

function drawTable() {
  const T = S.topo;
  if (!T) return;
  const rows = [];
  const hosts = T.hosts.slice().sort((a, b) => {
    const r = (h) => (h.config === 'active' ? 0 : h.config === 'foreign' ? 1 : h.config === 'planned' ? 2 : 3);
    return r(a) - r(b);
  });
  hosts.forEach((h) => {
    const v = view(h.id);
    const cls = [h.config !== 'active' ? h.config : '', S.sel === h.id ? 'sel' : ''].join(' ');
    const ih = h.config === 'offline' ? '—' : `${h.address.imp}/${h.address.host}`;
    rows.push(`<tr class="${cls}" data-id="${esc(h.id)}" title="${esc(h.os || '')}"><td>${esc(h.name)}${h.local && !h.segment ? ' *' : ''}${whereOf(h) ? ` <span class="where">${esc(whereOf(h))}</span>` : ''}</td><td>${h.address.number}</td><td>${h.address.octal}</td><td>${ih}</td><td>${esc(shortOs(h) || '—')}</td><td><span class="state st-${v.cls}">${esc(v.word)}</span></td></tr>`);
  });
  T.imps.forEach((i) => {
    const v = view(i.id);
    const cls = ['improw', i.config !== 'active' ? i.config : '', S.sel === i.id ? 'sel' : ''].join(' ');
    rows.push(`<tr class="${cls}" data-id="${esc(i.id)}"><td>IMP ${i.number}${whereOf(i) ? ` <span class="where">${esc(whereOf(i))}</span>` : ''}</td><td></td><td></td><td>${esc(i.site || '')}</td><td>H316 IMP</td><td><span class="state st-${v.cls}">${esc(v.word)}</span></td></tr>`);
  });
  setHTML($('host-table').tBodies[0], rows.join(''));
}

function button(label, act, opts) {
  opts = opts || {};
  return `<button type="button" data-act="${act}" class="${opts.cls || ''}"${opts.disabled ? ' disabled' : ''} title="${esc(opts.title || '')}">${label}</button>`;
}

function jobFor(id) {
  if (!S.st) return null;
  return S.st.jobs.find((j) => j.nodes.includes(id) && (j.state === 'running' || (j.nodes.length === 1 && Date.now() - new Date(j.ended).getTime() < 15 * 60000)));
}

function drawSelected() {
  const body = $('sel-body');
  const id = S.sel;
  const t = topoNode(id);
  if (!t) {
    $('sel-title').textContent = 'Selected node';
    setHTML(body, '<p class="muted">Click a node in the network or a row of the host table.</p>');
    return;
  }
  const v = view(id);
  const s = v.s;
  const isImp = !t.address;
  $('sel-title').textContent = isImp ? 'Selected IMP' : 'Selected host';
  const running = !!(s && s.pid);
  const busy = !!v.busy;
  const con = consoleOf(id);
  const facts = [];
  const foreign = t.config === 'foreign';
  if (foreign) {
    const sg = S.topo.segments.find((g) => g.name === t.segment);
    facts.push(['segment', `<span class="f-foreign">${esc(t.segment)}</span> — somebody else's: seen only, no admin here`
      + (sg ? ` · ${esc(sg.file)}${sg.exported ? ', exported ' + esc(sg.exported) : ''}${sg.contact ? ', ' + esc(sg.contact) : ''}` : '')]);
  } else if (multi()) {
    const m = S.topo.machines.find((x) => x.name === t.machine);
    facts.push(['on', esc(t.machine) + (m && m.control ? ' (the control machine)' : m ? ` (ssh ${esc(m.ssh)}, ${esc(m.address || '')})` : '')]);
  }
  if (isImp) {
    facts.push(['site', esc(t.site || '—') + (t.local && !foreign ? ' (local overlay)' : '')]);
    const ls = S.topo.lines.filter((l) => l.imps.includes(t.number)).map((l) => {
      const me = l.imps[0] === t.number ? 0 : 1;
      const peer = l.imps[1 - me];
      const lst = lineStatus(l.imps[0], l.imps[1]);
      const w = lst ? lst.state : l.config;
      return `${l.mi[me] !== null ? 'mi' + l.mi[me] : 'line'} → IMP ${peer} <span class="st-${w === 'half' ? 'warn' : w}">${esc(w)}</span>`;
    });
    facts.push(['lines', ls.join(' · ') || '—']);
    // the line bridges of this IMP: state, addresses, counters
    S.topo.lines.filter((l) => l.via && l.imps.includes(t.number)).forEach((l) => {
      const me = l.imps[0] === t.number ? 0 : 1;
      const lst = lineStatus(l.imps[0], l.imps[1]);
      const b = lst && lst.bridges ? lst.bridges[String(t.number)] : null;
      const v = l.via;
      const list = (x) => esc([].concat(x).join(', '));
      const how = v.rendezvous ? `rendezvous ${list(v.rendezvous)}${v.relay ? ' (relay ' + (v.relay === 'force' ? 'forced' : 'allowed') + ')' : ''}`
        : v.listen ? `listening on UDP ${esc(v.listen)}` : `connecting to ${list(v.connect)}`;
      let x = `${how}, link ${esc(v.id)} · `;
      if (!b) x += '<span class="st-down">no bridge running</span>';
      else {
        const w = b.state === 'direct' ? 'up' : b.state === 'relayed' ? 'warn' : 'down';
        const c = b.counters || {};
        x += `<span class="st-${w}">${esc((b.state || '?').toUpperCase())}</span> ${esc(b.detail || '')}`
          + ((b.public || b.public6) ? ` · we are ${esc([b.public6, b.public].filter(Boolean).join(', '))} to the server` : '')
          + (b.peer ? ` · peer ${esc(b.peer)}` : '')
          + ` · out ${(c.peer_tx || 0) + (c.relay_tx || 0)}, in ${(c.peer_rx || 0) + (c.relay_rx || 0)}`
          + ((c.relay_tx || c.relay_rx) ? ` (relayed ${c.relay_tx || 0}/${c.relay_rx || 0})` : '')
          + ((c.bad_mac || c.stranger || c.replay) ? ` · ignored: ${c.bad_mac || 0} bad MAC, ${c.stranger || 0} strangers, ${c.replay || 0} replays` : '');
      }
      facts.push([`bridge ${l.mi[me] !== null ? 'mi' + l.mi[me] : ''}`, x]);
    });
    const hs = S.topo.hosts.filter((h) => h.address.imp === t.number && h.config !== 'offline')
      .map((h) => `h${h.address.host} ${esc(h.name)}${h.config !== 'active' ? ' (' + h.config + ')' : ''}`);
    facts.push(['hosts', hs.join(' · ') || '—']);
    facts.push(['machine', 'Honeywell H316, IMP program of Sep 1973 (Open SIMH h316)']);
    if (!foreign) facts.push(['console', `window ${esc(t.id)} · simulator break ^E`]);
  } else {
    facts.push(['address', `${t.address.number} = ${t.address.octal} octal, IMP ${t.address.imp} host ${t.address.host}`]);
    if (t.nicknames && t.nicknames.length) facts.push(['names', esc(t.nicknames.join(', '))]);
    facts.push(['hardware', esc(t.hardware || '—')]);
    facts.push(['system', esc(t.os || '—')]);
    const ports = [];
    if (t.tty) ports.push(`terminal lines on TCP ${t.tty}`);
    if (t.simh) ports.push(`console: tmux window ${esc(t.id)}`);
    else if (t.cage) ports.push(`window ${esc(t.id)}`);
    if (!foreign) facts.push(['cage', esc(t.cage || 'none') + (t.local ? ' (local overlay)' : '') + (ports.length ? ' · ' + ports.join(' · ') : '')]);
    if (s && running) {
      const netw = s.net ? `<span class="${s.net === 'on' ? 'st-up' : 'st-warn'}">${s.net}</span>` : '—';
      const rd = s.imp_sees_ready === true ? `IMP ${t.address.imp} sees it ready` : s.imp_sees_ready === false ? `<span class="st-warn">IMP ${t.address.imp} sees it not ready</span>` : '';
      facts.push(['net', netw + (rd ? ' · ' + rd : '')]);
    }
    if (t.note) facts.push(['note', esc(t.note)]);
  }
  if (s && s.pid) facts.push(['running', `since ${esc((s.since || '').slice(11))} (${ago(s.since)}) · pid ${s.pid}`]);

  const ev = s ? s.evidence : [`configured ${t.config}`];
  const j = jobFor(id);
  let jl = '';
  if (j) {
    const last = j.lines.length ? j.lines[j.lines.length - 1].text : '';
    if (j.state === 'running') jl = `<span class="st-starting">${esc(j.title)}… ${Math.round(j.seconds)} s</span> <span class="muted">${esc(last)}</span>`;
    else jl = `<span class="${j.state === 'done' ? 'st-up' : 'st-failed'}">${esc(j.title)}: ${j.state === 'done' ? 'done' : 'FAILED'} after ${Math.round(j.seconds)} s</span> <span class="muted">${esc(last)}</span>`;
  }

  const lx = S.topo.linux ? statusOf(S.topo.linux) : null;
  const lxUp = !!(lx && lx.state === 'up');
  const canBoot = t.config === 'active' && !running && !busy && !(s && s.installed === false) && v.state !== 'unknown'
    && v.state !== 'unreachable';
  const bootWhy = t.config !== 'active' ? `${t.config}: make it active in an overlay`
    : running ? 'running' : busy ? 'busy' : s && s.installed === false ? `not installed: arpa install ${t.id}`
      : v.state === 'unknown' ? 'its cage could not be judged (see the evidence)'
        : v.state === 'unreachable' ? `machine ${t.machine} does not answer` : 'arpa up ' + t.id;
  const btns = [];
  if (foreign) {
    const why = `${t.name} belongs to segment ${t.segment}: no admin here`;
    if (!isImp) {
      const ok = t.telnet && lxUp;
      const w2 = !t.telnet ? 'not a server' : !lxUp ? 'the Linux NCP host is not up' : '';
      btns.push(button('TELNET', 'telnet', { disabled: !ok, title: w2 || `arpa telnet ${t.id}: from ${S.topo.linux} over the ARPANET` }));
      btns.push(button('FTP', 'ftp', { disabled: !ok, title: w2 || `arpa ftp ${t.id}: from ${S.topo.linux} over the ARPANET` }));
    }
    setHTML(body, `<div class="sel-head"><strong>${esc(isImp ? `IMP ${t.number}${t.site ? ' (' + t.site + ')' : ''}` : t.name)}</strong><span class="state st-${v.cls}">${esc(v.word)}</span></div>`
      + `<dl class="facts">${facts.map(([k, x]) => `<dt>${k}</dt><dd>${x}</dd>`).join('')}</dl>`
      + `<div class="evidence" title="what can be seen of it from here">${ev.map((e) => `<div>${esc(e)}</div>`).join('')}</div>`
      + `<div class="actions"><span class="lock" title="${esc(why)}">NOT OURS: no boot, halt or console</span>${btns.join('')}</div>`);
    return;
  }
  if (s && s.installed === false && t.config === 'active' && !running) {
    // a real node that is not installed yet: potentially available
    btns.push(button('INSTALL', 'install', { disabled: busy, cls: 'primary', title: busy ? 'busy' : `arpa install ${t.id}: make its disks (may take minutes)` }));
  } else btns.push(button('BOOT', 'up', { disabled: !canBoot, title: bootWhy }));
  btns.push(button('HALT', 'down', { disabled: !running || busy, title: running ? 'arpa down ' + t.id + ': halt it properly' : 'not running', cls: 'danger' }));
  btns.push(button('CONSOLE', 'console', { disabled: !con, cls: con ? 'primary' : '', title: con ? 'the simulator console in the terminal panel' : 'no console window: not running' }));
  if (!isImp) {
    const okT = running && t.tty;
    btns.push(button('TERMINAL LINE', 'tty', { disabled: !okT, title: t.tty ? `telnet 127.0.0.1 ${t.tty}` : 'this host has no terminal lines' }));
    const tgtUp = v.state === 'up';
    const why = !t.telnet ? 'not a server, or this is the Linux host' : !lxUp ? 'the Linux NCP host is not up' : !tgtUp ? `${t.name} is not up` : '';
    btns.push(button('TELNET', 'telnet', { disabled: !!why, title: why || `arpa telnet ${t.id}: from ${S.topo.linux} over the ARPANET` }));
    btns.push(button('FTP', 'ftp', { disabled: !!why, title: why || `arpa ftp ${t.id}: from ${S.topo.linux} over the ARPANET` }));
  }
  setHTML(body, `<div class="sel-head"><strong>${esc(isImp ? `IMP ${t.number}${t.site ? ' (' + t.site + ')' : ''}` : t.name)}</strong><span class="state st-${v.cls}">${esc(v.word)}</span></div>`
    + `<dl class="facts">${facts.map(([k, x]) => `<dt>${k}</dt><dd>${x}</dd>`).join('')}</dl>`
    + `<div class="evidence" title="arpa status: how the state was judged">${ev.map((e) => `<div>${esc(e)}</div>`).join('')}</div>`
    + `<div class="jobline">${jl}</div>`
    + `<div class="actions">${btns.join('')}</div>`);
}

function drawJobs() {
  const jobs = (S.st && S.st.jobs) || [];
  const running = jobs.filter((j) => j.state === 'running').length;
  $('jobs-badge').textContent = running ? `(${running} running)` : jobs.length ? `(${jobs.length})` : '';
  if (S.tab !== 'jobs') return;
  const box = $('tab-jobs');
  if (!jobs.length) {
    box.innerHTML = '<div class="jobs"><p class="muted pad">No jobs yet. BOOT, HALT, UP ALL, DOWN ALL and TEST run here: arpa up, down and test as child processes of the web server.</p></div>';
    return;
  }
  const open = S.jobOpen || jobs[0].id;
  const keep = box.scrollTop;
  const html = jobs.map((j) => {
    const w = j.state === 'running' ? 'RUNNING' : j.state === 'done' ? 'DONE' : 'FAILED';
    const cls = j.state === 'running' ? 'st-starting' : j.state === 'done' ? 'st-up' : 'st-failed';
    let pre = '';
    if (j.id === open) {
      const full = S.jobFull[j.id];
      const lines = full ? full.lines : j.lines;
      pre = `<pre id="job-pre">${lines.map((l) => {
        const c = /^PASS\b/.test(l.text) ? 'pass' : /^FAIL\b|FAILED|NOT STOPPED/.test(l.text) ? 'fail' : '';
        return `<span class="${c}">${esc(l.t)} ${esc(l.text)}</span>`;
      }).join('\n')}</pre>`;
    }
    return `<div class="job"><div class="job-head" data-job="${j.id}"><span>${esc(j.id)} ${esc(j.title)} <span class="cmdl">${esc(j.command)}</span></span><span class="state ${cls}">${w} ${Math.round(j.seconds)} s</span></div>${pre}</div>`;
  }).join('');
  box.innerHTML = `<div class="jobs">${html}</div>`;
  const pre = $('job-pre');
  // follow the open job's end, unless the reader scrolled away
  if (pre && S.jobStick !== false) box.scrollTop = Math.max(0, pre.offsetTop + pre.offsetHeight - box.clientHeight + 8);
  else box.scrollTop = keep;
  box.onscroll = () => {
    const p = $('job-pre');
    if (p) S.jobStick = box.scrollTop + box.clientHeight >= p.offsetTop + p.offsetHeight - 4;
  };
}

// full output of the shown job, while it runs
async function jobLoop() {
  for (;;) {
    try {
      const jobs = (S.st && S.st.jobs) || [];
      const open = S.jobOpen || (jobs[0] && jobs[0].id);
      const j = jobs.find((x) => x.id === open);
      if (j && S.tab === 'jobs' && (j.state === 'running' || !S.jobFull[j.id] || S.jobFull[j.id].state === 'running')) {
        S.jobFull[j.id] = await api('GET', '/api/job/' + j.id);
        drawJobs();
      }
    } catch (e) { /* the state poll shows trouble */ }
    await sleep(1000);
  }
}

function drawAll() {
  drawHeader();
  drawGraph();
  drawTable();
  drawSelected();
  drawJobs();
  drawFtp();
  drawTermTabs();
  updateLogNodes();
}

// =====================================================================
// IMP panel

function panelImp() {
  const t = topoNode(S.sel);
  if (!t) return null;
  if (!t.address) return t.config === 'active' || t.config === 'planned' || t.config === 'foreign' ? t.number : null;
  const imp = S.topo.imps.find((i) => i.number === t.address.imp);
  return imp ? imp.number : null;
}

function drawImp() {
  const n = panelImp();
  const body = $('imp-body');
  if (n === null) {
    $('imp-title').textContent = 'IMP panel';
    setHTML($('imp-ready'), '');
    setHTML(body, '<p class="muted">The IMP of the selected node: its host interfaces and modem lines.</p>');
    return;
  }
  const d = S.imp && S.imp.imp === n ? S.imp : null;
  const imp = S.topo.imps.find((i) => i.number === n);
  $('imp-title').textContent = `IMP panel · IMP ${n}${imp && imp.site ? ' (' + imp.site + ')' : ''}`;
  if (imp && imp.segment) {
    setHTML($('imp-ready'), '<span class="state st-foreign">FOREIGN</span>');
    setHTML(body, `<p class="muted">IMP ${n} belongs to segment ${esc(imp.segment)}: its interfaces cannot be seen from here. `
      + 'What our IMPs see of it is in its status (select it in the map).</p>');
    return;
  }
  if (!d) { setHTML(body, '<p class="muted">reading…</p>'); return; }
  let rw;
  if (d.config !== 'active') rw = `<span class="state st-planned">${d.config.toUpperCase()}</span>`;
  else if (d.ready) rw = '<span class="state st-up">READY</span>';
  else if (d.running) rw = '<span class="state st-halted">NOT RUNNING THE PROGRAM</span>';
  else rw = '<span class="state st-down">DOWN</span>';
  setHTML($('imp-ready'), rw);
  const num = (x) => (x === null || x === undefined ? '—' : String(x));
  const hostCells = d.hosts.map((h) => {
    const cls = !h.enabled ? 'off' : h.ready ? 'on' : 'idle';
    const w = !h.enabled ? (h.host && h.host_config !== 'active' ? h.host_config : 'off') : h.ready ? 'ready' : 'not ready';
    const nm = h.host ? h.host : '—';
    return `<div class="cell ${cls}" title="${esc(h.interface)}: ${esc(nm)}, host ${h.number}"><span class="lh"><i></i>${h.host_index}</span><span class="nm">${esc(nm)}</span><span class="w">${esc(w)}</span>`
      + (h.enabled ? `<span class="counter"><span>in</span>${num(h.rx)}</span><span class="counter"><span>out</span>${num(h.tx)}</span>` : '') + '</div>';
  }).join('');
  const modemCells = d.modems.map((m) => {
    const cls = !m.enabled ? 'off' : m.receiving ? 'on' : m.receiving === false ? 'idle' : '';
    const w = !m.enabled ? (m.peer !== null && m.config && m.config !== 'active' ? m.config : 'off') : m.receiving ? 'receiving' : m.receiving === false ? 'silent' : '…';
    const nm = m.peer !== null ? `→ IMP ${m.peer}` : '—';
    return `<div class="cell ${cls}" title="${esc(m.interface)}${m.peer !== null ? ' to IMP ' + m.peer + ' (its mi' + m.peer_line + ')' : ''}"><span class="lh"><i></i>${m.line}</span><span class="nm">${esc(nm)}</span><span class="w">${esc(w)}</span>`
      + (m.enabled ? `<span class="counter"><span>in</span>${num(m.rx)}</span><span class="counter"><span>out</span>${num(m.tx)}</span>` : '') + '</div>';
  }).join('');
  const rates = d.modems.filter((m) => m.enabled && m.rx_rate !== null && m.rx_rate !== undefined);
  const foot = [];
  if (d.status_age !== null && d.running) foot.push(`status file ${d.status_age} s old`);
  if (rates.length) foot.push('words/s in ' + rates.map((m) => `mi${m.line} ${Math.round(m.rx_rate)}`).join(', '));
  if (d.pid) foot.push(`pid ${d.pid}`);
  if (!d.running && d.config === 'active') foot.push('not running: BOOT starts it');
  setHTML(body, `<div class="lamp-row hosts"><span class="lamp-label" title="the four host interfaces hi1-hi4 (host index 0-3): lit = the host's ready line is up; counters in messages">host<small>msgs</small></span>${hostCells}</div>`
    + `<div class="lamp-row"><span class="lamp-label" title="the five modem interfaces mi1-mi5: lit = words received since the last look; counters in 16-bit words">modem<small>words</small></span>${modemCells}</div>`
    + `<div class="imp-foot">${foot.map(esc).join('<span class="dim">·</span>')}</div>`);
}

async function impLoop() {
  for (;;) {
    const n = panelImp();
    if (n !== null) {
      try {
        S.imp = await api('GET', '/api/imp/' + n);
      } catch (e) { S.imp = null; }
      drawImp();
    } else {
      drawImp();
    }
    await sleep(1000);
  }
}

// =====================================================================
// Terminals: the server reads the tmux pane, the page shows it and sends keys.

function termInfo(id) {
  return S.st ? S.st.terminals.find((t) => t.id === id) : null;
}

function openTab(id, focus) {
  if (!S.tabs.includes(id)) S.tabs.push(id);
  S.term = id;
  S.screen = null;
  drawTermTabs();
  renderScreen();
  termGen++;
  termLoop(termGen);
  if (focus) $('term').focus();
}

function drawTermTabs() {
  const tabs = $('term-tabs');
  // consoles of nodes that stopped disappear from the list; sessions stay as "ended"
  const known = S.st ? S.st.terminals : [];
  S.tabs = S.tabs.filter((id) => known.some((t) => t.id === id));
  if (S.term && !S.tabs.includes(S.term)) {
    // its window went away (the node stopped): show another tab or nothing
    S.term = S.tabs.length ? S.tabs[S.tabs.length - 1] : null;
    S.screen = null;
    termGen++;
    if (S.term) termLoop(termGen);
    renderScreen();
  }
  if (!S.tabs.length) {
    setHTML(tabs, '<span class="muted pad">Console</span>');
  } else {
    setHTML(tabs, S.tabs.map((id) => {
      const t = termInfo(id);
      const title = t ? t.title : id;
      const ended = t && !t.alive;
      return `<button type="button" class="tab${id === S.term ? ' on' : ''}${ended ? ' ended' : ''}" data-term="${esc(id)}">${esc(title)}<span class="x" data-close="${esc(id)}" title="${t && t.closable && t.alive ? 'end this session' : 'close the tab'}">×</span></button>`;
    }).join(''));
  }
  const t = termInfo(S.term);
  const acts = [];
  if (t && t.simh && t.alive) acts.push(`<button type="button" class="small danger" data-tact="simh" title="types the simulator's break character (${t.wru} octal): the simulation stops at sim>">SIMULATOR PROMPT…</button>`);
  if (t && t.alive) acts.push('<button type="button" class="small" data-tact="ctrl" title="type a control character the browser keeps for itself (control-W, -N, -T)">CTRL…</button>');
  if (t && t.closable && t.alive) acts.push('<button type="button" class="small" data-tact="close">END SESSION</button>');
  acts.push(`<button type="button" class="small" data-tact="big" title="the terminal over the network graph">${$('screen').classList.contains('term-big') ? 'SMALLER' : 'LARGER'}</button>`);
  setHTML($('term-actions'), acts.join(''));
}

// SGR attributes of tmux capture-pane -e: the 16 colours as classes
// (c0-c15 foreground, k0-k15 background; the page's CSP allows no inline
// styles), other colours as the nearest of them is not worth it: default.
function sgr(a, codes) {
  const c = codes === '' ? [0] : codes.split(';').map((x) => parseInt(x, 10) || 0);
  for (let i = 0; i < c.length; i++) {
    const k = c[i];
    if (k === 0) { a.fg = null; a.bg = null; a.b = false; a.u = false; a.r = false; }
    else if (k === 1) a.b = true;
    else if (k === 22) a.b = false;
    else if (k === 4) a.u = true;
    else if (k === 24) a.u = false;
    else if (k === 7) a.r = true;
    else if (k === 27) a.r = false;
    else if (k >= 30 && k <= 37) a.fg = k - 30;
    else if (k >= 90 && k <= 97) a.fg = k - 90 + 8;
    else if (k === 39) a.fg = null;
    else if (k >= 40 && k <= 47) a.bg = k - 40;
    else if (k >= 100 && k <= 107) a.bg = k - 100 + 8;
    else if (k === 49) a.bg = null;
    else if ((k === 38 || k === 48) && c[i + 1] === 5) {
      const n = c[i + 2] < 16 ? c[i + 2] : null;
      if (k === 38) a.fg = n; else a.bg = n;
      i += 2;
    } else if ((k === 38 || k === 48) && c[i + 1] === 2) {
      i += 4;
    }
  }
}
// one line -> cells [{ch, a}]
function cells(line, a) {
  const out = [];
  const re = /\x1b\[([0-9;]*)m|\x1b\[[0-9;?]*[A-Za-z]|\x1b./g;
  let last = 0;
  let m;
  const push = (txt) => {
    for (const ch of txt) out.push({ ch, a: { fg: a.fg, bg: a.bg, b: a.b, u: a.u, r: a.r } });
  };
  while ((m = re.exec(line)) !== null) {
    push(line.slice(last, m.index));
    if (m[1] !== undefined && m[0].endsWith('m')) sgr(a, m[1]);
    last = re.lastIndex;
  }
  push(line.slice(last));
  return out;
}
function styleOf(a, cur) {
  const cls = [];
  if (a.r) {
    cls.push(a.bg !== null && a.bg !== undefined ? 'c' + a.bg : 'cbg');
    cls.push(a.fg !== null && a.fg !== undefined ? 'k' + a.fg : 'kfg');
  } else {
    if (a.fg !== null && a.fg !== undefined) cls.push('c' + a.fg);
    if (a.bg !== null && a.bg !== undefined) cls.push('k' + a.bg);
  }
  if (a.b) cls.push('b');
  if (a.u) cls.push('u');
  if (cur) cls.push('cur');
  return { st: '', cls: cls.join(' ') };
}

let charW = null;
function measure() {
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;white-space:pre;font-size:100px;font-family:' + getComputedStyle(document.body).getPropertyValue('--mono');
  probe.textContent = 'MMMMMMMMMM';
  document.body.appendChild(probe);
  charW = probe.getBoundingClientRect().width / 1000;   // per px of font size
  probe.remove();
}

function renderScreen() {
  const pre = $('term-pre');
  const box = $('term');
  const sc = S.screen;
  const t = termInfo(S.term);
  if (!S.term) {
    pre.innerHTML = '<span class="hint">No terminal open.  CONSOLE shows the selected node\'s simulator console; TERMINAL LINE, TELNET and FTP open sessions of their own.</span>';
    pre.style.fontSize = '';
    $('term-status').textContent = 'select a node and press CONSOLE, or type "console NODE" below';
    return;
  }
  if (!sc) { pre.textContent = 'reading the screen…'; return; }
  if (!charW) measure();
  // the font fits the widest line this terminal has shown (at least 80
  // columns, at most the pane's 132): most consoles stay at 80 and readable
  // in a narrow panel; a wider line makes it smaller from then on
  const lines0 = sc.lines || [];
  let widest = sc.cursor ? sc.cursor[0] + 1 : 0;
  lines0.forEach((l) => { widest = Math.max(widest, l.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '').replace(/\s+$/, '').length); });
  S.termCols = S.termCols || {};
  S.termCols[S.term] = Math.max(S.termCols[S.term] || 80, widest);
  const cols = Math.max(20, Math.min(sc.width || 132, S.termCols[S.term]));
  const availW = box.clientWidth - 20;
  const fs = Math.max(8, Math.min(15, Math.floor((availW / (cols * charW)) * 10) / 10));
  const lh = Math.round(fs * 1.22);
  pre.style.fontSize = fs + 'px';
  pre.style.lineHeight = lh + 'px';
  const rowsFit = Math.max(3, Math.floor((box.clientHeight - 8) / lh));
  const lines = sc.lines || [];
  let lastText = 0;
  lines.forEach((l, i) => { if (l.replace(/\x1b\[[0-9;]*m/g, '').trim()) lastText = i; });
  const cy = sc.cursor ? sc.cursor[1] : 0;
  const end = Math.max(cy, lastText);
  const start = Math.max(0, Math.min(end - rowsFit + 1, lines.length - rowsFit));
  const a = { fg: null, bg: null, b: false, u: false, r: false };
  const html = [];
  for (let i = 0; i < lines.length; i++) {
    const cs = cells(lines[i], a);
    if (i < start || i >= start + rowsFit) continue;
    const curX = !sc.ended && i === cy && sc.cursor ? sc.cursor[0] : -1;
    while (curX >= 0 && cs.length <= curX) cs.push({ ch: ' ', a: { fg: null, bg: null } });
    let row = '';
    let run = '';
    let runKey = null;
    const flush = () => {
      if (run === '') return;
      row += runKey.st || runKey.cls ? `<span${runKey.cls ? ` class="${runKey.cls}"` : ''}${runKey.st ? ` style="${runKey.st}"` : ''}>${esc(run)}</span>` : esc(run);
      run = '';
    };
    cs.forEach((c, x) => {
      const k = styleOf(c.a, x === curX);
      if (!runKey || k.st !== runKey.st || k.cls !== runKey.cls) { flush(); runKey = k; }
      run += c.ch;
    });
    flush();
    html.push(row);
  }
  pre.innerHTML = html.join('\n');
  const where = lines.length > rowsFit ? ` · rows ${start + 1}–${Math.min(lines.length, start + rowsFit)} of ${lines.length}` : '';
  const focus = document.activeElement === box;
  let msg;
  if (sc.ended) msg = 'this session has ended';
  else if (sc.missing) msg = 'the window is gone';
  else if (focus) msg = `typing goes to ${t ? t.title : S.term} · RETURN, ESC, control keys as on a terminal${t && t.simh ? ` · the simulator break (${t.wru} octal) only through SIMULATOR PROMPT` : ''}`;
  else msg = `click here to type into ${t ? t.title : S.term}`;
  $('term-status').innerHTML = esc(msg + where) + (S.termNote ? ` · <span class="warn">${esc(S.termNote)}</span>` : '');
}

let termGen = 0;
async function termLoop(gen) {
  let errors = 0;
  while (gen === termGen && S.term) {
    const id = S.term;
    try {
      const h = S.screen && S.screen.hash ? S.screen.hash : '';
      const sc = await api('GET', `/api/term/${encodeURIComponent(id)}/screen?hash=${h}&wait=8`);
      if (gen !== termGen || id !== S.term) return;
      S.screen = sc;
      renderScreen();
      errors = 0;
      if (sc.ended) {
        drawTermTabs();
        await sleep(2000);
      }
    } catch (e) {
      if (gen !== termGen) return;
      errors++;
      if (e.status === 404) {
        S.screen = { lines: [`[${id}: ${e.message}]`], cursor: [0, 0], width: 80, ended: true };
        renderScreen();
        return;
      }
      await sleep(Math.min(5000, 500 * errors));
    }
  }
}

// keys: queued, sent in order, one request at a time
let keyQ = [];
let keyBusy = false;
async function sendKeys(bytes) {
  if (!S.term) return;
  keyQ.push(...bytes);
  if (keyBusy) return;
  keyBusy = true;
  try {
    while (keyQ.length) {
      const b = keyQ.splice(0, 512);
      const hex = b.map((x) => x.toString(16).padStart(2, '0')).join('');
      try {
        const r = await api('POST', `/api/term/${encodeURIComponent(S.term)}/keys`, { hex });
        S.termNote = r.blocked ? r.note : '';
      } catch (e) {
        S.termNote = e.message;
        keyQ = [];
      }
      renderScreen();
    }
  } finally {
    keyBusy = false;
  }
}

function keyBytes(e) {
  const k = e.key;
  if (e.ctrlKey && !e.altKey && !e.metaKey) {
    if (k.length === 1) {
      const c = k.toUpperCase().charCodeAt(0);
      if (c >= 64 && c <= 95) return [c - 64];       // @ A-Z [ \ ] ^ _
      if (k === ' ' || k === '2') return [0];
      if (k === '/' || k === '-') return [31];
      if (k === '?') return [127];
      if (k === '6') return [30];
    }
    return null;
  }
  if (e.metaKey) return null;
  switch (k) {
    case 'Enter': return [13];
    case 'Backspace': return [127];
    case 'Delete': return [127];
    case 'Tab': return [9];
    case 'Escape': return [27];
    case 'ArrowUp': return [27, 91, 65];
    case 'ArrowDown': return [27, 91, 66];
    case 'ArrowRight': return [27, 91, 67];
    case 'ArrowLeft': return [27, 91, 68];
    default: break;
  }
  if (k.length === 1) {
    const c = k.charCodeAt(0);
    if (c < 256) return e.altKey ? [27, c] : [c];
  }
  return null;
}

function setupTerminal() {
  const box = $('term');
  box.addEventListener('keydown', (e) => {
    if (!S.term || e.isComposing) return;
    const t = termInfo(S.term);
    if (t && !t.alive) return;
    // control-C with text selected copies
    if (e.ctrlKey && (e.key === 'c' || e.key === 'C') && String(window.getSelection())) return;
    if (e.ctrlKey && e.shiftKey && (e.key === 'V' || e.key === 'C')) return;   // paste, copy
    const b = keyBytes(e);
    if (b === null) return;
    e.preventDefault();
    sendKeys(b);
  });
  box.addEventListener('paste', (e) => {
    if (!S.term) return;
    e.preventDefault();
    const txt = (e.clipboardData.getData('text') || '').replace(/\r\n/g, '\r').replace(/\n/g, '\r');
    const b = [];
    for (const ch of txt) { const c = ch.charCodeAt(0); b.push(c < 256 ? c : 63); }
    sendKeys(b);
  });
  box.addEventListener('focus', () => { box.classList.add('focus'); renderScreen(); });
  box.addEventListener('blur', () => { box.classList.remove('focus'); renderScreen(); });
  box.addEventListener('mouseup', () => { if (!String(window.getSelection())) box.focus(); });
  // the terminal re-measures its font and rows when its panel changes size
  // (window, LARGER, the handles); the tmux pane itself stays 132x40
  let rs = 0;
  new ResizeObserver(() => { if (!rs) rs = requestAnimationFrame(() => { rs = 0; renderScreen(); }); }).observe(box);

  $('term-tabs').addEventListener('click', async (e) => {
    const x = e.target.closest('[data-close]');
    if (x) {
      e.stopPropagation();
      const id = x.dataset.close;
      const t = termInfo(id);
      if (t && t.closable && t.alive) {
        if (!(await confirmBox('End the session?', `${t.title}\n\nThe program in its window is stopped and the window closed.`, 'END SESSION'))) return;
        try { await api('POST', `/api/term/${encodeURIComponent(id)}/close`, {}); } catch (err) { cmdResult(err.message, false); }
      }
      S.tabs = S.tabs.filter((i) => i !== id);
      if (S.term === id) {
        S.term = S.tabs.length ? S.tabs[S.tabs.length - 1] : null;
        S.screen = null;
        termGen++;
        if (S.term) termLoop(termGen);
      }
      drawTermTabs();
      renderScreen();
      return;
    }
    const b = e.target.closest('[data-term]');
    if (b) openTab(b.dataset.term, true);
  });
  $('term-actions').addEventListener('click', async (e) => {
    const b = e.target.closest('[data-tact]');
    if (!b) return;
    const t = termInfo(S.term);
    if (b.dataset.tact === 'big') {
      $('screen').classList.toggle('term-big');
      applyPanels();
      drawTermTabs();
      renderScreen();
      if (!$('screen').classList.contains('term-big')) drawGraph();
      return;
    }
    if (!t) return;
    if (b.dataset.tact === 'simh') {
      const ok = await confirmBox('Simulator prompt?',
        `This types the simulator's break character (${t.wru} octal) on ${t.title}.\n\nThe simulation stops at the sim> prompt: the system and its network connections stand still until you type CONT and RETURN.`, 'STOP AT sim>');
      if (!ok) return;
      try {
        const r = await api('POST', `/api/term/${encodeURIComponent(t.id)}/simh`, { confirm: true });
        S.termNote = r.note;
      } catch (err) { S.termNote = err.message; }
      renderScreen();
      $('term').focus();
    } else if (b.dataset.tact === 'ctrl') {
      const k = await askCtrl();
      if (k) sendKeys([k]);
      $('term').focus();
    } else if (b.dataset.tact === 'close') {
      if (!(await confirmBox('End the session?', `${t.title}\n\nThe program in its window is stopped and the window closed.`, 'END SESSION'))) return;
      try { await api('POST', `/api/term/${encodeURIComponent(t.id)}/close`, {}); } catch (err) { cmdResult(err.message, false); }
    }
  });
}

// =====================================================================
// The handles between the panels: the map's and the log's heights, the
// right column's width; remembered in localStorage, a double-click forgets
// one.  Minimum sizes keep every panel usable.
const MIN = { net: 140, term: 150, log: 60, right: 380, left: 560 };
let PZ = {};
try { PZ = JSON.parse(localStorage.getItem('arpa-web-panels') || '{}') || {}; } catch (x) { PZ = {}; }
function savePanels() {
  try { localStorage.setItem('arpa-web-panels', JSON.stringify(PZ)); } catch (x) { /* ignore */ }
}
function applyPanels() {
  const sc = $('screen');
  const left = document.querySelector('.left');
  const big = sc.classList.contains('term-big');
  const avail = left.clientHeight - 20;            // the two handles
  let net = PZ.net;
  let log = PZ.log;
  if (log) log = Math.round(Math.max(MIN.log, Math.min(log, avail - MIN.term - (big ? 0 : (net || MIN.net)))));
  if (net) net = Math.round(Math.max(MIN.net, Math.min(net, avail - MIN.term - (log || MIN.log))));
  sc.classList.toggle('sized-net', !!net);
  sc.classList.toggle('sized-log', !!log);
  if (net) sc.style.setProperty('--net-h', net + 'px');
  if (log) sc.style.setProperty('--log-h', log + 'px');
  if (PZ.right) {
    const maxR = sc.clientWidth - 40 - 12 - MIN.left;
    sc.style.setProperty('--right-w', Math.round(Math.max(MIN.right, Math.min(PZ.right, maxR))) + 'px');
  } else {
    sc.style.removeProperty('--right-w');
  }
}
function setupPanels() {
  const sc = $('screen');
  const sizeOf = (k) => (k === 'net' ? $('p-net').offsetHeight : k === 'log' ? $('p-log').offsetHeight
    : document.querySelector('.right').offsetWidth);
  document.querySelectorAll('[data-split]').forEach((h) => {
    const k = h.dataset.split;
    const horiz = k !== 'col';
    let st = null;
    h.addEventListener('pointerdown', (e) => {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      e.preventDefault();
      h.setPointerCapture(e.pointerId);
      st = { x: e.clientX, y: e.clientY, size: sizeOf(k) };
      h.classList.add('on');
      document.body.classList.add('resizing', horiz ? 'resizing-h' : 'resizing-v');
    });
    h.addEventListener('pointermove', (e) => {
      if (!st) return;
      // the map grows downwards, the log upwards, the right column leftwards
      if (k === 'net') PZ.net = st.size + (e.clientY - st.y);
      else if (k === 'log') PZ.log = st.size - (e.clientY - st.y);
      else PZ.right = st.size - (e.clientX - st.x);
      applyPanels();
    });
    const end = () => {
      if (!st) return;
      st = null;
      h.classList.remove('on');
      document.body.classList.remove('resizing', 'resizing-h', 'resizing-v');
      savePanels();
    };
    h.addEventListener('pointerup', end);
    h.addEventListener('pointercancel', end);
    h.addEventListener('dblclick', () => { delete PZ[k === 'col' ? 'right' : k]; applyPanels(); savePanels(); });
    h.addEventListener('keydown', (e) => {
      const d = { ArrowUp: -20, ArrowDown: 20, ArrowLeft: -20, ArrowRight: 20 }[e.key];
      if (!d) return;
      e.preventDefault();
      if (k === 'net') PZ.net = sizeOf(k) + d;
      else if (k === 'log') PZ.log = sizeOf(k) - d;
      else PZ.right = sizeOf(k) - d;
      applyPanels();
      savePanels();
    });
  });
  window.addEventListener('resize', applyPanels);
  applyPanels();
}

function askCtrl() {
  return new Promise((resolve) => {
    const v = window.prompt('Control character to type: a letter (W for control-W) or one of @ [ ] ^ _\n(the simulator break character is not typed this way)', 'W');
    if (!v) return resolve(null);
    const c = v.trim().toUpperCase().charCodeAt(0);
    if (c >= 64 && c <= 95) {
      const t = termInfo(S.term);
      const code = c - 64;
      if (t && t.simh && parseInt(t.wru, 8) === code) { S.termNote = 'not typed: that is the simulator break character'; renderScreen(); return resolve(null); }
      return resolve(code);
    }
    resolve(null);
  });
}

// =====================================================================
// Operator log

function logLine(e) {
  return `<div class="ll ${e.src === 'oplog' ? 'oplog' : 'console'}" data-id="${esc(e.id)}" data-src="${esc(e.src)}"><span class="t">${esc(e.t.slice(11))}</span><span class="n">${esc(e.node)}</span><span class="s">${esc(e.src)}</span><span class="x">${esc(e.text)}</span></div>`;
}
function logMatch(e) {
  const n = $('log-node').value;
  const s = $('log-src').value;
  const f = $('log-filter').value.trim().toLowerCase();
  if (n && e.id !== n) return false;
  if (s && (s === 'oplog' ? e.src === 'console' : e.src !== 'console')) return false;
  if (f && !(e.text.toLowerCase().includes(f) || e.node.toLowerCase().includes(f))) return false;
  return true;
}
function drawLog(full) {
  const body = $('log-body');
  if (full) {
    const sel = S.log.filter(logMatch).slice(-1500);
    body.innerHTML = sel.length ? sel.map(logLine).join('') : '<div class="ll empty">nothing yet: the consoles and operator\'s logs of the running nodes appear here</div>';
  }
  if (S.follow) body.scrollTop = body.scrollHeight;
}
function appendLog(entries) {
  const body = $('log-body');
  const empty = body.querySelector('.empty');
  if (empty && entries.some(logMatch)) empty.remove();
  const html = entries.filter(logMatch).map(logLine).join('');
  if (html) body.insertAdjacentHTML('beforeend', html);
  while (body.childElementCount > 2000) body.firstElementChild.remove();
  if (S.follow) body.scrollTop = body.scrollHeight;
}
async function logLoop() {
  let errors = 0;
  for (;;) {
    try {
      const r = await api('GET', `/api/log?since=${S.logSeq}&wait=15&n=2000`);
      const first = S.logSeq === 0;
      if (r.entries.length) {
        S.log.push(...r.entries);
        if (S.log.length > 5000) S.log.splice(0, S.log.length - 5000);
        S.logSeq = r.entries[r.entries.length - 1].seq;
        if (first) drawLog(true); else appendLog(r.entries);
      } else if (first) {
        drawLog(true);
      }
      if (r.seq < S.logSeq) { S.logSeq = 0; S.log = []; }   // a new server
      errors = 0;
    } catch (e) {
      errors++;
      await sleep(Math.min(10000, 1000 * errors));
    }
  }
}
function updateLogNodes() {
  const sel = $('log-node');
  if (!S.topo || sel.dataset.v === String(S.topo.version)) return;
  const cur = sel.value;
  const opts = ['<option value="">all nodes</option>'];
  S.topo.imps.concat(S.topo.hosts).filter((n) => n.config === 'active').forEach((n) => {
    opts.push(`<option value="${esc(n.id)}">${esc(n.address ? n.name : 'IMP ' + n.number)}</option>`);
  });
  sel.innerHTML = opts.join('');
  sel.value = cur;
  sel.dataset.v = String(S.topo.version);
}
function setupLog() {
  ['log-node', 'log-src'].forEach((id) => $(id).addEventListener('change', () => drawLog(true)));
  $('log-filter').addEventListener('input', () => drawLog(true));
  const body = $('log-body');
  body.addEventListener('scroll', () => {
    const atEnd = body.scrollTop + body.clientHeight >= body.scrollHeight - 6;
    if (atEnd !== S.follow) {
      S.follow = atEnd;
      $('log-follow').textContent = atEnd ? 'following' : 'paused ↓';
      $('log-follow').classList.toggle('paused', !atEnd);
    }
  });
  $('log-follow').addEventListener('click', () => {
    S.follow = true;
    $('log-follow').textContent = 'following';
    $('log-follow').classList.remove('paused');
    body.scrollTop = body.scrollHeight;
  });
}

// =====================================================================
// Actions

function cmdResult(msg, ok) {
  const r = $('cmd-result');
  r.textContent = msg;
  r.title = msg;
  r.className = 'cmd-result ' + (ok === true ? 'ok' : ok === false ? 'err' : '');
}

function confirmBox(title, text, okLabel) {
  return new Promise((resolve) => {
    const d = $('confirm');
    $('confirm-title').textContent = title;
    $('confirm-text').textContent = text;
    $('confirm-ok').textContent = okLabel || 'OK';
    d.returnValue = '';
    d.onclose = () => resolve(d.returnValue === 'ok');
    d.showModal();
  });
}

function select(id) {
  if (!topoNode(id)) return;
  S.sel = id;
  save();
  S.imp = null;
  drawAll();
  drawImp();
  // the console panel follows the selection unless a session is shown
  const con = consoleOf(id);
  const cur = termInfo(S.term);
  if (con && (!cur || cur.kind === 'console' || !cur.alive)) openTab(con.id, false);
}

async function nodeAction(act) {
  const id = S.sel;
  const t = topoNode(id);
  if (!t) return;
  const name = t.address ? t.name : 'IMP ' + t.number;
  try {
    if (act === 'up' || act === 'down' || act === 'install') {
      if (act === 'install') {
        const ok = await confirmBox(`Install ${name}?`, `arpa install ${t.id}: its cage makes the system's disks; this may take minutes (the job shows the progress).`, 'INSTALL');
        if (!ok) return;
      }
      if (act === 'down') {
        const hostsOn = t.address ? [] : S.topo.hosts.filter((h) => h.address.imp === t.number && statusOf(h.id) && statusOf(h.id).pid).map((h) => h.name);
        const ok = await confirmBox(`Halt ${name}?`,
          `arpa down ${t.id}: ${t.address ? 'the system is shut down properly through its console, then the simulator left.' : 'the simulator is stopped.'}`
          + (hostsOn.length ? `\n\nHosts on this IMP lose the net: ${hostsOn.join(', ')}.` : ''), 'HALT');
        if (!ok) return;
      }
      const r = await api('POST', `/api/node/${encodeURIComponent(id)}/${act}`, {});
      cmdResult(`job ${r.job}: ${r.title}`, true);
    } else if (act === 'console') {
      const con = consoleOf(id);
      if (con) openTab(con.id, true);
    } else {
      const r = await api('POST', '/api/term/open', { kind: act, node: id });
      cmdResult(`opened ${r.title}`, true);
      await refresh();
      openTab(r.id, true);
    }
  } catch (e) {
    cmdResult(e.message, false);
  }
  refresh();
}

async function upAll() {
  try {
    const r = await api('POST', '/api/all/up', {});
    cmdResult(`job ${r.job}: arpa up all`, true);
  } catch (e) { cmdResult(e.message, false); }
  refresh();
}
async function downAll() {
  const running = S.st ? S.st.status.imps.concat(S.st.status.hosts).filter((n) => n.pid).map((n) => n.name) : [];
  const ok = await confirmBox('Halt everything?', `arpa down all: every system is halted properly through its console (TENEX and TOPS-20 take up to a minute), then the IMPs.\n\nRunning: ${running.join(', ') || 'nothing'}.`, 'DOWN ALL');
  if (!ok) return;
  try {
    const r = await api('POST', '/api/all/down', { confirm: true });
    cmdResult(`job ${r.job}: arpa down all`, true);
  } catch (e) { cmdResult(e.message, false); }
  refresh();
}
async function runTest() {
  try {
    const r = await api('POST', '/api/test', {});
    cmdResult(`job ${r.job}: arpa test (about four minutes)`, true);
    showTab('jobs');
    S.jobOpen = r.job;
  } catch (e) { cmdResult(e.message, false); }
  refresh();
}

function showTab(name) {
  S.tab = name;
  document.querySelectorAll('#p-tab .tab').forEach((b) => b.classList.toggle('on', b.dataset.tab === name));
  $('tab-hosts').hidden = name !== 'hosts';
  $('tab-jobs').hidden = name !== 'jobs';
  $('tab-ftp').hidden = name !== 'ftp';
  // the file panel needs the room: the IMP panel shows only its title meanwhile
  $('screen').classList.toggle('tab-ftp', name === 'ftp');
  drawJobs();
  if (name === 'ftp') {
    // the selected host, when it has an FTP server
    const t = topoNode(S.sel);
    if (t && t.ftp && ftpHosts().some((h) => h.id === t.id)) ftpPick(t.id);
    drawFtp();
  }
}

// =====================================================================
// Files: FTP through ncp-ftp on the Linux NCP host (POST /api/ftp).  One
// operation at a time, each a connection of its own (login, CWD, the
// operation, BYE); the dialogue shown as it comes.  The login is kept in
// this page only, per host.
S.ftp = { host: null, creds: {}, op: null, listing: null, listDir: null, busy: false };

function ftpHosts() {
  if (!S.topo) return [];
  return S.topo.hosts.filter((h) => h.ftp && (h.config === 'foreign' || (statusOf(h.id) && statusOf(h.id).state === 'up')));
}
function ftpPick(id) {
  const F = S.ftp;
  if (F.host && F.host !== id) ftpKeep();
  if (F.host === id) return;
  F.host = id;
  const h = topoNode(id);
  const c = F.creds[id] || (h && h.ftp ? { user: h.ftp.user, pass: h.ftp.password, acct: h.ftp.account, dir: '' } : {});
  $('ftp-user').value = c.user || '';
  $('ftp-pass').value = c.pass || '';
  $('ftp-acct').value = c.acct || '';
  $('ftp-dir').value = c.dir || '';
  F.listing = null;
  F.listDir = null;
}
function ftpKeep() {
  const F = S.ftp;
  if (!F.host) return;
  F.creds[F.host] = { user: $('ftp-user').value, pass: $('ftp-pass').value, acct: $('ftp-acct').value, dir: $('ftp-dir').value };
}
function drawFtp() {
  if (S.tab !== 'ftp' || !S.topo) return;
  const F = S.ftp;
  const hs = ftpHosts();
  const lx = S.topo.linux ? statusOf(S.topo.linux) : null;
  const lxUp = !!(lx && lx.state === 'up');
  if (!F.host || !hs.some((h) => h.id === F.host)) {
    const keep = F.host && S.topo.hosts.some((h) => h.id === F.host && h.ftp);
    if (!keep && hs.length) ftpPick(hs[0].id);
  }
  const all = S.topo.hosts.filter((h) => h.ftp);
  setHTML($('ftp-host'), all.length ? all.map((h) => {
    const up = hs.includes(h);
    return `<option value="${esc(h.id)}"${h.id === F.host ? ' selected' : ''}${up ? '' : ' disabled'}>${esc(h.name)}${up ? '' : ' (not up)'}</option>`;
  }).join('') : '<option value="">no host with an FTP server</option>');
  const h = topoNode(F.host);
  $('ftp-srv').textContent = h && h.ftp ? `${h.ftp.server} · from ${S.topo.linux || 'the Linux host'} with ncp-ftp` : '';
  const why = !S.topo.linux ? 'no Linux NCP host in this network: the FTP client runs there'
    : !lxUp ? `${S.topo.linux.toUpperCase()} is not up: the FTP client runs there (boot it)`
      : !hs.length ? 'no host with an FTP server is up (TENEX: FTPSRV; TOPS-20)' : '';
  const busy = F.busy;
  $('ftp-list').disabled = !!why || busy || !F.host;
  $('ftp-put').disabled = !!why || busy || !F.host;
  if (why && !busy && !F.op) setHTML($('ftp-status'), `<span class="muted">${esc(why)}</span>`);
  ftpFiles();
}
function ftpFiles() {
  const F = S.ftp;
  const box = $('ftp-files');
  if (!F.listing) {
    setHTML(box, '<div class="empty">LIST shows the files of the directory (or of the login directory); click a file to fetch it into the browser. TENEX directories: GUEST, SYSTEM, SUBSYS ...</div>');
    return;
  }
  if (!F.listing.length) {
    setHTML(box, '<div class="empty">(no files)</div>');
    return;
  }
  const rows = F.listing.map((l) => {
    if (l.dir) return `<tr class="dir"><td colspan="2" title="the directory the server listed">${esc(l.text)}</td></tr>`;
    return `<tr><td><button type="button" class="fn" data-ftp="get" data-name="${esc(l.name)}"${F.busy ? ' disabled' : ''} title="RETR ${esc(l.name)}: fetch it into the browser">${esc(l.name)}</button></td><td class="v" title="versions on the server">${esc(l.versions || '')}</td></tr>`;
  });
  setHTML(box, `<table>${rows.join('')}</table>`);
}
// a listing line: "<DIR>" (TENEX), "PS:<DIR>" (TOPS-20), else a file:
// NAME.EXT;VERSIONS (TENEX: 5,4,3) or NAME.EXT.GENERATION (TOPS-20)
function ftpParse(lines) {
  return lines.filter((l) => l.trim()).map((l) => {
    const t = l.trim();
    if (/^([A-Z0-9-]+:)?<[^>]*>$/i.test(t)) return { dir: true, text: t };
    let m = /^(\S+?);(\S+)$/.exec(t);
    if (m) return { name: m[1], versions: m[2] };
    m = /^(\S+\.\S*)\.(\d+)$/.exec(t);
    if (m) return { name: m[1], versions: m[2] };
    return { name: t.split(/\s+/)[0], versions: t.split(/\s+/).slice(1).join(' ') };
  });
}
function ftpDialogue(o) {
  const pre = $('ftp-pre');
  $('ftp-log-what').textContent = o ? `· ${o.op} on ${o.host}, ${o.state}` : '';
  if (!o) { pre.textContent = ''; return; }
  const html = o.lines.map((l) => {
    const c = l.startsWith('> ') ? 'snd' : /^< [45]\d\d/.test(l) || /^ftp: (the server|timed|NCP)/.test(l) ? 'err' : /^ftp: /.test(l) ? 'note' : '';
    return c ? `<span class="${c}">${esc(l)}</span>` : esc(l);
  }).join('\n');
  if (pre._html !== html) {
    const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4;
    pre.innerHTML = html;
    pre._html = html;
    if (stick) pre.scrollTop = pre.scrollHeight;
  }
}
function ftpStatus(cls, text) {
  setHTML($('ftp-status'), `<span class="${cls}">${esc(text)}</span>`);
}
async function ftpRun(op, extra) {
  const F = S.ftp;
  if (F.busy || !F.host) return null;
  ftpKeep();
  const h = topoNode(F.host);
  // another directory: the server lists and fetches <DIR>NAME (no CWD)
  const dir = $('ftp-dir').value.trim();
  const mode = (document.querySelector('input[name="ftp-mode"]:checked') || {}).value || 'text';
  const body = Object.assign({ node: F.host, op, user: $('ftp-user').value.trim(), password: $('ftp-pass').value,
    account: $('ftp-acct').value.trim(), directory: dir, mode }, extra || {});
  F.busy = true;
  drawFtp();
  const what = op === 'list' ? `LIST${dir ? ' of ' + dir : ''}` : op === 'get' ? `RETR ${extra.name}${mode === 'binary' ? ' (36-bit)' : ''}` : `STOR ${extra.name}`;
  ftpStatus('run', `${what} on ${h ? h.name : F.host}: connecting…`);
  let o = null;
  try {
    const r = await api('POST', '/api/ftp', body);
    for (;;) {
      o = await api('GET', r.url);
      F.op = o;
      ftpDialogue(o);
      if (o.state !== 'running') break;
      ftpStatus('run', `${what} on ${o.host}: ${Math.round(o.seconds)} s · ${o.lines.length ? o.lines[o.lines.length - 1] : 'connecting…'}`);
      await sleep(700);
    }
    if (o.state === 'done') {
      if (op === 'list') {
        F.listing = ftpParse(o.result.listing || []);
        F.listDir = dir;
        const n = F.listing.filter((l) => !l.dir).length;
        ftpStatus('ok', `${o.host}: ${n} file${n === 1 ? '' : 's'}${dir ? ' in ' + dir : ''} (${Math.round(o.seconds)} s)`);
      } else if (op === 'get' && o.file) {
        const res = await fetch(o.file.url, { headers: { 'X-Arpa-Token': TOKEN } });
        if (!res.ok) throw new Error('fetching the file: ' + res.status);
        const blob = await res.blob();
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = o.file.name + (o.file.mode === 'binary' ? '.36bit' : '');
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 60000);
        S.ftp.lastFile = { name: a.download, size: o.file.size, mode: o.file.mode };
        ftpStatus('ok', `${o.host}: ${extra.name}, ${o.file.size} octets${o.file.mode === 'binary' ? ' (36-bit words, 9 octets per 2)' : ''} → your downloads as ${a.download}`);
      } else {
        ftpStatus('ok', `${o.host}: ${extra.name} stored (${o.result.octets !== undefined ? o.result.octets + ' octets, ' : ''}${Math.round(o.seconds)} s)`);
      }
    } else {
      ftpStatus('bad', `${what} on ${o.host} failed: ${o.error || 'see the dialogue'}`);
      $('ftp-log').open = true;
    }
  } catch (e) {
    ftpStatus('bad', `${what}: ${e.message}`);
  } finally {
    F.busy = false;
    drawFtp();
  }
  return o;
}
function setupFtp() {
  $('ftp-host').addEventListener('change', (e) => { ftpPick(e.target.value); drawFtp(); });
  $('ftp-list').addEventListener('click', () => ftpRun('list'));
  $('ftp-dir').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); ftpRun('list'); } });
  $('ftp-files').addEventListener('click', (e) => {
    const b = e.target.closest('[data-name]');
    if (b && !b.disabled) ftpRun('get', { name: b.dataset.name });
  });
  $('ftp-file').addEventListener('change', () => {
    const f = $('ftp-file').files[0];
    if (f && !$('ftp-upname').value) $('ftp-upname').value = f.name.toUpperCase().replace(/[^A-Z0-9.-]/g, '-').slice(0, 39);
  });
  $('ftp-put').addEventListener('click', async () => {
    const f = $('ftp-file').files[0];
    const name = $('ftp-upname').value.trim();
    if (!f) { ftpStatus('bad', 'choose a local text file first'); return; }
    if (!name) { ftpStatus('bad', 'the name on the server?'); return; }
    if (f.size > 512 * 1024) { ftpStatus('bad', 'at most 512 KB from the page'); return; }
    const data = await f.text();
    const o = await ftpRun('put', { name, data });
    if (o && o.state === 'done') {
      // the new file in the list
      const keep = $('ftp-status').innerHTML;
      await ftpRun('list');
      setHTML($('ftp-status'), keep);
    }
  });
}

const history = [];
let histPos = 0;
function setupCommands() {
  $('profile-sel').addEventListener('change', (e) => switchProfile(e.target.value));
  $('cmd').addEventListener('submit', async (e) => {
    e.preventDefault();
    const line = $('cmd-in').value.trim();
    if (!line) return;
    history.push(line);
    histPos = history.length;
    $('cmd-in').value = '';
    if (/^down\s+all$/i.test(line)) { downAll(); return; }
    try {
      const r = await api('POST', '/api/command', { line });
      cmdResult(r.message, r.ok);
      await refresh();
      if (r.select) select(r.select);
      if (r.term) openTab(r.term, true);
      if (r.job && /test/.test(line)) { showTab('jobs'); S.jobOpen = r.job; }
    } catch (err) {
      cmdResult(err.message, false);
    }
  });
  $('cmd-in').addEventListener('keydown', (e) => {
    if (e.key === 'ArrowUp' && histPos > 0) { histPos--; $('cmd-in').value = history[histPos]; e.preventDefault(); }
    if (e.key === 'ArrowDown') { histPos = Math.min(history.length, histPos + 1); $('cmd-in').value = history[histPos] || ''; e.preventDefault(); }
  });
  $('btn-upall').onclick = upAll;
  $('btn-downall').onclick = downAll;
  $('btn-test').onclick = runTest;
  $('host-table').addEventListener('click', (e) => {
    const r = e.target.closest('tr[data-id]');
    if (r) select(r.dataset.id);
  });
  $('sel-body').addEventListener('click', (e) => {
    const b = e.target.closest('[data-act]');
    if (b && !b.disabled) nodeAction(b.dataset.act);
  });
  document.querySelectorAll('#p-tab .tab').forEach((b) => b.addEventListener('click', () => showTab(b.dataset.tab)));
  $('tab-jobs').addEventListener('click', (e) => {
    const h = e.target.closest('[data-job]');
    if (h) { S.jobOpen = h.dataset.job; S.jobStick = true; drawJobs(); }
  });
}

// =====================================================================
// Polling

async function loadTopology() {
  S.topo = await api('GET', '/api/topology');
  try {
    S.profiles = await api('GET', '/api/profiles');
  } catch (e) { S.profiles = null; }
  drawProfiles();
  loadLayout();
  updateLogNodes();
}

// --- profiles: which configuration is current, and the switch
function drawProfiles() {
  const sel = $('profile-sel');
  const P = S.profiles;
  if (!P) { $('profile').hidden = true; return; }
  $('profile').hidden = false;
  const opts = P.profiles.map((p) => `<option value="${esc(p.name)}"${p.current ? ' selected' : ''}${p.missing.length ? ' disabled' : ''} title="${esc((p.description || '') + ' — ' + p.files.join(' + '))}">${esc(p.name)}${p.missing.length ? ' (files missing)' : ''}</option>`);
  if (!P.current) opts.unshift(`<option value="" selected>${P.arpa_network ? 'ARPA_NETWORK' : '—'}</option>`);
  sel.innerHTML = opts.join('');
  sel.disabled = !!P.arpa_network;
  const cur = P.profiles.find((p) => p.current);
  $('profile').title = P.arpa_network
    ? `this web server was started with ARPA_NETWORK=${P.arpa_network}: it overrides the profiles`
    : `profile ${P.current} (${P.how}): ${cur ? cur.description + ' — ' : ''}${P.files.join(' + ')}. Choosing another one switches the CLI and this page (arpa use NAME).`;
}

async function switchProfile(name) {
  const P = S.profiles;
  if (!P || !name || name === P.current) return;
  try {
    const r = await api('POST', '/api/profile', { name });
    cmdResult(`job ${r.job}: arpa use ${name}`, true);
  } catch (e) {
    if (e.status === 409 && e.conflicts && e.conflicts.length) {
      const ok = await confirmBox(`Switch to profile ${name}?`,
        `These run now and are not the same in ${name}:\n\n${e.conflicts.map((c) => c.id + ': ' + c.why).join('\n')}\n\nHALT AND SWITCH halts them properly first (the others go on running).`,
        'HALT AND SWITCH');
      if (ok) {
        try {
          const r = await api('POST', '/api/profile', { name, down: true });
          cmdResult(`job ${r.job}: arpa use ${name} --down`, true);
        } catch (e2) { cmdResult(e2.message, false); }
      }
    } else {
      cmdResult(e.message, false);
    }
  }
  drawProfiles();          // back to the current one until the switch is done
  refresh();
}

let refreshing = null;
async function refresh() {
  if (refreshing) return refreshing;
  refreshing = (async () => {
    try {
      const st = await api('GET', '/api/state');
      if (!S.topo || st.topology_version !== S.topo.version) await loadTopology();
      S.st = st;
      S.lastOk = Date.now();
      const live = $('live');
      if (!st.status) {
        live.textContent = 'first look…';
        live.className = 'live';
      } else {
        live.textContent = `status ${st.status.time.slice(11)}`;
        live.className = 'live' + (st.status_age > 30 ? ' bad' : '');
        live.title = `the status was judged ${st.status_age} s ago (took ${st.status_took} s)${st.status_error ? '; ' + st.status_error : ''}`;
      }
      if (S.sel && !topoNode(S.sel)) S.sel = null;
      if (!S.sel && st.status) {
        // something sensible to start with: the first host that runs, else the first IMP
        const h = st.status.hosts.find((n) => n.pid) || st.status.imps.find((n) => n.config === 'active');
        if (h) { S.sel = h.id; }
      }
      drawAll();
      if (S.term === null && S.sel) {
        const con = consoleOf(S.sel);
        if (con) openTab(con.id, false);
      }
    } catch (e) {
      const live = $('live');
      live.textContent = 'no server';
      live.className = 'live bad';
      live.title = e.message;
    } finally {
      refreshing = null;
    }
  })();
  return refreshing;
}

async function stateLoop() {
  for (;;) {
    await refresh();
    const busy = S.st && S.st.busy && Object.keys(S.st.busy).length;
    await sleep(busy ? 1200 : 2500);
  }
}

function main() {
  renderScreen();
  setupPanels();
  setupGraph();
  setupTerminal();
  setupLog();
  setupCommands();
  setupFtp();
  stateLoop();
  impLoop();
  logLoop();
  jobLoop();
  setInterval(() => { if (S.lastOk && Date.now() - S.lastOk > 15000) { $('live').textContent = 'no server'; $('live').className = 'live bad'; } }, 3000);
}
main();
