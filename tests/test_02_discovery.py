"""Finding definitions in directories, and finding running servers."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from hallway.errors import Unavailable
from hallway.registry import folder, listing, watch
from hallway.registry.folder import Folder
from hallway.registry.registry import Entry, Registry
from hallway.registry.servers import process_start, running
from hallway.registry.store import Store
from hallway.transport.http import HttpTransport
from hallway.transport.unix import UnixTransport

from .support import TOKEN, ServerCase, in_thread, python_command, wait_until


class FolderCase(ServerCase):
    """Plugins in these tests are JSON files that list the names of tools."""

    def setUp(self):
        super().setUp()
        self.plugins = os.path.join(self.tempdir(), "plugins")
        os.mkdir(self.plugins)
        self.database = os.path.join(self.tempdir(), "registry.db")
        self.loaded = []

    def load(self, path, fingerprint=None):
        self.loaded.append(os.path.basename(path))
        if os.path.isdir(path):
            path = os.path.join(path, "__init__.json")
        with open(path, encoding="utf-8") as file:
            names = json.load(file)
        shape = {"type": "object"}
        return [Entry("tool", {"name": n, "inputSchema": shape}) for n in names], {"names": names}

    def registry(self, **options):
        registry = Registry(self.database)
        self.addCleanup(registry.close)
        registry.add_folder(Folder(self.plugins, self.load, suffix=".json", **options))
        return registry

    def write(self, name, *tools, text=None):
        path = os.path.join(self.plugins, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write(json.dumps(tools) if text is None else text)
        return path

    def tools(self, registry):
        registry.refresh(force=True)
        return [entry.key for entry in registry.entries("tool")]


class Folders(FolderCase):
    def test_new_changed_and_deleted_files(self):
        registry = self.registry()
        self.assertEqual(self.tools(registry), [])
        path = self.write("a.json", "one")
        self.assertEqual(self.tools(registry), ["one"])
        self.write("a.json", "one", "two")
        self.write("b.json", "three")
        self.assertEqual(self.tools(registry), ["one", "three", "two"])
        self.assertEqual(self.loaded, ["a.json", "a.json", "b.json"])
        os.unlink(path)
        self.assertEqual(self.tools(registry), ["three"])
        self.assertEqual(self.loaded, ["a.json", "a.json", "b.json"])

    def test_which_files_count(self):
        for name in ("_private.json", ".hidden.json", "notes.txt", "folder/x.json"):
            self.write(name, "wrong")
        self.write("good.json", "good")
        self.write("package/__init__.json", "packaged")
        self.write("package/helper.json", "wrong")
        self.assertEqual(self.tools(self.registry()), ["good", "packaged"])

    def test_every_file_of_a_package_counts_as_a_change(self):
        self.write("package/__init__.json", "one")
        registry = self.registry()
        self.tools(registry)
        self.write("package/deep/helper.json")
        self.tools(registry)
        self.write("package/__pycache__/x.pyc", text="ignored")
        self.tools(registry)
        self.assertEqual(self.loaded, ["package", "package"])

    def test_a_file_that_others_use(self):
        self.write("a.json", "one")
        self.write("b.json", "two")
        shared = self.write("_shared.json", text="1")
        registry = self.registry()
        self.assertEqual(self.tools(registry), ["one", "two"])
        self.tools(registry)
        self.assertEqual(self.loaded, ["a.json", "b.json"])
        self.write("_shared.json", text="2")
        self.tools(registry)
        os.unlink(shared)
        self.tools(registry)
        self.assertEqual(self.loaded, ["a.json", "b.json"] * 3)

    def test_an_error_that_may_pass(self):
        """Unlike a mistake in a file, it is worth trying again."""
        path = self.write("a.json", "one")
        problem = [Unavailable("the memory is full")]
        load = self.load

        def picky(path, fingerprint):
            if problem:
                self.loaded.append("failed")
                raise problem[0]
            return load(path)

        self.load = picky
        registry = self.registry()
        self.assertEqual(self.tools(registry), [])
        self.assertEqual(registry.source(path).error, "the memory is full")
        problem.clear()
        self.assertEqual(self.tools(registry), [])  # not all the time
        self.assertEqual(self.loaded, ["failed"])
        with mock.patch.object(folder, "RETRY_SECONDS", -1):
            problem.append(Unavailable("still full"))
            self.write("a.json", "one", "two")
            self.tools(registry)
            problem.clear()
            self.assertEqual(self.tools(registry), ["one", "two"])
        self.assertIsNone(registry.source(path).error)

    def test_targets(self):
        """What carries out the work is not stored, but set when needed."""

        class Bound(Folder):
            def bind(self, path, fingerprint, info, entries):
                for entry in entries:
                    entry.target = (os.path.basename(path), fingerprint, info["names"])

        path = self.write("a.json", "one")
        first = self.registry()
        self.tools(first)
        self.assertIsNone(first.get("tool", "one").target)
        first.close()
        second = Registry(self.database)
        self.addCleanup(second.close)
        folder = second.add_folder(Bound(self.plugins, self.load, suffix=".json"))
        self.assertEqual(self.tools(second), ["one"])
        self.assertEqual(
            second.get("tool", "one").target, ("a.json", folder.fingerprint(path), ["one"])
        )

    def test_a_broken_file_keeps_its_last_good_version(self):
        path = self.write("a.json", "one")
        registry = self.registry()
        self.tools(registry)
        self.write("a.json", text='["one", "tw')
        self.assertEqual(self.tools(registry), ["one"])
        self.assertIn("JSONDecodeError", registry.source(path).error)
        self.assertIn(path, registry.status()["errors"])
        self.tools(registry)  # is not loaded again while it stays the same
        self.write("a.json", "bad name")
        self.assertEqual(self.tools(registry), ["one"])
        self.assertIn('"bad name" does not match the pattern', registry.source(path).error)
        self.write("a.json", "one")
        self.assertEqual(self.tools(registry), ["one"])
        self.assertIsNone(registry.source(path).error)
        self.assertEqual(self.loaded, ["a.json"] * 3)

    def test_the_next_start_loads_only_what_changed(self):
        self.write("a.json", "one")
        self.write("b.json", "two")
        first = self.registry()
        self.tools(first)
        first.close()
        self.write("b.json", "three")
        os.utime(os.path.join(self.plugins, "a.json"), (1, 1))  # touched, but the same
        self.loaded.clear()
        second = self.registry()
        self.assertEqual(self.tools(second), ["one", "three"])
        self.assertEqual(self.loaded, ["b.json"])
        path = os.path.join(self.plugins, "a.json")
        self.assertEqual(second.source(path).info, {"names": ["one"]})

    def test_a_start_without_changes_loads_no_validator(self):
        """Most starts are like that, and they should be fast."""
        self.write("a.json", "one")
        self.tools(self.registry())
        code = f"""
import json
from hallway import Folder, Registry

def load(path, fingerprint):
    raise AssertionError("loaded again")

registry = Registry({self.database!r})
registry.add_folder(Folder({self.plugins!r}, load, suffix=".json"))
registry.refresh()
assert registry.entries("tool"), registry.status()
modules = {{"schema", "regex", "formats", "compat", "headers", "watch"}}
print(json.dumps([name for name in modules if "hallway.registry." + name in sys.modules]))
"""
        output = subprocess.run(python_command(code), capture_output=True, check=True).stdout
        self.assertEqual(json.loads(output), [])

    def test_a_missing_folder_may_appear_later(self):
        os.rmdir(self.plugins)
        registry = self.registry()
        self.assertEqual(self.tools(registry), [])
        self.write("a.json", "one")
        self.assertEqual(self.tools(registry), ["one"])

    def test_limits(self):
        path = self.write("big.json", text=" " * (1024 * 1024 + 1))
        for number in range(199):
            self.write(f"package/{number}.txt", text="")
        package = os.path.dirname(self.write("package/__init__.json", "one"))
        registry = self.registry()
        self.assertEqual(self.tools(registry), ["one"])
        self.assertIn("too large", registry.source(path).error)
        self.write("package/199.txt", text="")
        self.assertEqual(self.tools(registry), ["one"])  # the last good version
        self.assertIn("more than 200 files", registry.source(package).error)

    def test_checking_is_cheap(self):
        """Lists and calls check first, so this must not take long."""
        for number in range(20):
            self.write(f"{number}.json", f"t{number}")
        registry = self.registry()
        self.tools(registry)
        registry.folders[0]._next_check = time.monotonic() + 60
        with mock.patch("os.scandir", side_effect=AssertionError("scanned again")):
            registry.refresh()  # too soon after the last one
        started = time.perf_counter()
        for _ in range(20):
            registry.refresh(force=True)
        self.assertLess((time.perf_counter() - started) / 20, 0.02)

    def test_a_slow_file_does_not_block_others(self):
        self.write("a.json", "one")
        registry = self.registry()
        self.tools(registry)
        entered, release = threading.Event(), threading.Event()
        load = registry.folders[0].load

        def slowly(path, fingerprint):
            entered.set()
            release.wait(5)
            return load(path)

        registry.folders[0].load = slowly
        self.write("b.json", "two")
        first = in_thread(registry.refresh)
        entered.wait(5)
        registry.refresh()  # returns at once, with what is known
        self.assertEqual([e.key for e in registry.entries("tool")], ["one"])
        # A forced refresh is made up for by the thread that is still busy.
        self.write("c.json", "three")
        registry.refresh(force=True)
        release.set()
        first()
        self.assertEqual([e.key for e in registry.entries("tool")], ["one", "three", "two"])


class HotLoading(FolderCase):
    def start(self):
        registry = self.registry()
        server = self.server(start=False)
        server.mount(registry)
        listing.install(server, registry, "tool")
        server.start()
        return server, registry

    def hear_about_a_new_file(self):
        server, registry = self.start()
        client = self.client(server)
        self.assertEqual(client.list_tools(), [])
        self.assertIsNone(registry._watcher)
        with client.listen(tools=True) as subscription:
            wait_until(lambda: registry._watcher, what="the watcher")
            time.sleep(0.05)
            self.write("a.json", "one")
            self.assertIsNotNone(subscription.get(timeout=5))
            self.assertEqual([tool["name"] for tool in client.list_tools()], ["one"])
            self.write("package/__init__.json", "two")
            self.assertIsNotNone(subscription.get(timeout=5))
            self.write("package/__init__.json", "three")
            self.assertIsNotNone(subscription.get(timeout=5))
            self.assertEqual([tool["name"] for tool in client.list_tools()], ["one", "three"])
        wait_until(lambda: registry._watcher is None, what="the end of watching")

    @unittest.skipUnless(sys.platform.startswith(("linux", "android")), "needs inotify")
    def test_with_inotify(self):
        with mock.patch.object(watch, "POLL_SECONDS", 999):
            self.hear_about_a_new_file()

    @unittest.skipUnless(sys.platform.startswith(("linux", "android")), "needs inotify")
    def test_a_folder_that_appears_later(self):
        os.rmdir(self.plugins)
        server, registry = self.start()
        client = self.client(server)
        with (
            mock.patch.object(watch, "POLL_SECONDS", 999),
            client.listen(tools=True) as subscription,
        ):
            wait_until(lambda: registry._watcher, what="the watcher")
            time.sleep(0.05)
            self.write("a.json", "one")
            self.assertIsNotNone(subscription.get(timeout=5))
            self.write("b.json", "two")
            self.assertIsNotNone(subscription.get(timeout=5))
            self.assertEqual([tool["name"] for tool in client.list_tools()], ["one", "two"])

    def test_with_polling(self):
        with (
            mock.patch.object(watch.Watcher, "_open", return_value=-1),
            mock.patch.object(watch, "POLL_SECONDS", 0.1),
        ):
            self.hear_about_a_new_file()

    def test_nobody_listens(self):
        """The change is noticed on the next request anyway."""
        server, registry = self.start()
        client = self.client(server)
        self.write("a.json", "one")
        registry.folders[0]._next_check = 0
        self.assertEqual([tool["name"] for tool in client.list_tools()], ["one"])
        self.assertIsNone(registry._watcher)

    def test_a_restart_tries_broken_files_again(self):
        path = self.write("a.json", "one")
        problem = [OSError("the library is not installed")]
        load = self.load

        def picky(path, fingerprint):
            if problem:
                raise problem[0]
            return load(path)

        self.load = picky
        server, registry = self.start()
        self.assertIn("not installed", registry.source(path).error)
        problem.clear()
        server.restart()
        client = self.client(server)
        self.assertEqual([tool["name"] for tool in client.list_tools()], ["one"])

    def test_starting_and_stopping_while_clients_come_and_go(self):
        server, registry = self.start()

        def visit():
            for _ in range(15):
                with self.client(server).listen(tools=True):
                    pass

        started = time.monotonic()
        for visitor in [in_thread(visit) for _ in range(3)]:
            visitor()
        client = self.client(server)
        client.listen(tools=True)
        server.stop()
        self.assertIsNone(registry._watcher)
        self.assertLess(time.monotonic() - started, 5)
        self.assertNothingLoggedAbove("warning")


class RunningServers(ServerCase):
    def setUp(self):
        super().setUp()
        self.database = os.path.join(self.tempdir(), "registry.db")
        self.store = Store(self.database)
        self.store.open()
        self.addCleanup(self.store.close)

    def test_a_server_can_be_found_and_used(self):
        path = os.path.join(self.tempdir(), "s.sock")
        server = self.server(UnixTransport(path), HttpTransport(port=0, token=TOKEN), start=False)
        server.mount(Registry(self.database))
        self.assertEqual(running(self.store), [])
        server.start()
        [found] = running(self.store, "test-server")
        self.assertEqual((found.pid, found.version), (os.getpid(), "9.9"))
        self.assertEqual([e["type"] for e in found.endpoints], ["unix", "http"])
        self.assertEqual(running(self.store, "another"), [])
        with found.connect() as client:
            self.assertEqual(client.server_info["name"], "test-server")
        found.endpoints = found.endpoints[1:]
        with found.connect(token=TOKEN) as client:
            self.assertEqual(client.server_info["name"], "test-server")
        found.endpoints = []
        with self.assertRaisesRegex(ConnectionError, "does not accept connections"):
            found.connect()
        server.restart()
        self.assertEqual(len(running(self.store)), 1)
        server.stop()
        self.assertEqual(running(self.store), [])

    def test_a_server_for_its_own_program_only(self):
        server = self.server(start=False)
        server.mount(Registry(self.database))
        server.start()
        self.assertEqual(running(self.store), [])

    def test_a_killed_server_disappears(self):
        code = f"""
from hallway import Registry, Server, UnixTransport
server = Server("victim")
server.mount(Registry({self.database!r}))
server.add_transport(UnixTransport({self.database + ".sock"!r}))
server.start()
print("ready", flush=True)
sys.stdin.read()
"""
        with subprocess.Popen(
            python_command(code), stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as process:
            self.assertEqual(process.stdout.readline().strip(), b"ready")
            self.assertEqual([s.name for s in running(self.store)], ["victim"])
            process.send_signal(signal.SIGKILL)
        self.assertEqual(len(self.store.servers()), 1)
        self.assertEqual(running(self.store), [])
        self.assertEqual(self.store.servers(), {})

    def test_a_reused_process_id_is_another_process(self):
        self.assertIsNone(process_start(2**22 + 1))
        own = process_start(os.getpid())
        self.assertIsNotNone(own)
        record = {"name": "x", "version": "1", "since": 0, "endpoints": [], "pid": os.getpid()}
        self.store.set_server("same", {**record, "started": own})
        self.store.set_server("reused", {**record, "started": "123"})
        self.assertEqual(len(running(self.store)), 1)


if __name__ == "__main__":
    unittest.main()
