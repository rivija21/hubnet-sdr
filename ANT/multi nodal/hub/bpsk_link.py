"""
Link layer for the r7 multi-node BPSK radio (GNU Radio 3.10).

Pure Python - no GNU Radio / PMT import - so the protocol logic runs from a
REPL, a unit test or the simulators without a flowgraph.

Wire format of one link frame, version 2 (the PHY carries it after the access
code and the 2 x 16-bit length header, see bpsk_phy):

    byte  0        : scrambler offset, sent in the clear
    byte  1        : version (4b) | frame type (4b)
    byte  2        : destination address
    byte  3        : source address
    bytes 4-5      : sequence number of this frame, uint16
    bytes 6-7      : acknowledged sequence / sender's window base, uint16
    byte  8        : flags (bit 0 retry, bit 1 sync, bits 2-7 sender epoch)
    bytes 9-10     : payload length, uint16
    bytes 11..     : payload
    last 4 bytes   : CRC-32 (zlib) over the header and payload, big-endian

Everything after byte 0 is XORed with a fixed LFSR keystream rotated by the
offset in byte 0, so the waveform does not depend on the payload.

r7 changes against r5.4 (SPEC_r7 section 10)
--------------------------------------------
  * 16-bit sequence numbers (version 2 header, 15 bytes of overhead); window
    up to 256 frames; SACK = base + 255-bit bitmap.
  * Multi-peer: send state per destination (queues, Selective Repeat window,
    file transfer, retransmission timer); receive state per source.
  * Pull model: the MAC calls pull(now, fits) when it has airtime and gets the
    most urgent frames that fit. This layer no longer models airtime and no
    longer emits IDLE filler - the MAC owns the radio.
  * Adaptive retransmission timeout per destination (RFC 6298), started when a
    frame is pulled, i.e. committed to a burst.

Every entry point takes the current time and returns a list of actions:
    ('tx', bytes, dst)  -- a frame to put on the air (pull() only)
    ('log', str)        -- show this line to the operator
    ('evt', dict)       -- a structured protocol event for the application
"""

import os
import random
import struct
import zlib
from collections import OrderedDict, deque

VERSION = 4              # r7.2: 4 (MAP v2, UPHDR v2, QPSK); r7.1: 3; r7: 2
HDR_LEN = 10
CRC_LEN = 4
SCRAM_LEN = 1        # clear-text scrambler offset byte
LINK_OVERHEAD = SCRAM_LEN + HDR_LEN + CRC_LEN      # 15
BROADCAST = 0xFF
MAX_PAYLOAD = 1024

FT_IDLE = 0x0              # r7: only the unicast window-sync frame
FT_DATA = 0x1
FT_ACK = 0x2
FT_FILE_START = 0x3
FT_FILE_DATA = 0x4
FT_FILE_END = 0x5
FT_FILE_NACK = 0x6         # receiver -> sender: these fragments never arrived
FT_FILE_DONE = 0x7         # receiver -> sender: file complete, here is the verdict
# 0x8-0xA belong to bpsk_secure and never reach LinkState.
FT_SEALED = 0x8            # any link frame, encrypted and authenticated
FT_HS_INIT = 0x9           # Noise KK handshake, message 1
FT_HS_RESP = 0xA           # Noise KK handshake, message 2
# 0xB-0xC belong to bpsk_mac and never reach LinkState or SecureLink.
FT_MAP = 0xB               # hub -> everyone: uplink grants, members, timing
FT_UPHDR = 0xC             # member -> hub: first frame of every uplink burst
# 0xD-0xE belong to bpsk_group (r7.1) and never reach LinkState.
FT_GROUP = 0xD             # broadcast group frame, sealed with a sender key
FT_GCTL = 0xE              # group repair control: NACK (to hub), GONE (from it)

FT_NAME = {FT_IDLE: 'IDLE', FT_DATA: 'DATA', FT_ACK: 'ACK',
           FT_FILE_START: 'FILE_START', FT_FILE_DATA: 'FILE_DATA',
           FT_FILE_END: 'FILE_END', FT_FILE_NACK: 'FILE_NACK',
           FT_FILE_DONE: 'FILE_DONE', FT_SEALED: 'SEALED',
           FT_HS_INIT: 'HS_INIT', FT_HS_RESP: 'HS_RESP', FT_MAP: 'MAP',
           FT_UPHDR: 'UPHDR', FT_GROUP: 'GROUP', FT_GCTL: 'GCTL'}

REVISION = 'r7.2-qpsk'
WIRE_COMPAT = 'r7.2'

MAX_NACK_INDICES = 120     # fragment indices that fit in one NACK frame

FLAG_RETRY = 0x01
FLAG_SYNC = 0x02           # unicast IDLE carrying the sender's window base
EPOCH_SHIFT = 2            # flags bits 2-7: sender epoch, random per start-up

# --- Selective Repeat ---------------------------------------------------
# A receiver treats (seq - base) mod 65536 < HALF as new and the rest as old,
# which is correct for any send window up to HALF.
SEQ_MOD = 65536
HALF = 32768
MAX_WINDOW = 256
SACK_BITS = 255            # SACK bitmap: bit i = seq base+1+i received
SACK_LEN = 2 + 32

# Retransmission timeout (RFC 6298), seconds. Through the hub a round trip is
# one uplink grant, a relay and the other side's grant: ~0.6-1.2 s at the
# default 200 ms cycle.
RTO_INIT = 2.0
RTO_MIN = 1.0
RTO_MAX = 8.0

FILE_META_MARK = 0xA5
MAX_FILE_META = 512

_HDR = struct.Struct('!BBBHHBH')

# Longest a frame in flight is held, without spending retries, while there is
# no secure session (or no route) to send it on.
HOLD_LIMIT = 15.0

MAX_FRAME_PAYLOAD = MAX_PAYLOAD + 64


def _build_keystream(length=1024, seed=0xACE1):
    """Fixed pseudo-random byte sequence from a 16-bit Galois LFSR."""
    out = bytearray(length)
    reg = seed
    for i in range(length):
        byte = 0
        for _ in range(8):
            bit = reg & 1
            reg >>= 1
            if bit:
                reg ^= 0xB400
            byte = (byte << 1) | bit
        out[i] = byte
    return bytes(out)


KEYSTREAM = _build_keystream()
KLEN = len(KEYSTREAM)


def _scramble(data, offset):
    """XOR with the keystream. Its own inverse, so TX and RX share it.

    Without it, a run of zero bits becomes a run of symbols with no phase
    transition, and because a retransmission resends the identical pattern,
    ARQ could not recover from one.
    """
    ks = KEYSTREAM
    return bytes(b ^ ks[(i + offset) % KLEN] for i, b in enumerate(data))


HELP = (
    "commands:\n"
    "  <text>              send a text message to the selected conversation\n"
    "  /to <addr>          talk to one peer (end-to-end sealed per pair)\n"
    "  /to all             talk to everyone on the air (group channel)\n"
    "  /peers              who is reachable\n"
    "  /sendfile <path>    send a file to the selected conversation\n"
    "  /game new|join|start|roll|cancel   Snakes & Ladders (group)\n"
    "  /stats              print link counters\n"
    "  /mac                MAC state: role, hub, members, ranging\n"
    "  /secure [addr]      encryption status, key fingerprints\n"
    "  /group              group channel: keys, repairs, losses\n"
    "  /clear              clear the transcript and the stored history\n"
    "  /help               this list"
)


class BadFrame(Exception):
    """Raised by parse() when a received buffer is not a valid link frame."""


def build(ftype, dst, src, seq, ack, payload=b'', flags=0, offset=0):
    """Serialise one link frame: clear offset byte, then scrambled body+CRC."""
    if len(payload) > MAX_FRAME_PAYLOAD:
        raise ValueError('payload too long: %d' % len(payload))
    body = _HDR.pack(((VERSION & 0x0F) << 4) | (ftype & 0x0F),
                     dst & 0xFF, src & 0xFF, seq & 0xFFFF, ack & 0xFFFF,
                     flags & 0xFF, len(payload)) + payload
    body += struct.pack('!I', zlib.crc32(body) & 0xFFFFFFFF)
    offset &= 0xFF
    return bytes([offset]) + _scramble(body, offset)


def parse(raw):
    """Validate and decode one link frame. Raises BadFrame on any defect."""
    raw = bytes(raw)
    if len(raw) < LINK_OVERHEAD:
        raise BadFrame('runt frame, %d bytes' % len(raw))
    raw = _scramble(raw[1:], raw[0])
    body, crc = raw[:-CRC_LEN], raw[-CRC_LEN:]
    if struct.unpack('!I', crc)[0] != (zlib.crc32(body) & 0xFFFFFFFF):
        raise BadFrame('crc mismatch')
    v_t, dst, src, seq, ack, flags, plen = _HDR.unpack(body[:HDR_LEN])
    if (v_t >> 4) != VERSION:
        raise BadFrame('unknown version %d' % (v_t >> 4))
    payload = body[HDR_LEN:]
    if len(payload) != plen:
        raise BadFrame('length field %d, got %d' % (plen, len(payload)))
    return {'type': v_t & 0x0F, 'dst': dst, 'src': src, 'seq': seq,
            'ack': ack, 'flags': flags, 'payload': payload}


def peek(raw):
    """(type, dst, src) of a frame this node built, without the CRC check."""
    off = raw[0]
    return ((raw[1] ^ KEYSTREAM[off % KLEN]) & 0x0F,
            raw[2] ^ KEYSTREAM[(1 + off) % KLEN],
            raw[3] ^ KEYSTREAM[(2 + off) % KLEN])


def segment(data, frag_size):
    """Split a blob into fragments and compute its CRC (off the radio thread)."""
    step = max(1, int(frag_size) - 2)          # 2 bytes of fragment index
    frags = [data[i:i + step] for i in range(0, len(data), step)] or [b'']
    return frags, zlib.crc32(data) & 0xFFFFFFFF


def build_file_items(size, total, name, meta, crc, frags, mid):
    """The whole transmit-queue item list for one file transfer (pure)."""
    items = [{'ftype': FT_FILE_START,
              'payload': pack_file_start(size, total, name, meta),
              'label': 'file-start', 'mid': mid, 'frag': None}]
    items.extend({'ftype': FT_FILE_DATA,
                  'payload': struct.pack('!H', i) + frag,
                  'label': 'file-frag %d' % i, 'mid': mid, 'frag': i}
                 for i, frag in enumerate(frags))
    items.append({'ftype': FT_FILE_END, 'payload': struct.pack('!I', crc),
                  'label': 'file-end', 'mid': mid, 'frag': None})
    return items


def pack_file_start(size, total, name, meta=b''):
    """FILE_START payload: fixed header, name, metadata blob."""
    name = name.encode('utf-8', 'replace') if isinstance(name, str) else name
    name = name[:200]
    meta = meta or b''
    if len(meta) > MAX_FILE_META:
        raise ValueError('file metadata too long: %d' % len(meta))
    return (struct.pack('!IH', size, total)
            + bytes([FILE_META_MARK, len(name)]) + name
            + struct.pack('!H', len(meta)) + meta)


_BAD_NAME_CHARS = set('<>:"|?*\\/\x7f')
MAX_NAME_BYTES = 180


def clean_name(name):
    """Make a peer-supplied filename safe to use as a path component."""
    if isinstance(name, bytes):
        name = name.decode('utf-8', 'replace')
    name = str(name).replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(c for c in name
                   if c not in _BAD_NAME_CHARS and ord(c) >= 0x20
                   and not 0x80 <= ord(c) < 0xA0)
    name = name.strip().lstrip('.').strip()
    stem, dot, ext = name.rpartition('.')
    if not dot or len(ext.encode('utf-8')) > 16:
        stem, ext = name, ''
    while stem and len((stem + dot + ext).encode('utf-8')) > MAX_NAME_BYTES:
        stem = stem[:-1]
    name = (stem + dot + ext) if stem else ext
    return name or 'unnamed'


def unique_path(directory, filename):
    """directory/filename, or directory/stem-2.ext, -3 ... if that exists."""
    path = os.path.join(directory, filename)
    if not os.path.exists(path):
        return path
    stem, dot, ext = filename.rpartition('.')
    if not dot:
        stem, ext = filename, ''
    for n in range(2, 100000):
        path = os.path.join(directory, '%s-%d%s%s' % (stem, n, dot, ext))
        if not os.path.exists(path):
            return path
    return os.path.join(directory, '%s-%s%s%s' % (stem, os.urandom(4).hex(),
                                                   dot, ext))


def unpack_file_start(payload):
    """Decode a FILE_START payload. (size, total, name, meta) or None."""
    if len(payload) < 8 or payload[6] != FILE_META_MARK:
        return None
    size, total = struct.unpack('!IH', payload[:6])
    nlen = payload[7]
    name = clean_name(payload[8:8 + nlen])
    tail = payload[8 + nlen:]
    meta = b''
    if len(tail) >= 2:
        mlen = struct.unpack('!H', tail[:2])[0]
        meta = tail[2:2 + mlen]
    return size, total, name, meta


def seq_add(a, n):
    return (a + n) % SEQ_MOD


class _Tx(object):
    """Send state towards one destination."""

    def __init__(self, addr):
        self.addr = addr
        self.txq = deque()          # bulk: our file transfer to this peer
        self.txq_hi = deque()       # replies to its transfer, chat, sync
        self.outq = OrderedDict()   # seq -> entry, sent and not yet acked
        self.due = OrderedDict()    # seq -> True: retransmissions to pull
        self.tx_seq = 0
        self.sync_left = 0
        self.sync_next = 0.0
        self.tx_file = None
        self.srtt = None
        self.rttvar = None
        self.rto = RTO_INIT
        self.last_backoff = -1e9
        self.last_active = 0.0

    def base(self):
        return next(iter(self.outq)) if self.outq else self.tx_seq

    def inflight(self):
        return (self.tx_seq - self.base()) % SEQ_MOD

    def queued(self):
        return len(self.txq) + len(self.txq_hi)


class LinkState(object):
    """Addressing + Selective Repeat ARQ + file transfer, for many peers."""

    def __init__(self, my_addr=1, max_retries=5, frag_size=256, rx_dir='.',
                 window=128, ack_gap=0.03, rto_init=RTO_INIT,
                 rto_min=RTO_MIN, rto_max=RTO_MAX):
        self.my_addr = int(my_addr) & 0xFF
        self.max_retries = int(max_retries)
        self.frag_size = max(16, min(int(frag_size), MAX_PAYLOAD - 8))
        self.rx_dir = rx_dir
        self.window = max(1, min(int(window), MAX_WINDOW))
        self.ack_gap = float(ack_gap)
        self.rto_init = float(rto_init)
        self.rto_min = float(rto_min)
        self.rto_max = float(rto_max)
        self.tx = {}                 # dst -> _Tx
        self._rr = deque()           # destination round-robin order
        self._txno = 0
        self.epoch = random.randint(1, 63)
        # Receive state per source: base (next seq to deliver), buf (frames
        # held until the gap before them fills), epoch.
        self.rx = {}
        self._ack_due = {}
        self._ack_last = {}
        self.rx_files = {}           # src -> inbound transfer in progress
        self.rx_lasts = {}           # src -> verdict of its last completed file
        self.last_seen = {}          # src -> time of its last valid frame
        # Set by the application: tx_gate(dst, now) says whether frames may be
        # sent to dst now (secure session up and dst reachable); seal_overhead
        # is what sealing adds to every frame.
        self.tx_gate = None
        self.seal_overhead = 0
        self.max_file_rounds = 8
        self.stats = dict(tx_frames=0, tx_bytes=0, retx=0, dropped=0,
                          rx_valid=0, rx_bad=0, rx_notme=0, rx_dup=0,
                          ack_tx=0, ack_rx=0, frag_lost=0, file_rounds=0,
                          rx_payload_bytes=0, tx_payload_bytes=0,
                          fast_retx=0, timeout_retx=0, rx_skipped=0,
                          rx_resync=0, rx_legacy=0, rtt_samples=0)

    # ------------------------------------------------------------------ util
    def banner(self):
        return ('link up [%s]: my_addr=%d  frag=%dB  retries=%d  ARQ=%s  '
                'RTO %.1f-%.1fs\n%s'
                % (REVISION, self.my_addr, self.frag_size, self.max_retries,
                   'selective-repeat window %d' % self.window
                   if self.window > 1 else 'stop-and-wait (window 1)',
                   self.rto_min, self.rto_max, HELP))

    def peer(self, dst):
        dst = int(dst) & 0xFF
        p = self.tx.get(dst)
        if p is None:
            p = self.tx[dst] = _Tx(dst)
            p.rto = self.rto_init
            self._rr.append(dst)
        return p

    def _gate(self, dst, now):
        return self.tx_gate is None or self.tx_gate(dst, now)

    @staticmethod
    def _evt(out, **kw):
        out.append(('evt', kw))

    def note_tx(self, frame_len):
        """Account for a frame produced outside this state machine."""
        self.stats['tx_frames'] += 1
        self.stats['tx_bytes'] += frame_len

    def reset_peer(self, src):
        """The peer restarted: forget per-peer receive state from its old life."""
        out = []
        self.rx.pop(src, None)
        self._ack_due.pop(src, None)
        rf = self.rx_files.pop(src, None)
        if rf is not None:
            self._evt(out, e='rx_file_abandoned', src=src, name=rf['name'],
                      got=len(rf['frags']), total=rf['total'])
        return out

    def kick(self, now):
        return []

    def queued(self, dst=None):
        if dst is not None:
            p = self.tx.get(dst)
            return p.queued() if p else 0
        return sum(p.queued() for p in list(self.tx.values()))

    def wants(self):
        """Destinations with anything to send - the app keys sessions on it."""
        return [d for d, p in self.tx.items()
                if p.queued() or p.outq or p.due or p.sync_left]

    def _enqueue(self, dst, ftype, payload, label, mid=None, frag=None,
                 prio='bulk'):
        """prio: 'ctl' = front of txq_hi, 'msg' = back of txq_hi, 'bulk' = txq."""
        p = self.peer(dst)
        item = {'ftype': ftype, 'payload': payload, 'label': label,
                'mid': mid, 'frag': frag}
        if prio == 'ctl':
            p.txq_hi.appendleft(item)
        elif prio == 'msg':
            p.txq_hi.append(item)
        else:
            p.txq.append(item)
        return p

    def _flags(self, extra=0):
        return extra | (self.epoch << EPOCH_SHIFT)

    def stats_line(self, now=None):
        s = self.stats
        good = s['rx_valid']
        total = good + s['rx_bad']
        per = (100.0 * s['rx_bad'] / total) if total else 0.0
        return ('tx frames=%d bytes=%d retx=%d (fast %d) dropped=%d | '
                'rx ok=%d bad=%d (%.1f%%) dup=%d not-mine=%d | '
                'ack tx=%d rx=%d | queued=%d | frags lost=%d file rounds=%d'
                % (s['tx_frames'], s['tx_bytes'], s['retx'], s['fast_retx'],
                   s['dropped'], good, s['rx_bad'], per, s['rx_dup'],
                   s['rx_notme'], s['ack_tx'], s['ack_rx'], self.queued(),
                   s['frag_lost'], s['file_rounds']))

    def peer_snapshot(self, dst, now=None):
        p = self.tx.get(dst)
        if p is None:
            return {'queued': 0, 'inflight': 0, 'rto': self.rto_init,
                    'srtt': None, 'file': None}
        return {'queued': p.queued(), 'inflight': len(p.outq),
                'rto': round(p.rto, 3),
                'srtt': round(p.srtt, 3) if p.srtt is not None else None,
                'file': (p.tx_file or {}).get('name')}

    def snapshot(self, now=None):
        """Machine-readable counterpart of stats_line(), for the UI."""
        s = dict(self.stats)
        total = s['rx_valid'] + s['rx_bad']
        s['per'] = (100.0 * s['rx_bad'] / total) if total else 0.0
        s['queued'] = self.queued()
        s['my_addr'] = self.my_addr
        s['window'] = self.window
        peers = list(self.tx.items())
        s['inflight'] = sum(len(p.outq) for _, p in peers)
        s['revision'] = REVISION
        s['frag_size'] = self.frag_size
        s['max_retries'] = self.max_retries
        s['peers'] = {str(d): self.peer_snapshot(d, now) for d, _ in peers}
        return s

    # -------------------------------------------------------------- outbound
    def send_data(self, dst, payload, now, mid=None, label='chat'):
        """Queue one opaque application payload as a DATA frame to dst."""
        out = []
        payload = bytes(payload)[:MAX_PAYLOAD]
        p = self._enqueue(dst, FT_DATA, payload, label, mid=mid, prio='msg')
        p.last_active = now
        if mid is not None:
            self._evt(out, e='tx_state', mid=mid, state='queued',
                      queued=p.queued(), dst=dst)
        return out

    def send_file(self, dst, name, data, now, meta=b'', mid=None,
                  prepared=None, items=None):
        """Queue a whole file transfer to dst (one at a time per peer)."""
        out = []
        p = self.peer(dst)
        if p.tx_file is not None:
            out.append(('log', 'a file transfer to %d is already in progress'
                        % dst))
            self._evt(out, e='tx_file_done', mid=mid, ok=False, reason='busy',
                      dst=dst)
            return out
        name = os.path.basename(name) or 'unnamed'
        if prepared is not None:
            frags, crc = prepared
        else:
            frags, crc = segment(data, self.frag_size)
        if len(frags) > 0xFFFF:
            out.append(('log', 'file needs %d fragments, max 65535; '
                               'raise frag_size' % len(frags)))
            self._evt(out, e='tx_file_done', mid=mid, ok=False,
                      reason='too many fragments', dst=dst)
            return out
        p.tx_file = {'name': name, 'frags': frags, 'total': len(frags),
                     'size': len(data), 'crc': crc, 'round': 1,
                     'deadline': None, 'mid': mid, 'meta': meta,
                     'acked': set()}
        p.last_active = now
        if items is None:
            items = build_file_items(len(data), len(frags), name, meta, crc,
                                     frags, mid)
        p.txq.extend(items)
        out.append(('log', 'sending %s to %d: %d bytes in %d fragments'
                    % (name, dst, len(data), len(frags))))
        self._evt(out, e='tx_file_start', mid=mid, name=name, size=len(data),
                  total=len(frags), dst=dst)
        return out

    # ------------------------------------------------------------------ pull
    def pull(self, now, fits, max_frames=None, bulk=True, urgent=True):
        """Hand the MAC the most urgent frames that fit.

        fits(link_frame_len, dst) -> bool must consume the frame's airtime
        from the caller's budget when it returns True (r7.2: the airtime of a
        frame depends on the modulation of the link to dst). Order: owed SACKs, due
        retransmissions, window syncs, high priority, bulk - destinations
        round-robin within each class. r7.1: urgent=False skips everything
        but bulk and bulk=False skips bulk, so the app can put the group
        channel's frames between the two.
        """
        out = []
        sent = [0]

        def room():
            return max_frames is None or sent[0] < max_frames

        def emit(frame, dst):
            out.append(('tx', frame, dst))
            sent[0] += 1
            self.stats['tx_frames'] += 1
            self.stats['tx_bytes'] += len(frame) + self.seal_overhead

        if not urgent:
            return self._pull_new(out, now, fits, ('txq',), room, emit)
        # 1. SACKs we owe.
        for src in list(self._ack_due):
            if not room():
                return out
            if not self._ack_due.get(src) or src not in self.rx:
                continue
            if now - self._ack_last.get(src, -1e9) < self.ack_gap:
                continue
            if not self._gate(src, now):
                continue
            payload = self._sack(src)
            frame = build(FT_ACK, src, self.my_addr, 0,
                          self.rx[src]['base'], payload, 0,
                          int(now * 1000))
            if not fits(len(frame), src):
                return out
            emit(frame, src)
            self.stats['ack_tx'] += 1
            self._ack_due[src] = False
            self._ack_last[src] = now

        order = list(self._rr)
        if order:
            self._rr.rotate(-1)
        # 2. Retransmissions that are due.
        for dst in order:
            p = self.tx[dst]
            if not p.due or not self._gate(dst, now):
                continue
            for seq in list(p.due):
                if not room():
                    return out
                entry = p.outq.get(seq)
                p.due.pop(seq, None)
                if entry is None:
                    continue
                if entry['tries'] > self.max_retries:
                    self._abandon(out, p, entry, now)
                    continue
                frame = self._frame(p, entry, retry=True)
                if not fits(len(frame), dst):
                    p.due[seq] = True
                    p.due.move_to_end(seq, last=False)
                    return out
                entry['tries'] += 1
                self.stats['retx'] += 1
                if entry.get('fast'):
                    self.stats['fast_retx'] += 1
                else:
                    self.stats['timeout_retx'] += 1
                entry['fast'] = False
                self._stamp(p, entry, now)
                emit(frame, dst)
                if entry['mid'] is not None:
                    self._evt(out, e='tx_state', mid=entry['mid'],
                              state='retry', tries=entry['tries'],
                              frag=entry['frag'], queued=p.queued(), dst=dst)
        # 3. Window-base syncs after we gave up on a frame.
        for dst in order:
            p = self.tx[dst]
            if not p.sync_left or now < p.sync_next or not self._gate(dst, now):
                continue
            if not room():
                return out
            frame = build(FT_IDLE, dst, self.my_addr, 0, p.base(), b'',
                          self._flags(FLAG_SYNC), 0)
            if not fits(len(frame), dst):
                return out
            p.sync_left -= 1
            p.sync_next = now + 0.5
            emit(frame, dst)
        # 4./5. New frames: high priority first, then bulk.
        return self._pull_new(out, now, fits,
                              ('txq_hi', 'txq') if bulk else ('txq_hi',),
                              room, emit)

    def _pull_new(self, out, now, fits, queues, room, emit):
        order = list(self._rr)
        for queue_name in queues:
            progress = True
            while progress:
                progress = False
                for dst in order:
                    p = self.tx[dst]
                    q = getattr(p, queue_name)
                    if not q or p.inflight() >= self.window:
                        continue
                    if not self._gate(dst, now):
                        continue
                    if not room():
                        return out
                    item = q[0]
                    entry = dict(item, seq=p.tx_seq, tries=1,
                                 bulk=(queue_name == 'txq'), fast=False)
                    frame = self._frame(p, entry, retry=False)
                    if not fits(len(frame), dst):
                        return out
                    q.popleft()
                    p.tx_seq = seq_add(p.tx_seq, 1)
                    p.outq[entry['seq']] = entry
                    self._stamp(p, entry, now)
                    emit(frame, dst)
                    p.last_active = now
                    self.stats['tx_payload_bytes'] += len(item['payload'])
                    if item['mid'] is not None:
                        self._evt(out, e='tx_state', mid=item['mid'],
                                  state='sent', tries=1, frag=item['frag'],
                                  queued=p.queued(), dst=dst)
                    progress = True
        return out

    def _frame(self, p, entry, retry):
        return build(entry['ftype'], p.addr, self.my_addr, entry['seq'],
                     p.base(), entry['payload'],
                     self._flags(FLAG_RETRY if retry else 0),
                     (entry['seq'] + 37 * entry['tries']) & 0xFF)

    def _stamp(self, p, entry, now):
        entry['txno'] = self._txno
        self._txno += 1
        entry['sent_at'] = now
        entry['deadline'] = now + p.rto + self.ack_gap
        entry.pop('held_since', None)

    def backlog(self, now, cost):
        """(high, bulk) airtime in bytes the MAC should ask a grant for.

        cost(link_len, dst) gives the on-air bytes of one frame (PHY + seal +
        pad) to dst.
        New frames are counted up to one window per destination: a grant
        arrives two or three cycles after the report, by which time SACKs have
        normally reopened the window. Counting only the space open right now
        made the grants lag the window and halved throughput.
        """
        hi = bulk = 0
        for src, due in self._ack_due.items():
            if due and src in self.rx and self._gate(src, now):
                hi += cost(LINK_OVERHEAD + SACK_LEN, src)
        for dst, p in self.tx.items():
            if not self._gate(dst, now):
                continue
            for seq in p.due:
                e = p.outq.get(seq)
                if e is not None:
                    hi += cost(LINK_OVERHEAD + len(e['payload']), dst)
            if p.sync_left:
                hi += cost(LINK_OVERHEAD, dst)
            space = self.window
            for item in list(p.txq_hi)[:space]:
                hi += cost(LINK_OVERHEAD + len(item['payload']), dst)
            space -= min(space, len(p.txq_hi))
            for item in list(p.txq)[:space]:
                bulk += cost(LINK_OVERHEAD + len(item['payload']), dst)
        return hi, bulk

    def _abandon(self, out, p, entry, now):
        """Give up on one frame after max_retries."""
        p.outq.pop(entry['seq'], None)
        p.due.pop(entry['seq'], None)
        self.stats['dropped'] += 1
        p.sync_left, p.sync_next = 3, now
        label = entry['label']
        if entry['mid'] is not None:
            self._evt(out, e='tx_state', mid=entry['mid'], state='failed',
                      tries=entry['tries'], frag=entry['frag'],
                      queued=p.queued(), dst=p.addr)
        if label.startswith('file-frag'):
            self.stats['frag_lost'] += 1
        elif label == 'file-start' and p.tx_file is not None:
            self._restart_file(out, p)
        else:
            out.append(('log', 'dropped after %d attempts: %s to %d'
                        % (entry['tries'], label, p.addr)))

    # --------------------------------------------------------- operator
    def on_user(self, text, now, dst=None):
        out = []
        text = (text or '').strip()
        if not text:
            return out
        cmd = text.split(None, 1)[0].lower()
        if cmd == '/help':
            out.append(('log', HELP))
        elif cmd == '/stats':
            out.append(('log', self.stats_line(now)))
        elif not text.startswith('/') and dst is not None:
            data = text.encode('utf-8', 'replace')[:self.frag_size]
            self._enqueue(dst, FT_DATA, data, 'chat', prio='msg')
        else:
            out.append(('log', 'unknown command %s' % cmd))
        return out

    # --------------------------------------------------------------- inbound
    def on_rx(self, raw, now):
        try:
            frm = parse(raw)
        except BadFrame:
            self.stats['rx_bad'] += 1
            return []
        self.stats['rx_valid'] += 1
        return self.on_frame(frm, now)

    def on_frame(self, frm, now):
        """Process one parsed frame (opened by bpsk_secure when sealed)."""
        out = []
        if frm['dst'] not in (self.my_addr, BROADCAST):
            self.stats['rx_notme'] += 1
            return out
        src = frm['src']
        self.last_seen[src] = now
        ftype = frm['type']
        if ftype == FT_IDLE:
            # Only a unicast window-sync may move the window.
            if (frm['dst'] == self.my_addr and frm['flags'] & FLAG_SYNC
                    and frm['flags'] >> EPOCH_SHIFT):
                st = self.rx.get(src)
                if st is not None:
                    self._check_epoch(out, frm, st)
                    self._advance(out, src, st, frm['ack'], now)
            return out
        if ftype == FT_ACK:
            self.stats['ack_rx'] += 1
            self._on_sack(out, frm, now)
            return out
        if ftype > FT_FILE_DONE:
            return out
        if not frm['flags'] >> EPOCH_SHIFT:
            self.stats['rx_legacy'] += 1
            return out
        st = self.rx.get(src)
        if st is None:
            st = self.rx[src] = {'base': frm['ack'], 'buf': {},
                                 'epoch': frm['flags'] >> EPOCH_SHIFT}
        self._check_epoch(out, frm, st)
        self._advance(out, src, st, frm['ack'], now)
        seq = frm['seq']
        if (seq - st['base']) % SEQ_MOD < HALF and seq not in st['buf']:
            st['buf'][seq] = frm
            self._release(out, st, now)
        else:
            self.stats['rx_dup'] += 1
        self._ack_due[src] = True
        return out

    # ----------------------------------------------------- selective repeat
    def _check_epoch(self, out, frm, st):
        ep = frm['flags'] >> EPOCH_SHIFT
        if ep != st['epoch']:
            st['epoch'] = ep
            st['base'] = frm['ack']
            st['buf'].clear()
            self.stats['rx_resync'] += 1
            out.append(('log', 'peer %d restarted its link (new epoch), '
                               'receive window reset' % frm['src']))

    def _release(self, out, st, now):
        buf = st['buf']
        while st['base'] in buf:
            frm = buf.pop(st['base'])
            st['base'] = seq_add(st['base'], 1)
            self.stats['rx_payload_bytes'] += len(frm['payload'])
            self._deliver(out, frm, now)

    def _advance(self, out, src, st, base, now):
        """Apply the sender's window base carried in its header."""
        diff = (base - st['base']) % SEQ_MOD
        if diff == 0 or diff >= SEQ_MOD - MAX_WINDOW:
            return
        if diff < HALF:
            buf = st['buf']
            while st['base'] != base:
                frm = buf.pop(st['base'], None)
                st['base'] = seq_add(st['base'], 1)
                if frm is None:
                    self.stats['rx_skipped'] += 1
                else:
                    self.stats['rx_payload_bytes'] += len(frm['payload'])
                    self._deliver(out, frm, now)
            self._release(out, st, now)
            return
        st['base'] = base
        st['buf'].clear()
        self.stats['rx_resync'] += 1

    def _sack(self, src):
        st = self.rx[src]
        base, bits = st['base'], 0
        for seq in st['buf']:
            d = (seq - base) % SEQ_MOD
            if 1 <= d <= SACK_BITS:
                bits |= 1 << (d - 1)
        return struct.pack('!H', base) + bits.to_bytes(32, 'little')

    def _on_sack(self, out, frm, now):
        src = frm['src']
        p = self.tx.get(src)
        if p is None:
            return
        pl = frm['payload']
        if len(pl) < SACK_LEN:
            return
        base = struct.unpack('!H', pl[:2])[0]
        bits = int.from_bytes(pl[2:SACK_LEN], 'little')
        acked = []
        for seq, entry in list(p.outq.items()):
            d = (seq - base) % SEQ_MOD
            hit = d >= HALF or (1 <= d <= SACK_BITS and (bits >> (d - 1)) & 1)
            if hit:
                acked.append(p.outq.pop(seq))
                p.due.pop(seq, None)
        if not acked:
            return
        for entry in acked:
            if entry['tries'] == 1:              # Karn: unambiguous sample
                self._rtt(p, now - entry['sent_at'])
            self._on_acked(out, p, entry)
        # Fast retransmit: per (sender, receiver) the path is FIFO - uplink
        # bursts are in order and the hub relays in order - so a frame still
        # unacked while one sent AFTER it was acknowledged has been lost.
        newest = max(e['txno'] for e in acked)
        for entry in list(p.outq.values()):
            if entry['txno'] < newest and entry['seq'] not in p.due:
                entry['fast'] = True
                p.due[entry['seq']] = True

    def _rtt(self, p, sample):
        self.stats['rtt_samples'] += 1
        if p.srtt is None:
            p.srtt, p.rttvar = sample, sample / 2.0
        else:
            p.rttvar = 0.75 * p.rttvar + 0.25 * abs(p.srtt - sample)
            p.srtt = 0.875 * p.srtt + 0.125 * sample
        p.rto = min(self.rto_max, max(self.rto_min, p.srtt + 4.0 * p.rttvar))

    def _on_acked(self, out, p, done):
        if done['mid'] is None:
            return
        self._evt(out, e='tx_state', mid=done['mid'], state='acked',
                  tries=done['tries'], frag=done['frag'], queued=p.queued(),
                  dst=p.addr)
        tf = p.tx_file
        if tf is not None and done['mid'] == tf['mid'] and done['frag'] is not None:
            tf['acked'].add(done['frag'])
            self._evt(out, e='tx_file_progress', mid=tf['mid'],
                      acked=len(tf['acked']), total=tf['total'], dst=p.addr)

    def _deliver(self, out, frm, now):
        ftype, payload, src = frm['type'], frm['payload'], frm['src']
        if ftype == FT_DATA:
            self._evt(out, e='rx_data', src=src, data=payload)
        elif ftype == FT_FILE_START:
            info = unpack_file_start(payload)
            if info is None:
                return
            size, total, name, meta = info
            rf = self.rx_files.get(src)
            if (rf is not None and rf['name'] == name
                    and rf['total'] == total and rf['meta'] == meta):
                return          # repair round for a transfer in progress
            last = self.rx_lasts.get(src)
            if (meta and last is not None and last['name'] == name
                    and last['total'] == total and last['meta'] == meta):
                return          # header of a transfer that already completed
            if rf is not None:
                out.append(('log', 'incoming file %s from %d abandoned by the '
                                   'sender (%d of %d fragments)'
                            % (rf['name'], src, len(rf['frags']),
                               rf['total'])))
                self._evt(out, e='rx_file_abandoned', src=src,
                          name=rf['name'], got=len(rf['frags']),
                          total=rf['total'])
            self.rx_files[src] = {'src': src, 'size': size, 'total': total,
                                  'name': name, 'frags': {}, 'meta': meta,
                                  'started': now}
            out.append(('log', 'incoming file %s from %d: %d bytes, %d '
                               'fragments' % (name, src, size, total)))
            self._evt(out, e='rx_file_start', src=src, name=name, size=size,
                      total=total, meta=meta)
        elif ftype == FT_FILE_DATA:
            rf = self.rx_files.get(src)
            if rf is None or len(payload) < 2:
                return
            idx = struct.unpack('!H', payload[:2])[0]
            if idx >= rf['total']:
                return
            rf['frags'][idx] = payload[2:]
            self._evt(out, e='rx_file_progress', name=rf['name'], src=src,
                      got=len(rf['frags']), total=rf['total'])
        elif ftype == FT_FILE_END:
            self._finish_file(out, src, payload)
        elif ftype == FT_FILE_NACK:
            self._on_nack(out, src, payload)
        elif ftype == FT_FILE_DONE:
            self._on_done(out, src, payload)

    def _finish_file(self, out, src, payload):
        want = struct.unpack('!I', payload[:4])[0] if len(payload) >= 4 else None
        meta = self.rx_files.get(src)
        if meta is None:
            # Our FILE_DONE was lost and the sender asks again: repeat it.
            last = self.rx_lasts.get(src)
            if last is not None and want is not None and want == last['want']:
                self._enqueue(src, FT_FILE_DONE, last['reply'], 'file-done',
                              prio='ctl')
            return
        missing = [i for i in range(meta['total']) if i not in meta['frags']]
        if missing:
            chunk = missing[:MAX_NACK_INDICES]
            p = self.peer(src)
            p.txq_hi = deque(i for i in p.txq_hi if i['label'] != 'file-nack')
            self._enqueue(src, FT_FILE_NACK,
                          b''.join(struct.pack('!H', i) for i in chunk),
                          'file-nack', prio='ctl')
            out.append(('log', 'file %s from %d: %d of %d fragments missing, '
                               'asking for %d of them'
                        % (meta['name'], src, len(missing), meta['total'],
                           len(chunk))))
            self._evt(out, e='rx_file_repair', name=meta['name'], src=src,
                      missing=len(missing), asked=len(chunk))
            return
        del self.rx_files[src]
        data = b''.join(meta['frags'][i] for i in range(meta['total']))
        got = zlib.crc32(data) & 0xFFFFFFFF
        dest = unique_path(self.rx_dir, 'rx_' + meta['name'])
        try:
            with open(dest, 'wb') as fh:
                fh.write(data)
        except (OSError, ValueError) as exc:
            out.append(('log', 'could not write %s: %s' % (dest, exc)))
            dest = None
        ok = (want is None or want == got)
        reply = struct.pack('!BI', 0 if ok else 1, got)
        self.rx_lasts[src] = {'name': meta['name'], 'total': meta['total'],
                              'meta': meta['meta'], 'want': want,
                              'reply': reply}
        self._enqueue(src, FT_FILE_DONE, reply, 'file-done', prio='ctl')
        if ok:
            out.append(('log', 'file %s from %d written, %d bytes, CRC ok'
                        % (dest, src, len(data))))
        else:
            out.append(('log', 'file %s from %d written (%d bytes) but CRC '
                               'MISMATCH (%08x != %08x)'
                        % (dest, src, len(data), got, want)))
        self._evt(out, e='rx_file_done', name=meta['name'], path=dest, ok=ok,
                  size=len(data), crc=got, data=data, meta=meta['meta'],
                  src=src)

    def _on_nack(self, out, src, payload):
        p = self.tx.get(src)
        tf = p.tx_file if p else None
        if tf is None:
            return
        idxs = [struct.unpack('!H', payload[i:i + 2])[0]
                for i in range(0, len(payload) - 1, 2)]
        idxs = [i for i in idxs if i < tf['total']]
        if not idxs:
            return
        if tf['round'] >= self.max_file_rounds:
            out.append(('log', 'file %s to %d: still %d fragments short after '
                               '%d rounds, giving up'
                        % (tf['name'], src, len(idxs), tf['round'])))
            self._purge_file_queue(p)
            self._evt(out, e='tx_file_done', mid=tf['mid'], ok=False,
                      reason='%d fragments never got through' % len(idxs),
                      dst=src)
            p.tx_file = None
            return
        tf['round'] += 1
        tf['deadline'] = None
        self.stats['file_rounds'] += 1
        tf['acked'].difference_update(idxs)
        for i in idxs:
            self._enqueue(src, FT_FILE_DATA,
                          struct.pack('!H', i) + tf['frags'][i],
                          'file-frag %d' % i, mid=tf['mid'], frag=i)
        self._enqueue(src, FT_FILE_END, struct.pack('!I', tf['crc']),
                      'file-end', mid=tf['mid'])
        out.append(('log', '%d is missing %d fragments, resending them '
                           '(round %d)' % (src, len(idxs), tf['round'])))
        self._evt(out, e='tx_file_round', mid=tf['mid'], round=tf['round'],
                  missing=len(idxs), dst=src)

    def _on_done(self, out, src, payload):
        p = self.tx.get(src)
        tf = p.tx_file if p else None
        status = payload[0] if payload else 1
        crc = struct.unpack('!I', payload[1:5])[0] if len(payload) >= 5 else None
        if tf is None:
            return
        if status == 0 and crc is not None and crc != tf['crc']:
            return                  # verdict on an earlier file
        name, mid = tf['name'], tf['mid']
        p.tx_file = None
        self._purge_file_queue(p)
        if status == 0:
            out.append(('log', '%d confirmed %s received complete and '
                               'CRC-correct' % (src, name)))
            self._evt(out, e='tx_file_done', mid=mid, ok=True, dst=src)
        else:
            out.append(('log', '%d reassembled %s but the CRC did not match'
                        % (src, name)))
            self._evt(out, e='tx_file_done', mid=mid, ok=False,
                      reason='CRC mismatch at the receiver', dst=src)

    def _restart_file(self, out, p):
        tf = p.tx_file
        if tf is None:
            return
        if tf['round'] >= self.max_file_rounds:
            out.append(('log', 'file %s: %d never acknowledged FILE_START, '
                               'giving up' % (tf['name'], p.addr)))
            self._purge_file_queue(p)
            self._evt(out, e='tx_file_done', mid=tf['mid'], ok=False,
                      reason='the peer never acknowledged the file header',
                      dst=p.addr)
            p.tx_file = None
            return
        tf['round'] += 1
        tf['deadline'] = None
        tf['acked'].clear()
        self.stats['file_rounds'] += 1
        self._purge_file_queue(p)
        p.txq.extend(build_file_items(tf['size'], tf['total'], tf['name'],
                                      tf['meta'], tf['crc'], tf['frags'],
                                      tf['mid']))
        self._evt(out, e='tx_file_round', mid=tf['mid'], round=tf['round'],
                  missing=tf['total'], dst=p.addr)

    def _purge_file_queue(self, p):
        """Drop what is left of OUR transfer to p (bulk queue and window)."""
        p.txq = deque(i for i in p.txq if not i['label'].startswith('file'))
        stale = [e for e in p.outq.values()
                 if e['bulk'] and e['label'].startswith('file')]
        for entry in stale:
            p.outq.pop(entry['seq'], None)
            p.due.pop(entry['seq'], None)
        if stale:
            p.sync_left, p.sync_next = 3, 0.0

    # ------------------------------------------------------------------ tick
    def on_tick(self, now):
        """Retransmission timers and file-transfer timers."""
        out = []
        for dst, p in self.tx.items():
            ready = self._gate(dst, now)
            timed_out = False
            for entry in list(p.outq.values()):
                if entry['seq'] in p.due or now < entry['deadline']:
                    continue
                if not ready:
                    held = entry.setdefault('held_since', now)
                    if now - held < HOLD_LIMIT:
                        entry['deadline'] = now + p.rto
                        continue
                    entry['tries'] = self.max_retries + 1
                    self._abandon(out, p, entry, now)
                    continue
                entry['fast'] = False
                p.due[entry['seq']] = True
                timed_out = True
            if timed_out and now - p.last_backoff > p.rto:
                p.last_backoff = now
                p.rto = min(self.rto_max, p.rto * 2.0)
            self._file_timer(out, p, now, ready)
        return out

    def _file_timer(self, out, p, now, ready):
        tf = p.tx_file
        if tf is None:
            return
        own_pending = any(e['bulk'] for e in p.outq.values())
        if not ready:
            tf['deadline'] = None
        elif not p.txq and not own_pending:
            if tf['deadline'] is None:
                tf['deadline'] = now + max(3.0, 3.0 * p.rto)
            elif now >= tf['deadline']:
                if tf['round'] >= self.max_file_rounds:
                    out.append(('log', 'file %s: no reply from %d after %d '
                                       'rounds, giving up'
                                % (tf['name'], p.addr, tf['round'])))
                    self._evt(out, e='tx_file_done', mid=tf['mid'], ok=False,
                              reason='the peer never reported the result',
                              dst=p.addr)
                    p.tx_file = None
                else:
                    tf['round'] += 1
                    tf['deadline'] = None
                    self.stats['file_rounds'] += 1
                    self._enqueue(p.addr, FT_FILE_END,
                                  struct.pack('!I', tf['crc']), 'file-end',
                                  mid=tf['mid'])
