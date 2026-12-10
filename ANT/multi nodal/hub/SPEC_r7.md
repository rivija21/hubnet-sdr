# r7 — hub-scheduled multi-node MAC · protocol specification

> **r7.1:** this document is the base specification. [SPEC_r7.1.md](SPEC_r7.1.md) describes what r7.1 changes and adds (group channel, game, chat extras, link version 3).

Status: **matches the code in this directory** (`REVISION = 'r7-mac'`). Every
number below is either a default in the code or a result from the test suites
(§15). Nothing here has been run on the E200s yet; §15.3 lists what to check
first on the bench.

r7 replaces r6's fixed per-node channels with a medium access control layer.
Any number of nodes (addresses 1–254) share **one FDD channel pair**. One node
is the **hub**: it transmits a continuous downlink and decides who transmits
on the uplink, and when. Every node runs the same code; the hub is elected,
and replaced automatically if it disappears.

Modulation stays DBPSK. r7.1 changes the modulation only (§16).

---

## 1. Goals and non-goals

| Goal | How r7 meets it |
|---|---|
| No hard-coded node count | Membership is learned on air: ranging, then the member list in every MAP. Addresses 1–254. |
| Collision-free bulk traffic | The hub schedules the uplink (TDMA). Only the contention minislots and the ranging window can collide. |
| Efficiency independent of host latency | Bursts are placed at exact **sample indices** computed ahead of time. Host and buffer latency only delay the pipeline; they never become dead air. |
| Efficiency independent of N | Capacity is granted on demand. An idle member costs one 2.8 ms maintenance burst every 5 s. |
| Survive the loss of any node, the hub included | Hub election, failover and split-brain resolution (§9). |
| End-to-end privacy | r5.3 sealing, per pair. The hub relays sealed frames without holding the keys. |

Non-goals for r7: multi-hop, more than one channel pair (MF-TDMA is r8+),
broadcast or group chat, authenticated MAC control (§11.3), QPSK (r7.1).

---

## 2. System overview

```
            f_down  (continuous)                       f_up  (bursts, scheduled)
  HUB  ───────────────────────────►  members     members ─────────────────────►  HUB
       MAP every cycle, relayed frames,                  UPHDR + link frames in
       the hub's own frames, filler                      granted slots, minislots,
                                                         ranging windows
```

| | Hub | Member |
|---|---|---|
| TX LO | f_down (default 905.2 MHz) | f_up (default 910.2 MHz) |
| RX LO | f_up | f_down |
| TX | continuous carrier | zeros except in its own bursts |
| RX | burst receiver | the same receiver, on a continuous signal |

r5.4 node A ≡ an r7 hub; r5.4 node B ≡ an r7 member. The frequency plan is
unchanged.

Node-to-node traffic goes member → hub (uplink) → member (downlink). The hub
forwards each frame byte for byte. Frames are sealed end to end, so the hub
cannot read them.

### Layering

```
chat_ui.html  ── HTTP/SSE ──  bpsk_app.py      chat model, peers, receipts, UI server
                               │ mac_pull(budget) / mac_rx(frame)
                              bpsk_link.py     multi-peer Selective Repeat, files
                               │ plaintext link frames
                              bpsk_secure.py   Noise KK session per pair, sealing
                               │ sealed link frames
                              bpsk_mac.py      roles, MAP/UPHDR, scheduler, ranging, relay, election
                               │ (sync index, PHY frame bytes)
                              bpsk_phy.py      numpy DBPSK burst modem
                               │ complex samples, 1 MS/s
                              GNU Radio        Pluto source → RRC → [node block] → Pluto sink
```

`bpsk_node.py` wires app + MAC + modem into one object. That object is driven
by sample blocks (the GRC block, the sample simulator) or by frames (the frame
simulator).

---

## 3. PHY (`bpsk_phy.py`)

### 3.1 Waveform (unchanged from r5.4)

| Item | Value |
|---|---|
| Sample rate f_s | 1 MS/s |
| Samples per symbol | 4 → 250 kBd, 250 kb/s |
| Modulation | differential BPSK in GNU Radio `generic_mod` conventions: bytes MSB first, `y[n] = x[n] XOR y[n-1]`, symbol = `2·y − 1` |
| Pulse | root-raised cosine, α = 0.35, 45 taps (delay D = 22 samples); the same shape as `firdes.root_raised_cosine(…, 11·sps)` |
| TX level | 99.9th-percentile amplitude 0.7 |

One byte = 8 symbols = **32 samples = 32 µs**. All MAC quantities are in
samples.

### 3.2 PHY frame and burst

```
PHY frame:  [ access code 8 B ][ len 2 B ][ len 2 B ][ link frame, len bytes ]
burst:      [ preamble P B ][ frame ][ pad 2 B ][ frame ] … [ postamble 2 B ]
```

The access code is GNU Radio's `default_access_code` (64 bits). `len` appears
twice, both copies must match, and it is at most 1200, as in
`header_format_default`. That is 12 bytes of PHY overhead per frame.
Preamble, pad and postamble use the r5.4 filler pattern `C0 AF …`. The
downlink is one endless burst: frames separated by pads, gaps filled with the
pattern.

### 3.3 Sync index

The **sync index** of a frame is the sample index at which its first
access-code symbol peaks:

- **On transmit:** `start + 32·o + D`, where `o` is the frame's byte offset in the burst.
- **On receive:** the correlation peak in the matched-filtered stream.

All timing in r7 goes through sync indices.

### 3.4 Receiver

The receiver has no loops. For each block of matched-filtered samples:

1. **Differential product** `d[t] = x[t]·x*[t−4]`. Its sign carries the data bit. Carrier offset appears only as a constant rotation `2π·Δf·4/f_s`, which the next step removes.
2. **Correlation** of `d` with the access code: a ±1 template every 4 samples, normalised by `Σ|d|` over the same taps. A candidate is a group of samples whose ratio exceeds 0.6; within it, the largest |correlation| is taken.
3. **Code check:** de-rotate by the peak's phase and hard-decide the 64 code bits. At most 4 may be wrong.
4. **Header:** the two 16-bit lengths must agree, and the length must be 1–1200.
5. **Payload:** decide the bits, re-choosing the sampling instant every 256 symbols. The choice is among −1, 0 and +1 samples, by the largest mean |Re d̃| over the next 64 symbols.
6. **Output:** `{sync, data, snr_db, cfo_hz, level_db}`.

| Measured (`test_phy.py`) | |
|---|---|
| Sync index | exact (0 samples error) |
| 300-byte frames, Es/N0 ≥ 10 dB | 40/40 |
| 300-byte frames, Es/N0 9 dB | 24/40 (differential detection, ~1 dB worse than coherent) |
| SNR estimate, 9–16 dB | within 0.3 dB |
| Carrier offset ±20 kHz | 10/10 |
| 1000-byte frames, clock offset ±25 and −50 ppm | 4/4 |
| 2 s of noise, 1.3 s of filler | no false frames |
| Speed | ~10 MS/s on one core: 10× real time |

Because acquisition happens on the first symbol, the uplink preamble is
**8 bytes (256 µs)**, where r5.4's loops needed 64–384.

---

## 4. Timing

### 4.1 Coupled indices

The GRC node block is a sync block with the RX stream in and the TX stream out.
**RX sample i and TX sample i are processed in the same call.** Both streams
run off one AD9361 clock, so each node has a constant

```
Λ_node = (air time of TX sample i) − (air time of RX sample i)      [samples]
```

made of its RX and TX buffering. It changes from run to run. Nothing needs its
value except through ranging.

### 4.2 Cycles

The hub's index counter defines time. Cycle n covers hub indices
`[n·C, (n+1)·C)`, with C = 200 000 samples (200 ms) by default.

- **Downlink.** MAP(n) is the first frame of cycle n. Its first byte is at hub
  index `n·C`, so its sync index is `h_n = n·C + 22`; the MAP carries
  `base = n·C` and `sync_off = 22`. A downlink frame is started only if it
  ends before the next MAP, so MAPs are never late.
- **Uplink.** Uplink cycle k covers hub **RX** indices `[k·C, (k+1)·C)`.
  MAP(n) grants uplink cycle `n + L` (lead L, default 2).

### 4.3 Where a member transmits

A member decodes MAP(n) at sync index `m_n` in its own RX index space. A slot
that the hub wants to **receive** starting at hub index X is sent starting at
the member's TX index

```
j = m_n + (X + G/2 − h_n)·ρ − Λ
```

- **Λ** is the loop latency, Λ_member + Λ_hub, learned by ranging (§4.4).
- **G** is the guard, 1024 samples.
- **ρ** is the member's sample clock measured against the hub's: an EMA (weight 0.2) of `(m_n − m_{n−1}) / (h_n − h_{n−1})` over consecutive MAPs.

Without ρ, a 40 ppm clock difference shifts a slot by ~24 samples over the
lead. With ρ the residual is ±1–3 samples in simulation.

### 4.4 Ranging

The hub expects a burst for slot X to have its first sync (the UPHDR) at

```
X + G/2 + 32·P + 2·D
```

That is the guard lead, the preamble, and the TX and RX pulse delays. The hub
measures the actual sync index r and reports `e = r − expected` (int24) in the
next MAP. If |e| > 2, the member sets `Λ ← Λ + e` and shifts its
already-scheduled bursts by −e.

Every UPHDR carries `rseq`, which the member increments each time Λ changes;
the hub echoes it. A correction is applied only if the echoed `rseq` is the
current one, so feedback on a burst sent before a correction is never applied
twice.

The hub measures every burst, so ranging is continuous: a step in Λ (an RX
overflow, say) is removed within one or two cycles.

The initial Λ is the value stored from the last run with this hub
(`mac_state_<addr>.json`), else `2·(rx_buffer + tx_buffer + 16384)`.

### 4.5 Discontinuity check

Two consecutive MAPs must arrive `h_n − h_{n−1}` samples apart, within
`64 + 10⁻⁴·Δh`. A larger jump means samples were lost. The member logs it,
re-anchors, and shifts every scheduled burst by the jump; ranging then removes
whatever remains. The hub's own discontinuities appear to every member as the
same jump.

---

## 5. Frame formats

### 5.1 Link frame, version 2

```
byte 0       scrambler offset (clear)
byte 1       version 2 (4b) | type (4b)
byte 2       destination      byte 3   source
bytes 4-5    seq, uint16      bytes 6-7  ack / window base, uint16
byte 8       flags            bytes 9-10  payload length, uint16
bytes 11..   payload
last 4       CRC-32
```

Overhead is 15 bytes (r5.4: 13). Scrambling, CRC and flags are as in r5.4:
bit 0 retry, bit 1 sync, bits 2–7 epoch. A version-1 frame fails `parse()`;
r7 does not interoperate with r5.x.

| Type | Name | Sealed | Note |
|---|---|---|---|
| 0x0–0x7 | IDLE, DATA, ACK, FILE_* | yes | as r5.4. IDLE is now only the unicast window sync; there is no IDLE filler. |
| 0x8–0xA | SEALED, HS_INIT, HS_RESP | — | as r5.3 |
| **0xB** | **MAP** | no | hub → broadcast |
| **0xC** | **UPHDR** | no | member → hub, first frame of every uplink burst |

### 5.2 MAP payload (type 0xB, dst 0xFF, src = hub)

| Bytes | Field |
|---|---|
| 0 | MAP version (1) |
| 1 | flags (bit 0: hub took over in the last 25 cycles) |
| 2–3 | term (election epoch) |
| 4–5 | cycle n (mod 65536) |
| 6–11 | base = n·C, uint48 |
| 12–13 | sync_off (= 22) |
| 14–16 | C, uint24 |
| 17 | L |
| 18–19 | G |
| 20 | P (uplink preamble bytes) |
| 21–23 | ranging window offset in the cycle, uint24 |
| 24–26 | ranging window length, uint24 (0 = none fits) |
| 27–28 | next cycle (≥ n+L) that has a ranging window |
| 29 | ranging window step after that (1 during boot, else 15) |
| 30 | N_m, then N_m member addresses (≤ 254) |
| … | N_g ≤ 48, then N_g × 8 B: addr, kind, start (uint24, from the start of uplink cycle n+L), length (uint24) |
| … | N_f ≤ 48, then N_f × 6 B: addr, flags, rseq, timing error (int24). Entries that do not fit go in the next MAP. |

| Grant kind | Value | Address |
|---|---|---|
| data | 0 | member |
| contention minislot | 1 | 0xFF |
| ranging window | 2 | 0xFF |
| maintenance | 3 | member |
| ACK | 4 | member |

Feedback flags: bit 0 heard, bit 1 admitted, bit 2 contention burst received,
bit 3 timing error valid.

Size: ~960 bytes with 254 members and 48 grants and feedback entries;
150–250 bytes for 16 nodes.

### 5.3 UPHDR payload (type 0xC, dst = hub, src = member)

| Bytes | Field |
|---|---|
| 0 | version (1) |
| 1 | flags: bit 0 ranging, bit 1 contention, bit 2 leaving, bit 3 a grant arrived too late |
| 2–3 | uplink cycle k this burst was sent in |
| 4 | slot: 0 grant, 1+i contention minislot i, 0xFF ranging window |
| 5 | rseq |
| 6–7 | backlog, high priority (on-air bytes, saturating) |
| 8–11 | backlog, bulk (on-air bytes, saturating) |
| 12 | hub this member follows |
| 13–14 | that hub's term |
| 15 | ranging aim point 0–7 (§6.2) |

On air the UPHDR is 43 bytes: 12 PHY + 15 link + 16 payload.

---

## 6. Uplink cycle

### 6.1 Layout

```
uplink cycle k (C = 200 000 samples)
├─ M contention minislots              (M = 2)
├─ ranging window                      (cycles listed in the MAP)
├─ high-priority grants                (chat, control, owed SACKs)
├─ ACK grants and maintenance grants
├─ data grants                         (deficit round-robin, whole frames)
└─ spare → up to 6 extra minislots
```

Every slot is `G + burst + pulse tail`. The burst starts G/2 into the slot:

```
slot_len(payload) = G + 32·(P + 43 + 2 + payload) + 44      [samples]
```

| Region | Payload | Slot (defaults) |
|---|---|---|
| Guard G | — | 1024 samples (1 ms) |
| Contention minislot | one frame ≤ 160 B | 7.9 ms |
| Ranging window | — | 81 920 samples (82 ms) |
| ACK grant | 200 B (two SACKs) | 9.2 ms |
| Maintenance grant | UPHDR only | 2.8 ms |
| Data frame (256 B fragment, sealed) | 322 B incl. PHY + pad | 10.3 ms each; quantum 8 frames |

### 6.2 Ranging window

The ranging window is reserved in every cycle for the first 25 cycles after a
hub takes over, then in every 15th cycle.

A ranging burst is aimed at one of 8 points, 4096 samples apart, around the
window's centre. The member picks the point at random and puts its index in
the UPHDR. Two new members that start together therefore rarely collide, and
the hub still knows which point was intended. The window's width (±41 ms
around the centre) is the tolerance for an unknown Λ.

---

## 7. Hub

### 7.1 Member table

The hub keeps, per member: last cycle heard, reported backlog (high, bulk) and
the cycle of that report, grants issued per cycle, cycle of the last downlink
frame queued for it, `rseq`, last timing error, SNR and level.

- **Admission.** A burst from an unknown address is accepted only if its UPHDR has the ranging flag and, with security on, the address is in the roster. Admission is immediate, and the timing error goes into the next MAP.
- **Removal.** A member is removed if it is not heard for 80 cycles (16 s, so three maintenance grants missed), or on a UPHDR with the *leaving* flag.

### 7.2 Building MAP(n)

MAP(n) is built just in time, when the TX timeline reaches n·C, and grants
uplink cycle k = n + L:

1. **Feedback** for every burst decoded since the last MAP.
2. **Effective backlog** = reported backlog − bytes already granted (by purpose) for cycles after the one the report came in.
3. **Layout**, in the order of §6.1:
   - **High priority:** at least 160 bytes, so a chat line fits.
   - **ACK grant:** every cycle while frames have been queued for that member in the last 2 cycles, unless it has backlog of its own. Its owed SACKs are part of its high-priority backlog, so they ride in that grant.
   - **Maintenance:** for members with nothing granted for 25 cycles.
   - **Bulk:** whole data frames, at most 8 per member per round, rounds repeated until the cycle is full.
4. **Backpressure.** Bulk grants shrink by however far the relay queue exceeds one cycle of downlink airtime.

"Owed" is noted when a frame is *queued* for the downlink, not when it is
sent. A MAP built before the relay goes out must already grant the receiver
its ACK slot, or the sender's window stalls every other cycle.

### 7.3 Downlink

At each frame boundary the hub sends, in this order of preference:

1. the MAP, if the next cycle starts here;
2. otherwise a relayed frame or one of the hub's own frames, alternating between the two;
3. otherwise filler, up to the end of the current block.

### 7.4 Relay

A decoded uplink link frame with `dst ≠ hub` and dst a member is queued for
the downlink unchanged. The queue is limited to two cycles of downlink
airtime; frames beyond that are dropped and counted, and end-to-end ARQ
recovers them.

### 7.5 Lead adaptation

A UPHDR with the *late grant* flag raises L by one, at most every 5 cycles and
up to 6. L is in every MAP. A member whose grants are all late reaches the
hub through a ranging window it can still make (§8.1).

---

## 8. Member

### 8.1 States and ranging

The states are `LISTEN → MEMBER` (ranging until admitted) and `ELECTION`
(§9).

The member computes the ranging windows ahead from the MAP's schedule (bytes
21–29). It aims at the first window whose TX index has not passed yet. If that
is not the window of cycle n+L, the burst carries the *late* flag.

After an unanswered attempt it skips 0–3 windows at random. A member that is
already admitted but finds every grant late does the same, so the hub learns
it must raise L.

### 8.2 Grants

When MAP(n) arrives, each grant for this member becomes a TX index (§4.3). A
grant whose index has already passed is dropped and flagged *late*.

The burst's content is pulled **when the TX timeline reaches the burst**, so
SACKs are as fresh as possible. The application fills the grant first, then
the UPHDR is built (first on air, last to be built), so it reports the backlog
left after this burst.

### 8.3 Contention

A member contends when all of these hold:

- it has backlog;
- it has no non-contention burst scheduled;
- its last report either showed no backlog, or was sent more than L+2 cycles before the cycle on offer.

It then picks a minislot with binary exponential backoff counted in
minislots (window 2 → 32). The minislot carries the UPHDR and one frame of up
to 160 bytes: a chat line or a handshake goes out without waiting for a grant.

The attempt succeeded if, within L+2 cycles, the hub's feedback for this
address has the *contention received* flag. Otherwise the window doubles.

### 8.4 Lost MAPs

Missing MAPs just mean missing grants. No MAP for 5 cycles (1 s) starts an
election (§9).

---

## 9. Election, failover, split brain

The `role` parameter is `auto` (default), `hub` (preferred hub) or `member`
(never hub).

- **Start-up.** Every node starts in `LISTEN` with member tuning. If it hears MAPs it joins. If not, it becomes hub after `2.0 s + 0.3 s·(addr mod 16)` (role `hub`: 0.5 s), with term = highest term seen + 1.
- **Failover.** On losing the hub, a node that is not `member` waits `0.5 s + 0.3 s·rank + U(0, 0.1) s`, where rank is its position by address among the last MAP's members. If MAPs appear meanwhile it joins that hub; otherwise it becomes hub.
- **Retuning.** Becoming hub or member swaps the radio's TX and RX frequencies through a callback. The sample streams keep running, so no index is lost.
- **Precedence.** The higher term wins; on equal terms, the lower address wins.

A hub cannot hear another hub on its own: both transmit on f_down and receive
on f_up. Two detectors cover this:

1. **Through members.** Every UPHDR names the hub its sender follows. A hub that decodes a UPHDR naming a hub of higher precedence becomes a member. Members follow the highest-precedence MAP they can decode.
2. **By listening.** A hub falls silent for 2 cycles, retunes its receiver to f_down and listens for foreign MAPs. It does this first 10–30 cycles after taking over, then every 100–200 cycles (a random interval, so two hubs do not listen at the same moment). It grants no uplink during those cycles. A MAP from a hub with precedence makes it step down. Its members just miss two MAPs. Cost: ~1.3 % of airtime.

| Measured (`test_mac.py`, `test_zmq_gnuradio.py`) | |
|---|---|
| Hub killed → new hub, all rejoined | 2.3–2.5 s (frame sim, modem sim, GNU Radio) |
| Two halves, one hub each, then joined | single hub and everyone joined in 3.6 s |
| Two nodes that both became hub, no members | resolved by listening in 2.7 s |

---

## 10. Link layer (r7)

- **16-bit sequence numbers.** SEQ_MOD is 65536, the window defaults to 128 (max 256), and a SACK is the base (2 B) plus a 255-bit bitmap (32 B).
- **Multi-peer.** Send state (queues, window, file transfer, RTO) is kept per destination; receive state per source, as in r5.4. Transfers to different peers run concurrently, one per (sender, receiver) pair at a time.
- **Pull, not push.** The MAC calls `pull(now, fits)` when it has airtime. The order is: owed SACKs, due retransmissions, window syncs, high priority, bulk. Destinations are served round-robin within each class. The link layer neither models airtime nor sends filler.
- **Backlog** is reported as up to one window of new frames per destination, regardless of how many are in flight. A grant arrives two or three cycles after the report, by which time SACKs have reopened the window. Reporting only the open space made the grants lag the window and halved throughput.
- **Adaptive RTO** per destination (RFC 6298: SRTT, RTTVAR, Karn's rule): initial 2 s, bounds 1–8 s. The timer starts when the frame is pulled, i.e. when it is committed to a burst.
- **Unchanged from r5.4:** fast retransmit (the path is FIFO per pair: uplink bursts are in order and the hub relays in order), window-base sync after an abandoned frame, epochs, and the file protocol (NACK/DONE rounds, repeated verdicts, CRC-matched DONE).

---

## 11. Security

### 11.1 Unchanged

Noise KK per pair, ChaCha20-Poly1305, forward secrecy, rekeying every 10 min,
a 2048-frame replay window, and failing closed.

### 11.2 Changed

- **Overhead.** The inner header carries 16-bit seq/ack, so sealing costs 37 B (r5.4: 35). The prologue binds protocol version 2, so r5.3/r5.4 sessions cannot form.
- **Sessions on demand.** A handshake starts when the link layer has traffic for a peer, or the UI selects it; rekeying continues while the peer stays wanted (10 min after its last traffic). Keying every roster entry at start-up would push N(N−1)/2 handshakes through the contention region at once.
- **Timers.** Handshake retry is 3 s, backing off to 10 s; the pending-responder TTL is 20 s; the answer hold-off is 4 s. A handshake round trip through the hub takes ~1–2 s.
- **Relaying.** The hub relays FT_SEALED and handshake frames without keys. Origin and final destination are inside the authenticated header, so a relay cannot redirect them. `test_r7_link.py` checks that every relayed A→B frame is sealed or a handshake, that neither the text nor the filename appears on the downlink, and that a third roster node opens nothing.

### 11.3 MAC control is not authenticated

MAP and UPHDR carry no MAC. A forged one can waste airtime or desynchronise
slots. That is denial of service, which any transmitter can achieve anyway by
jamming, and jamming is already outside the threat model. Neither can make a
node accept, reveal or misattribute data: everything above the MAC is still
sealed and checked end to end, and a window-base sync must be sealed.

The design sketch sealed join requests with the member↔hub session. That was
dropped: it would require a session with the hub before a node could transmit
at all, and every handshake would be re-run on each failover, for no gain
against an attacker who can transmit.

---

## 12. Application and UI

- **Peers.** Every roster entry is a peer. A peer is online when it is the hub or in the MAP member list.
- **Conversations.** Every message has a peer. The UI shows a peer list (online state, HUB tag, key state, unread count) and per-peer transcripts. The composer sends to the selected peer.
- **API.** `POST /api/send {text, to}`, `POST /api/upload` with `X-To`, `POST /api/select {peer}`. Host and Origin checks are as in r5.2.
- **No presence frames.** The nickname rides in every envelope; until one arrives, the roster name is shown.
- **Telemetry** adds a MAC pane: role, hub and term, cycle and lead, frequencies, Λ, last ranging error, MAP and burst counters, contention outcomes, relay counts, late grants, listens. The hub also shows a per-member table of timing error, SNR and time since heard.
- **Threading.** HTTP threads read a telemetry copy made by the radio thread. Link and MAC state are never walked from two threads.

---

## 13. Parameters

| Parameter | Default | Who sets it |
|---|---|---|
| `role` | auto | each node: auto / hub / member |
| `f_down`, `f_up` | 905.2 / 910.2 MHz | each node (must agree) |
| cycle C (`cycle_ms`) | 200 ms = 200 000 samples | hub, sent in the MAP |
| lead L | 2 | hub, sent in the MAP, raised automatically |
| guard G | 1024 samples | hub, sent in the MAP |
| uplink preamble P | 8 bytes | hub, sent in the MAP |
| minislots | 2 (+ up to 6 from spare space) | hub |
| ranging window | 82 ms; every cycle for 5 s after takeover, then every 15 cycles | hub, schedule in the MAP |
| maintenance | every 25 cycles, member dropped after 80 | hub |
| hub listening | 2 cycles, first after 10–30, then every 100–200 | hub |
| `arq_window` | 128 | link |
| `frag_size` | 256 | link |
| `rx_buffer`, `tx_buffer` | 32768, 8192 | Pluto; only the initial Λ guess depends on them |

---

## 14. Capacity (BPSK, defaults)

| Item | Airtime |
|---|---|
| Data frame (256 B fragment, sealed, PHY, pad) | 322 B = 10.3 ms |
| Burst overhead (guard, preamble, UPHDR, postamble, tail) | 2.8 ms |
| Minislots, 2 per cycle | 15.8 ms of 200 ms |
| Receiver's ACK grant | 9.2 ms |
| Ranging window every 15 cycles | 2.7 % on average |
| Hub listening | ~1.3 % on average |

| Measured, frame simulator (`test_mac.py`) | |
|---|---|
| Member → member, steady goodput (300 kB, 10 %–90 %) | 155 kb/s with 3 nodes, 160 with 8, 158 with 16 |
| Same, whole transfer including start and verdict | 300 kB in 16.2–16.5 s |
| 6 transfers at once | aggregate 150 kb/s, all intact |
| 3 members uploading to the hub | finish within 4 % of each other |
| Chat, member → member, idle network | median 0.50 s, worst 0.53 s |
| First message to a new peer (with handshake) | 2.6 s |
| Join, 4 or 12 nodes from cold | 4.7 s |
| Dead member noticed | 14 s |
| 9 members sending at the same instant | all delivered in 1.9 s |

For comparison, r5.4 moved 148 kb/s per direction between two nodes in
simulation. r7 gives any pair about the same rate, and shares it when several
pairs talk at once.

---

## 15. Verification

### 15.1 Suites

| Suite | Tier | Checks |
|---|---|---|
| `test_phy.py` | modem | sync accuracy, AWGN sweep vs theory, CFO, clock offset, block boundaries, stream continuity, capture, false alarms, speed |
| `test_mac.py` | frame simulator | join of 4/12 nodes; ranging; throughput vs N; aggregate and fairness; chat latency; contention; leave; failover; split brain with and without members; roles; 10 % loss; Λ beyond the lead; RX overflow; roster gating |
| `test_r7_link.py` | frame simulator | concurrent transfers to and from one node; seq wrap; blind relay; forgery and replay through the relay; restart; offline peer; plaintext mode; 15 % loss both ways (both encryption backends) |
| `test_r7_regressions.py` | direct + HTTP | r5.2 defects J, K, L, M, P, Q, R, T, U on the r7 link and app |
| `test_r7_samples.py` | sample simulator | 4 nodes through the real modem with CFOs, AWGN, a node 14 dB weaker, latencies; ranging within ±4 samples; chat; file; failover |
| `test_zmq_gnuradio.py` | GNU Radio 3.10.9 | three processes running the real node block behind the flowgraph's RRC filter over ZMQ, with `bpsk_zmq_air.py` as the channel. Election, ranging (0 samples error), chat, file, kill the hub, clean shutdown. On the 2-core test machine a node sometimes fell behind real time and its TX stream underflowed in the air, stepping its loop latency by 20 000–41 000 samples; ranging brought it back to 0 on the next burst |
| `test_crypto.py` | crypto | unchanged primitives; the Noise reference transcript keeps its v1 prologue |

`bpsk_mac_pluto.grc` compiles with `grcc`. The generated flowgraph, with Qt
and with the Pluto blocks swapped for ZMQ (`bpsk_zmq_bench.py`), elected a
hub, admitted a headless node and delivered chat.

### 15.2 Not verified

- Anything on the E200s.
- GNU Radio 3.10.12 (tested on 3.10.9; regenerate the `.py` from the `.grc` in your GRC).
- Real-time behaviour on the lab PCs: the test machine had 2 cores.

### 15.3 Bench order

1. **One hub and one member.** Note the loop latency Λ the member converges to and the timing errors in the hub's MAC pane (expect ±2 samples). Check the frame error rate with P = 8; raise `--preamble` if it is not ~0.
2. **AGC.** Keep manual gain on both. With slow attack the first bytes of a burst may be lost.
3. **LO leakage of silent members.** Watch the spectrum on f_up with every member idle. Leakage within ~20 dB of a weak member's level means more TX attenuation is needed when idle.
4. **Add members one at a time.** Watch "join" in the hub's log and the member table.
5. **Kill the hub** (Ctrl-C). Time the failover, and confirm the frequencies swap on the new hub (spectrum display).
6. **Restart the old hub.** It must join as a member and must not split the network.

---

## 16. r7.1 hooks

- The MAC is defined in samples. A QPSK burst carries twice the bytes per grant with no MAC change.
- 16-bit sequence numbers and the 128 window already cover QPSK's ~2× frames in flight.
- The receiver structure carries over to differential QPSK. The differential product rotates by multiples of π/2, and the code check uses 2 bits per symbol.
- A modulation field can be added to the UPHDR and the MAP grant, so the hub picks the order per grant (adaptive modulation).
