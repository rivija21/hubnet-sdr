# BPSK Net Terminal · `r7.1-group`

r7.1 keeps r7's network (one FDD channel pair, an elected hub, scheduled TDMA
uplink, end-to-end encrypted pairwise chat) and adds:

- **Everyone**: a group conversation for every node on the air. A message is
  transmitted once up and once down whatever the number of nodes (8 nodes:
  4.7× less airtime than sending it to each peer).
- **Snakes & Ladders** for 1–6 players in the group, on a classic board, with
  dice nobody can choose (not even whoever opened the table).
- **Chat extras:** history that survives a restart, read receipts, typing
  indicators, reactions, replies, group files, image downscaling in the
  browser, and voice notes.

The protocol is in [SPEC_r7.1.md](SPEC_r7.1.md) (changes against
[SPEC_r7.md](SPEC_r7.md)). This file covers running it. Modulation stays BPSK;
QPSK is r7.2.

**r7.1 does not talk to r7** (link frame version 3). Upgrade every node.

## Files (new or changed against r7)

| File | Purpose |
|---|---|
| `bpsk_group.py` | **new** · group channel: sender keys, signatures, reliable broadcast, repair, receipts, group files |
| `bpsk_game.py` | **new** · Snakes & Ladders: rules, commit–reveal dice, table protocol |
| `bpsk_history.py` | **new** · chat history in SQLite |
| `bpsk_crypto.py` | + Ed25519 (`cryptography`, or pure Python) |
| `bpsk_mac.py` | relays group frames once, caches them, answers repair requests |
| `bpsk_link.py` | version 3, frame types 0xD/0xE, `pull()` classes |
| `bpsk_app.py` | Everyone, envelope v2, replies, reactions, receipts, typing, history, game, new HTTP API |
| `ui/core.js`, `ui/game.js`, `ui/body.html`, `ui/peers.css`, `ui/game.css` | the UI; `python3 ui/build.py d` rebuilds `chat_ui.html` |
| `test_group.py`, `test_game.py`, `test_r71_app.py`, `test_r71_review.py`, `test_ui_browser.py` | **new** tests |

Everything else is r7's, unchanged. The GNU Radio flowgraph
(`bpsk_mac_pluto.grc` / `.py`) is unchanged: its block builds the node through
`bpsk_node.make_node`, which brings in r7.1.

## Keys

Same as r7: each node runs `init`, every node gets every node's public key.
The group channel needs **no extra keys**: each node hands its group key to
the others over the encrypted pairwise sessions, automatically. Every group
frame is signed by its sender (file fragments are hash-chained to a signed
header), so no member can write in another member's name.

```
python3 bpsk_keys.py init --addr 1 --name "Rivija"          # on node 1
python3 bpsk_keys.py add --addr 2 --key <hex> --name "Pasindu"
python3 bpsk_keys.py add --addr 3 --key <hex> --name "Sandaru"
# copy node 1's keys/roster.json to nodes 2 and 3 as ./roster.json; there:
python3 bpsk_keys.py merge roster.json
python3 bpsk_keys.py show            # compare fingerprints on every node
```

The node where you ran the `add` commands needs no `merge`.

## Running on the E200s

Exactly as r7:

```
python3 bpsk_mac_pluto.py --my-addr 1 --nickname "Rivija"  --uri ip:192.168.1.10 --role hub
python3 bpsk_mac_pluto.py --my-addr 2 --nickname "Pasindu" --uri ip:192.168.1.10
python3 bpsk_mac_pluto.py --my-addr 3 --nickname "Sandaru" --uri ip:192.168.1.10
```

Open `http://127.0.0.1:8088/`. To run without stored history:
`BPSK_HISTORY=0 python3 bpsk_mac_pluto.py ...`

## Using it

**Conversations.** *Everyone* is at the top of the left column and is
selected at start. It shows how many nodes are on the air and `keyed k/N`:
how many of them hold your group key. Each node hands out its key a few
seconds after joining, so the first group message goes out without waiting.
Click a person for a private conversation: end-to-end sealed between the two
of you, as in r7. `/to all` and `/to <address>` do the same from the keyboard.

**Receipts.**

| You see | Group | Private |
|---|---|---|
| ○ | queued (waiting for a grant) | queued |
| ✓ | relayed by the hub to everyone on the air | sent, waiting for the acknowledgement |
| ✓✓ | every node on the air when you sent it has it | acknowledged by the peer |
| `2/3 delivered · 1/3 seen` | who has it / who has had Everyone open since (hover for names) | — |
| `read` | — | the peer has had your conversation open since |

**Replies and reactions.** Hover a message (on a touch screen the buttons are
always shown): ↩ replies, quoting it; ☺ reacts. Click a reaction chip to add
or take back yours. Click a quote to jump to the original.

**Typing.** "Pasindu is typing…" appears above the composer.

**Files and images.** Drag, drop, paste or 📎, to the selected conversation,
the group included (sent once for everyone, checked with SHA-256). Photos are
downscaled to 1280 px (WebP) in the browser before they go on air. **HQ** in
the composer sends originals. 8 MB limit.

**Voice notes.** Click the microphone, speak (up to 60 s), click it again to
send, or *discard*. Opus at 12 kb/s: 10 s is about 15 kB. The browser asks
for the microphone once.

**History.** Kept in `chat_files/history.sqlite` and restored when the radio
starts again. It is **plaintext** on that disk; `/clear` deletes it.

### Snakes & Ladders

1. Click the **dice button** in the header (a dot on it means a table is open;
   red means it is your turn). **Open a table.**
2. Everyone else sees "… opened a Snakes & Ladders table" in *Everyone*; they
   click the dice button and **Join**.
3. Whoever opened the table clicks **Start**. The dice are set up from a
   secret of every player (a second or two), then the first player rolls.
4. **Roll** (or Space) on your turn. Tokens hop, climb ladders and slide down
   snakes. Exactly 100 wins, an overshoot bounces back, a 6 rolls again.
5. If someone is away, the table rolls for them after 20 s, so nobody can
   stall the game. Someone who joins the network mid-game is brought up to
   date automatically.

Anyone on the air can watch. The die never depends on who clicks, so nobody
can cheat by retrying.

### Console commands

`/to all`, `/to <addr>`, `/peers`, `/group` (group keys and repair counters),
`/game new|join|start|roll|cancel`, `/secure [addr]`, `/mac`, `/stats`,
`/clear`, `/nick`, `/sendfile <path>`, `/help`.

## Without hardware

```
python3 bpsk_offline_demo.py --nodes 3              # UIs on :8088 .. :8090
python3 bpsk_offline_demo.py --nodes 4 --kill 1     # hub goes silent after 20 s
python3 bpsk_offline_demo.py --nodes 3 --history    # keep history per node
```

Open the ports side by side: group chat, receipts, a game between the three
windows. Opening `chat_ui.html` straight from disk gives a demo mode with a
local game.

GNU Radio without radios (ZMQ) is as in r7: `bpsk_zmq_air.py` +
`bpsk_zmq_node.py`, or `bpsk_zmq_bench.py`.

## Tests

| Command | Time | What |
|---|---|---|
| `python3 test_phy.py` | 3 s | modem (unchanged) |
| `python3 test_mac.py` | 15 s | MAC (unchanged) |
| `python3 test_r7_link.py` | 3 s | pairwise link and security |
| `python3 test_r7_regressions.py` | 1 s | r5.2 defects on r7.1 |
| `python3 test_crypto.py` | 2 s | + Ed25519 (RFC 8032) on both backends |
| `python3 test_group.py` | 5 s | group channel: keys, loss, repair, files, failover, forgery, replay, late join, restart, airtime |
| `python3 test_game.py` | 3 s | dice, rules, protocol under disorder, cheating flags, sync, a game over the air with failover |
| `python3 test_r71_app.py` | 3 s | history, receipts, typing, reactions, replies, voice notes, HTTP API |
| `python3 test_r71_review.py` | 3 s | attacks and edge cases from the code review (forgery, replay, squatting, overflow, crafted input) |
| `python3 test_r7_samples.py` | 16 s | real modem: + group text and group file |
| `/usr/bin/python3.12 test_zmq_gnuradio.py` | 27 s | real GNU Radio block: + group text and group file (needs gr-zeromq) |
| `python3 test_ui_browser.py` | ~5 min | the UI in Chromium with 3 live nodes, a whole game (needs Playwright) |

All pass here, the simulator suites also with `BPSK_CRYPTO=pure`. Times are
wall clock on the test machine.

## Bench checklist (after r7's)

1. **Group keys.** With 3 nodes up, *Everyone* should read `keyed 2/2` on
   each within ~10 s.
2. **One group message.** `delivered 2/2` on the sender within a second; open
   *Everyone* on the others and it becomes `seen 2/2`.
3. **A group file** (100–300 kB) while chatting: chat stays responsive; the
   file arrives intact everywhere (`SHA …` badge).
4. **A game** across all three. Kill the hub mid-game: after failover the
   game continues where it was.
5. **Voice note** from each PC: check the microphone permission and playback.
6. **Restart a node.** Its history comes back, `keyed` recovers within
   seconds, and its new messages reach everyone.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Everyone shows `keying k/N` for long | Some peer is not reachable or not in your roster; `/group` and `/secure` show which |
| Group messages stay `sent`, never `delivered` | A node in the audience left, or cannot decrypt (key not yet received); it is fine once it rejoins |
| "a group frame from X could not be recovered" | X went off the air before others could ask it for a lost frame |
| A group file shows `corrupt` | The sender's data did not match its own checksum (damaged on its disk, or a faulty sender); nothing was saved |
| `INTERNAL ERROR in …` in the log | A bug in the group or game code was caught; the radio keeps running. Please keep the log |
| Microphone button says it cannot record | The browser has no MediaRecorder, or the page is not on `http://127.0.0.1` / `localhost` |
| No sound in the game | The speaker icon in the game window is off, or the browser blocked audio until you clicked |

## Known limits

- **Not run on the E200s.** Everything above is simulation and GNU Radio over ZMQ.
- **The hub reads group messages** because it is a member of the group; it
  still cannot read private conversations.
- **Group keys rotate only when a node restarts.**
- **History is plaintext on disk.**
- **Browsers:** tested in Chromium. Voice notes need MediaRecorder with Opus
  (Chrome, Edge, Firefox) or MP4 (Safari).
- **Shared capacity** as in r7: about 155 kb/s between any two nodes; a group
  message costs about the airtime of one private message, whatever N is.
