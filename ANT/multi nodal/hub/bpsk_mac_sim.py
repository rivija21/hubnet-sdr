"""Frame-level simulator for r7: N complete nodes, no modem, real timing.

Each node is the full stack (ChatApp + SecureLink + LinkState + Mac) and is
driven exactly as the radio drives it - tick, transmit items, received frames
with their sync indices - but frames are delivered as bytes instead of being
modulated. What is modelled:

  * per-node sample clock: its own index origin, clock offset (ppm), RX and TX
    buffer latency (so a loop latency Lambda the MAC must discover by ranging);
  * FDD tuning per node, changed by the MAC's retune callback (election);
  * air time of every frame and burst, at its modulation; overlap on one
    frequency is a collision unless the wanted signal is capture_db stronger;
  * r7.2: an Es/N0 per link (snr, default snr_db) that sets each frame's
    loss from the modem's error rate (bpsk_phy.frame_loss, checked against
    the real modem in test_phy) and the SNR the receiver reports; a frame
    lost to bit errors reaches the MAC with a bad CRC, as on the radio;
    mod_loss adds loss to one modulation only (an impairment the SNR
    estimate does not see);
  * random frame loss, per receiver (the frame is not heard at all).

Used by test_mac.py / test_r7_link.py and by bpsk_offline_demo.py (real time,
with browser UIs).
"""

import bisect
import math
import os
import random
import tempfile
from functools import lru_cache

import bpsk_keys
import bpsk_mac as M
import bpsk_node
import bpsk_phy as P

FS = 1e6


@lru_cache(maxsize=4096)
def _ber(snr_q, mod):
    return P.ber(snr_q / 8.0, mod)


def frame_error(snr_db, link_len, mod):
    """Loss probability of one frame at snr_db (0.125 dB steps, cached)."""
    q = int(round(snr_db * 8))
    ok = (1 - _ber(q, P.MOD_BPSK)) ** P.HDR_BITS \
        * (1 - _ber(q, mod)) ** (8 * link_len)
    return 1.0 - ok


class SimRadio(object):
    """Clock, latencies and tuning of one simulated node."""

    def __init__(self, sim, addr, node, r_lat, t_lat, ppm, t0, power_db=0.0):
        self.sim = sim
        self.addr = addr
        self.node = node
        self.r_lat = r_lat
        self.t_lat = t_lat
        self.lam = r_lat + t_lat
        self.eps = ppm * 1e-6
        self.t0 = t0
        self.power_db = power_db
        self.f_tx = None
        self.f_rx = None
        self.alive = True
        self.ptr = {}
        self.cut = 0.0

    def node_time(self, g):
        return (g - self.t0) * (1.0 + self.eps)

    def to_global(self, nt):
        return nt / (1.0 + self.eps) + self.t0

    def rx_index(self, g):
        return int(self.node_time(g) - self.r_lat)

    def retune(self, f_tx, f_rx):
        self.f_tx = f_tx
        if f_rx != self.f_rx:
            self.f_rx = f_rx
            lst = self.sim.air_frames.setdefault(f_rx, [])
            self.ptr[f_rx] = bisect.bisect_right([f[0] for f in lst], self.cut)


class FrameSim(object):
    def __init__(self, root=None, security=True, loss=0.0, step=4096,
                 seed=1, capture_db=8.0, mac_kw=None, network='sim-lab',
                 lat=(30000, 70000), ppm=20.0, window=128, frag_size=256,
                 history=False, snr_db=25.0, snr_jitter=0.3):
        self.rng = random.Random(seed)
        random.seed(seed)
        self.root = root or tempfile.mkdtemp(prefix='r7sim_')
        self.security = security
        self.loss = loss
        self.link_loss = {}              # (tx, rx) -> loss probability
        self.gain = {}                   # (tx, rx) -> dB
        self.snr_db = snr_db             # r7.2: Es/N0 of every link ...
        self.snr = {}                    # ... or (tx, rx) -> dB
        self.snr_jitter = snr_jitter     # spread of the reported estimate
        self.mod_loss = {}               # (tx, rx, mod) -> extra loss
        self.step = int(step)
        self.capture_db = capture_db
        self.mac_kw = dict(mac_kw or {})
        self.network = network
        self.lat = lat
        self.ppm = ppm
        self.window = window
        self.frag_size = frag_size
        self.history = history
        self.g = 0.0
        self.radios = {}
        self.air_frames = {}             # freq -> sorted list of frame records
        self.air_tx = {}                 # freq -> list of transmissions
        self.keys = {}
        self.events = []                 # (g, addr, text) log lines
        self.keep_log = False
        self.stats = dict(collisions=0, lost=0, delivered=0, corrupt=0,
                          corrupt_bpsk=0, qpsk=0)
        self.taps = {}

    # ----------------------------------------------------------- nodes
    def provision(self, addrs):
        if not self.security:
            return
        self.keys = {a: os.path.join(self.root, 'keys_%d' % a) for a in addrs}
        bpsk_keys.provision(self.keys, network=self.network)

    def add(self, addr, role='auto', nick=None, power_db=0.0, lam=None,
            ppm=None, **mac_overrides):
        kw = dict(self.mac_kw)
        kw.update(mac_overrides)
        kw['role'] = role
        cfg = M.MacConfig(fs=FS, **kw)
        lo, hi = self.lat
        r_lat = self.rng.randint(lo // 2, hi // 2) if lam is None else lam // 2
        t_lat = self.rng.randint(lo // 2, hi // 2) if lam is None else lam - lam // 2
        ppm = self.rng.uniform(-self.ppm, self.ppm) if ppm is None else ppm
        t0 = self.g - self.rng.randint(0, 10 ** 7)
        radio = SimRadio(self, addr, None, r_lat, t_lat, ppm, t0, power_db)
        node = bpsk_node.make_node(
            addr, nick=nick or 'Node %d' % addr,
            store_dir=os.path.join(self.root, 'store_%d' % addr),
            keys_dir=self.keys.get(addr), security=self.security,
            mac_cfg=cfg, retune=radio.retune, modem=False, fs=FS,
            rng=random.Random(self.rng.random()), window=self.window,
            frag_size=self.frag_size, history=self.history)
        radio.node = node
        radio.cut = self.g
        self.radios[addr] = radio
        orig_log = node.app.mac_log

        def log(line, _orig=orig_log, _addr=addr):
            if self.keep_log:
                self.events.append((self.g / FS, _addr, line))
            _orig(line)
        node.app.mac_log = log
        return node

    def kill(self, addr):
        self.radios[addr].alive = False

    def restart(self, addr, **kw):
        """Power-cycle a node: same keys and store, new clock and state."""
        old = self.radios.pop(addr)
        old.alive = False
        role = old.node.mac.cfg.role
        return self.add(addr, role=kw.pop('role', role), **kw)

    def tap(self, f, fn):
        """Call fn(raw, tx_addr) for every frame put on frequency f."""
        self.taps.setdefault(f, []).append(fn)

    def inject(self, f, raw, tx_addr, at=None, mod=P.MOD_BPSK):
        """Put an extra frame on the air (a forger, a replayer)."""
        g = self.g + 30000 if at is None else at
        frames = self.air_frames.setdefault(f, [])
        g_end = g + P.frame_samples(len(raw), mod)
        rec = (g_end, g, bytes(raw), tx_addr, 0.0, g, g_end, mod)
        keys = [r[0] for r in frames]
        frames.insert(bisect.bisect_right(keys, g_end), rec)

    def node(self, addr):
        return self.radios[addr].node

    def app(self, addr):
        return self.radios[addr].node.app

    def mac(self, addr):
        return self.radios[addr].node.mac

    # ------------------------------------------------------------- air
    def _transmit(self, radio, items):
        f = radio.f_tx
        if f is None:
            return
        frames = self.air_frames.setdefault(f, [])
        txs = self.air_tx.setdefault(f, [])
        for it in items:
            if it['kind'] == 'fill' or not it['frames']:
                continue
            gs = radio.to_global(it['start'] + radio.lam)
            ge = gs + P.segs_samples(it['data']) + M.TAIL
            tid = len(txs)
            txs.append((gs, ge, radio.addr, radio.power_db, tid))
            mods = it.get('mods') or [P.MOD_BPSK] * len(it['frames'])
            for off, raw, mod in zip(it['syncs'], it['frames'], mods):
                for fn in self.taps.get(f, ()):
                    fn(raw, radio.addr)
                g_sync = radio.to_global(it['start'] + off + radio.lam)
                g_end = g_sync + P.frame_samples(len(raw), mod)
                rec = (g_end, g_sync, raw, radio.addr, radio.power_db, gs, ge,
                       mod)
                keys = [r[0] for r in frames]
                frames.insert(bisect.bisect_right(keys, g_end), rec)

    def _interferers(self, f, rec, rx_addr):
        g_end, g_sync, raw, tx, pw, gs, ge, _ = rec
        lo = g_sync - 8 * P.SAMPLES_PER_BYTE
        total = 0.0
        for (s, e, a, p, _) in self.air_tx.get(f, []):
            if a == tx or e <= lo or s >= g_end:
                continue
            if a == rx_addr:
                continue
            total += 10 ** ((p + self.gain.get((a, rx_addr), 0.0)) / 10.0)
        return total

    def _deliver(self, radio, now):
        f = radio.f_rx
        if f is None:
            return
        frames = self.air_frames.get(f, [])
        i_rx = radio.rx_index(self.g)
        g_cut = radio.to_global(i_rx)
        p = radio.ptr.get(f, 0)
        while p < len(frames) and frames[p][0] <= g_cut:
            rec = frames[p]
            p += 1
            g_end, g_sync, raw, tx, pw, gs, ge, mod = rec
            if tx == radio.addr:
                continue
            sig = pw + self.gain.get((tx, radio.addr), 0.0)
            interf = self._interferers(f, rec, radio.addr)
            if interf > 0 and sig - 10 * math.log10(interf) < self.capture_db:
                self.stats['collisions'] += 1
                continue
            loss = self.link_loss.get((tx, radio.addr), self.loss)
            if loss and self.rng.random() < loss:
                self.stats['lost'] += 1
                continue
            snr = self.snr.get((tx, radio.addr), self.snr_db)
            p_err = frame_error(snr, len(raw), mod) + self.mod_loss.get(
                (tx, radio.addr, mod), 0.0)
            if p_err and self.rng.random() < p_err:
                # Header decoded, payload damaged: the link CRC rejects it.
                self.stats['corrupt'] += 1
                if mod == P.MOD_BPSK:
                    self.stats['corrupt_bpsk'] += 1
                raw = raw[:-1] + bytes([raw[-1] ^ 0x5A])
            sync = int(round(radio.node_time(g_sync))) + P.DELAY
            self.stats['delivered'] += 1
            if mod == P.MOD_QPSK:
                self.stats['qpsk'] += 1
            est = snr + (self.rng.gauss(0, self.snr_jitter)
                         if self.snr_jitter else 0.0)
            radio.node.frame_rx(sync, raw, now, {
                'snr_db': round(est, 2), 'level_db': sig - 30.0, 'mod': mod})
        radio.ptr[f] = p
        radio.cut = g_cut

    def _prune(self):
        horizon = self.g - 4 * FS
        for f, frames in self.air_frames.items():
            n = 0
            while n < len(frames) and frames[n][0] < horizon:
                n += 1
            if n:
                del frames[:n]
                for r in self.radios.values():
                    if f in r.ptr:
                        r.ptr[f] = max(0, r.ptr[f] - n)
        for f, txs in self.air_tx.items():
            self.air_tx[f] = [t for t in txs if t[1] >= horizon]

    # -------------------------------------------------------------- run
    def run(self, seconds, until=None, check_every=0.1):
        end = self.g + seconds * FS
        next_check = self.g + check_every * FS
        steps = 0
        while self.g < end:
            self.g += self.step
            now = self.g / FS
            order = list(self.radios.values())
            self.rng.shuffle(order)
            for r in order:
                if not r.alive:
                    continue
                self._deliver(r, now)
                items = r.node.frame_step(r.rx_index(self.g), now)
                self._transmit(r, items)
            steps += 1
            if steps % 200 == 0:
                self._prune()
            if until is not None and self.g >= next_check:
                next_check = self.g + check_every * FS
                if until(self):
                    return True
        return False

    @property
    def now(self):
        return self.g / FS

    # ---------------------------------------------------------- helpers
    def hubs(self):
        return [a for a, r in self.radios.items()
                if r.alive and r.node.mac.role == M.ROLE_HUB]

    def joined(self, addrs=None):
        """Every alive non-hub node admitted by the (single) hub."""
        hubs = self.hubs()
        if len(hubs) != 1:
            return False
        hub = self.mac(hubs[0])
        for a, r in self.radios.items():
            if not r.alive or a == hubs[0]:
                continue
            if addrs is not None and a not in addrs:
                continue
            if not r.node.mac.admitted or a not in hub.members:
                return False
        return True
