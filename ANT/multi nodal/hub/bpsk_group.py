"""Group channel for r7.1: one broadcast conversation for every node.

Where it sits
-------------
    bpsk_app.ChatApp          chat model, "Everyone" conversation, game
        | send_app() / pull()            ^ ('evt', ...) actions
    GroupLink  (this file)    sender key, sealing + signatures, reliable
        |                     broadcast stream, repair, receipts, files
    bpsk_mac.Mac              relays FT_GROUP once on the downlink, caches
                              recent frames and answers repair requests

Pairwise traffic keeps using LinkState + SecureLink (Noise KK per pair). A
group frame is sealed once, travels up to the hub once and down once, and
every node decodes the same transmission: 2 transmissions per message for
any N, where pairwise fan-out costs 2(N-1).

Keys (SPEC_r7.1 section 3)
--------------------------
Every node makes, at start-up, a random 32-byte SENDER KEY, a random 16-bit
key id (kid) and a random Ed25519 SIGNING KEY. It gives the sender key, kid,
signing public key and its current stream position to each peer over that
peer's pairwise Noise KK session (AT_GKEY, a reliable sealed link message).
The pairwise session authenticates the origin, so the signing key needs no
roster entry. The keys live only in memory: a restart rotates them.

    sender key   ChaCha20-Poly1305 confidentiality for everyone in the
                 roster; every member holds it, so on its own it would let
                 one member forge frames as another
    signature    Ed25519 by the origin over every content frame (text,
                 reactions, game moves, file header and trailer, receipts):
                 no member can forge another member's content

File fragments are not signed one by one (64 bytes on a 240-byte
fragment): each carries the hash of the next one, and the first hash is in
the signed file header, so every fragment is tied to its origin too (16
bytes). No member can forge, replace or squat another member's frames.

Wire format: link frame FT_GROUP (0xD), dst 0xFF, src = origin
-----------------------------------------------------------------
    byte  0      version (1)
    byte  1      origin address (must equal the link source)
    byte  2      flags: bit 0 signed, bit 1 unreliable stream, bit 2 plain
    bytes 3-4    kid, uint16 - the origin's sender key
    bytes 5-8    ctr, uint32 - position in the stream
    bytes 9..    ChaCha20-Poly1305(sender key, nonce = stream | 0^7 | ctr,
                                   itype | body, aad = context | bytes 0-8)
    last 64      Ed25519 signature over context | bytes 0 .. end of ciphertext
                 (when bit 0 is set: every type except FDATA)

Two streams per kid: RELIABLE (ctr 0, 1, 2 ... with no gaps: text, files,
reactions, game, receipts) and UNRELIABLE (typing). The stream byte keeps
their nonces apart.

Reliability
-----------
  * Sender: a frame is done when it comes back on the downlink (the ECHO -
    the hub heard it and relayed it). No echo within the echo timeout: the
    same bytes are sent again. A new hub means everything unechoed is sent
    again.
  * Receiver: per (origin, kid) the next ctr to deliver; frames ahead of it
    are held. A gap is asked of the hub (NACK, MAC control frame FT_GCTL),
    which resends from its cache of recent frames or answers GONE. Then the
    origin itself is asked over the pairwise link (AT_GREPAIR) and resends
    from its own history. A frame still missing after that is skipped.
  * The tail of a burst: receipts (MARK, below) carry the origin's own next
    ctr, so a lost LAST frame is noticed within about a second.
  * Duplicates are dropped by ctr before any cryptography is done.

Receipts: every node broadcasts a signed MARK when something changed (at
most once a second): its own stream position and, per origin, how far it
has received (delivered) and how far its operator has read (seen).
"""

import hashlib
import json
import os
import random
import struct
from collections import OrderedDict, deque

import bpsk_crypto as C
import bpsk_link as L

GVER = 1
FT_GROUP = L.FT_GROUP
FT_GCTL = L.FT_GCTL
BROADCAST = L.BROADCAST

GF_SIGNED, GF_UNREL, GF_PLAIN = 0x1, 0x2, 0x4
_GHEAD = struct.Struct('!BBBHI')            # ver, origin, flags, kid, ctr
GHEAD_LEN = _GHEAD.size                     # 9

# Inner types
GI_APP, GI_FSTART, GI_FDATA, GI_FEND, GI_MARK, GI_TYPING = 1, 2, 3, 4, 5, 6
SIGNED_TYPES = (GI_APP, GI_FSTART, GI_FEND, GI_MARK, GI_TYPING)
RELIABLE_TYPES = (GI_APP, GI_FSTART, GI_FDATA, GI_FEND)
UNRELIABLE_TYPES = (GI_MARK, GI_TYPING)
CHAIN_LEN = 16              # FDATA hash chain, anchored in the signed FSTART
FSTART_FIXED = 60           # FSTART body before its metadata
MAX_CANDIDATES = 4          # unverified copies of one ctr (junk cannot crowd
                            # out the genuine frame, which is checked later)
CTR_LIMIT = 0xFFFF0000      # no stream gets near the end of the counter
GI_NAME = {GI_APP: 'app', GI_FSTART: 'file-start', GI_FDATA: 'file-data',
           GI_FEND: 'file-end', GI_MARK: 'mark', GI_TYPING: 'typing'}

# FT_GCTL (MAC level, not sealed): byte 0 sub, byte 1 count, entries
GC_NACK, GC_GONE = 1, 2
_GENTRY = struct.Struct('!BHIB')            # origin, kid, first ctr, count
MAX_GENTRIES = 24

GROUP_OVERHEAD = GHEAD_LEN + 1 + C.TAG_LEN  # 26, + 64 when signed

# Sender
ECHO_WINDOW = 96            # reliable frames sent and not yet echoed
ECHO_RTO_INIT = 2.0
ECHO_RTO_MIN = 0.8
ECHO_RTO_MAX = 6.0
MAX_TRIES = 8
HISTORY_FRAMES = 40000      # own frames kept to answer AT_GREPAIR
HISTORY_AGE = 600.0
KEY_WAIT = 6.0              # hold the first frames this long for key ACKs
KEY_RETRY = 5.0
ACTIVE_TTL = 900.0          # keep distributing keys this long after use
REPAIR_BATCH = 128          # frames resent per AT_GREPAIR

# Receiver
NACK_HOLD = 0.4             # a gap this old is asked of the hub
NACK_EVERY = 1.2
NACK_MAX = 3
GONE_WAIT = 2.0             # the hub has nothing: give the origin's own
ESC_EVERY = 4.0             # echo timer a chance before asking it
ESC_MAX = 3
MAX_AHEAD = 8192            # further ahead than this: resynchronise
JUMP_BACKFILL = 256         # ... keeping this many recent frames to repair
FILE_IDLE = 120.0           # an open group file with no progress is dropped
PENDING_MAX = 256           # frames held per origin while its key is fetched
PENDING_TTL = 30.0
KEYREQ_GAP = 3.0
OLD_STREAM_TTL = 120.0

# Receipts
MARK_MIN_GAP = 1.0
MARK_TAIL = 0.8
MARK_PERIOD = 5.0           # the one repeat of a MARK
MARK_MAX_ENTRIES = 20
TYPING_GAP = 3.0

CACHE_FRAMES = 8192         # MAC-side cache of relayed reliable frames

_CONTEXT = b'bpsk-group/1|'


def _no_constant(name):
    raise ValueError('non-finite number %s' % name)


def file_chain(fid, frags):
    """h[0..n] for a group file: h[n] = 0^16 and
    h[i] = SHA-256('bpsk-gfrag|' + fid + idx + data_i + h[i+1])[:16].
    FSTART carries h[0] (signed); FDATA i carries h[i+1]."""
    h = [bytes(CHAIN_LEN)]
    for i in range(len(frags) - 1, -1, -1):
        h.append(_chain_hash(fid, i, frags[i], h[-1]))
    h.reverse()
    return h


def _chain_hash(fid, idx, data, nxt):
    return hashlib.sha256(b'bpsk-gfrag|' + struct.pack('!IH', fid, idx)
                          + data + nxt).digest()[:CHAIN_LEN]


def parse_head(payload):
    """(origin, flags, kid, ctr) of a group payload, or None."""
    if len(payload) < GHEAD_LEN + 1:
        return None
    ver, origin, flags, kid, ctr = _GHEAD.unpack_from(payload)
    if ver != GVER:
        return None
    return origin, flags, kid, ctr


def pack_gctl(sub, entries):
    entries = list(entries)[:MAX_GENTRIES]
    return bytes([sub, len(entries)]) + b''.join(
        _GENTRY.pack(o & 0xFF, k & 0xFFFF, c & 0xFFFFFFFF, max(1, min(n, 255)))
        for o, k, c, n in entries)


def unpack_gctl(payload):
    if len(payload) < 2:
        return None, []
    sub, n = payload[0], payload[1]
    out = []
    for i in range(n):
        off = 2 + i * _GENTRY.size
        if off + _GENTRY.size > len(payload):
            break
        out.append(_GENTRY.unpack_from(payload, off))
    return sub, out


def ranges(ctrs):
    """Sorted ctrs -> [(first, count)] runs of at most 255."""
    out = []
    for c in sorted(ctrs):
        if out and c == out[-1][0] + out[-1][1] and out[-1][1] < 255:
            out[-1][1] += 1
        else:
            out.append([c, 1])
    return [tuple(r) for r in out]


class GroupCache(object):
    """Recent reliable group frames by (origin, kid, ctr), for repairs.

    Kept by the MAC on every node, so a member that becomes hub can already
    answer for frames relayed under the previous hub.
    """

    def __init__(self, size=CACHE_FRAMES):
        self.size = int(size)
        self.d = OrderedDict()

    def put(self, raw, frm):
        h = parse_head(frm['payload'])
        if h is None or h[1] & GF_UNREL or h[0] != frm['src']:
            return None
        key = (h[0], h[2], h[3])
        raw = bytes(raw)
        lst = self.d.get(key)
        if lst is None:
            self.d[key] = [raw]
            while len(self.d) > self.size:
                self.d.popitem(last=False)
        elif raw not in lst and len(lst) < MAX_CANDIDATES:
            # MAC frames are not authenticated and the hub holds no group
            # key in its MAC: keep a few distinct copies, so a junk frame
            # sent first cannot hide the genuine one; receivers pick.
            lst.append(raw)
        return key

    def get(self, key):
        return list(self.d.get(key) or [])

    def __len__(self):
        return len(self.d)


def _nonce(flags, ctr):
    return bytes([2 if flags & GF_UNREL else 1]) + bytes(7) + \
        struct.pack('!I', ctr & 0xFFFFFFFF)


class _Stream(object):
    """Receive state of one (origin, kid) reliable stream."""

    __slots__ = ('origin', 'kid', 'next', 'hw', 'held', 'missing', 'lost',
                 'read', 'last', 'win')

    def __init__(self, origin, kid, start, now):
        self.origin, self.kid = origin, kid
        self.next = start            # next ctr to deliver
        self.hw = start              # one past the highest ctr known to exist
        self.held = {}               # ctr -> [(itype, body, verified)]
        self.missing = {}            # ctr -> repair state
        self.lost = set()            # given up: skipped by delivery
        self.read = start            # operator has seen everything below
        self.last = now
        self.win = None              # unreliable-stream replay window


class _Win(object):
    """Replay window for the unreliable stream (like bpsk_secure._Window)."""

    def __init__(self, size=2048):
        self.top, self.bits, self.size = -1, 0, size

    def fresh(self, n):
        if n > self.top:
            return True
        d = self.top - n
        return d < self.size and not (self.bits >> d) & 1

    def mark(self, n):
        if n > self.top:
            s = n - self.top
            self.bits = (((self.bits << s) | 1) & ((1 << self.size) - 1)
                         if s < self.size else 1)
            self.top = n
        else:
            self.bits |= 1 << (self.top - n)


class GroupLink(object):
    """Sender key, reliable broadcast stream and repair for one node.

    Entry points return lists of actions:
        ('log', str)
        ('evt', dict)                       for the application
        ('pair', dst, atype, body, mid)     a pairwise app message (sealed
                                            link DATA) - key, key request,
                                            repair request
        ('ctl', raw, dst)                   an unsealed MAC control frame
    """

    def __init__(self, my_addr, secure=True, network='bpsk-lab', rx_dir='.',
                 frag_size=256, rng=None):
        self.my_addr = int(my_addr) & 0xFF
        self.secure = bool(secure)
        self.network = network
        self.rx_dir = rx_dir
        self.frag_size = int(frag_size)
        self.rng = rng or random.Random()
        self.kid = self.rng.randint(1, 0xFFFF)
        if self.secure:
            self.skey = os.urandom(32)
            self.sseed = os.urandom(32)
            self.spub = C.ed25519_public(self.sseed)
        else:
            self.skey = self.sseed = None
            self.spub = bytes(32)
        self.rel_next = 0
        self.unrel_next = 0
        self.q_hi = deque()          # new items, numbered when first pulled
        self.q_bulk = deque()
        self.q_unrel = deque()       # ready unreliable frames
        self.q_repair = deque()      # ctrs to resend for AT_GREPAIR
        self.inflight = OrderedDict()   # ctr -> entry (sent, not echoed)
        self.due = OrderedDict()        # ctr -> True: resend
        self.history = OrderedDict()    # ctr -> (raw, t)
        self.srtt = None
        self.rttvar = None
        self.rto = ECHO_RTO_INIT
        self.last_backoff = -1e9
        self.peers = {}              # addr -> key state, both directions
        self.streams = {}            # (origin, kid) -> _Stream
        self.pending = {}            # origin -> deque of (t, frm)
        self.key_mids = {}           # mid -> peer, for AT_GKEY delivery
        self.online = set()
        self.active_until = 0.0
        self.key_wait_until = 0.0
        self.hub = None
        self.is_hub = False
        self.can_send = lambda: True
        self.new_mid = None          # set by the app: shared mid space
        self.last_rel_pull = -1e9
        self.announced = 0
        self.last_mark = -1e9
        self.marks_dirty = False
        self.mark_repeat = False
        self.receipts = {}           # reporter -> (thru, read) of OUR stream
        self.rx_files = {}           # (origin, fid) -> assembly
        self.tx_files = {}           # fid -> progress
        self.last_typing_tx = -1e9
        self._last_repair = -1e9
        self.stats = dict(tx=0, tx_bytes=0, resent=0, echoed=0, failed=0,
                          rx=0, rx_dup=0, rx_auth_fail=0, rx_unsigned=0,
                          rx_pending=0, rx_plain_refused=0, nack_tx=0,
                          esc_tx=0, repairs_sent=0, lost=0, marks_tx=0,
                          marks_rx=0, gone_rx=0, keys_tx=0, keys_rx=0,
                          keyreq_tx=0, files_tx=0, files_rx=0)

    # ------------------------------------------------------------ helpers
    def _peer(self, addr):
        p = self.peers.get(addr)
        if p is None:
            p = self.peers[addr] = {
                'keys': {},          # kid -> {'key', 'spub', 'start', 't'}
                'kid': None,         # its current kid
                'state': None,       # our key to it: None | 'sent' | 'acked'
                'retired': deque(maxlen=8),   # kids of its earlier processes
                'next_try': 0.0, 'keyreq_at': -1e9}
        return p

    def _aad(self, head):
        return _CONTEXT + self.network.encode('utf-8') + b'|' + head

    def _seal(self, itype, body, flags, ctr):
        flags |= GF_PLAIN if not self.secure else 0
        head = _GHEAD.pack(GVER, self.my_addr, flags, self.kid, ctr)
        inner = bytes([itype]) + body
        if not self.secure:
            return head + inner
        ct = C.aead_encrypt(self.skey, _nonce(flags, ctr), inner,
                            self._aad(head))
        out = head + ct
        if flags & GF_SIGNED:
            out += C.ed25519_sign(self.sseed, self._aad(out))
        return out

    def _frame(self, payload, ctr):
        return L.build(FT_GROUP, BROADCAST, self.my_addr, 0, 0, payload, 0,
                       ctr & 0xFF)

    @staticmethod
    def link_len(body_len, signed):
        return (L.LINK_OVERHEAD + GROUP_OVERHEAD + body_len
                + (C.SIG_LEN if signed else 0))

    def text_room(self):
        """Envelope bytes one signed group frame can carry."""
        return self.frag_size + 37 - GROUP_OVERHEAD - C.SIG_LEN

    def activate(self, now):
        """The group is in use: hand our key to everyone on the air."""
        first = now >= self.active_until
        self.active_until = now + ACTIVE_TTL
        if first:
            self.key_wait_until = now + KEY_WAIT
        return self._push_keys(now)

    def active(self, now):
        return now < self.active_until

    def set_online(self, online, now):
        self.online = set(a for a in online if a != self.my_addr)
        out = []
        if self.active(now):
            out += self._push_keys(now)
        return out

    def set_hub(self, hub, is_hub, now):
        """A new hub: whatever it may not have relayed is sent again."""
        changed = hub != self.hub
        self.hub, self.is_hub = hub, bool(is_hub)
        if changed and hub is not None:
            for ctr in self.inflight:
                self.due[ctr] = True
            for st in self.streams.values():
                for m in st.missing.values():
                    m['next'] = min(m['next'], now + NACK_HOLD)
                    m['nacks'] = 0
                    m['esc'] = 0
                    m['gone'] = None

    def peer_restarted(self, addr):
        """The peer lost our key with its old process."""
        p = self.peers.get(addr)
        if p is not None:
            p['state'] = None
            p['next_try'] = 0.0

    def keys_ready(self, now):
        if not self.secure:
            return True
        if now >= self.key_wait_until:
            return True
        return all(self._peer(a)['state'] == 'acked' for a in self.online)

    def _push_keys(self, now):
        out = []
        for a in sorted(self.online):
            p = self._peer(a)
            if p['state'] is None and now >= p['next_try']:
                out += self._send_key(a, now)
        return out

    def _send_key(self, dst, now):
        p = self._peer(dst)
        body = struct.pack('!HI', self.kid, self.rel_next)
        body += (self.skey + self.spub) if self.secure else bytes(64)
        mid = self.new_mid() if self.new_mid else None
        if mid is not None:
            self.key_mids[mid] = dst
        p['state'] = 'sent'
        p['next_try'] = now + KEY_RETRY
        self.stats['keys_tx'] += 1
        return [('pair', dst, 'gkey', body, mid)]

    # -------------------------------------------------------------- send
    def send_app(self, env, now, mid=None, label='text', bulk=False):
        """Queue one signed application envelope on the reliable stream."""
        item = {'itype': GI_APP, 'body': bytes(env), 'mid': mid,
                'signed': True, 'label': label}
        (self.q_bulk if bulk else self.q_hi).append(item)
        return self.activate(now)

    def meta_room(self):
        """Metadata bytes that fit in one signed FSTART."""
        return self.text_room() - FSTART_FIXED

    def send_file(self, fid, name, data_len, frags, sha, meta, now, mid=None,
                  chain=None):
        """Queue a whole broadcast file: header, fragments, trailer.

        frags must be at most frag_size - CHAIN_LEN bytes each; chain is
        file_chain(fid, frags) (computed here if not given).
        """
        if not 0 < len(frags) <= 0xFFFF:
            return [('evt', {'e': 'g_file_tx', 'mid': mid, 'fid': fid,
                             'state': 'failed', 'done': 0, 'total': 0,
                             'reason': '%d fragments - at most 65535'
                                       % len(frags)})]
        meta = bytes(meta)
        if len(meta) > self.meta_room():
            meta = b'{}'
        chain = chain or file_chain(fid, frags)
        start = (struct.pack('!IIH', fid, data_len, len(frags)) + sha
                 + chain[0] + struct.pack('!H', len(meta)) + meta)
        self.q_bulk.append({'itype': GI_FSTART, 'body': start, 'mid': mid,
                            'signed': True, 'label': 'file-start',
                            'fid': fid})
        for i, frag in enumerate(frags):
            self.q_bulk.append({'itype': GI_FDATA, 'mid': mid, 'fid': fid,
                                'body': struct.pack('!IH', fid, i)
                                + chain[i + 1] + frag,
                                'signed': False, 'label': 'file-frag'})
        self.q_bulk.append({'itype': GI_FEND, 'mid': mid, 'fid': fid,
                            'body': struct.pack('!I', fid) + sha,
                            'signed': True, 'label': 'file-end'})
        self.tx_files[fid] = {'mid': mid, 'total': len(frags) + 2,
                              'echoed': 0, 'end_ctr': None, 'name': name,
                              'failed': False}
        self.stats['files_tx'] += 1
        out = self.activate(now)
        out.append(('evt', {'e': 'g_file_tx', 'mid': mid, 'fid': fid,
                            'state': 'queued', 'done': 0,
                            'total': len(frags) + 2}))
        return out

    def send_typing(self, now):
        if now - self.last_typing_tx < TYPING_GAP:
            return []
        self.last_typing_tx = now
        self._unreliable(GI_TYPING, b'', signed=True)
        return []

    def _unreliable(self, itype, body, signed):
        ctr = self.unrel_next
        self.unrel_next += 1
        flags = GF_UNREL | (GF_SIGNED if signed else 0)
        raw = self._frame(self._seal(itype, body, flags, ctr), ctr)
        self.q_unrel.append(raw)
        while len(self.q_unrel) > 8:
            self.q_unrel.popleft()

    def queued(self):
        return (len(self.q_hi) + len(self.q_bulk) + len(self.due)
                + len(self.q_unrel) + len(self.q_repair))

    def backlog(self, now, cost):
        """(high, bulk) on-air bytes the MAC should ask a grant for."""
        if not self.can_send():
            return 0, 0
        hi = bulk = 0
        for ctr in self.due:
            e = self.inflight.get(ctr)
            if e is not None:
                hi += cost(len(e['raw']))
        for raw in self.q_unrel:
            hi += cost(len(raw))
        for ctr in self.q_repair:
            h = self.history.get(ctr)
            if h is not None:
                hi += cost(len(h[0]))
        if not self.keys_ready(now):
            return hi, 0
        # Up to a whole window, not just the room left in it: the grant comes
        # two or three cycles after the report, by when echoes have reopened
        # the window (the same reasoning as LinkState.backlog).
        space = ECHO_WINDOW
        for item in list(self.q_hi)[:space]:
            hi += cost(self.link_len(len(item['body']), item['signed']))
        space -= min(space, len(self.q_hi))
        for item in list(self.q_bulk)[:space]:
            bulk += cost(self.link_len(len(item['body']), item['signed']))
        return hi, bulk

    def pull(self, now, fits, bulk, max_frames=None):
        """Frames for the MAC. bulk=False: resends, repairs, unreliable and
        high-priority items; bulk=True: file items."""
        out = []
        if not self.can_send():
            return out

        def room():
            return max_frames is None or len(out) < max_frames

        if not bulk:
            for ctr in list(self.due):
                if not room():
                    return out
                e = self.inflight.get(ctr)
                self.due.pop(ctr, None)
                if e is None:
                    continue
                if not fits(len(e['raw'])):
                    self.due[ctr] = True
                    self.due.move_to_end(ctr, last=False)
                    return out
                e['tries'] += 1
                e['sent'] = now
                e['deadline'] = now + self.rto
                self.stats['resent'] += 1
                out.append(e['raw'])
            while self.q_repair and room():
                ctr = self.q_repair[0]
                h = self.history.get(ctr)
                if h is None:
                    self.q_repair.popleft()
                    continue
                if not fits(len(h[0])):
                    return out
                self.q_repair.popleft()
                self.stats['repairs_sent'] += 1
                out.append(h[0])
            while self.q_unrel and room():
                raw = self.q_unrel[0]
                if not fits(len(raw)):
                    return out
                out.append(self.q_unrel.popleft())
        if not self.keys_ready(now):
            return out
        q = self.q_bulk if bulk else self.q_hi
        while q and room() and len(self.inflight) < ECHO_WINDOW:
            item = q[0]
            ln = self.link_len(len(item['body']), item['signed'])
            if not fits(ln):
                return out
            q.popleft()
            ctr = self.rel_next
            self.rel_next += 1
            flags = GF_SIGNED if item['signed'] else 0
            payload = self._seal(item['itype'], item['body'], flags, ctr)
            raw = self._frame(payload, ctr)
            e = {'raw': raw, 'payload': payload, 'mid': item['mid'],
                 'label': item['label'],
                 'fid': item.get('fid'), 'tries': 1, 'sent': now,
                 'deadline': now + self.rto, 'itype': item['itype']}
            self.inflight[ctr] = e
            self.history[ctr] = (raw, now)
            self._trim_history(now)
            self.last_rel_pull = now
            self.stats['tx'] += 1
            self.stats['tx_bytes'] += len(raw)
            out.append(raw)
            if item['itype'] == GI_FEND and item.get('fid') in self.tx_files:
                self.tx_files[item['fid']]['end_ctr'] = ctr
            if item['mid'] is not None and item['itype'] == GI_APP:
                self._pending_evt = getattr(self, '_pending_evt', [])
                self._pending_evt.append({'e': 'g_tx', 'mid': item['mid'],
                                          'state': 'sending', 'ctr': ctr})
        return out

    def take_events(self):
        out = [('evt', e) for e in getattr(self, '_pending_evt', [])]
        self._pending_evt = []
        return out

    def _trim_history(self, now):
        h = self.history
        while h and (len(h) > HISTORY_FRAMES
                     or now - next(iter(h.values()))[1] > HISTORY_AGE):
            h.popitem(last=False)

    def _on_echo(self, out, ctr, payload, now):
        e = self.inflight.get(ctr)
        if e is None or e['payload'] != payload:
            return                   # not our frame: a forged echo stops nothing
        self.inflight.pop(ctr, None)
        self.due.pop(ctr, None)
        self.stats['echoed'] += 1
        if e['tries'] == 1:
            sample = now - e['sent']
            if self.srtt is None:
                self.srtt, self.rttvar = sample, sample / 2.0
            else:
                self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - sample)
                self.srtt = 0.875 * self.srtt + 0.125 * sample
            self.rto = min(ECHO_RTO_MAX, max(ECHO_RTO_MIN,
                                             self.srtt + 4.0 * self.rttvar))
        if e['itype'] == GI_APP and e['mid'] is not None:
            out.append(('evt', {'e': 'g_tx', 'mid': e['mid'], 'state': 'sent',
                                'ctr': ctr}))
        fid = e.get('fid')
        tf = self.tx_files.get(fid) if fid is not None else None
        if tf is not None:
            tf['echoed'] += 1
            state = 'sent' if e['itype'] == GI_FEND else 'sending'
            out.append(('evt', {'e': 'g_file_tx', 'mid': tf['mid'],
                                'fid': fid, 'state': state,
                                'done': tf['echoed'], 'total': tf['total'],
                                'end_ctr': tf['end_ctr']}))

    # ----------------------------------------------------------- receive
    def on_frame(self, frm, now):
        """A FT_GROUP or FT_GCTL frame from the MAC."""
        out = []
        if frm['type'] == FT_GCTL:
            sub, entries = unpack_gctl(frm['payload'])
            if sub == GC_GONE:
                self.stats['gone_rx'] += 1
                for origin, kid, first, n in entries:
                    st = self.streams.get((origin, kid))
                    if st is None:
                        continue
                    for c in range(first, first + n):
                        m = st.missing.get(c)
                        if m is not None and m['gone'] is None:
                            m['gone'] = now
                            m['next'] = now + GONE_WAIT
            return out
        pl = frm['payload']
        h = parse_head(pl)
        if h is None:
            return out
        origin, flags, kid, ctr = h
        if origin != frm['src']:
            self.stats['rx_auth_fail'] += 1
            return out
        if origin == self.my_addr:
            if kid == self.kid and not flags & GF_UNREL:
                self._on_echo(out, ctr, pl, now)
            return out
        if bool(flags & GF_PLAIN) == self.secure:
            self.stats['rx_plain_refused'] += 1
            return out
        p = self._peer(origin)
        if kid in p['retired']:
            self.stats['rx_dup'] += 1        # the origin's previous process
            return out
        info = p['keys'].get(kid)
        if info is None:
            q = self.pending.setdefault(origin, deque())
            q.append((now, frm))
            while len(q) > PENDING_MAX:
                q.popleft()
            self.stats['rx_pending'] += 1
            # Ask only nodes that are on the air: a spoofed origin outside the
            # network must not leave key requests queued for nobody.
            if origin in self.online and now - p['keyreq_at'] >= KEYREQ_GAP:
                p['keyreq_at'] = now
                self.stats['keyreq_tx'] += 1
                out.append(('pair', origin, 'gkeyreq',
                            struct.pack('!H', kid), None))
            out += self.activate(now)
            return out
        self._accept(out, frm, h, info, now)
        return out

    def _accept(self, out, frm, h, info, now):
        origin, flags, kid, ctr = h
        pl = frm['payload']
        st = self.streams.get((origin, kid))
        if st is None:
            st = self.streams[(origin, kid)] = _Stream(origin, kid,
                                                       info['start'], now)
        if not flags & GF_UNREL:
            held = st.held.get(ctr)
            # Duplicates go before any cryptography.
            if (ctr < st.next or ctr >= CTR_LIMIT or (held is not None and (
                    any(v for _, _, v in held)
                    or len(held) >= MAX_CANDIDATES))):
                self.stats['rx_dup'] += 1
                return
        else:
            if st.win is None:
                st.win = _Win()
            if not st.win.fresh(ctr):
                self.stats['rx_dup'] += 1
                return
        inner = self._open(pl, flags, ctr, info)
        if inner is None:
            return
        itype, body = inner[0], inner[1:]
        unrel = bool(flags & GF_UNREL)
        if itype not in (UNRELIABLE_TYPES if unrel else RELIABLE_TYPES):
            self.stats['rx_auth_fail'] += 1
            return
        signed = bool(flags & GF_SIGNED)
        if self.secure and itype != GI_FDATA and not signed:
            self.stats['rx_unsigned'] += 1
            return
        st.last = now
        self.stats['rx'] += 1
        if unrel:
            st.win.mark(ctr)
            if itype == GI_TYPING:
                out.append(('evt', {'e': 'g_typing', 'origin': origin}))
            elif itype == GI_MARK:
                self._on_mark(out, origin, body, now)
            return
        # An FDATA is checked against its file's hash chain when it is due
        # (in order); everything else is verified already.
        verified = signed or not self.secure
        if ctr - st.next >= MAX_AHEAD:
            if not verified:
                self.stats['rx_dup'] += 1
                return
            self._jump(out, st, ctr - JUMP_BACKFILL, now)
        st.held.setdefault(ctr, []).append((itype, body, verified))
        for c in range(max(st.next, st.hw), ctr):
            if c not in st.held:
                st.missing.setdefault(c, self._miss(now))
        st.hw = max(st.hw, ctr + 1)
        st.missing.pop(ctr, None)
        self._drain(out, st, now)

    def _jump(self, out, st, to, now):
        """This node fell more than MAX_AHEAD behind the origin: skip ahead,
        keeping the last JUMP_BACKFILL frames to repair."""
        if to <= st.next:
            return
        skipped = to - st.next
        st.held = {c: v for c, v in st.held.items() if c >= to}
        st.missing = {c: m for c, m in st.missing.items() if c >= to}
        st.lost = set(c for c in st.lost if c >= to)
        st.next = to
        st.hw = max(st.hw, to)
        st.read = max(st.read, to)
        self.stats['lost'] += skipped
        for key in [k for k in self.rx_files if k[0] == st.origin]:
            rf = self.rx_files.pop(key)
            out.append(('evt', {'e': 'g_file_done', 'origin': st.origin,
                                'fid': key[1], 'ok': False, 'path': None,
                                'name': rf['name'], 'size': rf['size'],
                                'reason': 'this node fell too far behind'}))
        out.append(('evt', {'e': 'g_lost', 'origin': st.origin,
                            'ctr': to, 'count': skipped}))
        self.marks_dirty = True

    @staticmethod
    def _miss(now):
        return {'since': now, 'nacks': 0, 'next': now + NACK_HOLD,
                'gone': None, 'esc': 0}

    def _open(self, pl, flags, ctr, info):
        head = pl[:GHEAD_LEN]
        if not self.secure:
            return pl[GHEAD_LEN:]
        body = pl[GHEAD_LEN:]
        if flags & GF_SIGNED:
            if len(body) < C.TAG_LEN + C.SIG_LEN + 1:
                self.stats['rx_auth_fail'] += 1
                return None
            sig = body[-C.SIG_LEN:]
            body = body[:-C.SIG_LEN]
            if not C.ed25519_verify(info['spub'], self._aad(head + body), sig):
                self.stats['rx_auth_fail'] += 1
                return None
        try:
            return C.aead_decrypt(info['key'], _nonce(flags, ctr), body,
                                  self._aad(head))
        except C.AuthError:
            self.stats['rx_auth_fail'] += 1
            return None

    def _drain(self, out, st, now):
        moved = False
        while True:
            c = st.next
            if c in st.lost:
                st.lost.discard(c)
                st.missing.pop(c, None)
                st.held.pop(c, None)
                st.next += 1
                moved = True
                continue
            cands = st.held.get(c)
            if not cands:
                break
            pick = next(((it, b) for it, b, v in cands if v), None)
            if pick is None:
                pick = self._chain_pick(st.origin, cands)
            if pick is None:
                # Every copy failed its file's hash chain: junk from a member,
                # or a fragment whose file header was lost. Ask again; the
                # repairs bring every copy the hub and the origin have.
                del st.held[c]
                self.stats['rx_auth_fail'] += len(cands)
                m = st.missing.setdefault(c, self._miss(now))
                m['next'] = min(m['next'], now + NACK_HOLD)
                break
            del st.held[c]
            st.missing.pop(c, None)
            st.next += 1
            moved = True
            self._deliver(out, st, c, pick[0], pick[1], now)
        if moved:
            self.marks_dirty = True

    def _chain_pick(self, origin, cands):
        """The FDATA copy that continues its file's hash chain, or None."""
        for itype, body, _ in cands:
            if itype != GI_FDATA or len(body) < 6 + CHAIN_LEN:
                continue
            fid, idx = struct.unpack('!IH', body[:6])
            rf = self.rx_files.get((origin, fid))
            if rf is None or idx != rf['next_idx']:
                continue
            nxt, data = body[6:6 + CHAIN_LEN], body[6 + CHAIN_LEN:]
            if _chain_hash(fid, idx, data, nxt) == rf['expect']:
                return itype, body
        return None

    def _deliver(self, out, st, ctr, itype, body, now):
        origin = st.origin
        if itype == GI_APP:
            out.append(('evt', {'e': 'g_app', 'origin': origin, 'env': body,
                                'ctr': ctr, 'kid': st.kid}))
        elif itype == GI_FSTART:
            self._file_start(out, origin, body, now)
        elif itype == GI_FDATA:
            self._file_data(out, origin, body, now)
        elif itype == GI_FEND:
            self._file_end(out, origin, body, now)

    # ------------------------------------------------------------- files
    def _file_start(self, out, origin, body, now):
        if len(body) < FSTART_FIXED:
            return
        fid, size, total = struct.unpack('!IIH', body[:10])
        sha = body[10:42]
        h0 = body[42:42 + CHAIN_LEN]
        mlen = struct.unpack('!H', body[58:60])[0]
        meta = body[60:60 + mlen]
        try:
            info = json.loads(meta.decode('utf-8', 'replace'),
                              parse_constant=_no_constant) if meta else {}
        except ValueError:
            info = {}
        if not isinstance(info, dict):
            info = {}
        name = L.clean_name(str(info.get('name') or 'file'))
        self.rx_files[(origin, fid)] = {'size': size, 'total': total,
                                        'sha': sha, 'name': name,
                                        'meta': info, 'frags': {},
                                        'expect': h0, 'next_idx': 0,
                                        'started': now, 'last': now,
                                        'last_evt': 0.0}
        out.append(('evt', {'e': 'g_file_start', 'origin': origin, 'fid': fid,
                            'name': name, 'size': size, 'total': total,
                            'meta': info}))

    def _file_data(self, out, origin, body, now):
        if len(body) < 6 + CHAIN_LEN:
            return
        fid, idx = struct.unpack('!IH', body[:6])
        rf = self.rx_files.get((origin, fid))
        if rf is None or idx >= rf['total']:
            return
        rf['frags'][idx] = body[6 + CHAIN_LEN:]
        rf['expect'] = body[6:6 + CHAIN_LEN]
        rf['next_idx'] = idx + 1
        rf['last'] = now
        n = len(rf['frags'])
        if n == rf['total'] or now - rf['last_evt'] > 0.25:
            rf['last_evt'] = now
            out.append(('evt', {'e': 'g_file_progress', 'origin': origin,
                                'fid': fid, 'got': n, 'total': rf['total']}))

    def _file_end(self, out, origin, body, now):
        if len(body) < 36:
            return
        fid = struct.unpack('!I', body[:4])[0]
        sha = body[4:36]
        rf = self.rx_files.pop((origin, fid), None)
        if rf is None:
            return
        missing = rf['total'] - len(rf['frags'])
        if missing:
            out.append(('evt', {'e': 'g_file_done', 'origin': origin,
                                'fid': fid, 'ok': False, 'path': None,
                                'reason': '%d of %d fragments could not be '
                                          'recovered' % (missing, rf['total']),
                                'name': rf['name'], 'size': rf['size']}))
            return
        data = b''.join(rf['frags'][i] for i in range(rf['total']))
        ok = hashlib.sha256(data).digest() == sha == rf['sha']
        path = None
        if ok:                       # nothing that fails the check is written
            try:
                path = L.unique_path(self.rx_dir, 'rx_' + rf['name'])
                with open(path, 'wb') as fh:
                    fh.write(data)
            except (OSError, ValueError) as exc:
                out.append(('log', 'could not write %s: %s' % (path, exc)))
                path = None
        self.stats['files_rx'] += 1
        out.append(('evt', {'e': 'g_file_done', 'origin': origin, 'fid': fid,
                            'ok': ok and path is not None, 'path': path,
                            'name': rf['name'], 'size': len(data),
                            'sha': sha.hex()[:16],
                            'reason': None if ok else
                            'SHA-256 mismatch - the file was damaged'}))

    # ---------------------------------------------------------- pairwise
    def on_pair(self, src, kind, body, now):
        """A group-control message that arrived over the pairwise link."""
        out = []
        p = self._peer(src)
        if kind == 'gkey':
            if len(body) < 70:
                return out
            kid, start = struct.unpack('!HI', body[:6])
            if not kid or start >= CTR_LIMIT:
                self.stats['rx_auth_fail'] += 1
                return out
            key, spub = body[6:38], body[38:70]
            old = p['kid']
            if kid in p['retired']:
                return out               # a stale key message
            if old is not None and old != kid:
                # A new process at the origin: its old key and stream are
                # finished, and frames of that kid are dropped from now on
                # (they could only be replays).
                p['keys'].pop(old, None)
                p['retired'].append(old)
                self._retire(out, src, old, now)
            p['keys'] = {kid: {'key': key, 'spub': spub, 'start': start,
                               't': now}}
            p['kid'] = kid
            self.stats['keys_rx'] += 1
            info = p['keys'][kid]
            # Frames that came before the key: deliver from the oldest one
            # that authenticates, never from an unauthenticated header.
            q = self.pending.pop(src, deque())
            st = self.streams.get((src, kid))
            if st is None:
                begin = start
                for t, f in q:
                    h = parse_head(f['payload'])
                    if (h and h[2] == kid and not h[1] & GF_UNREL
                            and start - 512 <= h[3] < start
                            and self._open(f['payload'], h[1], h[3], info)
                            is not None):
                        begin = min(begin, h[3])
                st = self.streams[(src, kid)] = _Stream(src, kid, begin, now)
            for t, f in q:
                h = parse_head(f['payload'])
                if h and h[2] == kid and now - t < PENDING_TTL:
                    self._accept(out, f, h, info, now)
            out.append(('evt', {'e': 'g_keys'}))
            out += self.activate(now)
        elif kind == 'gkeyreq':
            p['state'] = None
            p['next_try'] = 0.0
            out += self._send_key(src, now)
            out += self.activate(now)
        elif kind == 'grepair':
            if len(body) < 3:
                return out
            kid, n = struct.unpack('!HB', body[:3])
            if kid != self.kid:
                return out
            queued = set(self.q_repair)
            count = 0
            for i in range(n):
                off = 3 + 5 * i
                if off + 5 > len(body):
                    break
                first, cnt = struct.unpack('!IB', body[off:off + 5])
                for c in range(first, first + cnt):
                    if count >= REPAIR_BATCH:
                        break
                    if c in self.history and c not in queued \
                            and c not in self.inflight:
                        self.q_repair.append(c)
                        queued.add(c)
                        count += 1
        return out

    def on_key_state(self, mid, state, now):
        """Link-layer fate of one of our AT_GKEY messages."""
        dst = self.key_mids.get(mid)
        if dst is None:
            return False
        if state in ('acked', 'failed'):
            self.key_mids.pop(mid, None)
        p = self._peer(dst)
        if state == 'acked':
            p['state'] = 'acked'
        elif state == 'failed':
            p['state'] = None
            p['next_try'] = now + KEY_RETRY
        return True

    def _retire(self, out, origin, kid, now):
        """The origin restarted with a new key: its old stream is over."""
        st = self.streams.pop((origin, kid), None)
        if st is None:
            return
        for (o, fid) in [k for k in self.rx_files if k[0] == origin]:
            rf = self.rx_files.pop((o, fid))
            out.append(('evt', {'e': 'g_file_done', 'origin': origin,
                                'fid': fid, 'ok': False, 'path': None,
                                'name': rf['name'], 'size': rf['size'],
                                'reason': 'the sender restarted'}))

    # ------------------------------------------------------------- marks
    def _on_mark(self, out, origin, body, now):
        self.stats['marks_rx'] += 1
        if len(body) < 7:
            return
        kid, nxt = struct.unpack('!HI', body[:6])
        st = self.streams.get((origin, kid))
        if st is not None and nxt > st.hw and nxt < CTR_LIMIT:
            if nxt - st.next >= MAX_AHEAD:
                self._jump(out, st, nxt - JUMP_BACKFILL, now)
            for c in range(max(st.next, st.hw), nxt):
                if c not in st.held:
                    st.missing.setdefault(c, self._miss(now))
            st.hw = nxt
        n = body[6]
        for i in range(n):
            off = 7 + 11 * i
            if off + 11 > len(body):
                break
            o, k, thru, read = struct.unpack('!BHII', body[off:off + 11])
            if o == self.my_addr and k == self.kid:
                old = self.receipts.get(origin)
                if old != (thru, read):
                    self.receipts[origin] = (thru, read)
                    out.append(('evt', {'e': 'g_receipts', 'origin': origin,
                                        'thru': thru, 'read': read}))

    def mark_read(self):
        """The operator looked at the group: everything delivered is seen."""
        for st in self.streams.values():
            if st.read != st.next:
                st.read = st.next
                self.marks_dirty = True

    def _send_mark(self, now):
        entries = sorted(self.streams.values(), key=lambda s: -s.last)
        entries = entries[:MARK_MAX_ENTRIES]
        body = struct.pack('!HIB', self.kid, self.rel_next, len(entries))
        body += b''.join(struct.pack('!BHII', s.origin, s.kid,
                                     min(s.next, 0xFFFFFFFF),
                                     min(s.read, 0xFFFFFFFF))
                         for s in entries)
        self._unreliable(GI_MARK, body, signed=True)
        self.last_mark = now
        self.announced = self.rel_next
        self.marks_dirty = False
        self.stats['marks_tx'] += 1

    # -------------------------------------------------------------- tick
    def on_tick(self, now):
        out = []
        online = self.can_send()
        timed_out = False
        for ctr, e in list(self.inflight.items()):
            if ctr in self.due or now < e['deadline']:
                continue
            if not online:
                e['deadline'] = now + self.rto
                continue
            if e['tries'] >= MAX_TRIES:
                self.inflight.pop(ctr)
                self.stats['failed'] += 1
                if e['itype'] == GI_APP and e['mid'] is not None:
                    out.append(('evt', {'e': 'g_tx', 'mid': e['mid'],
                                        'state': 'failed', 'ctr': ctr}))
                tf = self.tx_files.get(e.get('fid'))
                if tf is not None and not tf['failed']:
                    tf['failed'] = True
                    out.append(('evt', {'e': 'g_file_tx', 'mid': tf['mid'],
                                        'fid': e.get('fid'),
                                        'state': 'failed', 'done': tf['echoed'],
                                        'total': tf['total']}))
                continue
            self.due[ctr] = True
            timed_out = True
        if timed_out and now - self.last_backoff > self.rto:
            self.last_backoff = now
            self.rto = min(ECHO_RTO_MAX, self.rto * 1.5)
        if self.active(now):
            out += self._push_keys(now)
        for p in self.peers.values():
            if p['state'] == 'sent' and now >= p['next_try'] + 30.0:
                p['state'] = None         # the link never resolved it
        for origin in list(self.pending):
            q = self.pending[origin]
            while q and now - q[0][0] > PENDING_TTL:
                q.popleft()
            if not q:
                del self.pending[origin]
        out += self._repair_tick(now)
        for key in [k for k, rf in self.rx_files.items()
                    if now - rf['last'] > FILE_IDLE]:
            rf = self.rx_files.pop(key)
            out.append(('evt', {'e': 'g_file_done', 'origin': key[0],
                                'fid': key[1], 'ok': False, 'path': None,
                                'name': rf['name'], 'size': rf['size'],
                                'reason': 'no progress for %.0f s'
                                          % FILE_IDLE}))
        for key, st in list(self.streams.items()):
            p = self.peers.get(st.origin)
            if (p is not None and p['kid'] != st.kid
                    and now - st.last > OLD_STREAM_TTL):
                self._retire(out, st.origin, st.kid, now)
        if self.active(now) and online:
            # A MARK when something changed: our stream moved on (announce
            # the tail of a burst), or what we received / read did. Once
            # more MARK_PERIOD later in case that one was lost; then quiet,
            # so an idle network spends no contention slots on receipts.
            tail = (self.rel_next > self.announced
                    and now - self.last_rel_pull >= MARK_TAIL)
            due = ((self.marks_dirty or tail)
                   and now - self.last_mark >= MARK_MIN_GAP)
            again = (self.mark_repeat and now - self.last_mark >= MARK_PERIOD)
            if due or again:
                self.mark_repeat = due
                self._send_mark(now)
        out += self.take_events()
        return out

    def _repair_tick(self, now):
        out = []
        # The repair timers are 0.4 s and up; the node ticks every 10 ms.
        if now - self._last_repair < 0.1:
            return out
        self._last_repair = now
        nacks = []
        esc = {}
        for st in self.streams.values():
            if not st.missing:
                continue
            for c in sorted(st.missing):
                m = st.missing[c]
                if now < m['next']:
                    continue
                if m['esc'] >= ESC_MAX:
                    st.lost.add(c)
                    del st.missing[c]
                    self.stats['lost'] += 1
                    out.append(('evt', {'e': 'g_lost', 'origin': st.origin,
                                        'ctr': c, 'count': 1}))
                    continue
                # GONE usually means the hub never heard the frame either
                # (lost on the uplink): the origin's echo timer resends it
                # within about a second, so keep asking the hub; only after
                # NACK_MAX tries ask the origin itself.
                go_origin = (self.is_hub or m['nacks'] >= NACK_MAX
                             or self.hub is None)
                m['gone'] = None
                if go_origin:
                    esc.setdefault((st.origin, st.kid), []).append(c)
                    m['esc'] += 1
                    m['next'] = now + ESC_EVERY
                else:
                    nacks.append((st.origin, st.kid, c))
                    m['nacks'] += 1
                    m['next'] = now + NACK_EVERY
            if st.lost:
                self._drain(out, st, now)
        if nacks and self.hub is not None and self.can_send():
            entries = []
            by = {}
            for o, k, c in nacks:
                by.setdefault((o, k), []).append(c)
            for (o, k), cs in sorted(by.items()):
                for first, n in ranges(cs):
                    entries.append((o, k, first, n))
            for i in range(0, len(entries), MAX_GENTRIES):
                raw = L.build(FT_GCTL, self.hub, self.my_addr, 0, 0,
                              pack_gctl(GC_NACK, entries[i:i + MAX_GENTRIES]),
                              0, i & 0xFF)
                self.stats['nack_tx'] += 1
                out.append(('ctl', raw, self.hub))
        for (o, k), cs in esc.items():
            rr = ranges(cs)[:40]
            body = struct.pack('!HB', k, len(rr)) + b''.join(
                struct.pack('!IB', first, n) for first, n in rr)
            self.stats['esc_tx'] += 1
            out.append(('pair', o, 'grepair', body, None))
        return out

    # --------------------------------------------------------- telemetry
    def snapshot(self, now):
        have = sum(1 for a in self.online
                   if self.peers.get(a, {}).get('state') == 'acked')
        got = sum(1 for a in self.online
                  if self.peers.get(a, {}).get('kid') is not None)
        return {'kid': self.kid, 'secure': self.secure,
                'online': len(self.online), 'our_key_at': have,
                'keys_from': got, 'inflight': len(self.inflight),
                'queued': self.queued(),
                'srtt': round(self.srtt, 3) if self.srtt else None,
                'rto': round(self.rto, 2), 'streams': len(self.streams),
                'missing': sum(len(s.missing) for s in self.streams.values()),
                'active': self.active(now),
                'sign_fp': (C.sha256(b'bpsk-gsig' + self.spub).hex()[:16]
                            if self.secure else None),
                'stats': dict(self.stats)}
