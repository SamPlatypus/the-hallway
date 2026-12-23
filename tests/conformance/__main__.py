"""Runs the scenarios of the conformance suite, several at a time."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMMAND = os.environ.get("CONFORMANCE", "npx --yes @modelcontextprotocol/conformance@0.2.0")
VERSIONS = ("2026-07-28", "2025-11-25")
#: Not part of the requirements, but the suite has checks for them.
EXTRA = {
    "2026-07-28": (
        "json-schema-2020-12",
        "http-header-validation",
        "http-custom-header-server-validation",
    ),
    "2025-11-25": ("json-schema-2020-12",),
}
AT_ONCE = 4


def suite(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*shlex.split(COMMAND), *arguments], capture_output=True, text=True, timeout=120
    )


def required(version: str) -> list[str]:
    """The names of the server scenarios that a version requires."""
    text = suite("list", "--requirements", version).stdout
    section = text.partition("Server scenarios")[2].partition("Client scenarios")[0]
    return re.findall(r"^  - (\S+)", section, re.MULTILINE)


def run(version: str, scenario: str, url: str) -> tuple[bool, str]:
    done = suite(
        "server", "--url", url, "--spec-version", version, "--scenario", scenario, "--force"
    )
    return done.returncode == 0, re.sub(r"\x1b\[\d*m", "", done.stdout + done.stderr)


def check(version: str, scenarios: list[str], url: str) -> dict[str, tuple[bool, str]]:
    results: dict[str, tuple[bool, str]] = {}
    waiting = list(reversed(scenarios))

    def work() -> None:
        while True:
            try:
                scenario = waiting.pop()
            except IndexError:
                return
            results[scenario] = run(version, scenario, url)

    threads = [threading.Thread(target=work) for _ in range(AT_ONCE)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {scenario: results[scenario] for scenario in scenarios}


def start_server(inside: bool) -> tuple[subprocess.Popen[bytes], str]:
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    command = [sys.executable, "-m", "tests.conformance.server", "--port", str(port)]
    server = subprocess.Popen(command + ["--inside"] * inside, cwd=ROOT)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return server, f"http://127.0.0.1:{port}/mcp"
        except OSError:
            time.sleep(0.05)
    server.kill()
    raise SystemExit("The server did not start")


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tests.conformance")
    parser.add_argument("versions", nargs="*", default=VERSIONS, metavar="VERSION")
    parser.add_argument("--scenario", action="append", help="only this one, may be repeated")
    parser.add_argument("--inside", action="store_true", help="run plugins inside the server")
    parser.add_argument("-v", "--verbose", action="store_true", help="show the suite's report")
    options = parser.parse_args()
    failures = 0
    server, url = start_server(options.inside)
    try:
        for version in options.versions:
            needed = required(version)
            scenarios = options.scenario or [*needed, *EXTRA.get(version, ())]
            results = check(version, scenarios, url)
            passed = [name for name, (ok, _) in results.items() if ok]
            for name, (ok, report) in results.items():
                if not ok or options.verbose:
                    print(f"--- {version} {name}: {'passed' if ok else 'FAILED'}\n{report}")
            count = sum(name in needed for name in passed)
            total = sum(name in needed for name in results)
            more = len(passed) - count, len(results) - total
            print(
                f"{version}: {count} of {total} required scenarios and {more[0]} of {more[1]} more"
            )
            failures += len(results) - len(passed)
    finally:
        server.send_signal(signal.SIGTERM)
        server.wait(10)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
