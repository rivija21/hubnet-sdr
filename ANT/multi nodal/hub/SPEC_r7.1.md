# r7.1 — group channel, Snakes & Ladders, chat extras · specification (delta to r7)

Status: **matches the code in this directory** (`REVISION = 'r7.1-group'`).
This document only describes what changed against [SPEC_r7.md](SPEC_r7.md); everything
not mentioned here (PHY, MAP/UPHDR, ranging, scheduling, election, pairwise
link and Noise KK sessions) is unchanged. Every number is a default in the
code or a result from the test suites (§13). **Nothing has been run on the
E200s.**

Modulation stays DBPSK. QPSK moves to r7.2 (§14).

---

## 1. What r7.1 adds

| Feature | Where | Summary |
|---|---|---|
| Group channel "Everyone" | `bpsk_group.py`, `bpsk_mac.py`, `bpsk_app.py` | one broadcast conversation; a message goes up once and down once whatever N is |
| Group security | `bpsk_group.py`, `bpsk_crypto.py` | per-sender key (ChaCha20-Poly1305); Ed25519 signature on every frame, file fragments hash-chained to a signed header |
| Reliable broadcast | `bpsk_group.py`, `bpsk_mac.py` | echo-confirmed sending, hub cache + NACK repair, origin repair, receipts |
| Group files | `bpsk_group.py` | broadcast transfer, hash-chained fragments, signed SHA-256 |
| Snakes & Ladders | `bpsk_game.py`, `ui/game.js` | 1–6 players, dice from a commit–reveal seed, order-insensitive protocol |
| Chat extras | `bpsk_app.py`, `bpsk_history.py`, `ui/core.js` | persistent history, read receipts, typing, reactions, replies |
| Media | `ui/core.js` | in-browser image downscaling, voice notes |

## 2. Compatibility

| Item | r7 | r7.1 |
|---|---|---|
| Link frame version (byte 1, high nibble) | 2 | **3** |
| Frame types | 0x0–0xC | + **0xD FT_GROUP**, **0xE FT_GCTL** |
| App envelope | v1 | **v2** (extension field, §7.1) |
| MAP, UPHDR, PHY, Noise KK prologue | — | unchanged |

An r7 node cannot parse an r7.1 frame (version check), so mixed networks do
not form: upgrade every node. `WIRE_COMPAT = 'r7.1'`.

---

## 3. Group keys

### 3.1 Per node, per process

At start-up every node draws, and keeps **only in memory**:

| Item | Size | Use |
|---|---|---|
| sender key | 32 B random | ChaCha20-Poly1305 key for everything it sends to the group |
| kid | 16-bit random, nonzero | names the sender key; a new process means a new kid |
| signing seed | 32 B random | Ed25519 key pair; signs every content frame |

A restart rotates all three. There is no other rotation.

### 3.2 Distribution: `AT_GKEY` over the pairwise session

The node gives its key to each peer as a pairwise app message (§7.2), sealed by
that pair's Noise KK session and carried by the reliable link (ARQ):

```
AT_GKEY body:  kid u16 | start ctr u32 | sender key (32) | Ed25519 public key (32)
               (security off: the two keys are zeros)
```

The Noise session authenticates the origin, so the signing key needs **no
roster change**. `start` is the sender's next reliable ctr when the message
was built; the receiver expects that stream from `min(start, ctr of frames it
already holds)` (§5.2).

A frame for an unknown (origin, kid) is held (256 frames per origin, 30 s)
and the origin is asked once every 3 s with `AT_GKEYREQ` (body `kid u16`),
which it answers with `AT_GKEY`.

### 3.3 When keys are handed out

- **Eagerly:** 1–3 s (staggered by address) after the node is on the air
  with at least one peer. Without this the first group message waits for
  N−1 handshakes (measured ~5.6 s for 4 nodes); with it, 5 nodes hold every
  key ~8.5 s after a cold start.
- Also on: selecting Everyone, sending to it, receiving any group key or
  frame, a peer coming on the air (while active).
- Our key to a peer is re-sent after 5 s if the link failed it, and after a
  peer restart (`peer_restarted`). Activity lasts 15 min and is renewed by use.
- **First frames wait for the keys:** new reliable frames are not pulled until
  every online peer has acknowledged our key, or 6 s after activation.

---

## 4. Wire formats

### 4.1 FT_GROUP (0xD) — broadcast, dst 0xFF, src = origin

Link header seq/ack/flags are 0. Payload:

```
byte  0     version = 1
byte  1     origin address (must equal the link src)
byte  2     flags: bit 0 SIGNED, bit 1 UNRELIABLE stream, bit 2 PLAIN (security off)
bytes 3-4   kid, uint16
bytes 5-8   ctr, uint32 (stream position)
bytes 9..   ChaCha20-Poly1305(sender key,
                nonce = (1 reliable | 2 unreliable) || 0^7 || ctr (big-endian),
                plaintext = itype (1) || body,
                aad = "bpsk-group/1|" + network + "|" + bytes 0-8)
last 64     Ed25519 signature over aad-prefix + bytes 0 .. end of ciphertext
            (present when SIGNED)
```

Overhead 26 B (+64 signed). Group frames are sized to cost the same airtime as
a sealed pairwise frame: link payload ≤ `frag_size + 37`, so a signed frame
carries 203 B of envelope and a file fragment 240 B of data.

| itype | Name | Stream | Authenticated by | Body |
|---|---|---|---|---|
| 1 | APP | reliable | signature | app envelope v2 (§7.1) |
| 2 | FSTART | reliable | signature | `fid u32, size u32, total u16, sha256 (32), h0 (16), meta_len u16, meta` (compact JSON `{name, m, n, i}`, ≤143 B) |
| 3 | FDATA | reliable | hash chain (§5.5) | `fid u32, idx u16, h(idx+1) (16), data (≤240)` |
| 4 | FEND | reliable | signature | `fid u32, sha256 (32)` |
| 5 | MARK | unreliable | signature | §5.4 |
| 6 | TYPING | unreliable | signature | empty |

A type on the wrong stream, an unknown type, or any type but FDATA without a
valid signature is refused (`rx_unsigned`, `rx_auth_fail`). The signature is
checked before decrypting. **Every group frame is therefore tied to its
origin**: holding another member's sender key (every member does) is not
enough to forge, replace or displace its frames.

### 4.2 FT_GCTL (0xE) — MAC-level, not sealed

```
byte 0   subtype: 1 NACK (member -> hub, unicast), 2 GONE (hub -> all, broadcast)
byte 1   n (<= 24)
n x 8    origin u8 | kid u16 | first ctr u32 | count u8
```

### 4.3 Pairwise group control (app envelope types, sealed link DATA)

| Type | Body |
|---|---|
| 3 `AT_GKEY` | §3.2 |
| 4 `AT_GKEYREQ` | `kid u16` |
| 5 `AT_GREPAIR` | `kid u16, n u8, n × (first ctr u32, count u8)` |

---

## 5. Reliable broadcast

### 5.1 Sender

- **ctr is assigned, and the frame sealed and signed, when it is first
  pulled** — not when queued. Otherwise a chat line overtaking a queued file
  would open a huge false gap at every receiver.
- A reliable frame is done when its **echo** arrives: the same frame relayed
  on the downlink (members hear their own frames; the hub's MAC loops its own
  frames straight back).
- Echo window 96 frames. Echo timeout per RFC 6298 from echo samples, initial
  2 s, bounds 0.8–6 s, ×1.5 backoff. No echo: the **same bytes** are sent
  again. After 8 tries the frame is reported failed but kept for repairs.
- A new hub address: everything unechoed is resent at once.
- History of own reliable frames: 40 000 frames or 600 s, for `AT_GREPAIR`.
- **Backlog** to the MAC: a whole window of queued items, not the room left in
  it (the r7 link lesson; grants arrive 2–3 cycles after the report).

### 5.2 Receiver, per (origin, kid)

State: `next` (next ctr to deliver), `hw` (one past the highest ctr known to
exist), held frames, missing ctrs, lost ctrs.

1. A frame with `ctr < next`, or whose slot already holds a verified frame
   (or 4 unverified copies), is a duplicate: dropped **before** any
   cryptography.
2. Verify the signature, decrypt, hold, deliver in order. An FDATA slot may
   hold up to 4 copies until it is due; then the copy that continues its
   file's hash chain is delivered. If none does (junk from a member, or a
   fragment whose header was lost) the slot is NACKed again.
3. A gap is missing. After 0.4 s it is NACKed to the hub, every 1.2 s.
4. The hub resends from its cache, or answers **GONE**. GONE usually means the
   hub never heard the frame (uplink loss) and the origin's echo timer is about
   to resend it, so the receiver **keeps NACKing**; only after 3 NACKs does it
   ask the origin itself (`AT_GREPAIR`, every 4 s, 3 times).
5. Still missing: the ctr is skipped (`lost`), the app shows a note.
6. The hub (and a node with no hub) skips step 3 and asks the origin.
7. A verified frame (or MARK) more than 8192 frames ahead — this node was off
   the air through a long transfer — resynchronises the stream: it jumps to
   256 frames before, which are repaired, and reports the skipped count.

Origin restart: a new kid in `AT_GKEY` retires the old stream and drops its
key; frames of retired kids (replays) are discarded. `AT_GKEY` with kid 0 or
a start within 2^16 of the counter's end is refused. The stream start comes
from `AT_GKEY` or from pending frames that **authenticate** (never from a
clear header). An echo counts only if it is byte-identical to the frame
sent.

### 5.3 Tail of a burst

A lost **last** frame leaves no gap behind it. Every MARK carries the origin's
own next ctr; a MARK announcing more than `hw` creates the missing entries.

### 5.4 Receipts (MARK)

```
kid u16 | own next ctr u32 | n u8 | n x (origin u8, kid u16, delivered_thru u32, read_thru u32)
```

`n` ≤ 20 (most recently active streams). Sent when something changed (tail of
a burst 0.8 s after the last pull, delivered or read position moved, the
operator read the group), at least 1 s apart, **repeated once 5 s later, then
silence**. A periodic MARK (first design: every 15 s from every node) used
contention minislots and pushed r7's after-silence chat latency to 1.9 s.

The sender turns MARKs into per-message receipts:

| Sender's state | Meaning |
|---|---|
| queued / sending | not yet pulled / pulled, no echo |
| sent | echoed: the hub relayed it to everyone on the air |
| delivered | every node in the audience (online when it was sent) has it |
| `dlv`, `seen` lists | who has received it / who has had the Everyone view open since |

### 5.5 Group files

FSTART, FDATA × n, FEND on the reliable stream; the stream's reliability
carries the file (no separate file repair protocol).

Fragments are authenticated by a hash chain anchored in the signed FSTART:

```
h[n] = 0^16
h[i] = SHA-256("bpsk-gfrag|" + fid + idx + data_i + h[i+1])[:16]
FSTART carries h[0]; FDATA i carries h[i+1]
```

The receiver checks fragment i, when it is due, against h[i] (from FSTART or
fragment i−1). 16 B per fragment instead of a 64-B signature, and no
per-fragment public-key operation. `rx_<name>` is written only if the
SHA-256 of the data equals the one in FSTART and FEND; otherwise nothing is
written (`corrupt`, or `incomplete` if fragments were lost). An open file with
no progress for 120 s is dropped.

---

## 6. MAC changes (`bpsk_mac.py`)

- `GroupCache`: (origin, kid, ctr) → up to 4 distinct copies, 8192 keys, kept
  in **every role**, so a member that becomes hub answers repairs at once.
  The MAC holds no group key and cannot tell junk from the genuine frame, so
  it keeps both and a NACK relays every copy; receivers pick the authentic
  one.
- `reachable(0xFF)`: hub, or admitted member with a hub.
- **Member RX:** FT_GROUP / FT_GCTL with dst 0xFF go to the app **including
  frames from this node** (the echo); FT_GROUP frames are cached.
- **Hub RX of FT_GROUP** from a member: check `origin == src` and membership,
  cache, relay once through `relay_q` (skipped only if the byte-identical
  frame is still queued; relayed again if it was already sent — the sender
  needs its echo), hand to the hub's own app.
- **Hub's own group frames** (pulled in `_dl_next`): cached and looped back to
  its app as the echo.
- **NACK at the hub:** cached frames are re-queued (≤64 per NACK, within the
  relay limit); the rest are answered with GONE. `relay_q` entries became
  `(raw, dst, cost, key)`.

`app.mac_pull` order (`bpsk_app.py`): handshakes and NACKs → link SACKs,
retransmissions, chat (`pull(bulk=False)`) → group resends, repairs,
receipts, chat → bulk, alternating which of link bulk and group bulk goes
first. Group frames are not sealed by SecureLink, so they cost
`mac.frame_cost(len)` with no seal overhead.

---

## 7. Application (`bpsk_app.py`)

### 7.1 Envelope v2

```
0x9A | ver(4) = 2 | type(4) | mid u32 | part | parts | nick_len | nick | ext_len | ext | body
```

`ext` (≤120 B, part 0 only) is compact JSON; today only replies use it:
`{"r": [origin, mid], "q": "quote (60 B, cut on a UTF-8 boundary)", "qn": "nick"}`.
Text is split on UTF-8 character boundaries. Multi-part reassembly works for
every type, keyed by (conversation, origin, type, mid).

### 7.2 Types

| Type | Name | Conversation |
|---|---|---|
| 1 | TEXT | both |
| 2 | PRESENCE | — |
| 3–5 | GKEY, GKEYREQ, GREPAIR | pairwise (§4.3) |
| 6 | RECEIPT `{"r":[mid,…]}` | pairwise read receipts |
| 7 | TYPING | pairwise |
| 8 | REACT `{"t":[origin,mid],"e":emoji,"on":0/1}` | both |
| 9 | GAME (JSON, §8) | group |

### 7.3 Model and behaviour

- Conversation `0` is the group ("Everyone"); 1–254 are peers. Everyone is
  selected at start.
- Every text and file message has `ref = [origin, mid]` and `reactions =
  {emoji: [addresses]}`; messages are indexed by UI id and by
  (conversation, origin, mid).
- **Read receipts (pairwise):** when the operator has the conversation open
  (`POST /api/read`), RECEIPT is sent for the peer's unread mids, only if the
  session is up. The sender marks its message `read`.
- **Group seen:** `POST /api/read {peer: 0}` moves every stream's read mark.
- **Typing:** `POST /api/typing`, at most every 3 s; pairwise only if the
  session is up; group as an unreliable TYPING frame. Shown for 6 s, cleared
  when a message from that node arrives.
- **Reactions:** a toggle per (node, emoji). **Replies:** `reply = message id`
  in `/api/send`.

### 7.4 History (`bpsk_history.py`)

`chat_files/history.sqlite`, table `msgs(key, conv, ts, body)` with the JSON
model of every message. One writer thread fed by a queue: the radio thread
never touches the disk. On start the last 3000 messages are restored,
attachments re-linked, unconfirmed outgoing messages marked `interrupted`,
interrupted incoming files `incomplete`, and new ids continue above the
stored ones. `/clear` deletes it. `history=False` or `BPSK_HISTORY=0`
disables it. **The file is plaintext.**

### 7.5 HTTP API additions

| Request | |
|---|---|
| `POST /api/send {text, to, reply}` | `to` may be `0` or `"all"` |
| `POST /api/upload`, header `X-To: 0` | group file |
| `POST /api/react {id, emoji}` | toggle |
| `POST /api/read {peer}` | |
| `POST /api/typing {peer}` | |
| `POST /api/game {action}` | `new`, `join`, `start`, `roll`, `cancel` |
| `GET /api/game` | snapshot |
| `GET /file/<token>` | now answers `Range` (206), for `<audio>` |

Host and Origin checks unchanged.

---

## 8. Snakes & Ladders (`bpsk_game.py`)

### 8.1 Board and rules

10 × 10, numbered boustrophedon from the bottom left. Original layout:

| | |
|---|---|
| Ladders | 3→22, 8→30, 21→42, 28→55, 36→57, 50→69, 71→92, 80→99 |
| Snakes | 17→4, 32→10, 48→26, 62→18, 75→56, 88→67, 95→74, 97→78 |

No square both ends and starts something; nothing on 100. Start off the board
(0). Exactly 100 wins; an overshoot bounces back from 100. A 6 rolls again,
at most two extra rolls in a row. 1–6 players.

### 8.2 Fair dice without a dealer

1. **Commit.** On NEW (creator) or JOIN each player commits to a random 16-B
   `r`: `c = SHA-256("snl-commit|" + gid + addr + r)[:16]`.
2. **Start.** The creator fixes the player order (START).
3. **Reveal.** Every player broadcasts `r` (REVEAL); every node checks it
   against `c`.
4. **Begin.** The creator publishes the final players and their reveals
   (BEGIN) once all have revealed, or after 20 s without the silent ones.
5. **Seed** = SHA-256("snl-seed|" + gid + Σ(addr + r)).
   **Roll t** (counting every roll of the game from 0): the first byte
   b < 252 of SHA-256("snl-die|" + seed + t as u32), giving `b % 6 + 1`.

One honest player makes the seed uniform; nobody — the creator included —
can choose the dice. Every node checks BEGIN: the players must be START's,
in START's order, leaving out only players who never revealed; every reveal
must open its commitment; nobody who revealed may be left out. Any failure
makes the game **VOID** on every honest node (the flags say why). The game
has no decisions, so knowing future rolls (anyone can, after BEGIN) gives no
advantage.

### 8.3 Messages (group APP, signed), JSON `{"k": kind, "g": gid (8 hex), …}`

| k | From | Fields |
|---|---|---|
| new | creator | `c` commitment, `n` name |
| join | player | `c`, `n` |
| start | creator | `p` player order |
| reveal | player | `r` |
| begin | creator | `p` final players, `r` {addr: reveal} |
| roll | anyone | `t` roll index, `a` 1 if rolled for someone else |
| sync | late node | — |
| state | creator (or a player 3 s later) | `c`, `p`, `n` names, `r` reveals, `t` |
| cancel | creator | — |

### 8.4 Order-insensitivity

A ROLL only says "roll t happened": its value follows from the seed. A node
applies every roll up to `t` (fast-forward), ignores older ones, and so ends in
the same state whatever the order, duplication or loss of ROLL messages
(`test_game.py`: shuffled, 30 % duplicated, 30 % lost). The group layer's
total order is not needed.

- **Absent players:** after 20 s idle the next player's node rolls for the
  current one (AUTO); after 30 s the creator; after 40 s + a small per-address
  offset, anyone. Two AUTOs for the same t are one roll.
- **Late nodes:** a ROLL for an unknown game triggers SYNC; the STATE answer
  rebuilds the game deterministically. STATE is taken only from the creator
  or a player, is checked against the commitments this node knows, and never
  changes the players or reveals of a game this node already follows (it
  can only catch up its roll count; a disagreeing STATE is flagged).
- A table opened by someone else does not take over the view of a node that
  is playing another game.

---

## 9. UI (`ui/`, built by `ui/build.py d` into `chat_ui.html`)

- **Peers column:** Everyone first (members on the air, key status `k/N`,
  unread count), then peers.
- **Messages:** sender on every group row; hover (or always, on touch) for
  Reply and React; quote blocks link to the original; reaction chips toggle;
  group outgoing shows `delivered k/N · seen k/N` (names on hover); pairwise
  outgoing shows `read`.
- **Composer:** reply bar, typing line, HQ toggle, microphone.
- **Images** (JPEG, PNG, WebP, BMP) are downscaled to 1280 px on the long side
  as WebP q 0.75 (JPEG q 0.8 on white where WebP encoding is missing) unless
  HQ is on; only a smaller result is used.
- **Voice notes:** MediaRecorder, `audio/webm;codecs=opus` (or Ogg/Opus, or
  MP4) at 12 kb/s, 60 s max, sent as `voice-YYYYMMDD-HHMMSS.webm`; played with
  `<audio>`. `http://127.0.0.1` is a secure context, so the browser allows the
  microphone.
- **Game:** the dice button in the header (a dot shows an open table, red
  when it is your turn). SVG board with drawn snakes and wooden ladders;
  tokens hop square by square, climb ladders, slide down the snake's curve;
  tumbling die; WebAudio sounds with a mute switch; confetti; lobby, players,
  roll button (Space), auto-roll countdown, move log, integrity flags.
  Phone width works with no horizontal scroll.
- **Telemetry:** a Group channel pane (key id, keys k/N, sent/resent/echoed,
  NACKs/origin repairs/lost, echo SRTT, authentication failures).
- **Demo mode** (no radio process) includes Everyone, receipts, a voice
  note, and a local stand-in for the game.

---

## 10. Security notes (additions to SPEC_r7 §11)

| Property | Group channel |
|---|---|
| Confidentiality against outsiders | ChaCha20-Poly1305 under per-sender keys, distributed only over Noise KK sessions with roster nodes |
| Authenticity of content between members | Ed25519 per content frame; a member holding another's sender key still cannot sign as it (`test_group.py`) |
| Replay | per-stream ctr: a replayed frame is a duplicate; unreliable stream has a 2048-frame window |
| Forward secrecy | per process only: keys rotate on restart |

Accepted limits:

- **The hub reads group traffic** because it is a group member, not because
  it is the hub; the relay function needs no key. Pairwise traffic stays
  unreadable to it, as in r7.
- **Junk copies cost airtime.** A member (or any transmitter, through the
  unauthenticated MAC) can send junk frames under another origin's header.
  They are rejected, and they cannot displace the genuine frame, but they are
  relayed and NACK repairs carry them: denial of service, like jamming.
- **FT_GCTL is unauthenticated**, like all MAC control (SPEC_r7 §11.3): a forged
  NACK costs downlink airtime, a forged GONE makes a receiver ask the origin.
  Neither can inject content.
- A fault in the group or game code is logged (`INTERNAL ERROR in …`) and
  never raised into the radio thread, which would stop transmission.
- **History is plaintext on disk.**

---

## 11. Parameters (new)

| Parameter | Value |
|---|---|
| echo window / timeout | 96 frames / 2 s initial, 0.8–6 s, 8 tries |
| sender history | 40 000 frames or 600 s |
| NACK hold / interval / count | 0.4 s / 1.2 s / 3 |
| origin repair interval / count | 4 s / 3 |
| hub cache | 8192 keys × up to 4 distinct copies |
| copies held per ctr until checked | 4 |
| resynchronise when behind by | 8192 frames, keeping 256 to repair |
| idle open group file | dropped after 120 s |
| tables remembered | 8 |
| repair budget | 64 frames per NACK |
| key wait / retry / activity | 6 s / 5 s / 15 min |
| pending frames for an unknown key | 256 per origin, 30 s |
| MARK | ≥1 s apart, one repeat after 5 s, ≤20 entries |
| typing | ≥3 s apart, shown 6 s |
| history | 3000 messages restored |
| game timers | reveal 20 s, AUTO 20 / 30 / 40 s, SYNC 4 s |

---

## 12. Capacity (BPSK)

| Item | Airtime |
|---|---|
| Signed group frame, full | 26 + 64 B over a sealed pairwise frame's 37 B; sized to the same ~322 B on air |
| One group text, any N | 1 uplink + 1 downlink frame |
| The same text pairwise to N−1 peers | 2(N−1) frames plus SACKs |

---

## 13. Measured (simulation and GNU Radio over ZMQ)

| Test | Result |
|---|---|
| Keys at every node, 5 nodes from cold | 8.3–8.6 s |
| Group text, member → 4 others | 0.31–0.41 s; 1 frame up, 1 down |
| 8 nodes: message frames on air, group vs pairwise to 7 | 380 B vs 1781 B (4.7×) |
| 6 nodes, 10 % loss everywhere, 3 senders × 20 | all 60 at every node exactly once, in each sender's order |
| Group file, no loss, 100 kB to 2 / 5 receivers | 113–120 kb/s / 124 kb/s (240-B chained fragments) |
| Group file, 5 % loss on every link, to 5 receivers | 46–89 kb/s (60–100 kB) |
| Hub killed during a 50 kB group file | new hub, file intact at every live node |
| Chat after silence (r7 check, with eager keys and MARKs) | median 0.50 s, worst 0.50–0.52 s |
| Pure-Python Ed25519 | sign 1.7 ms, verify 2.6 ms |
| Dice, 60 000 rolls | χ² = 4.7 (5 dof) |
| Game over the frame simulator, 3 players + spectator hub, hub killed at roll 12 | 65 rolls to a winner, identical boards |
| Sample simulator (real modem, a node 14 dB weaker) | group text 0.2 s; 15 kB group file 2.3 s to all three |
| GNU Radio 3.10.9 over ZMQ, real node block | group text 0.5–1.5 s; 12 kB group file 2.5–3.0 s, delivered 2/2 |
| The generated Qt flowgraph (`bpsk_mac_pluto.py`, unchanged) over ZMQ with the r7.1 modules | elected, keyed, received a group text and a game table; no errors |
| Browser (Chromium, 3 live nodes) | 11.5 MB PNG sent as a 546 kB WebP; 2.6 s voice note = 2.2 kB; 115-roll game identical on all pages |

### 13.1 Suites

| Suite | New in r7.1 |
|---|---|
| `test_crypto.py` | Ed25519: RFC 8032 §7.1 vectors on both backends, malleability (s + L), cross-check |
| `test_group.py` | keys, airtime, receipts, loss, origin repair, tail loss, files, failover, signatures, outsiders, replay, late join, restart, efficiency, plaintext mode |
| `test_game.py` | dice, rules, protocol, disorder, fast-forward, AUTO, integrity flags, SYNC, a game over the air with failover |
| `test_r71_app.py` | history, receipts, typing, reactions, replies, non-Latin text, voice notes, HTTP API, Range |
| `test_r71_review.py` | one check per defect found in the code review: counter overflow, resynchronisation, unauthenticated stream start, replay after restart, slot squatting, forged fragments, cache poisoning, forged echo, unwritten bad files, idle files, single loss report, crafted JSON, ids across restarts, `/clear`, metadata and size limits, bounded state, bad destinations, BEGIN/STATE/NEW abuse |
| `test_ui_browser.py` | the UI in Chromium with 3 live nodes (needs Playwright) |
| `test_r7_link.py` | relay-blind check now by content: r7.1 nodes legitimately talk pairwise to hand out group keys |
| `test_r7_samples.py`, `test_zmq_gnuradio.py` | + group text and group file |

All r7 suites pass unchanged otherwise, on both crypto backends.

### 13.2 Not verified

Anything on the E200s; GNU Radio 3.10.12; Firefox and Safari (the browser
test ran Chromium; voice notes need MediaRecorder with Opus or MP4).

---

## 14. r7.2 hooks (QPSK)

Unchanged from SPEC_r7 §16. Group frames are ordinary link frames to the MAC
and PHY, so QPSK doubles their rate with no change to this layer.
