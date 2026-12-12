#!/usr/bin/env python
# -*- coding: utf-8 -*-

import numpy as np
from gnuradio import gr
import pmt

class pdu_deduplicator(gr.basic_block):
    """
    Removes duplicate PDU packets based on sequence number.
    - Filters out preamble packets (seq = 0x0000)
    - Tracks seen sequence numbers to avoid duplicates
    - Flushes memory when postamble arrives (seq = 0x0002)
    - Discards postamble PDUs
    - Resets state when new preamble is detected
    """
    def __init__(self):
        gr.basic_block.__init__(self,
            name="pdu_deduplicator",
            in_sig=None,
            out_sig=None)
        
        # Register message ports
        self.message_port_register_in(pmt.intern('pdu_in'))
        self.message_port_register_out(pmt.intern('pdu_out'))
        
        # Set message handler
        self.set_msg_handler(pmt.intern('pdu_in'), self.handle_pdu)
        
        # State tracking
        self.seen_seq_numbers = set()
        self.in_message = False
        self.preamble_seq = 0x0000
        self.postamble_seq = 0x0002
        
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
        
        # Check if we have enough bytes for header
        if len(data_array) < 6:
            print(f"Warning: PDU too short ({len(data_array)} bytes), ignoring")
            return
        
        # Extract sequence number from bytes 4 and 5 (0-indexed)
        seq_number = (int(data_array[4]) << 8) | int(data_array[5])
        
        # Check for preamble (new message start)
        if seq_number == self.preamble_seq:
            # New message detected - reset state
            self.seen_seq_numbers.clear()
            self.in_message = True
            print(f"Preamble detected (seq=0x{seq_number:04X}), resetting state")
            # Don't forward preamble
            return
        
        # Check for postamble (end of message)
        if seq_number == self.postamble_seq:
            print(f"Postamble detected (seq=0x{seq_number:04X}), flushing memory")
            # Flush memory
            self.seen_seq_numbers.clear()
            self.in_message = False
            # Don't forward postamble
            return
        
        # If not in an active message, discard
        if not self.in_message:
            print(f"PDU received outside of message boundary (seq=0x{seq_number:04X}), discarding")
            return
        
        # Check if this sequence number has been seen
        if seq_number in self.seen_seq_numbers:
            print(f"Duplicate PDU detected (seq=0x{seq_number:04X}), discarding")
            return
        
        # New unique packet - add to seen set and forward
        self.seen_seq_numbers.add(seq_number)
        print(f"Forwarding unique PDU (seq=0x{seq_number:04X})")
        
        # Forward the PDU to output
        self.message_port_pub(pmt.intern('pdu_out'), pdu)
