"""Run several complete r7.1 nodes with no radio, each with its own browser UI.

The frame-level simulator (bpsk_mac_sim) runs in real time: the same app,
encryption, link and MAC code the flowgraph runs, with per-node clocks and
latencies, the hub election, ranging, grants and the relay. Only the modem is
replaced by delivering frames as bytes.

    python3 bpsk_offline_demo.py                  # 4 nodes, ports 8088-8091
    python3 bpsk_offline_demo.py --nodes 6 --loss 0.05
    python3 bpsk_offline_demo.py --insecure       # no encryption

Then open http://127.0.0.1:8088/ , :8089/ ... side by side. To watch a
failover, add --kill 1: node 1 (normally the hub) goes silent after 20 s and
the others elect a new hub.
"""

import argparse
import math
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bpsk_app as app                                          # noqa: E402
import bpsk_mac_sim as S                                        # noqa: E402

NAMES = ['Rivija', 'Pasindu', 'Sandaru', 'Bench D', 'Node E', 'Node F',
         'Node G', 'Node H']


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--nodes', type=int, default=4)
    ap.add_argument('--loss', type=float, default=0.02,
                    help='fraction of frames the channel destroys')
    ap.add_argument('--port', type=int, default=8088,
                    help='port of node 1; node k uses port + k - 1')
    ap.add_argument('--store', default='demo_files')
    ap.add_argument('--insecure', action='store_true')
    ap.add_argument('--kill', type=int, default=None,
                    help='silence this node after --kill-after seconds')
    ap.add_argument('--kill-after', type=float, default=20.0)
    ap.add_argument('--history', action='store_true',
                    help='keep each node\'s chat history in its store folder')
    args = ap.parse_args()

    os.makedirs(args.store, exist_ok=True)
    sim = S.FrameSim(root=os.path.abspath(args.store),
                     security=not args.insecure, loss=args.loss, seed=None,
                     history=args.history)
    addrs = list(range(1, args.nodes + 1))
    sim.provision(addrs)
    for a in addrs:
        sim.add(a, nick=NAMES[(a - 1) % len(NAMES)])
    servers = []
    for a in addrs:
        srv, _ = app.serve(sim.app(a), args.port + a - 1)
        servers.append(srv)

    stop = threading.Event()

    def radio():
        t0 = time.time()
        g0 = sim.g
        killed = False
        while not stop.is_set():
            target = g0 + (time.time() - t0) * S.FS
            if sim.g < target:
                sim.run(min(0.05, (target - sim.g) / S.FS))
            else:
                time.sleep(0.004)
            if (args.kill is not None and not killed
                    and time.time() - t0 > args.kill_after):
                killed = True
                sim.kill(args.kill)
                print('node %d silenced' % args.kill, flush=True)
    threading.Thread(target=radio, daemon=True).start()

    def telemetry():
        k = 0
        while not stop.is_set():
            k += 1
            for a in addrs:
                snr = 22.0 + 3.0 * math.sin(k / 9.0 + a) + random.uniform(-0.8, 0.8)
                sim.app(a).set_radio_metrics(
                    snr_db=round(snr, 2),
                    level_db=round(-30 + 2 * math.sin(k / 6.0 + a), 1),
                    evm=None, locked=True)
            time.sleep(0.5)
    threading.Thread(target=telemetry, daemon=True).start()

    for a in addrs:
        print('node %d (%s)  http://127.0.0.1:%d/'
              % (a, NAMES[(a - 1) % len(NAMES)], args.port + a - 1))
    print('channel: %.0f%% frame loss, encryption %s. Ctrl-C to stop.'
          % (args.loss * 100, 'off' if args.insecure else 'on'))
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for srv in servers:
            app.shutdown(srv)
        for a in addrs:
            sim.app(a).close()


if __name__ == '__main__':
    main()
