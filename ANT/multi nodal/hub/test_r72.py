"""r7.2 adaptive modulation, frame level.

    python3 test_r72.py

Formats (MAP v2, UPHDR v2), the LinkAdapt rule on its own, then complete
nodes in bpsk_mac_sim with an Es/N0 per link: frames are lost at the rate the
modem loses them at that SNR and modulation (bpsk_phy.frame_loss, checked
against the real modem in test_phy.py), and the receiver reports that SNR.
"""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bpsk_adapt as AD                                         # noqa: E402
import bpsk_link as L                                           # noqa: E402
import bpsk_mac as M                                            # noqa: E402
import bpsk_mac_sim as S                                        # noqa: E402
import bpsk_phy as P                                            # noqa: E402

FAILURES = []
B, Q = P.MOD_BPSK, P.MOD_QPSK


def check(label, cond, detail=''):
    print('  [%s] %s%s' % ('PASS' if cond else 'FAIL', label,
                           (' - ' + detail) if detail else ''))
    if not cond:
        FAILURES.append(label)


def network(n, seed=1, roles=None, mac=None, **kw):
    sim = S.FrameSim(seed=seed, **kw)
    addrs = list(range(1, n + 1))
    sim.provision(addrs)
    for a in addrs:
        sim.add(a, role=(roles or {}).get(a, 'auto'), **(mac or {}))
    return sim, addrs


def state(app, mid):
    return app._by_mid.get(mid, {}).get('state')


def send_file(sim, a, b, size, name):
    data = os.urandom(size)
    mid = sim.app(a).submit('file', name=name, mime='', data=data, to=b)
    return mid, data


def rx_file(sim, a, name):
    path = os.path.join(sim.root, 'store_%d' % a, 'rx_' + name)
    if not os.path.exists(path):
        return None
    with open(path, 'rb') as fh:
        return fh.read()


def hub_of(sim):
    return sim.mac(sim.hubs()[0])


def mods(sim, a):
    """(uplink, downlink) modulation of member a, as the hub has them."""
    m = hub_of(sim).members.get(a)
    if m is None:
        return None
    return m.ul.mod, m.dl.mod


def all_mods(sim, want):
    hub = hub_of(sim)
    return bool(hub.members) and all(
        (m.ul.mod, m.dl.mod) == want for m in hub.members.values())


def slips(sim):
    return sum(r.node.mac.stats['map_slip'] for r in sim.radios.values())


def transfer(sim, a, b, size, name, limit=120):
    """Send a file and time the middle 80% (steady goodput, kb/s)."""
    mid, data = send_file(sim, a, b, size, name)
    t0 = sim.now
    marks = {}

    def watch(s):
        msg = s.app(a)._by_mid.get(mid, {})
        prog = msg.get('progress') or {}
        if prog.get('total'):
            frac = prog['done'] / float(prog['total'])
            for q in (0.1, 0.9):
                if frac >= q and q not in marks:
                    marks[q] = s.now
        return msg.get('state') in ('delivered', 'failed')
    sim.run(limit, until=watch, check_every=0.02)
    steady = None
    if 0.1 in marks and 0.9 in marks and marks[0.9] > marks[0.1]:
        steady = 0.8 * size * 8 / 1000.0 / (marks[0.9] - marks[0.1])
    return rx_file(sim, b, name) == data, sim.now - t0, steady or 0.0


def warm(sim, a, b):
    """Key a pair with a small exchange."""
    mid, _ = send_file(sim, a, b, 2000, 'warm_%d_%d.bin' % (a, b))
    sim.run(30, until=lambda s: state(s.app(a), mid) == 'delivered')


# ---------------------------------------------------------------- formats
def t_formats():
    print('\n--- MAP v2 and UPHDR v2')
    m = {'flags': 1, 'term': 3, 'n': 77, 'base': 77 * 200000,
         'sync_off': 22, 'C': 200000, 'L': 2, 'G': 1024, 'P': 8,
         'irw_off': 0, 'irw_len': 0, 'irw_next': 80, 'irw_step': 15,
         'members': [2, 3], 'grants': [(255, M.G_CONT, 0, 7000, 0),
                                       (2, M.G_DATA, 7000, 30000, Q),
                                       (3, M.G_ACK, 37000, 9000, B)],
         'feedback': [(2, M.FB_HEARD | M.FB_UL_QPSK, 5, -3, 21.25),
                      (3, M.FB_HEARD, 9, 4, None)]}
    raw = M.pack_map(m)
    u = M.unpack_map(raw)
    check('grant modulation survives (2 bits above the kind)',
          u['grants'] == m['grants'])
    check('feedback carries the uplink SNR in quarter dB, 0 = unknown',
          u['feedback'] == m['feedback'])
    old = bytearray(raw)
    old[0] = 1
    check('an r7.1 MAP (version 1) is refused', M.unpack_map(bytes(old)) is None)
    h = M.pack_uphdr(M.UF_CONT, 300, 1, 7, 500, 9000, 1, 3, 0, 23.6, 65535, 2)
    d = M.unpack_uphdr(h)
    check('UPHDR v2: %d bytes, downlink SNR and frame counters' % len(h),
          len(h) == M.UPHDR_LEN == 21 and d['dl_snr'] == 23.5
          and d['dl_qok'] == 65535 and d['dl_qbad'] == 2 and d['hi'] == 500)
    check('frame costs: full data frame 322 DBPSK, 168 pi/4-DQPSK',
          M.frame_cost(M.DATA_LINK) == 322
          and M.frame_cost(M.DATA_LINK, Q) == 168
          and M.frame_cost(41, Q) == 12 + 21 + 2)


def t_rule():
    print('\n--- LinkAdapt: hysteresis, loss guard, hold backoff')
    cfg = AD.AdaptConfig()
    a = AD.LinkAdapt(cfg)
    t = 0.0
    for _ in range(2):
        a.add_snr(25, t)
    check('starts DBPSK; needs 3 measurements', not a.update(t) and a.mod == B)
    a.add_snr(25, t)
    check('25 dB: up to pi/4-DQPSK', a.update(t) and a.mod == Q, a.why)
    for _ in range(30):
        a.add_snr(16.0, t)
    check('16 dB (between exit 15 and enter 18): stays pi/4-DQPSK',
          not a.update(t) and a.mod == Q)
    for _ in range(10):
        a.add_snr(14.0, t)
    check('14 dB: back to DBPSK', a.update(t) and a.mod == B, a.why)
    for _ in range(30):
        a.add_snr(17.5, t)
    check('17.5 dB: stays DBPSK', not a.update(t) and a.mod == B)
    for _ in range(30):
        a.add_snr(25, t)
    a.update(t)
    a.add_frames(15, 0, t)
    a.add_frames(4, 2, t)
    check('loss not trusted below 20 frames', a.loss() is None
          and not a.update(t))
    a.add_frames(10, 6, t)
    check('loss above 10%%: DBPSK, held %.0f s' % cfg.hold,
          a.update(t) and a.mod == B and a.fallbacks == 1, a.why)
    check('held: 25 dB does not bring it back before the hold ends',
          not a.update(t + 9.9) and a.mod == B)
    for _ in range(3):
        a.add_snr(25, t + 5)
    check('after the hold: tries pi/4-DQPSK again',
          a.update(t + 10.1) and a.mod == Q)
    a.add_frames(20, 10, t + 11)
    a.update(t + 11)
    check('second failure: hold doubled to 20 s',
          a.mod == B and a.hold_until == t + 11 + 20, a.why)
    for _ in range(3):
        a.add_snr(25, t + 20)
    check('stays down for 20 s', not a.update(t + 30.9))
    check('then up', a.update(t + 31.1))
    for k in range(5):
        a.add_frames(1, 0, t + 31.2 + k)
    a.update(t + 200)
    check('a long quiet spell at pi/4-DQPSK resets the hold to 10 s',
          a.hold == cfg.hold)
    c = AD.LinkAdapt(cfg)
    c.add_snr(25.0, 0)
    c.add_snr(13.0, 0)
    c.add_frames(0, 40, 0.0)
    check('losses at 13 dB (below exit) are explained by the SNR: not '
          'counted', c.ok + c.bad == 0)
    b = AD.LinkAdapt(cfg)
    b.add_frames(50, 50, 0.0)
    b.add_frames(1, 0, 200.0)
    check('old losses fade (20 s half-life): %.3f' % b.bad,
          b.loss() is None or b.loss() < 0.01 or b.ok + b.bad < 20)
    f = AD.LinkAdapt(AD.AdaptConfig(mode='bpsk'))
    for _ in range(9):
        f.add_snr(30, 0)
    f.update(0)
    g = AD.LinkAdapt(AD.AdaptConfig(mode='qpsk'))
    for _ in range(9):
        g.add_snr(5, 0)
    g.update(0)
    check('forced modes ignore SNR', f.mod == B and g.mod == Q)
    try:
        AD.AdaptConfig(enter_db=14, exit_db=15)
        bad = False
    except ValueError:
        bad = True
    check('exit above enter refused', bad)


# ------------------------------------------------------------ networks
def t_clean():
    print('\n--- 25 dB everywhere: every link goes pi/4-DQPSK')
    sim, addrs = network(4, seed=3)
    sim.run(40, until=lambda s: s.joined())
    t0 = sim.now
    ok = sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    check('all 3 members up and down pi/4-DQPSK %.1f s after joining'
          % (sim.now - t0), ok)
    hub = hub_of(sim)
    check('broadcast frames pi/4-DQPSK too', hub.group_mod == Q)
    sim.run(0.5)                         # the next MAP reaches the members
    snap = sim.mac(3).snapshot()
    check('a member sees its own link: up %s %s dB, down %s %s dB'
          % (snap['up']['mod'], snap['up']['snr'], snap['down']['mod'],
             snap['down']['snr']),
          snap['up']['mod'] == 'QPSK' and snap['down']['mod'] == 'QPSK'
          and abs(snap['down']['snr'] - 25) < 1.5
          and abs(snap['up']['snr'] - 25) < 1.5)
    warm(sim, 2, 3)
    good, dt, rate = transfer(sim, 2, 3, 120000, 'q.bin')
    check('120 kB member -> member intact (%.1f s, %.0f kb/s)' % (dt, rate),
          good)
    st = sim.stats
    check('QPSK on the air: %d frames, %d corrupted (25 dB)'
          % (st['qpsk'], st['corrupt']), st['qpsk'] > 400
          and st['corrupt'] <= 2)
    sim.app(1).submit('text', text='hello everyone', to=0)
    sim.run(5, until=lambda s: all('hello everyone' in [
        m.get('text') for m in s.app(a).messages] for a in (2, 3, 4)))
    check('group message from the hub reaches all three',
          all('hello everyone' in [m.get('text') for m in sim.app(a).messages]
              for a in (2, 3, 4)))
    check('no MAP ever slipped a cycle', slips(sim) == 0)


def t_gain():
    print('\n--- goodput: DBPSK only vs adaptive (3 nodes, 25 dB)')
    res = {}
    for mode in ('bpsk', 'auto'):
        sim, addrs = network(3, seed=31, mac={'modulation': mode})
        sim.run(40, until=lambda s: s.joined())
        sim.run(5)
        warm(sim, 2, 3)
        warm(sim, 1, 3)
        good, dt, mm = transfer(sim, 2, 3, 300000, 'mm_%s.bin' % mode)
        good2, dt2, hm = transfer(sim, 1, 3, 300000, 'hm_%s.bin' % mode)
        res[mode] = (mm, hm)
        print('     %-4s member->member %.0f kb/s, hub->member %.0f kb/s, '
              '%d QPSK frames' % (mode, mm, hm, sim.stats['qpsk']))
        check('%s: both files intact' % mode, good and good2)
        if mode == 'bpsk':
            check('modulation=bpsk: no pi/4-DQPSK frame on the air',
                  sim.stats['qpsk'] == 0)
    r1 = res['auto'][0] / max(1e-9, res['bpsk'][0])
    r2 = res['auto'][1] / max(1e-9, res['bpsk'][1])
    check('member -> member %.2fx faster' % r1, r1 > 1.7)
    check('hub -> member %.2fx faster' % r2, r2 > 1.6)


def t_weak():
    print('\n--- one weak member (13 dB): it stays DBPSK, the others do not')
    sim, addrs = network(4, seed=5)
    for d in ((1, 4), (4, 1)):
        sim.snr[d] = 13.0
    sim.run(40, until=lambda s: s.joined())
    sim.run(8)
    check('members 2, 3 pi/4-DQPSK both ways; member 4 DBPSK both ways',
          mods(sim, 2) == (Q, Q) and mods(sim, 3) == (Q, Q)
          and mods(sim, 4) == (B, B), str([mods(sim, a) for a in (2, 3, 4)]))
    hub = hub_of(sim)
    check('broadcast frames stay DBPSK while member 4 is on the air',
          hub.group_mod == B)
    for a, b in ((2, 4), (4, 2), (2, 3)):
        warm(sim, a, b)
    good1, dt1, r24 = transfer(sim, 2, 4, 100000, 'w24.bin')
    good2, dt2, r42 = transfer(sim, 4, 2, 100000, 'w42.bin')
    good3, dt3, r23 = transfer(sim, 2, 3, 100000, 'w23.bin')
    print('     2->4 %.0f kb/s, 4->2 %.0f kb/s, 2->3 %.0f kb/s' % (
        r24, r42, r23))
    check('files to and from the weak member intact', good1 and good2)
    check('between strong members intact, faster than via the weak one',
          good3 and r23 > 1.3 * max(r24, r42))
    check('member 4 lost no DBPSK frame (%d corrupted), only others\' '
          'pi/4-DQPSK frames it overhears (%d)'
          % (sim.stats['corrupt_bpsk'], sim.mac(4).stats['qpsk_bad']),
          sim.stats['corrupt_bpsk'] == 0 and sim.mac(4).stats['qpsk_bad'] > 50)
    mid = sim.app(3).submit('text', text='to everyone, slowly', to=0)
    sim.run(6, until=lambda s: 'to everyone, slowly' in [
        m.get('text') for m in s.app(4).messages])
    check('group text reaches the weak member',
          'to everyone, slowly' in [m.get('text')
                                    for m in sim.app(4).messages])
    sim.kill(4)
    t0 = sim.now
    sim.run(40, until=lambda s: 4 not in hub.members
            and hub.group_mod == Q)
    check('member 4 gone: broadcast goes pi/4-DQPSK (%.0f s, member '
          'timeout 16 s)' % (sim.now - t0), hub.group_mod == Q)
    check('no MAP slipped', slips(sim) == 0)


def t_fade():
    print('\n--- a link fades mid-transfer and comes back')
    sim, addrs = network(3, seed=8)
    sim.run(40, until=lambda s: s.joined())
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    warm(sim, 2, 3)
    mid, data = send_file(sim, 2, 3, 300000, 'fade.bin')
    sim.run(1.5)
    sim.snr[(1, 3)] = 13.5                   # hub -> 3 fades
    t0 = sim.now
    sim.run(5, until=lambda s: mods(s, 3)[1] == B, check_every=0.02)
    t_down = sim.now - t0
    check('downlink to 3 back to DBPSK %.2f s after it faded' % t_down,
          mods(sim, 3)[1] == B and t_down < 1.5)
    check('broadcast follows (DBPSK)', hub_of(sim).group_mod == B)
    check('member 3 uplink unaffected (pi/4-DQPSK)', mods(sim, 3)[0] == Q)
    sim.run(4)
    sim.snr[(1, 3)] = 25.0
    t0 = sim.now
    sim.run(10, until=lambda s: mods(s, 3)[1] == Q, check_every=0.02)
    check('and up again %.1f s after it recovered' % (sim.now - t0),
          mods(sim, 3)[1] == Q)
    sim.run(120, until=lambda s: state(s.app(2), mid) in ('delivered',
                                                         'failed'))
    check('300 kB file intact across both changes',
          rx_file(sim, 3, 'fade.bin') == data)
    check('no MAP slipped (frames re-costed at the new modulation)',
          slips(sim) == 0)


def t_guard():
    print('\n--- loss the SNR does not show: the loss guard')
    sim, addrs = network(3, seed=12)
    sim.run(40, until=lambda s: s.joined())
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    sim.mod_loss[(2, 1, Q)] = 0.3            # node 2's uplink, QPSK only
    hub = hub_of(sim)
    warm(sim, 2, 3)
    mid, data = send_file(sim, 2, 3, 1500000, 'guard.bin')
    t0 = sim.now
    sim.run(10, until=lambda s: mods(s, 2)[0] == B, check_every=0.05)
    ad = hub.members[2].ul
    check('uplink of 2 to DBPSK %.1f s after the trouble started (%s)'
          % (sim.now - t0, ad.why), ad.mod == B and ad.fallbacks == 1)
    sim.run(60, until=lambda s: s.mac(1).members[2].ul.fallbacks >= 2)
    check('it probes again after the hold, fails, and the hold doubles '
          '(next %.0f s)' % ad.hold, ad.fallbacks >= 2 and ad.hold >= 40)
    check('member 2 downlink still pi/4-DQPSK', mods(sim, 2)[1] == Q)
    sim.run(200, until=lambda s: state(s.app(2), mid) in ('delivered',
                                                         'failed'))
    check('1.5 MB file intact', rx_file(sim, 3, 'guard.bin') == data)
    # Downlink: member 3 counts lost QPSK frames and reports them.
    sim.mod_loss[(1, 3, Q)] = 0.3
    mid, data = send_file(sim, 2, 3, 150000, 'guard2.bin')
    t0 = sim.now
    sim.run(15, until=lambda s: mods(s, 3)[1] == B, check_every=0.05)
    ad = hub.members[3].dl
    check('downlink of 3 to DBPSK on reported losses %.1f s (%s)'
          % (sim.now - t0, ad.why), ad.mod == B and ad.fallbacks >= 1)
    sim.run(200, until=lambda s: state(s.app(2), mid) in ('delivered',
                                                         'failed'))
    check('150 kB file intact', rx_file(sim, 3, 'guard2.bin') == data)


def t_hysteresis():
    print('\n--- 16.5 dB, between the thresholds: no flapping')
    sim, addrs = network(3, seed=14, snr_db=16.5, snr_jitter=0.6)
    sim.run(40, until=lambda s: s.joined())
    sim.run(15)
    check('from DBPSK: stays DBPSK', all_mods(sim, (B, B)))
    for k in list(sim.snr):
        del sim.snr[k]
    sim.snr_db = 25.0
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    check('25 dB: pi/4-DQPSK', all_mods(sim, (Q, Q)))
    sim.snr_db = 16.5
    hub = hub_of(sim)
    before = hub.stats['mod_changes']
    warm(sim, 2, 3)
    mid, data = send_file(sim, 2, 3, 200000, 'hy.bin')
    sim.run(40)
    check('back to 16.5 dB: stays pi/4-DQPSK, %d changes in 40 s'
          % (hub.stats['mod_changes'] - before),
          all_mods(sim, (Q, Q)) and hub.stats['mod_changes'] == before)
    sim.run(100, until=lambda s: state(s.app(2), mid) in ('delivered',
                                                         'failed'))
    check('200 kB at 16.5 dB pi/4-DQPSK intact (%d corrupted frames '
          'repaired by ARQ)' % sim.stats['corrupt'],
          rx_file(sim, 3, 'hy.bin') == data)


def t_forced():
    print('\n--- modulation=qpsk on the hub: pi/4-DQPSK even at 12 dB')
    sim, addrs = network(3, seed=17, snr_db=12.0,
                         roles={1: 'hub'}, mac={'modulation': 'qpsk'})
    sim.run(40, until=lambda s: s.joined())
    sim.run(3)
    check('forced pi/4-DQPSK both ways', all_mods(sim, (Q, Q)))
    check('the MAP stays DBPSK, so members still join and follow',
          sim.joined())


def t_failover():
    print('\n--- hub fails: the new hub starts DBPSK and adapts')
    sim, addrs = network(4, seed=21)
    sim.run(40, until=lambda s: s.joined())
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    sim.kill(1)
    sim.run(30, until=lambda s: s.joined())
    hub = hub_of(sim)
    check('new hub %d, everyone rejoined' % hub.my_addr, sim.joined())
    t0 = sim.now
    ok = sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    check('links pi/4-DQPSK again %.1f s later' % (sim.now - t0), ok)
    sim.app(3).submit('text', text='still here', to=4)
    sim.run(10, until=lambda s: 'still here' in [
        m.get('text') for m in s.app(4).messages])
    check('chat works', 'still here' in [m.get('text')
                                         for m in sim.app(4).messages])


def t_recost():
    print('\n--- a queued relay frame re-costed when the link changes')
    sim, addrs = network(3, seed=4)
    sim.run(40, until=lambda s: s.joined())
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    hub = hub_of(sim)
    raw = L.build(L.FT_DATA, 3, 2, 1, 0, os.urandom(300), 0, 0)
    hub.relay_q.append((raw, 3, M.frame_cost(len(raw), Q), None))
    hub.relay_bytes += M.frame_cost(len(raw), Q)
    hub.members[3].dl.mod = B
    room = M.frame_cost(len(raw), Q) + 10
    app, hub.app = hub.app, None
    got = hub._dl_next(room, sim.now)
    check('does not fit at DBPSK: held back', got is None)
    got = hub._dl_next(M.frame_cost(len(raw), B), sim.now)
    hub.app = app
    check('sent at DBPSK when there is room', got is not None
          and got[1] == B and hub.relay_bytes == 0)


def t_review():
    print('\n--- review regressions')
    # 1. An SNR exit while pi/4-DQPSK uplink frames are still in flight:
    #    those leftovers must not block the way back.
    sim, addrs = network(3, seed=2, snr_jitter=0.5, roles={1: 'hub'})
    sim.run(40, until=lambda s: s.joined())
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    warm(sim, 2, 3)
    sim.app(2).submit('file', name='x.bin', mime='', data=os.urandom(3000000),
                      to=3)
    sim.run(3)
    sim.snr[(2, 1)] = 14.4
    sim.run(6)
    down = mods(sim, 2)[0] == B
    sim.snr[(2, 1)] = 25.0
    t0 = sim.now
    ok = sim.run(40, until=lambda s: mods(s, 2)[0] == Q)
    check('uplink faded to DBPSK and came back %.1f s after recovery'
          % (sim.now - t0), down and ok)
    # 2. Frames after a contention burst are not charged to its sender.
    hub = hub_of(sim)
    ad2 = hub.members[2].ul
    before = ad2.bad
    k = (hub.n_next + hub.lead) & 0xFFFF
    up = L.build(L.FT_UPHDR, 1, 2, 0, 0,
                 M.pack_uphdr(M.UF_CONT, k, 1, hub.members[2].rseq, 0, 0, 1,
                              hub.term, 0, 25.0, 0, 0), 0, 0)
    bad = L.build(L.FT_DATA, 3, 3, 1, 0, b'x' * 300, 0, 0)
    bad = bad[:-1] + bytes([bad[-1] ^ 0x5A])
    s0 = k * hub.cfg.cycle + 5000
    for _ in range(25):
        hub.on_rx_frame(s0, up, sim.now, {'snr_db': 25.0, 'mod': B})
        hub.on_rx_frame(s0 + 120000, bad, sim.now, {'snr_db': 25.0,
                                                    'mod': Q})
    check('lost QPSK frames after a contention UPHDR charged to nobody',
          ad2.bad == before)
    # 3. A member hears of each change once (feedback only, not grants).
    sim, addrs = network(3, seed=8)
    sim.run(40, until=lambda s: s.joined())
    sim.run(20, until=lambda s: all_mods(s, (Q, Q)))
    sim.run(1)                           # member 3 has heard of it
    evs = []
    app3 = sim.app(3)
    orig = app3.mac_event

    def spy(ev, _o=orig):
        if ev.get('e') == 'mac_mod':
            evs.append((round(sim.now, 2), ev.get('up'), ev.get('down')))
        _o(ev)
    app3.mac_event = spy
    warm(sim, 2, 3)
    mid, _ = send_file(sim, 2, 3, 200000, 'ev.bin')
    sim.run(1)
    sim.snr[(1, 3)] = 13.5
    sim.run(5, until=lambda s: mods(s, 3)[1] == B)
    sim.run(2)
    sim.snr[(1, 3)] = 25.0
    sim.run(10, until=lambda s: mods(s, 3)[1] == Q)
    sim.run(2)
    check('member 3 told of 2 changes in 2 events (%s)' % evs, len(evs) == 2
          and evs[0][2] == 'BPSK' and evs[1][2] == 'QPSK')
    # 4. A grant with a modulation this node does not know: DBPSK burst.
    real = M.pack_map

    def odd(m):
        m = dict(m)
        m['grants'] = [(g[0], g[1], g[2], g[3], 3 if g[0] == 2 else g[4])
                       for g in m['grants']]
        return real(m)
    M.pack_map = odd
    try:
        mid = sim.app(2).submit('text', text='mod 3 grant', to=3)
        sim.run(5, until=lambda s: state(s.app(2), mid) == 'delivered')
    finally:
        M.pack_map = real
    check('unknown grant modulation: the member still sends (DBPSK)',
          state(sim.app(2), mid) == 'delivered')


def main():
    t0 = time.time()
    for t in (t_formats, t_rule, t_clean, t_gain, t_weak, t_fade, t_guard,
              t_hysteresis, t_forced, t_failover, t_recost, t_review):
        t()
    print('\n(%.0f s)' % (time.time() - t0))
    if FAILURES:
        print('FAILED: %d check(s):' % len(FAILURES))
        for f in FAILURES:
            print('   ' + f)
        sys.exit(1)
    print('all r7.2 adaptation checks passed')


if __name__ == '__main__':
    main()
