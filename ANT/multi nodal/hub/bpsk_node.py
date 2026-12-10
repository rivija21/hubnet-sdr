"""One r7 radio node: application + MAC + DBPSK modem, driven by sample blocks.

    rx samples (matched-filtered) --> Receiver --> Mac.on_rx_frame --> ChatApp
    ChatApp <-- Mac.tx_items (pull) --> TxRenderer --> tx samples

The GNU Radio block (bpsk_mac_pluto_node.py) calls process() from work() with
the RX block it was given and returns the TX block of the same length: RX
sample i and TX sample i share one index (SPEC_r7 section 4.1). The sample-
level simulator does the same. The frame-level simulator skips the modem and
calls the MAC directly (frame_rx / frame_step).

No GNU Radio import.
"""

import time

import numpy as np

import bpsk_app
import bpsk_mac
import bpsk_phy as P


class TxRenderer(object):
    """MAC TX items -> samples.

    Hub items are one contiguous carrier (StreamModulator keeps the pulse
    tails and the differential state across items); member bursts are
    modulated whole and placed at their start index with silence around them.
    """

    def __init__(self):
        self.stream = None
        self.stream_next = None
        self.segs = []                  # (start index, samples)

    def add(self, items):
        for it in items:
            if it['kind'] == 'silence':
                self.stream = None
                self.stream_next = None
                continue
            if it['kind'] in ('stream', 'fill'):
                if self.stream is None or it['start'] != self.stream_next:
                    self.stream = P.StreamModulator()
                w = self.stream.push(it['data'])
                self.stream_next = it['start'] + len(w)
            else:
                w = P.Modulator.burst(it['data'])
                self.stream = None
                self.stream_next = None
            if len(w):
                self.segs.append((it['start'], w))

    def render(self, i0, n):
        out = np.zeros(n, np.complex64)
        keep = []
        i1 = i0 + n
        for start, w in self.segs:
            end = start + len(w)
            if end <= i0:
                continue
            a, b = max(start, i0), min(end, i1)
            if a < b:
                out[a - i0:b - i0] += w[a - start:b - start]
            if end > i1:
                keep.append((start, w))
        self.segs = keep
        return out


class Node(object):
    """App + MAC (+ modem). Construct with make_node() in most cases."""

    def __init__(self, app, mac, modem=True, fs=1e6):
        self.app = app
        self.mac = mac
        mac.app = app
        app.reachable = mac.reachable
        app.mac_info = mac.snapshot
        app.hub_addr = mac.hub_addr
        self.fs = float(fs)
        self.rx = P.Receiver(fs=fs) if modem else None
        self.tx = TxRenderer() if modem else None
        self.index = None
        self.tick_every = 0.01
        self._last_tick = -1.0
        self.frames_rx = 0
        self.last_rx = None             # meta of the last decoded frame

    # ------------------------------------------------------- sample path
    def process(self, rx, i0=None, now=None):
        """One block: RX samples (matched-filtered) in, TX samples out."""
        now = time.time() if now is None else now
        n = len(rx)
        if i0 is None:
            i0 = 0 if self.index is None else self.index
        self.index = i0 + n
        for f in self.rx.process(rx, i0):
            self.frames_rx += 1
            f['t'] = now
            self.last_rx = f
            self.mac.on_rx_frame(f['sync'], f['data'], now, f)
        self._step(i0 + n, now)
        return self.tx.render(i0, n)

    # -------------------------------------------------------- frame path
    def frame_rx(self, sync, data, now, meta=None):
        self.mac.on_rx_frame(sync, data, now, meta or {})

    def frame_step(self, i_to, now):
        """Advance to index i_to; returns the TX items committed."""
        return self._step(i_to, now)

    def _step(self, i_to, now):
        self.mac.tick(i_to, now)
        if now - self._last_tick >= self.tick_every:
            self._last_tick = now
            self.app.on_tick(now)
        items = self.mac.tx_items(i_to, now)
        if self.tx is not None:
            self.tx.add(items)
        return items

    def actions(self):
        return self.app.take_actions()


def make_node(my_addr, nick=None, store_dir=None, keys_dir=None,
              security=True, mac_cfg=None, retune=None, modem=True,
              fs=1e6, state_path=None, rng=None, window=128, frag_size=256,
              max_retries=5, create_keys=False, history=True):
    """Build a complete node (app + MAC [+ modem])."""
    app = bpsk_app.ChatApp(my_addr=my_addr, nick=nick, store_dir=store_dir,
                           max_retries=max_retries, frag_size=frag_size,
                           security=security, keys_dir=keys_dir,
                           create_keys=create_keys, window=window,
                           history=history)
    roster = None
    if app.sec is not None:
        roster = [a for a in app.sec.keys.nodes]
    cfg = mac_cfg or bpsk_mac.MacConfig(fs=fs)
    m = bpsk_mac.Mac(my_addr, cfg, app=app, retune=retune, roster=roster,
                     state_path=state_path, rng=rng)
    return Node(app, m, modem=modem, fs=fs)
