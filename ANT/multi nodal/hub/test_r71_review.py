"""r7.1 hardening: one or more checks per defect found in the code review.

    python3 test_r71_review.py

Mostly unit level (GroupLink, Mac, ChatApp, SnakesManager driven directly),
so each attack is exactly the one described.
"""

import json
import os
import shutil
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bpsk_app as A                                            # noqa: E402
import bpsk_crypto as C                                         # noqa: E402
import bpsk_game as GM                                          # noqa: E402
import bpsk_group as GR                                         # noqa: E402
import bpsk_link as L                                           # noqa: E402
import bpsk_mac as M                                            # noqa: E402

FAILURES = []
TMP = tempfile.mkdtemp(prefix='r71rev_')


def check(label, cond, detail=''):
    print('  [%s] %s%s' % ('PASS' if cond else 'FAIL', label,
                           (' - ' + detail) if detail else ''), flush=True)
    if not cond:
        FAILURES.append(label)


# --------------------------------------------------------------- helpers
def node(addr, online):
    g = GR.GroupLink(addr, secure=True, network='review', rx_dir=TMP)
    g.online = set(online) - {addr}
    g.can_send = lambda: True
    g.hub = 9
    return g


def give_key(src, dst, now=0.0):
    """src hands its key to dst (what AT_GKEY over Noise does)."""
    act = src._send_key(dst.my_addr, now)[0]
    out = dst.on_pair(src.my_addr, 'gkey', act[3], now)
    src.peers[dst.my_addr]['state'] = 'acked'
    return out


def env(text, mid):
    return A.pack_envelope(A.AT_TEXT, mid, 0, 1, 'n', text.encode())


def pull_all(g, now=10.0):
    frames = []
    while True:
        got = g.pull(now, lambda n: True, False) + g.pull(now, lambda n: True,
                                                          True)
        if not got:
            break
        frames += got
        for raw in got:                 # echo at once: keep the window open
            g.on_frame(L.parse(raw), now)
    return frames


def feed(g, raw, now=10.0):
    return g.on_frame(L.parse(raw), now)


def texts(actions):
    out = []
    for a in actions:
        if a[0] == 'evt' and a[1].get('e') == 'g_app':
            e = A.unpack_envelope(a[1]['env'])
            out.append(e['body'].decode())
    return out


def forge(by, victim, ctr, itype, body, sign=True, flags=0):
    """A frame in victim's name, sealed with victim's sender key (which every
    member holds), optionally signed with the forger's own key."""
    info = by.peers[victim.my_addr]['keys'][victim.kid]
    fl = flags | (GR.GF_SIGNED if sign else 0)
    head = struct.pack('!BBBHI', GR.GVER, victim.my_addr, fl, victim.kid, ctr)
    ct = C.aead_encrypt(info['key'], GR._nonce(fl, ctr), bytes([itype]) + body,
                        by._aad(head))
    pl = head + ct
    if sign:
        pl += C.ed25519_sign(by.sseed, by._aad(pl))
    return L.build(L.FT_GROUP, L.BROADCAST, victim.my_addr, 0, 0, pl, 0, 1)


# ---------------------------------------------------------------- group
def t_counter_overflow():
    print('\n--- 1: a key message with start = 2^32 - 1')
    a, b = node(1, [1, 2]), node(2, [1, 2])
    body = struct.pack('!HI', a.kid, 0xFFFFFFFF) + a.skey + a.spub
    b.on_pair(1, 'gkey', body, 0.0)
    check('refused: no stream, no key',
          a.kid not in b.peers[1]['keys'] and (1, a.kid) not in b.streams)
    give_key(a, b)
    a.rel_next = 0xFFFFFFF0
    a.send_app(env('x', 1), 0.0)
    raws = pull_all(a)
    feed(b, raws[0])
    try:
        for t in range(5):
            b.on_tick(20.0 + t)
        ok = True
    except Exception as exc:                            # noqa: BLE001
        ok = False
        print('     ', exc)
    check('a frame near the end of the counter cannot break the tick', ok)


def t_far_behind():
    print('\n--- 2: a node that missed more than 8192 frames resynchronises')
    a, b = node(1, [1, 2]), node(2, [1, 2])
    give_key(a, b)
    for i in range(9011):
        a.send_app(env('m%d' % i, i + 1), 0.0)
    raws = pull_all(a)
    got = []
    for r in raws[:11]:
        got += texts(feed(b, r))
    acts = feed(b, raws[8744])          # 8733 ahead: resynchronise
    for r in raws[8488:]:               # the backfill comes by repair
        acts += feed(b, r)
    got += texts(acts)
    st = b.streams[(1, a.kid)]
    lost = [x for x in acts if x[0] == 'evt' and x[1]['e'] == 'g_lost']
    check('it jumps ahead, keeps %d frames to repair, delivers again (next '
          '%d, %d texts after the jump)' % (GR.JUMP_BACKFILL, st.next,
                                            len(got) - 11),
          st.next == 9011 and got[-1] == 'm9010'
          and len(got) == 11 + (9011 - 8488))
    check('and says how much it skipped (%s)' % [x[1]['count'] for x in lost],
          lost and lost[0][1]['count'] == 8488 - 11)


def t_pending_start():
    print('\n--- 3: an outsider cannot move a stream\'s start')
    a, b = node(1, [1, 2]), node(2, [1, 2])
    a.rel_next = 20000
    junk = L.build(L.FT_GROUP, L.BROADCAST, 1, 0, 0,
                   struct.pack('!BBBHI', 1, 1, GR.GF_SIGNED, a.kid, 0)
                   + os.urandom(120), 0, 1)
    feed(b, junk, 0.0)
    give_key(a, b)
    st = b.streams[(1, a.kid)]
    check('junk held before the key does not set the start (next %d)'
          % st.next, st.next == 20000)
    a.send_app(env('real', 1), 0.0)
    check('the real stream is received',
          texts(feed(b, pull_all(a)[0])) == ['real'])


def t_replay_after_restart():
    print('\n--- 4: the origin restarts; its old frames are replayed')
    a, b = node(1, [1, 2]), node(2, [1, 2])
    give_key(a, b)
    for i in range(4):
        a.send_app(env('old %d' % i, i + 1), 0.0)
    old = pull_all(a)
    shown = []
    for r in old:
        shown += texts(feed(b, r))
    a2 = node(1, [1, 2])                         # the new process
    give_key(a2, b)
    again = []
    for r in old:
        again += texts(feed(b, r, 20.0))
    check('4 shown once, none again after the restart (%d)' % len(again),
          len(shown) == 4 and not again)
    check('the old key is gone', len(b.peers[1]['keys']) == 1)


def t_squatting():
    print('\n--- 5: a member squats another member\'s next frame')
    a, b, c = node(1, [1, 2, 3]), node(2, [1, 2, 3]), node(3, [1, 2, 3])
    for x, y in ((a, b), (a, c), (c, b)):
        give_key(x, y)
    nxt = a.rel_next
    for itype, body, sign in ((GR.GI_TYPING, b'', False),
                              (GR.GI_FDATA, struct.pack('!IH', 7, 0)
                               + bytes(16) + b'junk', False),
                              (GR.GI_APP, env('forged', 9), True)):
        feed(b, forge(c, a, nxt, itype, body, sign=sign))
    a.send_app(env('the real one', 1), 0.0)
    got = texts(feed(b, pull_all(a)[0]))
    st = b.streams[(1, a.kid)]
    if not got:
        # The junk FDATA was due first: it fails its chain, the slot reopens,
        # and the genuine frame (from a repair) fills it.
        got = texts(feed(b, a.history[nxt][0]))
    check('the genuine signed frame wins the slot (%s)' % got,
          got == ['the real one'] and st.next == nxt + 1)


def t_file_chain():
    print('\n--- 5b: forged fragments inside a real group file')
    a, b, c = node(1, [1, 2, 3]), node(2, [1, 2, 3]), node(3, [1, 2, 3])
    for x, y in ((a, b), (a, c)):
        give_key(x, y)
    data = os.urandom(5000)
    frags = [data[i:i + 240] for i in range(0, len(data), 240)]
    import hashlib
    a.send_file(77, 'f.bin', len(data), frags, hashlib.sha256(data).digest(),
                b'{"name":"f.bin"}', 0.0, mid=5)
    raws = pull_all(a)
    acts = []
    for i, r in enumerate(raws):
        h = GR.parse_head(L.parse(r)['payload'])
        if 1 <= i <= 4:      # c gets in first with junk for fragments 0-3
            bad = struct.pack('!IH', 77, i - 1) + bytes(16) + os.urandom(240)
            acts += feed(b, forge(c, a, h[3], GR.GI_FDATA, bad, sign=False))
        acts += feed(b, r)
    done = [x[1] for x in acts if x[0] == 'evt' and x[1]['e'] == 'g_file_done']
    path = done and done[0].get('path')
    check('the file arrives intact despite forged fragments',
          done and done[0]['ok'] and open(path, 'rb').read() == data)


def t_cache_poison():
    print('\n--- 6: junk first in the hub cache')
    cache = GR.GroupCache()
    key_hdr = struct.pack('!BBBHI', 1, 4, GR.GF_SIGNED, 99, 5)
    junk = L.build(L.FT_GROUP, L.BROADCAST, 4, 0, 0, key_hdr + b'J' * 90, 0, 1)
    real = L.build(L.FT_GROUP, L.BROADCAST, 4, 0, 0, key_hdr + b'R' * 90, 0, 1)
    cache.put(junk, L.parse(junk))
    cache.put(real, L.parse(real))
    check('both copies are kept for repair', cache.get((4, 99, 5)) == [junk,
                                                                     real])


def t_forged_echo():
    print('\n--- 7: a forged echo')
    a = node(1, [1, 2])
    a._peer(2)['state'] = 'acked'
    a.send_app(env('mine', 1), 0.0)
    raw = a.pull(10.0, lambda n: True, False)[0]
    ctr = GR.parse_head(L.parse(raw)['payload'])[3]
    fake = L.build(L.FT_GROUP, L.BROADCAST, 1, 0, 0,
                   struct.pack('!BBBHI', 1, 1, GR.GF_SIGNED, a.kid, ctr)
                   + b'x' * 10, 0, 1)
    a.on_frame(L.parse(fake), 10.01)
    check('the frame stays in flight', ctr in a.inflight)
    a.on_frame(L.parse(raw), 10.3)
    check('the real echo completes it', ctr not in a.inflight)


def t_bad_file_and_idle():
    print('\n--- 13/14: a file that fails SHA-256; a file that stops')
    a, b = node(1, [1, 2]), node(2, [1, 2])
    give_key(a, b)
    data = os.urandom(600)
    frags = [data[i:i + 240] for i in range(0, len(data), 240)]
    a.send_file(5, 'bad.bin', len(data), frags, b'\x00' * 32,
                b'{"name":"bad.bin"}', 0.0, mid=1)
    acts = []
    for r in pull_all(a):
        acts += feed(b, r)
    done = [x[1] for x in acts if x[0] == 'evt' and x[1]['e'] == 'g_file_done']
    check('a SHA-256 mismatch writes nothing', done and not done[0]['ok']
          and not os.path.exists(os.path.join(TMP, 'rx_bad.bin')))
    a.send_file(6, 'stalls.bin', len(data), frags, b'\x00' * 32,
                b'{"name":"stalls.bin"}', 0.0, mid=2)
    raws = pull_all(a)
    feed(b, raws[0], 10.0)                      # header only
    acts = b.on_tick(10.0 + GR.FILE_IDLE + 1)
    done = [x[1] for x in acts if x[0] == 'evt' and x[1]['e'] == 'g_file_done']
    check('an open file with no progress is dropped after %.0f s'
          % GR.FILE_IDLE, done and not done[0]['ok']
          and (1, 6) not in b.rx_files)


def t_lost_once():
    print('\n--- 15: one lost frame, one report')
    a, b = node(1, [1, 2]), node(2, [1, 2])
    give_key(a, b)
    for i in range(3):
        a.send_app(env('t%d' % i, i + 1), 0.0)
    raws = pull_all(a)
    feed(b, raws[0])
    feed(b, raws[2])                             # 1 never comes
    b.hub = None                                 # straight to the origin
    lost = 0
    for t in range(0, 600):
        for x in b.on_tick(10.0 + t * 0.1):
            if x[0] == 'evt' and x[1]['e'] == 'g_lost':
                lost += 1
    check('reported %d time(s)' % lost, lost == 1 and b.stats['lost'] == 1)


# ------------------------------------------------------------------ app
def app(addr=1, **kw):
    return A.ChatApp(my_addr=addr, nick=kw.pop('nick', 'Rivija'),
                     store_dir=os.path.join(TMP, 'app%d_%d' % (addr, time.time_ns())),
                     security=False, **kw)


def t_json_attacks():
    print('\n--- 10: crafted JSON from a peer')
    x = app(history=False)
    bad = [(A.AT_TEXT, b'hi', b'{"r":[Infinity,1],"q":"q"}'),
           (A.AT_REACT, b'{"t":[Infinity,1],"e":"x","on":1}', b''),
           (A.AT_RECEIPT, b'{"r":[Infinity, "x", true]}', b''),
           (A.AT_GAME, b'{"k":"roll","g":"00000001","t":Infinity}', b''),
           (A.AT_GAME, b'{"k":"start","g":"00000001","p":["x"]}', b''),
           (A.AT_GAME, b'{"k":"state","g":"00000001","n":[1],"p":[1],"t":1,"c":1,"r":{}}', b'')]
    ok = True
    for atype, body, ext in bad:
        e = A.pack_envelope(atype, 5, 0, 1, 'evil', body if atype != A.AT_TEXT
                            else b'hi', ext if atype == A.AT_TEXT else b'')
        try:
            x._on_app(A.GROUP if atype == A.AT_GAME else 2, 2,
                      A.unpack_envelope(e), 1.0)
        except Exception as exc:                          # noqa: BLE001
            ok = False
            print('     raised', type(exc).__name__, exc)
    check('no exception reaches the radio thread, and none was even raised '
          'inside it (%d caught by the guard)' % x._faults,
          ok and x._faults == 0)
    check('the text still arrives, without the bad reply',
          any(m.get('text') == 'hi' and 'reply' not in m for m in x.messages))
    x.close()


def t_ids_and_clear():
    print('\n--- 11/12: ids after a restart; /clear stays clear')
    store = os.path.join(TMP, 'hist')
    x = A.ChatApp(my_addr=1, nick='R', store_dir=store, security=False)
    x._on_app(2, 2, A.unpack_envelope(A.pack_envelope(A.AT_TEXT, 1, 0, 1, 'P',
                                                      b'first life')), 1.0)
    x.close()
    y = A.ChatApp(my_addr=1, nick='R', store_dir=store, security=False)
    y._on_app(2, 2, A.unpack_envelope(A.pack_envelope(A.AT_TEXT, 2, 0, 1, 'P',
                                                      b'second life')), 1.0)
    ids = [m['id'] for m in y.messages]
    check('incoming ids differ across processes (%s)' % ids,
          len(ids) == len(set(ids)) == 2)
    y.close()
    z = A.ChatApp(my_addr=1, nick='R', store_dir=store, security=False)
    check('both are in the history', sorted(m['text'] for m in z.messages)
          == ['first life', 'second life'])
    z.submit('text', text='private note', to=0)
    z.on_tick(1.0)
    msg = next(m for m in z.messages if m.get('text') == 'private note')
    z._console('/clear', 1.0)
    z._touch(msg, state='sent')                  # a late echo
    z.close()
    w = A.ChatApp(my_addr=1, nick='R', store_dir=store, security=False)
    check('nothing comes back after /clear', not w.messages)
    w.close()


def t_group_file_limits():
    print('\n--- 16/17: group file metadata and size limits')
    x = app(nick='ශ්‍රී ලංකාව' * 3,
            history=False)
    job = x._prepare_attachment(7, 'a-very-long-file-name-' * 6 + '.bin',
                                'application/vnd.' + 'x' * 70, b'data')
    meta = json.loads(job['gmeta'].decode())
    check('metadata fits one signed frame and is valid JSON (%d B)'
          % len(job['gmeta']), len(job['gmeta']) <= x.group.meta_room()
          and meta['i'] == 7)
    y = app(frag_size=32, history=False)
    y.reachable = lambda d: True
    mid = y.submit('file', name='big.bin', mime='', data=os.urandom(16 * 70000),
                   to=0)
    try:
        y.on_tick(1.0)
        ok = True
    except Exception as exc:                            # noqa: BLE001
        ok = False
        print('     ', exc)
    st = y._by_mid[mid]['state']
    check('more than 65535 fragments: refused cleanly (%s)' % st,
          ok and st == 'failed')
    x.close()
    y.close()


def t_growth():
    print('\n--- 18: bounded state')
    x = app(history=False)
    for i in range(400):
        x._on_app(2, 2, A.unpack_envelope(A.pack_envelope(
            A.AT_TEXT, i + 1, 0, 1, 'P', b'x')), 1.0)
    check('unread receipts kept per peer: %d' % len(x._unread_rx[2]),
          len(x._unread_rx[2]) <= 200)
    m = GM.SnakesManager(1, lambda d: None)
    for i in range(30):
        m.on_msg(2, {'k': 'new', 'g': '%08x' % i, 'c': '00' * 16}, 1.0)
    check('tables remembered: %d' % len(m.games), len(m.games) <= GM.MAX_GAMES)
    x.close()


def t_http_to():
    print('\n--- 19: a bad destination is an error')
    x = app(history=False)
    port = 18900 + os.getpid() % 300
    srv, _ = A.serve(x, port)

    def code(path, body, headers):
        req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path),
                                     data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as exc:
            return exc.code
    try:
        j = {'Content-Type': 'application/json'}
        c1 = code('/api/send', json.dumps({'text': 'x', 'to': 300}).encode(), j)
        c2 = code('/api/send', json.dumps({'text': 'x', 'to': True}).encode(), j)
        c3 = code('/api/send', json.dumps({'text': 'x', 'to': 'abc'}).encode(), j)
        c4 = code('/api/upload', b'abc', {'X-To': 'zz', 'Content-Type':
                                          'application/octet-stream'})
        c5 = code('/api/send', json.dumps({'text': 'x', 'to': 'all'}).encode(), j)
        check('to 300 / true / "abc" and X-To "zz" refused; "all" accepted '
              '(%s)' % [c1, c2, c3, c4, c5],
              [c1, c2, c3, c4, c5] == [400, 400, 400, 400, 200])
    finally:
        A.shutdown(srv)
        x.close()


# ----------------------------------------------------------------- game
def t_game_integrity():
    print('\n--- 8/9: BEGIN, STATE and NEW cannot be abused')
    sent = {a: [] for a in (1, 2, 3, 4)}
    mg = {a: GM.SnakesManager(a, sent[a].append) for a in (1, 2, 3, 4)}

    def bcast(src):
        while sent[src]:
            d = sent[src].pop(0)
            for a, m in mg.items():
                if a != src:
                    m.on_msg(src, json.loads(json.dumps(d)), 5.0)
    mg[1].action('new', 1.0)
    bcast(1)
    for a in (2, 3):
        mg[a].action('join', 1.0)
        bcast(a)
    gid = mg[1].current
    real = mg[1].send
    mg[1].send = lambda d: real(dict(d, p=list(reversed(d['p'])))
                                if d['k'] == 'begin' else d)
    mg[1].action('start', 2.0)
    bcast(1)
    for a in (2, 3):
        bcast(a)
    mg[1].tick(3.0)
    bcast(1)
    g2 = mg[2].games[gid]
    check('a BEGIN with the order changed makes the game void (%s)' % g2.phase,
          g2.phase == 'void' and any('does not match' in f for f in g2.flags))
    # A clean game, then a spectator tries to re-seed it with STATE.
    mg = {a: GM.SnakesManager(a, sent[a].append) for a in (1, 2, 3, 4)}
    mg[1].action('new', 1.0)
    bcast(1)
    mg[2].action('join', 1.0)
    bcast(2)
    mg[1].action('start', 2.0)
    bcast(1)
    bcast(2)
    mg[1].tick(3.0)
    bcast(1)
    gid = mg[1].current
    g2 = mg[2].games[gid]
    before = (list(g2.players), dict(g2.revealed), g2.seed)
    mg[2].on_msg(4, {'k': 'state', 'g': gid, 'c': 1, 'p': [2, 1], 't': g2.t + 1,
                     'r': {'1': '11' * 16, '2': '22' * 16}}, 6.0)
    check('a STATE from a spectator is ignored',
          (list(g2.players), dict(g2.revealed), g2.seed) == before)
    mg[2].on_msg(1, {'k': 'state', 'g': gid, 'c': 1, 'p': [2, 1], 't': g2.t + 1,
                     'r': {'1': '11' * 16, '2': '22' * 16}}, 6.0)
    check('a STATE that would re-seed a followed game is ignored and flagged',
          (list(g2.players), dict(g2.revealed), g2.seed) == before
          and any('disagrees' in f for f in g2.flags))
    mg[3].on_msg(4, {'k': 'new', 'g': 'feedbeef', 'c': '00' * 16}, 7.0)
    mg[2].on_msg(4, {'k': 'new', 'g': 'feedbeef', 'c': '00' * 16}, 7.0)
    check('a new table does not take over a game the player is in',
          mg[2].current == gid)
    turn = g2.current()
    evs = mg[turn].action('roll', 8.0)
    check('and the player can still roll', bool(evs))


def main():
    try:
        for t in (t_counter_overflow, t_far_behind, t_pending_start,
                  t_replay_after_restart, t_squatting, t_file_chain,
                  t_cache_poison, t_forged_echo, t_bad_file_and_idle,
                  t_lost_once, t_json_attacks, t_ids_and_clear,
                  t_group_file_limits, t_growth, t_http_to,
                  t_game_integrity):
            t()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print('\n%s' % ('all review checks passed' if not FAILURES
                    else 'FAILED: %d check(s)' % len(FAILURES)))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
