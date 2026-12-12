"""
Application layer for the r7.1 multi-node BPSK radio.

Layering
--------
    chat_ui.html          browser: conversations, game, telemetry
        | HTTP + Server-Sent Events on 127.0.0.1
    bpsk_app.py           this file: envelope, peers, chat model, receipts,
        |                 history, Snakes & Ladders tables
        | pull(budget) / mac_rx(frame)
    bpsk_link.py          multi-peer Selective Repeat ARQ, file transfer
    bpsk_secure.py        end-to-end encryption: Noise KK session per peer
    bpsk_group.py         r7.1: the group channel - sender keys, signatures,
                          reliable broadcast stream, group files
    bpsk_mac.py           hub / member MAC, grants, relay, election
    bpsk_phy.py           DBPSK burst modem

Like the layers below it, this module imports nothing from GNU Radio, so the
whole application runs without a radio (bpsk_offline_demo.py, the tests).
Only the standard library is used.

Application envelope, version 2 (r7.1), inside a pairwise link DATA payload
or a group APP frame:

    byte  0        : 0x9A magic
    byte  1        : app version (4b) = 2 | app frame type (4b)
    bytes 2-5      : message id, uint32 big-endian, sender-scoped
    byte  6        : part index of a multi-frame message
    byte  7        : number of parts
    byte  8        : sender nickname length N
    bytes 9..      : nickname, utf-8
    next byte      : extension length E (r7.1)
    next E bytes   : extension, compact JSON (a reply's reference and quote)
    rest           : this part's payload

Conversations: a peer address (pairwise, end-to-end sealed per pair) or 0,
the group channel ("Everyone"), which every node on the air receives.
"""

import hashlib
import json
import mimetypes
import os
import re
import struct
import threading
import time
from collections import deque, OrderedDict

import bpsk_game as game
import bpsk_group as group
import bpsk_history as histmod
import bpsk_link as link
import bpsk_mac as mac
import bpsk_secure as secure

APP_MAGIC = 0x9A
APP_VERSION = 2

AT_TEXT = 0x1
AT_PRESENCE = 0x2
AT_GKEY = 0x3          # pairwise: my group sender key (bpsk_group)
AT_GKEYREQ = 0x4       # pairwise: send me your group key
AT_GREPAIR = 0x5       # pairwise: resend these group frames
AT_RECEIPT = 0x6       # pairwise: read receipts
AT_TYPING = 0x7        # pairwise: typing indicator
AT_REACT = 0x8         # pairwise or group: reaction on a message
AT_GAME = 0x9          # group: Snakes & Ladders
GROUP_CTL = {AT_GKEY: 'gkey', AT_GKEYREQ: 'gkeyreq', AT_GREPAIR: 'grepair'}
CTL_TYPE = {v: k for k, v in GROUP_CTL.items()}

GROUP = 0                        # conversation id of the group channel
GROUP_NAME = 'Everyone'

MAX_PARTS = 255
MAX_EXT = 120
STATS_INTERVAL = 0.25            # seconds between telemetry pushes to the UI
EVENT_BACKLOG = 2000             # SSE events retained for reconnecting clients
MAX_UPLOAD = 8 * 1024 * 1024     # bytes accepted from the browser in one POST
MAX_FILE_TOKENS = 4000           # attachment URLs retained; oldest evicted
PART_TIMEOUT = 60.0              # seconds before an incomplete multi-part text is dropped
TYPING_GAP = 3.0
HISTORY_LOAD = 3000

_SPACES = re.compile(r'\s+')
_UNSET = object()


def _dbpsk_cost(link_len, dst=None):
    """Airtime of a link frame when the MAC gives no cost model (DBPSK)."""
    return mac.frame_cost(link_len)


def _safe_filename(name):
    """Sanitise a local filename without discarding non-Latin scripts."""
    name = _SPACES.sub('_', link.clean_name(name or '').strip())
    return name if name and name != 'unnamed' else 'file'


def pack_envelope(atype, mid, part, parts, nick, body, ext=b''):
    nick_b = nick.encode('utf-8', 'replace')[:32]
    ext = bytes(ext or b'')[:MAX_EXT]
    return (bytes([APP_MAGIC, ((APP_VERSION & 0xF) << 4) | (atype & 0xF)])
            + struct.pack('!I', mid & 0xFFFFFFFF)
            + bytes([part & 0xFF, parts & 0xFF, len(nick_b)])
            + nick_b + bytes([len(ext)]) + ext + body)


def unpack_envelope(payload):
    """Decode an application envelope, or None if this is not one."""
    if len(payload) < 10 or payload[0] != APP_MAGIC:
        return None
    if (payload[1] >> 4) != APP_VERSION:
        return None
    atype = payload[1] & 0x0F
    mid = struct.unpack('!I', payload[2:6])[0]
    part, parts, nlen = payload[6], payload[7], payload[8]
    if len(payload) < 10 + nlen:
        return None
    nick = payload[9:9 + nlen].decode('utf-8', 'replace')
    elen = payload[9 + nlen]
    if len(payload) < 10 + nlen + elen:
        return None
    ext = payload[10 + nlen:10 + nlen + elen]
    return {'type': atype, 'mid': mid, 'part': part, 'parts': parts,
            'nick': nick, 'ext': ext, 'body': payload[10 + nlen + elen:]}


def _no_constant(name):
    raise ValueError('non-finite number %s' % name)


def _jload(raw):
    """JSON from a peer: no NaN/Infinity, never raises past ValueError."""
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8')
    return json.loads(raw, parse_constant=_no_constant)


def _int(v, lo=0, hi=0xFFFFFFFF):
    """An integer field from a peer, or None (bools, floats, junk refused)."""
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if lo <= v <= hi else None


def _cjson(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=False
                      ).encode('utf-8')


def _utf8_cut(text, nbytes):
    """text cut to at most nbytes of UTF-8, on a character boundary."""
    raw = text.encode('utf-8')
    if len(raw) <= nbytes:
        return text
    return raw[:nbytes].decode('utf-8', 'ignore')


def _split_utf8(raw, size):
    """Split UTF-8 bytes into chunks of at most size, never inside a
    character, so every part decodes on its own."""
    out = []
    i = 0
    while i < len(raw):
        j = min(len(raw), i + size)
        while j < len(raw) and j > i and (raw[j] & 0xC0) == 0x80:
            j -= 1
        if j == i:
            j = min(len(raw), i + size)
        out.append(raw[i:j])
        i = j
    return out or [b'']


class ChatApp(object):
    """Peers, chat model, receipts and telemetry on top of a LinkState.

    The radio thread drives mac_rx / mac_pull / on_tick. The HTTP threads only
    call submit() and the read-only accessors, which take the same lock, so no
    radio call is re-entered from a request handler.
    """

    def __init__(self, my_addr=1, nick=None, store_dir=None, max_retries=5,
                 frag_size=256, security=True, keys_dir=None,
                 create_keys=False, window=128, peer_addr=None,
                 tx_freq=0.0, rx_freq=0.0, history=True, group_eager=True):
        self.store_dir = os.path.abspath(store_dir or 'chat_files')
        try:
            os.makedirs(self.store_dir, exist_ok=True)
        except OSError:
            self.store_dir = os.path.abspath('.')
        self.link = link.LinkState(my_addr, max_retries, frag_size,
                                   rx_dir=self.store_dir, window=window)
        self.my_addr = self.link.my_addr
        self.nick = (nick or ('Node %d' % my_addr)).strip()[:32]
        self.tx_freq = float(tx_freq or 0.0)
        self.rx_freq = float(rx_freq or 0.0)

        # Set by bpsk_node.Node: can a frame to dst be delivered now, the
        # MAC's telemetry, the hub's address. Defaults let the app run on its
        # own in tests.
        self.reachable = lambda dst: True
        self.mac_info = lambda: None
        self.hub_addr = lambda: None

        # End-to-end encryption. Fails CLOSED: with security asked for and
        # unusable keys, nothing but MAC control frames is transmitted.
        self.sec = None
        self.sec_error = None
        self.keys_dir = None
        self.roster = None
        if security:
            self.keys_dir = os.path.abspath(
                keys_dir or os.path.join(os.path.dirname(self.store_dir),
                                         'keys'))
            try:
                store = secure.KeyStore(self.keys_dir, my_addr,
                                        create=create_keys)
                self.sec = secure.SecureLink(my_addr, store)
                self.link.seal_overhead = secure.SEAL_OVERHEAD
                self.roster = store
            except (secure.KeyError_, RuntimeError, OSError) as exc:
                self.sec_error = str(exc)
        self.link.tx_gate = self._gate

        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._inbox = deque()            # commands from the HTTP threads
        self._events = deque(maxlen=EVENT_BACKLOG)
        self.logs = deque(maxlen=300)
        self._event_seq = 0
        self._closed = False
        self._outbox = []                # ('log', str) for the radio console
        self._ctl = deque()              # sealed / handshake / repair frames
        self._clock = time.time()        # radio time of the latest entry call
        # Ids the app makes up (incoming, system lines) carry this process's
        # tag, so they never collide with stored ones after a restart.
        self._boot = os.urandom(3).hex()
        self._seen_g = OrderedDict()     # (origin, mid) of group texts shown
        self._faults = 0
        self._last_fault_log = -1e9

        # r7.1: the group channel.
        self.group = group.GroupLink(
            self.my_addr, secure=security, rx_dir=self.store_dir,
            frag_size=frag_size,
            network=self.sec.keys.network if self.sec else 'bpsk-lab')
        self.group.can_send = lambda: (self.sec_error is None
                                       and self.reachable(link.BROADCAST))
        self.group.new_mid = self._new_mid
        self._bulk_toggle = False
        # Hand out the group key soon after joining, so the first group
        # message does not wait for N-1 handshakes (SPEC_r7.1 section 3.3).
        self.group_eager = bool(group_eager)
        self._eager_at = None

        self.messages = []
        self._by_mid = {}                # our outgoing messages by mid
        self._by_id = {}                 # every message by its UI id
        self._by_ref = {}                # (conversation, origin, mid) -> msg
        self._rx_parts = {}
        self._files = OrderedDict()
        self._file_seq = 0
        # Our message ids are sender-scoped references ([addr, mid]): start
        # somewhere random so a restart without history does not reuse them.
        self._next_mid = struct.unpack('!I', os.urandom(4))[0] % 0x40000000 + 1
        self._pending_file = {}          # dst -> deque of prepared attachments
        self._active_tx_file = {}        # dst -> mid
        self._rx_msgs = {}               # src -> inbound transfer message
        self._g_rx_files = {}            # (origin, fid) -> inbound group file
        self._g_out = deque(maxlen=1000)  # our group messages, for receipts
        self._unread_rx = {}             # peer -> its mids we have not read
        self._typing_tx = {}             # conversation -> last typing sent
        self._lost_note = {}

        # Peers: the group channel, everyone in the roster, anyone heard.
        self.peers = {}
        self.online = set()
        self.selected = GROUP if peer_addr is None else peer_addr
        self.peers[GROUP] = {'addr': GROUP, 'nick': GROUP_NAME, 'group': True,
                             'online': False, 'unread': 0,
                             'secure': 'idle', 'hub': False,
                             'members': 1, 'keys': '0/0'}
        if self.roster is not None:
            for addr, entry in self.roster.nodes.items():
                if addr != self.my_addr:
                    self._peer(addr, entry.get('name') or None)
        if peer_addr is not None:
            self._peer(peer_addr)
        self.mac_role = None
        self.hub = None

        self.game = game.SnakesManager(self.my_addr, self._game_send,
                                       nick=self._nick_of,
                                       online=lambda: set(self.online))

        self.radio = {'snr_db': None, 'level_db': None, 'evm': None,
                      'locked': False, 'ts': 0.0}
        self.started = time.time()
        self._last_stats_push = 0.0
        self._rate = {'t': 0.0, 'tx': 0, 'rx': 0, 'tx_bps': 0.0, 'rx_bps': 0.0}

        self.history = None
        # BPSK_HISTORY=0 in the environment turns it off without touching the
        # flowgraph (the GRC block builds the app with the default).
        if os.environ.get('BPSK_HISTORY', '').strip() in ('0', 'off', 'no'):
            history = False
        if history:
            try:
                self.history = histmod.History(
                    os.path.join(self.store_dir, 'history.sqlite'))
                self._restore(self.history.load(HISTORY_LOAD))
            except Exception as exc:                     # noqa: BLE001
                self.history = None
                self._log('history disabled: %s' % exc)

    # ------------------------------------------------------------ peers
    def _peer(self, addr, name=None):
        addr = int(addr) & 0xFF
        p = self.peers.get(addr)
        if p is None:
            p = self.peers[addr] = {'addr': addr,
                                    'nick': name or ('Node %d' % addr),
                                    'online': addr in self.online,
                                    'unread': 0, 'secure': 'idle',
                                    'hub': False}
        elif name and p['nick'].startswith('Node ') and addr != GROUP:
            p['nick'] = name
        return p

    def _nick_of(self, addr):
        if addr == self.my_addr:
            return self.nick
        p = self.peers.get(addr)
        return p['nick'] if p else 'Node %d' % addr

    def _group_row(self):
        g = self.peers[GROUP]
        now = self._clock
        snap = self.group.snapshot(now)
        g['online'] = bool(self.online)
        g['members'] = len(self.online) + 1
        g['keys'] = '%d/%d' % (snap['our_key_at'], snap['online'])
        if self.sec is None:
            g['secure'] = 'plain' if self.sec_error is None else 'no-key'
        elif not self.online:
            g['secure'] = 'idle'
        elif (snap['our_key_at'] >= snap['online']
              and snap['keys_from'] >= snap['online']):
            g['secure'] = 'secure'
        elif self.group.active(now):
            g['secure'] = 'handshaking'
        else:
            g['secure'] = 'idle'
        return g

    def peers_payload(self):
        with self._lock:
            return [dict(p) for _, p in sorted(self.peers.items())]

    def _emit_peers(self):
        self._group_row()
        self._emit('peers', peers=[dict(p) for _, p in sorted(self.peers.items())],
                   selected=self.selected)

    def _gate(self, dst, now):
        """Frames to dst may be sent now: dst reachable and keyed."""
        if self.sec_error is not None:
            return False
        if not self.reachable(dst):
            return False
        if self.sec is None:
            return True
        return self.sec.ready(dst, now)

    # ------------------------------------------------------------ event bus
    def _emit(self, kind, **payload):
        with self._cv:
            self._event_seq += 1
            payload['type'] = kind
            self._events.append((self._event_seq, payload))
            self._cv.notify_all()

    def events_since(self, seq, timeout=25.0):
        deadline = time.time() + timeout
        with self._cv:
            while not self._closed:
                if self._events and self._events[-1][0] > seq:
                    out = [e for e in self._events if e[0] > seq]
                    return out[-1][0], [e[1] for e in out]
                remaining = deadline - time.time()
                if remaining <= 0:
                    return seq, []
                self._cv.wait(min(remaining, 1.0))
            return seq, []

    def current_seq(self):
        with self._lock:
            return self._event_seq

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        if self.history is not None:
            self.history.flush(2.0)
            self.history.close()

    def take_actions(self):
        """Console actions produced outside on_tick (MAC callbacks)."""
        out, self._outbox = self._outbox, []
        return out

    # -------------------------------------------------------------- helpers
    def _uid(self, prefix):
        return '%s%s-%d' % (prefix, self._boot, self._event_seq + 1)

    def _new_mid(self):
        with self._lock:
            mid = self._next_mid
            self._next_mid = (self._next_mid + 1) & 0xFFFFFFFF or 1
            return mid

    def _register_file(self, path, mime=None):
        self._file_seq += 1
        token = 'f%d' % self._file_seq
        self._files[token] = (path, mime)
        while len(self._files) > MAX_FILE_TOKENS:
            self._files.popitem(last=False)
        return token

    def file_path(self, token):
        with self._lock:
            entry = self._files.get(token)
        return entry[0] if entry else None

    def file_entry(self, token):
        with self._lock:
            return self._files.get(token) or (None, None)

    def _index(self, msg):
        self._by_id[str(msg.get('id'))] = msg
        ref = msg.get('ref')
        if ref and msg.get('peer') is not None:
            try:
                self._by_ref[(int(msg['peer']), int(ref[0]), int(ref[1]))] = msg
            except (TypeError, ValueError, IndexError):
                pass

    def _forget(self, old):
        old['_gone'] = True
        self._by_id.pop(str(old.get('id')), None)
        ref = old.get('ref')
        if ref and old.get('peer') is not None:
            try:
                self._by_ref.pop((int(old['peer']), int(ref[0]), int(ref[1])),
                                 None)
            except (TypeError, ValueError, IndexError):
                pass
        if isinstance(old.get('id'), int):
            self._by_mid.pop(old['id'], None)

    def _add(self, msg):
        with self._lock:
            msg.setdefault('ts', time.time())
            msg.setdefault('state', 'info')
            self.messages.append(msg)
            if len(self.messages) > 5000:
                for old in self.messages[:1000]:
                    self._forget(old)
                del self.messages[:1000]
            self._index(msg)
            if self.history is not None:
                self.history.put(msg)
            self._emit('message', message=msg)
        return msg

    def _touch(self, msg, **fields):
        with self._lock:
            msg.update(fields)
            if msg.get('_gone'):
                return               # cleared with /clear: nothing comes back
            if self.history is not None:
                self.history.put(msg)
            self._emit('message', message=dict(msg))

    def _system(self, text, level='info', peer=None):
        with self._lock:
            return self._add({'id': self._uid('sys'),
                              'dir': 'sys', 'kind': 'system', 'text': text,
                              'level': level, 'peer': peer})

    def _log(self, line):
        stamp = time.time()
        self._outbox.append(('log', line))
        with self._lock:
            for ln in str(line).splitlines():
                self.logs.append((round(stamp, 3), ln))
                self._emit('log', line=ln, t=round(stamp, 3))

    def _unread(self, peer):
        p = self.peers.get(peer)
        if p is not None and peer != self.selected:
            p['unread'] += 1
            self._emit_peers()

    def _restore(self, msgs):
        """Messages from history.sqlite: re-index, re-link attachments."""
        top = 0
        for m in msgs:
            if m.get('dir') == 'out' and m.get('state') in (
                    'queued', 'sent', 'sending'):
                if not (m.get('peer') == GROUP and m.get('state') == 'sent'):
                    m['state'] = 'interrupted'
                    m['note'] = 'the radio stopped before this was confirmed'
            if m.get('dir') == 'in' and m.get('state') == 'receiving':
                m['state'] = 'incomplete'
            f = m.get('file')
            if isinstance(f, dict):
                path = f.get('path')
                f['url'] = ('/file/' + self._register_file(path, f.get('mime'))
                            if path and os.path.isfile(path) else None)
            if m.get('dir') == 'out' and isinstance(m.get('id'), int):
                top = max(top, m['id'])
                self._by_mid[m['id']] = m
            m['restored'] = True
            self.messages.append(m)
            self._index(m)
        if top:
            self._next_mid = (top + 1) & 0xFFFFFFFF or 1

    # ------------------------------------------------- outbound (UI thread)
    def submit(self, kind, **kw):
        """Thread-safe hand-off from an HTTP handler to the radio thread."""
        mid = self._new_mid() if kind in ('text', 'file') else None
        with self._lock:
            if kind in ('text', 'file') and kw.get('to') is None:
                kw['to'] = self.selected
        if kind == 'file':
            if kw.get('to') is None:
                self._system('select a conversation before attaching a file',
                             'warn')
                return mid
            prepared = self._prepare_attachment(mid, kw.get('name', 'file'),
                                                kw.get('mime', ''),
                                                kw.get('data', b''))
            if prepared is None:
                return mid
            prepared['to'] = kw['to']
            kw = prepared
        with self._lock:
            self._inbox.append(dict(kw, kind=kind, mid=mid))
            self._cv.notify_all()
        return mid

    def _prepare_attachment(self, mid, name, mime, data):
        """Stage and fragment an attachment. Never call from the radio thread."""
        name = _safe_filename(name)
        mime = mime or mimetypes.guess_type(name)[0] or 'application/octet-stream'
        path = os.path.join(self.store_dir, 'tx_%d_%s' % (mid, name))
        try:
            with open(path, 'wb') as fh:
                fh.write(data)
        except OSError as exc:
            self._system('could not stage %s: %s' % (name, exc), 'error')
            return None
        frags, crc = link.segment(data, self.link.frag_size)
        with self._lock:
            meta = json.dumps({'n': self.nick, 'm': mime, 'i': mid,
                               't': round(time.time(), 3)},
                              separators=(',', ':')
                              ).encode('utf-8')[:link.MAX_FILE_META]
            nick = self.nick
        items = link.build_file_items(len(data), len(frags), name, meta,
                                      crc, frags, mid)
        # Group copy: fragments 16 bytes shorter (each carries the next
        # one's hash), the hash chain, SHA-256, and metadata that fits one
        # signed FSTART - shortened field by field, never cut mid-JSON.
        step = self.link.frag_size - group.CHAIN_LEN
        gfrags = [data[i:i + step] for i in range(0, len(data), step)] or [b'']
        room = self.group.meta_room()
        info = {'name': name, 'm': mime[:60], 'n': nick, 'i': mid}
        gmeta = _cjson(info)
        for field, floor in (('name', 12), ('n', 8), ('m', 24), ('name', 4)):
            while len(gmeta) > room and len(info[field]) > floor:
                info[field] = info[field][:-1]
                gmeta = _cjson(info)
        if len(gmeta) > room:
            gmeta = _cjson({'name': 'file', 'i': mid})
        return {'name': name, 'mime': mime, 'data': data, 'path': path,
                'frags': frags, 'crc': crc, 'size': len(data),
                'meta': meta, 'items': items, 'gfrags': gfrags,
                'gchain': (group.file_chain(mid, gfrags)
                           if len(gfrags) <= 0xFFFF else None),
                'sha': hashlib.sha256(data).digest(), 'gmeta': gmeta}

    def _sendfile_worker(self, path, to):
        try:
            with open(path, 'rb') as fh:
                data = fh.read()
        except OSError as exc:
            self._system('could not read %s: %s' % (path, exc), 'error')
            return
        self.submit('file', name=os.path.basename(path), mime='', data=data,
                    to=to)

    def _drain_inbox(self, now):
        while True:
            with self._lock:
                if not self._inbox:
                    return
                job = self._inbox.popleft()
            kind = job['kind']
            if kind == 'text':
                self._send_text(job['mid'], job.get('text', ''), now,
                                job.get('to'), job.get('reply'))
            elif kind == 'file':
                self._queue_attachment(job, now)
            elif kind == 'command':
                self._console(job.get('text', ''), now)
            elif kind == 'select':
                self._select(job.get('peer'), now)
            elif kind == 'nick':
                with self._lock:
                    self.nick = (job.get('nick') or self.nick).strip()[:32] \
                        or self.nick
                    self._emit('identity', nick=self.nick)
            elif kind == 'react':
                self._react(job.get('id'), job.get('emoji'), now)
            elif kind == 'read':
                self._read(job.get('peer'), now)
            elif kind == 'typing':
                self._typing(job.get('peer'), now)
            elif kind == 'game':
                self._game_action(job.get('action'), now)

    def _select(self, peer, now):
        with self._lock:
            if peer is None:
                return
            peer = int(peer) & 0xFF
            if peer == self.my_addr:
                return
            p = self._peer(peer) if peer != GROUP else self.peers[GROUP]
            p['unread'] = 0
            self.selected = peer
            self._emit_peers()
        if peer == GROUP:
            self._group_actions(self.group.activate(now), now)
        elif self.sec is not None and self.reachable(peer):
            self.sec.want(peer, now)

    def _reply_ext(self, reply_id):
        """(extension bytes, reply dict) for a reply to message reply_id."""
        if reply_id is None:
            return b'', None
        target = self._by_id.get(str(reply_id))
        if target is None or not target.get('ref'):
            return b'', None
        quote = target.get('text') or (target.get('file') or {}).get('name') \
            or ''
        quote = _SPACES.sub(' ', quote).strip()
        qn = target.get('nick') or self._nick_of(target['ref'][0])
        info = {'r': list(target['ref']), 'q': _utf8_cut(quote, 60),
                'qn': _utf8_cut(qn, 24)}
        ext = _cjson(info)
        while len(ext) > MAX_EXT and info['q']:
            info['q'] = info['q'][:-4]
            ext = _cjson(info)
        return ext, {'ref': info['r'], 'quote': info['q'], 'nick': info['qn']}

    def _send_text(self, mid, text, now, dst, reply_id=None):
        text = (text or '').strip()
        if not text:
            return
        if dst is None:
            self._system('select a conversation first (/to <address> or '
                         '/to all)', 'warn')
            return
        with self._lock:
            ext, reply = self._reply_ext(reply_id)
            grp = dst == GROUP
            if not grp:
                self._peer(dst)
            nick_len = len(self.nick.encode('utf-8', 'replace')[:32])
            room = self.group.text_room() if grp else self.link.frag_size
            chunk = max(32, room - 10 - nick_len - len(ext))
            parts = _split_utf8(text.encode('utf-8'), chunk)
            if len(parts) > MAX_PARTS:
                parts = parts[:MAX_PARTS]
                self._system('message truncated to %d frames' % MAX_PARTS,
                             'warn', peer=dst)
            msg = {'id': mid, 'dir': 'out', 'kind': 'text',
                   'nick': self.nick, 'addr': self.my_addr,
                   'peer': dst, 'text': text, 'state': 'queued',
                   'tries': 1, 'frames': len(parts), 'acked': 0,
                   'secure': self.sec is not None,
                   'ref': [self.my_addr, mid], 'reactions': {}}
            if reply:
                msg['reply'] = reply
            if grp:
                msg.update(audience=sorted(self.online), dlv=[], seen=[],
                           echoed=0, gctr=None)
            msg = self._add(msg)
            self._by_mid[mid] = msg
            if grp:
                self._g_out.append(msg)
            frames = [pack_envelope(AT_TEXT, mid, i, len(parts), self.nick, p,
                                    ext if i == 0 else b'')
                      for i, p in enumerate(parts)]
        if grp:
            for env in frames:
                self._group_actions(self.group.send_app(env, now, mid=mid),
                                    now)
            return
        for frame in frames:
            self._consume(self.link.send_data(dst, frame, now, mid=mid), now)
        if self.sec is not None and self.reachable(dst):
            self.sec.want(dst, now)

    def _queue_attachment(self, job, now):
        mid, dst = job['mid'], job['to']
        with self._lock:
            token = self._register_file(job['path'], job['mime'])
            msg = {'id': mid, 'dir': 'out', 'kind': 'file',
                   'nick': self.nick, 'addr': self.my_addr,
                   'peer': dst, 'state': 'queued', 'tries': 1,
                   'secure': self.sec is not None,
                   'ref': [self.my_addr, mid], 'reactions': {},
                   'file': {'name': job['name'], 'mime': job['mime'],
                            'size': job['size'], 'url': '/file/' + token,
                            'path': job['path']},
                   'progress': {'done': 0, 'total': 0}}
            if dst == GROUP:
                msg.update(audience=sorted(self.online), dlv=[], seen=[],
                           gctr=None)
            msg = self._add(msg)
            self._by_mid[mid] = msg
            if dst == GROUP:
                self._g_out.append(msg)
            else:
                self._peer(dst)
                self._pending_file.setdefault(dst, deque()).append(job)
        if dst == GROUP:
            self._group_actions(self.group.send_file(
                mid, job['name'], job['size'], job['gfrags'], job['sha'],
                job['gmeta'], now, mid=mid, chain=job.get('gchain')), now)
            return
        if self.sec is not None and self.reachable(dst):
            self.sec.want(dst, now)
        self._start_next_file(dst, now)

    def _start_next_file(self, dst, now):
        """One transfer at a time per peer."""
        with self._lock:
            q = self._pending_file.get(dst)
            if self._active_tx_file.get(dst) is not None or not q:
                return
            if self.link.peer(dst).tx_file is not None:
                return
            job = q.popleft()
            self._active_tx_file[dst] = job['mid']
        self._consume(self.link.send_file(dst, job['name'], job['data'], now,
                                          meta=job['meta'], mid=job['mid'],
                                          prepared=(job['frags'], job['crc']),
                                          items=job['items']), now)

    # ---------------------------------------------- reactions, receipts ...
    def _send_small(self, conv, atype, body, now, label):
        """A one-frame app message to a peer or to the group."""
        env = pack_envelope(atype, self._new_mid(), 0, 1, self.nick, body)
        if conv == GROUP:
            self._group_actions(self.group.send_app(env, now, label=label),
                                now)
        else:
            self._consume(self.link.send_data(conv, env, now, label=label),
                          now)

    def _react(self, msg_id, emoji, now):
        emoji = str(emoji or '').strip()
        if not emoji or len(emoji.encode('utf-8')) > 16:
            return
        with self._lock:
            msg = self._by_id.get(str(msg_id))
            if (msg is None or not msg.get('ref')
                    or msg.get('kind') not in ('text', 'file')):
                return
            conv = msg.get('peer')
            on = self._apply_reaction(msg, self.my_addr, emoji, None)
            body = _cjson({'t': msg['ref'], 'e': emoji, 'on': 1 if on else 0})
        self._send_small(conv, AT_REACT, body, now, 'react')

    def _apply_reaction(self, msg, who, emoji, on):
        """Toggle (on=None) or set who's reaction. Returns the new state."""
        r = dict(msg.get('reactions') or {})
        lst = list(r.get(emoji) or [])
        if on is None:
            on = who not in lst
        if on and who not in lst:
            lst.append(who)
        if not on and who in lst:
            lst.remove(who)
        if lst:
            r[emoji] = lst
        else:
            r.pop(emoji, None)
        self._touch(msg, reactions=r)
        return on

    def _read(self, peer, now):
        try:
            peer = int(peer) & 0xFF
        except (TypeError, ValueError):
            return
        with self._lock:
            p = self.peers.get(peer)
            if p is not None and p.get('unread'):
                p['unread'] = 0
                self._emit_peers()
            mids = []
            if peer != GROUP and self._gate(peer, now):
                mids = self._unread_rx.pop(peer, [])
        if peer == GROUP:
            self.group.mark_read()
            return
        if mids:
            self._send_small(peer, AT_RECEIPT, _cjson({'r': mids[-60:]}), now,
                             'receipt')

    def _typing(self, peer, now):
        try:
            peer = int(peer) & 0xFF
        except (TypeError, ValueError):
            return
        if now - self._typing_tx.get(peer, -1e9) < TYPING_GAP:
            return
        self._typing_tx[peer] = now
        if peer == GROUP:
            self.group.send_typing(now)
        elif self._gate(peer, now):
            self._send_small(peer, AT_TYPING, b'', now, 'typing')

    # ------------------------------------------------------------ the game
    def _game_send(self, d):
        """Broadcast one game message (signed by the group layer)."""
        now = self._clock
        body = _cjson(d)
        nick_len = len(self.nick.encode('utf-8', 'replace')[:32])
        chunk = max(32, self.group.text_room() - 11 - nick_len)
        parts = [body[i:i + chunk] for i in range(0, len(body), chunk)]
        mid = self._new_mid()
        for i, part in enumerate(parts):
            env = pack_envelope(AT_GAME, mid, i, len(parts), self.nick, part)
            self._group_actions(self.group.send_app(env, now, label='game'),
                                now)

    def _game_action(self, action, now):
        if action not in ('new', 'join', 'start', 'roll', 'cancel'):
            return
        self._group_actions(self.group.activate(now), now)
        with self._lock:
            evs = self._guard('game action', self.game.action, action, now,
                              None, self.nick)
        self._game_events(evs)

    def _game_events(self, evs):
        for ev in evs:
            self._emit('game', game=ev['game'], move=ev.get('move'))
            if ev.get('note'):
                self._system(ev['note'], peer=GROUP)

    def game_payload(self):
        with self._lock:
            return self.game.snapshot()

    # ---------------------------------------------------------- console
    def _console(self, text, now):
        """Slash commands typed into the composer."""
        text = (text or '').strip()
        if not text:
            return
        cmd = text.split(None, 1)[0].lower()
        arg = text[len(cmd):].strip()
        if cmd == '/nick':
            if arg:
                with self._lock:
                    self.nick = arg[:32]
                    self._emit('identity', nick=self.nick)
                self._system('you are now "%s"' % self.nick)
            else:
                self._system('usage: /nick <name>', 'warn')
        elif cmd == '/to':
            if arg.lower() in ('all', 'everyone', 'group', '0'):
                self._select(GROUP, now)
                self._system('talking to everyone (group channel)')
                return
            try:
                self._select(int(arg), now)
                self._system('talking to %s' % self.peers[self.selected]['nick'])
            except (ValueError, KeyError):
                self._system('usage: /to <address> | /to all', 'warn')
        elif cmd == '/peers':
            for line in self._peers_report():
                self._system(line)
                self._log(line)
        elif cmd == '/clear':
            with self._lock:
                for m in self.messages:
                    m['_gone'] = True
                self.messages = []
                for d in (self._by_id, self._by_ref, self._by_mid,
                          self._rx_msgs, self._g_rx_files, self._unread_rx):
                    d.clear()
                self._g_out.clear()
                if self.history is not None:
                    self.history.clear()
                self._emit('reset')
        elif cmd == '/sendfile':
            path = os.path.expanduser(arg)
            if not arg or not os.path.isfile(path):
                self._system('no such file: %s' % (arg or '<none>'), 'warn')
                return
            threading.Thread(target=self._sendfile_worker,
                             args=(path, self.selected), daemon=True,
                             name='bpsk-sendfile').start()
        elif cmd == '/secure':
            for line in self._secure_report(now, arg):
                self._system(line)
                self._log(line)
        elif cmd == '/group':
            for line in self._group_report(now):
                self._system(line)
                self._log(line)
        elif cmd == '/game':
            act = arg.lower() or 'new'
            if act not in ('new', 'join', 'start', 'roll', 'cancel'):
                self._system('usage: /game new|join|start|roll|cancel', 'warn')
                return
            self._game_action(act, now)
        elif cmd == '/mac':
            for line in self._mac_report():
                self._system(line)
                self._log(line)
        elif cmd in ('/stats', '/help'):
            for kind, value in self.link.on_user(text, now):
                if kind == 'log':
                    self._system(value)
                    self._log(value)
        else:
            self._system('unknown command %s' % cmd, 'warn')

    def _peers_report(self):
        rows = []
        for addr, p in sorted(self.peers.items()):
            if addr == GROUP:
                continue
            rows.append('%3d  %-20s %s%s%s' % (
                addr, p['nick'], 'online' if p['online'] else 'offline',
                '  hub' if p['hub'] else '',
                '  <- selected' if addr == self.selected else ''))
        return rows or ['no peers known']

    def _group_report(self, now):
        s = self.group.snapshot(now)
        st = s['stats']
        rows = ['group channel: %s, key id %04x, our key at %d/%d nodes, '
                'their keys %d/%d' % ('sealed + signed' if s['secure']
                                      else 'PLAIN (security off)',
                                      s['kid'], s['our_key_at'], s['online'],
                                      s['keys_from'], s['online'])]
        rows.append('  sent %d (resent %d, echoed %d, failed %d)  received %d'
                    '  duplicates %d  auth failures %d'
                    % (st['tx'], st['resent'], st['echoed'], st['failed'],
                       st['rx'], st['rx_dup'], st['rx_auth_fail']))
        rows.append('  repair: NACKs %d, asked origins %d, served %d, lost %d'
                    '  echo SRTT %s s, timeout %.1f s'
                    % (st['nack_tx'], st['esc_tx'], st['repairs_sent'],
                       st['lost'], s['srtt'], s['rto']))
        return rows

    def _mac_report(self):
        m = self.mac_info()
        if not m:
            return ['MAC: not running']
        rows = ['MAC: %s, hub %s, term %s, cycle %s, lead %s'
                % (m['role'], m.get('hub'), m.get('term'), m.get('cycle'),
                   m.get('lead'))]
        if m['role'] == 'hub':
            for a, info in sorted(m.get('members', {}).items(),
                                  key=lambda kv: int(kv[0])):
                up, dn = info.get('up') or {}, info.get('down') or {}
                rows.append('  member %3s  timing err %s  up %s %s dB  down '
                            '%s %s dB  backlog %s/%s  bursts %s'
                            % (a, info['err'], up.get('mod'), up.get('snr'),
                               dn.get('mod'), dn.get('snr'), info['hi'],
                               info['bulk'], info['bursts']))
                for d, x in (('up', up), ('down', dn)):
                    if x.get('changes'):
                        rows.append('              %s: %s (%d change%s, '
                                    'QPSK loss %s)'
                                    % (d, x.get('why'), x['changes'],
                                       '' if x['changes'] == 1 else 's',
                                       '--' if x.get('loss') is None else
                                       '%.1f%%' % (100 * x['loss'])))
            rows.append('  broadcast %s, modulation %s; relay queue %d frames, '
                        'group cache %d frames'
                        % (m.get('group_mod'), m.get('modulation'),
                           m.get('relay_q', 0), m.get('gcache', 0)))
        else:
            up, dn = m.get('up') or {}, m.get('down') or {}
            rows.append('  admitted %s  loop latency %s samples  last ranging '
                        'error %s' % (m.get('admitted'), m.get('lam'),
                                      m.get('last_err')))
            rows.append('  link: up %s (%s dB at the hub), down %s (%s dB '
                        'here); QPSK frames heard %s, lost %s'
                        % (up.get('mod'), up.get('snr'), dn.get('mod'),
                           dn.get('snr'), dn.get('qok'), dn.get('qbad')))
        st = m['stats']
        rows.append('  MAPs tx/rx %d/%d missed %d  bursts tx/rx %d/%d  late %d'
                    '  contention %d ok %d fail %d  relayed %d dropped %d'
                    % (st['map_tx'], st['map_rx'], st['map_missed'],
                       st['bursts_tx'], st['bursts_rx'], st['late'],
                       st['cont_tx'], st['cont_ok'], st['cont_fail'],
                       st['relayed'], st['relay_drop']))
        rows.append('  pi/4-DQPSK frames tx %d rx %d lost %d, modulation '
                    'changes %d' % (st.get('qpsk_tx', 0), st.get('qpsk_rx', 0),
                                    st.get('qpsk_bad', 0),
                                    st.get('mod_changes', 0)))
        return rows

    def _secure_report(self, now, arg=''):
        if self.sec is None:
            return ['security: %s' % ('ERROR - ' + self.sec_error
                                      if self.sec_error else 'OFF')]
        try:
            addr = int(arg) if arg else self.selected
        except ValueError:
            addr = self.selected
        rows = ['security: Noise_KK_25519_ChaChaPoly_SHA256 (%s backend), '
                'my key %s, network "%s"'
                % (secure.C.BACKEND, self.sec.fingerprint(),
                   self.sec.keys.network)]
        for a in sorted(self.sec.peers):
            snap = self.sec.snapshot(now, a)
            age = snap['session_age']
            rows.append('  %3d %-12s key %s  session %s%s'
                        % (a, snap['state'], snap['peer_fp'] or 'NOT IN ROSTER',
                           '%.0f s old' % age if age is not None else 'none',
                           '  <- selected' if a == addr else ''))
        st = self.sec.stats
        rows.append('  sealed tx %d  opened rx %d  auth failures %d  replays %d'
                    '  unencrypted dropped %d  handshakes tx/rx %d/%d'
                    % (st['sealed_tx'], st['opened_rx'], st['auth_fail'],
                       st['replay'], st['plain_dropped'], st['hs_tx'],
                       st['hs_rx']))
        rows.append('  group: sender keys + Ed25519 signatures, signing key '
                    '%s' % self.group.snapshot(now)['sign_fp'])
        return rows

    # ------------------------------------------------- radio-thread entries
    def on_console(self, text, now):
        """Text from the GNU Radio edit box."""
        text = (text or '').strip()
        self._clock = now
        if text.startswith('/'):
            self._console(text, now)
        elif text:
            self._send_text(self._new_mid(), text, now, self.selected)
        return self.take_actions()

    def banner(self):
        text = self.link.banner()
        if self.sec is not None:
            text += ('\nsecurity: ON  Noise_KK_25519_ChaChaPoly_SHA256 [%s]  '
                     'my key %s  roster: %d nodes  (keys in %s)'
                     % (secure.C.BACKEND, self.sec.fingerprint(),
                        len(self.sec.keys.nodes), self.keys_dir))
            text += ('\ngroup channel: sender keys + Ed25519 signatures, '
                     'key id %04x' % self.group.kid)
        elif self.sec_error is not None:
            text += ('\nsecurity: ERROR - %s\nnothing but MAC control will be '
                     'transmitted until this is fixed (or security=False)'
                     % self.sec_error)
        else:
            text += '\nsecurity: OFF - frames are sent in the clear'
        if self.history is not None:
            text += '\nhistory: %s (plaintext on this disk)' % self.history.path
        return text

    def on_tick(self, now):
        self._clock = now
        self._drain_inbox(now)
        if self.sec is not None:
            for dst in self.link.wants():
                if self.reachable(dst):          # no handshakes into the void
                    self.sec.want(dst, now)
            self._sec_actions(self.sec.on_tick(now), now)
        self._consume(self.link.on_tick(now), now)
        if self.sec_error is None:
            self._guard('group tick', self._group_tick, now)
        self._guard('game tick', self._game_tick, now)
        for dst in list(self._pending_file):
            self._start_next_file(dst, now)
        self._sweep_rx_parts(now)
        self._push_stats(now)
        return self.take_actions()

    def _group_tick(self, now):
        if (self.group_eager and self.online
                and not self.group.active(now)
                and self.reachable(link.BROADCAST)):
            if self._eager_at is None:
                # Spread the handshakes of nodes that joined together.
                self._eager_at = now + 1.0 + (self.my_addr * 0.37) % 2.0
            elif now >= self._eager_at:
                self._eager_at = None
                self._group_actions(self.group.activate(now), now)
        self._group_actions(self.group.on_tick(now), now)

    def _game_tick(self, now):
        with self._lock:
            evs = self.game.tick(now)
        self._game_events(evs)

    # MAC interface ---------------------------------------------------------
    def frame_cost(self, plain_len, dst=None, cost=None):
        """On-air bytes of a plaintext link frame to dst once sealed."""
        return (cost or _dbpsk_cost)(plain_len + self.link.seal_overhead, dst)

    def mac_pull(self, budget, now, max_frames=None, cost=None):
        """Frames for the MAC, cheapest-to-wait last, within budget bytes.

        Order: handshakes and repair requests; link SACKs, retransmissions
        and chat; group resends, receipts and chat; then bulk (pairwise file
        fragments and group file fragments, alternating which goes first).
        cost(link_len, dst) is the MAC's airtime of a frame to dst (r7.2:
        it depends on the link's modulation); DBPSK when not given.
        """
        self._clock = now
        cost = cost or _dbpsk_cost
        frames = []
        rem = [int(budget)]
        while self._ctl and (max_frames is None or len(frames) < max_frames):
            raw, dst = self._ctl[0]
            if not self.reachable(dst):
                # A handshake for a peer that has left: the hub would only
                # drop it. SecureLink retries once the peer is back.
                self._ctl.popleft()
                continue
            c = cost(len(raw), dst)
            if c > rem[0]:
                break
            self._ctl.popleft()
            frames.append(raw)
            rem[0] -= c
            self.link.note_tx(len(raw))
        if max_frames is not None and len(frames) >= max_frames:
            return frames
        if self.sec_error is not None:
            return frames

        def fits(plain_len, dst=None):
            c = self.frame_cost(plain_len, dst, cost)
            if c <= rem[0]:
                rem[0] -= c
                return True
            return False

        def gfits(link_len):
            c = cost(link_len, link.BROADCAST)
            if c <= rem[0]:
                rem[0] -= c
                return True
            return False

        def left():
            return None if max_frames is None else max_frames - len(frames)

        def take(actions):
            for action in actions:
                if action[0] == 'tx':
                    raw = action[1]
                    if self.sec is not None:
                        raw = self.sec.protect(raw, now)
                        if raw is None:
                            continue
                    frames.append(raw)
                else:
                    self._consume([action], now)

        take(self.link.pull(now, fits, max_frames=left(), bulk=False))
        if left() is None or left() > 0:
            frames.extend(self.group.pull(now, gfits, False, left()))
        self._bulk_toggle = not self._bulk_toggle
        for which in (('link', 'group') if self._bulk_toggle
                      else ('group', 'link')):
            if left() is not None and left() <= 0:
                break
            if which == 'link':
                take(self.link.pull(now, fits, max_frames=left(),
                                    urgent=False))
            else:
                frames.extend(self.group.pull(now, gfits, True, left()))
        self._group_actions(self.group.take_events(), now)
        return frames

    def mac_backlog(self, now, cost=None):
        cost = cost or _dbpsk_cost
        ctl = sum(cost(len(raw), dst) for raw, dst in self._ctl
                  if self.reachable(dst))
        if self.sec_error is not None:
            return ctl, 0
        hi, bulk = self.link.backlog(
            now, lambda n, dst=None: self.frame_cost(n, dst, cost))
        ghi, gbulk = self.group.backlog(
            now, lambda n: cost(n, link.BROADCAST))
        return hi + ctl + ghi, bulk + gbulk

    def mac_rx(self, frm, now):
        """A parsed link frame for this node, from the MAC."""
        self._clock = now
        self.link.stats['rx_valid'] += 1
        if frm['type'] in (link.FT_GROUP, link.FT_GCTL):
            if self.sec_error is None:
                self._guard('group receive', lambda: self._group_actions(
                    self.group.on_frame(frm, now), now))
            return
        if self.sec is not None:
            self._sec_actions(self.sec.accept(frm, now), now)
        elif self.sec_error is None:
            self._consume(self.link.on_frame(frm, now), now)

    def mac_log(self, line):
        self._log('[mac] ' + line)

    def mac_event(self, ev):
        name = ev.get('e')
        now = self._clock
        with self._lock:
            if name == 'mac_role':
                self.mac_role = ev.get('role')
                self.hub = ev.get('hub')
                for p in self.peers.values():
                    p['hub'] = (p['addr'] == self.hub and p['addr'] != GROUP)
                if self.hub is not None and self.hub != self.my_addr:
                    self._peer(self.hub)['hub'] = True
                self.group.set_hub(self.hub, self.hub == self.my_addr
                                   and self.hub is not None, now)
                self._emit('mac', role=self.mac_role, hub=self.hub,
                           term=ev.get('term'))
                self._emit_peers()
            elif name == 'mac_members':
                online = set(ev.get('members') or [])
                online.discard(self.my_addr)
                gone = self.online - online
                came = online - self.online
                self.online = online
                for addr in online:
                    self._peer(addr)
                for addr, p in self.peers.items():
                    if addr != GROUP:
                        p['online'] = addr in online
                self._emit_peers()
                for addr in sorted(came):
                    self._system('%s (%d) is on the air'
                                 % (self.peers[addr]['nick'], addr),
                                 peer=addr)
                for addr in sorted(gone):
                    self._system('%s (%d) left' % (self.peers[addr]['nick'],
                                                   addr), 'warn', peer=addr)
                if self.sec_error is None:
                    self._group_actions(self.group.set_online(online, now),
                                        now)
            elif name == 'mac_admitted':
                self._emit('mac', role=self.mac_role, hub=self.hub,
                           admitted=bool(ev.get('ok')))
            elif name == 'mac_mod':
                # r7.2: shown from the MAC snapshot; logged here.
                if ev.get('dir') == 'self':
                    self._log('[radio] link to the hub: up %s, down %s'
                              % (ev.get('up'), ev.get('down')))
                    self._emit('mac', role=self.mac_role, hub=self.hub,
                               up=ev.get('up'), down=ev.get('down'))

    def _sweep_rx_parts(self, now):
        with self._lock:
            stale = [k for k, e in self._rx_parts.items()
                     if (now - e['t']) > PART_TIMEOUT]
            for key in stale:
                entry = self._rx_parts.pop(key)
                self._system('incomplete message from %d abandoned (%d parts '
                             'arrived)' % (key[1], len(entry['parts'])),
                             'warn', peer=key[0])

    def set_radio_metrics(self, snr_db=_UNSET, level_db=_UNSET, evm=_UNSET,
                          locked=_UNSET):
        with self._lock:
            if snr_db is not _UNSET:
                self.radio['snr_db'] = snr_db
            if level_db is not _UNSET:
                self.radio['level_db'] = level_db
            if evm is not _UNSET:
                self.radio['evm'] = evm
            if locked is not _UNSET:
                self.radio['locked'] = bool(locked)
            self.radio['ts'] = time.time()

    # --------------------------------------------------------- event fan-in
    def _consume(self, actions, now):
        for action in actions:
            kind, value = action[0], action[1]
            if kind == 'log':
                self._log(value)
            elif kind == 'evt':
                self._on_link_event(value, now)

    def _sec_actions(self, actions, now):
        for kind, value in actions:
            if kind == 'rx':
                self._consume(self.link.on_frame(value, now), now)
            elif kind == 'tx':
                _, dst, _ = link.peek(value)
                self._ctl.append((value, dst))
            elif kind == 'log':
                self._log(value)
            elif kind == 'evt':
                self._on_sec_event(value, now)

    def _guard(self, what, fn, *args):
        """Run group/game code; an exception is logged, never raised into
        the radio thread (it would stop every transmission)."""
        try:
            return fn(*args)
        except Exception as exc:                     # noqa: BLE001
            self._faults += 1
            if self._clock - self._last_fault_log > 5.0:
                self._last_fault_log = self._clock
                self._log('INTERNAL ERROR in %s (%d so far): %s: %s'
                          % (what, self._faults, type(exc).__name__, exc))
            return []

    def _group_actions(self, actions, now):
        for action in actions:
            kind = action[0]
            if kind == 'log':
                self._log(action[1])
            elif kind == 'evt':
                self._on_group_event(action[1], now)
            elif kind == 'ctl':
                self._ctl.append((action[1], action[2]))
            elif kind == 'pair':
                _, dst, ctl, body, mid = action
                env = pack_envelope(CTL_TYPE[ctl],
                                    mid if mid is not None else self._new_mid(),
                                    0, 1, self.nick, body)
                self._consume(self.link.send_data(dst, env, now, mid=mid,
                                                  label=ctl), now)
                if self.sec is not None and self.reachable(dst):
                    self.sec.want(dst, now)

    def _on_sec_event(self, ev, now):
        name = ev.get('e')
        peer = ev.get('peer')
        if name == 'sec_state':
            state = ev.get('state')
            with self._lock:
                p = self._peer(peer)
                p['secure'] = state
                self._emit_peers()
                self._emit('security', state=state, peer=peer)
                if state == 'secure':
                    self._system('end-to-end encrypted with %s (%d) - key '
                                 'fingerprint %s' % (p['nick'], peer,
                                                     ev.get('fp')), peer=peer)
                elif state == 'no-key':
                    self._system('cannot encrypt to %d: its public key is not '
                                 'in the roster. Nothing is sent to it.' % peer,
                                 'error', peer=peer)
        elif name == 'peer_restarted':
            self._consume(self.link.reset_peer(peer), now)
            self.group.peer_restarted(peer)
            with self._lock:
                for key in [k for k in self._rx_parts if k[1] == peer]:
                    del self._rx_parts[key]

    def _on_link_event(self, ev, now):
        name = ev.get('e')
        if name == 'tx_state':
            self._on_tx_state(ev, now)
        elif name == 'rx_data':
            self._on_rx_data(ev, now)
        elif name == 'rx_file_start':
            self._on_rx_file_start(ev, now)
        elif name == 'rx_file_progress':
            with self._lock:
                msg = self._rx_msgs.get(ev.get('src'))
                if msg is not None:
                    self._touch(msg, progress={'done': ev.get('got', 0),
                                               'total': ev.get('total', 0)})
        elif name == 'rx_file_repair':
            pass
        elif name == 'rx_file_done':
            self._on_rx_file_done(ev)
        elif name == 'rx_file_abandoned':
            with self._lock:
                msg = self._rx_msgs.pop(ev.get('src'), None)
                if msg is not None:
                    self._touch(msg, state='incomplete',
                                note='the sender stopped after %d of %d '
                                     'fragments' % (ev.get('got', 0),
                                                    ev.get('total', 0)))
        elif name in ('tx_file_start', 'tx_file_progress'):
            with self._lock:
                msg = self._by_mid.get(ev.get('mid'))
                if msg is not None:
                    done = ev.get('acked', 0) if name == 'tx_file_progress' else 0
                    self._touch(msg, progress={'done': done,
                                               'total': ev.get('total', 0)},
                                state='sending')
        elif name == 'tx_file_round':
            with self._lock:
                msg = self._by_mid.get(ev.get('mid'))
                if msg is not None:
                    self._touch(msg, note='repair round %d, %d fragments'
                                % (ev.get('round', 0), ev.get('missing', 0)))
        elif name == 'tx_file_done':
            self._on_tx_file_done(ev, now)

    def _on_tx_state(self, ev, now):
        with self._lock:
            msg = self._by_mid.get(ev.get('mid'))
            if msg is None or msg.get('peer') == GROUP:
                if msg is None:
                    if self.group.on_key_state(ev.get('mid'), ev.get('state'),
                                               now):
                        self._emit_peers()
                return
            state = ev.get('state')
            tries = ev.get('tries', 1)
            if msg.get('kind') == 'text' and msg.get('state') == 'failed':
                if state == 'acked':
                    msg['acked'] = msg.get('acked', 0) + 1
                return
            if msg.get('kind') == 'file':
                if state == 'retry':
                    self._touch(msg, tries=max(msg.get('tries', 1), tries),
                                note='retransmitting fragment %s'
                                % ev.get('frag'))
                return
            if state == 'sent':
                self._touch(msg, state='sent', tries=tries)
            elif state == 'retry':
                self._touch(msg, state='sent', tries=tries,
                            note='retry %d of %d'
                                 % (tries - 1, self.link.max_retries))
            elif state == 'acked':
                total = msg.get('frames', 1)
                acked = msg.get('acked', 0) + 1
                if acked >= total:
                    self._touch(msg, state='delivered', acked=acked,
                                tries=tries, note=None)
                else:
                    self._touch(msg, state='sent', acked=acked, tries=tries)
            elif state == 'failed':
                total = msg.get('frames', 1)
                note = 'no acknowledgement after %d attempts' % tries
                if total > 1:
                    note = ('one of its %d frames was not acknowledged after '
                            '%d attempts - the message is incomplete at the '
                            'far end' % (total, tries))
                self._touch(msg, state='failed', tries=tries, note=note)

    def _on_rx_data(self, ev, now):
        self._guard('app receive', self._on_rx_data_, ev, now)

    def _on_rx_data_(self, ev, now):
        src = ev.get('src')
        payload = ev.get('data') or b''
        env = unpack_envelope(payload)
        if env is None:
            with self._lock:
                p = self._peer(src)
                self._add({'id': self._uid('rx'), 'dir': 'in',
                           'kind': 'text', 'nick': p['nick'], 'addr': src,
                           'peer': src,
                           'text': payload.decode('utf-8', 'replace'),
                           'state': 'received', 'legacy': True})
                self._unread(src)
            return
        self._on_app(src, src, env, now)

    def _on_app(self, conv, src, env, now):
        """One application envelope from src, in conversation conv."""
        atype = env['type']
        if atype in GROUP_CTL:
            if conv != GROUP and self.sec_error is None:
                self._group_actions(self.group.on_pair(
                    src, GROUP_CTL[atype], env['body'], now), now)
                self._emit_peers()
            return
        with self._lock:
            p = self._peer(src)
            if env['nick'] and env['nick'] != p['nick']:
                p['nick'] = env['nick']
                self._emit_peers()
            if atype == AT_PRESENCE:
                return
            key = (conv, src, atype, env['mid'])
            entry = self._rx_parts.setdefault(key, {'t': now, 'parts': {},
                                                    'ext': b''})
            entry['t'] = now
            entry['parts'][env['part']] = env['body']
            if env['part'] == 0:
                entry['ext'] = env['ext']
            if len(entry['parts']) < env['parts']:
                return
            del self._rx_parts[key]
            slot = entry['parts']
            body = b''.join(slot[i] for i in sorted(slot))
            ext = entry['ext']
        if atype == AT_TEXT:
            self._on_text(conv, src, env, body, ext, now)
        elif atype == AT_REACT:
            self._on_react(conv, src, body)
        elif atype == AT_RECEIPT and conv != GROUP:
            self._on_receipt(src, body)
        elif atype == AT_TYPING and conv != GROUP:
            self._emit('typing', peer=conv, addr=src,
                       nick=self._nick_of(src))
        elif atype == AT_GAME and conv == GROUP:
            try:
                d = _jload(body)
            except (ValueError, UnicodeDecodeError):
                return
            with self._lock:
                evs = self.game.on_msg(src, d, now)
            self._game_events(evs)

    def _on_text(self, conv, src, env, body, ext, now):
        if conv == GROUP:
            key = (src, env['mid'])
            if key in self._seen_g:
                return
            self._seen_g[key] = True
            while len(self._seen_g) > 4000:
                self._seen_g.popitem(last=False)
        reply = None
        if ext:
            try:
                info = _jload(ext)
                r = info.get('r') if isinstance(info, dict) else None
                if isinstance(r, list) and len(r) == 2:
                    o, m = _int(r[0], 0, 255), _int(r[1])
                    if o is not None and m is not None:
                        reply = {'ref': [o, m],
                                 'quote': str(info.get('q') or '')[:120],
                                 'nick': str(info.get('qn') or '')[:32]}
            except (ValueError, UnicodeDecodeError):
                reply = None
        with self._lock:
            p = self._peer(src)
            msg = {'id': self._uid('g' if conv == GROUP else 'rx'),
                   'dir': 'in',
                   'kind': 'text', 'nick': env['nick'] or p['nick'],
                   'addr': src, 'peer': conv,
                   'text': body.decode('utf-8', 'replace'),
                   'state': 'received', 'frames': env['parts'],
                   'secure': self.sec is not None,
                   'ref': [src, env['mid']], 'reactions': {}}
            if reply:
                msg['reply'] = reply
            self._add(msg)
            if conv != GROUP:
                lst = self._unread_rx.setdefault(src, [])
                lst.append(env['mid'])
                del lst[:-200]
            self._unread(conv)
            self._emit('typing', peer=conv, addr=src, stop=True)

    def _on_react(self, conv, src, body):
        try:
            d = _jload(body)
            t = d['t']
            o, m = _int(t[0], 0, 255), _int(t[1])
            emoji = str(d['e'])[:16]
            on = bool(d.get('on'))
        except (ValueError, UnicodeDecodeError, TypeError, KeyError,
                IndexError):
            return
        if o is None or m is None or not emoji:
            return
        with self._lock:
            msg = self._by_ref.get((conv, o, m))
            if msg is not None:
                self._apply_reaction(msg, src, emoji, on)

    def _on_receipt(self, src, body):
        try:
            mids = [_int(x) for x in _jload(body)['r'][:200]]
        except (ValueError, UnicodeDecodeError, TypeError, KeyError):
            return
        mids = [m for m in mids if m is not None]
        with self._lock:
            for mid in mids:
                msg = self._by_ref.get((src, self.my_addr, mid))
                if msg is not None and msg.get('dir') == 'out' \
                        and not msg.get('read'):
                    self._touch(msg, read=True)

    def _on_rx_file_start(self, ev, now):
        meta = {}
        try:
            if ev.get('meta'):
                meta = _jload(ev['meta'].decode('utf-8', 'replace'))
        except (ValueError, UnicodeDecodeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        src = ev.get('src')
        name = ev.get('name', 'file')
        mime = meta.get('m') or mimetypes.guess_type(name)[0] \
            or 'application/octet-stream'
        with self._lock:
            p = self._peer(src)
            nick = meta.get('n') or p['nick']
            if isinstance(nick, str) and nick and nick != p['nick']:
                p['nick'] = nick[:32]
                self._emit_peers()
            msg = {'id': self._uid('rxf'), 'dir': 'in',
                   'kind': 'file', 'nick': p['nick'], 'addr': src,
                   'peer': src, 'state': 'receiving',
                   'secure': self.sec is not None, 'reactions': {},
                   'file': {'name': name, 'mime': mime,
                            'size': ev.get('size', 0), 'url': None},
                   'progress': {'done': 0, 'total': ev.get('total', 0)}}
            if _int(meta.get('i')) is not None:
                msg['ref'] = [src, meta['i']]
            msg = self._add(msg)
            self._rx_msgs[src] = msg
            self._unread(src)

    def _on_rx_file_done(self, ev):
        with self._lock:
            src = ev.get('src')
            msg = self._rx_msgs.pop(src, None)
            path = ev.get('path')
            mime = ((msg.get('file') or {}).get('mime') if msg is not None
                    else None)
            token = self._register_file(path, mime) if path else None
            fields = {'state': 'received' if ev.get('ok') else 'corrupt',
                      'note': None if ev.get('ok')
                      else 'CRC mismatch - the file is damaged'}
            if msg is None:
                name = ev.get('name', 'file')
                msg = self._add({'id': self._uid('rxf'),
                                 'dir': 'in', 'kind': 'file',
                                 'nick': self._peer(src)['nick'],
                                 'addr': src, 'peer': src,
                                 'file': {'name': name,
                                          'mime': mimetypes.guess_type(name)[0]
                                          or 'application/octet-stream',
                                          'size': ev.get('size', 0),
                                          'url': None},
                                 'progress': {'done': 0, 'total': 0}})
            info = dict(msg.get('file') or {})
            info['size'] = ev.get('size', info.get('size', 0))
            if token:
                info['url'] = '/file/' + token
                info['path'] = path
            fields['file'] = info
            fields['crc'] = '%08x' % (ev.get('crc') or 0)
            prog = msg.get('progress') or {}
            if prog.get('total'):
                fields['progress'] = dict(prog, done=prog['total'])
            self._touch(msg, **fields)
            if msg.get('ref') and ev.get('ok'):
                self._unread_rx.setdefault(src, []).append(msg['ref'][1])

    def _on_tx_file_done(self, ev, now):
        dst = ev.get('dst')
        with self._lock:
            msg = self._by_mid.get(ev.get('mid'))
            if msg is not None:
                if ev.get('ok'):
                    prog = dict(msg.get('progress') or {})
                    if prog.get('total'):
                        prog['done'] = prog['total']
                    self._touch(msg, state='delivered', note=None,
                                progress=prog)
                else:
                    self._touch(msg, state='failed',
                                note=ev.get('reason') or 'transfer failed')
            if self._active_tx_file.get(dst) == ev.get('mid'):
                self._active_tx_file[dst] = None
        if dst is not None:
            self._start_next_file(dst, now)

    # ---------------------------------------------------------- group events
    def _on_group_event(self, ev, now):
        name = ev.get('e')
        if name == 'g_app':
            env = unpack_envelope(ev.get('env') or b'')
            if env is not None:
                self._guard('group app', self._on_app, GROUP, ev['origin'],
                            env, now)
        elif name == 'g_tx':
            with self._lock:
                msg = self._by_mid.get(ev.get('mid'))
                if msg is None:
                    return
                state = ev.get('state')
                ctr = ev.get('ctr')
                if ctr is not None:
                    msg['gctr'] = max(msg.get('gctr') or 0, ctr)
                if state == 'sending' and msg.get('state') == 'queued':
                    self._touch(msg, state='sending')
                elif state == 'sent':
                    echoed = msg.get('echoed', 0) + 1
                    msg['echoed'] = echoed
                    if (echoed >= msg.get('frames', 1)
                            and msg.get('state') in ('queued', 'sending')):
                        self._touch(msg, state='sent')
                    self._apply_receipts(msg)
                elif state == 'failed':
                    self._touch(msg, state='failed',
                                note='the hub never relayed it')
        elif name == 'g_receipts':
            with self._lock:
                for msg in list(self._g_out):
                    self._apply_receipts(msg, ev['origin'])
        elif name == 'g_typing':
            self._emit('typing', peer=GROUP, addr=ev['origin'],
                       nick=self._nick_of(ev['origin']))
        elif name == 'g_file_tx':
            with self._lock:
                msg = self._by_mid.get(ev.get('mid'))
                if msg is None:
                    return
                fields = {'progress': {'done': ev.get('done', 0),
                                       'total': ev.get('total', 0)}}
                st = ev.get('state')
                if st == 'sending' and msg.get('state') == 'queued':
                    fields['state'] = 'sending'
                elif st == 'sent':
                    fields['state'] = 'sent'
                    msg['gctr'] = ev.get('end_ctr')
                elif st == 'failed':
                    fields['state'] = 'failed'
                    fields['note'] = (ev.get('reason')
                                      or 'the hub stopped relaying the transfer')
                self._touch(msg, **fields)
                if st == 'sent':
                    self._apply_receipts(msg)
        elif name == 'g_file_start':
            meta = ev.get('meta') or {}
            origin = ev['origin']
            name_ = ev.get('name', 'file')
            mime = str(meta.get('m') or mimetypes.guess_type(name_)[0]
                       or 'application/octet-stream')
            with self._lock:
                p = self._peer(origin)
                msg = {'id': self._uid('gf'), 'dir': 'in',
                       'kind': 'file', 'nick': str(meta.get('n') or p['nick'])[:32],
                       'addr': origin, 'peer': GROUP, 'state': 'receiving',
                       'secure': self.sec is not None, 'reactions': {},
                       'file': {'name': name_, 'mime': mime,
                                'size': ev.get('size', 0), 'url': None},
                       'progress': {'done': 0, 'total': ev.get('total', 0)}}
                if _int(meta.get('i')) is not None:
                    msg['ref'] = [origin, meta['i']]
                msg = self._add(msg)
                self._g_rx_files[(origin, ev['fid'])] = msg
                self._unread(GROUP)
        elif name == 'g_file_progress':
            with self._lock:
                msg = self._g_rx_files.get((ev['origin'], ev['fid']))
                if msg is not None:
                    self._touch(msg, progress={'done': ev.get('got', 0),
                                               'total': ev.get('total', 0)})
        elif name == 'g_file_done':
            with self._lock:
                msg = self._g_rx_files.pop((ev['origin'], ev['fid']), None)
                if msg is None:
                    return
                info = dict(msg.get('file') or {})
                fields = {}
                if ev.get('ok') and ev.get('path'):
                    info['url'] = '/file/' + self._register_file(
                        ev['path'], info.get('mime'))
                    info['path'] = ev['path']
                    info['size'] = ev.get('size', info.get('size'))
                    fields['state'] = 'received'
                    fields['crc'] = 'SHA ' + str(ev.get('sha') or '')[:8]
                    prog = dict(msg.get('progress') or {})
                    if prog.get('total'):
                        prog['done'] = prog['total']
                    fields['progress'] = prog
                    fields['note'] = None
                else:
                    fields['state'] = ('corrupt' if 'SHA' in str(
                        ev.get('reason')) else 'incomplete')
                    fields['note'] = ev.get('reason')
                fields['file'] = info
                self._touch(msg, **fields)
        elif name == 'g_lost':
            o = ev.get('origin')
            if now - self._lost_note.get(o, -1e9) > 10.0:
                self._lost_note[o] = now
                n = ev.get('count') or 1
                self._system('%s from %s could not be recovered'
                             % ('a group frame' if n == 1
                                else '%d group frames' % n,
                                self._nick_of(o)), 'warn', peer=GROUP)
        elif name == 'g_keys':
            self._emit_peers()

    def _apply_receipts(self, msg, only=None):
        """Delivered / seen marks of the group for one of our messages."""
        ctr = msg.get('gctr')
        if ctr is None or msg.get('state') in ('queued', 'sending', 'failed'):
            return
        dlv = list(msg.get('dlv') or [])
        seen = list(msg.get('seen') or [])
        changed = False
        for origin, (thru, read) in self.group.receipts.items():
            if only is not None and origin != only:
                continue
            if ctr < thru and origin not in dlv:
                dlv.append(origin)
                changed = True
            if ctr < read and origin not in seen:
                seen.append(origin)
                changed = True
        if changed:
            fields = {'dlv': sorted(dlv), 'seen': sorted(seen)}
            aud = set(msg.get('audience') or [])
            if aud and aud <= set(dlv) and msg.get('state') == 'sent':
                fields['state'] = 'delivered'
            self._touch(msg, **fields)

    # ------------------------------------------------------------ telemetry
    def _push_stats(self, now):
        with self._lock:
            if (now - self._last_stats_push) < STATS_INTERVAL:
                return
            self._last_stats_push = now
            row = dict(self.peers[GROUP])
            if self._group_row() != row:
                self._emit_peers()
            payload = self._stats_payload_locked(now)
            # The link and MAC state belong to the radio thread. HTTP threads
            # read this copy instead of walking dictionaries that the radio
            # thread may be growing at that moment.
            self._stats_cache = payload
            self._emit('stats', stats=payload)

    def stats_payload(self, now=None):
        with self._lock:
            cached = getattr(self, '_stats_cache', None)
            if cached is not None:
                return cached
            return self._stats_payload_locked(now if now is not None
                                              else time.time())

    def _stats_payload_locked(self, now):
        s = self.link.snapshot(now)
        g = self.group.snapshot(now)
        s['tx_payload_bytes'] += g['stats']['tx_bytes']
        r = self._rate
        dt = now - r['t']
        if r['t'] and dt >= 0.4:
            r['tx_bps'] = max(0.0, (s['tx_payload_bytes'] - r['tx']) * 8.0 / dt)
            r['rx_bps'] = max(0.0, (s['rx_payload_bytes'] - r['rx']) * 8.0 / dt)
            r['t'], r['tx'], r['rx'] = now, s['tx_payload_bytes'], s['rx_payload_bytes']
        elif not r['t']:
            r['t'], r['tx'], r['rx'] = now, s['tx_payload_bytes'], s['rx_payload_bytes']
        s['tx_bps'] = r['tx_bps']
        s['rx_bps'] = r['rx_bps']
        s['uptime'] = now - self.started
        s['nick'] = self.nick
        s['radio'] = dict(self.radio)
        s['tx_freq'] = self.tx_freq
        s['rx_freq'] = self.rx_freq
        s['selected'] = self.selected
        s['mac'] = self.mac_info()
        s['group'] = g
        s['queued'] += g['queued']
        if self.sec is not None:
            s['security'] = self.sec.snapshot(now, self.selected
                                              if self.selected not in (None,
                                                                       GROUP)
                                              else -1)
        else:
            s['security'] = {'enabled': False, 'error': self.sec_error}
        return s

    def state_payload(self):
        """Everything a freshly loaded page needs."""
        with self._lock:
            # The group row is refreshed by the radio thread (_emit_peers);
            # an HTTP thread must not walk the group layer's state.
            return {'nick': self.nick, 'my_addr': self.my_addr,
                    'selected': self.selected,
                    'peers': [dict(p) for _, p in sorted(self.peers.items())],
                    'messages': [dict(m) for m in self.messages],
                    'logs': list(self.logs),
                    'stats': (getattr(self, '_stats_cache', None)
                              or self._stats_payload_locked(time.time())),
                    'game': self.game.snapshot(),
                    'seq': self._event_seq,
                    'revision': link.REVISION}


# --------------------------------------------------------------------------
# HTTP + Server-Sent Events front end
# --------------------------------------------------------------------------

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from urllib.parse import quote, unquote  # noqa: E402


def _addr(value, group=True):
    """A conversation from a request: 1-254, or 0 / 'all' for the group."""
    if isinstance(value, bool) or value is None:
        return None
    if group and str(value).strip().lower() in ('all', 'everyone', 'group'):
        return GROUP
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n == GROUP and group:
        return GROUP
    return n if 1 <= n <= 254 else None


class _Handler(BaseHTTPRequestHandler):
    server_version = 'BPSKChat/7.1'
    protocol_version = 'HTTP/1.1'

    # The GNU Radio console is busy enough without one line per request.
    def log_message(self, fmt, *args):
        pass

    @property
    def app(self):
        return self.server.app

    # ---------------------------------------------------------------- utils
    def _send(self, code, body=b'', ctype='application/json', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for key, val in (extra or {}).items():
            self.send_header(key, val)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str), 'application/json')

    def _body(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return b''
        if length <= 0:
            return b''
        if length > MAX_UPLOAD:
            # Leaving unread bytes in the socket would desynchronise the next
            # request on this connection, so drop it instead.
            self.close_connection = True
            return b''
        return self.rfile.read(length)

    # ------------------------------------------------------------ guarding
    # The server binds 127.0.0.1, but the browser that talks to it also runs
    # every other web page the operator opens. Two holes in r5.1:
    #   * any page could POST to /api/send - a text/plain body is a 'simple'
    #     request with no CORS preflight, and the body was parsed as JSON
    #     regardless of Content-Type - so a web page could transmit on air;
    #   * with no Host check, a DNS-rebinding page could READ /api/state, i.e.
    #     the whole transcript. Once the link is encrypted, that would be the
    #     one place the plaintext leaks.
    _LOOPBACK = ('127.0.0.1', 'localhost', '[::1]', '::1')

    @classmethod
    def _loopback(cls, hostport):
        host = hostport.strip().lower()
        if host.startswith('['):
            host = host.split(']')[0] + ']'
        else:
            host = host.rsplit(':', 1)[0] if host.count(':') == 1 else host
        return host in cls._LOOPBACK

    def _allowed(self, write=False):
        host = self.headers.get('Host')
        if host is not None and not self._loopback(host):
            self._send(403, b'forbidden host', 'text/plain')
            return False
        if write:
            origin = self.headers.get('Origin')
            if origin is not None:
                ok = origin.startswith('http://') and self._loopback(
                    origin[len('http://'):].split('/', 1)[0])
                if not ok:
                    self._send(403, b'cross-origin request refused',
                               'text/plain')
                    return False
        return True

    # ------------------------------------------------------------------ GET
    def do_GET(self):
        if not self._allowed():
            return
        path = self.path.split('?', 1)[0]
        if path in ('/', '/index.html'):
            return self._serve_ui()
        if path == '/api/state':
            return self._json(self.app.state_payload())
        if path == '/api/stats':
            return self._json(self.app.stats_payload())
        if path == '/api/game':
            return self._json({'game': self.app.game_payload()})
        if path == '/events':
            return self._serve_events()
        if path.startswith('/file/'):
            return self._serve_file(path[6:])
        self._send(404, b'not found', 'text/plain')

    def _serve_ui(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for candidate in (os.path.join(here, 'chat_ui.html'),
                          os.path.join(os.getcwd(), 'chat_ui.html')):
            if os.path.isfile(candidate):
                with open(candidate, 'rb') as fh:
                    return self._send(200, fh.read(), 'text/html; charset=utf-8')
        self._send(500, b'chat_ui.html is missing - it must sit next to '
                        b'bpsk_app.py', 'text/plain')

    def _serve_file(self, token):
        path, mime = self.app.file_entry(token.split('/')[0])
        if not path or not os.path.isfile(path):
            return self._send(404, b'no such attachment', 'text/plain')
        ctype = (mimetypes.guess_type(path)[0] or mime
                 or 'application/octet-stream')
        with open(path, 'rb') as fh:
            data = fh.read()
        name = os.path.basename(path)
        # http.server encodes headers as Latin-1, so a non-Latin name has to
        # travel as RFC 5987 filename*; the plain filename is an ASCII fallback.
        ascii_name = re.sub(r'[^A-Za-z0-9._-]', '_', name) or 'file'
        headers = {
            'Content-Disposition': "inline; filename=\"%s\"; filename*=UTF-8''%s"
                                   % (ascii_name, quote(name, safe='')),
            # The file came off the air. Opened directly, an HTML or SVG
            # attachment must not run script in this page's origin.
            'Content-Security-Policy': 'sandbox',
            'X-Content-Type-Options': 'nosniff',
            'Accept-Ranges': 'bytes'}
        # r7.1: voice notes play in an <audio> element, which asks for ranges.
        rng = re.match(r'bytes=(\d*)-(\d*)$',
                       (self.headers.get('Range') or '').strip())
        if rng and data and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                a = int(rng.group(1))
                b = int(rng.group(2)) if rng.group(2) else len(data) - 1
            else:
                a = max(0, len(data) - int(rng.group(2)))
                b = len(data) - 1
            b = min(b, len(data) - 1)
            if a > b:
                return self._send(416, b'', ctype, dict(
                    headers, **{'Content-Range': 'bytes */%d' % len(data)}))
            headers['Content-Range'] = 'bytes %d-%d/%d' % (a, b, len(data))
            return self._send(206, data[a:b + 1], ctype, headers)
        self._send(200, data, ctype, headers)

    def _serve_events(self):
        # A fresh page gets the whole model in the hello frame, so it starts
        # from the current sequence number; only a reconnecting page replays
        # the events it missed.
        try:
            seq = int(self.headers.get('Last-Event-ID'))
        except (TypeError, ValueError):
            seq = self.app.current_seq()
        # No Content-Length and no chunking: the stream is delimited by the
        # connection closing, so keep-alive has to be off or the browser will
        # sit waiting for a body length that never comes.
        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        try:
            self.wfile.write(b': connected\n\n')
            self.wfile.flush()
            hello = json.dumps({'type': 'hello',
                                'state': self.app.state_payload()},
                               default=str)
            self.wfile.write(('data: %s\n\n' % hello).encode('utf-8'))
            self.wfile.flush()
            while not self.server.stopping:
                seq, batch = self.app.events_since(seq, timeout=10.0)
                if not batch:
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
                    continue
                chunk = []
                for i, ev in enumerate(batch):
                    chunk.append('id: %d\ndata: %s\n\n'
                                 % (seq - len(batch) + 1 + i,
                                    json.dumps(ev, default=str)))
                self.wfile.write(''.join(chunk).encode('utf-8'))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ValueError, OSError):
            return

    # ----------------------------------------------------------------- POST
    def do_POST(self):
        if not self._allowed(write=True):
            return
        path = self.path.split('?', 1)[0]
        if path == '/api/send':
            try:
                data = json.loads(self._body().decode('utf-8') or '{}')
            except ValueError:
                return self._json({'error': 'bad json'}, 400)
            if not isinstance(data, dict):
                return self._json({'error': 'bad json'}, 400)
            text = str(data.get('text') or '').strip()
            if not text:
                return self._json({'error': 'empty'}, 400)
            to = _addr(data.get('to'))
            if data.get('to') is not None and to is None \
                    and not text.startswith('/'):
                return self._json({'error': 'bad "to"'}, 400)
            kind = 'command' if text.startswith('/') else 'text'
            mid = self.app.submit(kind, text=text, to=to,
                                  reply=data.get('reply'))
            return self._json({'ok': True, 'id': mid})
        if path in ('/api/react', '/api/read', '/api/typing', '/api/game'):
            try:
                data = json.loads(self._body().decode('utf-8') or '{}')
            except ValueError:
                return self._json({'error': 'bad json'}, 400)
            if not isinstance(data, dict):
                return self._json({'error': 'bad json'}, 400)
            if path == '/api/react':
                emoji = str(data.get('emoji') or '')
                if not emoji or data.get('id') is None:
                    return self._json({'error': 'id and emoji needed'}, 400)
                self.app.submit('react', id=str(data.get('id')), emoji=emoji)
            elif path == '/api/game':
                action = str(data.get('action') or '')
                if action not in ('new', 'join', 'start', 'roll', 'cancel'):
                    return self._json({'error': 'bad action'}, 400)
                self.app.submit('game', action=action)
            else:
                peer = _addr(data.get('peer'))
                if peer is None:
                    return self._json({'error': 'bad peer'}, 400)
                self.app.submit(path[5:], peer=peer)
            return self._json({'ok': True})
        if path == '/api/select':
            try:
                data = json.loads(self._body().decode('utf-8') or '{}')
            except ValueError:
                return self._json({'error': 'bad json'}, 400)
            peer = _addr(data.get('peer')) if isinstance(data, dict) else None
            if peer is None:
                return self._json({'error': 'bad peer'}, 400)
            self.app.submit('select', peer=peer)
            return self._json({'ok': True})
        if path == '/api/nick':
            try:
                data = json.loads(self._body().decode('utf-8') or '{}')
            except ValueError:
                return self._json({'error': 'bad json'}, 400)
            if not isinstance(data, dict):
                return self._json({'error': 'bad json'}, 400)
            self.app.submit('nick', nick=str(data.get('nick') or ''))
            return self._json({'ok': True})
        if path == '/api/upload':
            # The page percent-encodes the name: fetch() refuses any header
            # value outside Latin-1, so in r5.1 a file named in Sinhala, Tamil,
            # CJK or with an emoji could not be attached at all.
            name = unquote(self.headers.get('X-Filename') or 'file')
            mime = self.headers.get('X-Filetype') \
                or self.headers.get('Content-Type') or ''
            to_h = self.headers.get('X-To')
            to = _addr(to_h)
            data = self._body()
            if not data:
                return self._json({'error': 'empty or oversized upload'}, 400)
            if to_h is not None and to is None:
                return self._json({'error': 'bad X-To'}, 400)
            mid = self.app.submit('file', name=name, mime=mime, data=data,
                                  to=to)
            return self._json({'ok': True, 'id': mid, 'size': len(data)})
        self._send(404, b'not found', 'text/plain')


class ChatServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, app):
        ThreadingHTTPServer.__init__(self, addr, _Handler)
        self.app = app
        self.stopping = False


def serve(app, port=8088, host='127.0.0.1'):
    """Start the UI server on a daemon thread. Returns (server, thread)."""
    srv = ChatServer((host, port), app)
    thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.2},
                              daemon=True, name='bpsk-chat-http')
    thread.start()
    return srv, thread


def shutdown(srv):
    if srv is None:
        return
    srv.stopping = True
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass
