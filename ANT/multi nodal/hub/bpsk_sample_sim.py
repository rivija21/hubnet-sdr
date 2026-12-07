"""Sample-level simulator for r7: complete nodes through the real modem.

Every node is bpsk_node.Node with its DBPSK modem: it receives matched-
filtered complex samples and returns the same number of TX samples, exactly
as the GNU Radio block does. The channel sums every transmitter on a
frequency with its own gain and carrier offset, adds AWGN at each receiver,
and delays everything by each node's RX and TX buffer latency.

Slower than bpsk_mac_sim (about real time for four nodes) but nothing is
abstracted between the bytes the MAC hands down and the bytes it gets back:
preambles, sync indices, ranging, collisions and noise are all physical.
"""

import os
import random
import tempfile

import numpy as np

import bpsk_keys
import bpsk_mac as M
import bpsk_node
import bpsk_phy as P

FS = 1e6


class _Radio(object):
    def __init__(self, sim, addr, node, r_lat, t_lat, t0, cfo_hz, noise):
        self.sim = sim
        self.addr = addr
        self.node = node
        self.r_lat = int(r_lat)
        self.t_lat = int(t_lat)
        self.t0 = int(t0)
        self.cfo = float(cfo_hz)
        self.noise = float(noise)
        self.f_tx = None
        self.f_rx = None
        self.filt = P.StreamFilter()
        self.alive = True
        self.segs = []                    # (global start, samples, freq)

    def retune(self, f_tx, f_rx):
        self.f_tx, self.f_rx = f_tx, f_rx


class SampleSim(object):
    def __init__(self, root=None, security=True, step=8192, seed=1,
                 noise=0.01, mac_kw=None, network='sample-lab'):
        self.rng = random.Random(seed)
        self.nrng = np.random.default_rng(seed)
        random.seed(seed)
        self.root = root or tempfile.mkdtemp(prefix='r7samp_')
        self.security = security
        self.step = int(step)
        self.noise = noise
        self.mac_kw = dict(mac_kw or {})
        self.network = network
        self.g = 0
        self.radios = {}
        self.gain = {}                    # (tx, rx) -> linear amplitude
        self.keys = {}

    def provision(self, addrs):
        if self.security:
            self.keys = {a: os.path.join(self.root, 'keys_%d' % a)
                         for a in addrs}
            bpsk_keys.provision(self.keys, network=self.network)

    def add(self, addr, role='auto', r_lat=None, t_lat=None, cfo_hz=None,
            noise=None, **mac_overrides):
        kw = dict(self.mac_kw)
        kw.update(mac_overrides)
        kw['role'] = role
        cfg = M.MacConfig(fs=FS, **kw)
        r_lat = self.rng.randint(20000, 40000) if r_lat is None else r_lat
        t_lat = self.rng.randint(10000, 30000) if t_lat is None else t_lat
        cfo = self.rng.uniform(-3000, 3000) if cfo_hz is None else cfo_hz
        t0 = self.g - r_lat - self.step - self.rng.randint(100000, 5 * 10 ** 6)
        radio = _Radio(self, addr, None, r_lat, t_lat, t0, cfo,
                       self.noise if noise is None else noise)
        node = bpsk_node.make_node(
            addr, nick='Node %d' % addr,
            store_dir=os.path.join(self.root, 'store_%d' % addr),
            keys_dir=self.keys.get(addr), security=self.security,
            mac_cfg=cfg, retune=radio.retune, modem=True, fs=FS,
            rng=random.Random(self.rng.random()))
        radio.node = node
        self.radios[addr] = radio
        return node

    def app(self, addr):
        return self.radios[addr].node.app

    def mac(self, addr):
        return self.radios[addr].node.mac

    # -------------------------------------------------------------- air
    def _rx_window(self, r, ga, n):
        """What r's antenna sees during global [ga, ga + n)."""
        x = np.zeros(n, np.complex64)
        gb = ga + n
        t = np.arange(ga, gb, dtype=np.float64)
        for o in self.radios.values():
            if o is r:
                continue
            amp = self.gain.get((o.addr, r.addr), 1.0)
            if amp == 0:
                continue
            for gs, w, f in o.segs:
                if f != r.f_rx:
                    continue
                ge = gs + len(w)
                a, b = max(ga, gs), min(gb, ge)
                if a >= b:
                    continue
                rot = np.exp(2j * np.pi * (o.cfo - r.cfo) * t[a - ga:b - ga] / FS)
                x[a - ga:b - ga] += amp * w[a - gs:b - gs] * rot
        if r.noise:
            x += (r.noise / np.sqrt(2)) * (
                self.nrng.standard_normal(n) + 1j * self.nrng.standard_normal(n)
            ).astype(np.complex64)
        return x

    def run(self, seconds, until=None, check_every=0.2):
        end = self.g + int(seconds * FS)
        next_check = self.g + int(check_every * FS)
        S = self.step
        while self.g < end:
            self.g += S
            now = self.g / FS
            produced = []
            for r in self.radios.values():
                if not r.alive:
                    continue
                # RX for node indices [i0, i0 + S): on air at global
                # i + t0, processed r_lat later.
                i0 = self.g - S - r.r_lat - r.t0
                ga = i0 + r.t0
                x = self._rx_window(r, ga, S)
                y = r.filt.push(x)
                tx = r.node.process(y, i0, now)
                # TX index i goes on air at global i + t0 + r_lat + t_lat.
                produced.append((r, i0 + r.t0 + r.r_lat + r.t_lat, tx))
            for r, gs, tx in produced:
                if r.f_tx is not None and np.any(tx):
                    r.segs.append((gs, tx, r.f_tx))
            horizon = self.g - 4 * S - 200000
            for r in self.radios.values():
                r.segs = [s for s in r.segs if s[0] + len(s[1]) > horizon]
            if until is not None and self.g >= next_check:
                next_check = self.g + int(check_every * FS)
                if until(self):
                    return True
        return False

    @property
    def now(self):
        return self.g / FS

    def hubs(self):
        return [a for a, r in self.radios.items()
                if r.alive and r.node.mac.role == M.ROLE_HUB]

    def joined(self):
        hubs = self.hubs()
        if len(hubs) != 1:
            return False
        hub = self.mac(hubs[0])
        return all(r.node.mac.admitted and a in hub.members
                   for a, r in self.radios.items()
                   if r.alive and a != hubs[0])
