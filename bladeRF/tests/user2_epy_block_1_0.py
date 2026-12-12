#!/usr/bin/env python
# -*- coding: utf-8 -*-

import numpy as np
from gnuradio import gr
import pmt

class pdu_header_stripper(gr.basic_block):
    """
    Strips header bytes from PDU packets.
    Removes bytes at positions 0, 1, 4, 5 (0-indexed)
    Keeps bytes at positions 2, 3, and all bytes from position 6 onwards
    """
    def __init__(self):
        gr.basic_block.__init__(self,
            name="pdu_header_stripper",
            in_sig=None,
            out_sig=None)
        
        # Register message ports
        self.message_port_register_in(pmt.intern('pdu_in'))
        self.message_port_register_out(pmt.intern('pdu_out'))
        
        # Set message handler
        self.set_msg_handler(pmt.intern('pdu_in'), self.handle_pdu)
        
    def handle_pdu(self, pdu):
        """Process incoming PDU messages"""
        # Extract metadata and data from PDU
        meta = pmt.car(pdu)
        data = pmt.cdr(pdu)
        
        # Convert PMT vector to numpy array
        if pmt.is_u8vector(data):
            data_array = np.array(pmt.u8vector_elements(data), dtype=np.uint8)
        else:
            print("Warning: PDU data is not a u8vector")
            return
        
        # Check if we have enough bytes
        if len(data_array) < 6:
            print(f"Warning: PDU too short ({len(data_array)} bytes), need at least 6 bytes")
            return
        
        # Strip bytes at positions 0, 1, 4, 5
        # Keep bytes at positions 2, 3, and everything from 6 onwards
        stripped_data = np.concatenate([
            data_array[2:4],   # Bytes 2 and 3
            data_array[6:]     # Bytes 6 onwards (payload)
        ])
        
        print(f"Stripped PDU: {len(data_array)} bytes -> {len(stripped_data)} bytes")
        
        # Convert back to PMT u8vector
        stripped_pmt = pmt.init_u8vector(len(stripped_data), stripped_data.tolist())
        
        # Create new PDU with same metadata
        new_pdu = pmt.cons(meta, stripped_pmt)
        
        # Forward the stripped PDU to output
        self.message_port_pub(pmt.intern('pdu_out'), new_pdu)
