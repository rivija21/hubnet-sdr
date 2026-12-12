# BPSK Net Terminal · `r7.2-qpsk`

r7.2 keeps everything r7.1 does (the elected hub, TDMA uplink, end-to-end
encrypted chat, *Everyone*, Snakes & Ladders, files, voice notes) and adds:

- **π/4-DQPSK**: 2 bits per symbol, 500 kb/s on air, same 1 MS/s, same pulse,
  same antennas.
- **Adaptive modulation per link**:
  - The hub measures every member's link, separately for uplink and downlink.
  - It uses π/4-DQPSK where the link is clean (18 dB and up) and DBPSK where it is not (below 15 dB), or when π/4-DQPSK frames are being lost.
  - A weak node keeps working at DBPSK while the others run twice as fast.
- **Control stays DBPSK.** MAPs, burst headers, ranging and the PHY header of
  every frame are always DBPSK, so joining, timing and failover are exactly
  as robust as in r7.1.

In the simulators, goodput roughly doubles: member → member 160 → 320 kb/s,
hub → member 173 → 369 kb/s, and group files 146 → 242 kb/s.

The protocol is in [SPEC_r7.2.md](SPEC_r7.2.md), which lists the changes
against [SPEC_r7.1.md](SPEC_r7.1.md) and [SPEC_r7.md](SPEC_r7.md). This file
covers running it.

**r7.2 does not talk to r7.1** (link frame version 4). Upgrade every node.

## Files (new or changed against r7.1)

| File | Purpose |
|---|---|
| `bpsk_phy.py` | DBPSK + π/4-DQPSK modem: per-frame modulation in the PHY header, mixed bursts, theory BER |
| `bpsk_adapt.py` | **new**: the per-link modulation rule (SNR hysteresis, loss guard, hold) |
| `bpsk_mac.py` | MAP v2 (modulation per grant), UPHDR v2 (downlink SNR and loss reports), per-destination downlink modulation, re-costed relays |
| `bpsk_link.py`, `bpsk_app.py` | airtime per destination; version 4; `/mac` shows the links |
| `bpsk_mac_sim.py` | per-link SNR and the matching frame loss |
| `bpsk_offline_demo.py` | `--snr-db`, `--weak`, `--fade`, `--modulation` |
| `bpsk_mac_pluto_node.py` | start-up line shows the modulation mode (block parameters unchanged) |
| `bpsk_zmq_node.py` | `--modulation` |
| `ui/core.js`, `ui/body.html`, `ui/peers.css` | modulation in the MAC panel and member table; `python3 ui/build.py d` rebuilds `chat_ui.html` |
| `test_r72.py` | **new** tests; `test_phy`, `test_mac`, `test_r7_samples`, `test_zmq_gnuradio`, `test_ui_browser` extended |

The GNU Radio flowgraph (`bpsk_mac_pluto.grc` / `.py`) is **unchanged**. Copy
`bpsk_adapt.py` next to it together with the other modules.

## Keys

Same as r7 and r7.1. Nothing new to provision.

## Running on the E200s

Same commands as r7.1:

```
python3 bpsk_mac_pluto.py --my-addr 1 --nickname "Rivija"  --uri ip:192.168.1.10 --role hub
python3 bpsk_mac_pluto.py --my-addr 2 --nickname "Pasindu" --uri ip:192.168.1.10
python3 bpsk_mac_pluto.py --my-addr 3 --nickname "Sandaru" --uri ip:192.168.1.10
```

The start-up line now ends with
`modulation adaptive (pi/4-DQPSK from 18.0 dB, DBPSK below 15.0 dB)`.

### Choosing the modulation

Only the **hub's** setting matters: it decides every link.

| On the hub | Effect |
|---|---|
| nothing | adaptive (recommended) |
| `BPSK_MODULATION=bpsk python3 bpsk_mac_pluto.py …` | DBPSK everywhere, as r7.1 |
| `BPSK_MODULATION=qpsk python3 bpsk_mac_pluto.py …` | π/4-DQPSK everywhere, whatever the SNR (for measuring) |
| `BPSK_QPSK_DB=20,16 python3 bpsk_mac_pluto.py …` | move the thresholds (enter, exit), e.g. if the bench shows losses at 18 dB |

Set the same variables on every node if you want the behaviour to survive a
failover.

## Using it

**MAC panel** (right column):

- *modulation*:
  - on a member: `↑ QPSK 24.8 · ↓ QPSK 25.1 dB`, which is your uplink as the hub hears it and your downlink as you hear it;
  - on the hub: `broadcast QPSK` or `broadcast BPSK`.
- *π/4-DQPSK tx / rx / lost*: frame counts. *lost* means the header decoded but the CRC failed.
- On the hub, the member table shows SNR ↑ / ↓ and a **Q** or **B** badge per direction. Hover a row for the reason of the last change and the measured π/4-DQPSK loss.

**Signal quality** shows the same modulation badge. The subtitle and the
capacity line under the composer follow your link.

**Console:** `/mac` lists every link with its modulation, SNR, the reason for
its last change and its loss.

What to expect:

- **Within a second of joining**, links at 18 dB or more switch to QPSK.
- **Broadcast follows the weakest member.** Group messages and group files go out in QPSK only if *every* member's downlink is QPSK; otherwise they use BPSK, so everyone can read them.
- **Fades.** A link that fades drops to BPSK within about 0.3–1.4 s, and comes back about 0.4 s after the SNR recovers.
- **Losses the SNR does not explain** (interference, a clipping receiver) send the link to BPSK for 10 s. It then tries QPSK again; each repeat failure doubles the wait, up to 160 s.

## Without hardware

```
python3 bpsk_offline_demo.py --nodes 4                 # 25 dB everywhere: all QPSK
python3 bpsk_offline_demo.py --nodes 4 --weak 4:13     # node 4 stays BPSK, broadcast BPSK
python3 bpsk_offline_demo.py --nodes 3 --fade 3        # node 3 swings 11-27 dB: watch it switch
python3 bpsk_offline_demo.py --nodes 3 --modulation bpsk   # r7.1 behaviour, to compare
```

Open the ports side by side and watch the MAC panel. The GNU Radio benches
without radios (`bpsk_zmq_air.py` + `bpsk_zmq_node.py [--modulation …]`, or
`bpsk_zmq_bench.py`) are as in r7.1.

## Tests

| Command | Time | What |
|---|---|---|
| `python3 test_phy.py` | 4 s | modem: + π/4-DQPSK against theory, CFO, clock offset, mixed bursts and downlink |
| `python3 test_r72.py` | 16 s | **new**: formats, the adaptation rule, all-QPSK, 2× goodput, weak member, fade, loss guard, hysteresis, forced mode, failover, relay re-costing, review regressions |
| `python3 test_mac.py` | 17 s | MAC (now running at QPSK) |
| `python3 test_r7_link.py`, `test_r7_regressions.py`, `test_crypto.py`, `test_group.py`, `test_game.py`, `test_r71_app.py`, `test_r71_review.py` | 1–17 s each | unchanged, all pass |
| `python3 test_r7_samples.py` | 21 s | real modem: + a strong member at QPSK, a weak one at BPSK |
| `/usr/bin/python3.12 test_zmq_gnuradio.py` | 23 s | real GNU Radio block: + QPSK both ways (needs gr-zeromq) |
| `python3 test_ui_browser.py` | ~5 min | the UI in Chromium: + modulation in the MAC panel (needs Playwright) |

All pass here, the simulator suites also with `BPSK_CRYPTO=pure`. Times are
wall clock on the test machine.

## Bench checklist (after r7.1's)

1. **Does QPSK come up?** With the nodes at their usual places, the hub's member table should show **Q Q** for each member within a few seconds. Note the SNRs.
2. **Throughput, both ways.** Send a 300 kB file member → member, first with `BPSK_MODULATION=bpsk` on the hub and then without it. Expect close to 2× in the simulators. Note your numbers.
3. **Force QPSK and measure.** Run the hub with `BPSK_MODULATION=qpsk`. Lower one node's TX gain step by step and watch *π/4-DQPSK lost* against its SNR.
   - Losses should start around 15–16 dB for full-size frames.
   - If they start higher (phase noise, IQ imbalance), raise the thresholds with `BPSK_QPSK_DB`.
4. **Adaptive at the edge.** Back to adaptive. Weaken one node until it reads below 15 dB:
   - it goes **B B**, broadcast goes BPSK, and the others stay **Q Q**;
   - chat and files to and from it still work.
   - Restore it: it returns to **Q Q**, and broadcast returns to QPSK.
5. **Failover.** Kill the hub: the new hub starts everyone at BPSK and moves them to QPSK within a second or two.
6. **Everything from r7.1** (group keys, receipts, game, voice notes) on top of a QPSK network.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| A link stays **B** although its SNR reads above 18 dB | It recently lost QPSK frames and is in a hold (hover the row, or `/mac`: "lost …% of QPSK frames, DBPSK for … s"). Look for interference or receiver clipping (RX level near 0 dB) |
| Broadcast stays BPSK | At least one member's downlink is BPSK (see the member table). It returns to QPSK when that member improves or leaves |
| *π/4-DQPSK lost* climbs while the link stays **Q** | The losses are below 10 %, which ARQ handles; or the SNR reads below 15 dB, which counts as explained. If the link is marginal, raise `BPSK_QPSK_DB` |
| Links flip between Q and B | The SNR swings across both thresholds (moving antenna, fading). Widen the gap: `BPSK_QPSK_DB=19,14` |
| No QPSK anywhere | The hub runs `BPSK_MODULATION=bpsk`, or every SNR is below 18 dB |

## Known limits

- **Not run on the E200s.** Everything above is simulation and GNU Radio over ZMQ.
- **Thresholds come from AWGN theory and the modem in simulation.** Real phase noise, IQ imbalance and PA compression show up in the SNR estimate and are caught by the loss guard, but the best thresholds for the E200s still have to be measured (checklist step 3).
- **Uplink adaptation needs bursts.** An idle member is heard every 5 s (maintenance grant), so its downlink change can be reported that late. An idle link carries no traffic to lose.
- **MAC control is not authenticated** (as in r7). A forger on the air could now also misreport a member's downlink SNR.
- **No FEC.** QPSK needs about 5 dB more SNR than BPSK for the same loss.
