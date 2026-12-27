"""Run them with ``python -m unittest``. They need nothing else than Python."""

import signal

# A shell lets the programs that it starts with "&" ignore Ctrl+C, and they pass that on to
# everything that they start. But some tests press Ctrl+C.
if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)
