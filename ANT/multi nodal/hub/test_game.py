"""r7.1 Snakes & Ladders: engine, fair dice, protocol, and a game over the air.

    python3 test_game.py

Part 1 drives SnakesManager objects through an in-memory broadcast with
loss, duplication and reordering. Part 2 plays a whole game between
complete nodes in the frame-level simulator, with a hub failover in the
middle.
"""

import hashlib
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bpsk_game as G                                           # noqa: E402
import bpsk_mac_sim as S                                        # noqa: E402

FAILURES = []


def check(label, cond, detail=''):
    print('  [%s] %s%s' % ('PASS' if cond else 'FAIL', label,
                           (' - ' + detail) if detail else ''), flush=True)
    if not cond:
        FAILURES.append(label)


# ------------------------------------------------------------------ engine
def t_dice_and_rules():
    print('\n--- dice and rules')
    rng = random.Random(1)
    seed = bytes(rng.getrandbits(8) for _ in range(32))
    n = 60000
    counts = [0] * 7
    for t in range(n):
        counts[G.die(seed, t)] += 1
    exp = n / 6.0
    chi2 = sum((counts[k] - exp) ** 2 / exp for k in range(1, 7))
    check('die is uniform over 60000 rolls (chi-square %.1f, 5 dof, p>0.001 '
          'needs < 20.5)' % chi2, chi2 < 20.5 and counts[0] == 0,
          str(counts[1:]))
    check('die is deterministic', [G.die(seed, t) for t in range(50)]
          == [G.die(seed, t) for t in range(50)])
    check('different seeds give different sequences',
          [G.die(seed, t) for t in range(40)]
          != [G.die(b'\x01' + seed[1:], t) for t in range(40)])
    check('ladder: 0 + 3 -> 22', G.move(0, 3)[2:4] == (22, 'ladder'))
    check('snake: 14 + 3 -> 17 -> 4', G.move(14, 3)[1:4] == (17, 4, 'snake'))
    path, land, to, via, bounced = G.move(97, 5)
    check('overshoot bounces back: 97 + 5 -> 98 via 100',
          path == [98, 99, 100, 99, 98] and to == 98 and bounced)
    check('exactly 100 wins: 94 + 6 -> 100',
          G.move(94, 6)[2] == 100 and not G.move(94, 6)[4])
    check('bounce onto a snake head: 98 + 5 -> 100 -> 97 -> 78',
          G.move(98, 5)[0] == [99, 100, 99, 98, 97]
          and G.move(98, 5)[1:4] == (97, 78, 'snake'))
    ends = set(G.LADDERS.values()) | set(G.SNAKES.values())
    starts = set(G.LADDERS) | set(G.SNAKES)
    check('board: no chained snake or ladder, nothing on 100',
          not (ends & starts) and G.GOAL not in starts
          and len(G.LADDERS) == 8 and len(G.SNAKES) == 8)
    # Sixes: find a seed that rolls 6, 6, 6 first.
    k = 0
    while True:
        s = hashlib.sha256(b'six%d' % k).digest()
        if [G.die(s, t) for t in range(3)] == [6, 6, 6]:
            break
        k += 1
    g = G.Game('00000001', 1, 0.0)
    g.players = [1, 2]
    g.seed = s
    g.pos = {1: 0, 2: 0}
    g.phase = 'play'
    turns = [g.current()]
    for _ in range(3):
        g.roll(0.0)
        turns.append(g.current())
    check('a six rolls again, twice at most: turns %s' % turns,
          turns == [1, 1, 1, 2])


# ------------------------------------------------------- in-memory network
class Bus(object):
    """Broadcast between managers with loss, duplication and reordering."""

    def __init__(self, addrs, seed=1, loss=0.0, dup=0.0, shuffle=False):
        self.rng = random.Random(seed)
        self.loss, self.dup, self.shuffle = loss, dup, shuffle
        self.q = []
        self.now = 1000.0
        self.dead = set()
        self.drop_kinds = {}          # addr -> set of kinds it never gets
        self.mgr = {}
        for a in addrs:
            self.mgr[a] = G.SnakesManager(
                a, (lambda d, a=a: self.q.append((a, d))),
                nick=lambda x: 'P%d' % x, online=lambda: set(addrs),
                rng=self._rand(a))
        self.events = {a: [] for a in addrs}

    def _rand(self, a):
        r = random.Random(a * 7919)
        return lambda n: bytes(r.getrandbits(8) for _ in range(n))

    def deliver(self):
        while self.q:
            batch, self.q = self.q, []
            if self.shuffle:
                self.rng.shuffle(batch)
            for src, d in batch:
                for a, m in self.mgr.items():
                    if a == src or a in self.dead:
                        continue
                    if d['k'] in self.drop_kinds.get(a, ()):
                        continue
                    if self.loss and self.rng.random() < self.loss \
                            and d['k'] == 'roll':
                        continue
                    copies = 2 if self.rng.random() < self.dup else 1
                    for _ in range(copies):
                        self.events[a] += m.on_msg(src, dict(d), self.now)

    def act(self, a, kind):
        self.events[a] += self.mgr[a].action(kind, self.now, nick='P%d' % a)
        self.deliver()

    def tick(self, dt=1.0):
        self.now += dt
        for a, m in self.mgr.items():
            if a not in self.dead:
                self.events[a] += m.tick(self.now)
        self.deliver()

    def state(self, a):
        g = self.mgr[a].games.get(self.mgr[a].current)
        if g is None:
            return None
        return (g.phase, g.t, tuple(sorted(g.pos.items())), g.winner,
                tuple(g.players))


def play(bus, players, creator, max_steps=3000, absent=()):
    """Everyone present rolls when it is their turn."""
    bus.act(creator, 'new')
    for a in players:
        if a != creator:
            bus.act(a, 'join')
    bus.act(creator, 'start')
    for _ in range(40):
        bus.tick(1.0)
        g = bus.mgr[creator].games[bus.mgr[creator].current]
        if g.phase == 'play':
            break
    for _ in range(max_steps):
        g = bus.mgr[creator].games[bus.mgr[creator].current]
        if g.phase == 'over':
            break
        moved = False
        for a in players:
            if a in absent or a in bus.dead:
                continue
            ga = bus.mgr[a].games.get(bus.mgr[a].current)
            if ga is not None and ga.phase == 'play' and ga.current() == a:
                bus.act(a, 'roll')
                moved = True
                break
        if not moved:
            bus.tick(1.0)
    return bus.mgr[creator].games[bus.mgr[creator].current]


def t_protocol():
    print('\n--- protocol: 4 players, lossless')
    bus = Bus([1, 2, 3, 4], seed=2)
    g = play(bus, [1, 2, 3, 4], creator=2)
    states = {a: bus.state(a) for a in (1, 2, 3, 4)}
    check('the game ends with a winner (%s after %d rolls)' % (g.winner, g.t),
          g.phase == 'over' and g.winner in (1, 2, 3, 4))
    check('every node holds the identical final state',
          len(set(states.values())) == 1)
    check('the player order is the creator\'s', g.players[0] == 2)
    check('no integrity flags', not any(bus.mgr[a].games[g.gid].flags
                                        for a in (1, 2, 3, 4)))
    # The seed depends on every player's secret.
    reveals = dict(bus.mgr[2].games[g.gid].revealed)
    other = dict(reveals)
    other[3] = bytes(16)
    check('the seed depends on every reveal',
          G.make_seed(g.gid, g.players, reveals)
          != G.make_seed(g.gid, g.players, other))


def t_disorder():
    print('\n--- rolls delivered shuffled, duplicated and lost')
    finals = set()
    for seed in range(4):
        bus = Bus([1, 2, 3], seed=10 + seed, loss=0.3, dup=0.3, shuffle=True)
        g = play(bus, [1, 2, 3], creator=1)
        bus.tick(1.0)
        # One last roll message after the end catches up anyone behind.
        st = {a: bus.state(a) for a in (1, 2, 3)}
        lag = [a for a in (2, 3) if st[a] != st[1]]
        for a in lag:
            m = bus.mgr[a]
            gl = m.games[g.gid]
            m.on_msg(1, {'k': 'roll', 'g': g.gid, 't': g.t - 1}, bus.now)
        st = {a: bus.state(a) for a in (1, 2, 3)}
        finals.add(len(set(st.values())) == 1 and g.phase == 'over')
    check('4 games with 30% of rolls lost, 30% duplicated, every batch '
          'shuffled: all nodes end identical', finals == {True})


def t_fast_forward_and_auto():
    print('\n--- a node misses rolls; a player is away')
    bus = Bus([1, 2, 3], seed=5)
    bus.drop_kinds[3] = {'roll'}
    bus.act(1, 'new')
    bus.act(2, 'join')
    bus.act(3, 'join')
    bus.act(1, 'start')
    for _ in range(5):
        bus.tick(1.0)
    gid = bus.mgr[1].current
    for _ in range(6):
        g = bus.mgr[1].games[gid]
        cur = g.current()
        if cur in (1, 2):
            bus.act(cur, 'roll')
        else:
            bus.mgr[3].games[gid].t = bus.mgr[3].games[gid].t   # no-op
            bus.drop_kinds[3] = set()
            bus.act(3, 'roll') if bus.mgr[3].games[gid].current() == 3 \
                else bus.tick(1)
            bus.drop_kinds[3] = {'roll'}
    behind = bus.mgr[3].games[gid].t
    bus.drop_kinds[3] = set()
    while bus.mgr[1].games[gid].current() == 3:
        bus.tick(1.0)
    bus.act(bus.mgr[1].games[gid].current(), 'roll')
    check('node 3 was %d rolls behind and caught up on the next roll'
          % (bus.mgr[1].games[gid].t - 1 - behind),
          bus.state(3) == bus.state(1))
    # Player 2 goes away: after AUTO_NEXT the next player rolls for it.
    bus2 = Bus([1, 2, 3], seed=6)
    g = play(bus2, [1, 2, 3], creator=1, absent=(2,), max_steps=6000)
    autos = [m for a in (1, 3) for e in bus2.events[a]
             if (m := e.get('move')) and m.get('auto')]
    check('an absent player is rolled for by the others (%d auto rolls) and '
          'the game still ends' % len(autos), autos and g.phase == 'over'
          and len({bus2.state(a) for a in (1, 3)}) == 1)


def t_integrity():
    print('\n--- a bad reveal, a dropped player')
    bus = Bus([1, 2, 3], seed=7)
    bus.act(1, 'new')
    bus.act(2, 'join')
    bus.act(3, 'join')
    gid = bus.mgr[1].current
    bus.mgr[2].secrets[gid] = bytes(16)     # 2 will reveal something else
    bus.act(1, 'start')
    for _ in range(25):
        bus.tick(1.0)
    flags = bus.mgr[3].games[gid].flags
    check('a reveal that does not match its commitment is flagged',
          any('does not match' in f for f in flags), str(flags))
    # A creator that leaves out a player who revealed.
    bus = Bus([1, 2, 3], seed=8)
    bus.act(1, 'new')
    bus.act(2, 'join')
    bus.act(3, 'join')
    gid = bus.mgr[1].current
    real_send = bus.mgr[1].send

    def cheat(d):
        if d['k'] == 'begin':
            d = dict(d, p=[a for a in d['p'] if a != 3])
            d['r'] = {k: v for k, v in d['r'].items() if k != '3'}
        real_send(d)
    bus.mgr[1].send = cheat
    bus.act(1, 'start')
    for _ in range(25):
        bus.tick(1.0)
    flags = bus.mgr[2].games[gid].flags
    check('a player who revealed but was left out by the creator is flagged '
          'on the other nodes', any('left out' in f for f in flags),
          str(flags))


def t_sync():
    print('\n--- a node arrives in the middle of a game')
    bus = Bus([1, 2, 3, 4], seed=9)
    bus.dead.add(4)
    bus.act(1, 'new')
    bus.act(2, 'join')
    bus.act(1, 'start')
    for _ in range(5):
        bus.tick(1.0)
    gid = bus.mgr[1].current
    for _ in range(8):
        bus.act(bus.mgr[1].games[gid].current(), 'roll')
    bus.dead.discard(4)
    bus.act(bus.mgr[1].games[gid].current(), 'roll')     # 4 sees a roll
    for _ in range(5):
        bus.tick(1.0)
    check('node 4 asked, got the state and matches the players (roll %d)'
          % bus.mgr[1].games[gid].t, bus.state(4) == bus.state(1))
    bus.act(bus.mgr[1].games[gid].current(), 'roll')
    check('and follows the next roll', bus.state(4) == bus.state(1))


# --------------------------------------------------------- over the air
def t_air():
    print('\n--- a whole game between complete nodes, with a hub failover')
    sim = S.FrameSim(security=True, seed=31)
    addrs = [1, 2, 3, 4]
    sim.provision(addrs)
    for a in addrs:
        sim.add(a)
    assert sim.run(60, until=lambda s: s.joined())
    sim.run(12)
    hub = sim.hubs()[0]
    players = [a for a in addrs if a != hub]
    creator = players[0]
    sim.app(creator).submit('game', action='new')
    ok = sim.run(10, until=lambda s: all(
        s.app(a).game.snapshot() for a in addrs))
    check('every node sees the new table', ok)
    for a in players[1:]:
        sim.app(a).submit('game', action='join')
    ok = sim.run(10, until=lambda s: len(
        s.app(creator).game.snapshot()['players']) == 3)
    sim.app(creator).submit('game', action='start')
    ok = sim.run(30, until=lambda s: all(
        (s.app(a).game.snapshot() or {}).get('phase') == 'play'
        for a in addrs))
    check('the game began on every node (spectator hub included)', ok)
    rng = random.Random(4)
    killed = [False]
    pending = {}

    def step(s):
        snap = s.app(creator).game.snapshot()
        if snap['phase'] == 'over':
            return True
        if snap['t'] >= 12 and not killed[0]:
            killed[0] = True
            s.kill(hub)
        for a in players:
            sn = s.app(a).game.snapshot()
            if sn and sn['can_roll'] and a not in pending:
                pending[a] = s.now + rng.uniform(0.3, 1.5)
            if a in pending and s.now >= pending[a]:
                del pending[a]
                s.app(a).submit('game', action='roll')
        return False
    ok = sim.run(900, until=step, check_every=0.1)
    sim.run(8)
    snaps = {a: sim.app(a).game.snapshot() for a in players}
    finals = {a: (sn['phase'], sn['t'], sn['winner'],
                  tuple((p['addr'], p['pos']) for p in sn['players']))
              for a, sn in snaps.items()}
    check('the game reached a winner (%s after %d rolls, hub %d killed at '
          'roll 12, new hub %s)' % (snaps[creator]['winner_name'],
                                    snaps[creator]['t'], hub, sim.hubs()),
          ok and killed[0] and snaps[creator]['phase'] == 'over')
    check('all three players hold the identical final board',
          len(set(finals.values())) == 1, str(finals))
    note = [m['text'] for m in sim.app(players[2]).messages
            if m.get('kind') == 'system' and 'won' in m.get('text', '')]
    check('the win is announced in the Everyone conversation', bool(note))


def main():
    for t in (t_dice_and_rules, t_protocol, t_disorder,
              t_fast_forward_and_auto, t_integrity, t_sync, t_air):
        t()
    print('\n%s' % ('all game checks passed' if not FAILURES
                    else 'FAILED: %d check(s)' % len(FAILURES)))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
