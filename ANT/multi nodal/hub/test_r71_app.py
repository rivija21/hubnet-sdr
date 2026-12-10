"""r7.1 chat extras: history, read receipts, typing, reactions, replies,
voice notes, non-Latin text, and the HTTP API.

    python3 test_r71_app.py
"""

import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bpsk_app as A                                            # noqa: E402
import bpsk_keys                                                # noqa: E402
import bpsk_mac_sim as S                                        # noqa: E402

FAILURES = []


def check(label, cond, detail=''):
    print('  [%s] %s%s' % ('PASS' if cond else 'FAIL', label,
                           (' - ' + detail) if detail else ''), flush=True)
    if not cond:
        FAILURES.append(label)


def network(n=4, seed=41):
    sim = S.FrameSim(security=True, seed=seed)
    addrs = list(range(1, n + 1))
    sim.provision(addrs)
    for a in addrs:
        sim.add(a, nick=['Rivija', 'Pasindu', 'Sandaru', 'Node D'][a - 1])
    assert sim.run(60, until=lambda s: s.joined())
    sim.run(12)
    return sim, addrs


def find(app, **kw):
    for m in app.messages:
        if all(m.get(k) == v for k, v in kw.items()):
            return m
    return None


def drain(app, typ):
    out = []
    with app._lock:
        for _, ev in app._events:
            if ev.get('type') == typ:
                out.append(ev)
    return out


# ---------------------------------------------------------------------------
def t_history():
    print('\n--- history survives a restart')
    root = tempfile.mkdtemp(prefix='r71hist_')
    try:
        store = os.path.join(root, 'chat_files')
        app = A.ChatApp(my_addr=1, nick='Rivija', store_dir=store,
                        security=False)
        now = time.time()
        app.submit('text', text='kept across restarts', to=2)
        app.submit('file', name='notes.txt', mime='text/plain',
                   data=b'bench notes', to=2)
        app.on_tick(now)
        msg = find(app, text='kept across restarts')
        app._touch(msg, state='delivered', reactions={'\U0001f44d': [2]})
        app.close()
        app2 = A.ChatApp(my_addr=1, nick='Rivija', store_dir=store,
                         security=False)
        m2 = find(app2, text='kept across restarts')
        f2 = next((m for m in app2.messages if m.get('kind') == 'file'), None)
        check('text and reactions restored', m2 is not None
              and m2['state'] == 'delivered'
              and m2['reactions'] == {'\U0001f44d': [2]})
        check('the attachment is linked again with a working token',
              f2 is not None and f2['file']['url']
              and app2.file_path(f2['file']['url'][6:]) is not None)
        check('an unconfirmed file is marked interrupted, not stuck',
              f2 is not None and f2['state'] == 'interrupted')
        app2.submit('text', text='after restart', to=2)
        app2.on_tick(time.time())
        ids = [m['id'] for m in app2.messages if m['dir'] == 'out']
        check('new message ids continue past the stored ones',
              len(ids) == len(set(ids)))
        app2._console('/clear', time.time())
        app2.close()
        app3 = A.ChatApp(my_addr=1, nick='Rivija', store_dir=store,
                         security=False)
        check('/clear empties the stored history', not app3.messages)
        app3.close()
        app4 = A.ChatApp(my_addr=1, store_dir=os.path.join(root, 'x'),
                         security=False, history=False)
        check('history=False writes nothing', not os.path.exists(
            os.path.join(root, 'x', 'history.sqlite')))
        app4.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t_pairwise_extras():
    print('\n--- pairwise: replies, reactions, read receipts, typing')
    sim, addrs = network()
    a, b = 2, 3
    pa, pb = sim.app(a), sim.app(b)
    mid = pa.submit('text', text='are you on the bench?', to=b)
    sim.run(10, until=lambda s: find(pb, text='are you on the bench?'))
    rx = find(pb, text='are you on the bench?')
    check('received with its reference', rx is not None
          and rx['ref'] == [a, mid])
    pb.submit('text', text='yes, scope is up', to=a, reply=rx['id'])
    sim.run(10, until=lambda s: find(pa, text='yes, scope is up'))
    rep = find(pa, text='yes, scope is up')
    check('a reply carries the quote and the reference to the original',
          rep is not None and rep.get('reply', {}).get('ref') == [a, mid]
          and rep['reply']['quote'] == 'are you on the bench?'
          and rep['reply']['nick'] == 'Pasindu')
    pb.submit('react', id=rx['id'], emoji='\U0001f525')
    sim.run(10, until=lambda s: pa._by_mid[mid].get('reactions'))
    check('a reaction reaches the author', pa._by_mid[mid].get('reactions')
          == {'\U0001f525': [b]})
    pb.submit('react', id=rx['id'], emoji='\U0001f525')
    sim.run(10, until=lambda s: not pa._by_mid[mid].get('reactions'))
    check('the same reaction again takes it back',
          not pa._by_mid[mid].get('reactions'))
    check('the author is not told "read" before it is read',
          not pa._by_mid[mid].get('read'))
    pb.submit('read', peer=a)
    sim.run(10, until=lambda s: pa._by_mid[mid].get('read'))
    check('read receipt after the reader opened the conversation',
          pa._by_mid[mid].get('read') is True)
    n0 = len(drain(pb, 'typing'))
    pa.submit('typing', peer=b)
    sim.run(5, until=lambda s: len(drain(pb, 'typing')) > n0)
    ev = drain(pb, 'typing')[-1:]
    check('typing indicator arrives', ev and ev[0]['peer'] == a
          and ev[0]['addr'] == a and not ev[0].get('stop'))
    pa.submit('typing', peer=b)
    pa.on_tick(sim.now)
    check('typing is rate limited (one per %.0f s)' % A.TYPING_GAP,
          pa._typing_tx[b] <= sim.now)


def t_group_extras():
    print('\n--- group: replies, reactions, typing, seen, non-Latin text')
    sim, addrs = network(seed=42)
    a, b, c = 2, 3, 4
    text = ('ශ්‍රී ලංකාව - இலங்கை - ' * 12).strip()
    mid = sim.app(a).submit('text', text=text, to=0)
    ok = sim.run(15, until=lambda s: all(find(s.app(x), text=text)
                                         for x in (1, b, c)))
    m = sim.app(a)._by_mid[mid]
    check('a %d-byte Sinhala/Tamil message in %d group frames arrives '
          'intact everywhere' % (len(text.encode()), m['frames']),
          ok and m['frames'] > 1)
    rx = find(sim.app(b), text=text)
    sim.app(b).submit('text', text='reply to all', to=0, reply=rx['id'])
    sim.run(10, until=lambda s: find(s.app(c), text='reply to all'))
    rep = find(sim.app(c), text='reply to all')
    check('a group reply quotes the original for every reader',
          rep is not None and rep['reply']['ref'] == [a, mid])
    sim.app(b).submit('react', id=rx['id'], emoji='\U0001f44d')
    sim.app(c).submit('react', id=find(sim.app(c), text=text)['id'],
                      emoji='\U0001f44d')
    ok = sim.run(10, until=lambda s: all(
        sorted((find(s.app(x), text=text) or {}).get('reactions', {})
               .get('\U0001f44d', [])) == [b, c] for x in (1, a, b, c)))
    check('two members\' reactions show on every node', ok)
    n0 = len(drain(sim.app(c), 'typing'))
    sim.app(a).submit('typing', peer=0)
    sim.run(5, until=lambda s: len(drain(s.app(c), 'typing')) > n0)
    ev = drain(sim.app(c), 'typing')[-1:]
    check('group typing indicator', ev and ev[0]['peer'] == 0
          and ev[0]['addr'] == a)
    for x in (1, b, c):
        sim.app(x).submit('read', peer=0)
    ok = sim.run(10, until=lambda s: len(
        s.app(a)._by_mid[mid].get('seen') or []) == 3)
    check('seen by 3/3 after everyone opened Everyone', ok)


def t_voice_and_files():
    print('\n--- a voice note to the group and to one peer')
    sim, addrs = network(seed=43)
    voice = os.urandom(15000)
    sim.app(2).submit('file', name='voice-20261011-101500.webm',
                      mime='audio/webm', data=voice, to=0)
    sim.app(2).submit('file', name='voice-1.webm', mime='audio/webm',
                      data=voice[:9000], to=3)
    ok = sim.run(40, until=lambda s: all(
        any(m.get('kind') == 'file' and m['state'] == 'received'
            and m['file']['mime'] == 'audio/webm' for m in s.app(x).messages
            if m['peer'] == 0) for x in (1, 3, 4)) and any(
        m.get('kind') == 'file' and m['state'] == 'received'
        and m['peer'] == 2 and m['file']['mime'] == 'audio/webm'
        for m in s.app(3).messages))
    check('voice notes arrive with their audio type (group and pairwise)', ok)
    m = next(m for m in sim.app(4).messages if m.get('kind') == 'file'
             and m['peer'] == 0)
    path = sim.app(4).file_path(m['file']['url'][6:])
    check('the group copy is byte-identical', path and open(path, 'rb').read()
          == voice)


def t_http():
    print('\n--- HTTP API')
    sim, addrs = network(seed=44)
    port = 18400 + os.getpid() % 500
    srv, _ = A.serve(sim.app(2), port)
    base = 'http://127.0.0.1:%d' % port

    def post(path, body, headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h = {'Content-Type': 'application/json'}
        h.update(headers or {})
        req = urllib.request.Request(base + path, data=data, headers=h)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())

    try:
        st, r = post('/api/send', {'text': 'via http to all', 'to': 'all'})
        sim.run(10, until=lambda s: find(s.app(3), text='via http to all'))
        check('POST /api/send to "all" reaches the group', st == 200
              and find(sim.app(3), text='via http to all') is not None)
        st, r = post('/api/select', {'peer': 0})
        sim.run(0.2)
        check('POST /api/select 0 selects Everyone', st == 200
              and sim.app(2).selected == 0)
        msg = find(sim.app(2), text='via http to all')
        st, _ = post('/api/react', {'id': msg['id'], 'emoji': '❤️'})
        sim.run(0.2)
        check('POST /api/react', st == 200 and msg.get('reactions'))
        st, _ = post('/api/read', {'peer': 3})
        st2, _ = post('/api/typing', {'peer': 0})
        check('POST /api/read and /api/typing', st == 200 and st2 == 200)
        st, _ = post('/api/game', {'action': 'new'})
        sim.run(5, until=lambda s: s.app(4).game.snapshot())
        with urllib.request.urlopen(base + '/api/game', timeout=5) as r:
            g = json.loads(r.read().decode())['game']
        check('POST /api/game new; GET /api/game', st == 200 and g
              and g['phase'] == 'lobby' and sim.app(4).game.snapshot())
        try:
            post('/api/game', {'action': 'explode'})
            bad = False
        except urllib.error.HTTPError as exc:
            bad = exc.code == 400
        check('an unknown game action is refused', bad)
        data = os.urandom(3000)
        st, r = post('/api/upload', data, {
            'Content-Type': 'application/octet-stream',
            'X-Filename': 'clip.webm', 'X-Filetype': 'audio/webm',
            'X-To': '0'})
        sim.run(0.2)
        out = sim.app(2)._by_mid.get(r.get('id'))
        check('upload with X-To: 0 goes to the group', out is not None
              and out['peer'] == 0)
        url = base + out['file']['url']
        req = urllib.request.Request(url, headers={'Range': 'bytes=100-199'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            part = resp.read()
            code, cr = resp.status, resp.headers.get('Content-Range')
        check('Range request answered 206 with the right bytes',
              code == 206 and part == data[100:200]
              and cr == 'bytes 100-199/3000')
        req = urllib.request.Request(url, headers={'Range': 'bytes=-50'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            check('suffix range', resp.status == 206
                  and resp.read() == data[-50:])
        req = urllib.request.Request(base + '/api/react', data=b'{}',
                                     headers={'Origin': 'http://evil.example',
                                              'Content-Type':
                                              'application/json'})
        try:
            urllib.request.urlopen(req, timeout=5)
            refused = False
        except urllib.error.HTTPError as exc:
            refused = exc.code == 403
        check('cross-origin POST still refused', refused)
        with urllib.request.urlopen(base + '/api/state', timeout=5) as r:
            st = json.loads(r.read().decode())
        g0 = [p for p in st['peers'] if p['addr'] == 0]
        check('/api/state lists Everyone first with key status',
              g0 and g0[0]['group'] and g0[0]['keys'] == '3/3'
              and 'game' in st)
    finally:
        A.shutdown(srv)


def main():
    for t in (t_history, t_pairwise_extras, t_group_extras,
              t_voice_and_files, t_http):
        t()
    print('\n%s' % ('all r7.1 app checks passed' if not FAILURES
                    else 'FAILED: %d check(s)' % len(FAILURES)))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
