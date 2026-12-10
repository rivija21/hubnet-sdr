"""Snakes & Ladders over the r7.1 group channel.

Pure Python, no radio: the app hands it group messages and UI actions; it
returns events for the UI and messages to broadcast.

Fair dice without a dealer (SPEC_r7.1 section 8)
-------------------------------------------------
Nobody can pick the dice, the table creator included:

  1. Every player commits to a secret 16-byte value r when joining:
     c = SHA-256('snl-commit|' + game id + address + r)[:16].
  2. The creator closes the table (START, player order fixed). Every player
     then reveals r. The creator publishes all reveals it has (BEGIN); every
     node checks each one against its commitment.
  3. seed = SHA-256('snl-seed|' + game id + (address + r) for each player in
     order). One honest player's r is enough to make the seed uniform.
  4. Roll t (counting every roll of the game from 0) is
     die(t) = first byte b < 252 of SHA-256('snl-die|' + seed + t), b % 6 + 1.

Because every roll follows from the seed, a ROLL message only says "roll t
happened" (the player clicked). Any node can roll for a player who is away
(AUTO) and gets the same number, so it does not matter which arrives first,
or twice, or out of order: a node that missed roll t applies it when it sees
roll t+1. The order of the moves is the same everywhere without any total
order from the network.

Snakes & Ladders has no decisions, so knowing the seed (and every future
roll) gives no player an advantage; the commit-reveal only stops anyone from
choosing it. Every node checks BEGIN against START and the commitments: a
player list that differs from START (other than leaving out players who never
revealed), a reveal that does not open its commitment, or a player who
revealed but was left out makes the game VOID on every honest node. A STATE
(for late nodes) is only taken from the creator or a player, and never
changes the players or reveals of a game this node already follows.

Rules: 10 x 10 board, start off the board (square 0). Exactly 100 to win;
an overshoot bounces back from 100. A six gives another roll, at most two
extra rolls in a row. Up to 6 players; one is enough to practise.
"""

import hashlib
import os
import time

LADDERS = {3: 22, 8: 30, 21: 42, 28: 55, 36: 57, 50: 69, 71: 92, 80: 99}
SNAKES = {17: 4, 32: 10, 48: 26, 62: 18, 75: 56, 88: 67, 95: 74, 97: 78}
GOAL = 100
MAX_PLAYERS = 6
MAX_SIXES = 2                # extra rolls in a row
REVEAL_TIMEOUT = 20.0        # creator begins with whoever has revealed
AUTO_NEXT = 20.0             # the next player rolls for an absent one
AUTO_ANY = 30.0              # then the creator, then anyone
SYNC_GAP = 4.0
COLORS = ['#c0392b', '#2271b3', '#e0a100', '#2e8b57', '#8e44ad', '#e67e22']


MAX_GAMES = 8


def _int(v, lo=0, hi=0xFFFFFFFF):
    """An integer field from a peer, or None (bools, floats, junk refused)."""
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if lo <= v <= hi else None


def _addrs(v):
    """A player list from a peer: distinct addresses 1-254, or None."""
    if not isinstance(v, list) or len(v) > MAX_PLAYERS:
        return None
    out = [_int(a, 1, 254) for a in v]
    if None in out or len(set(out)) != len(out):
        return None
    return out


def commitment(gid, addr, r):
    return hashlib.sha256(b'snl-commit|' + bytes.fromhex(gid) + bytes([addr])
                          + r).digest()[:16]


def make_seed(gid, players, reveals):
    h = hashlib.sha256(b'snl-seed|' + bytes.fromhex(gid))
    for a in players:
        h.update(bytes([a]) + reveals[a])
    return h.digest()


def die(seed, t):
    data = hashlib.sha256(b'snl-die|' + seed + int(t).to_bytes(4, 'big')).digest()
    k = 0
    while True:
        for b in data:
            if b < 252:
                return b % 6 + 1
        k += 1
        data = hashlib.sha256(data + bytes([k])).digest()


def move(pos, d):
    """(squares walked, final square, via, bounced) for a die d from pos."""
    path = []
    p = pos
    bounced = False
    for _ in range(d):
        if p == GOAL or (bounced and p > 0):
            p -= 1
            bounced = True
        else:
            p += 1
        path.append(p)
    land = p
    via = None
    if land in LADDERS:
        via, p = 'ladder', LADDERS[land]
    elif land in SNAKES:
        via, p = 'snake', SNAKES[land]
    return path, land, p, via, bounced


class Game(object):
    def __init__(self, gid, creator, now):
        self.gid = gid
        self.creator = creator
        self.phase = 'lobby'         # lobby | reveal | play | over | cancelled
        self.joined = [creator]      # join order as this node saw it
        self.names = {}
        self.commits = {}
        self.revealed = {}           # addr -> r (bytes), as seen here
        self.players = []
        self.seed = None
        self.pos = {}
        self.t = 0                   # rolls applied
        self.cur = 0
        self.sixes = 0
        self.winner = None
        self.moves = []              # recent moves, newest last
        self.created = now
        self.phase_at = now
        self.last_move_at = now
        self.flags = []              # integrity warnings

    def begin(self, players, reveals, now):
        self.players = list(players)
        self.seed = make_seed(self.gid, self.players, reveals)
        self.pos = {a: 0 for a in self.players}
        self.t, self.cur, self.sixes = 0, 0, 0
        self.phase = 'play'
        self.phase_at = self.last_move_at = now

    def current(self):
        return self.players[self.cur] if self.players else None

    def roll(self, now, by=None):
        """Apply roll self.t. Returns the move."""
        a = self.current()
        d = die(self.seed, self.t)
        path, land, to, via, bounced = move(self.pos[a], d)
        frm = self.pos[a]
        self.pos[a] = to
        win = to == GOAL
        extra = d == 6 and self.sixes < MAX_SIXES and not win
        mv = {'t': self.t, 'addr': a, 'die': d, 'from': frm, 'path': path,
              'land': land, 'to': to, 'via': via, 'bounce': bounced,
              'extra': extra, 'win': win, 'by': by,
              'auto': by is not None and by != a}
        self.t += 1
        if extra:
            self.sixes += 1
        else:
            self.sixes = 0
            self.cur = (self.cur + 1) % len(self.players)
        if win:
            self.winner = a
            self.phase = 'over'
            self.phase_at = now
        self.last_move_at = now
        self.moves.append(mv)
        del self.moves[:-12]
        return mv


class SnakesManager(object):
    """Tables, protocol and timers for one node.

    send(dict) broadcasts a game message on the group channel (signed by the
    group layer). Every entry point returns a list of UI events:
        {'game': snapshot, 'move': move or None, 'note': text or None}
    """

    def __init__(self, my_addr, send, nick=lambda a: 'Node %d' % a,
                 online=lambda: set(), rng=None):
        self.my_addr = my_addr
        self.send = send
        self.nick = nick
        self.online = online
        self.games = {}
        self.current = None
        self.secrets = {}            # gid -> our r
        self.sync_asked = {}         # gid -> time
        self.sync_due = {}           # gid -> time to answer a SYNC
        self.urandom = rng or os.urandom
        self.now = time.time()

    # ------------------------------------------------------------ helpers
    def _evt(self, g, move=None, note=None):
        return [{'game': self.snapshot(g), 'move': move, 'note': note}]

    def _name(self, g, a):
        return g.names.get(a) or self.nick(a)

    def snapshot(self, g=None):
        g = g or self.games.get(self.current)
        if g is None:
            return None
        me = self.my_addr
        players = (g.players if g.players and g.phase in ('reveal', 'play',
                                                          'over')
                   else g.joined)
        cur = g.current() if g.phase == 'play' else None
        return {
            'gid': g.gid, 'phase': g.phase, 'creator': g.creator,
            'creator_name': self._name(g, g.creator),
            'players': [{'addr': a, 'nick': self._name(g, a),
                         'pos': g.pos.get(a, 0),
                         'color': COLORS[i % len(COLORS)],
                         'revealed': a in g.revealed,
                         'online': a == me or a in self.online()}
                        for i, a in enumerate(players)],
            'turn': cur, 't': g.t, 'winner': g.winner,
            'winner_name': self._name(g, g.winner) if g.winner else None,
            'moves': list(g.moves[-6:]),
            'me': me, 'mine': me in players,
            'can_join': (g.phase == 'lobby' and me not in g.joined
                         and len(g.joined) < MAX_PLAYERS),
            'can_start': g.phase == 'lobby' and g.creator == me,
            'can_roll': g.phase == 'play' and cur == me,
            'can_cancel': g.creator == me and g.phase in ('lobby', 'reveal',
                                                          'play'),
            'void': g.phase == 'void',
            'auto_in': (round(max(0.0, AUTO_NEXT - (self.now - g.last_move_at)), 1)
                        if g.phase == 'play' else None),
            'flags': list(g.flags),
            'ladders': LADDERS, 'snakes': SNAKES}

    def _trim(self, keep=None):
        """At most MAX_GAMES tables are remembered; finished ones go first."""
        while len(self.games) > MAX_GAMES:
            order = sorted(self.games.values(), key=lambda g: (
                g.phase in ('lobby', 'reveal', 'play'), g.created))
            drop = next((g for g in order
                         if g.gid not in (keep, self.current)), None)
            if drop is None:
                return
            del self.games[drop.gid]
            self.secrets.pop(drop.gid, None)

    def _commit(self, gid):
        r = self.urandom(16)
        self.secrets[gid] = r
        return commitment(gid, self.my_addr, r).hex()

    # ------------------------------------------------------------ actions
    def action(self, kind, now, gid=None, nick=None):
        self.now = now
        g = self.games.get(gid or self.current)
        me = self.my_addr
        if kind == 'new':
            gid = self.urandom(4).hex()
            g = self.games[gid] = Game(gid, me, now)
            self._trim(keep=gid)
            c = self._commit(gid)
            g.names[me] = nick or self.nick(me)
            g.commits[me] = bytes.fromhex(c)
            self.current = gid
            self.send({'k': 'new', 'g': gid, 'c': c, 'n': g.names[me]})
            return self._evt(g, note='%s opened a Snakes & Ladders table'
                             % g.names[me])
        if g is None:
            return []
        if kind == 'join' and g.phase == 'lobby' and me not in g.joined:
            c = self._commit(g.gid)
            g.joined.append(me)
            g.names[me] = nick or self.nick(me)
            g.commits[me] = bytes.fromhex(c)
            self.send({'k': 'join', 'g': g.gid, 'c': c, 'n': g.names[me]})
            return self._evt(g)
        if kind == 'start' and g.phase == 'lobby' and g.creator == me:
            players = g.joined[:MAX_PLAYERS]
            g.players = players
            g.phase = 'reveal'
            g.phase_at = now
            self.send({'k': 'start', 'g': g.gid, 'p': players})
            self._reveal(g)
            return self._evt(g, note='Snakes & Ladders: %s'
                             % ', '.join(self._name(g, a) for a in players))
        if kind == 'roll' and g.phase == 'play' and g.current() == me:
            self.send({'k': 'roll', 'g': g.gid, 't': g.t})
            mv = g.roll(now, by=me)
            return self._evt(g, mv, self._win_note(g, mv))
        if kind == 'cancel' and g.creator == me and g.phase != 'over':
            g.phase = 'cancelled'
            self.send({'k': 'cancel', 'g': g.gid})
            return self._evt(g, note='the Snakes & Ladders table was closed')
        return []

    def _reveal(self, g):
        r = self.secrets.get(g.gid)
        if r is not None and self.my_addr in g.players:
            g.revealed[self.my_addr] = r
            self.send({'k': 'reveal', 'g': g.gid, 'r': r.hex()})

    def _win_note(self, g, mv):
        if mv and mv.get('win'):
            return '%s won Snakes & Ladders!' % self._name(g, mv['addr'])
        return None

    # ------------------------------------------------------------ receive
    def on_msg(self, origin, d, now):
        self.now = now
        if not isinstance(d, dict):
            return []
        try:
            return self._on_msg(origin, d, now)
        except (ValueError, TypeError, AttributeError, KeyError,
                OverflowError):
            return []                    # malformed: ignored

    def _on_msg(self, origin, d, now):
        kind, gid = d.get('k'), d.get('g')
        if not isinstance(gid, str) or len(gid) != 8:
            return []
        try:
            bytes.fromhex(gid)
        except ValueError:
            return []
        g = self.games.get(gid)
        if kind == 'new':
            if g is not None:
                return []
            g = self.games[gid] = Game(gid, origin, now)
            g.names[origin] = str(d.get('n') or '')[:32] or self.nick(origin)
            g.commits[origin] = self._hex(d.get('c'), 16)
            self._trim()
            cur = self.games.get(self.current)
            if cur is None or cur.phase not in ('lobby', 'reveal', 'play') \
                    or self.my_addr not in (cur.players or cur.joined):
                self.current = gid
            return self._evt(g, note='%s opened a Snakes & Ladders table - '
                             'join from the game panel' % g.names[origin])
        if kind == 'sync':
            if g is not None and g.phase in ('play', 'over'):
                delay = 0.0 if g.creator == self.my_addr else 3.0
                self.sync_due.setdefault(gid, now + delay)
            return []
        if g is None:
            if kind == 'state':
                return self._adopt(origin, d, now)
            last = self.sync_asked.get(gid, -1e9)
            if kind in ('roll', 'begin', 'start') and now - last > SYNC_GAP:
                self.sync_asked[gid] = now
                self.send({'k': 'sync', 'g': gid})
            return []
        if kind == 'join' and g.phase == 'lobby':
            if origin not in g.joined and len(g.joined) < MAX_PLAYERS:
                g.joined.append(origin)
                g.names[origin] = str(d.get('n') or '')[:32] or self.nick(origin)
                g.commits[origin] = self._hex(d.get('c'), 16)
                return self._evt(g)
            return []
        if kind == 'start' and origin == g.creator and g.phase == 'lobby':
            players = _addrs(d.get('p'))
            if not players:
                return []
            g.players = players
            g.phase = 'reveal'
            g.phase_at = now
            self._reveal(g)
            return self._evt(g, note='Snakes & Ladders: %s'
                             % ', '.join(self._name(g, a) for a in players))
        if kind == 'reveal' and g.phase in ('reveal', 'lobby'):
            r = self._hex(d.get('r'), 16)
            if r is not None and origin in g.commits:
                if commitment(gid, origin, r) == g.commits[origin]:
                    g.revealed[origin] = r
                else:
                    g.flags.append('%s revealed a value that does not match '
                                   'its commitment' % self._name(g, origin))
            return self._evt(g)
        if kind == 'begin' and origin == g.creator and g.phase in ('reveal',
                                                                   'lobby'):
            return self._on_begin(g, d, now)
        if kind == 'roll' and g.phase == 'play':
            t = _int(d.get('t'))
            if t is None:
                return []
            if t < g.t or t > g.t + 400:
                return []
            evs = []
            while g.t <= t and g.phase == 'play':
                by = origin if g.t == t else None
                mv = g.roll(now, by=by)
                evs += self._evt(g, mv, self._win_note(g, mv))
            return evs
        if kind == 'state':
            self.sync_due.pop(gid, None)
            return self._adopt(origin, d, now)
        if kind == 'cancel' and origin == g.creator and g.phase != 'over':
            g.phase = 'cancelled'
            return self._evt(g, note='the Snakes & Ladders table was closed')
        return []

    @staticmethod
    def _hex(v, n):
        try:
            b = bytes.fromhex(str(v))
        except ValueError:
            return None
        return b if len(b) == n else None

    def _on_begin(self, g, d, now):
        players = _addrs(d.get('p'))
        rmap = d.get('r')
        if players is None or not isinstance(rmap, dict):
            return []
        reveals = {}
        for a in players:
            r = self._hex(rmap.get(str(a)), 16)
            if r is None:
                return []
            reveals[a] = r
        problems = []
        if g.players:
            # Only players from START, in START's order, may appear; leaving
            # out someone who never revealed is the one allowed change.
            pos = [g.players.index(a) if a in g.players else -1
                   for a in players]
            if -1 in pos or pos != sorted(pos):
                problems.append('the creator\'s player list does not match '
                                'the one it started with')
        for a in players:
            c = g.commits.get(a)
            if c is None:
                g.flags.append('could not check %s\'s reveal (its join was '
                               'not received here)' % self._name(g, a))
            elif commitment(g.gid, a, reveals[a]) != c:
                problems.append('the reveal published for %s does not match '
                                'its commitment' % self._name(g, a))
        for a in g.revealed:
            if a not in players:
                problems.append('%s revealed but was left out by the creator'
                                % self._name(g, a))
        if problems:
            g.flags.extend(problems)
            g.phase = 'void'
            g.phase_at = now
            return self._evt(g, note='Snakes & Ladders VOID: %s' % problems[0])
        if not players:
            g.phase = 'cancelled'
            return self._evt(g, note='nobody revealed - table closed')
        g.revealed.update(reveals)
        g.begin(players, reveals, now)
        return self._evt(g, note='Snakes & Ladders started - %s to roll first'
                         % self._name(g, g.current()))

    def _adopt(self, origin, d, now):
        """A STATE from another node, for a node that missed the start."""
        gid = d.get('g')
        players = _addrs(d.get('p'))
        t = _int(d.get('t'), 0, 100000)
        creator = _int(d.get('c'), 1, 254)
        rmap = d.get('r')
        if not players or t is None or creator is None \
                or not isinstance(rmap, dict):
            return []
        reveals = {a: self._hex(rmap.get(str(a)), 16) for a in players}
        if any(v is None for v in reveals.values()):
            return []
        # Only the creator or a player speaks for a table.
        if origin != creator and origin not in players:
            return []
        g = self.games.get(gid)
        if g is not None:
            if g.creator != creator:
                return []
            if g.phase in ('play', 'over'):
                # Never re-seed a game this node follows: only catch up.
                if g.players != players or any(
                        g.revealed.get(a) != reveals[a] for a in players):
                    msg = ('%s sent a game state that disagrees with this '
                           'one - ignored' % self._name(g, origin))
                    if msg not in g.flags:
                        g.flags.append(msg)
                    return self._evt(g)
                if g.t >= t:
                    return []
                evs = []
                while g.t < t and g.phase == 'play':
                    mv = g.roll(now)
                    evs = self._evt(g, mv, self._win_note(g, mv))
                return evs
            if g.phase in ('void', 'cancelled'):
                return []
            if g.players and any(a not in g.players for a in players):
                return []
            for a in players:
                c = g.commits.get(a)
                if c is not None and commitment(gid, a, reveals[a]) != c:
                    g.flags.append('a game state with a reveal that does not '
                                   'match %s\'s commitment - ignored'
                                   % self._name(g, a))
                    return self._evt(g)
        else:
            g = self.games[gid] = Game(gid, creator, now)
            self._trim(keep=gid)
        names = d.get('n')
        if isinstance(names, dict):
            for a, n in names.items():
                a = _int(int(a) if str(a).isdigit() else None, 1, 254)
                if a is not None:
                    g.names[a] = str(n)[:32]
        g.revealed.update(reveals)
        g.begin(players, reveals, now)
        while g.t < t and g.phase == 'play':
            g.roll(now)
        g.moves = []
        cur = self.games.get(self.current)
        if cur is None or cur is g or cur.phase not in ('lobby', 'reveal',
                                                        'play'):
            self.current = gid
        return self._evt(g, note='joined the Snakes & Ladders game in '
                         'progress (roll %d)' % g.t)

    # --------------------------------------------------------------- tick
    def tick(self, now):
        self.now = now
        evs = []
        for gid, g in list(self.games.items()):
            if (g.phase == 'reveal' and g.creator == self.my_addr
                    and (all(a in g.revealed for a in g.players)
                         or now - g.phase_at > REVEAL_TIMEOUT)):
                players = [a for a in g.players if a in g.revealed]
                self.send({'k': 'begin', 'g': gid, 'p': players,
                           'r': {str(a): g.revealed[a].hex() for a in players}})
                evs += self._on_begin(g, {'p': players,
                                          'r': {str(a): g.revealed[a].hex()
                                                for a in players}}, now)
            if g.phase == 'play':
                idle = now - g.last_move_at
                n = len(g.players)
                nxt = g.players[(g.cur + 1) % n] if n else None
                cur = g.current()
                mine = (cur == self.my_addr and idle > AUTO_NEXT
                        and n == 1)
                if (mine or (nxt == self.my_addr and nxt != cur
                             and idle > AUTO_NEXT)
                        or (g.creator == self.my_addr and idle > AUTO_ANY)
                        or idle > AUTO_ANY + 10.0 + (self.my_addr % 8)):
                    self.send({'k': 'roll', 'g': gid, 't': g.t, 'a': 1})
                    mv = g.roll(now, by=self.my_addr)
                    evs += self._evt(g, mv, self._win_note(g, mv))
            due = self.sync_due.get(gid)
            if due is not None and now >= due:
                del self.sync_due[gid]
                if g.phase in ('play', 'over'):
                    self.send({'k': 'state', 'g': gid, 'c': g.creator,
                               'p': g.players, 't': g.t,
                               'n': {str(a): self._name(g, a)
                                     for a in g.players},
                               'r': {str(a): self._rv(g, a)
                                     for a in g.players}})
        return evs

    def _rv(self, g, a):
        r = g.revealed.get(a)
        return r.hex() if r else None

    def note_state_seen(self, gid):
        """Someone else answered the SYNC: do not answer it too."""
        self.sync_due.pop(gid, None)
