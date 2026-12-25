"""Definitions, their versions, the SQLite store and the list methods."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import threading
import unittest
from unittest import mock

from hallway import RpcError
from hallway.protocol import versions
from hallway.registry import definitions, listing
from hallway.registry.compat import compare, next_version
from hallway.registry.definitions import DefinitionError
from hallway.registry.registry import Entry, Registry
from hallway.registry.store import KEPT_REVISIONS, Store

from .support import ServerCase, in_thread, python_command, wait_until


def schema(required=(), **properties):
    return {"type": "object", "properties": properties, "required": list(required)}


def tool(name="search", description="Searches notes", **fields):
    fields.setdefault("inputSchema", schema(query={"type": "string"}))
    return Entry("tool", {"name": name, "description": description, **fields})


def prompt(name="greet", **fields):
    return Entry("prompt", {"name": name, **fields})


class Definitions(unittest.TestCase):
    def test_mistakes_are_explained(self):
        good = {"name": "t", "inputSchema": schema()}
        cases = (
            ("tool", {"name": "t"}, 'missing required property "inputSchema"'),
            ("tool", {**good, "name": "two words"}, "does not match the pattern"),
            ("tool", {**good, "input_schema": {}}, 'unknown property "input_schema"'),
            ("tool", {**good, "inputSchema": {"type": "array"}}, 'inputSchema.type: must be "obj'),
            ("tool", {**good, "inputSchema": schema(a={"type": "int"})}, "#/properties/a"),
            ("tool", {**good, "outputSchema": {"minimum": "1"}}, "outputSchema: minimum must be"),
            ("tool", {**good, "annotations": {"readOnly": True}}, 'mean "readOnlyHint"'),
            (
                "tool",
                {**good, "inputSchema": schema(a={"type": "array", "x-mcp-header": "A"})},
                "whose type is not string",
            ),
            ("tool", {**good, "_meta": {"x": object()}}, "cannot be written as JSON"),
            ("tool", {**good, "description": "x" * 70_000}, "larger than 64 KiB"),
            ("resource", {"uri": "notes", "name": "n"}, "not a valid uri"),
            ("prompt", {"name": "p", "arguments": [{"name": "a"}, {"name": "a"}]}, "defined twice"),
            ("widget", {}, "unknown kind"),
        )
        for kind, definition, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(DefinitionError) as caught:
                    definitions.check(kind, definition)
                self.assertIn(message, str(caught.exception))

    def test_a_checked_definition_is_independent(self):
        original = {"name": "t", "inputSchema": schema()}
        checked = definitions.check("tool", original)
        original["inputSchema"]["type"] = "broken"
        self.assertEqual(checked["inputSchema"]["type"], "object")

    def test_older_protocol_versions_get_what_they_know(self):
        definition = {
            "name": "t",
            "title": "T",
            "icons": [{"src": "data:,x"}],
            "inputSchema": schema(),
            "outputSchema": schema(),
            "annotations": {"readOnlyHint": True},
        }

        def fields(version, **changes):
            return set(definitions.render("tool", {**definition, **changes}, version))

        basic = {"name", "inputSchema"}
        self.assertEqual(fields("2024-11-05"), basic)
        self.assertEqual(fields("2025-03-26"), basic | {"annotations"})
        self.assertEqual(fields("2025-06-18"), basic | {"annotations", "title", "outputSchema"})
        self.assertEqual(fields("2025-11-25"), set(definition))
        self.assertEqual(fields(versions.LATEST_MODERN), set(definition))
        # Only the latest version allows results that are not objects.
        self.assertNotIn("outputSchema", fields("2025-11-25", outputSchema={"type": "array"}))
        rendered = definitions.render(
            "prompt", {"name": "p", "arguments": [{"name": "a", "title": "A"}]}, "2025-03-26"
        )
        self.assertEqual(rendered["arguments"], [{"name": "a"}])


class Compatibility(unittest.TestCase):
    TEXT = {"type": "string"}
    LIMIT = {"type": "integer", "minimum": 1}

    def version_after(self, old, new, kind="tool"):
        return next_version("1.2.3", compare(kind, old, new))

    def test_input_schemas(self):
        base = {**schema(["path"], path=self.TEXT, limit=self.LIMIT), "additionalProperties": False}

        def changed(**fields):
            return {**base, **fields}

        def with_limit(limit):
            return changed(properties={"path": self.TEXT, "limit": limit})

        properties = base["properties"]
        cases = {
            "1.2.4": [
                changed(description="Better text"),
                with_limit({**self.LIMIT, "description": "How many"}),
                {
                    **with_limit({"$ref": "#/$defs/limit"}),
                    "$defs": {"limit": self.LIMIT},
                },
            ],
            "1.3.0": [
                changed(properties={**properties, "deep": {"type": "boolean"}}),
                changed(required=[]),
                changed(additionalProperties=True),
                with_limit({"type": "integer"}),
                with_limit({"type": "number", "minimum": 0}),
                with_limit({"anyOf": [self.LIMIT, {"type": "null"}]}),
                with_limit(True),
            ],
            "2.0.0": [
                changed(properties={"path": self.TEXT}),
                changed(required=["path", "limit"]),
                changed(properties={**properties, "x": {}}, required=["path", "x"]),
                with_limit({**self.LIMIT, "maximum": 9}),
                with_limit({**self.LIMIT, "minimum": 2}),
                with_limit({"type": "string"}),
                with_limit({"enum": [1, 2]}),
                with_limit({**self.LIMIT, "multipleOf": 5}),
                with_limit(False),
            ],
        }
        for expected, schemas in cases.items():
            for new in schemas:
                with self.subTest(expected=expected, new=new):
                    old = {"name": "t", "inputSchema": base}
                    self.assertEqual(self.version_after(old, {**old, "inputSchema": new}), expected)

    def test_output_schemas_work_the_other_way_round(self):
        def with_output(output):
            return {"name": "t", "inputSchema": schema(), "outputSchema": output}

        narrow = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
        wide = {"type": "object", "properties": {"n": {"type": "number"}}, "required": ["n"]}
        self.assertEqual(self.version_after(with_output(narrow), with_output(wide)), "2.0.0")
        self.assertEqual(self.version_after(with_output(wide), with_output(narrow)), "1.3.0")

    def test_more_dangerous_tools_are_a_major_change(self):
        def with_hints(**hints):
            return {"name": "t", "inputSchema": schema(), "annotations": hints}

        safe, unsafe = with_hints(readOnlyHint=True), with_hints()
        self.assertEqual(self.version_after(safe, unsafe), "2.0.0")
        self.assertEqual(self.version_after(unsafe, safe), "1.2.4")
        self.assertEqual(self.version_after(with_hints(destructiveHint=False), safe), "1.2.4")

    def test_prompts_and_resources(self):
        old = {"name": "p", "arguments": [{"name": "a", "required": True}, {"name": "b"}]}

        def with_arguments(*arguments):
            return {"name": "p", "arguments": list(arguments)}

        a, b = old["arguments"]
        for expected, new in (
            ("1.2.4", with_arguments({**a, "description": "x"}, b)),
            ("1.3.0", with_arguments(a, b, {"name": "c"})),
            ("1.3.0", with_arguments({"name": "a"}, b)),
            ("2.0.0", with_arguments(a)),
            ("2.0.0", with_arguments(a, {**b, "required": True})),
        ):
            with self.subTest(new=new):
                self.assertEqual(self.version_after(old, new, "prompt"), expected)
        page = {"uri": "a:b", "name": "n", "mimeType": "text/plain"}
        self.assertEqual(
            self.version_after(page, {**page, "mimeType": "text/html"}, "resource"), "2.0.0"
        )


class RegistryCase(ServerCase):
    def registry(self, path=None):
        registry = Registry(path)
        self.addCleanup(registry.close)
        return registry

    def file(self):
        return os.path.join(self.tempdir(), "data", "registry.db")


class Publishing(RegistryCase):
    def test_a_source_is_replaced_as_a_whole(self):
        registry = self.registry()
        changes = []
        registry.on_change(lambda groups: changes.append(sorted(groups)))
        registry.publish("a", [tool("one"), tool("two"), prompt()])
        self.assertEqual([e.key for e in registry.entries("tool")], ["one", "two"])
        registry.publish("a", [tool("two"), tool("three"), prompt()])
        self.assertEqual([e.key for e in registry.entries("tool")], ["three", "two"])
        registry.publish("a", [tool("two"), tool("three"), prompt()])
        registry.withdraw("a")
        registry.withdraw("a")
        self.assertEqual(changes, [["prompts", "tools"], ["tools"], ["prompts", "tools"]])

    def test_a_mistake_changes_nothing(self):
        registry = self.registry()
        registry.publish("a", [tool("one")])
        for bad in ([tool("x"), tool("bad name")], [tool("x"), tool("x")]):
            with self.assertRaises(DefinitionError):
                registry.publish("a", bad)
        self.assertEqual([e.key for e in registry.entries("tool")], ["one"])

    def test_the_first_source_wins_a_name(self):
        registry = self.registry()
        registry.publish("plugin", [tool(description="from the plugin")], priority=10)
        registry.publish("app", [tool(description="from the app")])
        self.assertEqual(registry.get("tool", "search").source, "app")
        self.assertLogged("'search' from plugin is hidden by the one from app", "warning")
        self.assertEqual(registry.status()["hidden"], ["tool/search from plugin"])
        registry.withdraw("app")
        self.assertEqual(registry.get("tool", "search").source, "plugin")
        self.assertEqual(registry.status()["hidden"], [])

    def test_versions_and_history(self):
        registry = self.registry(self.file())
        registry.publish("a", [tool()])
        registry.publish("a", [tool(description="Finds notes")])
        registry.publish("a", [tool(inputSchema=schema(["text"], text={"type": "string"}))])
        entry = registry.get("tool", "search")
        self.assertEqual((entry.revision, entry.version), (3, "2.0.0"))
        self.assertLogged("tool search is now 2.0.0: input: text is new and required")
        history = registry.history("tool", "search")
        self.assertEqual([r.version for r in history], ["2.0.0", "1.0.1", "1.0.0"])
        self.assertEqual([r.live for r in history], [True, False, False])
        self.assertEqual(history[1].changes, ["description changed"])
        for number in range(KEPT_REVISIONS + 5):
            registry.publish("a", [tool(description=str(number))])
        self.assertEqual(len(registry.history("tool", "search")), KEPT_REVISIONS)

    def test_a_tool_that_returns_continues_its_versions(self):
        registry = self.registry()
        registry.publish("a", [tool()])
        registry.publish("a", [])
        registry.publish("a", [tool()])
        self.assertEqual(registry.get("tool", "search").revision, 1)
        registry.withdraw("a")
        registry.publish("a", [tool(description="new")])
        self.assertEqual(registry.get("tool", "search").revision, 2)

    def test_restoring_what_was_stored(self):
        path = self.file()
        registry = self.registry(path)
        stored = Entry("tool", tool().definition, extra={"seconds": 5})
        registry.publish("a", [stored], fingerprint="f1", info={"needs": ["files"]})
        registry.close()
        again = self.registry(path)
        self.assertFalse(again.restore("a", "f2"))
        self.assertFalse(again.restore("b", "f1"))
        self.assertTrue(again.restore("a", "f1"))
        entry = again.get("tool", "search")
        self.assertEqual((entry.version, entry.extra), ("1.0.0", {"seconds": 5}))
        self.assertEqual(again.source("a").info, {"needs": ["files"]})

    def test_publishing_the_same_again_writes_nothing(self):
        path = self.file()
        registry = self.registry(path)
        for _ in range(2):
            registry.publish("a", [tool()], fingerprint="f")
            registry.publish("empty", [])
        observer = sqlite3.connect(path)
        self.addCleanup(observer.close)
        before = observer.execute("PRAGMA data_version").fetchone()
        registry.publish("a", [tool()], fingerprint="f")
        registry.publish("empty", [])
        self.assertEqual(observer.execute("PRAGMA data_version").fetchone(), before)

    def test_switching_off(self):
        path = self.file()
        registry, other = self.registry(path), self.registry(path)
        for each in (registry, other):
            each.publish("a", [tool("one"), tool("two")])
        changes = []
        registry.on_change(changes.append)
        other.set_enabled("tool", "one", False)
        self.assertIsNotNone(registry.get("tool", "one"))
        registry.refresh()  # finds out about the change by another connection
        self.assertIsNone(registry.get("tool", "one"))
        self.assertFalse(registry.is_enabled("tool", "one"))
        self.assertEqual(changes, [{"tools"}])
        registry.set_enabled("tool", "one", True)
        self.assertEqual(len(registry.entries("tool")), 2)

    def test_many_threads(self):
        registry = self.registry(self.file())
        stop = threading.Event()

        def read():
            while not stop.wait(0.0005):
                keys = [entry.key for entry in registry.entries("tool")]
                if keys and (keys != sorted(keys) or len(keys) % 3):
                    raise AssertionError(keys)

        def write(name):
            for number in range(15):
                registry.publish(name, [tool(f"{name}{n}", str(number)) for n in range(3)])

        readers = [in_thread(read) for _ in range(2)]
        for writer in [in_thread(write, name) for name in "abc"]:
            writer()
        stop.set()
        for reader in readers:
            reader()
        self.assertEqual(len(registry.entries("tool")), 9)


class Pages(RegistryCase):
    def test_going_through_a_list_that_changes(self):
        registry = self.registry()
        registry.publish("a", [tool(f"t{n:02}") for n in range(10)])
        first, cursor = registry.page("tool", None, 4)
        self.assertEqual([e.key for e in first], ["t00", "t01", "t02", "t03"])
        registry.publish("a", [tool(f"t{n:02}") for n in range(2, 10)])
        second, cursor = registry.page("tool", cursor, 4)
        self.assertEqual([e.key for e in second], ["t04", "t05", "t06", "t07"])
        third, cursor = registry.page("tool", cursor, 4)
        self.assertEqual([e.key for e in third], ["t08", "t09"])
        self.assertIsNone(cursor)

    def test_unknown_cursors(self):
        registry = self.registry()
        registry.publish("a", [tool("one"), tool("two"), prompt()])
        _, cursor = registry.page("tool", None, 1)
        for kind, bad in (("tool", "%%%"), ("tool", 5), ("tool", ""), ("prompt", cursor)):
            with self.subTest(cursor=bad), self.assertRaises(RpcError) as caught:
                registry.page(kind, bad)
            self.assertEqual(caught.exception.code, -32602)


class Failures(RegistryCase):
    """The registry must never be the reason why a server does not work."""

    def test_only_the_owner_can_read_the_file(self):
        path = self.file()
        self.registry(path).publish("a", [tool()])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_a_damaged_file_is_replaced(self):
        path = self.file()
        self.registry(path).publish("a", [tool()])
        # Once everything is overwritten, once only what follows the header.
        for start, damage in ((0, b"this is not a database" * 100), (100, b"\xff" * 20_000)):
            with open(path, "r+b") as file:
                file.seek(start)
                file.write(damage)
            for ending in ("-wal", "-shm"):
                if os.path.exists(path + ending):
                    os.unlink(path + ending)
            with self.subTest(start=start):
                registry = self.registry(path)
                registry.publish("a", [tool()])
                self.assertTrue(registry.store.persistent)
                self.assertLogged("is damaged", "error")
                self.assertTrue(os.path.exists(path + ".damaged"))
                registry.close()

    def test_a_file_that_cannot_be_used(self):
        folder = self.tempdir()  # a directory where the file should be
        registry = self.registry(folder)
        registry.publish("a", [tool()])
        self.assertEqual(len(registry.entries("tool")), 1)
        self.assertIsNone(registry.status()["file"])
        self.assertLogged("the registry stays in memory", "warning")

    def test_a_file_from_a_newer_version_is_left_alone(self):
        path = self.file()
        self.registry(path).publish("a", [tool()])
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA user_version = 99")
        db.close()
        registry = self.registry(path)
        registry.publish("a", [tool("other")])
        self.assertFalse(registry.store.persistent)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT key FROM definitions").fetchall(), [("search",)])

    def test_a_full_disk_while_running(self):
        path = self.file()
        registry = self.registry(path)
        registry.publish("a", [tool()])
        registry.set_enabled("tool", "gone", False)
        registry.store._db.execute("PRAGMA max_page_count = 1")  # no room to grow
        registry.publish("b", [tool(f"t{n}", "x" * 5000) for n in range(20)])
        self.assertLogged("continues in memory", "error")
        self.assertEqual(len(registry.entries("tool")), 21)
        # What was in the file before is still known.
        self.assertFalse(registry.is_enabled("tool", "gone"))
        self.assertEqual(registry.history("tool", "search")[0].version, "1.0.0")

    def test_a_file_system_without_shared_memory(self):
        connect = sqlite3.connect

        class NoWal(sqlite3.Connection):
            def execute(self, statement, *parameters):
                if "journal_mode" in statement:
                    statement = "PRAGMA journal_mode = DELETE"
                return super().execute(statement, *parameters)

        path = self.file()
        with mock.patch("sqlite3.connect", lambda *a, **k: connect(*a, **{**k, "factory": NoWal})):
            registry = self.registry(path)
            registry.publish("a", [tool()])
        self.assertTrue(registry.store.persistent)
        self.assertFalse(os.path.exists(path + "-wal"))

    def test_processes_that_create_the_file_at_the_same_time(self):
        path = self.file()
        code = f"""
from hallway.registry.registry import Entry, Registry
name = sys.argv[1]
registry = Registry({path!r})
sys.stdin.read()  # wait until all processes are ready
registry.publish(name, [Entry("tool", {{"name": name, "inputSchema": {{"type": "object"}}}})])
print(registry.store.persistent)
"""
        processes = [
            subprocess.Popen(
                [*python_command(code), f"p{n}"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            for n in range(6)
        ]
        for process in processes:
            process.stdin.close()
        for process in processes:
            with process:
                self.assertEqual(process.stdout.read(), "True\n")
        store = Store(path)
        store.open()
        self.addCleanup(store.close)
        for n in range(6):
            self.assertEqual(len(store.history(f"p{n}", "tool", f"p{n}")), 1)


class Listing(RegistryCase):
    """The list methods, as clients see them."""

    def setUp(self):
        super().setUp()
        self.registry_ = self.registry()
        self.registry_.publish(
            "app",
            [
                *(tool(f"t{n:03}", title=f"Tool {n}") for n in range(150)),
                prompt(arguments=[{"name": "who", "required": True}]),
                Entry("resource", {"uri": "notes://today", "name": "today"}),
                Entry("template", {"uriTemplate": "notes://{day}", "name": "a day"}),
            ],
        )
        server = self.server(start=False)
        server.mount(self.registry_)
        for kind in definitions.KINDS:
            listing.install(server, self.registry_, kind)
        server.start()
        self.server_ = server

    def test_all_four_lists(self):
        for protocol in ("modern", "legacy"):
            with self.subTest(protocol=protocol):
                client = self.client(self.server_, protocol=protocol)
                tools = client.list_tools()
                self.assertEqual(len(tools), 150)
                self.assertEqual(tools[7]["title"], "Tool 7")
                self.assertEqual(client.list_prompts()[0]["arguments"][0]["name"], "who")
                self.assertEqual(client.list_resources()[0]["uri"], "notes://today")
                templates = client.list_resource_templates()
                self.assertEqual(templates[0]["uriTemplate"], "notes://{day}")

    def test_caching_hints_and_cursors(self):
        client = self.client(self.server_)
        page = client.request("tools/list", {})
        self.assertEqual(page["cacheScope"], "private")
        self.assertGreater(page["ttlMs"], 0)
        self.assertEqual(len(page["tools"]), 100)
        rest = client.request("tools/list", {"cursor": page["nextCursor"]})
        self.assertEqual(len(rest["tools"]), 50)
        self.assertNotIn("nextCursor", rest)
        with self.assertRaises(RpcError) as caught:
            client.request("tools/list", {"cursor": "nonsense"})
        self.assertEqual(caught.exception.code, -32602)

    def test_an_old_client_gets_old_fields(self):
        client = self.client(self.server_, protocol="2024-11-05")
        self.assertEqual(client.protocol_version, "2024-11-05")
        self.assertNotIn("title", client.list_tools()[0])

    def test_clients_hear_about_changes(self):
        heard = []
        old = self.client(self.server_, protocol="legacy", on_change=lambda *e: heard.append(e))
        client = self.client(self.server_)
        subscription = client.listen(tools=True, prompts=True, resources=True)
        self.registry_.publish("more", [prompt("second")])
        event = subscription.get(timeout=5)
        self.assertIn("prompts/list_changed", str(event))
        self.assertEqual(len(client.list_prompts()), 2)
        old.ping()
        wait_until(lambda: heard, what="the notification")
        self.assertIn("prompts", str(heard))


if __name__ == "__main__":
    unittest.main()
