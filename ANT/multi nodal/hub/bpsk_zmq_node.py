#!/usr/bin/env python3
"""One r7 node in GNU Radio with no radio: the node block between ZMQ sockets.

    ZMQ SUB (RX from bpsk_zmq_air.py) -> RRC matched filter (fft_filter_ccc,
    the flowgraph's taps) -> BPSK MAC Node (bpsk_mac_pluto_node.blk, the very
    block GRC embeds) -> ZMQ PUB (TX to the air)

Headless - no Qt sinks - so several nodes fit on one machine. Retuning goes
to the air process on its control socket, so elections are real.

    python3 bpsk_zmq_air.py --nodes 3 &
    python3 bpsk_zmq_node.py --index 0 --my-addr 1 --http-port 8090 &
    python3 bpsk_zmq_node.py --index 1 --my-addr 2 --http-port 8091 &
    python3 bpsk_zmq_node.py --index 2 --my-addr 3 --http-port 8092 &

Run each node in its own directory (its keys/, chat_files/ and MAC state live
there), exactly as on the bench.
"""

import argparse
import json
import os
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--index', type=int, required=True,
                    help='position in the air process (0-based)')
    ap.add_argument('--base', type=int, default=5600)
    ap.add_argument('--my-addr', type=int, required=True)
    ap.add_argument('--role', default='auto')
    ap.add_argument('--nickname', default='')
    ap.add_argument('--http-port', type=int, default=8090)
    ap.add_argument('--security', type=int, default=1)
    ap.add_argument('--keys-dir', default='keys')
    ap.add_argument('--cycle-ms', type=int, default=200)
    ap.add_argument('--lead', type=int, default=2)
    ap.add_argument('--modulation', default=None,
                    choices=('auto', 'bpsk', 'qpsk'),
                    help='r7.2: force DBPSK or pi/4-DQPSK (as BPSK_MODULATION)')
    ap.add_argument('--seconds', type=float, default=0,
                    help='stop after this long (0 = until killed)')
    args = ap.parse_args()
    if args.modulation:
        os.environ['BPSK_MODULATION'] = args.modulation

    import zmq
    from gnuradio import filter as grfilter
    from gnuradio import gr, zeromq
    from gnuradio.filter import firdes
    import bpsk_mac_pluto_node

    fs, sps = 1e6, 4
    ctx = zmq.Context()
    ctl = ctx.socket(zmq.PUSH)
    ctl.connect('tcp://127.0.0.1:%d' % (args.base - 1))

    def retune(tx_hz, rx_hz):
        ctl.send(json.dumps({'id': args.index, 'tx': tx_hz,
                             'rx': rx_hz}).encode())

    tb = gr.top_block('r7 zmq node %d' % args.my_addr)
    src = zeromq.sub_source(gr.sizeof_gr_complex, 1,
                            'tcp://127.0.0.1:%d' % (args.base + 2 * args.index + 1),
                            100, False, -1, '', False)
    rrc = grfilter.fft_filter_ccc(1, firdes.root_raised_cosine(
        1, fs, fs / sps, 0.35, 11 * sps), 1)
    node = bpsk_mac_pluto_node.blk(
        my_addr=args.my_addr, role=args.role,
        nickname=args.nickname or 'Node %d' % args.my_addr,
        http_port=args.http_port, open_ui=False, security=args.security,
        keys_dir=args.keys_dir, rx_dir='.', cycle_ms=args.cycle_ms,
        lead=args.lead, samp_rate=fs, retune=retune)
    snk = zeromq.pub_sink(gr.sizeof_gr_complex, 1,
                          'tcp://127.0.0.1:%d' % (args.base + 2 * args.index),
                          100, False, -1, '', False, True)
    tb.connect(src, rrc, node, snk)

    stop = []

    def handler(*_):
        stop.append(1)
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)
    tb.start()
    t0 = time.time()
    try:
        while not stop and (not args.seconds or time.time() - t0 < args.seconds):
            time.sleep(0.2)
    finally:
        tb.stop()
        tb.wait()
        node.stop()
        print('[zmq-node %d] stopped cleanly' % args.my_addr, flush=True)


if __name__ == '__main__':
    main()
