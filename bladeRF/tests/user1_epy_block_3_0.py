import time
import threading
from gnuradio import gr
import pmt

class packet_retransmission_arq(gr.basic_block):

    def __init__(self,
                 src_addr=0x0102,
                 max_payload=46,
                 preamble_retrans_limit=5,
                 msg_retrans_limit=5,
                 postfiller_retrans_limit=5,
                 retrans_interval_ms=500):

        gr.basic_block.__init__(
            self,
            name='ARQ Packet Retransmission (Continuous Timer)',
            in_sig=None,
            out_sig=None
        )

        # ---------------- Parameters ----------------
        self.src_addr = int(src_addr) & 0xFFFF
        self.dest_addr = 0x0304
        self.max_payload = max(1, int(max_payload))

        self.preamble_retrans_limit = max(1, int(preamble_retrans_limit))
        self.msg_retrans_limit = max(1, int(msg_retrans_limit))
        self.postfiller_retrans_limit = max(1, int(postfiller_retrans_limit))
        self.retrans_interval_ms = max(10, int(retrans_interval_ms))

        # ---------------- ARQ State ----------------
        self.packet_queue = []
        self.message_queue = []       # store all incoming messages
        self.current_message = None
        self.current_packet_idx = 0
        self.current_seq_num = None
        self.current_packet_retrans_limit = 0
        self.retrans_count = 0
        self.waiting_for_ack = False
        self.transmission_active = False
        self.total_packets = 0

        # ---------------- Patterns ----------------
        self.preamble_pattern = bytes([85] * 44)
        self.postfiller = bytes([37] + [85] * 47 + [35, 69, 79, 70])

        # ---------------- Ports ----------------
        self.message_port_register_in(pmt.intern("msg_in"))
        self.message_port_register_in(pmt.intern("ack_in"))
        self.message_port_register_in(pmt.intern("dest_addr_in"))
        self.message_port_register_in(pmt.intern("reset_in"))

        self.message_port_register_out(pmt.intern("packet_out"))
        self.message_port_register_out(pmt.intern("packet_count_out"))
        self.message_port_register_out(pmt.intern("status_out"))

        # ---------------- Handlers ----------------
        self.set_msg_handler(pmt.intern("msg_in"), self.handle_message)
        self.set_msg_handler(pmt.intern("ack_in"), self.handle_ack)
        self.set_msg_handler(pmt.intern("dest_addr_in"), self.handle_dest_addr)
        self.set_msg_handler(pmt.intern("reset_in"), self.handle_reset)

        self._start_retransmit_thread()

    # ===========================================================
    # PMT
    # ===========================================================
    def _pmt_to_bytes(self, pmt_msg):
        try:
            vec = pmt.cdr(pmt_msg) if pmt.is_pair(pmt_msg) else pmt_msg
            if pmt.is_u8vector(vec):
                return bytes(pmt.u8vector_elements(vec))
            elif pmt.is_string(vec):
                return pmt.to_python(vec).encode('utf-8')
            return b''
        except:
            return b''

    def _pmt_to_int(self, msg):
        try:
            if pmt.is_integer(msg):
                return pmt.to_long(msg)
            b = self._pmt_to_bytes(msg)
            if len(b) == 1:
                return b[0]
            if len(b) >= 2:
                return (b[0] << 8) | b[1]
            return None
        except:
            return None

    # ===========================================================
    # MESSAGE HANDLERS
    # ===========================================================
    def handle_dest_addr(self, msg):
        i = self._pmt_to_int(msg)
        if i is not None:
            self.dest_addr = int(i) & 0xFFFF

    # STORE ALL MESSAGES (never discard)
    def handle_message(self, msg):
        payload_bytes = self._pmt_to_bytes(msg) or b''
        self.message_queue.append(payload_bytes)

        # Auto-start transmission if idle
        if not self.transmission_active:
            self._load_next_message()

    # RESET = clear ARQ state AND start next stored message
    def handle_reset(self, msg):

        # FULL ARQ RESET (but DO NOT clear message_queue)
        self.packet_queue = []
        self.current_message = None
        self.current_packet_idx = 0
        self.current_seq_num = None
        self.waiting_for_ack = False
        self.transmission_active = False
        self.retrans_count = 0

        # Send next stored message
        self._load_next_message()

    # ACK HANDLING
    def handle_ack(self, msg):
        if not self.transmission_active:
            return

        ack_bytes = self._pmt_to_bytes(msg)
        if len(ack_bytes) < 6:
            return

        ack_seq = (ack_bytes[4] << 8) | ack_bytes[5]

        if ack_seq == self.current_seq_num:

            self.waiting_for_ack = False
            self.retrans_count = 0
            self.current_packet_idx += 1

            if self.current_packet_idx >= len(self.packet_queue):
                self.transmission_active = False
                self.message_port_pub(pmt.intern("status_out"), pmt.from_long(1))

                # Auto-load next stored message
                self._load_next_message()
            else:
                self._send_packet()

    # ===========================================================
    # PACKET LOGIC
    # ===========================================================
    def _load_next_message(self):
        if len(self.message_queue) == 0:
            return

        self.current_message = self.message_queue.pop(0)
        self._prepare_packet_queue(self.current_message)

        self.current_packet_idx = 0
        self.retrans_count = 0
        self.transmission_active = True

        self.message_port_pub(
            pmt.intern("packet_count_out"),
            pmt.from_long(self.total_packets)
        )

        self._send_packet()

    def _prepare_packet_queue(self, payload_bytes):
        self.packet_queue = []
        seq = 0

        # PREAMBLE
        self.packet_queue.append({
            'seq': seq,
            'payload': self.preamble_pattern,
            'type': 'PREAMBLE',
            'retrans_limit': self.preamble_retrans_limit
        })
        seq += 1

        # MESSAGE CHUNKS
        offset = 0
        msg_idx = 0
        while offset < len(payload_bytes):
            chunk = payload_bytes[offset:offset+self.max_payload]
            self.packet_queue.append({
                'seq': seq,
                'payload': bytes(chunk),
                'type': f'MESSAGE_{msg_idx}',
                'retrans_limit': self.msg_retrans_limit
            })
            seq += 1
            offset += self.max_payload
            msg_idx += 1

        # POSTFILLER
        self.packet_queue.append({
            'seq': seq,
            'payload': self.postfiller,
            'type': 'POSTFILLER',
            'retrans_limit': self.postfiller_retrans_limit
        })

        self.total_packets = len(self.packet_queue)

    def _build_packet_bytes(self, pkt):
        seq = int(pkt['seq']) & 0xFFFF
        payload = pkt['payload'] or b''

        b = bytearray()
        b.append((self.dest_addr >> 8) & 0xFF)
        b.append(self.dest_addr & 0xFF)
        b.append((self.src_addr >> 8) & 0xFF)
        b.append(self.src_addr & 0xFF)
        b.append((seq >> 8) & 0xFF)
        b.append(seq & 0xFF)
        b.extend(payload)
        return bytes(b)

    def _send_packet(self):
        if not self.transmission_active:
            return
        if self.current_packet_idx >= len(self.packet_queue):
            return

        pkt = self.packet_queue[self.current_packet_idx]
        pkt_bytes = self._build_packet_bytes(pkt)

        self.current_seq_num = pkt['seq']
        self.current_packet_retrans_limit = pkt['retrans_limit']

        pdu = pmt.cons(
            pmt.PMT_NIL,
            pmt.init_u8vector(len(pkt_bytes), list(pkt_bytes))
        )

        self.message_port_pub(pmt.intern("packet_out"), pdu)
        self.waiting_for_ack = True

    # ===========================================================
    # RETRANSMISSION LOOP
    # ===========================================================
    def _start_retransmit_thread(self):
        def loop():
            while True:
                time.sleep(self.retrans_interval_ms / 1000.0)

                if not self.transmission_active:
                    continue
                if not self.waiting_for_ack:
                    continue

                self.retrans_count += 1

                if self.retrans_count > self.current_packet_retrans_limit:
                    # Skip to next packet
                    self.waiting_for_ack = False
                    self.retrans_count = 0
                    self.current_packet_idx += 1

                    if self.current_packet_idx >= len(self.packet_queue):
                        self.transmission_active = False
                        self.message_port_pub(
                            pmt.intern("status_out"),
                            pmt.from_long(1)
                        )
                        self._load_next_message()
                    else:
                        self._send_packet()

                else:
                    self._send_packet()

        threading.Thread(target=loop, daemon=True).start()
