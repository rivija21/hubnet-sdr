"use strict";
(function(){

// ------------------------------------------------------------------ helpers
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const clamp = (v,a,b) => Math.max(a, Math.min(b, v));
const set = (id, text) => { const e = $(id); if(e) e.textContent = text; };
const cssv = k => (getComputedStyle(document.documentElement)
  .getPropertyValue(k).trim() || '120,120,120');
const num = (v, d) => (v == null || isNaN(v)) ? '--' : Number(v).toFixed(d||0);

function bytes(n){
  n = Number(n)||0;
  if(n < 1024) return n + ' B';
  if(n < 1048576) return (n/1024).toFixed(n < 10240 ? 1 : 0) + ' kB';
  return (n/1048576).toFixed(2) + ' MB';
}
function rate(bps){
  bps = Number(bps)||0;
  if(bps < 1000) return bps.toFixed(0) + ' b/s';
  if(bps < 1e6) return (bps/1000).toFixed(bps < 10000 ? 1 : 0) + ' kb/s';
  return (bps/1e6).toFixed(2) + ' Mb/s';
}
function clock(ts){
  const d = new Date((Number(ts)||Date.now()/1000)*1000);
  return d.toTimeString().slice(0,5);
}
function ext(name){
  const m = /\.([A-Za-z0-9]{1,5})$/.exec(name||'');
  return m ? m[1].toUpperCase().slice(0,4) : 'FILE';
}
function initials(nick){
  return String(nick||'?').trim().split(/\s+/).slice(0,2)
    .map(w => w[0] ? w[0].toUpperCase() : '').join('') || '?';
}
const isImage = f => /^image\//.test((f && f.mime) || '');
const isAudio = f => /^audio\//.test((f && f.mime) || '');

// r7.1: conversation 0 is the group channel ("Everyone").
const GROUP = 0;
const REACTIONS = ['\u{1F44D}', '❤️', '\u{1F602}', '\u{1F62E}', '\u{1F622}', '\u{1F525}'];
const isGroup = p => Number(p) === GROUP && p !== null && p !== '' && p !== undefined;

// ------------------------------------------------------------------- state
const S = {
  nick:'me', myAddr:null, peers:new Map(), selected:null, mac:{},
  demo:false, connected:false, rows:new Map(), msgs:new Map(), refs:new Map(),
  stats:{}, tp:[], snr:[], stick:true, reply:null, typing:new Map(),
  hq:false, lastTyping:0
};

const stream = $('stream'), col = $('col'), logBox = $('log');

// --------------------------------------------------------------- transcript
function atBottom(){
  return stream.scrollHeight - stream.scrollTop - stream.clientHeight < 60;
}
function scrollDown(force){
  if(force || S.stick){
    stream.scrollTop = stream.scrollHeight;
    if($('jump')) $('jump').classList.remove('show');
  } else if($('jump')) $('jump').classList.add('show');
}
stream.addEventListener('scroll', () => {
  S.stick = atBottom();
  if(S.stick && $('jump')) $('jump').classList.remove('show');
});
if($('jump')) $('jump').onclick = () => { S.stick = true; scrollDown(true); };

const STATE = {
  queued:   {icon:'&#9675;',          cls:'pending', title:'queued: waiting for an uplink grant (or for the peer to come on the air)'},
  sending:  {icon:'&#8942;',          cls:'pending', title:'transmitting'},
  sent:     {icon:'&#10003;',         cls:'pending', title:'transmitted, waiting for the acknowledgement'},
  delivered:{icon:'&#10003;&#10003;', cls:'ok',      title:'acknowledged by the peer, end to end'},
  received: {icon:'&#8595;',          cls:'ok',      title:'received'},
  receiving:{icon:'&#8942;',          cls:'pending', title:'receiving'},
  failed:   {icon:'&#9888;',          cls:'bad',     title:'no acknowledgement after every retry'},
  incomplete:{icon:'&#9888;',         cls:'bad',     title:'the transfer stopped before the file was complete'},
  interrupted:{icon:'&#9888;',        cls:'bad',     title:'the radio stopped before this was confirmed'},
  corrupt:  {icon:'&#9888;',          cls:'bad',     title:'reassembled but the checksum did not match'}
};
const GSTATE = {
  sent: 'relayed by the hub to everyone on the air',
  delivered: 'every node on the air when you sent it has received it'
};

function peerNick(addr){
  if(Number(addr) === Number(S.myAddr)) return S.nick;
  const p = S.peers.get(Number(addr));
  return p ? p.nick : ('Node ' + addr);
}
function rowKey(m){ return String(m.dir) + ':' + String(m.id); }
function refKey(peer, ref){ return ref ? (Number(peer) + ':' + ref[0] + ':' + ref[1]) : null; }

function fileHTML(m){
  const f = m.file || {};
  if(isImage(f) && f.url){
    return '<figure class="shot" data-full="' + esc(f.url) + '">' +
           '<div class="shot-img"><img src="' + esc(f.url) + '" alt="' +
             esc(f.name) + '" loading="lazy"></div>' +
           '<figcaption><span class="fn">' + esc(f.name) + '</span>' +
             '<span class="fs">' + bytes(f.size) + '</span>' +
             '<a class="dl" href="' + esc(f.url) + '" download title="save">' +
               '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" ' +
               'stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
               'stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4"/>' +
               '<path d="M5 19h14"/></svg></a>' +
           '</figcaption></figure>';
  }
  if(isImage(f)){
    return '<figure class="shot pending-shot"><div class="shot-img skel">' +
         '<svg viewBox="0 0 24 24" width="26" height="26" fill="none" ' +
         'stroke="currentColor" stroke-width="1.6" stroke-linecap="round">' +
         '<rect x="3" y="4" width="18" height="16" rx="3"/>' +
         '<circle cx="8.5" cy="9.5" r="1.6"/><path d="m4 17 5-5 4 4 3-2 4 4"/>' +
         '</svg></div><figcaption><span class="fn">' + esc(f.name) +
         '</span><span class="fs">' + bytes(f.size) + '</span></figcaption>' +
         '</figure>';
  }
  if(isAudio(f)){
    const voice = /^voice-/.test(f.name || '');
    return '<div class="voice">' +
      '<span class="vic"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/></svg></span>' +
      (f.url ? '<audio controls preload="none" src="' + esc(f.url) + '"></audio>'
             : '<span class="vwait">' + (m.dir === 'out' ? 'sending' : 'receiving') + ' voice note&hellip;</span>') +
      '<span class="vmeta">' + (voice ? 'voice note' : esc(f.name)) + ' &middot; ' + bytes(f.size) + '</span></div>';
  }
  return '<div class="filecard"><span class="chip">' + esc(ext(f.name)) +
       '</span><span class="fmeta"><span class="fn">' + esc(f.name) +
       '</span><span class="fs">' + bytes(f.size) +
       (f.url ? ' &middot; <a href="' + esc(f.url) + '" download>save</a>' : '') +
       '</span></span></div>';
}

function headHTML(m){
  const out = m.dir === 'out';
  if(m.kind === 'system') return '<div class="text">' + esc(m.text) + '</div>';
  let h = '<div class="who-line"><span class="n">' +
       esc(out ? (m.nick || S.nick) : (m.nick || peerNick(m.addr))) +
       '</span><span class="a">' +
       (out ? (isGroup(m.peer) ? 'to everyone' : 'to ' + esc(peerNick(m.peer)))
            : 'addr ' + esc(m.addr)) + '</span></div>';
  if(m.reply){
    h += '<button class="quote" data-ref="' + esc(refKey(m.peer, m.reply.ref)) + '" title="show the original">' +
         '<span class="qn">&#8617; ' + esc(m.reply.nick || peerNick(m.reply.ref && m.reply.ref[0])) + '</span>' +
         '<span class="qt">' + esc(m.reply.quote || '') + '</span></button>';
  }
  if(m.kind === 'text') h += '<div class="text">' + esc(m.text) + '</div>';
  else h += fileHTML(m);
  return h;
}

function headSig(m){
  const f = m.file || {}, r = m.reply || {};
  return [m.kind, m.dir, m.nick, m.addr, m.peer, m.text, f.name, f.mime,
          f.url, f.size, r.quote, r.nick].join(' ');
}

function names(list){
  return (list || []).map(peerNick).join(', ');
}

function reactsHTML(m){
  const r = m.reactions || {};
  const keys = Object.keys(r).filter(k => (r[k] || []).length);
  if(!keys.length) return '';
  return '<div class="reacts">' + keys.map(e => {
    const who = r[e] || [];
    const mine = who.map(Number).includes(Number(S.myAddr));
    return '<button class="rxn' + (mine ? ' mine' : '') + '" data-e="' + esc(e) +
           '" title="' + esc(names(who)) + '">' + esc(e) + '<b>' + who.length + '</b></button>';
  }).join('') + '</div>';
}

function tailHTML(m){
  let h = '';
  if(m.kind === 'file'){
    const p = m.progress || {};
    const busy = m.state === 'sending' || m.state === 'receiving'
                 || m.state === 'queued';
    if(p.total && busy){
      const pct = clamp(100 * (p.done||0) / p.total, 0, 100);
      h += '<div class="prog"><i style="width:' + pct.toFixed(1) + '%"></i></div>' +
           '<div class="progtxt"><span>' + (p.done||0) + ' / ' + p.total +
           ' frames</span><span>' + pct.toFixed(0) + '%</span></div>';
    }
  }
  if(m.note) h += '<div class="note">' + esc(m.note) + '</div>';
  if(m.kind === 'system') return h;
  h += reactsHTML(m);

  const grp = isGroup(m.peer);
  const st = STATE[m.state] || {icon:'', cls:'pending', title:m.state||''};
  let title = st.title;
  if(grp && GSTATE[m.state]) title = GSTATE[m.state];
  let icon = st.icon, cls = st.cls;
  if(m.dir === 'out' && m.read){ cls = 'read'; title = 'read by ' + peerNick(m.peer); }
  h += '<div class="meta">';
  if(grp) h += '<span class="badge sec" title="sealed with the sender\'s group key and signed with its Ed25519 key">GROUP</span>';
  else if(m.secure) h += '<span class="badge sec" title="sealed end to end: the hub relays it without being able to read it">E2E</span>';
  if(m.frames > 1) h += '<span class="badge">' + m.frames + ' frames</span>';
  if(m.tries > 1) h += '<span class="badge warn">retry &times;' + (m.tries-1) + '</span>';
  if(m.crc) h += '<span class="badge ' + (m.state === 'corrupt' ? 'bad' : 'ok') +
                 '">' + (/^SHA/.test(m.crc) ? '' : 'CRC ') + esc(m.crc) + '</span>';
  if(grp && m.dir === 'out' && m.audience && ['sent','delivered'].includes(m.state)){
    const n = m.audience.length, d = (m.dlv || []).length, s = (m.seen || []).length;
    h += '<span class="rcpt" title="delivered: ' + esc(names(m.dlv) || 'nobody yet') +
         '\nseen: ' + esc(names(m.seen) || 'nobody yet') + '">' +
         d + '/' + n + ' delivered &middot; ' + s + '/' + n + ' seen</span>';
  }
  if(m.dir === 'out' && m.read) h += '<span class="rcpt read">read</span>';
  h += '<span class="time">' + clock(m.ts) + '</span>';
  h += '<span class="st ' + cls + '" title="' + esc(title) + '">' + icon + '</span></div>';
  return h;
}

function avatarHTML(m){
  if(m.kind === 'system') return '';
  return '<div class="avatar ' + (m.dir === 'out' ? 'me' : 'them') + '">' +
         esc(initials(m.dir === 'out' ? (m.nick || S.nick) : m.nick)) + '</div>';
}

const ACTS = '<div class="acts"><button class="act" data-act="reply" title="Reply">' +
  '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/></svg>' +
  '</button><button class="act" data-act="react" title="React">' +
  '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M8.5 14.5a4.5 4.5 0 0 0 7 0"/><path d="M9 9.5h.01M15 9.5h.01"/></svg>' +
  '</button></div>';

function visible(peer){
  return peer == null || peer === '' || Number(peer) === Number(S.selected);
}

function render(m){
  const key = rowKey(m);
  let row = S.rows.get(key);
  const wasBottom = atBottom();
  const fresh = !row;
  if(!row){
    row = document.createElement('div');
    row.className = 'row ' + (m.kind === 'system'
      ? 'sys ' + (m.level||'info') : (m.dir === 'out' ? 'out' : 'in'));
    row.innerHTML = avatarHTML(m) +
      '<div class="bubble">' + (m.kind === 'system' ? '' : ACTS) +
      '<div class="head"></div><div class="tail"></div></div>';
    row.dataset.key = key;
    col.appendChild(row);
    S.rows.set(key, row);
  }
  S.msgs.set(key, m);
  const rk = refKey(m.peer, m.ref);
  if(rk) S.refs.set(rk, key);
  row.dataset.peer = (m.peer == null) ? '' : String(m.peer);
  row.classList.toggle('hidden', !visible(m.peer));
  const sig = headSig(m);
  if(row.dataset.sig !== sig){
    row.dataset.sig = sig;
    row.querySelector('.head').innerHTML = headHTML(m);
  }
  row.querySelector('.tail').innerHTML = tailHTML(m);
  row.querySelectorAll('.shot img').forEach(img => {
    if(!img.complete) img.addEventListener('load', () => scrollDown(false), {once:true});
  });
  S.stick = wasBottom;
  scrollDown(false);
  if(fresh && m.dir === 'in' && !m.restored && visible(m.peer) && m.peer != null){
    clearTyping(m.peer, m.addr);
    markReadSoon();
  }
}

function applyView(){
  S.rows.forEach(row => row.classList.toggle('hidden', !visible(row.dataset.peer)));
  scrollDown(true);
}

function addLog(line, ts){
  if(!logBox) return;
  const d = document.createElement('div');
  d.innerHTML = '<span class="t">' + clock(ts) + '</span>' + esc(line);
  logBox.appendChild(d);
  while(logBox.children.length > 300) logBox.removeChild(logBox.firstChild);
  logBox.scrollTop = logBox.scrollHeight;
}

// ------------------------------------------------- message actions (hover)
const picker = document.createElement('div');
picker.className = 'picker';
picker.innerHTML = REACTIONS.map(e => '<button data-e="' + e + '">' + e + '</button>').join('');
document.body.appendChild(picker);
let pickFor = null;
function closePicker(){ picker.classList.remove('show'); pickFor = null; }

function react(m, emoji){
  if(!m) return;
  if(S.demo){
    const r = Object.assign({}, m.reactions || {});
    const who = (r[emoji] || []).slice();
    const i = who.indexOf(S.myAddr);
    if(i >= 0) who.splice(i, 1); else who.push(S.myAddr);
    if(who.length) r[emoji] = who; else delete r[emoji];
    m.reactions = r; render(m);
    return;
  }
  post('/api/react', JSON.stringify({id: m.id, emoji: emoji}),
       {'Content-Type':'application/json'}).catch(() => {});
}

col.addEventListener('click', e => {
  const t = e.target.closest ? e.target : null;
  if(!t) return;
  const row = t.closest('.row');
  const m = row ? S.msgs.get(row.dataset.key) : null;
  const act = t.closest('.act');
  if(act && m){
    e.stopPropagation();
    if(act.dataset.act === 'reply') startReply(m);
    else {
      const r = act.getBoundingClientRect();
      picker.style.left = Math.max(8, Math.min(window.innerWidth - 230, r.left - 90)) + 'px';
      picker.style.top = Math.max(8, r.top - 46) + 'px';
      picker.classList.add('show');
      pickFor = m;
    }
    return;
  }
  const chip = t.closest('.rxn');
  if(chip && m){ react(m, chip.dataset.e); return; }
  const q = t.closest('.quote');
  if(q){
    const key = S.refs.get(q.dataset.ref);
    const target = key && S.rows.get(key);
    if(target){
      target.scrollIntoView({block:'center', behavior:'smooth'});
      target.classList.add('flash');
      setTimeout(() => target.classList.remove('flash'), 1400);
    }
  }
});
picker.addEventListener('click', e => {
  const b = e.target.closest('button');
  if(b && pickFor) react(pickFor, b.dataset.e);
  closePicker();
});
document.addEventListener('click', e => {
  if(!picker.contains(e.target) && !(e.target.closest && e.target.closest('.act'))) closePicker();
});

function startReply(m){
  S.reply = m;
  const who = m.dir === 'out' ? (m.nick || S.nick) : (m.nick || peerNick(m.addr));
  const what = m.kind === 'text' ? m.text : ((m.file || {}).name || 'attachment');
  set('replyText', who + ': ' + String(what).replace(/\s+/g, ' ').slice(0, 90));
  $('replyBar').classList.add('show');
  $('input').focus();
}
function clearReply(){
  S.reply = null;
  $('replyBar').classList.remove('show');
}
$('replyCancel').onclick = clearReply;

// ----------------------------------------------------------- read, typing
let readTimer = null;
function markReadSoon(){
  clearTimeout(readTimer);
  readTimer = setTimeout(() => {
    if(S.selected == null || document.visibilityState !== 'visible' || !document.hasFocus()) return;
    const p = S.peers.get(Number(S.selected));
    if(p) p.unread = 0;
    if(S.demo) return;
    post('/api/read', JSON.stringify({peer: S.selected}),
         {'Content-Type':'application/json'}).catch(() => {});
  }, 500);
}
window.addEventListener('focus', markReadSoon);
document.addEventListener('visibilitychange', markReadSoon);

function onTyping(ev){
  const conv = Number(ev.peer);
  if(!S.typing.has(conv)) S.typing.set(conv, new Map());
  const m = S.typing.get(conv);
  if(ev.stop) m.delete(Number(ev.addr));
  else m.set(Number(ev.addr), {nick: ev.nick || peerNick(ev.addr), until: Date.now() + 6000});
  showTyping();
}
function clearTyping(conv, addr){
  const m = S.typing.get(Number(conv));
  if(m && m.delete(Number(addr))) showTyping();
}
function showTyping(){
  const el = $('typingLine');
  if(!el) return;
  const m = S.typing.get(Number(S.selected));
  const now = Date.now();
  const who = [];
  if(m) m.forEach((v, k) => { if(v.until > now) who.push(v.nick); else m.delete(k); });
  if(!who.length){ el.classList.remove('show'); el.textContent = ''; return; }
  el.textContent = (who.length === 1 ? who[0] + ' is typing' :
                    who.length === 2 ? who[0] + ' and ' + who[1] + ' are typing' :
                    who.length + ' people are typing') + '…';
  el.classList.add('show');
}
setInterval(showTyping, 1000);

// -------------------------------------------------------------------- peers
const LOCK = {secure:'locked', handshaking:'keying…', 'no-key':'no key',
              plain:'clear'};
const GROUP_ICON = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8" r="3.2"/><path d="M3 19c.6-3.2 3-5 6-5s5.4 1.8 6 5"/><circle cx="17" cy="9" r="2.5"/><path d="M16.5 14c2.3.2 4 1.7 4.5 4.5"/></svg>';

function renderPeers(){
  const box = $('plist');
  if(!box) return;
  const list = [...S.peers.values()].sort((a, b) =>
    (b.group ? 1 : 0) - (a.group ? 1 : 0) || (b.online - a.online) || (a.addr - b.addr));
  box.innerHTML = list.map(p => {
    const sel = Number(p.addr) === Number(S.selected);
    if(p.group){
      const lock = p.secure === 'secure' ? 'keyed ' + esc(p.keys || '') :
                   p.secure === 'plain' ? 'clear' :
                   p.secure === 'handshaking' ? 'keying ' + esc(p.keys || '') : '';
      return '<button class="prow grp' + (p.online ? ' on' : ' off') + (sel ? ' sel' : '') +
        '" data-addr="0" title="Everyone on the air: one broadcast, sealed with each sender\'s group key and signed">' +
        '<span class="pav">' + GROUP_ICON + '<i class="dot"></i></span>' +
        '<span class="pmeta"><span class="pname">Everyone</span>' +
        '<span class="psub">' + esc(p.members || 1) + ' on air' +
        (lock ? '<span class="lock' + (p.secure === 'secure' ? '' : ' wait') + '">' + lock + '</span>' : '') +
        '</span></span>' +
        (p.unread && !sel ? '<span class="punread">' + p.unread + '</span>' : '') +
        '</button><div class="pdiv"></div>';
    }
    const lock = LOCK[p.secure];
    return '<button class="prow' + (p.online ? ' on' : ' off') + (sel ? ' sel' : '') +
      '" data-addr="' + esc(p.addr) + '" title="' + esc(p.nick) + ' - address ' +
      esc(p.addr) + (p.online ? ', on the air' : ', not heard') + '">' +
      '<span class="pav">' + esc(initials(p.nick)) + '<i class="dot"></i></span>' +
      '<span class="pmeta"><span class="pname">' + esc(p.nick) + '</span>' +
      '<span class="psub">' + esc(p.addr) +
      (p.hub ? '<span class="hubtag">HUB</span>' : '') +
      (lock ? '<span class="lock' + (p.secure === 'secure' ? '' : ' wait') + '">' +
              lock + '</span>' : '') + '</span></span>' +
      (p.unread && !sel ? '<span class="punread">' + p.unread + '</span>' : '') +
      '</button>';
  }).join('') || '<div class="pempty">nobody yet - other nodes appear here when they join the hub</div>';
  set('onlineCount', list.filter(p => p.online && !p.group).length + ' on air');
  box.querySelectorAll('.prow').forEach(b => b.onclick = () => select(Number(b.dataset.addr)));
  showSelected();
}

function select(addr){
  if(addr == null || isNaN(addr) || Number(addr) === Number(S.selected)) return;
  S.selected = Number(addr);
  const p = S.peers.get(S.selected);
  if(p) p.unread = 0;
  if(S.reply && Number(S.reply.peer) !== S.selected) clearReply();
  renderPeers();
  applyView();
  showTyping();
  markReadSoon();
  if(!S.demo) post('/api/select', JSON.stringify({peer: S.selected}),
                   {'Content-Type':'application/json'}).catch(() => {});
}

function showSelected(){
  const p = S.peers.get(Number(S.selected));
  const led = $('led');
  const grp = p && p.group;
  if(led) led.className = 'led' + (p && p.online ? ' up' : '');
  set('peerName', p ? (grp ? 'Everyone' : p.nick) : 'no conversation selected');
  set('peerState', p ? (grp ? ((p.members || 1) - 1) + ' others on the air'
                            : (p.online ? 'on the air' : 'not heard')) : '--');
  set('addrs', (S.myAddr == null ? '-' : S.myAddr) + ' → ' + (p ? (grp ? 'all' : p.addr) : '-'));
  const av = $('peerAvatar');
  if(av) av.textContent = p ? (grp ? 'ALL' : initials(p.nick)) : '--';
  set('title', S.nick);
  const box = $('input');
  if(box && !S.recording) box.placeholder = p ? ('Message ' + (grp ? 'everyone' : p.nick) +
                                 '…   (/help for commands)')
                              : 'Select a conversation on the left…';
}

function applyPeers(list, selected){
  const keep = new Map(S.peers);
  S.peers = new Map();
  (list || []).forEach(p => {
    const old = keep.get(Number(p.addr));
    S.peers.set(Number(p.addr), Object.assign({}, old || {}, p));
  });
  if(selected != null) S.selected = Number(selected);
  renderPeers();
  applyView();
  applySecurity(S.lastSec || {});
}

// ----------------------------------------------------------------- lightbox
const lb = document.createElement('div');
lb.className = 'lightbox';
lb.innerHTML = '<img alt="attachment"><button class="lbx" aria-label="close">&times;</button>';
document.body.appendChild(lb);
const closeLb = () => lb.classList.remove('show');
lb.addEventListener('click', closeLb);
document.addEventListener('keydown', e => {
  if(e.key === 'Escape'){ closeLb(); closePicker(); }
});
document.addEventListener('click', e => {
  const fig = e.target.closest && e.target.closest('.shot[data-full]');
  if(!fig || (e.target.closest && e.target.closest('.dl'))) return;
  lb.querySelector('img').src = fig.dataset.full;
  lb.classList.add('show');
});

// ---------------------------------------------------------------- telemetry
function tile(id, value, unit, cls){
  const el = $(id); if(!el) return;
  const v = el.querySelector('.v'); if(!v) return;
  v.innerHTML = value + (unit ? '<small>' + unit + '</small>' : '');
  el.classList.remove('good','warn','bad');
  if(cls) el.classList.add(cls);
}

const ROLE = {hub:'Hub', member:'Member', listen:'Listening', election:'Electing'};

function applyMac(m){
  m = m || {};
  S.mac = m;
  const role = m.role || 'listen';
  const el = $('netRole');
  if(el){
    const admitted = role !== 'member' || m.admitted;
    el.className = 'net-role ' + (role === 'hub' ? 'hub' : (role === 'member' && admitted ? 'member' : 'wait'));
    el.innerHTML = esc(S.nick) + ' <span class="tag">' +
      esc(role === 'member' && !m.admitted ? 'joining' : (ROLE[role] || role)) + '</span>';
  }
  let sub = 'address ' + (S.myAddr == null ? '-' : S.myAddr);
  if(role === 'hub') sub += ' · serving ' + ((m.online || []).length) + ' node(s)';
  else if(m.hub != null) sub += ' · via hub ' + m.hub;
  else sub += ' · looking for a hub';
  set('netSub', sub);
  const st = m.stats || {};
  set('macNow', ROLE[role] || role);
  set('mRole', (ROLE[role] || role) + (m.cfg_role && m.cfg_role !== 'auto' ? ' (role=' + m.cfg_role + ')' : ''));
  set('mHub', (m.hub == null ? '--' : m.hub) + ' / ' + (m.term == null ? '--' : m.term));
  set('mCycle', m.C ? (m.C/1000).toFixed(0) + ' ms #' + (m.cycle == null ? '-' : m.cycle) +
                      ' / ' + (m.lead || '-') : '--');
  if(m.f_down) set('mFreq', (m.f_down/1e6).toFixed(1) + ' / ' + (m.f_up/1e6).toFixed(1) + ' MHz');
  set('mLam', m.lam == null ? (role === 'hub' ? 'n/a (hub)' : '--') : (m.lam/1000).toFixed(1) + ' ms');
  set('mErr', m.last_err == null ? '--' : m.last_err + ' samples');
  set('mMaps', (st.map_tx||0) + ' / ' + (st.map_rx||0) + ' / ' + (st.map_missed||0));
  set('mBursts', (st.bursts_tx||0) + ' / ' + (st.bursts_rx||0));
  set('mCont', (st.cont_ok||0) + ' / ' + (st.cont_fail||0));
  set('mRelay', (st.relayed||0) + ' / ' + (st.relay_drop||0));
  set('mLate', (st.late||0) + ' / ' + (st.listens||0));
  const t = $('mMembers');
  if(t){
    const mem = m.members || {};
    const keys = Object.keys(mem).sort((a,b) => a - b);
    t.innerHTML = (role === 'hub' && keys.length)
      ? '<div class="mh"><span>node</span><span>timing</span><span>SNR</span><span>heard</span></div>' +
        keys.map(k => { const x = mem[k];
          return '<div class="mr"><span>' + esc(k) + '</span><span>' + num(x.err) +
                 '</span><span>' + num(x.snr, 1) + ' dB</span><span>' +
                 num((x.heard || 0) * (m.C || 200000) / 1e6, 1) + ' s</span></div>'; }).join('')
      : '';
  }
  if(m.f_down && m.f_up){
    const down = (m.f_down/1e6).toFixed(1), up = (m.f_up/1e6).toFixed(1);
    set('subtitle', role === 'hub'
      ? 'TX ' + down + ' ↓ · RX ' + up + ' ↑ MHz · hub · group channel · DBPSK'
      : 'TX ' + up + ' ↑ · RX ' + down + ' ↓ MHz · TDMA · group channel · DBPSK');
  }
}

function applyGroup(g){
  if(!g) return;
  const st = g.stats || {};
  set('gNow', g.secure ? 'sealed + signed' : 'CLEAR');
  set('gProt', g.secure ? 'ChaCha20-Poly1305 + Ed25519' : 'none (security off)');
  set('gKid', (g.kid == null ? '--' : Number(g.kid).toString(16).padStart(4, '0')) +
              ' / ' + (g.sign_fp ? g.sign_fp.slice(0, 8) : '--'));
  set('gKeys', (g.our_key_at||0) + '/' + (g.online||0) + ' · ' + (g.keys_from||0) + '/' + (g.online||0));
  set('gTx', (st.tx||0) + ' / ' + (st.resent||0) + ' / ' + (st.echoed||0));
  set('gRx', (st.rx||0) + ' / ' + (st.rx_dup||0));
  set('gRep', (st.nack_tx||0) + ' / ' + (st.esc_tx||0) + ' / ' + (st.lost||0));
  set('gRtt', (g.srtt == null ? '--' : Number(g.srtt).toFixed(2) + ' s') + ' / ' + num(g.rto, 1) + ' s');
  set('gBad', (st.rx_auth_fail||0) + ' / ' + (st.rx_unsigned||0));
}

function applyStats(s){
  S.stats = s;
  if(s.nick) S.nick = s.nick;
  if(s.my_addr != null) S.myAddr = s.my_addr;
  const r = s.radio || {}, snr = r.snr_db;
  tile('tSnr', snr == null ? '--' : Number(snr).toFixed(1), 'dB',
       snr == null ? null : snr > 12 ? 'good' : snr > 6 ? 'warn' : 'bad');
  tile('tLvl', r.level_db == null ? '--' : Number(r.level_db).toFixed(0), 'dB');
  tile('tTx', ((s.tx_bps||0)/1000).toFixed(1), 'kb/s');
  tile('tRx', ((s.rx_bps||0)/1000).toFixed(1), 'kb/s');
  const per = Number(s.per)||0;
  tile('tPer', per.toFixed(1), '%', per < 2 ? 'good' : per < 10 ? 'warn' : 'bad');
  tile('tQ', s.queued||0, 'frames');

  set('cTxF', s.tx_frames||0);
  set('cRxOk', s.rx_valid||0);
  set('cRetx', s.retx||0);
  set('cRxBad', s.rx_bad||0);
  set('cAck', (s.ack_tx||0) + ' / ' + (s.ack_rx||0));
  set('cDup', s.rx_dup||0);
  set('cDrop', s.dropped||0);
  set('cFrag', s.frag_lost||0);
  set('kPer', per.toFixed(2) + ' %');
  set('kQ', s.queued||0);
  set('kRounds', s.file_rounds||0);
  set('kWin', (s.window == null ? '--' : 'SR ' + s.window) + ' / ' + (s.inflight || 0));
  const pp = (s.peers || {})[String(S.selected)];
  set('kRto', pp ? (Number(pp.rto).toFixed(2) + ' s / ' +
                    (pp.srtt == null ? '--' : Number(pp.srtt).toFixed(2) + ' s')) : '--');
  set('kFast', (s.fast_retx || 0) + ' / ' + (s.rx_skipped || 0));
  set('kBytes', bytes(s.tx_payload_bytes) + ' / ' + bytes(s.rx_payload_bytes));
  set('kUp', Math.floor(s.uptime||0) + ' s');
  set('kRev', s.revision || '--');
  set('thNow', rate(s.tx_bps) + ' / ' + rate(s.rx_bps));
  set('snrNow', snr == null ? '-- dB' : Number(snr).toFixed(1) + ' dB');
  if(s.frag_size)
    set('cap', 'frag ' + s.frag_size + ' B · SR window ' + (s.window||'-') +
        ' · ' + (s.max_retries||0) + ' retries · 250 kb/s');
  applyMac(s.mac);
  applySecurity(s.security || {});
  applyGroup(s.group);
  showSelected();

  S.tp.push([s.tx_bps||0, s.rx_bps||0]); if(S.tp.length > 150) S.tp.shift();
  S.snr.push(snr == null ? null : snr);   if(S.snr.length > 150) S.snr.shift();
  drawSparks();
}

const SEC_TEXT = {
  secure:'end-to-end encrypted', handshaking:'securing…',
  idle:'keyed on first message', 'no-key':'peer key missing'
};
function dur(sec){
  if(sec == null) return '--';
  sec = Math.max(0, Math.floor(sec));
  return sec < 120 ? sec + ' s' : Math.floor(sec/60) + ' min ' + (sec%60) + ' s';
}
function applySecurity(x){
  S.lastSec = x;
  const el = $('sec');
  let cls = 'off', text = 'not encrypted', title = 'frames are sent in the clear';
  const gp = S.peers.get(GROUP);
  if(x.error){
    cls = 'bad'; text = 'key error';
    title = x.error + ' - nothing is transmitted until this is fixed';
  } else if(Number(S.selected) === GROUP && gp){
    if(gp.secure === 'plain'){ cls = 'off'; text = 'group in the clear'; }
    else {
      cls = gp.secure === 'secure' ? 'on' : 'wait';
      text = gp.secure === 'secure' ? 'group key + signatures' : 'distributing group keys…';
    }
    title = 'group channel: every sender seals with its own key and signs with Ed25519\n' +
            'my key is at ' + (gp.keys || '--') + ' nodes';
  } else if(x.enabled){
    cls = x.state === 'secure' ? 'on' : (x.state === 'no-key' ? 'bad' : 'wait');
    text = SEC_TEXT[x.state] || x.state;
    title = (x.suite || '') + '\npeer key ' + (x.peer_fp || 'NOT IN ROSTER') +
            '\nmy key ' + (x.my_fp || '');
  }
  if(el){ el.className = 'sec ' + cls; el.title = title; }
  set('secText', text);
  const st = x.stats || {};
  set('secNow', x.enabled ? (SEC_TEXT[x.state] || x.state) : (x.error ? 'key error' : 'off'));
  set('sSuite', x.enabled ? 'Noise KK · X25519 · ChaCha20-Poly1305' : '--');
  set('sBackend', x.backend || '--');
  set('sMine', x.my_fp || '--');
  set('sPeer', x.enabled ? (x.peer_fp || (Number(S.selected) === GROUP ? 'group: per sender' : 'not in roster')) : '--');
  set('sAge', dur(x.session_age));
  set('sRekey', dur(x.rekey_in));
  set('sCount', x.sessions || 0);
  set('sFrames', (st.sealed_tx||0) + ' / ' + (st.opened_rx||0));
  set('sBad', (st.auth_fail||0) + ' / ' + (st.replay||0));
  set('sPlain', st.plain_dropped||0);
}

function fitCanvas(c){
  const d = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  if(!w || !h) return null;
  if(c.width !== w*d || c.height !== h*d){ c.width = w*d; c.height = h*d; }
  const ctx = c.getContext('2d');
  ctx.setTransform(d,0,0,d,0,0);
  ctx.clearRect(0,0,w,h);
  return [ctx,w,h];
}
function series(ctx, w, h, data, pick, rgb, max){
  const n = data.length; if(n < 2) return;
  ctx.beginPath();
  for(let i=0;i<n;i++){
    const v = pick(data[i]);
    const x = w*i/(n-1), y = h - 3 - (h-6)*clamp((v||0)/max,0,1);
    i ? ctx.lineTo(x,y) : ctx.moveTo(x,y);
  }
  ctx.strokeStyle = 'rgb(' + rgb + ')';
  ctx.lineWidth = 1.7; ctx.lineJoin = 'round'; ctx.stroke();
  ctx.lineTo(w,h); ctx.lineTo(0,h); ctx.closePath();
  const g = ctx.createLinearGradient(0,0,0,h);
  g.addColorStop(0, 'rgba(' + rgb + ',.20)');
  g.addColorStop(1, 'rgba(' + rgb + ',0)');
  ctx.fillStyle = g; ctx.fill();
}
function gridlines(ctx,w,h){
  ctx.strokeStyle = 'rgb(' + cssv('--c-grid') + ')';
  ctx.lineWidth = 1;
  for(let i=1;i<3;i++){
    const y = Math.round(h*i/3)+.5;
    ctx.beginPath(); ctx.moveTo(0,y); ctx.lineTo(w,y); ctx.stroke();
  }
}
function drawSparks(){
  const a = $('sparkTp');
  if(a){
    const fit = fitCanvas(a);
    if(fit){
      const ctx = fit[0], w = fit[1], h = fit[2];
      gridlines(ctx,w,h);
      const peak = Math.max(1000, ...S.tp.map(p => Math.max(p[0],p[1])));
      series(ctx,w,h,S.tp,p=>p[0],cssv('--c-tx'),peak);
      series(ctx,w,h,S.tp,p=>p[1],cssv('--c-rx'),peak);
    }
  }
  const b = $('sparkSnr');
  if(b){
    const fit = fitCanvas(b);
    if(fit){
      const ctx = fit[0], w = fit[1], h = fit[2];
      gridlines(ctx,w,h);
      series(ctx,w,h,S.snr,v=>v,cssv('--c-snr'),35);
    }
  }
}
window.addEventListener('resize', drawSparks);

// ------------------------------------------------------------------- banner
function banner(kind, text){
  const b = $('banner');
  if(!b) return;
  if(!kind){ b.className = 'banner'; return; }
  b.className = 'banner show ' + kind;
  set('bannerText', text);
}

// ------------------------------------------------------------------- events
function gameUpdate(g, move){
  if(window.BPSKGame) window.BPSKGame.update(g, move);
}

function handle(ev){
  switch(ev.type){
    case 'hello':    loadState(ev.state); break;
    case 'message':  render(ev.message); break;
    case 'stats':    applyStats(ev.stats); break;
    case 'log':      addLog(ev.line, ev.t); break;
    case 'peers':    applyPeers(ev.peers, ev.selected); break;
    case 'mac':      applyMac(Object.assign({}, S.mac, {role: ev.role, hub: ev.hub,
                                 admitted: ev.admitted == null ? S.mac.admitted : ev.admitted}));
                     break;
    case 'security': { const p = S.peers.get(Number(ev.peer));
                       if(p){ p.secure = ev.state; renderPeers(); } } break;
    case 'identity': S.nick = ev.nick || S.nick; showSelected(); applyMac(S.mac); break;
    case 'typing':   onTyping(ev); break;
    case 'game':     gameUpdate(ev.game, ev.move); break;
    case 'reset':    col.innerHTML=''; S.rows.clear(); S.msgs.clear(); S.refs.clear(); break;
  }
}

function loadState(st){
  if(!st) return;
  S.nick = st.nick; S.myAddr = st.my_addr;
  col.innerHTML=''; S.rows.clear(); S.msgs.clear(); S.refs.clear();
  applyPeers(st.peers, st.selected);
  (st.messages||[]).forEach(m => render(Object.assign({restored: true}, m)));
  (st.logs||[]).forEach(l => addLog(l[1], l[0]));
  if(st.stats) applyStats(st.stats);
  gameUpdate(st.game || null, null);
  applyView();
  markReadSoon();
}

let es = null, sawHello = false;
function connect(){
  try{ es = new EventSource('/events'); }catch(e){ return startDemo(); }
  es.onopen = () => { S.connected = true; if(!S.demo) banner(null); };
  es.onmessage = e => {
    sawHello = true; S.connected = true; S.demo = false; banner(null);
    try{ handle(JSON.parse(e.data)); }catch(err){ console.error(err); }
  };
  es.onerror = () => {
    S.connected = false;
    if(!sawHello) return;
    banner('lost', 'radio process not reachable - reconnecting...');
  };
}

// ------------------------------------------------------------------ sending
async function post(url, body, headers){
  const r = await fetch(url, {method:'POST', body: body, headers: headers||{}});
  return r.json().catch(() => ({}));
}
const MAX_UPLOAD = 8 * 1024 * 1024;      // bpsk_app.MAX_UPLOAD
let localId = 0;
function localNote(text, level){
  render({id:'local' + (++localId), dir:'sys', kind:'system', peer:null,
          level: level || 'warn', text: text, ts: Date.now()/1000});
}
function sendText(){
  const box = $('input');
  const t = box.value.trim();
  if(!t) return;
  if(!t.startsWith('/') && S.selected == null){
    localNote('select a conversation on the left first');
    return;
  }
  const reply = (!t.startsWith('/') && S.reply) ? S.reply : null;
  box.value=''; resize(); if($('send')) $('send').disabled = true;
  clearReply();
  if(S.demo) return demoSend(t, reply);
  post('/api/send', JSON.stringify({text:t, to:S.selected, reply: reply ? reply.id : null}),
       {'Content-Type':'application/json'})
    .catch(() => addLog('send failed - is the flowgraph running?'));
}

// r7.1: images are downscaled in the browser unless HQ is on. 1280 px on
// the long side, WebP (keeps transparency) or JPEG on a white background,
// and only if the result is actually smaller.
function toBlob(canvas, type, q){
  return new Promise(res => { try{ canvas.toBlob(res, type, q); }catch(e){ res(null); } });
}
async function prepareImage(f){
  if(S.hq || !/^image\/(jpeg|png|webp|bmp)$/i.test(f.type || '') || !window.createImageBitmap) return f;
  try{
    const bmp = await createImageBitmap(f);
    const scale = Math.min(1, 1280 / Math.max(bmp.width, bmp.height));
    const w = Math.max(1, Math.round(bmp.width * scale)), h = Math.max(1, Math.round(bmp.height * scale));
    const c = document.createElement('canvas');
    c.width = w; c.height = h;
    const ctx = c.getContext('2d');
    ctx.drawImage(bmp, 0, 0, w, h);
    let blob = await toBlob(c, 'image/webp', 0.75);
    if(!blob || blob.type !== 'image/webp'){
      ctx.globalCompositeOperation = 'destination-over';
      ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, w, h);
      blob = await toBlob(c, 'image/jpeg', 0.8);
    }
    if(bmp.close) bmp.close();
    if(!blob || blob.size >= f.size) return f;
    const extn = blob.type === 'image/webp' ? '.webp' : '.jpg';
    const name = (f.name || 'image').replace(/\.[^.]+$/, '') + extn;
    return new File([blob], name, {type: blob.type});
  }catch(e){ return f; }
}

function sendFiles(list){
  if(S.selected == null){ localNote('select a conversation on the left before attaching'); return; }
  const to = S.selected;
  [...list].forEach(async f0 => {
    const f = await prepareImage(f0);
    if(S.demo) return demoFile(f, to);
    if(f.size > MAX_UPLOAD){
      localNote(f.name + ' is ' + bytes(f.size) + ' - attachments are limited to ' +
                bytes(MAX_UPLOAD));
      return;
    }
    f.arrayBuffer().then(buf => post('/api/upload', buf, {
      'X-Filename': encodeURIComponent(f.name),
      'X-Filetype': f.type || 'application/octet-stream',
      'X-To': String(to),
      'Content-Type': 'application/octet-stream'
    })).then(r => {
      if(r && r.error) localNote('could not attach ' + f.name + ': ' + r.error);
    }).catch(() => localNote('upload of ' + f.name + ' failed - is the flowgraph running?'));
  });
}

const hqBtn = $('hq');
if(hqBtn) hqBtn.onclick = () => {
  S.hq = !S.hq;
  hqBtn.classList.toggle('on', S.hq);
  hqBtn.title = S.hq ? 'Images are sent as they are (original quality). Click to downscale them.'
                     : 'Images are downscaled before sending (about 1280 px). Click to send originals.';
};

// ------------------------------------------------------------ voice notes
const REC_MAX = 60;
let rec = null;
function stamp(){
  const d = new Date(), p = n => String(n).padStart(2, '0');
  return d.getFullYear() + p(d.getMonth()+1) + p(d.getDate()) + '-' +
         p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds());
}
function recUI(on){
  S.recording = on;
  $('rec').classList.toggle('show', on);
  $('mic').classList.toggle('on', on);
  $('mic').title = on ? 'Send the voice note' : 'Record a voice note (click again to send, up to 60 s)';
  $('input').classList.toggle('hide', on);
  showSelected();
}
async function startRec(){
  if(S.selected == null){ localNote('select a conversation before recording'); return; }
  if(!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder){
    localNote('this browser cannot record audio'); return;
  }
  let streamIn;
  try{
    streamIn = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,
      echoCancellation:true, noiseSuppression:true}});
  }catch(e){ localNote('microphone not available: ' + (e.message || e.name)); return; }
  const types = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'];
  const type = types.find(t => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t)) || '';
  let mr;
  try{
    mr = new MediaRecorder(streamIn, type ? {mimeType:type, audioBitsPerSecond:12000}
                                          : {audioBitsPerSecond:12000});
  }catch(e){ streamIn.getTracks().forEach(t => t.stop()); localNote('cannot record: ' + e.message); return; }
  rec = {mr: mr, chunks: [], t0: Date.now(), cancel: false, to: S.selected, stream: streamIn};
  mr.ondataavailable = e => { if(e.data && e.data.size) rec.chunks.push(e.data); };
  mr.onstop = () => {
    const r = rec; rec = null;
    clearInterval(r.timer);
    r.stream.getTracks().forEach(t => t.stop());
    recUI(false);
    if(r.cancel || !r.chunks.length) return;
    const mime = (mr.mimeType || type || 'audio/webm').split(';')[0];
    const extn = /mp4/.test(mime) ? 'm4a' : (/ogg/.test(mime) ? 'ogg' : 'webm');
    const f = new File(r.chunks, 'voice-' + stamp() + '.' + extn, {type: mime});
    const keep = S.selected;
    S.selected = r.to;
    sendFiles([f]);
    S.selected = keep;
  };
  mr.start(1000);
  rec.timer = setInterval(() => {
    const s = Math.floor((Date.now() - rec.t0) / 1000);
    set('recTime', Math.floor(s/60) + ':' + String(s%60).padStart(2, '0'));
    if(s >= REC_MAX) stopRec(false);
  }, 250);
  set('recTime', '0:00');
  recUI(true);
}
function stopRec(cancel){
  if(!rec) return;
  rec.cancel = cancel;
  try{ rec.mr.stop(); }catch(e){ recUI(false); rec = null; }
}
if($('mic')) $('mic').onclick = () => rec ? stopRec(false) : startRec();
if($('recCancel')) $('recCancel').onclick = () => stopRec(true);

// --------------------------------------------------------------- composer
const input = $('input');
function resize(){
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 150) + 'px';
}
input.addEventListener('input', () => {
  resize();
  const v = input.value.trim();
  if($('send')) $('send').disabled = !v;
  if(v && !v.startsWith('/') && S.selected != null && !S.demo &&
     Date.now() - S.lastTyping > 2500){
    S.lastTyping = Date.now();
    post('/api/typing', JSON.stringify({peer: S.selected}),
         {'Content-Type':'application/json'}).catch(() => {});
  }
});
input.addEventListener('keydown', e => {
  if(e.key === 'Enter' && !e.shiftKey){ e.preventDefault(); sendText(); }
  else if(e.key === 'Escape' && S.reply){ clearReply(); }
});
if($('send')) $('send').onclick = sendText;
if($('attach')) $('attach').onclick = () => $('file').click();
if($('file')) $('file').onchange = e => { sendFiles(e.target.files); e.target.value=''; };
if($('togglePanel')) $('togglePanel').onclick = () => {
  const p = $('panel');
  const open = p.classList.toggle('open');
  $('togglePanel').classList.toggle('on', open);
  document.body.classList.toggle('panel-open', open);
  drawSparks();
};
if($('gameBtn')) $('gameBtn').onclick = () => { if(window.BPSKGame) window.BPSKGame.open(); };
document.addEventListener('paste', e => {
  const items = [...((e.clipboardData && e.clipboardData.files) || [])];
  if(items.length){ e.preventDefault(); sendFiles(items); }
});
['dragenter','dragover'].forEach(t => stream.addEventListener(t, e => {
  e.preventDefault(); stream.classList.add('drag');
}));
['dragleave','drop'].forEach(t => stream.addEventListener(t, e => {
  e.preventDefault();
  if(t === 'drop' && e.dataTransfer) sendFiles(e.dataTransfer.files);
  stream.classList.remove('drag');
}));

// ---------------------------------------------------------------- demo mode
// With no radio answering, the page runs a self-contained mock so the layout
// can be reviewed with no hardware. The banner makes it unmistakable.
let demoId = 100;
function startDemo(){
  if(S.demo) return;
  S.demo = true;
  banner('demo', 'Demo mode - no radio process on this port. Start the flowgraph and reload to go live.');
  S.nick = 'Rivija'; S.myAddr = 1;
  applyPeers([
    {addr:0, nick:'Everyone', group:true, online:true, members:4, keys:'3/3', secure:'secure', unread:0},
    {addr:2, nick:'Pasindu', online:true, hub:true, secure:'secure', unread:0},
    {addr:3, nick:'Sandaru', online:true, hub:false, secure:'secure', unread:2},
    {addr:4, nick:'Bench D', online:true, hub:false, secure:'idle', unread:0},
    {addr:5, nick:'Node E', online:false, hub:false, secure:'idle', unread:0}
  ], 0);
  const t = Date.now()/1000;
  [
    {id:'d1',dir:'sys',kind:'system',level:'info',ts:t-300,peer:null,
     text:'hub 2 heard (term 1) - ranging'},
    {id:'d2',dir:'sys',kind:'system',level:'info',ts:t-298,peer:null,
     text:'admitted by hub 2 - loop latency 71.3 ms, timing error 0 samples'},
    {id:'g1',dir:'in',kind:'text',nick:'Pasindu',addr:2,peer:0,state:'received',ts:t-240,
     ref:[2,11],reactions:{'\u{1F44D}':[1,3]},
     text:'Hub here. Group channel is up - one transmission reaches all of you.'},
    {id:31,dir:'out',kind:'text',nick:'Rivija',addr:1,peer:0,state:'delivered',ts:t-220,
     ref:[1,31],audience:[2,3,4],dlv:[2,3,4],seen:[2,3],reactions:{},
     text:'Spectrum on f_up looks clean. Anyone up for a game while the files go through?'},
    {id:'g2',dir:'in',kind:'text',nick:'Sandaru',addr:3,peer:0,state:'received',ts:t-200,
     ref:[3,7],reactions:{'\u{1F525}':[1]},reply:{ref:[1,31],quote:'Spectrum on f_up looks clean. Anyone up for a game',nick:'Rivija'},
     text:'Yes - open a Snakes & Ladders table, I will join.'},
    {id:'g3',dir:'in',kind:'file',nick:'Bench D',addr:4,peer:0,state:'received',ts:t-150,ref:[4,3],reactions:{},
     crc:'SHA 9f2c41aa', file:{name:'uplink_spectrum_910MHz.png',mime:'image/png',size:41210,url:DEMO_IMAGE},
     progress:{done:163,total:163}},
    {id:'g4',dir:'in',kind:'file',nick:'Pasindu',addr:2,peer:0,state:'received',ts:t-90,ref:[2,14],reactions:{},
     file:{name:'voice-20261011-101500.webm',mime:'audio/webm',size:14322,url:null},
     progress:{done:58,total:58}},
    {id:'d3',dir:'in',kind:'text',nick:'Sandaru',addr:3,peer:3,state:'received',ts:t-60,ref:[3,5],reactions:{},
     text:'(direct) the 5% loss test passed on my side too.'},
    {id:32,dir:'out',kind:'text',nick:'Rivija',addr:1,peer:3,state:'delivered',read:true,ts:t-40,ref:[1,32],reactions:{},
     text:'Great - pairwise stays end-to-end sealed, the hub only relays.'}
  ].forEach(render);
  [[t-300,'[mac] hub 2 heard (term 1) - ranging'],
   [t-298,'[mac] admitted by hub 2'],
   [t-290,'group channel: my key at 3/3 nodes']
  ].forEach(l => addLog(l[1], l[0]));
  let k = 0;
  setInterval(() => {
    k++;
    const snr = 24.6 + 2.5*Math.sin(k/9) + (Math.random()-.5)*0.9;
    applyStats({
      nick:'Rivija', my_addr:1, radio:{snr_db:snr, level_db:-31 + 2*Math.sin(k/13), locked:true},
      tx_bps: 96000 + 40000*Math.sin(k/7), rx_bps: 41000 + 17000*Math.cos(k/5),
      per: clamp(0.6 + 0.5*Math.sin(k/11), 0, 100),
      tx_frames: 1902+k*9, rx_valid: 1744+k*6, retx: 4+((k/9)|0), rx_bad: 3,
      ack_tx: 731+k*2, ack_rx: 802+k*2, rx_dup: 1, dropped: 0, frag_lost: 0,
      file_rounds: 0, queued: (k%5===0)?12:0, inflight: (k%5===0)?40:4,
      tx_payload_bytes: 168200+k*1600, rx_payload_bytes: 70600+k*600,
      uptime: 303+k, revision:'r7.1-group', window: 128, fast_retx: 3, rx_skipped: 0,
      frag_size:256, max_retries:5,
      peers: {'3': {rto: 1.0, srtt: 0.46}},
      mac: {role:'member', admitted:true, hub:2, term:1, cycle: 1200+k*5, lead:2,
            C:200000, lam:71300, last_err:0, f_down:905.2e6, f_up:910.2e6,
            online:[2,3,4], stats:{map_rx:1200+k*5, map_missed:3, bursts_tx:420+k*3,
            cont_ok:14, cont_fail:2, late:0}},
      group: {kid: 0x3fa1, secure:true, online:3, our_key_at:3, keys_from:3, inflight:0, queued:0,
              srtt:0.34, rto:0.8, sign_fp:'7c1e90a4d2b35f60',
              stats:{tx:41+k, resent:2, echoed:41+k, rx:96+k*2, rx_dup:3, nack_tx:4, esc_tx:0,
                     lost:0, rx_auth_fail:0, rx_unsigned:0}},
      security:{enabled:true, state:'secure', backend:'cryptography',
        suite:'Noise_KK_25519_ChaChaPoly_SHA256', my_fp:'3f1a 90c2 7d4e b815',
        peer_fp:'c07e 2b91 55a0 d3f6', session_age: 143+k, rekey_in: 457-k,
        sessions: 3, stats:{sealed_tx: 1902+k*9, opened_rx: 1744+k*6,
        auth_fail: 0, replay: 0, plain_dropped: 0}}
    });
  }, 900);
  if(window.BPSKGame) window.BPSKGame.demo();
  setTimeout(() => onTyping({peer:0, addr:3, nick:'Sandaru'}), 2500);
}
function demoSend(text, reply){
  const id = ++demoId, peer = S.selected;
  const grp = isGroup(peer);
  const m = {id:id, dir:'out', kind:'text', nick:S.nick, addr:1, peer:peer, text:text,
             state:'queued', ts:Date.now()/1000, secure:true, ref:[1,id], reactions:{}};
  if(reply) m.reply = {ref: reply.ref, quote: String(reply.text || (reply.file||{}).name || '').slice(0, 60),
                       nick: reply.nick || peerNick(reply.addr)};
  if(grp) Object.assign(m, {audience:[2,3,4], dlv:[], seen:[]});
  render(m);
  setTimeout(() => { m.state='sent'; render(m); }, 400);
  setTimeout(() => { m.state='delivered'; if(grp){ m.dlv=[2,3,4]; } render(m); }, 1100);
  setTimeout(() => { if(grp){ m.seen=[2,3]; } else { m.read = true; } render(m); }, 2600);
  setTimeout(() => render({id:'d'+(++demoId), dir:'in', kind:'text', peer:peer,
    nick: grp ? 'Sandaru' : peerNick(peer), addr: grp ? 3 : peer, state:'received',
    ts:Date.now()/1000, secure:true, ref:[grp ? 3 : peer, demoId], reactions:{},
    text:'(demo) heard you via the hub - ' + text.slice(0,48)}), 2000);
}
function demoFile(f, to){
  const id = ++demoId, url = URL.createObjectURL(f);
  const m = {id:id, dir:'out', kind:'file', nick:S.nick, addr:1, peer:to,
             state:'sending', secure:true, ref:[1,id], reactions:{},
             file:{name:f.name, mime:f.type, size:f.size, url:url},
             progress:{done:0, total:Math.max(1, Math.ceil(f.size/254))},
             ts:Date.now()/1000};
  if(isGroup(to)) Object.assign(m, {audience:[2,3,4], dlv:[], seen:[]});
  render(m);
  const step = () => {
    m.progress.done = Math.min(m.progress.total,
                               m.progress.done + Math.ceil(m.progress.total/12));
    if(m.progress.done >= m.progress.total){
      m.state='delivered'; if(m.audience) m.dlv = [2,3,4]; render(m);
    }
    else { render(m); setTimeout(step, 240); }
  };
  setTimeout(step, 300);
}

// --------------------------------------------------- shared with game.js
window.BPSK = {
  esc: esc, S: S, post: post, localNote: localNote, peerNick: peerNick,
  isDemo: () => S.demo,
  select: select
};

// -------------------------------------------------------------------- start
// On a narrow screen the telemetry column would cover the conversation.
if(window.innerWidth < 960 && $('panel') && $('panel').classList.contains('open')){
  $('panel').classList.remove('open');
  if($('togglePanel')) $('togglePanel').classList.remove('on');
}
connect();
setTimeout(() => { if(!sawHello) startDemo(); }, 1200);
resize(); drawSparks();
})();
