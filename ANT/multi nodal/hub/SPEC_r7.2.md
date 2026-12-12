# r7.2 — π/4-DQPSK and adaptive modulation · specification (delta to r7.1)

Status: **matches the code in this directory** (`REVISION = 'r7.2-qpsk'`).
This document covers only what changed against [SPEC_r7.1.md](SPEC_r7.1.md)
and [SPEC_r7.md](SPEC_r7.md). Everything not mentioned here is unchanged:

- election, ranging, contention, relay;
- the pairwise link and Noise KK sessions;
- the group channel, the game and the app.

Every number is either a default in the code or a result from the test suites
(§10). **Nothing has been run on the E200s.**

---

## 1. What r7.2 adds

| Feature | Where | Summary |
|---|---|---|
| π/4-DQPSK | `bpsk_phy.py` | 2 bits per symbol, 500 kb/s at 250 kBd. Same pulse, sample rate, access code and receiver structure as DBPSK |
| Mixed modulation | `bpsk_phy.py` | each frame says its payload modulation in the PHY header; DBPSK and π/4-DQPSK frames mix freely in one burst or one continuous downlink |
| Adaptive per link | `bpsk_adapt.py`, `bpsk_mac.py` | the hub picks DBPSK or π/4-DQPSK for every member, separately for its uplink and its downlink, from measured SNR plus a frame-loss guard |
| Control stays robust | `bpsk_mac.py` | MAP, UPHDR, ranging and contention bursts, and every PHY header, are always DBPSK |
| Telemetry | `bpsk_mac.py`, `bpsk_app.py`, `ui/` | modulation and SNR per link in the MAC panel, `/mac`, `/api/stats` |

A weak node keeps working at DBPSK while the others run at twice the rate.

## 2. Compatibility

| Item | r7.1 | r7.2 |
|---|---|---|
| Link frame version (byte 1, high nibble) | 3 | **4** |
| PHY header | `len`, `len` | **`mod<<14 \| len`** twice (a DBPSK frame is bit-identical to r7.1) |
| MAP | v1 | **v2** (§4.1) |
| UPHDR | v1, 16 B | **v2, 21 B** (§4.2) |
| Link frames, group frames, app envelope, Noise KK | — | unchanged |

An r7.1 node rejects every r7.2 frame (link version), and the reverse is also
true. Upgrade every node. `WIRE_COMPAT = 'r7.2'`.

---

## 3. PHY (`bpsk_phy.py`)

### 3.1 One phase accumulator, two modulations

Every symbol is a phase **step** from the symbol before it, in units of π/4:

| Modulation | Bits per symbol | Step |
|---|---|---|
| DBPSK | 1 | bit b → 4b (0 or π); identical to r7 |
| π/4-DQPSK | 2 (MSB first) | dibit 00 → 1, 01 → 3, 11 → 5, 10 → 7 (Gray) |

Bursts start at phase π (k = 4), which is r7's first DBPSK state. The phase
carries straight across segments and across `StreamModulator.push()` calls,
so the downlink is one unbroken waveform whatever the mix. A π/4-DQPSK step is
always an odd multiple of π/4, so the signal never passes through zero. Its
99.9th-percentile peak is 0.65, against 0.71 for DBPSK at the same average
power.

| Item | DBPSK | π/4-DQPSK |
|---|---|---|
| Samples per payload byte | 32 | 16 |
| Payload rate | 250 kb/s | 500 kb/s |
| Pulse, f_s, sps, TX level | unchanged | unchanged |

### 3.2 PHY frame

```
[ access code 8 B, DBPSK ][ hdr 2 B ][ hdr 2 B ] DBPSK [ link frame, mod ][ 1 filler byte if mod = QPSK and len odd ]
hdr = mod (2 bits: 0 DBPSK, 1 π/4-DQPSK, 2–3 refused) << 14 | len (14 bits, 1..1200)
```

Detection, sync and the header are always DBPSK, so every receiver finds every
frame and learns how to read its payload.

The filler byte keeps every frame a whole number of 32-sample units. Airtime
is still counted in **byte-equivalents** (32 samples):

    airtime(len, mod) = 12 + ceil(len · spb(mod) / 32)      spb = 32 or 16
    MAC frame cost    = airtime + 2 (pad)

| Frame | DBPSK | π/4-DQPSK |
|---|---|---|
| Full data frame (308 link bytes: 256-byte fragment, sealed) | 322 B-eq = 10.3 ms | **168 B-eq = 5.4 ms** |
| UPHDR (always DBPSK) | 48 B-eq = 1.5 ms | — |

### 3.3 Receiver

The steps are the same as SPEC_r7 §3.4, with these changes:

1. **Header:** gives `mod` and `len`. Both copies must agree, `mod` must be 0 or 1, and `len` must be 1–1200. The number of symbols is `64 + 32 + 8·len / bits_per_symbol(mod)`.
2. **Decisions:**
   - DBPSK: `Re(d̃) < 0`.
   - π/4-DQPSK: first bit `Im(d̃) < 0`, second bit `Re(d̃) < 0`, where `d̃` is the CFO-corrected differential product.
3. **Timing tracker:** the metric is `mean(|Re d̃| + |Im d̃|)` inside a π/4-DQPSK payload, since both axes carry data. Elsewhere it is `|Re d̃|`.
4. **SNR:** each product is rotated by its decided step onto the real axis, then `2·mean(Re)² / (2·mean(Im²))`. The estimator is the same for both modulations, so a DBPSK frame predicts how π/4-DQPSK would fare.
5. **Output:** `{sync, data, mod, snr_db, cfo_hz, level_db}`. `stats['frames_qpsk']` is new.

`bpsk_phy.ber(es_n0_db, mod)` and `frame_loss(es_n0_db, len, mod)` give the
theoretical error rates of differential detection:

- DBPSK: ½·e^(−Es/N0).
- π/4-DQPSK, Gray: Q₁(a,b) − ½·I₀(ab)·e^(−(a²+b²)/2), with a, b = √(Es/N0 · (1 ∓ 1/√2)).

`test_phy.py` checks the real modem against them.

| Measured (`test_phy.py`) | |
|---|---|
| r7 DBPSK waveform | identical to r7.1 (max difference 7·10⁻¹⁷) |
| Mixed burst, 12 frames, 25 dB | 12/12, `mod` read correctly, sync index exact for both |
| π/4-DQPSK 322-byte frames, Es/N0 17 / 15 / 14 / 13 dB | 60 / 58 / 49 / 21 of 60 (theory 60.0 / 58.6 / 50.2 / 24.5) |
| SNR estimate, π/4-DQPSK, 13–17 dB | within 0.1 dB |
| CFO ±20 kHz, π/4-DQPSK | 10/10 |
| 1200-byte π/4-DQPSK frames, clock +50 / −50 / +100 ppm | 4/4 each |
| Continuous downlink, alternating modulation, odd and even lengths, 3000-sample blocks | 16/16, sync exact |
| DBPSK checks from r7 | all unchanged |
| Speed | ~10 MS/s, 10× real time |

π/4-DQPSK loses a 322-byte frame with probability about 10⁻⁶ at 18 dB,
0.2 % at 16 dB, 2.4 % at 15 dB and 16 % at 14 dB. DBPSK needs about 10 dB for
the same.

---

## 4. Formats

### 4.1 MAP v2

Same as SPEC_r7 §5.2, with these changes:

| Field | r7.2 |
|---|---|
| byte 0 | MAP version **2** |
| grant, byte 1 | `kind (bits 0–5) \| mod << 6` |
| feedback entry | **7 B**: addr, flags, rseq, timing error (int24), **uplink SNR** (u8, quarter dB, 0 = unknown) |
| feedback flags | + bit 4 `FB_UL_QPSK`, bit 5 `FB_DL_QPSK` (this member's current modulations) |

- **Grant `mod`:** the modulation of the payload frames in that burst. Data, ACK and maintenance grants carry the member's uplink modulation. Contention minislots and the ranging window carry 0. A member that receives a modulation it does not know (2 or 3) sends DBPSK. The slot is sized in byte-equivalents, so DBPSK frames still fit.
- **Feedback entry for a changed member:** when a member's modulation changes, the hub queues a feedback entry for it even if the member did not transmit, so the member learns of the change at the next MAP.
- **Size:** at most about 1020 B with 254 members, 48 grants and 48 feedback entries (under the 1200 limit).

### 4.2 UPHDR v2 (21 B, on air 48 B)

| Bytes | Field |
|---|---|
| 0 | version **2** |
| 1–15 | as SPEC_r7 §5.3 (backlog is counted at the member's current uplink modulation) |
| 16 | **downlink SNR**: the member's smoothed Es/N0 of everything it hears, quarter dB, 0 = none |
| 17–18 | **π/4-DQPSK frames decoded** on the downlink, cumulative, wraps at 2¹⁶ |
| 19–20 | **π/4-DQPSK frames lost** on the downlink, cumulative, wraps at 2¹⁶ |

A frame counts as lost when its PHY header decoded but its link CRC failed.

The hub takes the difference from the last report. If the difference is
2¹⁵ or more, it treats the report as a restart and ignores it. Cumulative
counters make a lost UPHDR cost nothing.

---

## 5. Adaptation

### 5.1 Who decides what

| Link | Measured by | Decided by | Signalled by |
|---|---|---|---|
| Member *m* → hub | hub: SNR of each of *m*'s UPHDRs; π/4-DQPSK frames decoded/lost in *m*'s granted slots | hub (`members[m].ul`) | `mod` in *m*'s grants |
| Hub → member *m* (unicast) | *m*: smoothed SNR and π/4-DQPSK counts, reported in each UPHDR | hub (`members[m].dl`) | PHY header of each frame |
| Hub → everyone (broadcast: group frames, GONE) | — | hub | π/4-DQPSK only if **every** member's downlink is π/4-DQPSK, else DBPSK |
| MAP, UPHDR, ranging, contention | — | fixed | always DBPSK |

- **Relays:** a relayed frame (A → hub → B) goes up at A's uplink modulation and down at B's downlink modulation (or the broadcast one). The relay queue is re-costed when a frame leaves it: if B's link has changed, the frame goes out at the new modulation, and only if it fits before the next MAP.
- **Hub's own frames:** costed per destination when the app is asked for them (`mac_pull(..., cost=_dl_cost)`).
- **Member SNR smoothing:** the member smooths its downlink SNR per frame. It is quick to believe a drop (α = 0.3 when the new value is more than 2 dB lower) and slow to believe a recovery (α = 0.1). The hub uses the reported value as it is.

### 5.2 The rule (`bpsk_adapt.LinkAdapt`, one per member and direction)

```
DBPSK → π/4-DQPSK  when  smoothed SNR ≥ enter (18 dB)
                    and  ≥ 3 measurements since the last change
                    and  not in a loss hold
                    and  π/4-DQPSK loss (if ≥ 20 frames counted) ≤ 5 %
π/4-DQPSK → DBPSK  when  smoothed SNR < exit (15 dB)                     (SNR exit)
                    or   π/4-DQPSK loss > 10 % over ≥ 20 frames         (loss exit)
```

**SNR smoothing.** The uplink uses an EWMA with α = 0.25 per measurement. The
downlink uses the member's report directly. The 3 dB gap between enter and
exit stops a link at the threshold from flapping.

**Loss guard.** It catches what the SNR estimate cannot see, such as bursty
interference or a clipping receiver.

- **Window:** about 64 frames, also halving every 20 s of time.
- **Losses the SNR explains are not counted:** frames reported together with an SNR below exit are ignored, and every change of modulation empties the window. A member that sat through a fade therefore does not carry those losses into the recovery.
- **Uplink only:** π/4-DQPSK frames that arrive after a change to DBPSK are not counted. They are leftovers of grants issued before the change.
- **Downlink:** counts every π/4-DQPSK frame the member hears, including frames to others. That is real evidence of how its own frames would fare, so it can block an entry.

**Loss exit and hold.** A loss exit holds the link at DBPSK for 10 s, then
probes π/4-DQPSK again with an empty window. Each further loss exit doubles
the hold, up to 160 s. 120 s at π/4-DQPSK without a loss exit resets the hold
to 10 s.

**When decisions are made.** The hub re-decides every link once per MAP
(`_adapt_all`, every 200 ms).

**Modes.** `modulation = auto | bpsk | qpsk`. A forced mode ignores SNR and
loss. Only the hub's setting matters.

### 5.3 Member

- Sends each granted burst's payload at the grant's `mod`: UPHDR first in DBPSK, then the frames.
- Counts its π/4-DQPSK downlink frames decoded and lost, and smooths its downlink SNR. It reports all three in every UPHDR.
- Takes its current modulations (`ul_mod`, `dl_mod`) and its uplink SNR **only from MAP feedback**, not from grants. Grants arrive `L` cycles late and would briefly undo a newer change.
- Counts the backlog it reports at `ul_mod`.
- Resets all three to DBPSK / unknown when it follows a new hub.

### 5.4 Scheduling

The bulk deficit round-robin hands out whole data frames at each member's
uplink modulation: 322 B-eq for DBPSK, 168 B-eq for π/4-DQPSK. Everything
else (slot length, guard, contention, ranging window, relay limit) is
unchanged, in byte-equivalents.

---

## 6. App and link (`bpsk_app.py`, `bpsk_link.py`)

- `mac_pull(budget, now, max_frames=None, cost=None)` and `mac_backlog(now, cost=None)` take `cost(link_len, dst)`. When no cost is given, DBPSK is used (old callers and tests keep working).
- `LinkState.pull()` calls `fits(len, dst)`, and `backlog()` calls `cost(len, dst)`. The group channel's callbacks stay one-argument: all its frames are broadcast.
- `/mac` shows each member's up/down modulation, SNR, the reason for its last change and its π/4-DQPSK loss. A member's `/mac` shows its own link. `/api/stats` → `mac` carries the same.
- The `mac_mod` event is logged as `[radio] link to the hub: up …, down …`.

## 7. Simulators

**Frame simulator** (`bpsk_mac_sim.py`)

- **SNR:** every link has an Es/N0, `snr_db` (default 25) or per pair `snr[(tx, rx)]`.
- **Errors:** each frame is corrupted with the probability `frame_loss` gives for its length and modulation, which `test_phy` checks against the real modem.
- **Corrupted frames:** they reach the MAC with a bad CRC, as on the radio, so the loss guard sees them.
- **Reported SNR:** the true SNR plus 0.3 dB of Gaussian jitter.
- **Extra loss:** `mod_loss[(tx, rx, mod)]` adds loss for one modulation only, an impairment the SNR does not show.
- **Airtime:** taken from the TX items' segments and per-frame modulation.

**Offline demo** (`bpsk_offline_demo.py`) adds these options:

- `--snr-db`: the SNR of every link.
- `--weak ADDR:DB`: one node at a lower SNR.
- `--fade ADDR`: that node's SNR swings between 11 and 27 dB over 60 s.
- `--modulation`: force a mode.

**Sample simulator:** unchanged; it runs the real modem.

## 8. UI

- **MAC panel:**
  - *modulation*: on a member, `↑ QPSK 25.0 · ↓ QPSK 25.0 dB`; on the hub, `broadcast QPSK`.
  - *π/4-DQPSK tx / rx / lost*.
- **Hub's member table:** SNR ↑/↓ and Q/B badges per direction. Hovering a row shows the reason and the loss.
- **Elsewhere:** the signal pane shows a badge, and the subtitle and the capacity line follow the link.

`python3 ui/build.py d` rebuilds `chat_ui.html`.

## 9. Configuration

| Setting | Default | Where |
|---|---|---|
| `modulation` | `auto` | `MacConfig`; env `BPSK_MODULATION=auto\|bpsk\|qpsk`; `bpsk_zmq_node.py --modulation`; demo `--modulation` |
| `qpsk_enter_db` / `qpsk_exit_db` | 18 / 15 | `MacConfig`; env `BPSK_QPSK_DB=enter,exit` |
| loss limit / window / per-frames | 10 % / 64 frames, 20 s half-life / 20 | `bpsk_adapt.AdaptConfig` |
| hold | 10 s, doubling to 160 s, reset after 120 s calm | `AdaptConfig` |

The GNU Radio flowgraph (`bpsk_mac_pluto.grc` / `.py`) is unchanged. The
block reads the environment, and its start-up line names the mode and the
thresholds.

## 10. Security notes

- **Nothing new is secret.** Modulation is not a security property, and payloads are sealed exactly as before.
- **MAC control is still unauthenticated** (SPEC_r7 §11.3). A node that can forge a UPHDR can now also lie about a member's downlink SNR or counters:
  - forcing that member's downlink to π/4-DQPSK, where it loses frames (ARQ and group repair still deliver), or
  - holding the broadcast at DBPSK.

  It could already do worse, for example by jamming. Authenticating MAC control remains future work.

---

## 11. Measured

| Test | DBPSK (r7.1, or r7.2 with `modulation=bpsk`) | r7.2 adaptive |
|---|---|---|
| Member → member, steady goodput, 3 / 8 / 16 nodes (`test_mac`) | 155 / 160 / 158 kb/s | **320 / 291 / 300 kb/s** |
| Same pair, 3 nodes, `modulation=bpsk` vs `auto` (`test_r72`) | 160 kb/s | **320 kb/s (2.00×)** |
| Hub → member, same | 173 kb/s | **369 kb/s (2.14×)** |
| 6 transfers at once, aggregate | ~150 kb/s | **251 kb/s** |
| Group file, 300 kB to 3 receivers, no loss | 146 kb/s | **242 kb/s** |
| Group file, 60 kB to 5 receivers, 5 % loss | 46–89 kb/s | 53 kb/s |
| Chat, member → member, median | 0.50 s | 0.50 s (cycle-bound) |
| All links π/4-DQPSK after joining, 25 dB | — | 0.9 s |
| One member at 13 dB | — | it stays DBPSK both ways; the others are π/4-DQPSK; broadcast DBPSK until it leaves; 0 of its DBPSK frames lost |
| Downlink fades to 13.5 dB mid-transfer | — | DBPSK 0.3–1.4 s later; π/4-DQPSK again 0.4 s after recovery; 300 kB file intact |
| 30 % π/4-DQPSK loss at 25 dB (loss guard) | — | DBPSK after 1.3 s; probes after 10 s, fails, hold 20 → 40 s; 1.5 MB intact |
| 16.5 dB (between thresholds), jitter 0.6 dB | — | 0 changes in 40 s, both from DBPSK and from π/4-DQPSK |
| Hub killed | — | new hub, links π/4-DQPSK again 0.7 s after rejoining |
| MAP slips (frames crossing a MAP boundary) | — | 0 in every test |
| Sample simulator, real modem; members at 29 dB and one at 15.5 dB | — | 29 dB: π/4-DQPSK both ways; 15.5 dB: DBPSK; reported downlink SNR within 0.1 dB of the hub's uplink figure; 60 kB strong → strong 2.9 s; 442 + 276 π/4-DQPSK frames, 0 lost |
| GNU Radio 3.10.9 over ZMQ, real node block | — | both members π/4-DQPSK at ~33 dB; 25 kB file 2.0 s; group file and failover as r7.1; 1 of ~114 π/4-DQPSK frames lost (a ZMQ stream underflow) |
| Generated Qt flowgraph over ZMQ, headless | — | elected; member π/4-DQPSK both ways; start-up line shows the mode |
| Browser, 3 live nodes | — | MAC panel shows π/4-DQPSK on every page, hub table 4 Q badges; all r7.1 UI checks pass |

### 11.1 Suites

| Suite | New or changed in r7.2 |
|---|---|
| `test_phy.py` | π/4-DQPSK: mixed bursts, AWGN against theory, CFO, clock offset, mixed continuous downlink, odd lengths, r7 waveform identity |
| `test_r72.py` | **new**: MAP/UPHDR v2, the LinkAdapt rule, all-QPSK network, DBPSK vs adaptive goodput, weak member, fade and recovery, loss guard and hold backoff, hysteresis, forced mode, failover, relay re-costing, and one check per review finding (leftover uplink frames, attribution after a contention burst, one event per change, unknown grant modulation) |
| `test_mac.py` | thresholds raised for π/4-DQPSK (the frame simulator now runs at 25 dB) |
| `test_r7_samples.py` | + adaptive modulation through the real modem, a strong and a weak member |
| `test_zmq_gnuradio.py` | + π/4-DQPSK through the GNU Radio block |
| `test_ui_browser.py` | + modulation shown in the MAC panel |

Every other r7 and r7.1 suite passes unchanged, on both crypto backends.

### 11.2 Not verified

- Anything on the E200s, in particular these effects on π/4-DQPSK:
  - the real phase noise;
  - IQ imbalance;
  - PA compression.

  The SNR estimate includes all of them as noise, and the loss guard catches what it misses.
- GNU Radio 3.10.12.

## 12. Hooks for later

- **Higher orders.** The phase accumulator extends to π/8-D8PSK (steps in π/8) with no MAC change: grant `mod` has room for 2 more values and the header for 2.
- **Per-grant contention modulation.** Contention minislots are DBPSK. A member already known to be good could use π/4-DQPSK there.
- **FEC** would lower both thresholds by several dB.
- **Authenticated MAC control** (§10).
