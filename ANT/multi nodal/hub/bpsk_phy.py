"""DBPSK / pi/4-DQPSK burst modem for r7.2, in numpy - no GNU Radio import.

The r5.4 receive chain (FLL, symbol sync, Costas loop) needs a continuous
carrier to stay locked. On the r7 uplink several members take turns in short
bursts, each with its own carrier offset, timing phase and level, so this
module replaces both ends of the data path with a modem that acquires on every
frame:

  * Modulator / StreamModulator: (bytes, modulation) segments -> complex
    samples. Root-raised cosine, alpha 0.35, 4 samples per symbol, 250 ksym/s
    at 1 MS/s.
  * Receiver: matched-filtered samples -> (sync index, link frame, payload
    modulation, SNR, CFO). Differential detection: d[t] = x[t] x*[t-4]
    carries the data as a phase step and the carrier offset as a constant
    rotation, so there is no loop to pull in and a frame can be decoded from
    its first symbol.

r7.2: two modulations, one phase accumulator
--------------------------------------------
Every symbol is a phase STEP in units of pi/4 from the symbol before it:

    DBPSK        1 bit / symbol    bit b      -> step 4b      (0 or pi)
    pi/4-DQPSK   2 bits / symbol   dibit a,b  -> step 1, 3, 7, 5 for
                                                 00, 01, 10, 11 (Gray)

A pi/4-DQPSK step is always an odd multiple of pi/4: the signal never
passes through zero (lower envelope swing into the PA than plain QPSK) and
the receiver decides on the QUADRANT of d[t]: first bit = Im < 0, second
bit = Re < 0. The phase carries straight on across segments, so DBPSK and
pi/4-DQPSK symbols mix freely in one frame or one continuous downlink.

PHY frame (r7.2):

    [ access code 8 B, DBPSK ][ hdr 2 B ][ hdr 2 B, DBPSK ][ link frame, MOD ]

    hdr = mod (2 bits, 0 = DBPSK, 1 = pi/4-DQPSK) << 14 | length (14 bits),
    sent twice and checked equal. Detection, sync and the header are always
    DBPSK: only the payload changes, so every receiver finds every frame and
    learns how to read it.

The sync index of a frame is the sample index at which its first access-code
symbol peaks. It is the only timing quantity the MAC uses (SPEC_r7 3.3).

Airtime is counted in BPSK byte-equivalents of 32 samples (SAMPLES_PER_BYTE):
a pi/4-DQPSK payload byte costs half of one.
"""

import struct

import numpy as np

SPS = 4
ALPHA = 0.35
NTAPS = 11 * SPS + 1                 # 45; GNU Radio rounds 11*sps up to odd
DELAY = (NTAPS - 1) // 2             # 22 samples, peak of an isolated pulse
SAMPLES_PER_BYTE = 8 * SPS           # 32: the airtime unit (one DBPSK byte)
TX_PEAK = 0.7                        # target 99.9th-percentile amplitude

MOD_BPSK, MOD_QPSK = 0, 1
MOD_NAME = {MOD_BPSK: 'BPSK', MOD_QPSK: 'QPSK'}
BITS_PER_SYM = {MOD_BPSK: 1, MOD_QPSK: 2}

ACCESS_CODE = ('1010110011011101101001001110001011110010100011000010000011111100')
CODE_BITS = np.array([int(c) for c in ACCESS_CODE], dtype=np.uint8)
CODE_BYTES = np.packbits(CODE_BITS).tobytes()
CODE_LEN = len(CODE_BITS)            # 64
HDR_BITS = 32                        # two copies of the 16-bit mod|length
PHY_OVERHEAD = len(CODE_BYTES) + 4   # 12 bytes in front of every link frame
FILL = bytes([0xC0, 0xAF])           # r5.4 preamble / filler pattern
MAX_LEN = 1200                       # longest link frame the receiver accepts
LEN_MASK = 0x3FFF
START_PHASE = 4                      # bursts start at phase pi (r7 waveform)


def spb(mod):
    """Samples per payload byte: 32 (DBPSK) or 16 (pi/4-DQPSK)."""
    return 8 * SPS // BITS_PER_SYM[mod]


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
_PHASORS = np.exp(1j * np.pi * np.arange(8) / 4.0).astype(np.complex64)
_QSTEP = np.array([1, 3, 7, 5], dtype=np.int64)     # dibit 00, 01, 10, 11


# ---------------------------------------------------------------- framing
def _segs(data):
    """Bytes (DBPSK) or a list of (bytes, mod) segments."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        return [(bytes(data), MOD_BPSK)]
    return [(bytes(b), int(m)) for b, m in data]


def phy_header(n, mod=MOD_BPSK):
    if n > MAX_LEN or n <= 0:
        raise ValueError('link frame length %d out of range' % n)
    v = (int(mod) << 14) | n
    return CODE_BYTES + struct.pack('!HH', v, v)


def phy_segs(link, mod=MOD_BPSK):
    """One PHY frame as segments: DBPSK code and header, payload in mod.

    A pi/4-DQPSK payload of odd length is followed by one pi/4-DQPSK filler
    byte (16 samples), so that every frame ends on a 32-sample boundary and
    its airtime is a whole number of byte-equivalents (airtime()).
    """
    segs = [(phy_header(len(link), mod), MOD_BPSK), (bytes(link), int(mod))]
    if mod == MOD_QPSK and len(link) % 2:
        segs.append((FILL[:1], MOD_QPSK))
    return segs


def phy_frame(link):
    """A DBPSK PHY frame as bytes (r7 layout; header mod field = 0)."""
    return phy_header(len(link), MOD_BPSK) + bytes(link)


def fill(n):
    """n bytes of the filler pattern."""
    return (FILL * (n // 2 + 1))[:n]


def frame_bytes(link_len):
    """On-air bytes of one DBPSK frame, PHY header included (no pad)."""
    return PHY_OVERHEAD + link_len


def airtime(link_len, mod=MOD_BPSK):
    """Byte-equivalents (32 samples) of one frame, PHY header included."""
    return PHY_OVERHEAD + -(-link_len * spb(mod) // SAMPLES_PER_BYTE)


def frame_samples(link_len, mod=MOD_BPSK):
    """Samples of one frame (phy_segs), PHY header included, no pad."""
    return airtime(link_len, mod) * SAMPLES_PER_BYTE


def segs_samples(segs):
    return sum(len(b) * spb(m) for b, m in _segs(segs))


# ------------------------------------------------- error-rate model (theory)
def _log_i0(z):
    z = np.asarray(z, np.float64)
    small = np.log(np.i0(np.minimum(z, 30.0)))
    zz = np.maximum(z, 1.0)
    big = zz - 0.5 * np.log(2 * np.pi * zz) + np.log1p(
        1 / (8 * zz) + 9 / (128 * zz * zz))
    return np.where(z < 30.0, small, big)


def _marcum_q1(a, b):
    x = np.linspace(b, b + 14.0, 2801)
    f = x * np.exp(-(x * x + a * a) / 2.0 + _log_i0(a * x))
    return float(np.sum((f[1:] + f[:-1]) * 0.5 * np.diff(x)))


def ber(es_n0_db, mod=MOD_BPSK):
    """Bit error rate of differential detection in AWGN, at Es/N0 in dB.

    DBPSK: 0.5 exp(-Es/N0). pi/4-DQPSK, Gray mapped (Eb = Es/2):
    Q1(a, b) - 0.5 I0(ab) exp(-(a^2 + b^2)/2), a, b = sqrt(2 Eb/N0 (1 -+
    1/sqrt 2)) (Proakis). test_phy checks the modem against both.
    """
    g = 10.0 ** (es_n0_db / 10.0)
    if mod == MOD_BPSK:
        return 0.5 * float(np.exp(-g))
    gb = g / 2.0
    a = np.sqrt(2 * gb * (1 - 1 / np.sqrt(2)))
    b = np.sqrt(2 * gb * (1 + 1 / np.sqrt(2)))
    pb = _marcum_q1(a, b) - 0.5 * float(np.exp(_log_i0(a * b)
                                               - (a * a + b * b) / 2))
    return min(0.5, max(0.0, pb))


def frame_loss(es_n0_db, link_len, mod=MOD_BPSK):
    """Probability that one frame is lost (any payload or header bit wrong).

    The access code tolerates 4 errors and is ignored here.
    """
    ok = (1 - ber(es_n0_db, MOD_BPSK)) ** HDR_BITS \
        * (1 - ber(es_n0_db, mod)) ** (8 * link_len)
    return 1.0 - ok


def burst_layout(frames, preamble, pad=2, post=2):
    """Segments of a burst and the SAMPLE offset of every frame's code.

    frames: link frames, each bytes (DBPSK) or (bytes, mod). The preamble,
    pads and postamble are DBPSK filler. Returns (segs, [sample offsets]).
    """
    segs = [(fill(preamble), MOD_BPSK)]
    offs = []
    at = preamble * SAMPLES_PER_BYTE
    for i, fr in enumerate(frames):
        link, mod = (fr, MOD_BPSK) if isinstance(fr, (bytes, bytearray)) \
            else (bytes(fr[0]), int(fr[1]))
        if i:
            segs.append((fill(pad), MOD_BPSK))
            at += pad * SAMPLES_PER_BYTE
        offs.append(at)
        segs.extend(phy_segs(link, mod))
        at += frame_samples(len(link), mod)
    if post:
        segs.append((fill(post), MOD_BPSK))
    return segs, offs


def burst_samples(nsamples):
    """Samples a burst of nsamples (symbol part) occupies, tails included."""
    return nsamples + NTAPS - 1


# -------------------------------------------------------------- modulator
def _steps(data, mod):
    bits = np.unpackbits(np.frombuffer(bytes(data), dtype=np.uint8))
    if mod == MOD_BPSK:
        return bits.astype(np.int64) * 4
    pairs = bits.reshape(-1, 2).astype(np.int64)
    return _QSTEP[pairs[:, 0] * 2 + pairs[:, 1]]


def _symbols(segs, state):
    parts = [_steps(b, m) for b, m in _segs(segs) if len(b)]
    if not parts:
        return np.zeros(0, np.complex64), state
    k = (state + np.cumsum(np.concatenate(parts))) % 8
    return _PHASORS[k], int(k[-1])


def _shape(sym):
    z = np.zeros(len(sym) * SPS, np.complex64)
    z[::SPS] = sym
    return (np.convolve(z.real, TX_TAPS)
            + 1j * np.convolve(z.imag, TX_TAPS)).astype(np.complex64)


class Modulator(object):
    """Bursts: segments -> one complete waveform, tails included.

    Symbol s of the burst peaks at sample 4*s + DELAY of the returned array,
    so a frame whose code starts at sample offset o has its sync index at
    start + o + DELAY.
    """

    @staticmethod
    def burst(segs):
        sym, _ = _symbols(segs, START_PHASE)
        return _shape(sym)


class StreamModulator(object):
    """Continuous carrier: push segments, get exactly their samples back.

    The pulse tails that spill past the end of one push are added to the start
    of the next, and the phase carries over, so the output is one unbroken
    waveform however it is cut.
    """

    def __init__(self):
        self.state = START_PHASE
        self.tail = np.zeros(NTAPS - 1, np.complex64)

    def push(self, segs):
        sym, self.state = _symbols(segs, self.state)
        n = len(sym) * SPS
        if n == 0:
            return np.zeros(0, np.complex64)
        y = _shape(sym)
        y[:NTAPS - 1] += self.tail
        self.tail = y[n:].copy()
        return y[:n]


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
_PAY = CODE_LEN + HDR_BITS                            # first payload symbol


def decide(dd, mod):
    """Hard decisions from CFO-corrected differential products."""
    if mod == MOD_BPSK:
        return (np.real(dd) < 0).astype(np.uint8)
    bits = np.empty(2 * len(dd), np.uint8)
    bits[0::2] = np.imag(dd) < 0
    bits[1::2] = np.real(dd) < 0
    return bits


class Receiver(object):
    """Frame detector and decoder on a matched-filtered sample stream.

    process(x, i0) takes contiguous blocks (x[0] has absolute index i0) and
    returns a list of dicts: sync (absolute index), data (link frame bytes),
    mod (payload modulation), snr_db, cfo_hz, level_db. A frame is reported
    once all of its samples have arrived, so it may come out one block after
    it started.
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
        self.stats = dict(detections=0, frames=0, frames_qpsk=0,
                          code_reject=0, header_reject=0, dropped_pending=0,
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

    def _sym_positions(self, t, nsym, phase, mod=MOD_BPSK):
        """Sample positions (absolute) of nsym symbols from sync t, tracked.

        The tracker compares the sample before, on and after the current
        timing in windows of 64 symbols every track_every symbols; in a
        pi/4-DQPSK payload the metric is |Re| + |Im| of the corrected
        differential product (both axes carry data).
        """
        pos = t + SPS * np.arange(nsym)
        if nsym <= self.track_every or self.track_every <= 0:
            return pos
        buf, base = self.buf, self.base
        rot = np.exp(-1j * phase)
        start = self.track_every
        while start < nsym:
            stop = min(nsym, start + 64)
            q = mod == MOD_QPSK and start >= _PAY
            best, best_m = 0, -1.0
            for delta in (-1, 0, 1):
                p = pos[start:stop] + delta - base
                if p[0] - SPS < 0 or p[-1] >= len(buf):
                    continue
                dd = buf[p] * np.conj(buf[p - SPS]) * rot
                m = float(np.mean(np.abs(np.real(dd))
                                  + (np.abs(np.imag(dd)) if q else 0.0)))
                if m > best_m:
                    best, best_m = delta, m
            pos[start:] += best
            start += self.track_every
        return pos

    def _diff(self, pos, phase, prev=None):
        """CFO-corrected differential products at symbol positions pos.

        prev: position of the symbol before pos[0]; each product uses the
        actual previous position, which differs from pos - 4 by one sample
        where the timing tracker stepped.
        """
        buf, base = self.buf, self.base
        p = pos - base
        q = np.empty_like(p)
        q[0] = (p[0] - SPS) if prev is None else (prev - base)
        q[1:] = p[:-1]
        return buf[p] * np.conj(buf[q]) * np.exp(-1j * phase)

    def _bits(self, pos, phase, prev=None, mod=MOD_BPSK):
        dd = self._diff(pos, phase, prev)
        return decide(dd, mod), dd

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
            need_hdr = t + SPS * _PAY
            if need_hdr >= end:
                keep.append((t, phase))
                continue
            hb, _ = self._bits(t + SPS * np.arange(CODE_LEN, _PAY), phase)
            v1, v2 = struct.unpack('!HH', np.packbits(hb).tobytes())
            mod, n1 = v1 >> 14, v1 & LEN_MASK
            if v1 != v2 or mod not in BITS_PER_SYM or n1 == 0 \
                    or n1 > MAX_LEN:
                self.stats['header_reject'] += 1
                continue
            nsym = _PAY + 8 * n1 // BITS_PER_SYM[mod]
            pos = self._sym_positions(t, nsym, phase, mod)
            if pos[-1] >= end:
                keep.append((t, phase))
                continue
            bits, dd = self._bits(pos[_PAY:], phase, prev=pos[_PAY - 1],
                                  mod=mod)
            data = np.packbits(bits).tobytes()
            if mod == MOD_QPSK:
                # Rotate every product onto the positive real axis by its
                # decided step (an odd multiple of pi/4), then measure.
                ideal = (np.sign(np.real(dd)) + 1j * np.sign(np.imag(dd))) \
                    / np.sqrt(2.0)
                z = dd * np.conj(ideal)
                self.stats['frames_qpsk'] += 1
            else:
                z = dd * np.sign(np.real(dd))
            sig = float(np.mean(np.real(z))) ** 2
            noise = 2.0 * float(np.mean(np.imag(z) ** 2)) + 1e-30
            snr = 10.0 * np.log10(max(2.0 * sig / noise, 1e-3))
            lvl = float(np.mean(np.abs(self.buf[pos - self.base]) ** 2))
            self.stats['frames'] += 1
            out.append({'sync': int(t), 'data': data, 'mod': int(mod),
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
