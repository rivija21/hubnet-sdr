"""
Application layer for the r7 multi-node BPSK radio.

Layering
--------
    chat_ui.html          browser: peers, per-peer transcripts, telemetry
        | HTTP + Server-Sent Events on 127.0.0.1
    bpsk_app.py           this file: envelope, peers, chat model, receipts
        | pull(budget) / mac_rx(frame)
    bpsk_link.py          multi-peer Selective Repeat ARQ, file transfer
        | plaintext link frames
    bpsk_secure.py        end-to-end encryption: Noise KK session per peer
        | sealed frames
    bpsk_mac.py           hub / member MAC, grants, relay, election
        | PHY frames at sample indices
    bpsk_phy.py           DBPSK burst modem

Like the layers below it, this module imports nothing from GNU Radio, so the
whole application runs without a radio (bpsk_offline_demo.py, the tests).
Only the standard library is used.

Application envelope, inside the payload of a link DATA frame (unchanged):

    byte  0        : 0x9A magic
    byte  1        : app version (4b) | app frame type (4b)
    bytes 2-5      : message id, uint32 big-endian, sender-scoped
    byte  6        : part index of a multi-frame message
    byte  7        : number of parts
    byte  8        : sender nickname length N
    bytes 9..9+N-1 : nickname, utf-8
    rest           : this part's payload

r7: every message belongs to a peer (the other end of a pairwise
conversation). The radio owns the transmit schedule, so this layer never
pushes frames: the MAC pulls them (mac_pull) when it has airtime.
"""

import json
import mimetypes
import os
import re
import struct
import threading
import time
from collections import deque, OrderedDict

import bpsk_link as link
import bpsk_mac as mac
import bpsk_secure as secure

APP_MAGIC = 0x9A
APP_VERSION = 1

AT_TEXT = 0x1
AT_PRESENCE = 0x2

MAX_PARTS = 255
STATS_INTERVAL = 0.25            # seconds between telemetry pushes to the UI
EVENT_BACKLOG = 2000             # SSE events retained for reconnecting clients
MAX_UPLOAD = 8 * 1024 * 1024     # bytes accepted from the browser in one POST
MAX_FILE_TOKENS = 1000           # attachment URLs retained; oldest evicted
PART_TIMEOUT = 60.0              # seconds before an incomplete multi-part text is dropped

_SPACES = re.compile(r'\s+')
_UNSET = object()


def _safe_filename(name):
    """Sanitise a local filename without discarding non-Latin scripts."""
    name = _SPACES.sub('_', link.clean_name(name or '').strip())
    return name if name and name != 'unnamed' else 'file'


def pack_envelope(atype, mid, part, parts, nick, body):
    nick_b = nick.encode('utf-8', 'replace')[:32]
    return (bytes([APP_MAGIC, ((APP_VERSION & 0xF) << 4) | (atype & 0xF)])
            + struct.pack('!I', mid & 0xFFFFFFFF)
            + bytes([part & 0xFF, parts & 0xFF, len(nick_b)])
            + nick_b + body)


def unpack_envelope(payload):
    """Decode an application envelope, or None if this is not one."""
    if len(payload) < 9 or payload[0] != APP_MAGIC:
        return None
    if (payload[1] >> 4) != APP_VERSION:
        return None
    atype = payload[1] & 0x0F
    mid = struct.unpack('!I', payload[2:6])[0]
    part, parts, nlen = payload[6], payload[7], payload[8]
    if len(payload) < 9 + nlen:
        return None
    nick = payload[9:9 + nlen].decode('utf-8', 'replace')
    return {'type': atype, 'mid': mid, 'part': part, 'parts': parts,
            'nick': nick, 'body': payload[9 + nlen:]}


class ChatApp(object):
    """Peers, chat model, receipts and telemetry on top of a LinkState.

    The radio thread drives mac_rx / mac_pull / on_tick. The HTTP threads only
    call submit() and the read-only accessors, which take the same lock, so no
    radio call is re-entered from a request handler.
    """

    def __init__(self, my_addr=1, nick=None, store_dir=None, max_retries=5,
                 frag_size=256, security=True, keys_dir=None,
                 create_keys=False, window=128, peer_addr=None,
                 tx_freq=0.0, rx_freq=0.0):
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

        # Set by bpsk_node.Node: can a frame to dst be delivered now, and the
        # MAC's telemetry. Defaults let the app run on its own in tests.
        self.reachable = lambda dst: True
        self.mac_info = lambda: None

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
        self._ctl = deque()              # sealed / handshake frames to send

        self.messages = []
        self._by_mid = {}
        self._rx_parts = {}
        self._files = OrderedDict()
        self._file_seq = 0
        self._next_mid = 1
        self._pending_file = {}          # dst -> deque of prepared attachments
        self._active_tx_file = {}        # dst -> mid
        self._rx_msgs = {}               # src -> inbound transfer message

        # Peers: everyone in the roster, plus anyone heard on air.
        self.peers = {}
        self.online = set()
        self.selected = peer_addr
        if self.roster is not None:
            for addr, entry in self.roster.nodes.items():
                if addr != self.my_addr:
                    self._peer(addr, entry.get('name') or None)
        if peer_addr is not None:
            self._peer(peer_addr)
        self.mac_role = None
        self.hub = None

        self.radio = {'snr_db': None, 'level_db': None, 'evm': None,
                      'locked': False, 'ts': 0.0}
        self.started = time.time()
        self._last_stats_push = 0.0
        self._rate = {'t': 0.0, 'tx': 0, 'rx': 0, 'tx_bps': 0.0, 'rx_bps': 0.0}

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
        elif name and p['nick'].startswith('Node '):
            p['nick'] = name
        return p

    def peers_payload(self):
        with self._lock:
            return [dict(p) for _, p in sorted(self.peers.items())]

    def _emit_peers(self):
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

    def take_actions(self):
        """Console actions produced outside on_tick (MAC callbacks)."""
        out, self._outbox = self._outbox, []
        return out

    # -------------------------------------------------------------- helpers
    def _new_mid(self):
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

    def _add(self, msg):
        with self._lock:
            msg.setdefault('ts', time.time())
            msg.setdefault('state', 'info')
            self.messages.append(msg)
            if len(self.messages) > 5000:
                del self.messages[:1000]
            self._emit('message', message=msg)
        return msg

    def _touch(self, msg, **fields):
        with self._lock:
            msg.update(fields)
            self._emit('message', message=dict(msg))

    def _system(self, text, level='info', peer=None):
        with self._lock:
            return self._add({'id': 'sys%d' % (self._event_seq + 1),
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

    # ------------------------------------------------- outbound (UI thread)
    def submit(self, kind, **kw):
        """Thread-safe hand-off from an HTTP handler to the radio thread."""
        with self._lock:
            mid = self._new_mid() if kind in ('text', 'file') else None
            if kind in ('text', 'file') and kw.get('to') is None:
                kw['to'] = self.selected
        if kind == 'file':
            if kw.get('to') is None:
                self._system('select a peer before attaching a file', 'warn')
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
        items = link.build_file_items(len(data), len(frags), name, meta,
                                      crc, frags, mid)
        return {'name': name, 'mime': mime, 'data': data, 'path': path,
                'frags': frags, 'crc': crc, 'size': len(data),
                'meta': meta, 'items': items}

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
                                job.get('to'))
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

    def _select(self, peer, now):
        with self._lock:
            if peer is None:
                return
            peer = int(peer) & 0xFF
            if peer == self.my_addr:
                return
            p = self._peer(peer)
            p['unread'] = 0
            self.selected = peer
            self._emit_peers()
        if self.sec is not None and self.reachable(peer):
            self.sec.want(peer, now)

    def _send_text(self, mid, text, now, dst):
        text = (text or '').strip()
        if not text:
            return
        if dst is None:
            self._system('select a peer first (/to <address>)', 'warn')
            return
        with self._lock:
            self._peer(dst)
            nick_len = len(self.nick.encode('utf-8', 'replace')[:32])
            chunk = max(32, self.link.frag_size - 9 - nick_len)
            raw = text.encode('utf-8')
            parts = [raw[i:i + chunk] for i in range(0, len(raw), chunk)] or [b'']
            if len(parts) > MAX_PARTS:
                parts = parts[:MAX_PARTS]
                self._system('message truncated to %d frames' % MAX_PARTS,
                             'warn', peer=dst)
            msg = self._add({'id': mid, 'dir': 'out', 'kind': 'text',
                             'nick': self.nick, 'addr': self.my_addr,
                             'peer': dst, 'text': text, 'state': 'queued',
                             'tries': 1, 'frames': len(parts), 'acked': 0,
                             'secure': self.sec is not None})
            self._by_mid[mid] = msg
            frames = [pack_envelope(AT_TEXT, mid, i, len(parts), self.nick, p)
                      for i, p in enumerate(parts)]
        for frame in frames:
            self._consume(self.link.send_data(dst, frame, now, mid=mid), now)
        if self.sec is not None and self.reachable(dst):
            self.sec.want(dst, now)

    def _queue_attachment(self, job, now):
        mid, dst = job['mid'], job['to']
        with self._lock:
            self._peer(dst)
            token = self._register_file(job['path'], job['mime'])
            msg = self._add({'id': mid, 'dir': 'out', 'kind': 'file',
                             'nick': self.nick, 'addr': self.my_addr,
                             'peer': dst, 'state': 'queued', 'tries': 1,
                             'secure': self.sec is not None,
                             'file': {'name': job['name'], 'mime': job['mime'],
                                      'size': job['size'],
                                      'url': '/file/' + token},
                             'progress': {'done': 0, 'total': 0}})
            self._by_mid[mid] = msg
            self._pending_file.setdefault(dst, deque()).append(job)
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
            try:
                self._select(int(arg), now)
                self._system('talking to %s' % self.peers[self.selected]['nick'])
            except (ValueError, KeyError):
                self._system('usage: /to <address>', 'warn')
        elif cmd == '/peers':
            for line in self._peers_report():
                self._system(line)
                self._log(line)
        elif cmd == '/clear':
            with self._lock:
                self.messages = []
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
            rows.append('%3d  %-20s %s%s%s' % (
                addr, p['nick'], 'online' if p['online'] else 'offline',
                '  hub' if p['hub'] else '',
                '  <- selected' if addr == self.selected else ''))
        return rows or ['no peers known']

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
                rows.append('  member %3s  timing err %s  SNR %s dB  '
                            'backlog %s/%s  bursts %s'
                            % (a, info['err'], info['snr'], info['hi'],
                               info['bulk'], info['bursts']))
            rows.append('  relay queue %d frames' % m.get('relay_q', 0))
        else:
            rows.append('  admitted %s  loop latency %s samples  last ranging '
                        'error %s' % (m.get('admitted'), m.get('lam'),
                                      m.get('last_err')))
        st = m['stats']
        rows.append('  MAPs tx/rx %d/%d missed %d  bursts tx/rx %d/%d  late %d'
                    '  contention %d ok %d fail %d  relayed %d dropped %d'
                    % (st['map_tx'], st['map_rx'], st['map_missed'],
                       st['bursts_tx'], st['bursts_rx'], st['late'],
                       st['cont_tx'], st['cont_ok'], st['cont_fail'],
                       st['relayed'], st['relay_drop']))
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
        return rows

    # ------------------------------------------------- radio-thread entries
    def on_console(self, text, now):
        """Text from the GNU Radio edit box."""
        text = (text or '').strip()
        if text.startswith('/'):
            self._console(text, now)
        elif text:
            with self._lock:
                mid = self._new_mid()
            self._send_text(mid, text, now, self.selected)
        return self.take_actions()

    def banner(self):
        text = self.link.banner()
        if self.sec is not None:
            text += ('\nsecurity: ON  Noise_KK_25519_ChaChaPoly_SHA256 [%s]  '
                     'my key %s  roster: %d nodes  (keys in %s)'
                     % (secure.C.BACKEND, self.sec.fingerprint(),
                        len(self.sec.keys.nodes), self.keys_dir))
        elif self.sec_error is not None:
            text += ('\nsecurity: ERROR - %s\nnothing but MAC control will be '
                     'transmitted until this is fixed (or security=False)'
                     % self.sec_error)
        else:
            text += '\nsecurity: OFF - frames are sent in the clear'
        return text

    def on_tick(self, now):
        self._drain_inbox(now)
        if self.sec is not None:
            for dst in self.link.wants():
                if self.reachable(dst):          # no handshakes into the void
                    self.sec.want(dst, now)
            self._sec_actions(self.sec.on_tick(now), now)
        self._consume(self.link.on_tick(now), now)
        for dst in list(self._pending_file):
            self._start_next_file(dst, now)
        self._sweep_rx_parts(now)
        self._push_stats(now)
        return self.take_actions()

    # MAC interface ---------------------------------------------------------
    def frame_cost(self, plain_len):
        """On-air bytes of a plaintext link frame once sealed."""
        return mac.frame_cost(plain_len + self.link.seal_overhead)

    def mac_pull(self, budget, now, max_frames=None):
        """Frames for the MAC, cheapest-to-wait last, within budget bytes."""
        frames = []
        rem = [int(budget)]
        while self._ctl and (max_frames is None or len(frames) < max_frames):
            raw, dst = self._ctl[0]
            if not self.reachable(dst):
                # A handshake for a peer that has left: the hub would only
                # drop it. SecureLink retries once the peer is back.
                self._ctl.popleft()
                continue
            c = mac.frame_cost(len(raw))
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

        def fits(plain_len):
            c = self.frame_cost(plain_len)
            if c <= rem[0]:
                rem[0] -= c
                return True
            return False

        left = None if max_frames is None else max_frames - len(frames)
        for action in self.link.pull(now, fits, max_frames=left):
            if action[0] == 'tx':
                raw = action[1]
                if self.sec is not None:
                    raw = self.sec.protect(raw, now)
                    if raw is None:
                        continue
                frames.append(raw)
            else:
                self._consume([action], now)
        return frames

    def mac_backlog(self, now):
        ctl = sum(mac.frame_cost(len(raw)) for raw, dst in self._ctl
                  if self.reachable(dst))
        if self.sec_error is not None:
            return ctl, 0
        hi, bulk = self.link.backlog(now, self.frame_cost)
        return hi + ctl, bulk

    def mac_rx(self, frm, now):
        """A parsed link frame for this node, from the MAC."""
        self.link.stats['rx_valid'] += 1
        if self.sec is not None:
            self._sec_actions(self.sec.accept(frm, now), now)
        elif self.sec_error is None:
            self._consume(self.link.on_frame(frm, now), now)

    def mac_log(self, line):
        self._log('[mac] ' + line)

    def mac_event(self, ev):
        name = ev.get('e')
        with self._lock:
            if name == 'mac_role':
                self.mac_role = ev.get('role')
                self.hub = ev.get('hub')
                for p in self.peers.values():
                    p['hub'] = (p['addr'] == self.hub)
                if self.hub is not None and self.hub != self.my_addr:
                    self._peer(self.hub)['hub'] = True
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
                    p['online'] = addr in online
                if self.selected is None and online:
                    self.selected = min(online)
                self._emit_peers()
                for addr in sorted(came):
                    self._system('%s (%d) is on the air'
                                 % (self.peers[addr]['nick'], addr),
                                 peer=addr)
                for addr in sorted(gone):
                    self._system('%s (%d) left' % (self.peers[addr]['nick'],
                                                   addr), 'warn', peer=addr)
            elif name == 'mac_admitted':
                self._emit('mac', role=self.mac_role, hub=self.hub,
                           admitted=bool(ev.get('ok')))

    def _sweep_rx_parts(self, now):
        with self._lock:
            stale = [k for k, e in self._rx_parts.items()
                     if (now - e['t']) > PART_TIMEOUT]
            for key in stale:
                entry = self._rx_parts.pop(key)
                self._system('incomplete message from %d abandoned (%d parts '
                             'arrived)' % (key[0], len(entry['parts'])),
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
            with self._lock:
                for key in [k for k in self._rx_parts if k[0] == peer]:
                    del self._rx_parts[key]

    def _on_link_event(self, ev, now):
        name = ev.get('e')
        if name == 'tx_state':
            self._on_tx_state(ev)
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

    def _on_tx_state(self, ev):
        with self._lock:
            msg = self._by_mid.get(ev.get('mid'))
            if msg is None:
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
        src = ev.get('src')
        payload = ev.get('data') or b''
        env = unpack_envelope(payload)
        with self._lock:
            p = self._peer(src)
            if env is None:
                self._add({'id': 'rx%d' % (self._event_seq + 1), 'dir': 'in',
                           'kind': 'text', 'nick': p['nick'], 'addr': src,
                           'peer': src,
                           'text': payload.decode('utf-8', 'replace'),
                           'state': 'received', 'legacy': True})
                self._unread(src)
                return
            if env['nick'] and env['nick'] != p['nick']:
                p['nick'] = env['nick']
                self._emit_peers()
            if env['type'] == AT_PRESENCE:
                return
            key = (src, env['mid'])
            entry = self._rx_parts.setdefault(key, {'t': now, 'parts': {}})
            entry['t'] = now
            slot = entry['parts']
            slot[env['part']] = env['body']
            if len(slot) < env['parts']:
                return
            del self._rx_parts[key]
            body = b''.join(slot[i] for i in sorted(slot))
            self._add({'id': 'rx%d' % (self._event_seq + 1), 'dir': 'in',
                       'kind': 'text', 'nick': env['nick'] or p['nick'],
                       'addr': src, 'peer': src,
                       'text': body.decode('utf-8', 'replace'),
                       'state': 'received', 'frames': env['parts'],
                       'secure': self.sec is not None})
            self._unread(src)

    def _on_rx_file_start(self, ev, now):
        meta = {}
        try:
            if ev.get('meta'):
                meta = json.loads(ev['meta'].decode('utf-8', 'replace'))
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
            msg = self._add({'id': 'rxf%d' % (self._event_seq + 1), 'dir': 'in',
                             'kind': 'file', 'nick': p['nick'], 'addr': src,
                             'peer': src, 'state': 'receiving',
                             'secure': self.sec is not None,
                             'file': {'name': name, 'mime': mime,
                                      'size': ev.get('size', 0), 'url': None},
                             'progress': {'done': 0,
                                          'total': ev.get('total', 0)}})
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
                msg = self._add({'id': 'rxf%d' % (self._event_seq + 1),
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
            fields['file'] = info
            fields['crc'] = '%08x' % (ev.get('crc') or 0)
            prog = msg.get('progress') or {}
            if prog.get('total'):
                fields['progress'] = dict(prog, done=prog['total'])
            self._touch(msg, **fields)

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

    # ------------------------------------------------------------ telemetry
    def _push_stats(self, now):
        with self._lock:
            if (now - self._last_stats_push) < STATS_INTERVAL:
                return
            self._last_stats_push = now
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
        if self.sec is not None:
            s['security'] = self.sec.snapshot(now, self.selected
                                              if self.selected is not None
                                              else -1)
        else:
            s['security'] = {'enabled': False, 'error': self.sec_error}
        return s

    def state_payload(self):
        """Everything a freshly loaded page needs."""
        with self._lock:
            return {'nick': self.nick, 'my_addr': self.my_addr,
                    'selected': self.selected,
                    'peers': [dict(p) for _, p in sorted(self.peers.items())],
                    'messages': [dict(m) for m in self.messages],
                    'logs': list(self.logs),
                    'stats': (getattr(self, '_stats_cache', None)
                              or self._stats_payload_locked(time.time())),
                    'seq': self._event_seq,
                    'revision': link.REVISION}

# --------------------------------------------------------------------------
# HTTP + Server-Sent Events front end
# --------------------------------------------------------------------------

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from urllib.parse import quote, unquote  # noqa: E402


def _addr(value):
    """A peer address from a request, or None."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 254 else None


class _Handler(BaseHTTPRequestHandler):
    server_version = 'BPSKChat/7.0'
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
        self._send(200, data, ctype, {
            'Content-Disposition': "inline; filename=\"%s\"; filename*=UTF-8''%s"
                                   % (ascii_name, quote(name, safe='')),
            # The file came off the air. Opened directly, an HTML or SVG
            # attachment must not run script in this page's origin.
            'Content-Security-Policy': 'sandbox',
            'X-Content-Type-Options': 'nosniff'})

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
            kind = 'command' if text.startswith('/') else 'text'
            mid = self.app.submit(kind, text=text, to=to)
            return self._json({'ok': True, 'id': mid})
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
            data = self._body()
            if not data:
                return self._json({'error': 'empty or oversized upload'}, 400)
            mid = self.app.submit('file', name=name, mime=mime, data=data,
                                  to=_addr(self.headers.get('X-To')))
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
