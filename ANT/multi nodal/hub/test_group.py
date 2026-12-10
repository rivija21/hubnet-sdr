"""r7.1 group channel: keys, reliable broadcast, repair, files, security.

    python3 test_group.py

Frame-level simulator (bpsk_mac_sim): complete nodes with encryption, the
real MAC, per-node clocks and latencies, loss and collisions.
"""

import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bpsk_app as A                                            # noqa: E402
import bpsk_crypto as C                                         # noqa: E402
import bpsk_group as GR                                         # noqa: E402
import bpsk_link as L                                           # noqa: E402
import bpsk_mac as M                                            # noqa: E402
import bpsk_mac_sim as S                                        # noqa: E402

FAILURES = []
F_UP, F_DOWN = M.MacConfig().f_up, M.MacConfig().f_down


def check(label, cond, detail=''):
    print('  [%s] %s%s' % ('PASS' if cond else 'FAIL', label,
                           (' - ' + detail) if detail else ''), flush=True)
    if not cond:
        FAILURES.append(label)


def network(n, seed=1, security=True, loss=0.0, settle=12.0, **kw):
    sim = S.FrameSim(security=security, seed=seed, loss=loss, **kw)
    addrs = list(range(1, n + 1))
    sim.provision(addrs)
    for a in addrs:
        sim.add(a)
    assert sim.run(60, until=lambda s: s.joined()), 'network did not form'
    keyed = sim.run(settle + 30, until=lambda s: all(
        s.app(a).group.snapshot(s.now)['our_key_at'] == n - 1
        and s.app(a).group.snapshot(s.now)['keys_from'] == n - 1
        for a in addrs))
    return sim, addrs, keyed


def ginbox(app, origin=None):
    return [m['text'] for m in app.messages
            if m['dir'] == 'in' and m['kind'] == 'text' and m['peer'] == 0
            and (origin is None or m['addr'] == origin)]


def gfile(sim, a, name):
    path = os.path.join(sim.root, 'store_%d' % a, 'rx_' + name)
    if not os.path.exists(path):
        return None
    with open(path, 'rb') as fh:
        return fh.read()


def gstate(app, mid):
    return (app._by_mid.get(mid) or {}).get('state')


def group_frames(sim, f):
    """Every FT_GROUP frame put on frequency f: (tx node, origin, flags, ctr)."""
    seen = []

    def tap(raw, tx):
        try:
            frm = L.parse(raw)
        except L.BadFrame:
            return
        if frm['type'] == L.FT_GROUP:
            h = GR.parse_head(frm['payload'])
            if h:
                seen.append((tx, h[0], h[1], h[3]))
    sim.tap(f, tap)
    return seen


# ---------------------------------------------------------------------------
def t_basic():
    print('\n--- 5 nodes: keys, one group message, airtime, receipts')
    sim, addrs, keyed = network(5, seed=11)
    check('every node holds every other node\'s group key and has given its '
          'own to all (%.1f s after start)' % sim.now, keyed)
    hub = sim.hubs()[0]
    src = [a for a in addrs if a != hub][1]
    up, down = group_frames(sim, F_UP), group_frames(sim, F_DOWN)
    t0 = sim.now
    mid = sim.app(src).submit('text', text='hello everyone', to=0)
    others = [a for a in addrs if a != src]
    ok = sim.run(10, until=lambda s: all('hello everyone' in ginbox(s.app(a))
                                         for a in others))
    check('member %d -> everyone delivered in %.2f s' % (src, sim.now - t0),
          ok and sim.now - t0 < 2.0)
    mine_up = [x for x in up if x[1] == src and not x[2] & GR.GF_UNREL]
    mine_down = [x for x in down if x[1] == src and not x[2] & GR.GF_UNREL]
    check('the message went up once and down once for %d receivers '
          '(%d up, %d down)' % (len(others), len(mine_up), len(mine_down)),
          len(mine_up) == 1 and len(mine_down) == 1)
    for a in others:
        sim.app(a).group.mark_read()
    ok = sim.run(8, until=lambda s: len((s.app(src)._by_mid[mid].get('seen')
                                         or [])) == len(others))
    msg = sim.app(src)._by_mid[mid]
    check('sender sees "delivered" and seen by %d/%d'
          % (len(msg.get('seen') or []), len(others)),
          ok and msg['state'] == 'delivered'
          and sorted(msg['dlv']) == sorted(others))
    check('the hub reads it too and shows it once',
          ginbox(sim.app(hub)).count('hello everyone') == 1)


def t_order_and_loss():
    print('\n--- 6 nodes, 10% frame loss: 60 messages from 3 senders')
    sim, addrs, keyed = network(6, seed=12, loss=0.10)
    senders = [2, 4, 6]
    sent = {s: [] for s in senders}
    for i in range(20):
        for s in senders:
            text = 'm%d-%02d' % (s, i)
            sim.app(s).submit('text', text=text, to=0)
            sent[s].append(text)
    ok = sim.run(90, until=lambda s: all(
        ginbox(s.app(a), src) == sent[src]
        for a in addrs for src in senders if a != src))
    bad = [(a, src, len(ginbox(sim.app(a), src))) for a in addrs
           for src in senders if a != src
           and ginbox(sim.app(a), src) != sent[src]]
    check('every node got every message exactly once, in each sender\'s '
          'order (%.0f s)' % sim.now, ok, str(bad[:4]))
    nacks = sum(sim.app(a).group.stats['nack_tx'] for a in addrs)
    served = sum(sim.mac(a).stats['g_repaired'] for a in addrs)
    resent = sum(sim.app(a).group.stats['resent'] for a in addrs)
    check('losses were repaired (%d NACKs, %d frames from the hub cache, '
          '%d echo resends)' % (nacks, served, resent), nacks > 0 and served > 0)


def t_escalation():
    print('\n--- the hub has lost its cache: the origin repairs')
    sim, addrs, keyed = network(4, seed=13)
    hub = sim.hubs()[0]
    a, b, c = [x for x in addrs if x != hub]
    for x in addrs:
        sim.link_loss[(hub, b)] = 0.6                 # b misses most downlink
    sim.mac(hub).gcache.size = 0                      # nothing to resend
    sim.mac(hub).gcache.d.clear()
    texts = ['e%02d' % i for i in range(12)]
    for t in texts:
        sim.app(a).submit('text', text=t, to=0)
    sim.run(4)
    sim.link_loss[(hub, b)] = 0.0
    ok = sim.run(60, until=lambda s: ginbox(s.app(b), a) == texts)
    check('receiver %d got all 12 in order after the origin resent them'
          % b, ok, str(ginbox(sim.app(b), a)))
    check('GONE from the hub, AT_GREPAIR to the origin, origin resent',
          sim.mac(hub).stats['g_gone'] > 0
          and sim.app(b).group.stats['esc_tx'] > 0
          and sim.app(a).group.stats['repairs_sent'] > 0,
          'gone %d esc %d repairs %d' % (sim.mac(hub).stats['g_gone'],
                                         sim.app(b).group.stats['esc_tx'],
                                         sim.app(a).group.stats['repairs_sent']))


def t_tail():
    print('\n--- the last frame of a burst is lost: receipts reveal it')
    sim, addrs, keyed = network(4, seed=14)
    hub = sim.hubs()[0]
    a, b, c = [x for x in addrs if x != hub]
    sim.link_loss[(hub, c)] = 1.0
    sim.app(a).submit('text', text='only one', to=0)
    sim.run(1.2)
    sim.link_loss[(hub, c)] = 0.0
    ok = sim.run(15, until=lambda s: 'only one' in ginbox(s.app(c)))
    check('node %d recovered a lone message it never heard' % c, ok)


def t_files():
    print('\n--- a 60 kB group file to 5 receivers with 5% loss')
    sim, addrs, keyed = network(6, seed=15, loss=0.05)
    hub = sim.hubs()[0]
    src = [x for x in addrs if x != hub][0]
    data = os.urandom(60000)
    t0 = sim.now
    up = group_frames(sim, F_UP)
    mid = sim.app(src).submit('file', name='scope.bin', mime='', data=data,
                              to=0)
    others = [x for x in addrs if x != src]
    ok = sim.run(120, until=lambda s: all(gfile(s, x, 'scope.bin') == data
                                          for x in others))
    dt = sim.now - t0
    check('all %d receivers have it intact (SHA-256) after %.1f s, %.0f kb/s'
          % (len(others), dt, len(data) * 8 / dt / 1000), ok)
    sim.run(15, until=lambda s: s.app(src)._by_mid[mid]['state']
            == 'delivered')
    msg = sim.app(src)._by_mid[mid]
    check('sender shows it delivered to %d/%d' % (len(msg.get('dlv') or []),
                                                 len(others)),
          msg['state'] == 'delivered')
    frags = len([x for x in up if x[1] == src and not x[2] & GR.GF_UNREL])
    need = len(data) // 256 + 3
    check('uplink carried it about once (%d frames for %d)' % (frags, need),
          frags < need * 1.3)


def t_failover():
    print('\n--- the hub dies in the middle of a group file')
    sim, addrs, keyed = network(5, seed=16)
    hub = sim.hubs()[0]
    src = [x for x in addrs if x != hub][0]
    data = os.urandom(50000)
    sim.app(src).submit('file', name='failover.bin', mime='', data=data, to=0)
    sim.run(1.5)
    sim.kill(hub)
    alive = [x for x in addrs if x not in (hub, src)]
    ok = sim.run(150, until=lambda s: all(gfile(s, x, 'failover.bin') == data
                                          for x in alive))
    check('a new hub (%s) took over and every live node has the file intact'
          % sim.hubs(), ok)
    sim.app(alive[0]).submit('text', text='after the failover', to=0)
    ok = sim.run(20, until=lambda s: all('after the failover'
                                         in ginbox(s.app(x))
                                         for x in addrs
                                         if x not in (hub, alive[0])))
    check('group chat continues under the new hub', ok)


def t_security():
    print('\n--- signatures, outsiders and replays')
    sim, addrs, keyed = network(4, seed=17)
    hub = sim.hubs()[0]
    a, b, c = [x for x in addrs if x != hub]
    # c holds a's sender key (every member does) and tries to speak as a.
    ga, gc = sim.app(a).group, sim.app(c).group
    info = gc.peers[a]['keys'][ga.kid]
    ctr = ga.rel_next + 3
    head = struct.pack('!BBBHI', GR.GVER, a, GR.GF_SIGNED, ga.kid, ctr)
    env = A.pack_envelope(A.AT_TEXT, 999, 0, 1, 'a', b'forged by c')
    ct = C.aead_encrypt(info['key'], GR._nonce(GR.GF_SIGNED, ctr),
                        bytes([GR.GI_APP]) + env, gc._aad(head))
    forged = head + ct
    forged += C.ed25519_sign(gc.sseed, gc._aad(forged))
    raw = L.build(L.FT_GROUP, L.BROADCAST, a, 0, 0, forged, 0, 1)
    before = sim.app(b).group.stats['rx_auth_fail']
    sim.inject(F_DOWN, raw, hub)
    # The same frame without a signature at all.
    head2 = struct.pack('!BBBHI', GR.GVER, a, 0, ga.kid, ctr + 1)
    ct2 = C.aead_encrypt(info['key'], GR._nonce(0, ctr + 1),
                         bytes([GR.GI_APP]) + env, gc._aad(head2))
    sim.inject(F_DOWN, L.build(L.FT_GROUP, L.BROADCAST, a, 0, 0, head2 + ct2,
                               0, 2), hub, at=sim.g + 60000)
    # An outsider with its own key.
    head3 = struct.pack('!BBBHI', GR.GVER, 9, GR.GF_SIGNED, 77, 0)
    sim.inject(F_DOWN, L.build(L.FT_GROUP, L.BROADCAST, 9, 0, 0,
                               head3 + os.urandom(120), 0, 3), hub,
               at=sim.g + 90000)
    sim.run(3)
    check('a member\'s forgery in another member\'s name is refused',
          sim.app(b).group.stats['rx_auth_fail'] > before
          and 'forged by c' not in [m.get('text') for m in
                                    sim.app(b).messages])
    check('an unsigned content frame is refused',
          sim.app(b).group.stats['rx_unsigned'] >= 1)
    check('frames from an address outside the roster go nowhere',
          not any(m.get('addr') == 9 for m in sim.app(b).messages))
    # Replay a genuine frame later.
    keep = []
    sim.tap(F_DOWN, lambda r, tx: keep.append(r) if L.parse(r)['type']
            == L.FT_GROUP and GR.parse_head(L.parse(r)['payload'])[0] == a
            and not GR.parse_head(L.parse(r)['payload'])[1] & GR.GF_UNREL
            else None)
    sim.app(a).submit('text', text='say it once', to=0)
    sim.run(4, until=lambda s: 'say it once' in ginbox(s.app(b)))
    for r in keep[-1:]:
        sim.inject(F_DOWN, r, hub)
    sim.run(3)
    check('a replayed group frame is shown once',
          ginbox(sim.app(b)).count('say it once') == 1)
    # The hub relays a pairwise frame it cannot read; group frames it can,
    # as a member of the group. The air never carries group plaintext.
    plain = []
    sim.tap(F_UP, lambda r, tx: plain.append(r))
    sim.app(b).submit('text', text='secret group words', to=0)
    sim.run(4)
    check('no group plaintext on the air',
          not any(b'secret group words' in r for r in plain))


def t_late_join_and_restart():
    print('\n--- a late node, and a node that restarts')
    sim = S.FrameSim(security=True, seed=18)
    addrs = [1, 2, 3, 4, 5]
    sim.provision(addrs)
    for a in addrs[:4]:
        sim.add(a)
    sim.run(60, until=lambda s: s.joined())
    sim.run(10)
    sim.app(2).submit('text', text='before 5 came', to=0)
    sim.run(5)
    sim.add(5)
    ok = sim.run(60, until=lambda s: s.joined() and s.app(5).group.snapshot(
        s.now)['keys_from'] == 4)
    check('node 5 joined and has everyone\'s key', ok)
    sim.app(3).submit('text', text='welcome 5', to=0)
    sim.app(5).submit('text', text='hi from 5', to=0)
    ok = sim.run(20, until=lambda s: 'welcome 5' in ginbox(s.app(5))
                 and all('hi from 5' in ginbox(s.app(x)) for x in (1, 2, 3, 4)))
    check('5 receives new group messages and is heard by all', ok)
    check('5 does not replay history it was not there for',
          'before 5 came' not in ginbox(sim.app(5)))
    old_kid = sim.app(4).group.kid
    sim.restart(4)
    ok = sim.run(60, until=lambda s: s.joined() and all(
        s.app(x).group.peers.get(4, {}).get('kid') == s.app(4).group.kid
        for x in (1, 2, 3, 5)))
    check('restarted node 4 has a new key id and everyone has it',
          ok and sim.app(4).group.kid != old_kid)
    sim.app(4).submit('text', text='back again', to=0)
    sim.app(1).submit('text', text='welcome back 4', to=0)
    ok = sim.run(20, until=lambda s: 'welcome back 4' in ginbox(s.app(4))
                 and all('back again' in ginbox(s.app(x)) for x in (1, 2, 3, 5)))
    check('both directions work after the restart', ok)


def t_efficiency():
    print('\n--- airtime: one group message vs the same text to each peer')
    sim, addrs, keyed = network(8, seed=19)
    hub = sim.hubs()[0]
    src = [x for x in addrs if x != hub][0]
    others = [x for x in addrs if x != src]
    on_air = {'g': 0, 'p': 0}

    def tap(raw, tx):
        frm = L.parse(raw)
        if frm['src'] != src:
            return
        if frm['type'] == L.FT_GROUP:
            h = GR.parse_head(frm['payload'])
            if h and not h[1] & GR.GF_UNREL:
                on_air['g'] += M.frame_cost(len(raw))
        elif frm['type'] == L.FT_SEALED and len(raw) > 100:
            on_air['p'] += M.frame_cost(len(raw))
    sim.tap(F_UP, tap)
    sim.tap(F_DOWN, tap)
    text = 'status: everything nominal on the bench, spectrum clean'
    sim.app(src).submit('text', text=text, to=0)
    sim.run(15, until=lambda s: all(text in ginbox(s.app(x)) for x in others))
    sim.run(2)
    for x in others:
        sim.app(src).submit('text', text=text, to=x)
    sim.run(40, until=lambda s: all(
        any(m.get('text') == text and m['peer'] == src
            for m in s.app(x).messages) for x in others))
    sim.run(2)
    check('8 nodes, message frames on the air: group %d B, the same text '
          'pairwise to 7 peers %d B (%.1fx)'
          % (on_air['g'], on_air['p'], on_air['p'] / max(1, on_air['g'])),
          on_air['p'] > 4 * on_air['g'])


def t_insecure():
    print('\n--- security off: the group channel runs in the clear')
    sim, addrs, keyed = network(3, seed=20, security=False)
    sim.app(2).submit('text', text='plain hello', to=0)
    ok = sim.run(10, until=lambda s: all('plain hello' in ginbox(s.app(x))
                                         for x in (1, 3)))
    check('group text delivered without encryption', ok)


def main():
    t0 = time.time()
    for t in (t_basic, t_order_and_loss, t_escalation, t_tail, t_files,
              t_failover, t_security, t_late_join_and_restart, t_efficiency,
              t_insecure):
        t()
    print('\n%s (%.0f s)' % ('all group checks passed' if not FAILURES
                             else 'FAILED: %d check(s)' % len(FAILURES),
                             time.time() - t0))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
