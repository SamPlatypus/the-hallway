"""The server that the conformance suite is pointed at."""

from __future__ import annotations

import argparse
import os
import sys

from hallway import Hallway, HttpTransport, Sandbox, log

HERE = os.path.dirname(os.path.abspath(__file__))


def build(*, inside: bool = False) -> Hallway:
    """``inside`` runs the plugins in the server's own process."""
    app = Hallway(
        "hallway-conformance",
        plugins=[os.path.join(HERE, "plugins")],
        sandbox=Sandbox(isolate=not inside),
        calls_per_minute=0,
        instructions="Everything here exists only for tests.",
    )

    @app.tool
    def test_trigger_tool_change():
        """Adds a tool, or removes it again."""
        if not app.tools.remove("test_temporary"):

            def test_temporary():
                """Comes and goes."""

            app.tools.add(test_temporary)

    return app


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, help="serve over HTTP instead of stdio")
    parser.add_argument("--inside", action="store_true")
    parser.add_argument("--log", default="warning")
    options = parser.parse_args()
    log.configure(options.log)
    app = build(inside=options.inside)
    if options.port is not None:
        app.server.add_transport(HttpTransport(port=options.port, allow_anonymous=True))
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
