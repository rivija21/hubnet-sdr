# BPSK Link Terminal — application layer  ·  `r5.4-sr`

> **r5.4 replaces stop-and-wait with Selective Repeat ARQ** (window 32 by
> default) and makes the preamble and Pluto buffer sizes adjustable — see
> [Selective Repeat](#selective-repeat-r54) at the end. Both nodes must run
> r5.4; it does not interoperate with r5.3 or older.
>
> **r5.3 added end-to-end encryption** (Noise KK sessions, ChaCha20-Poly1305,
> X25519, forward secrecy). It is **on by default** and needs keys before the
> first run — see [Encryption](#encryption-r53) below. Everything else in this
> README up to that section describes the chat layer as it was in r5–r5.2.

A chat application layer on top of the existing full-duplex FDD BPSK PlutoSDR
link. The modem, the ARQ and the file protocol are unchanged in behaviour; what
is new is a structured event interface out of the link layer, an application
envelope, and a browser front end served by the flowgraph itself.

```
chat_ui.html          browser: transcript, telemetry, composer
    |  HTTP + Server-Sent Events on 127.0.0.1:<http_port>
bpsk_app.py           envelope, chat model, delivery receipts, HTTP server
    |  ('tx', bytes) / ('log', str) / ('evt', dict)
bpsk_link.py          addressing, stop-and-wait ARQ, file segmentation
    |  plaintext link frames
bpsk_secure.py        r5.3: Noise KK handshake, seal / open every frame
    |  sealed frames (PDU)
GNU Radio flowgraph   DBPSK modem, PlutoSDR / ANT-SDR E200
```

No third-party Python packages (the `cryptography` package is used for speed
if it happens to be installed, never required). The server is `http.server` plus Server-Sent
Events, so nothing has to be installed on the lab machine.

## Files

| File | Status | Purpose |
|---|---|---|
| `bpsk_link.py` | modified | link layer, now `r5-applayer`: message ids, structured events, opaque file metadata |
| `bpsk_app.py` | new | application envelope, chat model, receipts, telemetry, HTTP + SSE server |
| `chat_ui.html` | new | the front end, single self-contained file (light "Ledger" theme) |
| `ui/` | new | the sources the front end is built from, and three alternative themes |
| `bpsk_duplex_pluto_link_layer.py` | modified | GRC embedded block: PMT bridge, EVM/SNR estimator, server lifecycle |
| `bpsk_duplex_pluto.grc` | modified | two new parameters, one new connection |
| `bpsk_duplex_pluto.py` | modified | regenerated flowgraph, in step with the `.grc` |
| `bpsk_offline_demo.py` | new | run both nodes with no radio, over a simulated channel |
| `test_bpsk_link.py` | extended | two-node loopback test over a lossy virtual channel |
| `test_shim.py` | new | tests the GRC block with `pmt`/`gr` stubbed out |
| `test_shutdown.py` | new in r5.1 | shutdown-path regression test: the watchdog and the UI server must not outlive `stop()` |
| `test_regressions.py` | new in r5.2 | one reproduction per defect fixed in r5.2; fails on r5.1, passes on r5.2 |
| `bpsk_crypto.py` | **new in r5.3** | ChaCha20-Poly1305, X25519, HKDF: pure Python, or `cryptography` if installed |
| `bpsk_secure.py` | **new in r5.3** | keys + roster, Noise KK handshake, sessions, sealing, replay window |
| `bpsk_keys.py` | **new in r5.3** | key management CLI: `init`, `add`, `remove`, `merge`, `show` |
| `bpsk_zmq_bench.py` | **new in r5.3** | runs the real flowgraph with the Pluto blocks swapped for ZMQ + a channel model |
| `test_crypto.py` | **new in r5.3** | RFC 8439 / 7748 / 5869 vectors, Noise KK reference transcript, both backends |
| `test_arq.py` | **new in r5.4** | Selective Repeat: throughput, exactly-once in-order delivery, blackouts, restarts, forged sync |
| `test_secure.py` | **new in r5.3** | confidentiality, tampering, replay, impersonation, restart, rekey, forward secrecy |

All of them must sit in the same directory.

## Running it

First time only, on each node, create its key and exchange public keys (details
in [Encryption](#encryption-r53)):

```
python3 bpsk_keys.py init --addr 1 --name "Rivija"      # on node A
python3 bpsk_keys.py init --addr 2 --name "Bench B"     # on node B
# each prints an `add ...` line: run A's line on B and B's line on A
```

Node A:

```
python3 bpsk_duplex_pluto.py --my-addr 1 --peer-addr 2 \
    --tx-freq 905.2e6 --rx-freq 910.2e6 --uri ip:192.168.1.10 \
    --nickname "Rivija" --http-port 8088
```

Node B:

```
python3 bpsk_duplex_pluto.py --my-addr 2 --peer-addr 1 \
    --tx-freq 910.2e6 --rx-freq 905.2e6 --uri ip:192.168.1.10 \
    --nickname "Bench B" --http-port 8088
```

The chat opens in the default browser a moment after the flowgraph starts, at
`http://127.0.0.1:8088/`. The GNU Radio window stays up beside it with the
constellation, spectrum and time-domain scopes; its edit box is now a fallback
console for `/stats` and `/help`.

Set `open_ui` to `False` in the *BPSK Chat Node* block to stop it opening a
browser tab on every restart. The server binds `127.0.0.1` only.

Both nodes must speak the same wire format: with encryption on, both need
r5.3 and each other's keys; with `--security 0`, any r5.x works. The revision
and the security state are printed in the banner and shown in the telemetry
panel; a mismatched pair is otherwise indistinguishable from a bad channel. Text from an r4 node still appears in the transcript,
marked as coming from an unknown sender.

### Without hardware

```
python3 bpsk_offline_demo.py --loss 0.10
```

Two complete nodes on a simulated channel, at `http://127.0.0.1:8088/` and
`:8089/`. Same code path as the radio, so it is a fair rehearsal for a demo —
and useful for developing the UI without occupying the E200s.

Opening `chat_ui.html` directly as a file, with nothing serving it, puts the
page into a clearly marked demo mode with mock traffic. That is for looking at
the layout, not for testing the link.

### Tests

```
python3 test_bpsk_link.py     # two nodes, 15% frame loss, text + image + receipts
python3 test_shim.py          # GRC block, EVM estimator, server lifecycle
python3 test_shutdown.py      # teardown must be clean
python3 test_regressions.py   # the r5.2 fixes, one scenario each
python3 test_crypto.py        # r5.3: primitives against the RFC vectors
python3 test_secure.py        # r5.3: security properties, end to end
python3 test_arq.py           # r5.4: Selective Repeat
```

## What the UI shows

The transcript is set as a ruled log rather than as chat bubbles: each entry
carries the sender, the address, the time and the receipt in a fixed gutter, so
a screenshot of it reads as evidence rather than as a messenger.

- **Status bar** — peer reachability, SNR estimated from the recovered
  constellation, RX level, TX/RX goodput, frame error rate, transmit backlog.
- **Entries** — per message: `queued → sent → delivered`, retry count,
  fragment progress for attachments, and the receiver's CRC verdict.
- **Attachments** — an image is framed as a plate with a caption line giving
  its name, size and a save button; click it for the full-size view. A file
  still arriving shows a proportioned placeholder with the fragment counter
  rather than a broken image, and anything that is not an image becomes a card
  with an extension chip.
- **ARQ panel** — the whole `stats` dict live: frames, retransmissions, CRC
  failures, duplicates, drops, idle filler, repair rounds, queue depth.
- **Link log** — the same lines the GNU Radio console prints.

### Changing the theme

`chat_ui.html` is generated. Everything it does lives in `ui/core.js` and
`ui/body.html`; only the stylesheet distinguishes one theme from another, so
switching cannot change the behaviour or the API.

```
python3 ui/build.py d     # Ledger     - editorial, ruled entries   (current)
python3 ui/build.py a     # Studio     - modern product UI, indigo
python3 ui/build.py b     # Instrument - flat and dense, teal
python3 ui/build.py c     # Aurora     - airy, telemetry in a drawer
python3 ui/build.py       # write all four side by side, to compare
```

Each writes `chat_ui.html` next to the flowgraph. To adjust the current theme,
edit `ui/d_ledger.css` and run the build again.

Composer: Enter sends, Shift+Enter is a newline, files go in by drag-and-drop,
paste, or the clip button. `/nick <name>`, `/stats`, `/ping`, `/help`,
`/sendfile <path>`, `/clear`.

Attachments are kept in `chat_files/` next to the flowgraph — `tx_<id>_<name>`
for what you sent, `rx_<name>` for what arrived.

## Protocol additions

Nothing in the frame header changed. Two payloads gained structure.

**Application envelope**, inside the payload of a `DATA` frame:

| Bytes | Field |
|---|---|
| 0 | `0x9A` magic |
| 1 | app version (4b) \| app type (4b) — 1 = text, 2 = presence |
| 2–5 | message id, uint32 BE, sender-scoped |
| 6 | part index |
| 7 | number of parts |
| 8 | nickname length *N* |
| 9…9+N−1 | nickname, UTF-8 |
| rest | this part's payload |

A payload that does not start with `0x9A` is delivered as plain text from an
unknown sender, which is what keeps an un-upgraded node visible. Messages
longer than one fragment are split across parts and reassembled per
(source, message id).

**FILE\_START payload**, extended:

| Bytes | Field |
|---|---|
| 0–5 | file size (uint32 BE), fragment count (uint16 BE) |
| 6 | `0xA5` marker — absent on r4, which is how the old layout is detected |
| 7 | filename length |
| 8… | filename, UTF-8 |
| then | metadata length (uint16 BE) + JSON `{"n":nick,"m":mime,"i":id,"t":ts}` |

The link layer never parses the metadata blob; it hands it up verbatim.

## Signal quality

Input port 0 of the chat block takes the Costas loop output. Every 200 ms it
takes 4096 symbols, estimates the amplitude as `mean(|Re x|)`, forms the error
against the hard decision on the real axis, and reports

```
EVM = sqrt(mean|x - sgn(Re x)·A|²) / A          SNR ≈ −20·log₁₀(EVM)
```

Against synthetic AWGN this tracks the true SNR to within about 0.1 dB from
6 to 20 dB (`test_shim.py`). It is a receiver-side estimate that includes
timing jitter and residual phase error, not just thermal noise — which is the
number worth showing, since it is what the decoder actually sees. When the
symbol amplitude collapses the reading is cleared rather than left stale.

## Flowgraph changes

- *BPSK Link Layer* → *BPSK Chat Node*: new parameters `nickname`,
  `http_port`, `open_ui`, `tx_freq`, `rx_freq`, and a complex input port.
- New connection: `Costas Loop → BPSK Chat Node` (measurement only; the data
  path is untouched).
- New GRC parameters `nickname` and `http_port`.
- The Edit Box label now says it is a console.

The server and the watchdog thread still start on the first tick, not in
`__init__`, so GRC's validation pass never binds the port. `stop()` releases
it, so the flowgraph can be restarted without an "address already in use".


---

# r5.1-stable — what changed and why

A stabilisation release over `r5-applayer`. **No wire-format change**: `WIRE_COMPAT`
is still `r5`, so an r5.1 node interoperates with an r5 node. The banner will show
different `REVISION` strings — that is expected and is not a mismatch.

## The crash

The symptom was an intermittent GNU Radio crash with the browser showing
`radio process not reachable - reconnecting...` in red. That banner is
`EventSource.onerror` in the UI — it means the HTTP server stopped answering,
which means the flowgraph process died. It was never a radio fault.

**Cause 1 — the watchdog outlived `stop()`.** `_watchdog_loop` ran `while True:`
and `stop()` never signalled it, so it kept calling `message_port_pub` while the
runtime destroyed the block. Worse than a race: `stop()` freezes `_last_strobe`,
so the watchdog *engages* 250 ms into teardown and then publishes at 100 Hz.
Measured before the fix: **38 port publishes in the 600 ms after `stop()`**.
After: **0**.

**Cause 2 — a late message resurrected the block.** `stop()` set
`_server = None`, which `_ensure_running()` could not distinguish from "never
started", so any in-flight `rx_frame`, `tick` or `chat_in` re-bound the TCP port
and restarted the watchdog mid-teardown.

Both are fixed by a single `threading.Event` (`_halt`) that `stop()` sets first
and that every publish, handler and resource acquisition checks. `stop()` now
joins the watchdog before releasing anything, and is idempotent.

## Diagnosis was impossible before

`catch_exceptions` was `True` on the Options block, so **any** Python fault
stopped the flowgraph silently — no traceback, window still open but dead, HTTP
server gone, red banner. Every distinct bug presented identically. It is now
`False`: a fault prints a traceback naming the file and line.

## Full fix list

| # | Fix | Evidence |
|---|---|---|
| A | Watchdog exits on `stop()` and is joined | 38 → 0 publishes after stop |
| B | `_halt` guards `_ensure_running` and every handler | late message no longer re-binds the port |
| C | `catch_exceptions=False` | faults now produce a traceback |
| D | Attachment staging, fragmenting and queue building moved off the GNU Radio thread | 8 MiB file: **38.45 ms → 0.81 ms** on the radio thread |
| E | Incomplete multi-part text expires after `PART_TIMEOUT` (60 s) | `_rx_parts` 1 → 0 entries, operator told |
| F | Attachment token map bounded at `MAX_FILE_TOKENS` (1000) | 1250 registered → 1000 held |
| G | `rx_payload_bytes` counted after the duplicate check | duplicate frame: 200 B → 100 B |
| H | `pmt.intern` results cached; `_dispatch` runs up to 100 Hz | one allocation instead of one per publish |
| I | Inbound transfers keyed by source (`_rx_msgs`) | progress cannot be attributed to the wrong entry |

### D in detail

`send_file()` used to fragment the blob and build every transmit-queue entry on
the GNU Radio thread, inside the block lock. For an 8 MiB attachment that is
33 028 entries and ~38 ms — against a `queue_ahead` cushion of 30 ms and a Pluto
sink buffer of 8.19 ms, so the transmitter starved and the far end lost lock.

Now `ChatApp.submit()` stages to disk, calls `bpsk_link.segment()` and
`bpsk_link.build_file_items()` **on the calling thread** (an HTTP worker), and
hands the radio thread a finished list that goes in with one `deque.extend()`.
`/sendfile` from the console does the same on a one-shot worker thread.
Radio-thread cost is now flat in file size.

| Attachment | r5 radio thread | r5.1 radio thread |
|---|---|---|
| 1 MiB | 5.22 ms | 0.14 ms |
| 4 MiB | 19.33 ms | 0.40 ms |
| 8 MiB | 38.45 ms — **underrun** | 0.81 ms |

## Verification

```
python3 test_bpsk_link.py     # 15 checks - protocol, text, image, receipts
python3 test_shim.py          # 13 checks - GRC block, EVM, server lifecycle
python3 test_shutdown.py      # 10 checks - NEW: teardown must be clean
```

All 38 pass. `test_bpsk_link.py` produces results bit-identical to r5
(25.77 s simulated, 171 fragments, 73 retransmissions, 0 drops), which is the
evidence that none of these fixes changed protocol behaviour.

## Not changed

The modem, the framing, the scrambler, the CRC, the ARQ and the addressing are
untouched. Preamble sizing, multi-node support and windowing are r6 work.


---

# r5.2-stable — what changed and why

A second stabilisation release. **No wire-format change**: `WIRE_COMPAT` is still
`r5`, so r5.2 interoperates with r5 and r5.1. Every r5.1 fix (A–I above) was
re-verified and holds. The defects below were found by driving scenarios the
existing tests do not cover; each one is reproduced by `test_regressions.py`,
which fails on r5.1 and passes on r5.2.

| # | Defect in r5.1 | Seen as | Fix |
|---|---|---|---|
| J | FILE_NACK / FILE_DONE went to the **back** of the single TX queue | With a file going each way, the smaller transfer's verdict waited behind the peer's whole upload; the sender gave up after 8 × 3 s and marked a file it had delivered as **failed** — on a perfect channel | Two queues: replies and chat in `txq_hi` (replies at the front), bulk fragments in `txq` |
| K | Chat text queued behind file fragments | A line typed during a 200 kB upload was delivered **114 s** later | Chat/presence go through `txq_hi` → **0.2 s** |
| L | Receiver ignored a repeated FILE_END once the file was complete | FILE_DONE lost 6× in a row → sender reports **failed**, file is intact at the receiver | Receiver keeps the last verdict and repeats it |
| M | FILE_DONE names no transfer | A late verdict could complete the **next** file while its fragments were still queued | OK verdict is accepted only if its CRC matches the current transfer |
| N | `_purge_file_queue` removed every `file*` label | Our restart/give-up also deleted the NACK/DONE we owed the peer, stalling the other direction | Purge only our own bulk queue |
| O | In-progress transfer matched on (name, fragment count) only | A new `image.png` after an abandoned one inherited its fragments; one lost fragment became a **CRC failure** instead of a repair round | Match on the metadata blob too (it carries the sender's message id); the abandoned entry is shown as *incomplete* |
| P | Received files always written to `rx_<name>` | Two pasted screenshots (both `image.png`): the first entry silently showed the **second** picture | `rx_<name>`, then `rx_<name>-2`, … |
| Q | A failed middle part of a multi-frame text was overwritten by later ACKs | Entry stuck at a single tick for ever | `failed` is sticky for text |
| R | Untrusted filename / metadata used as-is | A CRC-valid FILE_START with a NUL in the name raised `ValueError` out of `on_rx`; JSON metadata that is not an object raised `AttributeError` | `clean_name()` in the link layer; metadata type-checked |
| S | Any exception escaping a handler now aborts the process | `catch_exceptions=False` turns one malformed frame into `std::terminate` | Handlers catch at the block boundary, print the full traceback, drop that input, keep running (tracebacks rate-limited) |
| T | `fetch()` rejects non-Latin-1 header values | Files named in Sinhala, Tamil, CJK or with an emoji could not be attached; the sanitiser also reduced `ඡායාරූපය.png` to `png` | Name percent-encoded by the page, decoded by the server; sanitiser keeps any script |
| U | Local HTTP server accepted any origin and any Host | Any web page open in the same browser could transmit on air (text/plain POST, no preflight); a DNS-rebinding page could read `/api/state` | Host must be loopback; POSTs with a foreign `Origin` refused; attachments served with `Content-Security-Policy: sandbox` and an RFC 5987 filename |
| V | `/stats` in the GNU Radio edit box printed nothing on the terminal | Fallback console silent when the browser is unavailable | Printed on the terminal as well as in the transcript |

### Notes

- **`catch_exceptions=False` is kept.** It is what surfaces faults outside this
  block. Inside it, the boundary guard (S) gives the same traceback without
  taking the radio down.
- **Queue priority changes behaviour, not protocol.** Stop-and-wait still has
  one frame in flight; the receiver never depended on chat and file frames
  being in order, and the sequence space is shared as before. File throughput
  with no chat traffic is unchanged (the 200 kB transfer in the bidirectional
  test takes the same 116 s on r5.1 and r5.2).
- `test_bpsk_link.py` is **not** bit-reproducible run to run: the FILE_START
  metadata carries a wall-clock timestamp, whose JSON length varies, which
  shifts the modelled airtime slightly. The r5.1 note claiming bit-identical
  results (25.77 s, 73 retransmissions) holds only for some runs.
- Not a defect, noted for r6: after a node restarts, its sequence numbers begin
  again at 0, so if the peer's last-seen sequence from it happened to be 0 the
  first new frame is ACKed and discarded as a duplicate. In practice that frame
  is the presence announcement. A per-boot session identifier removes this;
  the encryption work provides one.


---

# Encryption (r5.3)

`r5.3-secure` seals every frame end to end. Only the two nodes of a pair can
read or forge their traffic, and a third node on the channel can't, even one
holding a valid key of its own. Recording the air and stealing a node's key
later does not decrypt past sessions.

| Property | How |
|---|---|
| Confidentiality of content **and frame type** | ChaCha20-Poly1305 over the whole inner frame (type, seq, ack, flags, payload) |
| Integrity + authenticity of every frame, **ACKs included** | Poly1305 tag; forged or altered frames are dropped before the link layer sees them |
| Isolation between nodes | a separate session per pair, keyed from that pair's X25519 keys |
| Forward secrecy | Noise KK handshake with ephemeral keys; new session every 10 min |
| Replay protection | fresh 64-bit counter per transmission; 2048-frame window; replays dropped, **not ACKed** |
| Fails closed | no session or no keys → nothing is sent except the carrier filler |

## Setting up keys

Each node has one private key that never leaves it, and every node shares the
same **roster** of public keys. The roster holds nothing secret.

```
# on node A                                   # on node B
python3 bpsk_keys.py init --addr 1 --name A    python3 bpsk_keys.py init --addr 2 --name B
```

Each `init` prints the node's public key, a fingerprint, and an `add` line for
the other nodes:

```
# on node B (A's line)                        # on node A (B's line)
python3 bpsk_keys.py add --addr 1 --key <64 hex> --name A
                                              python3 bpsk_keys.py add --addr 2 --key <64 hex> --name B
```

**Then compare fingerprints across the bench.** Run `python3 bpsk_keys.py show`
on both nodes, or `/secure` in the chat, and read the four-group codes aloud.
If they match, nobody substituted a key in transit. A roster file can also be
copied and merged (`bpsk_keys.py merge roster.json`); conflicting keys are
reported, never silently overwritten.

Files, in `keys/` next to the flowgraph (`--keys-dir` to change it):

| File | Contents |
|---|---|
| `node_<addr>.key` | this node's X25519 private key, hex, mode 600: **never copy it** |
| `roster.json` | `{"network": ..., "nodes": {"<addr>": {"public_key": hex, "name": ...}}}` |
| `node_<addr>.state` | last handshake timestamp, so it keeps increasing across restarts |

The `network` name is bound into every handshake, so two labs using the same
addresses can't cross-connect. Keys are never created automatically: GRC
instantiates the block on every validation, and that must not leave key files
behind. Restart the flowgraph after editing the roster.

## Running

Encryption is on by default (`--security 1`). Use `--security 0` to talk to an
r5 / r5.1 / r5.2 node: r5.3 is then byte-identical on air to r5. In GRC these are
the *Encryption (1/0)* and *Key directory* parameters.

What you see:

- **Banner**: `security: ON  Noise_KK_25519_ChaChaPoly_SHA256 [backend]  my key …  peer 2 key …`
- **Header**: a lock under the peer's name, reading *securing link…* (amber), *end-to-end encrypted* (green) or *peer key missing* / *key error* (red).
- **Transcript**: a line when the session comes up, with the peer's fingerprint, and an **E2E** badge on each message.
- **Encryption pane**: suite, backend, both fingerprints, session age, next rekey, sealed/opened counts, authentication failures, replays, refused plaintext.
- **`/secure`**: the same, in the transcript and on the terminal.

Messages typed before the session is up wait in the queue and go out sealed
once it is. Nothing is ever sent in the clear. From power-on, the session
normally comes up within about 2 s.

## Design

```
LinkState  --plaintext frame-->  SecureLink.protect  --FT_SEALED-->  radio
LinkState  <--plaintext frame--  SecureLink.accept   <--any frame--  radio
```

`LinkState` is unchanged in what it sends and expects. It gained one gate: it
pumps nothing while there is no session. It never sees a key.

**Handshake: `Noise_KK_25519_ChaChaPoly_SHA256`** (Noise spec rev. 34). KK
means both sides already know each other's static key from the roster:

```
-> e, es, ss     HS_INIT  (0x9)   initiator's timestamp, session index, boot id   67 B
<- e, ee, se     HS_RESP  (0xA)   responder's session index, boot id              63 B
```

Why KK:

- It needs one round trip.
- It authenticates both sides.
- Static keys are never transmitted.
- The transport keys come from the ephemeral-ephemeral DH, which gives forward secrecy.

The Noise prologue binds the protocol version, the network name and both
addresses.

**Transport frame** (outer link type `FT_SEALED` = 0x8):

| Bytes | Field | |
|---|---|---|
| 0 | version | clear, authenticated (AAD) |
| 1 / 2 | origin / final destination | clear, authenticated: end-to-end, a relay may not change them |
| 3–6 | receiver's session index | clear, authenticated |
| 7–14 | counter, uint64 BE | clear, authenticated: the nonce |
| 15… | ChaCha20(type, seq, ack, flags, payload) + 16-byte tag | encrypted |

That is 35 bytes of overhead per frame. The outer link header carries only
addresses, with seq, ack and flags zeroed. An observer can't tell a chat line
from a file fragment or an ACK except by length.

**Session rules:**

- **Responder confirmation.** The responder does not transmit on a new session until the initiator has used it; the initiator sends a sealed keep-alive at once. So a replayed HS_INIT can't move the responder onto a session nobody can finish. HS_INIT timestamps must also increase per initiator.
- **Rekeying.** The initiator rekeys every 10 min, make-before-break. The replaced session still decrypts for 30 s, and no session is ever used after 30 min.
- **Simultaneous initiation.** The lower address wins; the other node drops its attempt and answers.
- **Restarts.** A restart is detected from the boot id carried in the handshake. The peer then resets its per-peer receive state, which also fixes the old duplicate-suppression issue where a restarted node's first frame, seq 0, could be discarded.
- **Handshake retries.** Handshake frames aren't ARQ'd. SecureLink retries them itself with a fresh ephemeral each time, backing off 1 → 2 → 4 → 5 s.
- **Held retransmissions.** While there is no session, an in-flight frame is held for up to 15 s without spending retries.

## Threat model

| Protected against | Not protected against |
|---|---|
| Eavesdropping on any frame | **Traffic analysis**: addresses, frame lengths and timing are visible |
| Forged or modified frames, forged ACKs | **Jamming** / denial of service |
| Replay of frames or handshakes | A **compromised node PC**: plaintext is on its screen, `chat_files/` on its disk, the key file in `keys/` |
| A third node, even one in the roster, impersonating another | A wrong public key in the roster, if fingerprints are never compared |
| Later theft of a static key (past sessions stay sealed) | Timing side channels in the pure-Python backend (it is not constant-time) |
| Web pages in the same browser reading or sending through the local UI (Host/Origin checks, r5.2) | — |

The IDLE filler stays broadcast and unauthenticated. It carries no data and
only keeps the carrier up, so a spoofed one can at most make *peer reachable*
light up. The lock indicator is driven by the authenticated session, not by
that.

## Performance (measured)

| | pure Python | `cryptography` |
|---|---|---|
| Seal / open a 275-byte frame | 0.32 ms | 0.003 ms |
| One X25519 operation | 1.1 ms | < 0.1 ms |
| Radio-thread call, p99, during a 60 kB transfer | 0.6 ms | 0.1 ms |
| Radio-thread call, worst (answering a handshake) | 7.4 ms | 1.0 ms |

Even the worst case is well inside the 30 ms `queue_ahead` cushion, so no
worker thread is needed. Airtime: +35 bytes per frame, i.e. +4.8 % on a
256-byte fragment and +7.4 % on an ACK. In the simulated stop-and-wait
transfers, end-to-end time stayed within ±5 % of plaintext, because the cycle
is dominated by ARQ and filler timing rather than frame length.

## Verification

| Suite | Checks | What it establishes |
|---|---|---|
| `test_crypto.py` | 38 | RFC 8439 (block, encryption, Poly1305, AEAD), RFC 7748 (both §5.2 vectors, 1 and 1000 iterations, §6.1), RFC 5869; a Noise KK transcript from the independent `noiseprotocol` reference; pure Python == `cryptography` on 350 random cases |
| `test_secure.py` | 31 | Staggered start-ups converge on one session. Nothing readable on air (text, filename, MIME, nickname, file bytes). Tampered frames rejected; replays dropped, not ACKed; handshake replay refused. A third node with a valid key can neither read nor impersonate; a node missing from the roster is refused. Restart recovers. Rekeying mid-transfer (13 sessions, file intact). Static keys plus a full recording open nothing. Lossy handshake recovers. Plaintext refused. |
| `test_bpsk_link.py` | 31 | The original scenario, run twice: plaintext and encrypted |
| `test_shim.py` | 17 | Adds: encryption on by default; no key → nothing sent in the clear; handshake goes out once keyed |
| `test_regressions.py`, `test_shutdown.py` | 29 + 10 | Unchanged r5.2 behaviour |

All suites pass with `BPSK_CRYPTO=pure` and with `BPSK_CRYPTO=native`.

**In GNU Radio itself (3.10.9 here):**

- `grcc` compiles `bpsk_duplex_pluto.grc` cleanly.
- Two copies of the generated flowgraph ran as separate processes through `bpsk_zmq_bench.py`: the real DBPSK modem, a channel with a 2 kHz carrier offset, 20 ppm clock offset and AWGN, one node on the pure-Python backend and one on `cryptography`.
- Results: secure session in 2 s, matching fingerprints, text both ways, a Sinhala-named file byte-identical, SNR read as 24 dB from the Costas output, and clean exits on SIGTERM.
- At higher noise (1.6 % frame errors, 17 retransmissions), everything still arrived intact.

**Not verified here:**

- Over the air on the E200s.
- GNU Radio 3.10.12 specifically. The shipped `bpsk_duplex_pluto.py` follows the 3.10.12 generator layout; if in doubt, regenerate it from the `.grc` in your GRC.

### Bench checklist

1. Run r5.2 or r5.3 with `--security 0` on both nodes first, to confirm the RF side is unchanged.
2. Run `bpsk_keys.py init` on each node, exchange the `add` lines, and compare fingerprints.
3. Start both nodes with encryption on. The lock should turn green within a few seconds.
4. Send text and an image. Check `/secure`: *auth failures* and *replays* should be 0.
5. Restart one node. The session should re-key by itself, and the next message should arrive.
6. Run one node with `--security 0`. Its messages must be refused, and *unencrypted refused* should count them.

## Notes for r6 (multi-node)

- `SecureLink` already keeps sessions **per peer address** and takes a list of peers. The roster scales to 254 nodes, and adding a node is one `init` on it and one `add` everywhere else. The two-node assumption lives in `LinkState` (one `peer_addr`), not in the security layer.
- **Relays (hub / mesh).**
  - Origin and final destination are inside the authenticated header, and the outer link header is free for hop addressing. A relay can forward an `FT_SEALED` frame untouched without holding its keys.
  - The receiver checks the sealed origin against the session, not the outer source, so no receiver change is needed.
  - ARQ per hop would need hop-level ACKs sealed with the relay's own pair session; that's an r6 design decision.
- **Broadcast / CSMA control traffic.** Pairwise sessions can't authenticate a frame to everyone. If r6 needs broadcast data or authenticated control frames (RTS/CTS, beacons), add a group key or signatures. Not implemented here.
- **CSMA airtime.** Sealed frames are 35 bytes longer and handshakes add two short frames per pair every 10 minutes. Size backoff slots and the airtime model accordingly; `LinkState.seal_overhead` already feeds the airtime model.

## Files changed in r5.3

- `bpsk_link.py`:
  - `on_frame()` split out of `on_rx()`.
  - Transmit gate (`tx_gate`) and `seal_overhead` in the airtime model.
  - `note_tx()` for handshake frames, `kick()`, and `reset_peer()`.
  - Frame types 0x8–0xA reserved; `HOLD_LIMIT`.
- `bpsk_app.py`:
  - `security` / `keys_dir` parameters; fails closed on a key error.
  - Seals in `_consume()`, opens in `on_rx()`.
  - Security events and system lines, `/secure`, `security` in the telemetry, `secure` flag on messages.
- `bpsk_duplex_pluto_link_layer.py`: `security` and `keys_dir` block parameters, and the security line in the banner.
- `bpsk_duplex_pluto.grc` / `.py`: two new flowgraph parameters, `security` (1/0) and `keys_dir`, passed to the block.
- `bpsk_offline_demo.py`: provisions demo keys; `--insecure` to disable encryption.
- `ui/`: lock indicator, Encryption pane, E2E badge, `/secure` hint; `chat_ui.html` rebuilt.


---

# Selective Repeat (r5.4)

`r5.4-sr` keeps several frames in flight instead of one. The receiver buffers
anything that arrives out of order, and only lost frames are resent. Delivery
to the application stays exactly-once and in order. Nothing else changed: the
file protocol, the chat envelope and the encryption behave as in r5.3.

## Why Selective Repeat and not Go-Back-N

Take the bench's measured 9.3 % frame loss and a window of 8 frames:

- Go-Back-N resends the whole window after every loss, so it is about 55 % efficient.
- Selective Repeat resends only the lost frame, so it is about 91 % efficient.

The difference grows with the window.

## Measured in simulation

Setup: encrypted, 100 kB file, 256-byte fragments, and +41 ms one-way latency
to model the Pluto buffers (32768-sample RX and 8192-sample TX at 1 MSPS).

| Configuration | 0 % loss | 9.3 % loss |
|---|---|---|
| Stop-and-wait, 384-byte preamble (r5.3) | 10.5 kb/s | 6.4 kb/s |
| Selective Repeat W = 32, 384-byte preamble | **75.1 kb/s** | **66.4 kb/s** |
| Stop-and-wait, 64-byte preamble | 18.9 kb/s | 9.3 kb/s |
| Selective Repeat W = 32, 64-byte preamble | **148.1 kb/s** | **110.3 kb/s** |

Two things stand out:

- **The window gives about 7×.** Under stop-and-wait each frame waits a full round trip, about 200 ms on hardware.
- **The short preamble only pays off once the window is on.** Under stop-and-wait it saves about 25 ms of a ~200 ms cycle. With the channel kept full, it doubles efficiency.

## How it works

**Sender:**

- Up to `window` frames are unacknowledged at once (1–64; 1 = stop-and-wait). Sequence numbers are still 8-bit.
- Each frame has its own timer, as in r5.3: `ack_timeout` after it leaves the antenna.
- **Fast retransmit.** The channel delivers frames in order, so a frame still unacknowledged when a later frame *has* been acknowledged was lost. It is resent at once rather than after the timeout. In tests, 85–100 % of recoveries were fast.
- **Pacing.** At most two frames' worth of airtime is queued ahead of the radio. That keeps the channel full without leaving the ACKs this node owes the peer stuck behind a whole window of its own data.

**Receiver:**

- Frames within 128 of the next expected sequence number are new and are buffered. Anything else is old: a duplicate, whose ACK was lost.
- Buffered frames are delivered in order as gaps fill, so the file protocol and multi-part text work unchanged.

**SACK (selective ACK):**

- One ACK carries the receiver's next expected sequence number, which covers everything before it cumulatively. It also carries a 127-bit bitmap of what is buffered beyond that point.
- Receivers send at most one SACK per `ack_gap` (30 ms) and cover everything received so far. A lost SACK is therefore covered by the next one: in the test, half of all ACKs were dropped and **nothing** was retransmitted.

**Window base in every frame:**

- Each data frame carries the sender's oldest unacknowledged sequence number, in the header byte stop-and-wait left unused.
- If the sender gives up on a frame after `max_retries`, the receiver sees the base move past it. It delivers what it holds, skips the gap and carries on, where it would otherwise wait for ever.
- If the sender has nothing further to send, three unicast *sync* frames carry the new base.
- Sync frames are sealed with encryption on. A broadcast frame can never move the window, because a forged move would make the receiver skip frames and then acknowledge them as old.

**Restarts:**

- The header's spare flag bits carry a 6-bit sender epoch, random at each start-up.
- A new epoch means the peer restarted and its sequence numbers began again at 0, so the receiver resets its window for that peer.
- With encryption on, the handshake's boot id does the same (r5.3), independently.
- Frames with epoch 0 come from r5.3 or older. They are ignored, not allowed to disturb a live window.

**Head-of-line blocking.** In-order delivery means messages behind a lost frame wait until it is recovered. A fast retransmit takes one round trip. An abandoned frame takes up to `(max_retries+1) × ack_timeout`, 3 s by default, and the later messages are then released.

## Parameters (GRC and command line)

| Parameter | Default | Notes |
|---|---|---|
| `arq_window` / `--arq-window` | 32 | 1 = stop-and-wait. It should cover about 2 round trips of frames (~200 ms ÷ 24 ms ≈ 8 per round trip on hardware). Named `arq_window` because a GRC variable called `window` would shadow `gnuradio.fft.window`, which the spectrum sink uses. |
| `preamble_size` / `--preamble-size` | 384 | Bytes before every frame. The carrier is continuous (idle filler), so the loops stay locked and **64** decoded cleanly in the GNU Radio test. Lower it step by step on the bench while watching the frame error rate. |
| `postamble_size` / `--postamble-size` | 64 | 16 worked in the GNU Radio test. |
| `rx_buffer` / `--rx-buffer` | 32768 | Pluto RX buffer in samples; 33 ms of latency at 1 MSPS. Smaller cuts the round trip, but watch the terminal for `O` (overflow). |
| `tx_buffer` / `--tx-buffer` | 8192 | Pluto TX buffer; watch for `U` (underflow). |

The airtime model follows `preamble_size` and `postamble_size` automatically,
because `overhead = preamble + postamble + 12`.

The ARQ panel gained *ARQ window / in flight*, *oldest unacked*, and *fast retx / skipped*.

## Verification

- `test_arq.py`: 22 checks.
  - Throughput is 4.6× over stop-and-wait on a clean channel and 8.8× at 9.3 % loss.
  - At 20 % loss both ways, with files and 50 chat messages in each direction, every message arrived exactly once and in order, and sequence numbers wrapped past 255.
  - Half of all ACKs lost caused no retransmissions.
  - After a 6 s blackout, frames were abandoned and skipped, chat resumed, and the file completed by file-level repair.
  - Held frames were released when nothing else was sent.
  - A plaintext restart was detected by its epoch.
  - A forged broadcast sync was ignored.
  - Window 1 behaves as stop-and-wait, and encryption shows no authentication failures or replays.
- All earlier suites still pass, with both crypto backends. Two tests that reached into the removed stop-and-wait internals were updated. One check changed meaning: frames from r5.3-or-older nodes are now ignored rather than shown.
- In real GNU Radio (3.10.9, `grcc`-compiled `.grc`, two processes over `bpsk_zmq_bench.py`), a 60 kB file arrived intact with window 1, with window 32, and with window 32 plus a 64-byte preamble and 16-byte postamble. Both processes shut down cleanly.
  - On a lossy channel in the same setup (SNR ≈ 6.8 dB, most data frames needing a resend), the 60 kB file took 9.8 s with window 32 and 242.7 s with window 1, both intact. 268 of the 273 recoveries were fast retransmits. Stop-and-wait pays the full 0.5 s `ack_timeout` for every loss; Selective Repeat pays about one round trip.
  - The bench is a functional test, not a timing one. Its throttle lets samples through faster than real time after idle spells, and it has no Pluto buffer latency. Measure throughput on the hardware.

## Bench checklist

1. Tune RX gain and TX attenuation first. The frame error rate limits every ARQ scheme.
2. Run `--arq-window 1` and then `--arq-window 32` with the same file. Compare the *TX* tile and the transfer time.
3. Lower `--preamble-size` in steps, 384 → 192 → 128 → 64, on both nodes. Stop where the frame error rate starts to rise.
4. Optionally try `--rx-buffer 8192 --tx-buffer 4096`. Keep them only if the terminal shows no `O` or `U`.
