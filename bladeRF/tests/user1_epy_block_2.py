import time
import numpy as np
from gnuradio import gr
import pmt

class ack_generator(gr.basic_block):
    """
    ACK Generator Block
    - Input: PDU with [RxAddr(2B), TxAddr(2B), SeqNum(2B)]
    - Output: ACK PDU with [DstAddr(2B), SrcAddr(2B), SeqNum(2B), ACK flag(1B)]
    - Behavior: Repeats ACK until next Data PDU arrives
    """

    def __init__(self, repeat_interval_ms=10):
        gr.basic_block.__init__(self,
            name="ack_generator",
            in_sig=None,
            out_sig=None)

        # Register ports
        self.message_port_register_in(pmt.intern("data_in"))
        self.message_port_register_out(pmt.intern("ack_out"))

        # State
        self.repeat_interval = repeat_interval_ms / 1000.0
        self.last_ack = None
        self.last_time = time.time()

        # Handler
        self.set_msg_handler(pmt.intern("data_in"), self.handle_data)

    def handle_data(self, msg):
        """Handle incoming Data PDU and build ACK"""
        blob = bytes(pmt.u8vector_elements(pmt.cdr(msg)))

        # Extract fields
        rx_addr = np.frombuffer(blob[0:2], dtype=np.uint8)
        tx_addr = np.frombuffer(blob[2:4], dtype=np.uint8)
        seq_num = np.frombuffer(blob[4:6], dtype=np.uint8)
        ack_flag = np.array([1], dtype=np.uint8)

        # Build ACK packet: dst_addr + src_addr + seq_num + ack_flag
        ack = np.concatenate([rx_addr, tx_addr, seq_num, ack_flag])

        # Store ACK and reset timer
        self.last_ack = ack
        self.last_time = time.time()

        # Immediately publish first ACK
        self.publish_ack()

    def publish_ack(self):
        """Publish current ACK packet"""
        if self.last_ack is not None:
            pdu = pmt.cons(pmt.PMT_NIL,
                           pmt.init_u8vector(len(self.last_ack),
                                             self.last_ack.tolist()))
            self.message_port_pub(pmt.intern("ack_out"), pdu)

    def work(self, input_items, output_items):
        """Called repeatedly by GNU Radio scheduler"""
        if self.last_ack is not None:
            now = time.time()
            if (now - self.last_time) >= self.repeat_interval:
                self.publish_ack()
                self.last_time = now
        return 0

