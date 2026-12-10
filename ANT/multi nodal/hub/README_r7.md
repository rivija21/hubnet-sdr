# BPSK Net Terminal · `r7-mac`

> **r7.1:** see [README_r7.1.md](README_r7.1.md) first. This file is kept for the parts of r7 that are unchanged.

r7 turns the two-node r5.4 link into a network of any number of nodes on
**one FDD channel pair**. One node becomes the **hub**: it transmits all the
time on the downlink and tells the others exactly when they may transmit on
the uplink. Every node runs the same program. The hub is elected, and if it
disappears another node takes over within ~2.5–3 s. Chat and files still go end
to end encrypted. The hub relays them without being able to read them.

The protocol is in [SPEC_r7.md](SPEC_r7.md). This file covers running it.

## What changed from r5.4

| | r5.4 | r7 |
|---|---|---|
| Nodes | 2 | 1–254 addresses, learned on air |
| Who transmits when | each node, all the time, on its own frequency | the hub's schedule (TDMA), sample-exact |
| Receiver | FLL + symbol sync + Costas (needs a continuous carrier) | burst receiver in numpy, locks on the first symbol |
| Uplink preamble | 384 B (64 B tuned) | 8 B |
| Peer address | `--peer-addr` | none: pick the peer in the UI |
| Frequencies | `--tx-freq` / `--rx-freq` per node | `--f-down` / `--f-up`, the same on every node; the MAC tunes the radio |
| Sequence numbers | 8-bit, window 32 | 16-bit, window 128 |
| Encryption sessions | the one peer, at start-up | per peer, when there is traffic for it |
| Wire format | r5.4 | r7 (link version 2): **no interoperation with r5.x** |

The frequency plan is unchanged: hub = r5.4 node A (TX 905.2 / RX 910.2 MHz),
member = r5.4 node B.

## Files

| File | Purpose |
|---|---|
| `bpsk_mac_pluto.grc` / `bpsk_mac_pluto.py` | the flowgraph: Pluto source → RRC → **BPSK MAC Node** → Pluto sink, plus Qt scopes |
| `bpsk_mac_pluto_node.py` | the node block (GRC embeds the same source) |
| `bpsk_node.py` | app + MAC + modem in one object, driven by sample blocks |
| `bpsk_phy.py` | DBPSK burst modem: modulator, receiver |
| `bpsk_mac.py` | hub/member MAC: MAP, grants, ranging, relay, election |
| `bpsk_link.py` | multi-peer Selective Repeat ARQ, file transfer |
| `bpsk_secure.py`, `bpsk_crypto.py` | Noise KK sessions per peer, ChaCha20-Poly1305 |
| `bpsk_keys.py` | key and roster tool |
| `bpsk_app.py`, `chat_ui.html`, `ui/` | chat model, peers, HTTP/SSE server, browser UI |
| `bpsk_offline_demo.py` | N nodes in real time with no radio, each with its own UI |
| `bpsk_mac_sim.py`, `bpsk_sample_sim.py` | frame-level and sample-level simulators |
| `bpsk_zmq_air.py`, `bpsk_zmq_node.py`, `bpsk_zmq_bench.py` | GNU Radio without radios: a ZMQ "air" and node processes |
| `test_*.py` | see [Tests](#tests) |

All files must sit in one directory.

## Keys for N nodes

Each node has its own private key, and every node needs every node's public
key:

```
python3 bpsk_keys.py init --addr 1 --name "Rivija"        # on node 1
python3 bpsk_keys.py init --addr 2 --name "Bench B"       # on node 2
python3 bpsk_keys.py init --addr 3 --name "Bench C"       # on node 3 ...
```

Each `init` prints an `add …` line. Collect them in one roster (on any one
machine), then give every node the same `keys/roster.json`:

```
# on the collecting machine (node 1 here): one add per other node
python3 bpsk_keys.py add --addr 2 --key <hex> --name "Bench B"
python3 bpsk_keys.py add --addr 3 --key <hex> --name "Bench C"
# copy node 1's keys/roster.json to node 2 and node 3 as ./roster.json, then there:
python3 bpsk_keys.py merge roster.json
```

The collecting machine needs no `merge`: its `keys/roster.json` is already
complete. `merge` only adds addresses missing from the local roster; an
address already present with the same key is counted as *already present*,
one with a different key is a *CONFLICT* and is kept as it was.

Compare fingerprints (`python3 bpsk_keys.py show`, or `/secure` in the chat)
across the bench. The hub admits only roster addresses. A new node later is
one more `init` on it and one more `add` everywhere else.

## Running on the E200s

On every node, with only its own address (and, optionally, a preferred hub):

```
python3 bpsk_mac_pluto.py --my-addr 1 --nickname "Rivija"  --uri ip:192.168.1.10 --role hub
python3 bpsk_mac_pluto.py --my-addr 2 --nickname "Bench B" --uri ip:192.168.1.10
python3 bpsk_mac_pluto.py --my-addr 3 --nickname "Bench C" --uri ip:192.168.1.10
```

`--role hub` is optional. Without it, the first node to find no hub becomes
hub, with lower addresses first. `--role member` keeps a node from ever being
hub.

The chat opens at `http://127.0.0.1:8088/` (`--http-port` to change it):

- The **left column** lists everyone in the roster, with who is on the air, who is the hub, and whose key is set up.
- **Click a peer** to open that conversation; the composer and attachments go to the selected peer.
- **Telemetry → Network (MAC)** shows this node's role, the hub, the loop latency and the last ranging error. On the hub it also shows a table of members with their timing error and SNR.
- **Console commands:** `/peers`, `/to <addr>`, `/mac`, `/secure [addr]`, `/stats`, `/nick`, `/sendfile <path>`.

The GNU Radio window keeps the RX spectrum, the transmit waveform (continuous
on the hub, bursts on a member), the received signal after the matched filter,
and a console box.

Other flowgraph parameters:

| Parameter | Default | Notes |
|---|---|---|
| `--f-down` / `--f-up` | 905.2e6 / 910.2e6 | must be the same on every node |
| `--cycle-ms` | 200 | the hub's value is the one that counts (it is in every MAP) |
| `--lead` | 2 | raised automatically if a member reports late grants |
| `--preamble` | 8 | uplink burst preamble, bytes |
| `--arq-window` | 128 | Selective Repeat window |
| `--rx-buffer` / `--tx-buffer` | 32768 / 8192 | Pluto buffers; they only set the first guess of the loop latency |
| `--security` / `--keys-dir` | 1 / keys | as r5.3 |

If you edit the `.grc`, regenerate `bpsk_mac_pluto.py` in your GRC (3.10.12).
The shipped `.py` came from `grcc` 3.10.9.

### Bench checklist

1. **One hub and one member first.** The member's Network pane should go *joining → Member* within a few seconds. The hub's member table should show a timing error of about ±2 samples. Check *Frame err*; if it is not ~0 with the 8-byte preamble, try `--preamble 16`.
2. **Manual RX gain on every node.** AGC attack would eat the start of each burst.
3. **Silent members still leak their LO on f_up.** With all members idle, look at the hub's spectrum. If that leakage comes within ~20 dB of your weakest member, raise TX attenuation.
4. **Add the other members one at a time.** Each join is logged on the hub.
5. **Ctrl-C the hub.** Another node takes over (the spectrum display swaps frequencies on it); chat continues after ~2.5 s.
6. **Restart the old hub.** It must join as a member and must not start a second network.

## Without hardware

**Several complete nodes, real time, browser UIs** (frame-level simulator):

```
python3 bpsk_offline_demo.py --nodes 4             # UIs on :8088 .. :8091
python3 bpsk_offline_demo.py --nodes 6 --kill 1    # node 1 (the hub) goes silent after 20 s
```

**The real GNU Radio block over ZMQ.** Each node runs in its own folder, with
its own `keys/`:

```
python3 bpsk_zmq_air.py --nodes 3 &
(cd n1 && python3 ../bpsk_zmq_node.py --index 0 --my-addr 1 --http-port 8090) &
(cd n2 && python3 ../bpsk_zmq_node.py --index 1 --my-addr 2 --http-port 8091) &
(cd n3 && python3 ../bpsk_zmq_node.py --index 2 --my-addr 3 --http-port 8092) &
```

`bpsk_zmq_bench.py` does the same for the full Qt flowgraph
(`bpsk_mac_pluto.py`), with the Pluto blocks swapped for ZMQ.

## Tests

| Command | Time | What |
|---|---|---|
| `python3 test_phy.py` | 2 s | modem: sync accuracy, AWGN vs theory, CFO, clock offset, collisions |
| `python3 test_mac.py` | 10 s | membership, ranging, throughput vs N, fairness, chat latency, contention, failover, split brain, Λ beyond the lead, overflow, roster |
| `python3 test_r7_link.py` | 3 s | multi-peer ARQ and files, seq wrap, blind relay, forgery, replay, restart |
| `python3 test_r7_regressions.py` | 1 s | the r5.2 defect reproductions, re-run on r7 |
| `python3 test_r7_samples.py` | 20 s | 4 nodes through the real modem with noise, CFO, a weak node, failover |
| `python3 test_crypto.py` | 2 s | primitives and the Noise reference transcript |
| `python3 test_zmq_gnuradio.py` | 15 s | 3 GNU Radio processes over ZMQ, driven through the HTTP API (needs gr-zeromq) |

All of them pass here. The simulator suites also pass with the pure-Python
crypto backend (`BPSK_CRYPTO=pure`). The GNU Radio test ran on GNU Radio
3.10.9.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| A member stays *joining* | Its ranging bursts are not decoded by the hub. Check the frequencies, then the hub's log (`[mac] node N joined`). If the hub decodes nothing on f_up, raise TX power or RX gain. A loop latency far from the guess still works, but may take a few tries. |
| *late grants* counting up | The loop latency exceeds the lead. The hub raises the lead by itself (`lead raised to …` in its log). Smaller `--rx-buffer` also helps. |
| Two nodes both say Hub | They cannot hear each other's downlink yet. The listening check resolves it within ~2–6 s once they can; if not, the nodes are on different `--f-down`. |
| Messages stay *queued* | The peer is not on the air, or the secure session is not up yet (lock icon on the peer row). They go out when it is. |
| `sample discontinuity … (RX overflow?)` in the log | The PC dropped samples. It is corrected automatically. If it repeats, close other programs or raise `--rx-buffer`. |

## Known limits

- **Not run on the E200s yet.** The burst receiver, the 8-byte preamble, the loop latencies and the LO leakage of idle members are all simulation-verified only (§15.3 of the spec).
- **Shared capacity.** Every byte between two members crosses the air twice, uplink then downlink. Total throughput is shared by everyone, about 155–160 kb/s at BPSK.
- **MAC control is not authenticated** (spec §11.3). Forging it is equivalent to jamming; data stays sealed and verified end to end.
- **No broadcast or group chat.** Sessions are pairwise.
