"""GNU Radio block for an r7 node: MAC, encryption, ARQ, chat UI and modem.

r7.2: the modem sends DBPSK or pi/4-DQPSK per frame (bpsk_phy) and the MAC
adapts each link (bpsk_adapt). BPSK_MODULATION=bpsk|qpsk in the environment
forces one, BPSK_QPSK_DB=enter,exit moves the thresholds; the flowgraph is
unchanged.

These files must sit in the same directory as the flowgraph:

    bpsk_node.py      wires the layers below into one object
    bpsk_phy.py       numpy DBPSK / pi/4-DQPSK burst modem (TX, RX detector)
    bpsk_adapt.py     r7.2 per-link modulation choice
    bpsk_mac.py       hub / member MAC: MAP, grants, ranging, relay, election
    bpsk_link.py      multi-peer Selective Repeat ARQ, file transfer
    bpsk_secure.py    Noise KK sessions per peer, sealing
    bpsk_crypto.py    ChaCha20-Poly1305 / X25519 (pure Python or 'cryptography')
    bpsk_app.py       chat model, peers, receipts, HTTP + SSE server
    chat_ui.html      the browser front end

Input: the RX stream after the RRC matched filter. Output: the TX stream for
the Pluto sink. It is a sync block, so RX sample i and TX sample i are handled
in the same call - the shared index the MAC schedules bursts on (SPEC_r7
section 4.1). Everything else happens inside work(): there is no message
strobe, because samples arrive continuously.

`retune` is a callable (tx_hz, rx_hz) that the MAC uses to swap the Pluto's
frequencies when this node becomes hub or member; the flowgraph passes a
lambda that calls set_frequency on the Pluto sink and source.

The chat UI is served on 127.0.0.1:<http_port>. It starts on the first call to
work(), not in __init__, because GRC instantiates this block every time it
validates the flowgraph and must not be left holding a socket.
"""

import os
import sys
import threading
import time
import traceback

import numpy as np
import pmt
from gnuradio import gr


def _load(name):
    """Load a sibling module by absolute path (see the r5 shim for why)."""
    import importlib.util

    if name in sys.modules:
        return sys.modules[name]
    roots = []
    try:
        roots.append(os.path.dirname(os.path.abspath(__file__)))
    except NameError:
        pass
    roots.append(os.getcwd())
    roots.extend([entry for entry in sys.path if entry])
    for root in roots:
        path = os.path.join(root, name + '.py')
        if not os.path.isfile(path):
            continue
        if root not in sys.path:
            sys.path.insert(0, root)
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        return module
    return None


_load_error = ''
try:
    _mods = {}
    for _name in ('bpsk_crypto', 'bpsk_link', 'bpsk_secure', 'bpsk_phy',
                  'bpsk_adapt', 'bpsk_mac', 'bpsk_app', 'bpsk_node'):
        _mods[_name] = _load(_name)
        if _mods[_name] is None:
            raise ImportError('%s.py not found next to the flowgraph' % _name)
    bpsk_app = _mods['bpsk_app']
    bpsk_mac = _mods['bpsk_mac']
    bpsk_node = _mods['bpsk_node']
except Exception as _err:                # noqa: BLE001 - reported, never raised
    bpsk_app = bpsk_mac = bpsk_node = None
    _load_error = repr(_err)


def _to_text(msg):
    try:
        if pmt.is_symbol(msg):
            return pmt.symbol_to_string(msg)
        if pmt.is_pair(msg):
            val = pmt.cdr(msg)
            if pmt.is_u8vector(val):
                return bytes(bytearray(pmt.u8vector_elements(val))).decode(
                    'utf-8', 'replace')
            if pmt.is_symbol(val):
                return pmt.symbol_to_string(val)
    except Exception:
        pass
    return None


class blk(gr.sync_block):
    """BPSK MAC Node: r7 hub/member MAC, chat application and the modem."""

    def __init__(self, my_addr=1, role='auto', nickname='', http_port=8088,
                 open_ui=True, f_down=905.2e6, f_up=910.2e6, security=True,
                 keys_dir='keys', rx_dir='.', rx_buffer=32768, tx_buffer=8192,
                 cycle_ms=200, lead=2, preamble=8, arq_window=128,
                 frag_size=256, samp_rate=1e6, retune=None):
        gr.sync_block.__init__(self, name='BPSK MAC Node',
                               in_sig=[np.complex64], out_sig=[np.complex64])
        self.http_port = int(http_port)
        self.open_ui = bool(open_ui)
        self.node = None
        self.app = None
        self.index = 0
        if bpsk_node is None:
            print('[node] ERROR: could not load the protocol modules: %s'
                  % _load_error, flush=True)
        else:
            root = os.path.abspath(rx_dir or '.')
            fs = float(samp_rate)
            cfg = bpsk_mac.MacConfig(
                fs=fs, role=str(role or 'auto').strip().lower(),
                cycle=int(float(cycle_ms) * fs / 1000.0), lead=int(lead),
                preamble=int(preamble), f_down=float(f_down),
                f_up=float(f_up),
                lambda_guess=2 * (int(rx_buffer) + int(tx_buffer) + 16384))
            self.node = bpsk_node.make_node(
                int(my_addr), nick=(nickname or 'Node %d' % int(my_addr)),
                store_dir=os.path.join(root, 'chat_files'),
                keys_dir=os.path.join(root, keys_dir or 'keys'),
                security=bool(security), mac_cfg=cfg, retune=retune,
                modem=True, fs=fs, window=int(arq_window),
                frag_size=int(frag_size),
                state_path=os.path.join(root, 'mac_state_%d.json'
                                        % int(my_addr)))
            self.app = self.node.app

        self.message_port_register_in(pmt.intern('chat_in'))
        self.message_port_register_out(pmt.intern('log'))
        self.set_msg_handler(pmt.intern('chat_in'), self._on_chat)
        self._lock = threading.RLock()
        self._server = None
        self._opened = False
        self._halt = threading.Event()
        self._faults = 0
        self._meas_t = 0.0
        self._port_log = pmt.intern('log')
        if self.node is not None:
            self._say(self.app.banner())
            self._say('MAC: role %s, f_down %.3f MHz, f_up %.3f MHz, cycle %d '
                      'ms, lead %d, uplink preamble %d B, modulation %s'
                      % (cfg.role, cfg.f_down / 1e6, cfg.f_up / 1e6,
                         int(cycle_ms), int(lead), int(preamble),
                         cfg.modulation if cfg.modulation != 'auto' else
                         'adaptive (pi/4-DQPSK from %.1f dB, DBPSK below '
                         '%.1f dB)' % (cfg.qpsk_enter_db, cfg.qpsk_exit_db)))

    # ------------------------------------------------------------ plumbing
    def _say(self, text):
        for line in str(text).splitlines():
            print('[node] %s' % line, flush=True)
        if self._halt.is_set():
            return
        try:
            self.message_port_pub(self._port_log,
                                  pmt.string_to_symbol(str(text)))
        except Exception:
            pass

    def _dispatch(self, actions):
        for action in actions:
            if action[0] == 'log':
                self._say(action[1])

    def _fault(self, where):
        self._faults += 1
        n = self._faults
        if n <= 5 or n % 1000 == 0:
            print('[node] INTERNAL ERROR #%d in %s - that input was discarded, '
                  'the node keeps running:' % (n, where), flush=True)
            traceback.print_exc()
            sys.stdout.flush()
            sys.stderr.flush()

    def _ensure_running(self):
        if self.node is None or self._halt.is_set() or self._server is not None:
            return
        try:
            self._server, _ = bpsk_app.serve(self.app, self.http_port)
            url = 'http://127.0.0.1:%d/' % self.http_port
            self._say('chat UI ready at %s  (files in %s)'
                      % (url, self.app.store_dir))
            if self.open_ui and not self._opened:
                self._opened = True
                threading.Thread(target=self._open_browser, args=(url,),
                                 daemon=True).start()
        except OSError as exc:
            self._server = False
            self._say('could not start the chat UI on port %d: %s'
                      % (self.http_port, exc))

    @staticmethod
    def _open_browser(url):
        import webbrowser
        time.sleep(0.7)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def stop(self):
        """Release the UI port. Idempotent."""
        self._halt.set()
        server, self._server = self._server, None
        if server:
            bpsk_app.shutdown(server)
        if self.app is not None:
            self.app.close()
        return True

    # ------------------------------------------------------------- ports
    def _on_chat(self, msg):
        if self.node is None or self._halt.is_set():
            return
        text = _to_text(msg)
        if text is None:
            return
        try:
            with self._lock:
                self._dispatch(self.app.on_console(text, time.time()))
        except Exception:
            self._fault('chat_in')

    # -------------------------------------------------------------- work
    def work(self, input_items, output_items):
        rx = input_items[0]
        out = output_items[0]
        n = len(rx)
        if self.node is None or self._halt.is_set():
            out[:] = 0
            return n
        i0 = self.index
        self.index += n
        try:
            with self._lock:
                self._ensure_running()
                now = time.time()
                tx = self.node.process(rx, i0, now)
                out[:] = tx
                self._dispatch(self.node.actions())
                self._metrics(now)
        except Exception:
            out[:] = 0
            self._fault('work')
        return n

    def _metrics(self, now):
        if now - self._meas_t < 0.25:
            return
        self._meas_t = now
        last = self.node.last_rx
        fresh = last is not None and now - last.get('t', 0) < 2.0
        if fresh:
            self.app.set_radio_metrics(snr_db=last['snr_db'],
                                       level_db=last['level_db'],
                                       evm=None, locked=True)
        else:
            self.app.set_radio_metrics(snr_db=None, level_db=None, evm=None,
                                       locked=False)
