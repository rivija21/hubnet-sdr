"""r7 medium access control: hub-scheduled uplink TDMA over an FDD pair.

No GNU Radio import. The MAC works on SAMPLE INDICES: the node block processes
RX sample i and produces TX sample i in the same call, so TX and RX indices
share one counter (SPEC_r7 section 4). Everything it schedules is a sync index
on that counter.

Roles (section 9)
-----------------
  listen   start-up: member tuning, waiting for a hub's MAP
  member   follows one hub: ranging, grants, contention
  election the hub went silent; waiting out a rank-based backoff
  hub      transmits the continuous downlink, schedules the uplink, relays

Interfaces
----------
The MAC talks to the application object (bpsk_app.ChatApp) through:
    app.mac_pull(budget, now, max_frames=None) -> [link frames]
        frames whose on-air cost (frame_cost) fits in budget bytes
    app.mac_backlog(now) -> (high, bulk)   on-air bytes waiting
    app.mac_rx(frm, now)                   a parsed link frame for this node
    app.mac_event(dict) / app.mac_log(str)

and is driven by bpsk_node.Node (radio or simulator):
    on_rx_frame(sync, raw, now, meta)   a PHY frame decoded at sync index
    tick(i_now, now)                    timers
    tx_items(i_to, now) -> [item]       what to transmit, committed up to i_to

A TX item is {'start': index, 'data': bytes, 'syncs': [sample offsets],
'frames': [link frames], 'kind': 'stream' | 'fill' | 'burst'}. The hub's
items are contiguous and byte-aligned (one endless carrier); a member's are
separate bursts with silence between them.
"""

import json
import os
import random
import struct

import bpsk_group as GR
import bpsk_link as L
import bpsk_phy as P

MAP_VERSION = 1
UPHDR_VERSION = 1

# Grant kinds (MAP)
G_DATA, G_CONT, G_RANGE, G_MAINT, G_ACK = 0, 1, 2, 3, 4
KIND_NAME = {G_DATA: 'data', G_CONT: 'contention', G_RANGE: 'ranging',
             G_MAINT: 'maintenance', G_ACK: 'ack'}
# Feedback flags (MAP)
FB_HEARD, FB_ADMITTED, FB_CONT, FB_TIMING = 0x1, 0x2, 0x4, 0x8
# UPHDR flags
UF_RANGING, UF_CONT, UF_LEAVING, UF_LATE = 0x1, 0x2, 0x4, 0x8
SLOT_GRANT, SLOT_RANGING = 0, 0xFF

PAD = 2                      # filler bytes between frames inside a burst
POST = 2                     # postamble bytes
UPHDR_LEN = 16
UPHDR_PHY = P.PHY_OVERHEAD + L.LINK_OVERHEAD + UPHDR_LEN      # 43
FILL_STEP = 16               # bytes of downlink filler per timeline step
TAIL = P.NTAPS - 1           # pulse tails past the last symbol

_UPHDR = struct.Struct('!BBHBBHIBHB')
_MAPHEAD = struct.Struct('!BBHH')

ROLE_HUB, ROLE_MEMBER, ROLE_LISTEN, ROLE_ELECTION = (
    'hub', 'member', 'listen', 'election')


def frame_cost(link_len):
    """On-air bytes one link frame costs inside a burst or the downlink."""
    return P.PHY_OVERHEAD + link_len + PAD


def _u24(n):
    return int(n & 0xFFFFFF).to_bytes(3, 'big')


def _s24(n):
    n = max(-0x800000, min(0x7FFFFF, int(n)))
    return (n & 0xFFFFFF).to_bytes(3, 'big')


def _read_u24(b):
    return int.from_bytes(b, 'big')


def _read_s24(b):
    n = int.from_bytes(b, 'big')
    return n - 0x1000000 if n & 0x800000 else n


def cyc_diff(a, b):
    """a - b for 16-bit cycle numbers, in -32768..32767."""
    d = (a - b) % 65536
    return d - 65536 if d >= 32768 else d


# ---------------------------------------------------------------- formats
MAX_MAP_GRANTS = 48
MAX_MAP_FEEDBACK = 48


def pack_map(m):
    """m: dict with the fields of SPEC_r7 section 5.2."""
    out = bytearray(_MAPHEAD.pack(MAP_VERSION, m.get('flags', 0) & 0xFF,
                                  m['term'] & 0xFFFF, m['n'] & 0xFFFF))
    out += int(m['base']).to_bytes(6, 'big')
    out += struct.pack('!H', m['sync_off'])
    out += _u24(m['C'])
    out += struct.pack('!BHB', m['L'], m['G'], m['P'])
    out += _u24(m.get('irw_off', 0)) + _u24(m.get('irw_len', 0))
    out += struct.pack('!HB', m.get('irw_next', 0) & 0xFFFF,
                       m.get('irw_step', 0))
    members = list(m['members'])[:254]
    out += bytes([len(members)]) + bytes(members)
    grants = list(m['grants'])[:MAX_MAP_GRANTS]
    out += bytes([len(grants)])
    for addr, kind, off, ln in grants:
        out += bytes([addr & 0xFF, kind & 0xFF]) + _u24(off) + _u24(ln)
    fb = list(m['feedback'])[:MAX_MAP_FEEDBACK]
    out += bytes([len(fb)])
    for addr, flags, rseq, err in fb:
        out += bytes([addr & 0xFF, flags & 0xFF, rseq & 0xFF]) + _s24(err)
    return bytes(out)


def unpack_map(pl):
    """Inverse of pack_map; None if malformed."""
    try:
        ver, flags, term, n = _MAPHEAD.unpack_from(pl, 0)
        if ver != MAP_VERSION:
            return None
        i = _MAPHEAD.size
        base = int.from_bytes(pl[i:i + 6], 'big')
        i += 6
        sync_off = struct.unpack_from('!H', pl, i)[0]
        i += 2
        C = _read_u24(pl[i:i + 3])
        i += 3
        Lead, G, Pre = struct.unpack_from('!BHB', pl, i)
        i += 4
        irw_off = _read_u24(pl[i:i + 3])
        irw_len = _read_u24(pl[i + 3:i + 6])
        irw_next, irw_step = struct.unpack_from('!HB', pl, i + 6)
        i += 9
        nm = pl[i]
        i += 1
        members = list(pl[i:i + nm])
        i += nm
        ng = pl[i]
        i += 1
        grants = []
        for _ in range(ng):
            grants.append((pl[i], pl[i + 1], _read_u24(pl[i + 2:i + 5]),
                           _read_u24(pl[i + 5:i + 8])))
            i += 8
        nf = pl[i]
        i += 1
        fb = []
        for _ in range(nf):
            fb.append((pl[i], pl[i + 1], pl[i + 2], _read_s24(pl[i + 3:i + 6])))
            i += 6
        if i > len(pl) or C <= 0:
            return None
        return {'flags': flags, 'term': term, 'n': n, 'base': base,
                'sync_off': sync_off, 'C': C, 'L': Lead, 'G': G, 'P': Pre,
                'irw_off': irw_off, 'irw_len': irw_len, 'irw_next': irw_next,
                'irw_step': irw_step, 'members': members, 'grants': grants,
                'feedback': fb}
    except (IndexError, struct.error):
        return None


def pack_uphdr(flags, k, slot, rseq, hi, bulk, hub, term, sub=0):
    return _UPHDR.pack(UPHDR_VERSION, flags & 0xFF, k & 0xFFFF, slot & 0xFF,
                       rseq & 0xFF, min(int(hi), 0xFFFF),
                       min(int(bulk), 0xFFFFFFFF), hub & 0xFF, term & 0xFFFF,
                       sub & 0xFF)


def unpack_uphdr(pl):
    if len(pl) < _UPHDR.size:
        return None
    ver, flags, k, slot, rseq, hi, bulk, hub, term, sub = _UPHDR.unpack_from(pl)
    if ver != UPHDR_VERSION:
        return None
    return {'flags': flags, 'k': k, 'slot': slot, 'rseq': rseq, 'hi': hi,
            'bulk': bulk, 'hub': hub, 'term': term, 'sub': sub}


# ----------------------------------------------------------------- config
class MacConfig(object):
    """MAC parameters (SPEC_r7 section 13). The hub's values travel in every
    MAP, so a member never needs its own C, L, G or P to match."""

    def __init__(self, **kw):
        self.fs = 1e6
        self.cycle = 200000          # C, samples; multiple of 32
        self.lead = 2                # L, cycles between MAP and its uplink cycle
        self.max_lead = 6
        self.guard = 1024            # G, samples per slot
        self.preamble = 8            # P, uplink burst preamble bytes
        self.minislots = 2           # M contention minislots per cycle
        self.extra_minislots = 6     # at most this many more from spare space
        self.cont_bytes = 160        # payload room of a minislot (one frame)
        self.ack_bytes = 200         # payload room of an ACK grant (2 SACKs)
        self.maint_bytes = 0         # maintenance grant: UPHDR only
        self.irw_len = 81920         # ranging window, samples
        self.irw_boot = 25           # ranging window every cycle for this long
        self.irw_period = 15         # ... then every this many cycles
        self.maint_period = 25       # cycles between maintenance grants
        self.member_timeout = 80     # cycles unheard before a member is dropped
        self.hub_timeout = 5         # cycles without MAP before an election
        self.quantum = 8             # data frames per deficit-round-robin turn
        self.data_frame = frame_cost(L.LINK_OVERHEAD + 256 + 37)   # 322
        self.relay_limit = 2.0       # relay queue, in cycles of downlink airtime
        self.cw_min, self.cw_max = 2, 32
        self.lambda_guess = 2 * (32768 + 8192 + 16384)
        self.f_down = 905.2e6        # hub TX, member RX
        self.f_up = 910.2e6          # member TX, hub RX
        self.role = 'auto'           # auto | hub | member
        self.listen_base = 2.0       # seconds
        self.listen_step = 0.3
        self.fail_base = 0.5
        self.fail_step = 0.3
        # A hub cannot hear another hub: both transmit on f_down and receive
        # on f_up. Now and then it falls silent for listen_cycles, retunes its
        # receiver to f_down and listens for foreign MAPs (split brain with no
        # member to report it, e.g. two nodes started together).
        self.listen_first = (10, 30)     # cycles after taking over
        self.listen_every = (100, 200)   # cycles between listens
        self.listen_cycles = 2
        for key, val in kw.items():
            if not hasattr(self, key):
                raise TypeError('unknown MAC parameter %s' % key)
            setattr(self, key, val)
        self.cycle = int(self.cycle) // 32 * 32

    def slot_len(self, payload_bytes, guard=None, preamble=None):
        """Samples of a slot whose burst carries payload_bytes after UPHDR."""
        g = self.guard if guard is None else guard
        p = self.preamble if preamble is None else preamble
        nbytes = p + UPHDR_PHY + POST + payload_bytes
        return g + nbytes * P.SAMPLES_PER_BYTE + TAIL


def slot_payload(slot, G, Pre):
    """Inverse of MacConfig.slot_len: payload bytes a slot of `slot` holds."""
    nbytes = (slot - G - TAIL) // P.SAMPLES_PER_BYTE
    return max(0, nbytes - Pre - UPHDR_PHY - POST)


RANGE_SUBSLOTS = 8           # ranging aim points inside the window
RANGE_SPACING = 4096         # samples between aim points


def range_target(irw_start, irw_len, sub, G, Pre, cfg):
    """Slot start a member aims its ranging burst at (aim point `sub`).

    Spreading new members over 8 aim points around the middle of the window
    makes two of them colliding on their first attempt unlikely; the UPHDR
    says which point was used, so the hub still knows what was intended.
    """
    burst = cfg.slot_len(0, guard=G, preamble=Pre)
    centre = irw_start + (irw_len - burst) // 2
    return centre + (sub - (RANGE_SUBSLOTS - 1) / 2.0) * RANGE_SPACING


def k_sync(Pre):
    """Offset of a burst's first sync from its start, at the receiver.

    TX pulse delay plus the receiver's matched-filter delay; any constant
    mismatch is absorbed by ranging, but hub and members must agree on this.
    """
    return Pre * P.SAMPLES_PER_BYTE + 2 * P.DELAY


class _Member(object):
    """Hub-side record of one admitted member."""

    def __init__(self, addr, k):
        self.addr = addr
        self.last_heard = k
        self.hi = 0
        self.bulk = 0
        self.report_k = k
        self.granted = {}            # uplink cycle -> (payload bytes, kind)
        self.owed = None             # last cycle a downlink frame for it queued
        self.last_grant = k
        self.rseq = 0
        self.deficit = 0
        self.err = None
        self.snr = None
        self.level = None
        self.bursts = 0


class Mac(object):
    def __init__(self, my_addr, cfg=None, app=None, retune=None, roster=None,
                 state_path=None, rng=None):
        self.my_addr = int(my_addr) & 0xFF
        self.cfg = cfg or MacConfig()
        self.app = app
        self.retune_cb = retune
        self.roster = set(roster) if roster is not None else None
        self.state_path = state_path
        self.rng = rng or random.Random()
        self.role = ROLE_LISTEN
        self.term = 0
        self.max_term = 0
        self.i_now = 0
        self.tx_done_to = 0
        self.tx_busy_until = 0
        self.leaving = False
        self.stats = dict(map_tx=0, map_rx=0, map_missed=0, foreign_map=0,
                          bursts_tx=0, bursts_rx=0, late=0, cont_tx=0,
                          cont_ok=0, cont_fail=0, range_tx=0, range_fail=0,
                          admitted=0, members_dropped=0, relayed=0,
                          relay_drop=0, unknown_dst=0, unknown_src=0,
                          refused=0, discontinuity=0, step_down=0,
                          listens=0,
                          elections=0, lead_raised=0, rx_bad=0,
                          grants_rx=0, frames_up=0, frames_down=0,
                          bytes_up=0, bytes_down=0, notme=0,
                          g_relayed=0, g_drop=0, g_nack_rx=0, g_repaired=0,
                          g_gone=0)
        # r7.1: recent reliable group frames, kept in every role so that a
        # member that becomes hub can answer repair requests at once.
        self.gcache = GR.GroupCache()
        self._lam_store = self._load_state()
        self._reset_member()
        self._reset_hub()
        self.listen_deadline = None

    # -------------------------------------------------------------- utils
    def _log(self, text):
        if self.app is not None:
            self.app.mac_log(text)

    def _evt(self, **kw):
        if self.app is not None:
            self.app.mac_event(kw)

    def _samples(self, seconds):
        return int(seconds * self.cfg.fs)

    def _load_state(self):
        if not self.state_path:
            return {}
        try:
            with open(self.state_path) as fh:
                doc = json.load(fh)
            return {int(k): int(v) for k, v in (doc.get('lambda') or {}).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def _save_state(self):
        if not self.state_path:
            return
        try:
            tmp = self.state_path + '.tmp'
            with open(tmp, 'w') as fh:
                json.dump({'lambda': {str(k): v for k, v
                                      in self._lam_store.items()}}, fh)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _retune(self, hub):
        tx, rx = ((self.cfg.f_down, self.cfg.f_up) if hub
                  else (self.cfg.f_up, self.cfg.f_down))
        if self.retune_cb is not None:
            try:
                self.retune_cb(tx, rx)
            except Exception as exc:                    # noqa: BLE001
                self._log('retune to TX %.3f / RX %.3f MHz failed: %s'
                          % (tx / 1e6, rx / 1e6, exc))

    @staticmethod
    def _prec(term, addr):
        return (term, -addr)

    # -------------------------------------------------------- reachability
    def reachable(self, dst):
        """Can a frame to dst be delivered right now?"""
        if dst == L.BROADCAST:
            # r7.1 group frames: on the network at all.
            return self.role == ROLE_HUB or (self.role == ROLE_MEMBER
                                             and self.admitted
                                             and self.hub is not None)
        if dst == self.my_addr:
            return False
        if self.role == ROLE_HUB:
            return dst in self.members
        if self.role == ROLE_MEMBER and self.admitted and self.hub is not None:
            return dst == self.hub['addr'] or dst in self.hub['members']
        return False

    def online(self):
        """Every address currently on the network except this node."""
        if self.role == ROLE_HUB:
            return sorted(self.members)
        if self.hub is not None and self.role == ROLE_MEMBER:
            s = set(self.hub['members']) | {self.hub['addr']}
            s.discard(self.my_addr)
            return sorted(s)
        return []

    def hub_addr(self):
        if self.role == ROLE_HUB:
            return self.my_addr
        return self.hub['addr'] if self.hub is not None else None

    # ------------------------------------------------------------- start
    def start(self, i_now):
        """Begin in LISTEN with member tuning."""
        self.i_now = i_now
        self.tx_done_to = max(self.tx_done_to, i_now)
        self._retune(False)
        self.role = ROLE_LISTEN
        self.listen_deadline = i_now + self._listen_time()
        self._evt(e='mac_role', role=self.role, hub=None, term=0)

    def _listen_time(self):
        if self.cfg.role == 'hub':
            return self._samples(0.5)
        return self._samples(self.cfg.listen_base
                             + self.cfg.listen_step * (self.my_addr % 16))

    # ------------------------------------------------------------ timers
    def tick(self, i_now, now):
        self.i_now = i_now
        if self.listen_deadline is None:
            self.start(i_now)
        C = self.cfg.cycle
        if self.role == ROLE_LISTEN:
            if i_now >= self.listen_deadline:
                if self.cfg.role != 'member':
                    self._become_hub(i_now, reason='no hub heard')
                else:
                    self.listen_deadline = i_now + self._listen_time()
        elif self.role == ROLE_MEMBER:
            hub = self.hub
            C = hub['C'] if hub else C
            if hub is not None and i_now - hub['last_rx'] > self.cfg.hub_timeout * C:
                self._lost_hub(i_now)
        elif self.role == ROLE_ELECTION:
            if i_now >= self.election_deadline:
                self._become_hub(i_now, reason='hub lost')

    def _lost_hub(self, i_now):
        old = self.hub
        self.stats['elections'] += 1
        self._log('hub %d silent for %d cycles - election'
                  % (old['addr'], self.cfg.hub_timeout))
        self.role = ROLE_ELECTION
        self.admitted = False
        self.scheduled = []
        others = sorted(a for a in old['members']
                        if a not in (old['addr'],))
        rank = others.index(self.my_addr) if self.my_addr in others else len(others)
        if self.cfg.role == 'member':
            self.election_deadline = float('inf')
        else:
            wait = (self.cfg.fail_base + self.cfg.fail_step * rank
                    + self.rng.uniform(0, 0.1))
            if self.cfg.role == 'hub':
                wait = self.cfg.fail_base * 0.5
            self.election_deadline = i_now + self._samples(wait)
        self._evt(e='mac_role', role=self.role, hub=None, term=old['term'])

    # ----------------------------------------------------------- role change
    def _reset_member(self):
        self.hub = None
        self.admitted = False
        self.lam = self.cfg.lambda_guess
        self.rseq = 0
        self.scheduled = []
        self.backoff = None
        self.cw = self.cfg.cw_min
        self.cont_wait = None
        self.range_wait = None
        self.range_skip = 0
        self.reported = (0, 0)
        self.report_k = None
        self.late_flag = False
        self.not_listed = 0
        self.last_err = None
        self.election_deadline = None

    def _reset_hub(self):
        self.members = {}
        self.grant_log = {}
        self.fb_pending = {}
        self.relay_q = []
        self.relay_bytes = 0
        self.tx_cursor = 0
        self.n_next = 0
        self.hub_start = 0
        self.dl_toggle = False
        self.rr_start = 0
        self.lead = self.cfg.lead
        self.last_lead_raise = -1000
        self.hub_new_flag = True
        self.listen_at = None
        self.listen_end = None

    def _become_hub(self, i_now, reason=''):
        self._retune(True)
        self.role = ROLE_HUB
        self.term = self.max_term + 1
        self.max_term = self.term
        self._reset_hub()
        self._reset_member()
        C = self.cfg.cycle
        start = max(i_now, self.tx_done_to, self.tx_busy_until)
        self.tx_cursor = (start + 31) // 32 * 32
        self.n_next = (self.tx_cursor + C - 1) // C
        self.hub_start = self.n_next
        self.listen_at = self.n_next + self.rng.randint(*self.cfg.listen_first)
        self._log('this node is now the HUB (term %d%s); TX %.1f MHz, '
                  'RX %.1f MHz' % (self.term, ', ' + reason if reason else '',
                                   self.cfg.f_down / 1e6, self.cfg.f_up / 1e6))
        self._evt(e='mac_role', role=self.role, hub=self.my_addr,
                  term=self.term)
        self._evt(e='mac_members', members=[])

    def _become_member(self, i_now, reason=''):
        self._retune(False)
        self.role = ROLE_LISTEN
        self.tx_busy_until = max(self.tx_busy_until, self.tx_cursor)
        self._reset_hub()
        self._reset_member()
        self.listen_deadline = i_now + self._samples(
            self.cfg.hub_timeout * self.cfg.cycle / self.cfg.fs + 3.0)
        self._log('stepping down to member%s' % (': ' + reason if reason else ''))
        self._evt(e='mac_role', role=self.role, hub=None, term=self.max_term)
        self._evt(e='mac_members', members=[])

    def leave(self):
        """Ask to be dropped from the hub's list with the next burst."""
        self.leaving = True

    # ------------------------------------------------------------- receive
    def on_rx_frame(self, sync, raw, now, meta=None):
        try:
            frm = L.parse(raw)
        except L.BadFrame:
            self.stats['rx_bad'] += 1
            return
        ftype = frm['type']
        if self.role == ROLE_HUB:
            if ftype == L.FT_UPHDR:
                self._hub_uphdr(frm, sync, meta or {}, now)
            elif ftype == L.FT_MAP:
                self._hub_heard_map(frm)
            elif ftype == L.FT_GROUP:
                self._hub_group(frm, raw, now)
            elif ftype == L.FT_GCTL:
                self._hub_gctl(frm, now)
            else:
                self._hub_data(frm, raw, now)
            return
        if ftype == L.FT_MAP:
            self._on_map(frm, sync, now)
        elif ftype == L.FT_UPHDR:
            return
        elif ftype in (L.FT_GROUP, L.FT_GCTL):
            # Broadcast group traffic, our own echo included: the echo is
            # how the sender learns that the hub relayed its frame.
            if frm['dst'] != L.BROADCAST:
                self.stats['notme'] += 1
                return
            if ftype == L.FT_GROUP:
                self.gcache.put(raw, frm)
            self.stats['frames_down'] += 1
            self.stats['bytes_down'] += len(raw)
            if self.app is not None:
                self.app.mac_rx(frm, now)
        else:
            if frm['dst'] not in (self.my_addr, L.BROADCAST):
                self.stats['notme'] += 1
                return
            if frm['src'] == self.my_addr:
                return
            self.stats['frames_down'] += 1
            self.stats['bytes_down'] += len(raw)
            if self.app is not None:
                self.app.mac_rx(frm, now)

    # --------------------------------------------------------- hub: RX
    def _uplink_cycle(self):
        return self.i_now // self.cfg.cycle

    def _hub_uphdr(self, frm, sync, meta, now):
        u = unpack_uphdr(frm['payload'])
        if u is None:
            self.stats['rx_bad'] += 1
            return
        addr = frm['src']
        self.stats['bursts_rx'] += 1
        # Split brain: the sender follows another hub. Step down if that hub
        # takes precedence over us.
        if (u['hub'], u['term']) != (self.my_addr, self.term) and u['hub']:
            self.max_term = max(self.max_term, u['term'])
            if self._prec(u['term'], u['hub']) > self._prec(self.term,
                                                             self.my_addr):
                self.stats['step_down'] += 1
                self._become_member(self.i_now, 'node %d follows hub %d '
                                    '(term %d), which takes precedence'
                                    % (addr, u['hub'], u['term']))
            # Either way this burst belongs to another hub's schedule.
            return
        G = self.cfg.guard
        k = u['k']
        rec = self.grant_log.get(k)
        X = None
        if rec is not None:
            if u['slot'] == SLOT_RANGING and rec['irw'] is not None:
                X = int(range_target(rec['irw'][0], rec['irw'][1],
                                     u['sub'] % RANGE_SUBSLOTS, G,
                                     self.cfg.preamble, self.cfg))
            elif 1 <= u['slot'] <= len(rec['minislots']):
                X = rec['minislots'][u['slot'] - 1]
            elif u['slot'] == SLOT_GRANT and addr in rec['slots']:
                X = rec['slots'][addr][0]
        err = None
        if X is not None:
            err = sync - (X + G // 2 + k_sync(self.cfg.preamble))
        m = self.members.get(addr)
        if m is None:
            if not u['flags'] & UF_RANGING:
                self.stats['unknown_src'] += 1
                return
            if self.roster is not None and addr not in self.roster:
                self.stats['refused'] += 1
                self._log('ranging burst from %d refused: not in roster' % addr)
                return
            m = self.members[addr] = _Member(addr, self._uplink_cycle())
            self.stats['admitted'] += 1
            self._log('node %d joined (timing error %s samples)'
                      % (addr, err if err is not None else '?'))
            self._evt(e='mac_members', members=self.online())
        m.last_heard = self._uplink_cycle()
        m.hi, m.bulk, m.report_k = u['hi'], u['bulk'], k
        # Grants already issued for cycles after the one this report was
        # sent in are still to be used; keep only those.
        m.granted = {c: b for c, b in m.granted.items() if cyc_diff(c, k) > 0}
        m.rseq = u['rseq']
        m.bursts += 1
        m.snr = meta.get('snr_db')
        m.level = meta.get('level_db')
        if err is not None:
            m.err = err
        if u['flags'] & UF_LEAVING:
            self._drop_member(addr, 'left')
            return
        if u['flags'] & UF_LATE:
            n = self.n_next
            if self.lead < self.cfg.max_lead and n - self.last_lead_raise > 5:
                self.lead += 1
                self.last_lead_raise = n
                self.stats['lead_raised'] += 1
                self._log('node %d saw a grant too late: lead raised to %d '
                          'cycles' % (addr, self.lead))
        fb = self.fb_pending.setdefault(addr, [0, u['rseq'], 0])
        fb[0] |= FB_HEARD | FB_ADMITTED
        if u['flags'] & UF_CONT:
            fb[0] |= FB_CONT
        if err is not None:
            fb[0] |= FB_TIMING
            fb[1] = u['rseq']
            fb[2] = err

    def _hub_heard_map(self, frm):
        """Another hub's MAP, heard while listening on f_down."""
        if frm['src'] == self.my_addr:
            return                       # our own, still in the TX buffers
        mp = unpack_map(frm['payload'])
        if mp is None:
            return
        self.stats['foreign_map'] += 1
        self.max_term = max(self.max_term, mp['term'])
        if self._prec(mp['term'], frm['src']) > self._prec(self.term,
                                                           self.my_addr):
            self.stats['step_down'] += 1
            self._become_member(self.i_now, 'heard hub %d (term %d), which '
                                'takes precedence' % (frm['src'], mp['term']))

    def _hub_data(self, frm, raw, now):
        src, dst = frm['src'], frm['dst']
        if src not in self.members:
            self.stats['unknown_src'] += 1
            return
        self.stats['frames_up'] += 1
        self.stats['bytes_up'] += len(raw)
        if dst == self.my_addr:
            if self.app is not None:
                self.app.mac_rx(frm, now)
            return
        if dst in self.members:
            limit = self.cfg.relay_limit * self.cfg.cycle / P.SAMPLES_PER_BYTE
            cost = frame_cost(len(raw))
            if self.relay_bytes + cost > limit:
                self.stats['relay_drop'] += 1
                return
            self.relay_q.append((bytes(raw), dst, cost, None))
            self.relay_bytes += cost
            # Noted when queued, not when sent: the MAP built before the
            # relay goes out must already grant the receiver its ACK slot.
            self.members[dst].owed = self._uplink_cycle()
            return
        self.stats['unknown_dst'] += 1

    # ------------------------------------------------------ hub: group
    def _relay_limit(self):
        return self.cfg.relay_limit * self.cfg.cycle / P.SAMPLES_PER_BYTE

    def _relay_group(self, raw, key=None):
        """Queue a broadcast frame for the downlink, once."""
        cost = frame_cost(len(raw))
        if self.relay_bytes + cost > self._relay_limit():
            self.stats['g_drop'] += 1
            return False
        self.relay_q.append((bytes(raw), L.BROADCAST, cost, key))
        self.relay_bytes += cost
        return True

    def _hub_group(self, frm, raw, now):
        """A member's group frame: cache it, relay it once, keep a copy."""
        src = frm['src']
        if src not in self.members:
            self.stats['unknown_src'] += 1
            return
        h = GR.parse_head(frm['payload'])
        if frm['dst'] != L.BROADCAST or h is None or h[0] != src:
            self.stats['rx_bad'] += 1
            return
        self.stats['frames_up'] += 1
        self.stats['bytes_up'] += len(raw)
        key = self.gcache.put(raw, frm)
        raw = bytes(raw)
        if key is not None and any(r[3] == key and r[0] == raw
                                   for r in self.relay_q):
            pass                         # a resend of a frame still queued
        elif self._relay_group(raw, key):
            self.stats['g_relayed'] += 1
        # Dropped for lack of room: no echo, so the sender sends it again.
        if self.app is not None:
            self.app.mac_rx(frm, now)

    def _hub_gctl(self, frm, now):
        """A member asks for group frames it missed."""
        if frm['src'] not in self.members or frm['dst'] != self.my_addr:
            return
        sub, entries = GR.unpack_gctl(frm['payload'])
        if sub != GR.GC_NACK:
            return
        self.stats['g_nack_rx'] += 1
        queued = {r[3] for r in self.relay_q if r[3] is not None}
        gone = {}
        budget = 64
        for origin, kid, first, n in entries:
            for c in range(first, first + n):
                key = (origin, kid, c)
                if key in queued:
                    continue
                copies = self.gcache.get(key)
                if not copies:
                    gone.setdefault((origin, kid), []).append(c)
                    continue
                if budget <= 0:
                    continue             # asked again on its next NACK
                # Every distinct copy: the MAC cannot tell junk from the
                # genuine frame, the receiver can.
                for raw in copies:
                    if self._relay_group(raw, key):
                        budget -= 1
                        self.stats['g_repaired'] += 1
                queued.add(key)
        if gone:
            out = []
            for (o, k), cs in sorted(gone.items()):
                for first, n in GR.ranges(cs):
                    out.append((o, k, first, n))
            for i in range(0, len(out), GR.MAX_GENTRIES):
                self.stats['g_gone'] += 1
                self._relay_group(L.build(
                    L.FT_GCTL, L.BROADCAST, self.my_addr, 0, 0,
                    GR.pack_gctl(GR.GC_GONE, out[i:i + GR.MAX_GENTRIES]),
                    0, i & 0xFF))

    def _drop_member(self, addr, why):
        if self.members.pop(addr, None) is not None:
            self.stats['members_dropped'] += 1
            self.fb_pending.pop(addr, None)
            self.relay_q = [r for r in self.relay_q if r[1] != addr]
            self.relay_bytes = sum(r[2] for r in self.relay_q)
            self._log('node %d removed (%s)' % (addr, why))
            self._evt(e='mac_members', members=self.online())

    # --------------------------------------------------------- hub: TX
    def tx_items(self, i_to, now):
        if self.role == ROLE_HUB:
            items = self._hub_tx(i_to, now)
        else:
            items = self._member_tx(i_to, now)
        self.tx_done_to = max(self.tx_done_to, i_to)
        return items

    def _stream_item(self, raw, kind='stream'):
        data = P.phy_frame(raw) + P.fill(PAD)
        item = {'start': self.tx_cursor, 'data': data, 'syncs': [P.DELAY],
                'frames': [raw], 'kind': kind}
        self.tx_cursor += len(data) * P.SAMPLES_PER_BYTE
        self.tx_busy_until = self.tx_cursor
        return item

    def _hub_tx(self, i_to, now):
        items = []
        C = self.cfg.cycle
        if self.listen_end is not None and i_to >= self.listen_end:
            self.listen_end = None
            self._retune(True)
        while self.tx_cursor < i_to:
            nmap = self.n_next * C
            if self.tx_cursor >= nmap:
                if self.tx_cursor > nmap:
                    # Should not happen: frames never cross a MAP boundary.
                    self.n_next = (self.tx_cursor + C - 1) // C
                    continue
                if self.n_next == self.listen_at:
                    # Fall silent and listen on f_down for other hubs. No
                    # uplink was granted for these cycles (_build_map).
                    span = self.cfg.listen_cycles * C
                    items.append({'start': self.tx_cursor, 'data': b'',
                                  'syncs': [], 'frames': [],
                                  'kind': 'silence', 'samples': span})
                    self.tx_cursor += span
                    self.tx_busy_until = self.tx_cursor
                    self.n_next += self.cfg.listen_cycles
                    self.listen_end = self.tx_cursor
                    self.listen_at = self.n_next + self.rng.randint(
                        *self.cfg.listen_every)
                    self.stats['listens'] += 1
                    if self.retune_cb is not None:
                        try:
                            self.retune_cb(self.cfg.f_down, self.cfg.f_down)
                        except Exception:                # noqa: BLE001
                            pass
                    continue
                raw = self._build_map(self.n_next, now)
                items.append(self._stream_item(raw, 'stream'))
                self.stats['map_tx'] += 1
                self.n_next += 1
                continue
            room = (nmap - self.tx_cursor) // P.SAMPLES_PER_BYTE
            raw = self._dl_next(room, now)
            if raw is not None:
                items.append(self._stream_item(raw))
                continue
            # Nothing to send: fill up to the end of this call (nothing new
            # can turn up before the next one) or the next MAP.
            want = (i_to - self.tx_cursor + P.SAMPLES_PER_BYTE - 1) \
                // P.SAMPLES_PER_BYTE
            nfill = max(1, min(room, max(FILL_STEP, want)))
            items.append({'start': self.tx_cursor, 'data': P.fill(nfill),
                          'syncs': [], 'frames': [], 'kind': 'fill'})
            self.tx_cursor += nfill * P.SAMPLES_PER_BYTE
            self.tx_busy_until = self.tx_cursor
        return items

    def _dl_next(self, room, now):
        """Next downlink frame that fits in room bytes, or None."""
        order = ('relay', 'own') if self.dl_toggle else ('own', 'relay')
        for src in order:
            if src == 'relay':
                if self.relay_q and self.relay_q[0][2] <= room:
                    raw, dst, cost, _ = self.relay_q.pop(0)
                    self.relay_bytes -= cost
                    self.stats['relayed'] += 1
                    self.dl_toggle = not self.dl_toggle
                    return raw
            elif self.app is not None:
                frames = self.app.mac_pull(room, now, max_frames=1)
                if frames:
                    raw = frames[0]
                    ftype, dst, _ = L.peek(raw)
                    m = self.members.get(dst)
                    if m is not None:
                        m.owed = self._uplink_cycle()
                    self.dl_toggle = not self.dl_toggle
                    if ftype == L.FT_GROUP:
                        # Our own group frame: cached for repairs, and the
                        # hub's echo is immediate.
                        try:
                            frm = L.parse(raw)
                        except L.BadFrame:
                            return raw
                        self.gcache.put(raw, frm)
                        self.app.mac_rx(frm, now)
                    return raw
        return None

    def _irw_due(self, k):
        since = k - self.hub_start
        return since < self.cfg.irw_boot or since % self.cfg.irw_period == 0

    def _build_map(self, n, now):
        cfg = self.cfg
        C, G, Pre = cfg.cycle, cfg.guard, cfg.preamble
        k = n + self.lead
        # Members unheard for too long go; so does anything older in the log.
        k_now = self._uplink_cycle()
        for addr in [a for a, m in self.members.items()
                     if k_now - m.last_heard > cfg.member_timeout]:
            self._drop_member(addr, 'not heard for %d cycles'
                              % cfg.member_timeout)
        for old in [c for c in self.grant_log
                    if cyc_diff(k % 65536, c) > 16]:
            del self.grant_log[old]

        layout = []                  # (addr, kind, off, length)
        off = 0
        ms_len = cfg.slot_len(cfg.cont_bytes)
        if (self.listen_at is not None
                and self.listen_at <= k < self.listen_at + cfg.listen_cycles):
            # Our receiver will be on f_down during uplink cycle k: grant
            # nothing (C - off = 0 leaves no room for anything below).
            off = C
        minislots = []
        for _ in range(cfg.minislots):
            if off + ms_len > C:
                break
            minislots.append(off)
            layout.append((L.BROADCAST, G_CONT, off, ms_len))
            off += ms_len
        irw = None
        if self._irw_due(k) and off + cfg.irw_len <= C:
            irw = (off, cfg.irw_len)
            layout.append((L.BROADCAST, G_RANGE, off, cfg.irw_len))
            off += cfg.irw_len

        # Payload bytes per member for cycle k, by purpose. Bulk is granted
        # in whole data frames: a grant a few bytes short of the next
        # fragment carries nothing, and must not be counted as if it did.
        order = sorted(self.members)
        if order:
            self.rr_start = (self.rr_start + 1) % len(order)
            order = order[self.rr_start:] + order[:self.rr_start]
        future = {a: any(cyc_diff(c, n) > 0 for c in m.granted)
                  for a, m in self.members.items()}
        owes = {a: m.owed is not None and n - m.owed <= 2
                for a, m in self.members.items()}
        need = {}
        for a in order:
            m = self.members[a]
            pend_hi = pend_bulk = 0
            for c, (g_hi, g_bulk) in m.granted.items():
                if cyc_diff(c, m.report_k) > 0:
                    pend_hi += g_hi
                    pend_bulk += g_bulk
            need[a] = [max(0, m.hi - pend_hi), max(0, m.bulk - pend_bulk)]
        alloc = {}                          # a -> [hi, other, bulk] bytes
        slot_over = cfg.slot_len(0)
        space = C - off

        def take(a, nbytes, part):
            """Give a nbytes for part (0 hi, 1 ack/maint, 2 bulk) if room."""
            nonlocal space
            extra = 0 if a in alloc else slot_over
            cost = extra + nbytes * P.SAMPLES_PER_BYTE
            if nbytes < 0 or (nbytes == 0 and a in alloc) or cost > space:
                return False
            alloc.setdefault(a, [0, 0, 0])[part] += nbytes
            space -= cost
            return True

        for a in order:                      # high priority (chat, control)
            if need[a][0] > 0:
                hi = max(need[a][0], cfg.cont_bytes)
                if not take(a, hi, 0):
                    take(a, max(0, (space - slot_over) // P.SAMPLES_PER_BYTE),
                         0)
        for a in order:                      # ACK slots and maintenance
            m = self.members[a]
            if owes[a] and need[a][0] == 0 and need[a][1] == 0:
                # Every cycle while frames are sent to it, until two cycles
                # after the last: its SACKs clock the sender's window. A
                # member with backlog of its own carries them in that grant
                # (owed SACKs are part of its high-priority backlog).
                take(a, cfg.ack_bytes, 1)
            elif (a not in alloc and not future[a]
                  and k - m.last_grant >= cfg.maint_period):
                take(a, cfg.maint_bytes, 1)
        # Bulk, deficit round-robin in whole frames, minus what the relay
        # queue already owes the downlink (backpressure).
        frame = cfg.data_frame
        squeeze = max(0, self.relay_bytes * P.SAMPLES_PER_BYTE - C)
        budget = space - squeeze
        frames_left = {a: -(-need[a][1] // frame) for a in order}
        progress = True
        while progress:
            progress = False
            for a in order:
                nfr = min(frames_left[a], cfg.quantum)
                if nfr <= 0:
                    continue
                overhead = 0 if a in alloc else slot_over
                fit = (budget - overhead) // (frame * P.SAMPLES_PER_BYTE)
                nfr = min(nfr, fit)
                if nfr <= 0:
                    continue
                before = space
                if take(a, nfr * frame, 2):
                    budget -= before - space
                    frames_left[a] -= nfr
                    progress = True
        grants_out = []
        slots = {}
        for a in order:
            if a not in alloc:
                continue
            hi, other, bulk = alloc[a]
            total = hi + other + bulk
            ln = cfg.slot_len(total)
            m = self.members[a]
            kind = (G_DATA if hi + bulk > 0
                    else (G_ACK if owes[a] else G_MAINT))
            layout.append((a, kind, off, ln))
            slots[a] = (k * C + off, ln, kind)
            m.granted[k % 65536] = (hi, bulk)
            m.last_grant = k
            off += ln
        extra = 0
        while off + ms_len <= C and extra < cfg.extra_minislots:
            minislots.append(off)
            layout.append((L.BROADCAST, G_CONT, off, ms_len))
            off += ms_len
            extra += 1
        rec = {'slots': slots,
               'minislots': [k * C + o for o in minislots], 'irw': None}
        if irw is not None:
            rec['irw'] = (k * C + irw[0], irw[1])
        self.grant_log[k % 65536] = rec
        for addr, kind, o, ln in layout:
            grants_out.append((addr, kind, o, ln))
        pending = list(self.fb_pending.items())
        fb = [(a, f[0], f[1], f[2]) for a, f in pending[:MAX_MAP_FEEDBACK]]
        # More bursts than one MAP can answer: the rest go in the next one.
        self.fb_pending = dict(pending[MAX_MAP_FEEDBACK:])
        flags = 1 if n - self.hub_start < cfg.irw_boot else 0
        nxt = k
        while not self._irw_due(nxt):
            nxt += 1
        step = 1 if nxt - self.hub_start < cfg.irw_boot else cfg.irw_period
        irw_off = cfg.minislots * ms_len
        return L.build(L.FT_MAP, L.BROADCAST, self.my_addr, 0, 0,
                       pack_map({'flags': flags, 'term': self.term, 'n': n,
                                 'base': n * C, 'sync_off': P.DELAY, 'C': C,
                                 'L': self.lead, 'G': G, 'P': Pre,
                                 'irw_off': irw_off if irw_off + cfg.irw_len
                                 <= C else 0,
                                 'irw_len': cfg.irw_len if irw_off
                                 + cfg.irw_len <= C else 0,
                                 'irw_next': nxt, 'irw_step': step,
                                 'members': sorted(self.members),
                                 'grants': grants_out, 'feedback': fb}),
                       0, n & 0xFF)

    # ------------------------------------------------------- member: RX
    def _on_map(self, frm, sync, now):
        mp = unpack_map(frm['payload'])
        if mp is None:
            self.stats['rx_bad'] += 1
            return
        hub_addr = frm['src']
        if hub_addr == self.my_addr:
            return
        self.max_term = max(self.max_term, mp['term'])
        cur = self.hub
        prec = self._prec(mp['term'], hub_addr)
        same = cur is not None and (cur['addr'], cur['term']) == (hub_addr,
                                                                   mp['term'])
        if not same and cur is not None:
            silent = self.i_now - cur['last_rx'] > 2 * cur['C']
            if prec < self._prec(cur['term'], cur['addr']) and not silent:
                self.stats['foreign_map'] += 1
                return
        self.stats['map_rx'] += 1
        if not same:
            self._follow(hub_addr, mp, sync)
        hub = self.hub
        # Missed MAPs and sample discontinuities.
        h_idx = mp['base'] + mp['sync_off']
        if hub.get('n') is not None:
            gap = cyc_diff(mp['n'], hub['n'])
            if gap > 1:
                self.stats['map_missed'] += gap - 1
            dh = h_idx - hub['h_idx']
            dm = sync - hub['m']
            jump = dm - dh
            if dh > 0 and abs(jump) > 64 + dh * 1e-4:
                self.stats['discontinuity'] += 1
                self._log('sample discontinuity of %d samples between MAPs '
                          '(RX overflow?) - re-anchored' % jump)
                for b in self.scheduled:
                    b['j'] += jump
            elif dh > 0:
                # Our sample clock against the hub's, so a slot two cycles
                # ahead is not off by (clock offset x distance).
                r = dm / float(dh)
                hub['ratio'] = (r if hub.get('ratio') is None
                                else 0.8 * hub['ratio'] + 0.2 * r)
        hub.update(n=mp['n'], h_idx=h_idx, m=sync, last_rx=sync,
                   C=mp['C'], L=mp['L'], G=mp['G'], P=mp['P'],
                   members=mp['members'])
        if self.role in (ROLE_LISTEN, ROLE_ELECTION):
            self.role = ROLE_MEMBER
            self._evt(e='mac_role', role=self.role, hub=hub_addr,
                      term=mp['term'])
        if self.role != ROLE_MEMBER:
            return
        listed = self.my_addr in mp['members']
        if self.admitted and not listed:
            self.not_listed += 1
            if self.not_listed >= 3:
                self.admitted = False
                self._log('the hub no longer lists this node - re-ranging')
                self._evt(e='mac_admitted', ok=False, hub=hub_addr)
        else:
            self.not_listed = 0
        if mp['members'] != hub.get('members_prev'):
            hub['members_prev'] = list(mp['members'])
            self._evt(e='mac_members', members=self.online())
        for addr, flags, rseq, err in mp['feedback']:
            if addr == self.my_addr:
                self._feedback(flags, rseq, err, hub_addr)
        self._timeouts(mp['n'])
        self._schedule(mp, sync, now)

    def _follow(self, hub_addr, mp, sync):
        """Start following hub_addr (first hub, new term or failover)."""
        if self.hub is not None:
            self._log('following hub %d (term %d) instead of hub %d'
                      % (hub_addr, mp['term'], self.hub['addr']))
        else:
            self._log('hub %d heard (term %d) - ranging' % (hub_addr,
                                                            mp['term']))
        self.hub = {'addr': hub_addr, 'term': mp['term'], 'n': None,
                    'h_idx': None, 'm': None, 'last_rx': sync, 'ratio': None,
                    'C': mp['C'], 'L': mp['L'], 'G': mp['G'], 'P': mp['P'],
                    'members': mp['members']}
        self.admitted = False
        self.scheduled = []
        self.lam = self._lam_store.get(hub_addr, self.cfg.lambda_guess)
        self.rseq = (self.rseq + 1) & 0xFF
        self.cont_wait = self.range_wait = None
        self.range_skip = 0
        self.backoff = None
        self.cw = self.cfg.cw_min
        self.election_deadline = None
        if self.role != ROLE_HUB:
            self.role = ROLE_MEMBER
        self._evt(e='mac_role', role=ROLE_MEMBER, hub=hub_addr,
                  term=mp['term'])

    def _feedback(self, flags, rseq, err, hub_addr):
        if flags & FB_HEARD:
            self.range_wait = None
        if flags & FB_ADMITTED and not self.admitted:
            self.admitted = True
            self.range_wait = None
            self.range_skip = 0
            self._log('admitted by hub %d' % hub_addr)
            self._evt(e='mac_admitted', ok=True, hub=hub_addr)
            self._evt(e='mac_members', members=self.online())
        if flags & FB_CONT and self.cont_wait is not None:
            self.cont_wait = None
            self.cw = self.cfg.cw_min
            self.stats['cont_ok'] += 1
        if flags & FB_TIMING and rseq == self.rseq:
            self.last_err = err
            if abs(err) > 2:
                self.lam += err
                self.rseq = (self.rseq + 1) & 0xFF
                for b in self.scheduled:
                    b['j'] -= err
            self._lam_store[hub_addr] = self.lam
            if self.admitted and abs(err) > 2:
                self._save_state()

    def _timeouts(self, n):
        if self.cont_wait is not None and cyc_diff(n, self.cont_wait) > 0:
            self.cont_wait = None
            self.stats['cont_fail'] += 1
            self.cw = min(self.cfg.cw_max, self.cw * 2)
            self.backoff = self.rng.randrange(self.cw)
        if self.range_wait is not None and cyc_diff(n, self.range_wait) > 0:
            self.range_wait = None
            self.stats['range_fail'] += 1
            self.range_skip = self.rng.randrange(4)

    def _schedule(self, mp, sync, now):
        """Turn this MAP's grants for us into bursts at our TX indices."""
        hub = self.hub
        C, Lead, G, Pre = mp['C'], mp['L'], mp['G'], mp['P']
        cycle_base = mp['base'] + Lead * C
        k = (mp['n'] + Lead) & 0xFFFF
        h_idx = mp['base'] + mp['sync_off']
        ratio = hub.get('ratio') or 1.0

        def to_tx(X):
            return sync + (X + G // 2 - h_idx) * ratio - self.lam

        mine = [g for g in mp['grants'] if g[0] == self.my_addr]
        minis = [g for g in mp['grants'] if g[1] == G_CONT]
        floor = max(self.tx_done_to, self.tx_busy_until)
        # Ranging: not admitted yet, or every grant arrives too late (the
        # loop latency exceeds the lead) and the hub must be told. Aim at the
        # first announced ranging window we can still reach.
        if (not self.admitted or (self.late_flag and not self.scheduled)) \
                and mp['irw_len'] and self.range_wait is None:
            if self.range_skip > 0:
                self.range_skip -= 1
            else:
                self._range(mp, to_tx, floor)
        if not self.admitted:
            return
        for addr, kind, off, ln in mine:
            self.stats['grants_rx'] += 1
            self._add_burst(to_tx(cycle_base + off), kind, SLOT_GRANT, k,
                            slot_payload(ln, G, Pre), floor)
        # Contention: backlog, nothing granted ahead, and the hub has not had
        # a report it could act on.
        if not minis or self.cont_wait is not None or self.app is None:
            return
        hi, bulk = self.app.mac_backlog(now)
        if hi + bulk <= 0:
            self.backoff = None
            return
        if any(b['kind'] != G_CONT for b in self.scheduled):
            return
        if self.reported[0] + self.reported[1] > 0 and self.report_k is not None:
            if cyc_diff(k, self.report_k) <= Lead + 2:
                return
        if self.backoff is None:
            self.backoff = self.rng.randrange(self.cw)
        if self.backoff >= len(minis):
            self.backoff -= len(minis)
            return
        i = self.backoff
        self.backoff = None
        _, _, off, ln = minis[i]
        slot_no = 1 + [g for g in mp['grants'] if g[1] == G_CONT].index(minis[i])
        self._add_burst(to_tx(cycle_base + off), G_CONT, slot_no, k,
                        slot_payload(ln, G, Pre), floor)
        self.cont_wait = (mp['n'] + Lead + 2) & 0xFFFF
        self.stats['cont_tx'] += 1

    def _range(self, mp, to_tx, floor):
        C, G, Pre, n = mp['C'], mp['G'], mp['P'], mp['n']
        first = cyc_diff(mp['irw_next'], n)
        step = max(1, mp['irw_step'])
        for i in range(32):
            d = first + i * step
            if d < mp['L']:
                continue
            sub = self.rng.randrange(RANGE_SUBSLOTS)
            X = range_target(mp['base'] + d * C + mp['irw_off'],
                             mp['irw_len'], sub, G, Pre, self.cfg)
            j = to_tx(int(X))
            if j < floor:
                # Already past: the loop latency is longer than this lead.
                self.late_flag = True
                continue
            kk = (n + d) & 0xFFFF
            self._add_burst(j, G_RANGE, SLOT_RANGING, kk, 0, floor, sub=sub)
            self.range_wait = (n + d + 2) & 0xFFFF
            self.stats['range_tx'] += 1
            return

    def _slot_len(self, payload, G, Pre):
        return self.cfg.slot_len(payload, guard=G, preamble=Pre)

    def _add_burst(self, j, kind, slot, k, payload, floor, sub=0):
        if j < floor:
            self.stats['late'] += 1
            self.late_flag = True
            return
        self.scheduled.append({'j': int(round(j)), 'kind': kind, 'slot': slot,
                               'k': k, 'payload': payload, 'sub': sub})
        self.scheduled.sort(key=lambda b: b['j'])

    # ------------------------------------------------------- member: TX
    def _member_tx(self, i_to, now):
        items = []
        if self.hub is None:
            return items
        while self.scheduled and self.scheduled[0]['j'] < i_to:
            b = self.scheduled.pop(0)
            if b['j'] < self.tx_done_to or b['j'] < self.tx_busy_until:
                self.stats['late'] += 1
                self.late_flag = True
                continue
            frames = []
            if b['kind'] != G_RANGE and self.app is not None and b['payload']:
                frames = self.app.mac_pull(b['payload'], now)
            hi = bulk = 0
            if self.app is not None:
                hi, bulk = self.app.mac_backlog(now)
            flags = 0
            if b['kind'] == G_RANGE:
                flags |= UF_RANGING
            if b['kind'] == G_CONT:
                flags |= UF_CONT
            if self.late_flag:
                flags |= UF_LATE
            if self.leaving:
                flags |= UF_LEAVING
            hub = self.hub
            up = L.build(L.FT_UPHDR, hub['addr'], self.my_addr, 0, 0,
                         pack_uphdr(flags, b['k'], b['slot'], self.rseq, hi,
                                    bulk, hub['addr'], hub['term'],
                                    b.get('sub', 0)),
                         0, b['j'] & 0xFF)
            stream, offs = P.burst_layout([up] + frames, preamble=hub['P'],
                                          pad=PAD, post=POST)
            items.append({'start': b['j'], 'data': stream,
                          'syncs': [o * P.SAMPLES_PER_BYTE + P.DELAY
                                    for o in offs],
                          'frames': [up] + frames, 'kind': 'burst',
                          'grant': KIND_NAME.get(b['kind'])})
            self.tx_busy_until = b['j'] + P.burst_samples(len(stream))
            self.reported = (hi, bulk)
            self.report_k = b['k']
            self.late_flag = False
            self.stats['bursts_tx'] += 1
            self.stats['frames_up'] += len(frames)
            self.stats['bytes_up'] += sum(len(f) for f in frames)
        return items

    # ---------------------------------------------------------- telemetry
    def snapshot(self):
        s = {'role': self.role, 'cfg_role': self.cfg.role,
             'f_down': self.cfg.f_down, 'f_up': self.cfg.f_up,
             'my_addr': self.my_addr, 'term': self.term
             if self.role == ROLE_HUB else (self.hub or {}).get('term'),
             'hub': self.hub_addr(), 'online': self.online(),
             'stats': dict(self.stats)}
        if self.role == ROLE_HUB:
            s.update(cycle=self.n_next, lead=self.lead,
                     C=self.cfg.cycle, members={
                         str(a): {'err': m.err, 'snr': m.snr, 'level': m.level,
                                  'hi': m.hi, 'bulk': m.bulk,
                                  'bursts': m.bursts,
                                  'heard': self._uplink_cycle() - m.last_heard}
                         for a, m in list(self.members.items())},
                     relay_q=len(self.relay_q), relay_bytes=self.relay_bytes,
                     gcache=len(self.gcache))
        elif self.hub is not None:
            s.update(cycle=self.hub.get('n'), lead=self.hub['L'],
                     C=self.hub['C'], admitted=self.admitted, lam=self.lam,
                     last_err=self.last_err, cw=self.cw,
                     scheduled=len(self.scheduled))
        return s
