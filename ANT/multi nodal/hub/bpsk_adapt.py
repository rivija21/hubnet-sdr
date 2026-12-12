"""r7.2 link adaptation: DBPSK or pi/4-DQPSK, per member and direction.

The hub keeps one LinkAdapt for each member's uplink (it measures every burst
itself) and one for its downlink (the member reports what it measures in its
UPHDR). Both use the same rule:

  * SNR with hysteresis. DBPSK -> pi/4-DQPSK once the smoothed Es/N0 reaches
    enter_db; back below exit_db. The gap keeps a link at the threshold from
    flapping.
  * Frame loss as a guard. The SNR estimate sees noise, phase noise and level
    errors; it does not see bursty interference or a receiver that clips.
    Lost pi/4-DQPSK frames are counted (a frame whose PHY header decoded but
    whose link CRC failed); more than per_max of them sends the link back to
    DBPSK for `hold` seconds, doubled after every repeat (probing backoff).
    Only losses the SNR does not explain count: frames reported together
    with an SNR below exit_db are left out, and every change of modulation
    starts the count afresh. A member that sat through a fade does not carry its
    losses into the recovery.

Thresholds come from test_phy.py: a 322-byte pi/4-DQPSK frame is lost with
probability about 1e-6 at 18 dB, 0.2% at 16 dB and 2.4% at 15 dB, where a DBPSK
frame is still essentially never lost (it needs about 10 dB).

No GNU Radio import; no radio state. Times are seconds (the app clock).
"""

import bpsk_phy as P


class AdaptConfig(object):
    def __init__(self, **kw):
        self.mode = 'auto'          # auto | bpsk | qpsk (forced)
        self.enter_db = 18.0        # DBPSK -> pi/4-DQPSK at or above
        self.exit_db = 15.0         # pi/4-DQPSK -> DBPSK below
        self.alpha = 0.25           # SNR smoothing per measurement
        self.min_samples = 3        # measurements since the last change
        self.per_max = 0.10         # pi/4-DQPSK frame loss that forces DBPSK
        self.per_frames = 20        # frames needed before loss is trusted
        self.window = 64            # frames the loss estimate looks back over
        self.half_life = 20.0       # ... and seconds
        self.hold = 10.0            # first DBPSK hold after a loss fallback
        self.hold_max = 160.0
        self.calm = 120.0           # this long at pi/4-DQPSK resets the hold
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError('unknown adaptation parameter %s' % k)
            setattr(self, k, v)
        if self.mode not in ('auto', 'bpsk', 'qpsk'):
            raise ValueError('modulation must be auto, bpsk or qpsk')
        if self.exit_db > self.enter_db:
            raise ValueError('exit_db above enter_db')


class LinkAdapt(object):
    """Modulation state of one link direction.

    overhear: frames are counted while the link is DBPSK too. True for a
    downlink (the member hears the hub's pi/4-DQPSK frames to others: real
    evidence of how its own would fare); False for an uplink, where any
    pi/4-DQPSK frame arriving after a change to DBPSK is a leftover of a
    grant issued before it.
    """

    def __init__(self, cfg=None, now=0.0, overhear=True):
        self.cfg = cfg or AdaptConfig()
        self.overhear = overhear
        self.mod = P.MOD_QPSK if self.cfg.mode == 'qpsk' else P.MOD_BPSK
        self.snr = None
        self.last = None            # latest measurement, unsmoothed
        self.n_snr = 0
        self.ok = 0.0
        self.bad = 0.0
        self.t_frames = now
        self.hold_until = 0.0
        self.held = False           # in a loss hold; cleared when it ends
        self.hold = self.cfg.hold
        self.since = now
        self.changes = 0
        self.fallbacks = 0
        self.why = 'forced' if self.cfg.mode != 'auto' else 'start'

    # ------------------------------------------------------------- input
    def add_snr(self, db, now=None, alpha=None):
        """One SNR measurement; alpha overrides the smoothing (the downlink
        reports arrive smoothed already)."""
        if db is None:
            return
        db = float(db)
        a = self.cfg.alpha if alpha is None else alpha
        self.last = db
        self.snr = db if self.snr is None else (1 - a) * self.snr + a * db
        self.n_snr += 1

    def add_frames(self, ok, bad, now):
        """ok / bad pi/4-DQPSK frames seen on this link since the last call."""
        n = ok + bad
        if n <= 0:
            return
        c = self.cfg
        if self.last is not None and self.last < c.exit_db:
            return
        if self.mod != P.MOD_QPSK and not self.overhear:
            return
        self._age(now)
        k = (1.0 - 1.0 / c.window) ** n
        self.ok = self.ok * k + ok
        self.bad = self.bad * k + bad

    def _age(self, now):
        """Let the counts fade with time (half_life), frames or no frames."""
        dt = now - self.t_frames
        if dt > 0:
            k = 0.5 ** (dt / self.cfg.half_life)
            self.ok *= k
            self.bad *= k
            self.t_frames = now

    def loss(self, now=None):
        """Estimated pi/4-DQPSK frame loss, or None with too few frames."""
        if now is not None:
            self._age(now)
        n = self.ok + self.bad
        if n < self.cfg.per_frames:
            return None
        return self.bad / n

    # ---------------------------------------------------------- decision
    def update(self, now):
        """Re-decide; returns True when the modulation changed."""
        c = self.cfg
        if c.mode != 'auto':
            want = P.MOD_QPSK if c.mode == 'qpsk' else P.MOD_BPSK
            return self._set(want, now, 'forced')
        loss = self.loss(now)
        if self.mod == P.MOD_QPSK:
            if self.snr is not None and self.snr < c.exit_db:
                return self._set(P.MOD_BPSK, now, 'SNR %.1f dB < %.1f'
                                 % (self.snr, c.exit_db))
            if loss is not None and loss > c.per_max:
                self.fallbacks += 1
                self.hold_until = now + self.hold
                self.held = True
                why = 'lost %.0f%% of QPSK frames, DBPSK for %.0f s' % (
                    100 * loss, self.hold)
                self.hold = min(self.hold * 2, c.hold_max)
                self.ok = self.bad = 0.0
                return self._set(P.MOD_BPSK, now, why)
            if now - self.since > c.calm:
                self.hold = c.hold
            return False
        if now < self.hold_until:
            return False
        if self.held:
            # The hold is over: forget what was counted before and during
            # it (on an uplink, only frames of grants issued before the
            # fallback) and try again.
            self.held = False
            self.ok = self.bad = 0.0
            loss = None
        if self.snr is None or self.snr < c.enter_db \
                or self.n_snr < c.min_samples:
            return False
        if loss is not None and loss > c.per_max / 2:
            return False
        return self._set(P.MOD_QPSK, now, 'SNR %.1f dB >= %.1f'
                         % (self.snr, c.enter_db))

    def _set(self, mod, now, why, keep=False):
        if mod == self.mod:
            return False
        if not keep:
            self.ok = self.bad = 0.0
        self.mod = mod
        self.why = why
        self.since = now
        self.n_snr = 0
        self.changes += 1
        return True

    def state(self):
        loss = self.loss()
        return {'mod': P.MOD_NAME[self.mod],
                'snr': None if self.snr is None else round(self.snr, 1),
                'loss': None if loss is None else round(loss, 3),
                'changes': self.changes, 'fallbacks': self.fallbacks,
                'why': self.why}
