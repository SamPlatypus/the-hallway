"""``hallway serve``"""

from __future__ import annotations

import os
import sys

from .. import log
from ..app import Hallway
from . import sharing
from .terminal import local_model

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse

_log = log.get("serve")


def serve(options: argparse.Namespace) -> int:
    over_stdio = options.stdio or (options.http is None and options.socket is None)
    streams = None
    if over_stdio:
        from ..transport.stdio import claim_standard_streams

        streams = claim_standard_streams()
    app = Hallway(
        home=options.home or "",
        plugins=options.plugins,
        prompts=options.prompts,
        model=local_model(options),
        builtin=not options.no_builtin,
    )
    home = app.home
    assert home is not None
    home.create()
    sharing.apply(app, options)
    if streams is not None:
        from ..transport.stdio import StdioTransport

        if os.isatty(streams[0]):
            print(
                "This server waits for a program that speaks MCP. To try a tool yourself, use: "
                "hallway call",
                file=sys.stderr,
            )
        app.server.add_transport(StdioTransport(*streams))
    if options.socket is not None:
        from ..transport.unix import UnixTransport

        app.server.add_transport(UnixTransport(options.socket or home.socket))
    if options.http is not None:
        from ..transport.http import HttpTransport

        token = None if options.no_token else home.read_token()
        app.server.add_transport(
            HttpTransport(port=options.http, token=token, allow_anonymous=token is None)
        )
        password = "no password" if token is None else f"the password is in {home.token}"
        _log.info("serving http://127.0.0.1:%d/mcp (%s)", options.http, password)
    return app.run()
