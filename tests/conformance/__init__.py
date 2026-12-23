"""Checks Hallway with the official conformance suite of the protocol.

The suite needs Node.js, and the first time a connection to npm::

    python3 -m tests.conformance                    # both supported protocol eras
    python3 -m tests.conformance 2026-07-28 -v      # one of them, with details
    python3 -m tests.conformance --inside           # plugins without processes
"""
