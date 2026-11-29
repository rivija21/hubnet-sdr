class ChatServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, app):
        ThreadingHTTPServer.__init__(self, addr, _Handler)
        self.app = app
        self.stopping = False
        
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
