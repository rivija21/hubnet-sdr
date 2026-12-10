"use strict";
// r7.1: Snakes & Ladders table. The radio process is authoritative (it runs
// bpsk_game.py); this file only draws its snapshots and animates the moves it
// reports. In demo mode (no radio process) a small local engine stands in.
(function(){
const B = window.BPSK;
if(!B) return;
const esc = B.esc;
const $ = id => document.getElementById(id);
const NS = 'http://www.w3.org/2000/svg';

const DEF_LADDERS = {3:22, 8:30, 21:42, 28:55, 36:57, 50:69, 71:92, 80:99};
const DEF_SNAKES = {17:4, 32:10, 48:26, 62:18, 75:56, 88:67, 95:74, 97:78};
const COLORS = ['#c0392b', '#2271b3', '#e0a100', '#2e8b57', '#8e44ad', '#e67e22'];

// Board geometry (SVG units): wooden frame, 10 x 10 squares, start dock.
const F = 34, SQ = 93.2, W = F * 2 + SQ * 10, DOCK = 92, H = W + DOCK;

const G = {
  snap: null, open: false, seen: null, demo: false, muted: false,
  disp: {},            // addr -> displayed square (0 = dock)
  queue: [], busy: false, lastDie: null, lastBy: null,
  snakes: DEF_SNAKES, ladders: DEF_LADDERS, curves: {}
};
try{ G.muted = localStorage.getItem('bpsk.mute') === '1'; }catch(e){}

// ------------------------------------------------------------- geometry
function sqXY(n){
  if(n <= 0) return null;
  const r = Math.floor((n - 1) / 10), k = (n - 1) % 10;
  const c = r % 2 === 0 ? k : 9 - k;
  return [F + c * SQ + SQ / 2, F + (9 - r) * SQ + SQ / 2];
}
function dockXY(i, n){
  const span = Math.min(n, 6), w = 120;
  const x0 = W / 2 - (span - 1) * w / 2;
  return [x0 + i * w, W + DOCK / 2 + 4];
}
function bez(p0, p1, p2, p3, t){
  const u = 1 - t;
  return [u*u*u*p0[0] + 3*u*u*t*p1[0] + 3*u*t*t*p2[0] + t*t*t*p3[0],
          u*u*u*p0[1] + 3*u*u*t*p1[1] + 3*u*t*t*p2[1] + t*t*t*p3[1]];
}
function snakeCurve(head, tail, i){
  const h = sqXY(head), t = sqXY(tail);
  const dx = t[0] - h[0], dy = t[1] - h[1], len = Math.hypot(dx, dy);
  const px = -dy / len, py = dx / len, amp = Math.min(150, len * 0.32) * (i % 2 ? 1 : -1);
  const c1 = [h[0] + dx * 0.3 + px * amp, h[1] + dy * 0.3 + py * amp];
  const c2 = [h[0] + dx * 0.7 - px * amp, h[1] + dy * 0.7 - py * amp];
  return [h, c1, c2, t];
}
function curveLen(c){
  let L = 0, prev = c[0];
  for(let i = 1; i <= 64; i++){
    const p = bez(c[0], c[1], c[2], c[3], i / 64);
    L += Math.hypot(p[0] - prev[0], p[1] - prev[1]); prev = p;
  }
  return L;
}
function el(tag, attrs, parent){
  const e = document.createElementNS(NS, tag);
  for(const k in attrs) e.setAttribute(k, attrs[k]);
  if(parent) parent.appendChild(e);
  return e;
}

// ------------------------------------------------------------------ board
const SNAKE_COLORS = [['#3f8f3a', '#9ccc5a'], ['#b8322a', '#f08a5d'], ['#6c3fa0', '#b48ce0'],
                      ['#c77d12', '#f5c450'], ['#1f7a7a', '#6fd0c4'], ['#8a2d5c', '#e07aa8'],
                      ['#2f5f9e', '#7fb0f0'], ['#5b6b1f', '#b5c95a']];
const TILE = ['#e9b44c', '#d8735b', '#7fb3a3', '#86a8cf'];

function drawBoard(svg){
  svg.innerHTML = '';
  svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  const defs = el('defs', {}, svg);
  const wood = el('linearGradient', {id:'gWood', x1:'0', y1:'0', x2:'1', y2:'1'}, defs);
  el('stop', {offset:'0', 'stop-color':'#8a5a2e'}, wood);
  el('stop', {offset:'.5', 'stop-color':'#b07a43'}, wood);
  el('stop', {offset:'1', 'stop-color':'#6f4422'}, wood);
  const grain = el('pattern', {id:'gGrain', width:'60', height:'12', patternUnits:'userSpaceOnUse'}, defs);
  el('path', {d:'M0 6 Q15 2 30 6 T60 6', stroke:'rgba(60,30,10,.18)', 'stroke-width':'2', fill:'none'}, grain);
  const paper = el('radialGradient', {id:'gPaper', cx:'.5', cy:'.45', r:'.75'}, defs);
  el('stop', {offset:'0', 'stop-color':'#fff8e6'}, paper);
  el('stop', {offset:'1', 'stop-color':'#f1e2bd'}, paper);
  const shadow = el('filter', {id:'gShadow', x:'-20%', y:'-20%', width:'140%', height:'140%'}, defs);
  el('feDropShadow', {dx:'3', dy:'5', stdDeviation:'4', 'flood-color':'#3a2410', 'flood-opacity':'.35'}, shadow);
  COLORS.forEach((c, i) => {
    const g = el('radialGradient', {id:'gTok' + i, cx:'.35', cy:'.3', r:'.75'}, defs);
    el('stop', {offset:'0', 'stop-color':'#ffffff', 'stop-opacity':'.85'}, g);
    el('stop', {offset:'.25', 'stop-color':c}, g);
    el('stop', {offset:'1', 'stop-color':c, 'stop-opacity':'1'}, g);
  });

  // frame + dock
  el('rect', {x:0, y:0, width:W, height:H, rx:26, fill:'url(#gWood)'}, svg);
  el('rect', {x:0, y:0, width:W, height:H, rx:26, fill:'url(#gGrain)', opacity:.9}, svg);
  el('rect', {x:F - 6, y:F - 6, width:SQ * 10 + 12, height:SQ * 10 + 12, rx:8,
              fill:'none', stroke:'#4a2c14', 'stroke-width':4}, svg);
  el('rect', {x:F, y:F, width:SQ * 10, height:SQ * 10, fill:'url(#gPaper)'}, svg);
  const dock = el('rect', {x:F, y:W - 4, width:SQ * 10, height:DOCK - 22, rx:14,
                           fill:'rgba(255,240,210,.18)', stroke:'rgba(40,20,5,.35)',
                           'stroke-width':2, 'stroke-dasharray':'8 7'}, svg);
  const dl = el('text', {x:F + 18, y:W + DOCK / 2 - 2, class:'g-docklabel'}, svg);
  dl.textContent = 'START';

  // squares
  const sq = el('g', {}, svg);
  for(let n = 1; n <= 100; n++){
    const r = Math.floor((n - 1) / 10), k = (n - 1) % 10;
    const c = r % 2 === 0 ? k : 9 - k;
    const x = F + c * SQ, y = F + (9 - r) * SQ;
    const fill = (r + c) % 2 === 0 ? 'rgba(255,250,235,0)' : TILE[(n * 3 + r) % 4];
    el('rect', {x:x, y:y, width:SQ, height:SQ, fill:fill, opacity:(r + c) % 2 ? .78 : 1,
                stroke:'rgba(90,60,20,.22)', 'stroke-width':1.2}, sq);
    const t = el('text', {x:x + 9, y:y + 24, class:'g-num' + (n === 100 ? ' fin' : '')}, sq);
    t.textContent = n;
  }
  const star = sqXY(100);
  const fin = el('text', {x:star[0], y:star[1] + 22, class:'g-finish'}, svg);
  fin.textContent = '★ HOME';

  // ladders (drawn under the snakes)
  const lad = el('g', {filter:'url(#gShadow)'}, svg);
  Object.keys(G.ladders).forEach(a => {
    const s = sqXY(+a), e = sqXY(+G.ladders[a]);
    const dx = e[0] - s[0], dy = e[1] - s[1], L = Math.hypot(dx, dy);
    const ux = dx / L, uy = dy / L, px = -uy * 15, py = ux * 15;
    const s0 = [s[0] - ux * 14, s[1] - uy * 14], e0 = [e[0] + ux * 14, e[1] + uy * 14];
    for(let i = 26; i < L + 10; i += 30){
      const cx = s0[0] + ux * i, cy = s0[1] + uy * i;
      el('line', {x1:cx - px, y1:cy - py, x2:cx + px, y2:cy + py, stroke:'#c99555',
                  'stroke-width':6, 'stroke-linecap':'round'}, lad);
    }
    [1, -1].forEach(sg => {
      el('line', {x1:s0[0] + px * sg, y1:s0[1] + py * sg, x2:e0[0] + px * sg, y2:e0[1] + py * sg,
                  stroke:'#7a4a22', 'stroke-width':8, 'stroke-linecap':'round'}, lad);
      el('line', {x1:s0[0] + px * sg - 1.5, y1:s0[1] + py * sg - 1.5, x2:e0[0] + px * sg - 1.5,
                  y2:e0[1] + py * sg - 1.5, stroke:'rgba(255,220,170,.45)', 'stroke-width':2,
                  'stroke-linecap':'round'}, lad);
    });
  });

  // snakes
  const sn = el('g', {filter:'url(#gShadow)'}, svg);
  G.curves = {};
  Object.keys(G.snakes).sort((a, b) => a - b).forEach((h, i) => {
    const c = snakeCurve(+h, +G.snakes[h], i);
    G.curves[h] = c;
    const d = 'M' + c[0][0] + ' ' + c[0][1] + ' C' + c[1][0] + ' ' + c[1][1] + ' ' +
              c[2][0] + ' ' + c[2][1] + ' ' + c[3][0] + ' ' + c[3][1];
    const L = curveLen(c);
    const col = SNAKE_COLORS[i % SNAKE_COLORS.length];
    const gid = 'gSnake' + i;
    const lg = el('linearGradient', {id:gid, gradientUnits:'userSpaceOnUse', x1:c[0][0], y1:c[0][1],
                                     x2:c[3][0], y2:c[3][1]}, svg.querySelector('defs'));
    el('stop', {offset:'0', 'stop-color':col[0]}, lg);
    el('stop', {offset:'1', 'stop-color':col[1]}, lg);
    el('path', {d:d, stroke:'url(#' + gid + ')', 'stroke-width':10, fill:'none',
                'stroke-linecap':'round'}, sn);                       // the thin tail
    el('path', {d:d, stroke:'url(#' + gid + ')', 'stroke-width':22, fill:'none',
                'stroke-linecap':'round', 'stroke-dasharray':(L * 0.55) + ' ' + L}, sn);
    el('path', {d:d, stroke:'url(#' + gid + ')', 'stroke-width':16, fill:'none',
                'stroke-linecap':'round', 'stroke-dasharray':(L * 0.8) + ' ' + L}, sn);
    el('path', {d:d, stroke:'rgba(0,0,0,.28)', 'stroke-width':14, fill:'none',
                'stroke-dasharray':'5 13', 'stroke-dashoffset':'-8',
                'stroke-linecap':'round'}, sn);                       // bands
    el('path', {d:d, stroke:'rgba(255,255,255,.35)', 'stroke-width':3.5, fill:'none',
                'stroke-dasharray':(L * 0.82) + ' ' + L, transform:'translate(-3 -3)'}, sn);
    // head, oriented along the body
    const p1 = bez(c[0], c[1], c[2], c[3], 0.04);
    const ang = Math.atan2(c[0][1] - p1[1], c[0][0] - p1[0]) * 180 / Math.PI;
    const head = el('g', {transform:'translate(' + c[0][0] + ' ' + c[0][1] + ') rotate(' + ang + ')'}, sn);
    el('path', {d:'M18 0 L32 -5 M18 0 L32 5 M10 0 L18 0', stroke:'#d0233a',
                'stroke-width':2.5, fill:'none', 'stroke-linecap':'round'}, head);
    el('ellipse', {cx:0, cy:0, rx:20, ry:15, fill:col[0], stroke:'rgba(0,0,0,.25)', 'stroke-width':1.5}, head);
    el('ellipse', {cx:-4, cy:-4, rx:9, ry:4, fill:'rgba(255,255,255,.25)'}, head);
    [-7, 7].forEach(y => {
      el('circle', {cx:7, cy:y, r:5, fill:'#fffbe8'}, head);
      el('circle', {cx:8.5, cy:y, r:2.4, fill:'#111'}, head);
    });
  });
  el('g', {class:'g-toks'}, svg);
}

// ----------------------------------------------------------------- tokens
function players(){ return (G.snap && G.snap.players) || []; }

function tokenSpot(addr, sqn){
  const ps = players();
  if(!sqn){
    const idx = ps.findIndex(p => p.addr === addr);
    return dockXY(Math.max(0, idx), ps.length);
  }
  const here = ps.filter(p => (G.disp[p.addr] || 0) === sqn).map(p => p.addr);
  const k = Math.max(0, here.indexOf(addr)), n = Math.max(1, here.length);
  const c = sqXY(sqn);
  if(n === 1) return c;
  const a = (k / n) * Math.PI * 2 - Math.PI / 2, r = 19;
  return [c[0] + Math.cos(a) * r, c[1] + Math.sin(a) * r];
}

function syncTokens(svg){
  const layer = svg.querySelector('.g-toks');
  if(!layer) return;
  const ps = players();
  const want = new Set(ps.map(p => String(p.addr)));
  layer.querySelectorAll('.g-tok').forEach(t => { if(!want.has(t.dataset.addr)) t.remove(); });
  ps.forEach((p, i) => {
    let t = layer.querySelector('.g-tok[data-addr="' + p.addr + '"]');
    if(!t){
      t = el('g', {class:'g-tok', 'data-addr':p.addr}, layer);
      el('ellipse', {cx:3, cy:22, rx:17, ry:6, fill:'rgba(0,0,0,.28)'}, t);
      el('circle', {cx:0, cy:0, r:21, fill:'url(#gTok' + (i % COLORS.length) + ')',
                    stroke:'#fff', 'stroke-width':3.5}, t);
      const tx = el('text', {x:0, y:6, class:'g-tokt'}, t);
      tx.textContent = initials(p.nick);
    }
    if(G.disp[p.addr] == null) G.disp[p.addr] = p.pos || 0;
  });
  if(!G.busy) placeAll(svg);
}
function initials(n){
  return String(n || '?').trim().split(/\s+/).slice(0, 2).map(w => w[0] ? w[0].toUpperCase() : '').join('') || '?';
}
function placeAll(svg){
  players().forEach(p => {
    const t = svg.querySelector('.g-tok[data-addr="' + p.addr + '"]');
    if(t){
      const xy = tokenSpot(p.addr, G.disp[p.addr] || 0);
      t.setAttribute('transform', 'translate(' + xy[0] + ' ' + xy[1] + ')');
    }
  });
}

// ------------------------------------------------------------------ sound
let actx = null;
function audio(){
  if(G.muted) return null;
  try{
    if(!actx) actx = new (window.AudioContext || window.webkitAudioContext)();
    if(actx.state === 'suspended') actx.resume();
  }catch(e){ return null; }
  return actx;
}
function tone(f0, f1, dur, type, vol, delay){
  const a = audio(); if(!a) return;
  const t = a.currentTime + (delay || 0);
  const o = a.createOscillator(), g = a.createGain();
  o.type = type || 'sine';
  o.frequency.setValueAtTime(f0, t);
  if(f1) o.frequency.exponentialRampToValueAtTime(f1, t + dur);
  g.gain.setValueAtTime(0.0001, t);
  g.gain.exponentialRampToValueAtTime(vol || 0.12, t + 0.01);
  g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
  o.connect(g).connect(a.destination);
  o.start(t); o.stop(t + dur + 0.02);
}
function rattle(){
  const a = audio(); if(!a) return;
  for(let i = 0; i < 7; i++){
    const t = a.currentTime + i * 0.065 + Math.random() * 0.02;
    const len = Math.floor(a.sampleRate * 0.03);
    const buf = a.createBuffer(1, len, a.sampleRate), d = buf.getChannelData(0);
    for(let j = 0; j < len; j++) d[j] = (Math.random() * 2 - 1) * Math.pow(1 - j / len, 3);
    const s = a.createBufferSource(), g = a.createGain(), f = a.createBiquadFilter();
    f.type = 'bandpass'; f.frequency.value = 1800 + Math.random() * 1500;
    g.gain.value = 0.35;
    s.buffer = buf; s.connect(f).connect(g).connect(a.destination); s.start(t);
  }
}
const SFX = {
  hop: () => tone(520 + Math.random() * 80, 760, 0.07, 'triangle', 0.08),
  ladder: () => [523, 659, 784, 1047].forEach((f, i) => tone(f, 0, 0.16, 'triangle', 0.1, i * 0.09)),
  snake: () => { tone(700, 120, 0.9, 'sawtooth', 0.05); tone(350, 60, 0.9, 'sine', 0.08); },
  win: () => [523, 659, 784, 1047, 784, 1047].forEach((f, i) => tone(f, 0, 0.22, 'square', 0.06, i * 0.13)),
  bounce: () => tone(300, 200, 0.12, 'triangle', 0.08),
  turn: () => { tone(880, 0, 0.09, 'sine', 0.07); tone(1175, 0, 0.12, 'sine', 0.07, 0.1); }
};

// -------------------------------------------------------------- animation
const sleep = ms => new Promise(r => setTimeout(r, ms));
function anim(dur, fn){
  return new Promise(res => {
    const t0 = performance.now();
    const step = now => {
      const t = Math.min(1, (now - t0) / dur);
      fn(t);
      if(t < 1) requestAnimationFrame(step); else res();
    };
    requestAnimationFrame(step);
  });
}
const ease = t => t < .5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;

async function moveToken(svg, addr, mv, speed){
  const t = svg.querySelector('.g-tok[data-addr="' + addr + '"]');
  if(!t){ G.disp[addr] = mv.to; return; }
  const setXY = xy => t.setAttribute('transform', 'translate(' + xy[0] + ' ' + xy[1] + ')');
  layerTop(t);
  let cur = tokenSpot(addr, G.disp[addr] || 0);
  for(const sqn of mv.path){
    const nxt = sqXY(sqn);
    const a = cur;
    await anim(170 / speed, k => {
      const e = ease(k);
      setXY([a[0] + (nxt[0] - a[0]) * e, a[1] + (nxt[1] - a[1]) * e - Math.sin(Math.PI * k) * 26]);
    });
    if(sqn === 100 && mv.bounce) SFX.bounce(); else SFX.hop();
    cur = nxt;
    G.disp[addr] = sqn;
  }
  if(mv.via === 'ladder'){
    SFX.ladder();
    const a = cur, b = sqXY(mv.to);
    await sleep(120 / speed);
    await anim(750 / speed, k => { const e = ease(k); setXY([a[0] + (b[0] - a[0]) * e, a[1] + (b[1] - a[1]) * e]); });
  } else if(mv.via === 'snake'){
    SFX.snake();
    const c = G.curves[String(mv.land)];
    await sleep(140 / speed);
    if(c) await anim(1100 / speed, k => setXY(bez(c[0], c[1], c[2], c[3], ease(k))));
  }
  G.disp[addr] = mv.to;
  placeAll(svg);
}
function layerTop(t){ t.parentNode.appendChild(t); }

function dieFace(n){
  const pips = {1:[5], 2:[1,9], 3:[1,5,9], 4:[1,3,7,9], 5:[1,3,5,7,9], 6:[1,3,4,6,7,9]}[n] || [];
  let h = '';
  for(let i = 1; i <= 9; i++) h += '<i' + (pips.includes(i) ? ' class="on"' : '') + '></i>';
  return h;
}
async function rollDie(n, speed){
  const d = $('gDie');
  if(!d) return;
  rattle();
  d.classList.remove('tumble'); void d.offsetWidth; d.classList.add('tumble');
  const end = performance.now() + 620 / speed;
  while(performance.now() < end){
    d.innerHTML = dieFace(1 + Math.floor(Math.random() * 6));
    await sleep(70);
  }
  d.innerHTML = dieFace(n);
}

async function runQueue(){
  if(G.busy) return;
  G.busy = true;
  const svg = $('gSvg');
  while(G.queue.length){
    const mv = G.queue.shift();
    const speed = G.open ? (G.queue.length > 2 ? 3 : 1) : 50;
    if(G.open && svg){
      G.lastDie = mv.die; G.lastBy = mv.addr;
      renderSide();
      await rollDie(mv.die, speed);
      await moveToken(svg, mv.addr, mv, speed);
      if(mv.win){ SFX.win(); confetti(); }
      await sleep(160 / speed);
    } else {
      G.disp[mv.addr] = mv.to;
    }
  }
  G.busy = false;
  // settle on the authoritative positions
  players().forEach(p => { G.disp[p.addr] = p.pos || 0; });
  if(svg) placeAll(svg);
  renderSide();
  if(G.snap && G.snap.can_roll && G.open) SFX.turn();
}

// --------------------------------------------------------------- confetti
function confetti(){
  const cv = $('gConfetti');
  if(!cv) return;
  const r = cv.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  cv.width = r.width * dpr; cv.height = r.height * dpr;
  const ctx = cv.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const cols = COLORS.concat(['#ffffff', '#ffd75e']);
  const parts = [];
  for(let i = 0; i < 180; i++){
    parts.push({x: r.width / 2 + (Math.random() - .5) * 80, y: r.height * .45,
      vx: (Math.random() - .5) * 13, vy: -Math.random() * 13 - 4, s: 4 + Math.random() * 6,
      a: Math.random() * 6, va: (Math.random() - .5) * .4, c: cols[i % cols.length]});
  }
  const t0 = performance.now();
  const step = now => {
    const t = (now - t0) / 1000;
    ctx.clearRect(0, 0, r.width, r.height);
    parts.forEach(p => {
      p.vy += 0.32; p.x += p.vx; p.y += p.vy; p.a += p.va; p.vx *= .99;
      ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(p.a);
      ctx.globalAlpha = Math.max(0, 1 - t / 3);
      ctx.fillStyle = p.c; ctx.fillRect(-p.s / 2, -p.s / 4, p.s, p.s / 2);
      ctx.restore();
    });
    if(t < 3) requestAnimationFrame(step); else ctx.clearRect(0, 0, r.width, r.height);
  };
  requestAnimationFrame(step);
}

// ------------------------------------------------------------------- shell
function build(){
  const ov = $('gameOv');
  if(!ov || ov.dataset.built) return;
  ov.dataset.built = '1';
  ov.innerHTML =
    '<div class="gwin" role="dialog" aria-label="Snakes and Ladders">' +
      '<div class="ghead">' +
        '<div class="gtitle"><span class="gt1">Snakes <em>&amp;</em> Ladders</span>' +
        '<span class="gt2">a table for everyone on the air &middot; dice nobody can choose</span></div>' +
        '<button class="gbtn ghost" id="gMute" title="Sound on/off"></button>' +
        '<button class="gbtn ghost gx" id="gClose" title="Close (Esc)">&times;</button>' +
      '</div>' +
      '<div class="gbody">' +
        '<div class="gboardwrap"><svg id="gSvg" class="gboard" xmlns="http://www.w3.org/2000/svg"></svg>' +
        '<canvas id="gConfetti" class="gconf"></canvas></div>' +
        '<div class="gside" id="gSide"></div>' +
      '</div>' +
    '</div>';
  ov.addEventListener('click', e => { if(e.target === ov) close(); });
  $('gClose').onclick = close;
  $('gMute').onclick = () => {
    G.muted = !G.muted;
    try{ localStorage.setItem('bpsk.mute', G.muted ? '1' : '0'); }catch(e){}
    muteIcon();
  };
  muteIcon();
  $('gSide').addEventListener('click', e => {
    const b = e.target.closest('[data-act]');
    if(b && !b.disabled) act(b.dataset.act);
  });
  drawBoard($('gSvg'));
}
function muteIcon(){
  const b = $('gMute');
  if(b) b.innerHTML = G.muted
    ? '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="m23 9-6 6M17 9l6 6"/></svg>'
    : '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/></svg>';
}

function open(){
  build();
  G.open = true;
  $('gameOv').classList.add('show');
  $('gameOv').setAttribute('aria-hidden', 'false');
  audio();
  if(G.snap) G.seen = G.snap.gid + ':' + G.snap.phase + ':' + G.snap.t;
  dot();
  const svg = $('gSvg');
  if(G.snap){ players().forEach(p => { if(!G.busy) G.disp[p.addr] = p.pos || 0; }); syncTokens(svg); }
  renderSide();
}
function close(){
  G.open = false;
  const ov = $('gameOv');
  if(ov){ ov.classList.remove('show'); ov.setAttribute('aria-hidden', 'true'); }
}
document.addEventListener('keydown', e => {
  if(!G.open) return;
  if(e.key === 'Escape'){ close(); return; }
  const tag = (e.target && e.target.tagName) || '';
  if((e.key === ' ' || e.code === 'Space') && !/INPUT|TEXTAREA|BUTTON/.test(tag)){
    e.preventDefault();
    if(G.snap && G.snap.can_roll && !G.busy) act('roll');
  }
});

function dot(){
  const d = $('gameDot');
  if(!d) return;
  const s = G.snap;
  const live = s && ['lobby', 'reveal', 'play'].includes(s.phase);
  const key = s ? s.gid + ':' + s.phase + ':' + s.t : null;
  d.className = 'gamedot' + (live ? ' on' : '') + (live && !G.open && key !== G.seen ? ' new' : '') +
                (s && s.can_roll ? ' turn' : '');
}

function act(kind){
  if(G.demo) return demoAct(kind);
  audio();
  B.post('/api/game', JSON.stringify({action: kind}), {'Content-Type':'application/json'})
    .catch(() => B.localNote('game action failed - is the radio process running?'));
  if(kind === 'roll'){ const b = $('gRoll'); if(b) b.disabled = true; }
}

// ---------------------------------------------------------------- sidebar
function nameOf(addr){
  const p = players().find(x => x.addr === addr);
  return p ? p.nick : B.peerNick(addr);
}
function colorOf(addr){
  const p = players().find(x => x.addr === addr);
  return p ? p.color : '#999';
}
function renderSide(){
  const box = $('gSide');
  if(!box) return;
  const s = G.snap;
  let h = '';
  if(!s || s.phase === 'cancelled'){
    h += '<div class="gstatus"><b>No table yet</b><span>Open one and everyone on the air can join. ' +
         '1 to 6 players.</span></div>' +
         '<button class="gbtn big" data-act="new">Open a table</button>';
  } else {
    const me = s.me;
    let head = '', sub = '';
    if(s.phase === 'lobby'){ head = 'Table open'; sub = s.creator_name + ' is gathering players'; }
    else if(s.phase === 'reveal'){ head = 'Shuffling the dice…'; sub = 'every player adds a secret (commit → reveal)'; }
    else if(s.phase === 'play'){
      head = s.turn === me ? 'Your turn' : nameOf(s.turn) + '’s turn';
      sub = 'roll ' + (s.t + 1);
    } else if(s.phase === 'over'){
      head = (s.winner === me ? 'You won!' : s.winner_name + ' won!');
      sub = 'after ' + s.t + ' rolls';
    } else if(s.phase === 'void'){
      head = 'Game void';
      sub = 'a fairness check failed (below) - open a new table';
    }
    h += '<div class="gstatus' + (s.phase === 'over' ? ' won' : '') + '"><b>' + esc(head) + '</b><span>' + esc(sub) + '</span></div>';
    h += '<div class="gplayers">' + players().map(p =>
      '<div class="gp' + (s.turn === p.addr && s.phase === 'play' ? ' turn' : '') +
      (s.winner === p.addr ? ' win' : '') + '">' +
      '<i class="gsw" style="background:' + esc(p.color) + '"></i>' +
      '<span class="gpn">' + esc(p.nick) + (p.addr === me ? ' <small>you</small>' : '') + '</span>' +
      '<span class="gpos">' + (p.pos ? '▣ ' + p.pos : 'start') + '</span>' +
      '<i class="gon' + (p.online ? ' on' : '') + '" title="' + (p.online ? 'on the air' : 'not heard') + '"></i></div>'
    ).join('') + '</div>';
    if(s.phase === 'lobby'){
      if(s.can_join) h += '<button class="gbtn big" data-act="join">Join the table</button>';
      if(s.can_start) h += '<button class="gbtn big" data-act="start"' + (players().length ? '' : ' disabled') +
                           '>Start with ' + players().length + ' player' + (players().length === 1 ? '' : 's') + '</button>';
      if(!s.can_join && !s.can_start) h += '<div class="gwait">waiting for ' + esc(s.creator_name) + ' to start…</div>';
    }
    if(s.phase === 'play' || s.phase === 'over' || s.phase === 'reveal'){
      const by = G.lastBy != null ? nameOf(G.lastBy) : '';
      h += '<div class="gdiebox"><div class="die" id="gDie">' + dieFace(G.lastDie || 1) + '</div>' +
           '<div class="gdiel">' + (G.lastDie ? esc(by) + ' rolled <b>' + G.lastDie + '</b>' : 'the die') + '</div></div>';
    }
    if(s.phase === 'play'){
      h += '<button class="gbtn roll" id="gRoll" data-act="roll"' + (s.can_roll && !G.busy ? '' : ' disabled') + '>' +
           (s.can_roll ? 'Roll the die <small>space</small>' : 'Waiting for ' + esc(nameOf(s.turn))) + '</button>';
      if(!s.can_roll && s.auto_in != null) h += '<div class="gwait" id="gAuto" data-t="' + (Date.now() + s.auto_in * 1000) +
           '">if ' + esc(nameOf(s.turn)) + ' is away, the table rolls for them</div>';
    }
    if(s.phase === 'over' || s.phase === 'void') h += '<button class="gbtn big" data-act="new">New table</button>';
    if(s.can_cancel) h += '<button class="gbtn ghost small" data-act="cancel">Close the table</button>';
    const moves = (s.moves || []).slice().reverse();
    if(moves.length){
      h += '<div class="glog">' + moves.map(m =>
        '<div><i class="gsw" style="background:' + esc(colorOf(m.addr)) + '"></i>' +
        esc(nameOf(m.addr)) + ' <b>' + m.die + '</b> ' + (m.from || 'start') + ' → ' + m.land +
        (m.via === 'ladder' ? ' <span class="up">ladder → ' + m.to + '</span>' : '') +
        (m.via === 'snake' ? ' <span class="dn">snake → ' + m.to + '</span>' : '') +
        (m.bounce ? ' <span class="dn">bounced</span>' : '') +
        (m.extra ? ' <span class="up">six: again</span>' : '') +
        (m.auto ? ' <span class="au">auto</span>' : '') + '</div>').join('') + '</div>';
    }
    (s.flags || []).forEach(f => { h += '<div class="gflag">⚠ ' + esc(f) + '</div>'; });
  }
  h += '<div class="gfair">The dice come from a seed every player contributed a secret to (commit–reveal), ' +
       'so nobody, not even the table’s creator, can choose them. Exactly 100 wins; ' +
       'an overshoot bounces back. A six rolls again.</div>';
  box.innerHTML = h;
}
setInterval(() => {
  const a = $('gAuto');
  if(a && G.snap && G.snap.phase === 'play'){
    const left = Math.max(0, Math.round((+a.dataset.t - Date.now()) / 1000));
    a.textContent = left > 0 ? 'auto-roll for ' + nameOf(G.snap.turn) + ' in ' + left + ' s'
                             : 'auto-rolling for ' + nameOf(G.snap.turn) + '…';
  }
}, 500);

// ------------------------------------------------------------ public API
function update(snap, move){
  const prev = G.snap;
  G.snap = snap || null;
  if(snap){
    if(snap.ladders) G.ladders = snap.ladders;
    if(snap.snakes) G.snakes = snap.snakes;
    if(!prev || prev.gid !== snap.gid){
      G.disp = {}; G.queue = []; G.lastDie = null; G.lastBy = null;
    }
  }
  const svg = $('gSvg');
  if(svg) syncTokens(svg);
  if(move) { G.queue.push(move); runQueue(); }
  else if(!G.busy){ players().forEach(p => { G.disp[p.addr] = p.pos || 0; }); if(svg) placeAll(svg); }
  if(G.open && G.snap) G.seen = G.snap.gid + ':' + G.snap.phase + ':' + G.snap.t;
  renderSide();
  dot();
}

// -------------------------------------------------------------- demo mode
// A local stand-in for bpsk_game.py when the page runs with no radio.
const D = {g: null};
function dmove(pos, d){
  const path = []; let p = pos, bounced = false;
  for(let i = 0; i < d; i++){ if(p === 100 || (bounced && p > 0)){ p--; bounced = true; } else p++; path.push(p); }
  const land = p; let via = null;
  if(DEF_LADDERS[land]){ via = 'ladder'; p = DEF_LADDERS[land]; }
  else if(DEF_SNAKES[land]){ via = 'snake'; p = DEF_SNAKES[land]; }
  return {path: path, land: land, to: p, via: via, bounce: bounced};
}
function dsnap(){
  const g = D.g; if(!g) return null;
  const cur = g.phase === 'play' ? g.players[g.cur].addr : null;
  return {gid: g.gid, phase: g.phase, creator: 1, creator_name: 'Rivija', t: g.t,
    players: g.players.map((p, i) => ({addr: p.addr, nick: p.nick, pos: p.pos, color: COLORS[i], online: true, revealed: true})),
    turn: cur, winner: g.winner, winner_name: g.winner ? g.players.find(p => p.addr === g.winner).nick : null,
    moves: g.moves.slice(-6), me: 1, mine: true, can_join: false, can_start: g.phase === 'lobby',
    can_roll: g.phase === 'play' && cur === 1, can_cancel: g.phase !== 'over',
    auto_in: g.phase === 'play' ? 20 : null, flags: [], ladders: DEF_LADDERS, snakes: DEF_SNAKES};
}
function droll(){
  const g = D.g, p = g.players[g.cur];
  const d = 1 + Math.floor(Math.random() * 6);
  const m = dmove(p.pos, d);
  const mv = Object.assign({t: g.t, addr: p.addr, die: d, from: p.pos, extra: false, win: m.to === 100, auto: false}, m);
  p.pos = m.to; g.t++;
  if(mv.win){ g.phase = 'over'; g.winner = p.addr; }
  else if(d === 6 && g.sixes < 2){ g.sixes++; mv.extra = true; }
  else { g.sixes = 0; g.cur = (g.cur + 1) % g.players.length; }
  g.moves.push(mv);
  update(dsnap(), mv);
  botTurn();
}
function botTurn(){
  const g = D.g;
  if(!g || g.phase !== 'play') return;
  const p = g.players[g.cur];
  if(p.addr !== 1) setTimeout(() => { if(D.g === g && g.phase === 'play' && g.players[g.cur] === p) droll(); },
                              1300 + Math.random() * 900);
}
function demoAct(kind){
  audio();
  if(kind === 'new'){
    D.g = {gid: 'demo' + Math.floor(Math.random() * 1e4), phase: 'lobby', t: 0, cur: 0, sixes: 0, winner: null,
           moves: [], players: [{addr: 1, nick: 'Rivija', pos: 0}]};
    update(dsnap(), null);
    setTimeout(() => { if(D.g && D.g.phase === 'lobby'){ D.g.players.push({addr: 2, nick: 'Pasindu', pos: 0}); update(dsnap(), null); } }, 900);
    setTimeout(() => { if(D.g && D.g.phase === 'lobby'){ D.g.players.push({addr: 3, nick: 'Sandaru', pos: 0}); update(dsnap(), null); } }, 1700);
  } else if(kind === 'start' && D.g){
    D.g.phase = 'reveal'; update(dsnap(), null);
    setTimeout(() => { D.g.phase = 'play'; update(dsnap(), null); botTurn(); }, 900);
  } else if(kind === 'roll' && D.g && D.g.phase === 'play' && D.g.players[D.g.cur].addr === 1){
    droll();
  } else if(kind === 'cancel' && D.g){
    D.g.phase = 'cancelled'; update(dsnap(), null);
  }
}

window.BPSKGame = {
  update: update, open: open, close: close,
  demo: () => { G.demo = true; },
  state: () => ({snap: G.snap, disp: Object.assign({}, G.disp), busy: G.busy, queue: G.queue.length})
};
})();
