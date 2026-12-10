"""Chat history on disk (r7.1): one SQLite file per node.

    chat_files/history.sqlite     table msgs(key, conv, ts, body)

Every message the UI shows (both directions, pairwise and group) is stored as
its JSON model, keyed by direction and id, so a restart brings the
conversations back. Writes go through a queue to one writer thread: the
radio thread never waits for the disk.

The file holds PLAINTEXT - the end-to-end encryption protects the air, not
this disk. Run with --no-history (or history=False) to keep nothing, and
/clear deletes it.
"""

import json
import os
import queue
import sqlite3
import threading

SCHEMA = ('CREATE TABLE IF NOT EXISTS msgs (key TEXT PRIMARY KEY, '
          'conv INTEGER, ts REAL, body TEXT)')


class History(object):
    def __init__(self, path):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        con = sqlite3.connect(self.path)
        con.execute(SCHEMA)
        con.commit()
        con.close()
        self.q = queue.Queue()
        self.error = None
        self._thread = threading.Thread(target=self._writer, daemon=True,
                                        name='bpsk-history')
        self._thread.start()

    def load(self, limit=3000):
        """The newest `limit` messages, oldest first."""
        try:
            con = sqlite3.connect(self.path)
            rows = con.execute('SELECT body FROM msgs ORDER BY ts DESC, '
                               'rowid DESC LIMIT ?', (int(limit),)).fetchall()
            con.close()
        except sqlite3.Error as exc:
            self.error = str(exc)
            return []
        out = []
        for (body,) in reversed(rows):
            try:
                m = json.loads(body)
            except ValueError:
                continue
            if isinstance(m, dict):
                out.append(m)
        return out

    @staticmethod
    def key(msg):
        return '%s:%s' % (msg.get('dir'), msg.get('id'))

    def put(self, msg):
        if msg.get('kind') == 'system' and msg.get('ephemeral'):
            return
        try:
            body = json.dumps(msg, default=str)
        except (TypeError, ValueError):
            return
        conv = msg.get('peer')
        try:
            conv = int(conv) if conv is not None else -1
        except (TypeError, ValueError):
            conv = -1
        self.q.put(('put', self.key(msg), conv, float(msg.get('ts') or 0),
                    body))

    def clear(self):
        self.q.put(('clear',))

    def flush(self, timeout=5.0):
        done = threading.Event()
        self.q.put(('flush', done))
        return done.wait(timeout)

    def close(self):
        self.q.put(None)

    def _writer(self):
        try:
            con = sqlite3.connect(self.path)
        except sqlite3.Error as exc:
            self.error = str(exc)
            return
        while True:
            item = self.q.get()
            batch = [item]
            while True:
                try:
                    batch.append(self.q.get(timeout=0.2))
                except queue.Empty:
                    break
                if len(batch) >= 500:
                    break
            stop = False
            events = []
            try:
                for it in batch:
                    if it is None:
                        stop = True
                    elif it[0] == 'put':
                        con.execute('INSERT OR REPLACE INTO msgs (key, conv, '
                                    'ts, body) VALUES (?, ?, ?, ?)', it[1:])
                    elif it[0] == 'clear':
                        con.execute('DELETE FROM msgs')
                    elif it[0] == 'flush':
                        events.append(it[1])
                con.commit()
            except sqlite3.Error as exc:
                self.error = str(exc)
            for ev in events:
                ev.set()
            if stop:
                con.close()
                return
