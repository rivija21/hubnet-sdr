#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GNU Radio Python Block: Output First 6 Bytes of Each Input PDU
"""

import pmt
from gnuradio import gr

class first6bytes_extractor(gr.basic_block):
    """
    Inputs: PDU (u8vector)
    Outputs: PDU (u8vector with first 6 bytes)
    """
    def __init__(self):
        gr.basic_block.__init__(
            self,
            name="First 6 Bytes Extractor",
            in_sig=None,
            out_sig=None
        )

        # Message ports
        self.message_port_register_in(pmt.intern("in"))
        self.set_msg_handler(pmt.intern("in"), self.handle_msg)
        self.message_port_register_out(pmt.intern("out"))

    def handle_msg(self, msg_pmt):
        """
        Handle incoming PDU message
        """
        # Expecting a pair (meta, vector)
        if not pmt.is_pair(msg_pmt):
            return

        meta = pmt.car(msg_pmt)
        vec = pmt.cdr(msg_pmt)

        # Convert to byte array
        if not pmt.is_u8vector(vec):
            return
        data = bytearray(pmt.u8vector_elements(vec))

        # Take first 6 bytes (or all if smaller)
        first6 = data[:6]

        # Send out as PDU (keep meta unchanged)
        out_vec = pmt.init_u8vector(len(first6), first6)
        self.message_port_pub(pmt.intern("out"), pmt.cons(meta, out_vec))
