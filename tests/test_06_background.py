"""Stage 6: the server that keeps running in the background."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

from hallway import background
from hallway.background import autostart, control, logfile
from hallway.background.bridge import Bridge, connector
from hallway.background.lock import Lock, holder
from hallway.client import Client
from hallway.config import Config
from hallway.device import termux
from hallway.errors import HallwayError, RpcError
from hallway.home import Home

from .support import (
    ROOT,
    ServerCase,
    free_port,
    in_thread,
    pretend_programs,
    python_command,
    wait_until,
)
from .test_03_cli import CommandCase

SLOW = """
import os, time
from hallway import tool

@tool
def slow(seconds: float = 0) -> str:
    "Takes a while."
    time.sleep(seconds)
    return "done"

@tool
def secret() -> str:
    "Says it."
    return os.environ.get("HALL_SECRET", "nothing")

NEEDS = {"env": ["HALL_SECRET"]}
"""


class BackgroundCase(ServerCase):
    """Uses real processes. Every test has a home of its own."""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(os.path.realpath(self.tempdir()), "home")
        self.place = Home(self.home)
        self.place.create()
        self.addCleanup(self.stop)
        self.configure(http=False)
        with open(os.path.join(self.place.plugins, "slow.py"), "w", encoding="utf-8") as file:
            file.write(SLOW)

    def stop(self):
        pid = holder(self.place.lock)
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            wait_until(lambda: holder(self.place.lock) is None, what="the end of the server")

    def configure(self, *, limits=None, **values):
        config = Config.read(self.place.config)
        for key, value in values.items():
            config.set(f"background.{key}", value)
        for key, value in (limits or {}).items():
            config.set(f"limits.{key}", value)
        config.write()

    def start(self):
        self.assertTrue(background.start(self.home))
        return background.status(self.home)

    def read_log(self):
        with open(self.place.log, encoding="utf-8") as file:
            return file.read()

    def freeze(self, pid):
        """As Android does it. The test ends the server, or lets it go on."""
        os.kill(pid, signal.SIGSTOP)
        self.addCleanup(os.kill, pid, signal.SIGCONT)
        os.waitpid(pid, os.WUNTRACED)  # else it could still answer

    def call(self, name, **arguments):
        with background.client(self.home) as client:
            return client.call_tool(name, arguments)["content"][0]["text"]

    def assertRunsAgain(self, before):
        """Wait until the same process runs a new server."""

        def is_new():
            now = background.status(self.home)
            return now is not None and now.get("since", before["since"]) != before["since"]

        wait_until(is_new, what="the new server")
        now = background.status(self.home)
        self.assertEqual(now["pid"], before["pid"])
        return now


class Running(BackgroundCase):
    def test_start_and_stop(self):
        self.assertIsNone(background.status(self.home))
        self.assertFalse(background.stop(self.home))
        self.assertTrue(background.start(self.home))
        self.assertFalse(background.start(self.home))  # it is running already
        facts = background.status(self.home)
        self.assertEqual(facts["pid"], holder(self.place.lock))
        self.assertNotEqual(facts["pid"], os.getpid())
        self.assertAlmostEqual(facts["since"], time.time(), delta=30)
        self.assertEqual(facts["endpoints"], [{"type": "unix", "path": self.place.socket}])
        self.assertEqual(facts["offers"]["tools"], 4)
        self.assertEqual(facts["clients"], 0)
        self.assertEqual(facts["problems"], {})
        self.assertEqual(facts["starting_again"], [])
        self.assertIn("memory", facts["power"])
        if os.path.exists("/proc/self/statm"):
            self.assertGreater(facts["memory_kb"], 1000)
        with background.client(self.home) as client:
            client.call_tool("slow")
            facts = background.status(self.home)
            self.assertEqual(facts["clients"], 1)
            self.assertEqual([each["plugin"] for each in facts["processes"]], ["slow.py"])
        self.assertTrue(background.stop(self.home))
        self.assertIsNone(background.status(self.home))
        self.assertFalse(os.path.exists(self.place.socket))
        self.assertRegex(
            self.read_log(), r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d info    background: running"
        )
        self.assertTrue(self.read_log().endswith("background: stopped\n"))
        self.assertEqual(os.stat(self.place.log).st_mode & 0o777, 0o600)
        self.assertTrue(background.start(self.home))

    def test_it_has_a_session_of_its_own(self):
        """So it does not end with the terminal."""
        pid = self.start()["pid"]
        self.assertEqual(os.getsid(pid), pid)

    def test_only_one(self):
        started = [in_thread(background.start, self.home) for _ in range(4)]
        self.assertEqual(sorted(wait() for wait in started), [False, False, False, True])

    def test_after_a_crash(self):
        first = self.start()["pid"]
        os.kill(first, signal.SIGKILL)
        wait_until(lambda: holder(self.place.lock) is None, what="the end")
        self.assertIsNone(background.status(self.home))
        self.assertTrue(os.path.exists(self.place.socket))  # it had no time to clean up
        self.assertNotEqual(self.start()["pid"], first)

    def test_without_its_home(self):
        """Somebody has deleted it. Then nobody could stop the server any more."""
        script = os.path.join(self.tempdir(), "impatient.py")
        with open(script, "w", encoding="utf-8") as file:
            file.write(
                f"import sys; sys.path.insert(0, {ROOT!r})\n"
                "from hallway.background import daemon; daemon.LOOK_SECONDS = 0.1\n"
                f"sys.exit(daemon.run({self.home!r}))"
            )
        with mock.patch.object(control, "command", return_value=[sys.executable, script]):
            pid = self.start()["pid"]
        time.sleep(0.5)
        self.assertEqual(background.status(self.home)["pid"], pid)
        os.rename(self.home, f"{self.home}.old")
        lock = f"{self.home}.old/server.lock"
        wait_until(lambda: holder(lock) is None, what="the end of the server")
        self.assertFalse(os.path.exists(self.home))

    def test_no_new_home(self):
        """The settings are gone together with it, so the server wants to start again."""
        self.start()
        moved = f"{self.home}.old"
        os.rename(self.home, moved)
        with contextlib.suppress(OSError, HallwayError), background.client(moved) as client:
            client.list_tools()
        wait_until(lambda: holder(f"{moved}/server.lock") is None, what="the end of the server")
        self.assertFalse(os.path.exists(self.home))
        with open(f"{moved}/server.log", encoding="utf-8") as file:
            self.assertIn("starting again (changes of background.http)", file.read())

    def test_running_calls_are_finished(self):
        self.start()
        with background.client(self.home) as client:
            call = in_thread(client.call_tool, "slow", {"seconds": 0.5})
            wait_until(lambda: background.status(self.home)["processes"], what="the call")
            background.stop(self.home)
            self.assertEqual(call()["content"][0]["text"], "done")

    def test_what_does_not_answer(self):
        """Such as a server that Android has frozen."""
        pid = self.start()["pid"]
        self.freeze(pid)
        real = control.client
        with (
            mock.patch.object(control, "client", lambda home, timeout: real(home, timeout=0.3)),
            mock.patch.object(control, "PATIENCE_SECONDS", 0),
        ):
            self.assertEqual(background.status(self.home), {"pid": pid})
        with mock.patch.object(control, "STOP_SECONDS", 0.2):
            self.assertTrue(background.stop(self.home))
        self.addCleanup(self._cleanups.pop)

    def test_from_another_folder(self):
        """Neither the current folder nor the package may get in the way."""
        folder = self.tempdir()
        for name in ("json", "socket", "hallway"):
            with open(os.path.join(folder, f"{name}.py"), "w", encoding="utf-8") as file:
                file.write("raise SystemExit('the wrong module')")
        command = background.command(self.place, "--help")
        done = subprocess.run(command, cwd=folder, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


class Restarting(BackgroundCase):
    def test_on_request(self):
        before = self.start()
        background.restart(self.home)
        now = background.status(self.home)
        self.assertEqual(now["pid"], before["pid"])
        self.assertGreater(now["since"], before["since"])
        self.assertIn("starting again (on request)", self.read_log())
        self.assertEqual(self.call("slow"), "done")
        self.assertTrue(background.stop(self.home))

    def test_a_signal(self):
        """Service managers use it."""
        before = self.start()
        os.kill(before["pid"], signal.SIGHUP)
        self.assertRunsAgain(before)
        self.assertIn("starting again (SIGHUP)", self.read_log())

    def test_what_does_not_answer(self):
        pid = self.start()["pid"]
        self.freeze(pid)
        real = control.client
        with (
            mock.patch.object(control, "client", lambda home, timeout: real(home, timeout=0.3)),
            mock.patch.object(control, "PATIENCE_SECONDS", 0),
            self.assertRaisesRegex(HallwayError, "does not answer. End it with"),
        ):
            background.restart(self.home)

    def test_if_it_is_not_running(self):
        background.restart(self.home)
        self.assertIsNotNone(background.status(self.home))

    def test_new_settings(self):
        before = self.start()
        self.configure(limits={"timeout": 1})
        facts = background.status(self.home)  # so it has a look at them
        self.assertEqual(facts["starting_again"], ["limits.timeout"])
        self.assertRunsAgain(before)
        self.assertIn("starting again (changes of limits.timeout)", self.read_log())
        self.assertIn("took longer than", self.call("slow", seconds=3))

    def test_it_notices_new_settings_by_itself(self):
        before = self.start()
        with background.client(self.home) as client:
            self.configure(limits={"processes": 1})
            client.list_tools()
        self.assertRunsAgain(before)

    def test_new_variables(self):
        """What came from a file must not look as if a shell had set it."""
        from hallway.config import write_variables

        write_variables(self.place.variables, {"HALL_SECRET": "one", "HALL_OTHER": "1"})
        self.start()
        self.assertEqual(self.call("secret"), "one")
        write_variables(self.place.variables, {"HALL_SECRET": "two"})
        background.restart(self.home)
        self.assertEqual(self.call("secret"), "two")
        write_variables(self.place.variables, {})
        background.restart(self.home)
        self.assertEqual(self.call("secret"), "nothing")

    def test_stopping_in_between(self):
        """Somebody wants it to stop while it is about to start again."""
        pid = self.start()["pid"]
        with background.client(self.home) as client:
            in_thread(client.call_tool, "slow", {"seconds": 0.6})
            wait_until(lambda: background.status(self.home)["processes"], what="the call")
            os.kill(pid, signal.SIGHUP)
            time.sleep(0.2)
            os.kill(pid, signal.SIGTERM)
            wait_until(lambda: holder(self.place.lock) is None, what="the end")
        self.assertTrue(self.read_log().endswith("background: stopped\n"))

    def test_settings_that_do_not_work_any_more(self):
        self.start()
        with open(self.place.config, "w", encoding="utf-8") as file:
            file.write("{")
        facts = background.status(self.home)
        self.assertIn("line 1", str(facts["problems"]))  # it goes on with the old ones
        with self.assertRaises(HallwayError) as caught:
            background.restart(self.home)
        self.assertIn("did not start again", str(caught.exception))
        self.assertIn("config.json: line 1", str(caught.exception))


class Failing(BackgroundCase):
    def assertStartFails(self, *fragments):
        with self.assertRaises(HallwayError) as caught:
            background.start(self.home)
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))
        self.assertIsNone(holder(self.place.lock))

    def test_a_mistake_in_the_settings(self):
        with open(self.place.config, "w", encoding="utf-8") as file:
            file.write('{"limits": {"timeout": "long"}}')
        self.assertStartFails("the server did not start: ", "config.json: ", "limits.timeout")

    def test_a_crash_at_the_start(self):
        """Nobody has written down what went wrong, so the log has to tell."""
        script = os.path.join(self.tempdir(), "crash.py")
        with open(script, "w", encoding="utf-8") as file:
            file.write("raise RuntimeError('out of luck')")
        with mock.patch.object(control, "command", return_value=[sys.executable, script]):
            self.assertStartFails("RuntimeError: out of luck")

    def test_what_takes_too_long(self):
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        with (
            mock.patch.object(control, "command", return_value=command),
            mock.patch.object(control, "START_SECONDS", 0.3),
        ):
            self.assertStartFails("was not ready after")

    def test_no_processes(self):
        with mock.patch.object(subprocess, "Popen", side_effect=PermissionError(1, "forbidden")):
            self.assertStartFails("cannot start another process", "forbidden")

    def test_another_server_at_the_socket(self):
        with socket.socket(socket.AF_UNIX) as other:
            other.bind(self.place.socket)
            other.listen()
            self.assertStartFails("another server is already listening")


class Http(BackgroundCase):
    def test_a_password(self):
        port = free_port()
        self.configure(http=port)
        facts = self.start()
        url = f"http://127.0.0.1:{port}/mcp"
        self.assertIn({"type": "http", "url": url}, facts["endpoints"])
        self.assertTrue(facts["password"])
        with self.assertRaises(Exception):  # noqa: B017
            Client.http(url, token="wrong").connect()
        with Client.http(url, token=self.place.read_token()) as client:
            self.assertIn("slow", [tool["name"] for tool in client.list_tools()])
            with self.assertRaises(RpcError) as caught:  # only for programs of the same user
                client.request(background.STATUS)
            self.assertEqual(caught.exception.code, -32601)
            os.unlink(self.place.token)
            new = self.place.read_token()
            background.status(self.home)
            with self.assertRaises(Exception):  # noqa: B017
                client.list_tools()
        with Client.http(url, token=new) as client:
            client.list_tools()

    def test_no_password(self):
        port = free_port()
        self.configure(http=port, password=False)
        self.assertFalse(self.start()["password"])
        with Client.http(f"http://127.0.0.1:{port}/mcp") as client:
            client.list_tools()

    def test_a_port_that_is_taken(self):
        """Another app must not keep the server from running."""
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            self.configure(http=port)
            facts = self.start()
            self.assertEqual([each["type"] for each in facts["endpoints"]], ["unix"])
            [problem] = facts["problems"].values()
            self.assertIn(f"cannot listen on 127.0.0.1:{port}", problem)
            self.assertEqual(self.call("slow"), "done")
        background.restart(self.home)
        self.assertEqual(background.status(self.home)["problems"], {})


class LikeASession(BackgroundCase):
    """Programs that begin with "#!/usr/bin/env node" need a library of Termux on Android."""

    def variables(self, *libraries, **others):
        """What Termux:Boot gives to a program."""
        prefix = os.path.join(self.tempdir(), "com.termux", "files", "usr")
        os.makedirs(os.path.join(prefix, "lib"))
        for name in libraries:
            with open(os.path.join(prefix, "lib", name), "w"):
                pass
        change = mock.patch.dict(os.environ, {"PREFIX": prefix})
        change.start()
        self.addCleanup(change.stop)
        return {"PREFIX": prefix, "PATH": os.environ["PATH"], **others}

    def test_the_library(self):
        new, old = "libtermux-exec-ld-preload.so", "libtermux-exec.so"
        # Android's linker is strict: with a file that is no library, nothing starts.
        works = mock.patch.object(termux.programs, "run", return_value=mock.Mock(code=0))
        works.start()
        self.addCleanup(works.stop)
        for libraries, given, expected in (
            ([new, old], {}, f"lib/{new}"),
            ([old], {}, f"lib/{old}"),
            ([], {}, None),
            ([new], {"LD_PRELOAD": "/other.so"}, "/other.so"),
            ([new], {"LD_PRELOAD": ""}, ""),
        ):
            with self.subTest(libraries, given=given):
                before = self.variables(*libraries, **given)
                found = termux.like_a_session(before)
                library = found.get("LD_PRELOAD")
                shown = library and library.replace(before["PREFIX"] + os.sep, "")
                self.assertEqual(shown, expected)
                self.assertEqual({**found, "LD_PRELOAD": ""}, {**before, "LD_PRELOAD": ""})

    def test_a_phone_that_does_not_allow_it(self):
        pretend_programs(self, env='test -z "$LD_PRELOAD"')
        before = self.variables("libtermux-exec-ld-preload.so")
        self.assertEqual(termux.like_a_session(before), before)
        with mock.patch.object(termux.programs, "run", side_effect=OSError("no")):
            self.assertEqual(termux.like_a_session(before), before)

    def test_elsewhere(self):
        with mock.patch.object(termux, "is_termux", return_value=False):
            before = self.variables("libtermux-exec-ld-preload.so")
            self.assertEqual(termux.like_a_session(before), before)

    def test_the_server_gets_it(self):
        with mock.patch.object(termux, "like_a_session", lambda env: {**env, "HALL_SECRET": "42"}):
            self.start()
        self.assertEqual(self.call("secret"), "42")


class WakeLock(BackgroundCase):
    def test_it_is_taken_once(self):
        programs = self.tempdir()
        notes = os.path.join(programs, "notes")
        for name in ("termux-wake-lock", "termux-wake-unlock"):
            path = os.path.join(programs, name)
            with open(path, "w", encoding="utf-8") as file:
                file.write(f"#!{sys.executable}\nopen({notes!r}, 'a').write({name[12:]!r} + ' ')\n")
            os.chmod(path, 0o755)

        def read():
            with contextlib.suppress(FileNotFoundError), open(notes, encoding="utf-8") as file:
                return file.read()
            return ""

        self.configure(wake_lock=True)
        path = f"{programs}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.start()
        wait_until(lambda: read() == "lock ", what="the lock")
        time.sleep(0.2)
        background.restart(self.home)
        background.status(self.home)
        background.stop(self.home)
        self.assertEqual(read(), "lock unlock ")


class Locks(ServerCase):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.tempdir(), "lock")

    def test_one_at_a_time(self):
        self.assertIsNone(holder(self.path))
        first, second = Lock(self.path), Lock(self.path)
        self.assertTrue(first.acquire())
        self.assertEqual(holder(self.path), os.getpid())
        self.assertFalse(second.acquire())
        first.release()
        self.assertIsNone(holder(self.path))
        self.assertTrue(second.acquire())
        second.release()

    def test_asking_does_not_get_in_the_way(self):
        lock = Lock(self.path)
        self.assertTrue(lock.acquire())
        lock.release()
        stop = threading.Event()

        def ask():
            while not stop.is_set():
                holder(self.path)

        threads = [threading.Thread(target=ask) for _ in range(2)]
        for thread in threads:
            thread.start()
        try:
            for _ in range(20):
                self.assertTrue(lock.acquire())
                lock.release()
        finally:
            stop.set()
            for thread in threads:
                thread.join()

    def test_handing_over(self):
        lock = Lock(self.path)
        lock.acquire()
        environment = {}
        lock.hand_over(environment)
        with mock.patch.dict(os.environ, environment):
            heir = Lock(self.path)
            self.assertTrue(heir.acquire())
            self.assertEqual({**os.environ}.keys() & environment.keys(), set())
        self.assertEqual(heir._fd, lock._fd)
        self.assertFalse(os.get_inheritable(heir._fd))
        heir.release()

    def test_a_number_that_means_something_else(self):
        with open(os.devnull, "rb") as other:
            for text in (str(other.fileno()), "999999", "x"):
                with mock.patch.dict(os.environ, {"HALLWAY_LOCK_FD": text}):
                    lock = Lock(self.path)
                    self.assertTrue(lock.acquire())
                    self.assertNotEqual(lock._fd, other.fileno())
                    lock.release()


class Logs(ServerCase):
    def test_it_does_not_grow_for_ever(self):
        path = os.path.join(self.tempdir(), "server.log")
        code = f"""
        import os, subprocess, sys
        from hallway import log
        from hallway.background.logfile import LogFile, is_standard_error, open_log
        assert not is_standard_error({path!r})
        fd = open_log({path!r})
        os.dup2(fd, 1), os.dup2(fd, 2)
        assert is_standard_error({path!r})
        log.configure("debug", LogFile({path!r}, max_bytes=2000))
        for number in range(100):
            log.get("test").info("message %d \\udcff", number)
        print("from Python", flush=True)
        subprocess.run([sys.executable, "-c", "print('from a child')"])
        """
        done = subprocess.run(python_command(textwrap.dedent(code)), capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        for name in (path, logfile.before(path)):
            self.assertLess(os.stat(name).st_size, 2300)
            self.assertEqual(os.stat(name).st_mode & 0o777, 0o600)
        lines = logfile.last_lines(path, 5)
        self.assertRegex(lines[0], r"^[\d-]{10} [\d:]{8} info    test: message 97 ")
        self.assertEqual(lines[3:], ["from Python", "from a child"])
        both = logfile.last_lines(path, 1000)
        self.assertGreater(len(both), 30)
        numbers = [int(line.split()[5]) for line in both[:-2]]
        self.assertEqual(numbers, list(range(numbers[0], 100)))

    def test_the_end(self):
        path = os.path.join(self.tempdir(), "log")
        self.assertEqual(logfile.last_lines(path, 5), [])
        with open(path, "w", encoding="utf-8") as file:
            file.write("one\ntwo\nthree\n")
        self.assertEqual(logfile.last_lines(path, 2), ["two", "three"])
        self.assertEqual(logfile.last_lines(path, 5, after=4), ["two", "three"])


class Wire:
    """The end of a bridge that a client or a server holds."""

    def __init__(self, case, reads, writes):
        self.case = case
        self.reads, self.writes = reads, writes
        self.rest = b""

    def send(self, message):
        data = message if isinstance(message, bytes) else json.dumps(message).encode()
        os.write(self.writes, data + b"\n")

    def receive(self, seconds=5.0):
        import select

        while b"\n" not in self.rest:
            ready = select.select([self.reads], [], [], seconds)[0]
            self.case.assertTrue(ready, "nothing arrived")
            data = os.read(self.reads, 65536)
            self.case.assertTrue(data, "the other side is gone")
            self.rest += data
        line, _, self.rest = self.rest.partition(b"\n")
        return json.loads(line)

    def assertSilent(self, seconds=0.1):
        import select

        ready = select.select([self.reads], [], [], seconds)[0]
        self.case.assertFalse(ready or self.rest, "something arrived")

    def close(self):
        os.close(self.writes)
        if self.reads != self.writes:
            os.close(self.reads)


class Bridging(ServerCase):
    """The bridge between a client and servers that the test plays."""

    def setUp(self):
        super().setUp()
        patch = mock.patch("hallway.background.bridge._LAST_SECONDS", 0.2)
        patch.start()
        self.addCleanup(patch.stop)
        self.servers = queue.Queue()
        #: Whether a server is there, or comes if it must.
        self.is_there = self.may_start = True
        from_client, to_bridge = os.pipe()
        from_bridge, to_client = os.pipe()
        self.client = Wire(self, from_bridge, to_bridge)
        for fd in (from_client, to_client):
            self.addCleanup(os.close, fd)
        self.addCleanup(self.end)
        self.bridge = Bridge(self.connect, from_client, to_client)
        self.ended = in_thread(self.bridge.run)
        self.is_over = False
        self.first = None

    def connect(self, must):
        if not self.is_there and not must:
            return None
        if not self.may_start:
            raise HallwayError("no luck")
        ours, theirs = socket.socketpair()
        self.servers.put(theirs)
        return ours

    def server(self):
        """The next server that the bridge connects to."""
        sock = self.servers.get(timeout=5)
        self.addCleanup(sock.close)
        wire = Wire(self, sock.fileno(), sock.fileno())
        wire.close = sock.close
        return wire

    def end(self):
        if not self.is_over:
            self.is_over = True
            self.client.close()
            with contextlib.suppress(HallwayError):
                self.ended()

    def ask(self, server, number, method, **params):
        """Send a request that arrives as it is."""
        message = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
        self.client.send(message)
        self.assertEqual(server.receive(), message)
        return message

    def answer(self, server, number, **result):
        message = {"jsonrpc": "2.0", "id": number, "result": result}
        server.send(message)
        self.assertEqual(self.client.receive(), message)

    def first_server(self):
        self.client.send({"jsonrpc": "2.0", "id": 0, "method": "tools/list"})
        server = self.server()
        server.receive()
        self.answer(server, 0)
        return server


class Messages(Bridging):
    def test_both_directions(self):
        server = self.first_server()
        self.ask(server, 1, "tools/call", name="now")
        progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
        server.send(progress)
        self.assertEqual(self.client.receive(), progress)
        self.answer(server, 1, content=[])
        self.client.send(b"this is not JSON")  # the server explains that
        self.assertEqual(server.rest or os.read(server.reads, 100), b"this is not JSON\n")

    def test_a_large_message(self):
        server = self.first_server()
        text = "ä" * 2_000_000
        self.client.writes, writes = os.dup(self.client.writes), self.client.writes
        os.close(writes)
        sending = in_thread(self.send_all, text)
        self.assertEqual(server.receive()["params"], {"text": text})
        sending()
        reply = {"jsonrpc": "2.0", "id": 5, "result": {"text": text}}
        sock = socket.socket(fileno=os.dup(server.writes))
        self.addCleanup(sock.close)
        sending = in_thread(sock.sendall, json.dumps(reply).encode() + b"\n")
        self.assertEqual(self.client.receive(), reply)
        sending()

    def send_all(self, text):
        message = {"jsonrpc": "2.0", "id": 5, "method": "x", "params": {"text": text}}
        data = memoryview(json.dumps(message).encode() + b"\n")
        while data:
            data = data[os.write(self.client.writes, data) :]

    def test_a_message_that_is_too_long(self):
        with mock.patch("hallway.background.bridge._MAX_LINE", 100):
            wire, thread = self.another()
            wire.send(b"x" * 101)
            answer = wire.receive()
            self.assertEqual(answer["error"]["code"], -32600)
            self.assertIn("larger than 100 bytes", answer["error"]["message"])
            wire.close()
            thread()

    def another(self):
        from_client, to_bridge = os.pipe()
        from_bridge, to_client = os.pipe()
        for fd in (from_client, to_client):
            self.addCleanup(os.close, fd)
        thread = in_thread(Bridge(self.connect, from_client, to_client).run)
        return Wire(self, from_bridge, to_bridge), thread

    def test_the_client_goes(self):
        server = self.first_server()
        self.ask(server, 1, "tools/call", name="now")
        os.close(self.client.writes)
        time.sleep(0.05)
        self.answer(server, 1)  # it still gets its answer
        self.assertEqual(self.ended(), 0)
        self.is_over = True
        os.close(self.client.reads)

    def test_the_client_does_not_read_any_more(self):
        server = self.first_server()
        os.close(self.client.reads)
        server.send({"jsonrpc": "2.0", "method": "notifications/message", "params": {}})
        self.assertEqual(self.ended(), 0)
        self.is_over = True
        os.close(self.client.writes)


class NextServer(Bridging):
    """What happens if a server goes away and another one comes."""

    def test_what_is_open_is_asked_again(self):
        server = self.first_server()
        read = self.ask(server, 1, "resources/read", uri="a://b")
        self.ask(server, 2, "tools/call", name="mow_the_lawn")
        server.close()
        answer = self.client.receive()
        self.assertEqual(answer["id"], 2)
        self.assertIn("Check whether it was done", answer["error"]["message"])
        server = self.server()
        self.assertEqual(server.receive(), read)
        server.assertSilent()
        self.answer(server, 1, contents=[])
        self.client.assertSilent()

    def test_what_was_not_begun_is_asked_again(self):
        """A server that is about to stop turns new requests down."""
        server = self.first_server()
        call = self.ask(server, 1, "tools/call", name="mow_the_lawn")
        problem = {"code": -32603, "message": "The server is shutting down"}
        server.send({"jsonrpc": "2.0", "id": 1, "error": problem})
        self.client.assertSilent()
        server.close()
        server = self.server()
        self.assertEqual(server.receive(), call)
        self.answer(server, 1, content=[])

    def test_cancelled_requests_are_forgotten(self):
        server = self.first_server()
        self.ask(server, 1, "resources/read", uri="a://b")
        gone = {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 1},
        }
        self.client.send(gone)
        self.assertEqual(server.receive(), gone)
        server.close()
        self.server().assertSilent()

    def test_a_lot_that_is_not_important(self):
        """It must not keep the bridge from hearing the request after it."""
        server = self.first_server()
        self.is_there = False
        server.close()
        wait_until(lambda: self.bridge._socket is None, what="the end of the first server")
        note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"n": "x" * 300}}
        with mock.patch("hallway.background.bridge._MAX_WAITING", 1000):
            for _ in range(5):
                self.client.send(note)
                time.sleep(0.02)
            self.client.send({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
            server = self.server()
            self.assertEqual(server.receive()["id"], 7)
            self.assertEqual([server.receive() for _ in range(5)], [note] * 5)

    def test_nobody_starts_a_server_without_need(self):
        server = self.first_server()
        self.is_there = False
        server.close()
        wait_until(lambda: self.bridge._socket is None, what="the end of the first server")
        self.assertTrue(self.servers.empty())
        self.client.send({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
        time.sleep(0.1)
        self.assertTrue(self.servers.empty())
        self.client.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {}})
        server = self.server()
        self.assertEqual(server.receive()["id"], 7)
        self.assertEqual(server.receive()["method"], "notifications/progress")
        self.answer(server, 7, content=[])

    def test_no_other_server(self):
        server = self.first_server()
        self.ask(server, 1, "tools/call")
        self.ask(server, 2, "resources/read")
        self.may_start = False
        server.close()
        self.assertEqual(self.client.receive()["id"], 1)
        answer = self.client.receive()
        self.assertEqual(answer["id"], 2)
        self.assertEqual(answer["error"]["message"], "There is no server: no luck")
        with self.assertRaises(HallwayError):
            self.ended()
        self.is_over = True
        self.client.close()

    def test_a_question_of_the_old_server(self):
        server = self.first_server()
        self.ask(server, 1, "tools/call")
        question = {"jsonrpc": "2.0", "id": "q-1", "method": "elicitation/create", "params": {}}
        server.send(question)
        self.assertEqual(self.client.receive(), question)
        server.close()
        gone = self.client.receive()
        self.assertEqual(gone["method"], "notifications/cancelled")
        self.assertEqual(gone["params"]["requestId"], "q-1")
        self.assertEqual(self.client.receive()["id"], 1)

    def test_subscriptions_go_on(self):
        server = self.first_server()
        wanted = {"toolsListChanged": True, "resourceSubscriptions": ["a://b"]}
        listen = self.ask(server, "l", "subscriptions/listen", notifications=wanted)
        meta = {"io.modelcontextprotocol/subscriptionId": "l"}
        known = {
            "jsonrpc": "2.0",
            "method": "notifications/subscriptions/acknowledged",
            "params": {"_meta": meta, "notifications": wanted},
        }
        server.send(known)
        self.assertEqual(self.client.receive(), known)
        # A server that stops in good order ends all subscriptions.
        server.send({"jsonrpc": "2.0", "id": "l", "result": {"_meta": meta}})
        end = {"requestId": "l", "reason": "The server is shutting down"}
        server.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": end})
        server.close()
        server = self.server()
        self.assertEqual(server.receive(), listen)
        self.client.assertSilent()
        server.send(known)
        change = self.client.receive()  # whatever happened in the meantime
        self.assertEqual(change["method"], "notifications/tools/list_changed")
        self.assertEqual(change["params"], {"_meta": meta})
        change = self.client.receive()
        self.assertEqual(change["method"], "notifications/resources/updated")
        self.assertEqual(change["params"], {"_meta": meta, "uri": "a://b"})
        self.client.assertSilent()

    def test_the_handshake_is_repeated(self):
        client = self.client
        server = self.first_server()
        self.ask(server, 1, "initialize", protocolVersion="2025-06-18")
        capabilities = {"tools": {"listChanged": True}, "prompts": {}, "logging": {}}
        self.answer(server, 1, capabilities=capabilities)
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        client.send(initialized)
        self.assertEqual(server.receive(), initialized)
        for number, method in enumerate(
            ("logging/setLevel", "resources/subscribe", "resources/subscribe"), 2
        ):
            self.ask(server, number, method, uri=f"a://{number}")
            self.answer(server, number)
        self.ask(server, 5, "resources/unsubscribe", uri="a://4")
        self.answer(server, 5)
        server.close()
        server = self.server()
        seen = [server.receive() for _ in range(4)]
        self.assertEqual(
            [message["method"] for message in seen],
            ["initialize", "notifications/initialized", "logging/setLevel", "resources/subscribe"],
        )
        self.assertEqual(seen[0]["params"], {"protocolVersion": "2025-06-18"})
        self.assertEqual(seen[3]["params"], {"uri": "a://3"})
        server.assertSilent()
        for message in seen:
            if "id" in message:
                result = {"capabilities": capabilities}
                server.send({"jsonrpc": "2.0", "id": message["id"], "result": result})
        self.assertEqual(client.receive()["method"], "notifications/tools/list_changed")
        change = client.receive()
        self.assertEqual(change["params"], {"uri": "a://3"})
        client.assertSilent()

    def test_several_messages_in_a_line(self):
        """A version of the protocol allowed that."""
        server = self.first_server()
        batch = [{"jsonrpc": "2.0", "id": n, "method": "tools/list"} for n in (1, 2)]
        self.client.send(batch)
        self.assertEqual(server.receive(), batch)
        problem = {"code": -32603, "message": "The server is shutting down"}
        done = {"jsonrpc": "2.0", "id": 1, "result": {}}
        server.send([done, {"jsonrpc": "2.0", "id": 2, "error": problem}])
        self.assertEqual(self.client.receive(), [done])
        server.close()
        self.assertEqual(self.server().receive(), batch[1])


class Connecting(BackgroundCase):
    """The bridge with real servers."""

    def client(self, **options):
        command = background.command(self.place)
        command[2:3] = ["connect"]
        return Client.stdio(command, **options)

    def test_a_client_does_not_notice_a_restart(self):
        for protocol in ("modern", "legacy"):
            with self.subTest(protocol), self.client(protocol=protocol) as client:
                self.assertIn("slow", [tool["name"] for tool in client.list_tools()])
                call = in_thread(client.call_tool, "slow", {"seconds": 0.4})
                wait_until(lambda: background.status(self.home)["processes"], what="the call")
                background.restart(self.home)
                self.assertEqual(call()["content"][0]["text"], "done")
                self.assertFalse(client.call_tool("slow")["isError"])

    def test_a_server_that_was_killed(self):
        with self.client() as client:
            call = in_thread(client.call_tool, "slow", {"seconds": 5})
            wait_until(lambda: background.status(self.home)["processes"], what="the call")
            os.kill(background.status(self.home)["pid"], signal.SIGKILL)
            with self.assertRaises(RpcError) as caught:
                call()
            self.assertIn("Check whether it was done", str(caught.exception))
            self.assertIsNone(background.status(self.home))
            self.assertFalse(client.call_tool("slow")["isError"])
            self.assertIsNotNone(background.status(self.home))

    def test_a_person_may_take_the_time_to_answer(self):
        """The server is ended while somebody thinks about a question of a tool."""
        with open(os.path.join(self.place.plugins, "ask.py"), "w", encoding="utf-8") as file:
            file.write(
                "from hallway import tool\n@tool\ndef lamp(ctx) -> str:\n    'Which lamp?'\n"
                "    return ctx.ask('Which?', room=str)['room']\n"
            )
        killed = []

        def think(params):
            killed.append(background.status(self.home)["pid"])
            os.kill(killed[-1], signal.SIGKILL)
            wait_until(lambda: holder(self.place.lock) != killed[-1])
            return {"action": "accept", "content": {"room": "kitchen"}}

        with self.client(on_elicit=think) as client:
            self.assertEqual(client.call_tool("lamp")["content"][0]["text"], "kitchen")
        self.assertEqual(len(killed), 1)
        self.assertEqual(os.stat(self.place.secret).st_mode & 0o777, 0o600)

    def test_changes_are_reported_by_the_next_server(self):
        with self.client() as client, client.listen(tools=True) as news:
            background.restart(self.home)
            method, _ = news.get(timeout=5)
            self.assertEqual(method, "notifications/tools/list_changed")
            path = os.path.join(self.place.plugins, "more.py")
            with open(path, "w", encoding="utf-8") as file:
                file.write("from hallway import tool\n@tool\ndef more(): 'More.'\n")
            background.status(self.home)
            wait_until(lambda: "more" in [t["name"] for t in client.list_tools()])

    def test_several_clients_share_a_server(self):
        with self.client() as one, self.client() as two:
            one.call_tool("slow")
            two.call_tool("slow")
            facts = background.status(self.home)
            self.assertEqual(facts["clients"], 2)
            self.assertEqual(len(facts["processes"]), 1)

    def test_if_no_server_can_be_started(self):
        """The program serves the client by itself then."""
        code = f"""
        import subprocess, sys
        def refuse(*arguments, **options):
            raise PermissionError(1, "forbidden")
        subprocess.Popen = refuse
        from hallway.cli import main
        sys.exit(main(["connect", "--home", {self.home!r}]))
        """
        errors = open(os.path.join(self.tempdir(), "errors"), "w+", encoding="utf-8")
        self.addCleanup(errors.close)
        with Client.stdio(python_command(textwrap.dedent(code)), stderr=errors) as client:
            self.assertIn("now", [tool["name"] for tool in client.list_tools()])
        self.assertIsNone(holder(self.place.lock))
        errors.seek(0)
        self.assertIn("This process serves the client by itself", errors.read())

    def test_it_needs_little(self):
        code = """
        import sys
        from hallway.background.bridge import Bridge, connector
        from hallway.home import Home
        known = {"argparse", "subprocess", "sqlite3", "typing", "asyncio", "hallway.server.core"}
        print(sorted(known & set(sys.modules)))
        """
        done = subprocess.run(python_command(textwrap.dedent(code)), capture_output=True, text=True)
        self.assertEqual(done.stdout, "[]\n", done.stderr)

    def test_the_connector(self):
        join = connector(self.place)
        self.assertIsNone(join(False))
        self.start()
        for must in (False, True):
            join(must).close()


class Commands(CommandCase):
    def setUp(self):
        super().setUp()
        self.place = Home(self.home)
        self.place.create()
        config = Config.read(self.place.config)
        config.set("background.http", False)
        config.write()
        self.addCleanup(background.stop, self.home)

    def test_the_whole_story(self):
        code, output, _ = self.run_command("status")
        self.assertEqual(code, 3)
        self.assertIn("Not running. Start it with: hallway start", output)
        started = self.succeed("start")
        self.assertRegex(started, r"^Running since a moment ago, as process \d+\n")
        for text in ("Socket ", "Offers   2 tools, 0 resources, 0 prompts", "Memory "):
            self.assertIn(text, started)
        self.assertIn("The server is running already.", self.succeed("start"))
        self.assertEqual(self.succeed("status").split("\n")[0], started.split("\n")[0])
        self.assertEqual(json.loads(self.succeed("status", "--json"))["offers"]["tools"], 2)
        self.assertRegex(self.succeed("restart"), r"^Running since")
        self.assertIn("starting again (on request)", self.succeed("logs"))
        self.assertEqual(len(self.succeed("logs", "-n", "2").strip().split("\n")), 2)
        self.assertEqual(self.succeed("stop"), "Stopped.\n")
        self.assertEqual(self.succeed("stop"), "No server was running.\n")

    def test_after_a_crash(self):
        self.succeed("start")
        os.kill(holder(self.place.lock), signal.SIGKILL)
        wait_until(lambda: holder(self.place.lock) is None)
        _, output, _ = self.run_command("status")
        self.assertIn("The last line of its log: ", output)

    def test_settings_reach_the_server(self):
        self.succeed("start")
        folder = os.path.realpath(self.tempdir())
        shared = self.succeed("share", f"notes={folder}")
        self.assertIn("The server in the background uses it now.", shared)
        self.assertIn("5 tools, 2 resources", self.succeed("status"))
        text = self.succeed("config", "limits.processes", "2")
        self.assertIn("The server in the background starts again to use it.", text)
        text = self.succeed("config", "limits.timeout", "20")  # while it does that
        self.assertIn("The server in the background", text)
        self.assertIn("5 tools, 2 resources", self.succeed("status"))

    def test_problems_of_the_server(self):
        self.succeed("start")
        self.write("broken.py", "import does_not_exist")
        text = self.succeed("status")
        self.assertRegex(text, r"Problem +\S*broken.py: .*does_not_exist")

    def test_following_the_log(self):
        self.succeed("start")
        command = python_command("import sys; from hallway.cli import main; sys.exit(main())")
        follow = subprocess.Popen(
            [*command, "logs", "--follow", "-n", "1", "--home", self.home],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(follow.wait)
        self.addCleanup(follow.stdout.close)
        self.addCleanup(follow.kill)
        self.assertIn("running as process", follow.stdout.readline())
        with open(self.place.log, "a", encoding="utf-8") as file:
            file.write("something new\n")
        self.assertEqual(follow.stdout.readline(), "something new\n")
        os.replace(self.place.log, logfile.before(self.place.log))
        with open(self.place.log, "w", encoding="utf-8") as file:
            file.write("another file\n")
        self.assertEqual(follow.stdout.readline(), "another file\n")

    def test_in_the_foreground(self):
        import pty

        command = python_command("import sys; from hallway.cli import main; sys.exit(main())")
        ours, theirs = pty.openpty()
        self.addCleanup(os.close, ours)
        server = subprocess.Popen(
            [*command, "start", "--foreground", "--home", self.home],
            stdin=theirs,
            stderr=subprocess.PIPE,
            text=True,
        )
        os.close(theirs)
        self.addCleanup(server.wait)
        self.addCleanup(server.stderr.close)
        self.assertRegex(server.stderr.readline(), r"^\d\d:\d\d:\d\d info +background: running")
        self.assertEqual(background.status(self.home)["pid"], server.pid)
        self.assertRegex(self.succeed("restart"), f"^Running since .* as process {server.pid}")
        problem = f"the server is running already (process {server.pid})"
        self.fail_with(problem, "start", "--foreground")
        server.send_signal(signal.SIGHUP)  # the terminal is gone
        self.assertEqual(server.wait(10), 0)


class Autostart(CommandCase):
    def setUp(self):
        super().setUp()
        self.fake_home = os.path.realpath(self.tempdir())
        self.programs = self.tempdir()
        self.notes = os.path.join(self.programs, "notes")
        path = f"{self.programs}{os.pathsep}{os.environ['PATH']}"
        for patch in (
            mock.patch.dict(os.environ, {"HOME": self.fake_home, "PATH": path}),
            mock.patch.object(autostart, "is_termux", return_value=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.place = Home(self.home)
        self.place.create()
        self.addCleanup(background.stop, self.home)

    def scheduler(self):
        path = os.path.join(self.programs, "termux-job-scheduler")
        with open(path, "w", encoding="utf-8") as file:
            file.write(
                f"#!{sys.executable}\nimport sys\n"
                f"open({self.notes!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            )
        os.chmod(path, 0o755)

    def test_the_script_works(self):
        config = Config.read(self.place.config)
        config.set("background.http", False)
        config.write()
        self.assertFalse(autostart.is_on())
        path = autostart.turn_on(self.place)
        self.assertEqual(path, os.path.join(self.fake_home, ".termux", "boot", "hallway"))
        self.assertTrue(autostart.is_on())
        self.assertTrue(os.access(path, os.X_OK))
        done = subprocess.run([path], capture_output=True, text=True, env={"PATH": "/bin"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNotNone(background.status(self.home))
        self.assertTrue(autostart.turn_off())
        self.assertFalse(autostart.is_on())
        self.assertFalse(autostart.turn_off())

    def test_looking_after_it(self):
        self.scheduler()
        path = autostart.turn_on(self.place, minutes=20)
        autostart.turn_off()
        with open(self.notes, encoding="utf-8") as file:
            first, second = file.read().strip().split("\n")
        self.assertEqual(
            first, f"--job-id 8765 --script {path} --period-ms 1200000 --persisted true"
        )
        self.assertEqual(second, "--job-id 8765 --cancel")
        with self.assertRaisesRegex(HallwayError, "every 15 minutes at the most"):
            autostart.turn_on(self.place, minutes=5)

    def test_without_the_scheduler(self):
        with self.assertRaisesRegex(HallwayError, "pkg install termux-api"):
            autostart.turn_on(self.place, minutes=15)

    def test_on_other_systems(self):
        self.assertIn("off", self.succeed("autostart"))
        autostart.is_termux.return_value = False
        code, _, errors = self.run_command("autostart", "on")
        self.assertEqual(code, 1)
        self.assertIn("ExecStart=", errors)
        self.assertIn(" start --home ", errors)


del BackgroundCase, Bridging, CommandCase


if __name__ == "__main__":
    unittest.main()
