import pmt
from gnuradio import gr

class dest_addr_filter(gr.basic_block):
    """
    Destination Address Filter Block
    --------------------------------
    - Input: PDU (bytes)
    - Output: PDU (bytes)
    - Checks first 2 bytes of packet (destination address).
    - If equal to configured receiver address, forwards packet.
    """

    def __init__(self, receiver_addr=0x0001):
        gr.basic_block.__init__(self,
            name="dest_addr_filter",
            in_sig=None,
            out_sig=None)

        # Runtime-configurable receiver address (16-bit int)
        self.receiver_addr = receiver_addr

        # Register PDU input/output ports
        self.message_port_register_in(pmt.intern("in"))
        self.message_port_register_out(pmt.intern("out"))

        # Bind handler
        self.set_msg_handler(pmt.intern("in"), self.handle_pdu)

    def handle_pdu(self, msg):
        """
        Handle incoming PDU:
        - Extract bytes
        - Compare first 2 bytes with receiver_addr
        - Forward if equal
        """
        if pmt.is_pair(msg):
            meta = pmt.car(msg)
            data = pmt.cdr(msg)

            # Convert list of ints → bytes
            packet_bytes = bytes(pmt.u8vector_elements(data))

            if len(packet_bytes) >= 2:
                # Extract first 2 bytes as destination address
                dest_addr = (packet_bytes[0] << 8) | packet_bytes[1]

                if dest_addr == self.receiver_addr:
                    # Forward packet
                    self.message_port_pub(pmt.intern("out"), msg)
                else:
                    # Drop silently (could log/debug here)
                    pass

    def set_receiver_addr(self, new_addr):
        """
        Runtime setter for receiver address
        """
        self.receiver_addr = new_addr

