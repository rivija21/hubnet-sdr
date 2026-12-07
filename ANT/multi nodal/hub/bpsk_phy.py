"""DBPSK burst modem for r7, in numpy - no GNU Radio import.

The r5.4 receive chain (FLL, symbol sync, Costas loop) needs a continuous
carrier to stay locked. On the r7 uplink several members take turns in short
bursts, each with its own carrier offset, timing phase and level, so this
module replaces both ends of the data path with a modem that acquires on every
frame:

  * Modulator / StreamModulator: bytes -> complex samples, GNU Radio
    generic_mod conventions (MSB first, y[n] = x[n] XOR y[n-1], symbol 2y-1,
    root-raised cosine, alpha 0.35, 4 samples per symbol).
  * Receiver: matched-filtered samples -> (sync index, link frame, SNR, CFO).
    Differential detection: d[t] = x[t] x*[t-4] carries the data bit as its
    sign and the carrier offset as a constant rotation, so there is no loop to
    pull in and a frame can be decoded from its first symbol.

A PHY frame is GNU Radio's header_format_default layout:

    [ access code 8 B ][ len 2 B ][ len 2 B ][ link frame, len bytes ]

The sync index of a frame is the sample index at which its first access-code
symbol peaks. It is the only timing quantity the MAC uses (SPEC_r7 section 3.3).
"""

import struct

import numpy as np

SPS = 4
ALPHA = 0.35
NTAPS = 11 * SPS + 1                 # 45; GNU Radio rounds 11*sps up to odd
DELAY = (NTAPS - 1) // 2             # 22 samples, peak of an isolated pulse
SAMPLES_PER_BYTE = 8 * SPS           # 32
TX_PEAK = 0.7                        # target 99.9th-percentile amplitude

ACCESS_CODE = ('1010110011011101101001001110001011110010100011000010000011111100')
CODE_BITS = np.array([int(c) for c in ACCESS_CODE], dtype=np.uint8)
CODE_BYTES = np.packbits(CODE_BITS).tobytes()
CODE_LEN = len(CODE_BITS)            # 64
HDR_BITS = 32                        # two copies of the 16-bit length
PHY_OVERHEAD = len(CODE_BYTES) + 4   # 12 bytes in front of every link frame
FILL = bytes([0xC0, 0xAF])           # r5.4 preamble / filler pattern
MAX_LEN = 1200                       # longest link frame the receiver accepts


def rrc_taps(sps=SPS, alpha=ALPHA, ntaps=NTAPS):
    """Root-raised-cosine taps, unit peak (the same shape as gr firdes)."""
    t = (np.arange(ntaps) - (ntaps - 1) / 2.0) / float(sps)
    h = np.empty(ntaps)
    for i, ti in enumerate(t):
        if abs(ti) < 1e-12:
            h[i] = 1.0 - alpha + 4.0 * alpha / np.pi
        elif abs(abs(ti) - 1.0 / (4.0 * alpha)) < 1e-9:
            h[i] = (alpha / np.sqrt(2.0)) * (
                (1 + 2 / np.pi) * np.sin(np.pi / (4 * alpha))
                + (1 - 2 / np.pi) * np.cos(np.pi / (4 * alpha)))
        else:
            num = (np.sin(np.pi * ti * (1 - alpha))
                   + 4 * alpha * ti * np.cos(np.pi * ti * (1 + alpha)))
            den = np.pi * ti * (1 - (4 * alpha * ti) ** 2)
            h[i] = num / den
    return h / np.max(h)


H = rrc_taps()


def _tx_scale():
    rng = np.random.default_rng(7)
    z = np.zeros(4 * 20000)
    z[::SPS] = rng.choice((-1.0, 1.0), 20000)
    y = np.convolve(z, H)
    return TX_PEAK / np.percentile(np.abs(y), 99.9)


TX_TAPS = (H * _tx_scale()).astype(np.float32)
RX_TAPS = (H / np.sqrt(np.sum(H ** 2))).astype(np.float32)


# ---------------------------------------------------------------- framing
def phy_frame(link):
    """Access code + length header + link frame."""
    n = len(link)
    if n > MAX_LEN:
        raise ValueError('link frame too long for the PHY: %d' % n)
    return CODE_BYTES + struct.pack('!HH', n, n) + bytes(link)


def fill(n):
    """n bytes of the filler pattern."""
    return (FILL * (n // 2 + 1))[:n]


def frame_bytes(link_len):
    """On-air bytes of one frame, PHY header included (no pad)."""
    return PHY_OVERHEAD + link_len


def burst_layout(frames, preamble, pad=2, post=2):
    """Byte stream of a burst and the byte offset of every frame's code.

    frames: link frames (bytes). Returns (stream, [offsets]).
    """
    out = bytearray(fill(preamble))
    offs = []
    for i, link in enumerate(frames):
        if i:
            out += fill(pad)
        offs.append(len(out))
        out += phy_frame(link)
    out += fill(post)
    return bytes(out), offs


def burst_samples(nbytes):
    """Samples a burst of nbytes occupies, tails included."""
    return nbytes * SAMPLES_PER_BYTE + NTAPS - 1


# -------------------------------------------------------------- modulator
def _symbols(data, state):
    bits = np.unpackbits(np.frombuffer(bytes(data), dtype=np.uint8))
    if len(bits) == 0:
        return np.zeros(0, np.float32), state
    y = np.bitwise_xor.accumulate(np.concatenate(([state], bits)))[1:]
    return (2.0 * y.astype(np.float32) - 1.0), int(y[-1])


class Modulator(object):
    """Bursts: bytes -> one complete waveform, tails included.

    The symbol for bit b of byte k peaks at sample 32*k + 4*b + DELAY of the
    returned array, so a frame whose code starts at byte offset o has its sync
    index at start + 32*o + DELAY.
    """

    @staticmethod
    def burst(data):
        sym, _ = _symbols(data, 0)
        z = np.zeros(len(sym) * SPS, np.float32)
        z[::SPS] = sym
        return np.convolve(z, TX_TAPS).astype(np.complex64)


class StreamModulator(object):
    """Continuous carrier: push bytes, get exactly 32 samples per byte back.

    The pulse tails that spill past the end of one push are added to the start
    of the next, and the differential state carries over, so the output is one
    unbroken waveform however it is cut.
    """

    def __init__(self):
        self.state = 0
        self.tail = np.zeros(NTAPS - 1, np.float32)

    def push(self, data):
        sym, self.state = _symbols(data, self.state)
        n = len(sym) * SPS
        if n == 0:
            return np.zeros(0, np.complex64)
        z = np.zeros(n, np.float32)
        z[::SPS] = sym
        y = np.convolve(z, TX_TAPS)
        y[:NTAPS - 1] += self.tail
        self.tail = y[n:].copy()
        return y[:n].astype(np.complex64)


def matched_filter(x):
    """RX matched filter for tests and simulations ('full' convolution).

    The GNU Radio flowgraph uses an fft_filter with the same shape. Output
    sample i corresponds to input sample i - DELAY; the constant offset is
    absorbed by ranging.
    """
    return np.convolve(x, RX_TAPS).astype(np.complex64)


class StreamFilter(object):
    """Matched filter for a sample stream cut into blocks."""

    def __init__(self):
        self.hist = np.zeros(NTAPS - 1, np.complex64)

    def push(self, x):
        x = np.asarray(x, np.complex64)
        y = np.convolve(np.concatenate((self.hist, x)), RX_TAPS, mode='valid')
        self.hist = np.concatenate((self.hist, x))[-(NTAPS - 1):]
        return y.astype(np.complex64)


# --------------------------------------------------------------- receiver
_P = (1.0 - 2.0 * CODE_BITS.astype(np.float32))      # bit 0 -> +1, bit 1 -> -1
_SPAN = SPS * (CODE_LEN - 1)                          # 252: code symbols 0..63


class Receiver(object):
    """Frame detector and decoder on a matched-filtered sample stream.

    process(x, i0) takes contiguous blocks (x[0] has absolute index i0) and
    returns a list of dicts: sync (absolute index), data (link frame bytes),
    snr_db, cfo_hz, level_db. A frame is reported once all of its samples have
    arrived, so it may come out one block after it started.
    """

    KEEP = SPS * (CODE_LEN + HDR_BITS + 8 * MAX_LEN) + 4096

    def __init__(self, fs=1e6, thresh=0.6, max_code_errors=4,
                 track_every=256):
        self.fs = float(fs)
        self.thresh = float(thresh)
        self.max_code_errors = int(max_code_errors)
        self.track_every = int(track_every)
        self.buf = np.zeros(0, np.complex64)
        self.base = None            # absolute index of buf[0]
        self.scan = None            # next absolute sync index to examine
        self.pending = []           # (sync, phase) waiting for more samples
        self.stats = dict(detections=0, frames=0, code_reject=0,
                          header_reject=0, dropped_pending=0,
                          discontinuities=0)

    def reset(self):
        self.buf = np.zeros(0, np.complex64)
        self.base = self.scan = None
        self.pending = []

    # ------------------------------------------------------------- input
    def process(self, x, i0):
        x = np.asarray(x, np.complex64)
        if self.base is None or i0 != self.base + len(self.buf):
            if self.base is not None:
                self.stats['discontinuities'] += 1
            self.buf = x.copy()
            self.base = int(i0)
            self.scan = self.base + SPS
            self.pending = []
        else:
            self.buf = np.concatenate((self.buf, x))
        out = []
        self._detect(out)
        self._drain(out)
        self._trim()
        return out

    # --------------------------------------------------------- detection
    def _detect(self, out):
        buf, base = self.buf, self.base
        end = base + len(buf)
        t_hi = end - _SPAN                    # last sync whose code is in buf
        if t_hi - self.scan < 16:
            return
        lo = self.scan - base                 # buf offset of first candidate
        hi = t_hi - base
        # d[i] = x[i] x*[i-4], for buf offsets lo .. hi + _SPAN
        seg = buf[lo - SPS:hi + _SPAN]
        d = seg[SPS:] * np.conj(seg[:-SPS])
        n = hi - lo
        c = np.zeros(n, np.complex64)
        e = np.zeros(n, np.float32)
        mag = np.abs(d)
        for ph in range(SPS):
            dp = d[ph::SPS]
            mp = mag[ph::SPS]
            m = len(dp) - CODE_LEN + 1
            if m <= 0:
                continue
            cp = np.correlate(dp, _P.astype(np.complex64), mode='valid')
            cs = np.concatenate(([0.0], np.cumsum(mp, dtype=np.float64)))
            ep = cs[CODE_LEN:CODE_LEN + m] - cs[:m]
            idx = ph + SPS * np.arange(m)
            ok = idx < n
            c[idx[ok]] = cp[:m][ok]
            e[idx[ok]] = ep[ok]
        ac = np.abs(c)
        with np.errstate(divide='ignore', invalid='ignore'):
            ratio = np.where(e > 0, ac / np.maximum(e, 1e-30), 0.0)
        cand = np.flatnonzero(ratio > self.thresh)
        finalize_to = n - 8
        next_scan = self.scan + max(0, finalize_to)
        if len(cand):
            groups = np.split(cand, np.flatnonzero(np.diff(cand) > 8) + 1)
            for g in groups:
                if g[-1] >= finalize_to:
                    next_scan = min(next_scan, self.scan + int(g[0]))
                    break
                k = int(g[np.argmax(ac[g])])
                self.stats['detections'] += 1
                self._candidate(out, self.scan + k, np.angle(c[k]))
        self.scan = max(self.scan, next_scan)

    def _sym_positions(self, t, nsym, phase):
        """Sample positions (absolute) of nsym symbols from sync t, tracked."""
        pos = t + SPS * np.arange(nsym)
        if nsym <= self.track_every or self.track_every <= 0:
            return pos
        buf, base = self.buf, self.base
        rot = np.exp(-1j * phase)
        start = self.track_every
        while start < nsym:
            stop = min(nsym, start + 64)
            best, best_m = 0, -1.0
            for delta in (-1, 0, 1):
                p = pos[start:stop] + delta - base
                if p[0] - SPS < 0 or p[-1] >= len(buf):
                    continue
                m = float(np.mean(np.abs(np.real(
                    buf[p] * np.conj(buf[p - SPS]) * rot))))
                if m > best_m:
                    best, best_m = delta, m
            pos[start:] += best
            start += self.track_every
        return pos

    def _bits(self, pos, phase, prev=None):
        """Hard decisions at symbol positions pos (absolute).

        prev: position of the symbol before pos[0]; each decision uses the
        actual previous position, which differs from pos - 4 by one sample
        where the timing tracker stepped.
        """
        buf, base = self.buf, self.base
        p = pos - base
        q = np.empty_like(p)
        q[0] = (p[0] - SPS) if prev is None else (prev - base)
        q[1:] = p[:-1]
        dd = buf[p] * np.conj(buf[q]) * np.exp(-1j * phase)
        return (np.real(dd) < 0).astype(np.uint8), dd

    def _candidate(self, out, t, phase):
        bits, _ = self._bits(t + SPS * np.arange(CODE_LEN), phase)
        if int(np.count_nonzero(bits != CODE_BITS)) > self.max_code_errors:
            self.stats['code_reject'] += 1
            return
        self.pending.append((t, phase))

    def _drain(self, out):
        if not self.pending:
            return
        end = self.base + len(self.buf)
        keep = []
        for t, phase in self.pending:
            need_hdr = t + SPS * (CODE_LEN + HDR_BITS)
            if need_hdr >= end:
                keep.append((t, phase))
                continue
            hb, _ = self._bits(t + SPS * np.arange(CODE_LEN,
                                                   CODE_LEN + HDR_BITS),
                               phase)
            hdr = np.packbits(hb).tobytes()
            n1, n2 = struct.unpack('!HH', hdr)
            if n1 != n2 or n1 == 0 or n1 > MAX_LEN:
                self.stats['header_reject'] += 1
                continue
            nsym = CODE_LEN + HDR_BITS + 8 * n1
            pos = self._sym_positions(t, nsym, phase)
            if pos[-1] >= end:
                keep.append((t, phase))
                continue
            bits, dd = self._bits(pos[CODE_LEN + HDR_BITS:], phase,
                                  prev=pos[CODE_LEN + HDR_BITS - 1])
            data = np.packbits(bits).tobytes()
            re = np.abs(np.real(dd))
            sig = float(np.mean(re)) ** 2
            noise = 2.0 * float(np.mean(np.imag(dd) ** 2)) + 1e-30
            snr = 10.0 * np.log10(max(2.0 * sig / noise, 1e-3))
            lvl = float(np.mean(np.abs(self.buf[pos - self.base]) ** 2))
            self.stats['frames'] += 1
            out.append({'sync': int(t), 'data': data,
                        'snr_db': round(float(snr), 2),
                        'cfo_hz': round(float(phase) * self.fs
                                        / (2 * np.pi * SPS), 1),
                        'level_db': round(float(10 * np.log10(lvl + 1e-20)),
                                          1)})
        self.pending = keep

    def _trim(self):
        if self.base is None:
            return
        end = self.base + len(self.buf)
        floor = self.scan - 2 * SPS
        if self.pending:
            oldest = min(t for t, _ in self.pending)
            if end - oldest > self.KEEP:
                self.stats['dropped_pending'] += len(
                    [p for p in self.pending if end - p[0] > self.KEEP])
                self.pending = [p for p in self.pending
                                if end - p[0] <= self.KEEP]
            if self.pending:
                floor = min(floor, min(t for t, _ in self.pending) - 2 * SPS)
        cut = floor - self.base
        if cut > 0:
            self.buf = self.buf[cut:]
            self.base += cut
