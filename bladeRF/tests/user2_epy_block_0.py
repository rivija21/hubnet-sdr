import time
import threading
from gnuradio import gr
import pmt

class unique_seqnum_counter(gr.basic_block):
    """
    Count UNIQUE seq_num packets.
    If unique_count == threshold within timeout → status = 1
    If timeout occurs first → status = 0

    seq_num is extracted from bytes 5 and 6.
    """

    def __init__(self, timeout_ms=500):
        gr.basic_block.__init__(
            self,
            name="unique_seqnum_counter",
            in_sig=None,
            out_sig=None
        )

        self.timeout_ms = timeout_ms

        # Message ports
        self.message_port_register_in(pmt.intern("in"))
        self.message_port_register_in(pmt.intern("threshold_in"))
        self.message_port_register_out(pmt.intern("status_out"))

        # Handlers
        self.set_msg_handler(pmt.intern("in"), self.handle_packet)
        self.set_msg_handler(pmt.intern("threshold_in"), self.handle_threshold)

        # State
        self.unique_seqs = set()
        self.threshold = None
        self.timer = None
        self.lock = threading.Lock()


    # -------------------------------
    # Receive threshold and start new session
    # -------------------------------
    def handle_threshold(self, msg):
        if pmt.is_integer(msg):
            with self.lock:
                self.threshold = pmt.to_long(msg)
                self.unique_seqs.clear()

                # Reset timer
                if self.timer:
                    self.timer.cancel()
                self.timer = None


    # -------------------------------
    # Incoming packets
    # -------------------------------
    def handle_packet(self, msg_pdu):
        if not pmt.is_pair(msg_pdu):
            return

        meta = pmt.car(msg_pdu)
        data = pmt.cdr(msg_pdu)

        if not pmt.is_u8vector(data):
            return

        payload = bytes(pmt.u8vector_elements(data))

        if len(payload) < 7:
            return

        # Extract sequence number (bytes 5,6)
        seq_num = (payload[5] << 8) | payload[6]

        with self.lock:

            # First time new unique seq_num appears
            if seq_num not in self.unique_seqs:
                self.unique_seqs.add(seq_num)

                # Start timeout timer on first unique seq
                if len(self.unique_seqs) == 1:
                    if self.timer:
                        self.timer.cancel()
                    self.timer = threading.Timer(self.timeout_ms / 1000.0, self.timeout_expired)
                    self.timer.start()

            # Check threshold
            if self.threshold is not None and len(self.unique_seqs) == self.threshold:
                # Success
                self.message_port_pub(pmt.intern("status_out"), pmt.from_long(1))

                # Reset for next cycle
                if self.timer:
                    self.timer.cancel()
                self.timer = None
                self.unique_seqs.clear()


    # -------------------------------
    # On timeout: send failure
    # -------------------------------
    def timeout_expired(self):
        with self.lock:
            self.message_port_pub(pmt.intern("status_out"), pmt.from_long(0))
            self.unique_seqs.clear()
            self.timer = None
