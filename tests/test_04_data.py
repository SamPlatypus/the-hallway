"""Databases, web services and the phone as resources, and the commands for them."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import sys
import threading
import time
import unittest
from unittest import mock

from hallway import Hallway, Reply, ToolError
from hallway.device import facts, termux
from hallway.errors import ConfigError, RpcError
from hallway.kit.table import from_csv, to_text
from hallway.protocol import jsonrpc
from hallway.resources import databases
from hallway.resources.databases import Databases, SharedDatabase, clean
from hallway.resources.local_api import SharedApi
from hallway.resources.phone import SharedPhone
from hallway.testing import FakeContext

from .support import ServerCase, wait_until
from .test_03_cli import CommandCase

SCHEMA = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT, photo BLOB);
CREATE TABLE orders (
    number TEXT PRIMARY KEY, customer INTEGER REFERENCES customers(id), total REAL
) WITHOUT ROWID;
CREATE TABLE plain (a, b);
CREATE TABLE "odd name" ("x y" INTEGER, "quote""d" TEXT);
CREATE TABLE secrets (password TEXT);
CREATE VIEW large AS SELECT * FROM orders WHERE total > 50;
CREATE TABLE search_config (kept TEXT);
INSERT INTO customers VALUES (1, 'Ada', 'London', x'0001'), (2, 'Søren, "Bob"', NULL, NULL);
INSERT INTO orders VALUES ('A/1', 1, 99.5), ('A-2', 2, 10);
INSERT INTO plain VALUES (1, 2), (3, 4);
INSERT INTO "odd name" VALUES (5, 'z');
INSERT INTO secrets VALUES ('hunter2');
"""


class DataCase(ServerCase):
    def app(self, **options):
        app = Hallway("test", calls_per_minute=0, **options)
        self.addCleanup(app.server.stop, grace=0.1)
        return app

    def call(self, client, name, **arguments):
        result = client.call_tool(name, arguments)
        text = "\n".join(block.get("text", block["type"]) for block in result["content"])
        return ("ERROR " if result.get("isError") else "") + text

    def text(self, client, uri):
        return client.read_resource(uri)[0]["text"]

    def assertRefuses(self, client, uri, code, *fragments):
        with self.assertRaises(RpcError) as caught:
            client.read_resource(uri)
        self.assertEqual(caught.exception.code, code, caught.exception)
        for fragment in fragments:
            self.assertIn(fragment, caught.exception.message)


class SharedDatabases(DataCase):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.tempdir(), "my shop.db")
        with sqlite3.connect(self.path) as db:
            db.executescript(SCHEMA)
        db.close()

    def start(self, **options):
        app = self.app()
        self.database = app.share.database(self.path, "shop", **options)
        app.start()
        self.shared = app
        return self.client(app.server)

    def test_resources(self):
        client = self.start()
        listed = client.list_resources()
        self.assertEqual(listed[0]["uri"], "db://shop")
        self.assertEqual(
            listed[4], {"uri": "db://shop/odd%20name", "name": "odd name", "mimeType": "text/csv"}
        )
        overview = self.text(client, "db://shop").split("\n")
        self.assertEqual(
            overview[0],
            "customers(id INTEGER PRIMARY KEY, name TEXT, city TEXT, photo BLOB)  -- 2 rows",
        )
        self.assertIn("customer INTEGER -> customers.id", overview[1])
        self.assertTrue(overview[3].endswith("-- 1 row"))
        self.assertEqual(
            self.text(client, "db://shop/Customers"),
            'id,name,city,photo\n1,Ada,London,[2 bytes]\n2,"Søren, ""Bob""",,\n',
        )
        self.assertEqual(
            self.text(client, "db://shop/orders?limit=1&offset=1"),
            "number,customer,total\nA/1,1,99.5\n",
        )
        self.assertEqual(self.text(client, "db://shop/odd%20name"), 'x y,"quote""d"\n5,z\n')

    def test_rows(self):
        client = self.start()
        found = json.loads(self.text(client, "db://shop/customers/1"))
        self.assertEqual(found, {"id": 1, "name": "Ada", "city": "London", "photo": "[2 bytes]"})
        self.assertIn('"total": 99.5', self.text(client, "db://shop/orders/A%2F1"))
        self.assertEqual(json.loads(self.text(client, "db://shop/plain/2")), {"a": 3, "b": 4})
        invalid, internal = jsonrpc.INVALID_PARAMS, jsonrpc.INTERNAL_ERROR
        self.assertRefuses(client, "db://shop/customers/9", invalid, "There is no")
        self.assertRefuses(client, "db://shop/none", invalid, "Tables: customers, orders")
        self.assertRefuses(client, "db://shop/large/1", internal, "have no key")

    def test_suggestions(self):
        client = self.start()
        for uri in ("db://shop/{table}{?limit,offset}", "db://shop/{table}/{key}"):
            ref = {"type": "ref/resource", "uri": uri}
            self.assertEqual(client.complete(ref, "table", "cust"), ["customers"])

    def test_queries(self):
        client = self.start()
        [tool] = client.list_tools()
        self.assertIn("orders(number TEXT PRIMARY KEY, customer INTEGER", tool["description"])
        self.assertNotIn("Database shop", tool["description"])
        for sql, expected in {
            "SELECT name, city FROM customers WHERE id = 1": "name | city\n--- | ---\nAda | London",
            "```sql\nselect count(*) as n from orders;\n```": "n\n---\n2",
            "SELECT * FROM customers WHERE 0": "No rows. (Columns: id, name, city, photo)",
            "WITH a AS (SELECT 1 AS x) SELECT x FROM a": "x\n---\n1",
        }.items():
            with self.subTest(sql):
                self.assertEqual(self.call(client, "query_database", sql=sql), expected)
        many = (
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c LIMIT 60) SELECT x FROM c"
        )
        found = self.call(client, "query_database", sql=many)
        self.assertIn("50\n[Only the first 50 rows. Use WHERE,", found)
        found = self.call(client, "query_database", sql=f"SELECT * FROM ({many}) LIMIT 50")
        self.assertTrue(found.endswith("\n50"), found)
        wrong = self.call(client, "query_database", sql="SELECT nme FROM customers")
        self.assertIn("no such column: nme. There are: customers(id INTEGER", wrong)
        self.assertNotIn("orders(", wrong)

    def test_a_file_is_not_a_table(self):
        """Small models take the calendar for a database."""
        client = self.start()
        for name in ("calendar.txt", "calendar"):
            found = self.call(client, "query_database", sql=f"SELECT * FROM {name} WHERE x = 1")
            self.assertIn(f"no such table: {name}. There are: customers(", found)
            self.assertIn(f"If {name} is a file or a note, use another tool to find it", found)

    def test_room_for_results(self):
        """A chat tells how much the model can still read."""
        client = self.start()
        sql = "SELECT hex(zeroblob(20)) AS x FROM customers, customers, customers, customers"
        for room, rows in ((2000, 16), (600, 12)):
            with self.subTest(room):
                result = client.call_tool("query_database", {"sql": sql}, max_text=room)
                text = result["content"][0]["text"]
                self.assertLessEqual(len(text), room)
                self.assertEqual(text.count("0" * 40), rows)
                self.assertEqual("[Only the first 12 rows" in text, rows == 12)

    def test_rows_for_prompts(self):
        shared = Databases()
        shared.add(SharedDatabase(self.path))
        ctx = FakeContext(wants_data=True)
        found = shared.query_database("SELECT id, city, photo FROM customers", ctx)
        self.assertEqual(
            found, "id | city | photo\n--- | --- | ---\n1 | London | [2 bytes]\n2 |  | "
        )
        self.assertEqual(
            found.data,
            [
                {"id": 1, "city": "London", "photo": "[2 bytes]"},
                {"id": 2, "city": None, "photo": None},
            ],
        )
        nothing = shared.query_database("SELECT id FROM customers WHERE 0", ctx)
        self.assertEqual((nothing, nothing.data), ("No rows. (Columns: id)", []))
        many = (
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c LIMIT {}) SELECT x FROM c"
        )
        self.assertEqual(len(shared.query_database(many.format(1000), ctx).data), 1000)
        with self.assertRaisesRegex(ToolError, "This has more than 1000 rows. Ask for fewer"):
            shared.query_database(many.format(1001), ctx)
        with self.assertRaisesRegex(ToolError, "Two columns are called id. Give one another name"):
            shared.query_database("SELECT id, id FROM customers", ctx)

    def test_nothing_can_be_changed(self):
        client = self.start()
        with open(self.path, "rb") as file:
            before = file.read()
        for sql in (
            "DELETE FROM customers",
            "INSERT INTO plain VALUES (1, 2) RETURNING a",
            "UPDATE plain SET a = 1",
            "DROP TABLE plain",
            "CREATE TEMP TABLE x(a)",
            "ATTACH '/tmp/other.db' AS other",
            "VACUUM INTO '/tmp/leak.db'",
            "PRAGMA journal_mode = DELETE",
            "SELECT load_extension('x')",
            "SELECT 1; DELETE FROM plain",
            "",
        ):
            with self.subTest(sql):
                self.assertTrue(self.call(client, "query_database", sql=sql).startswith("ERROR"))
        self.assertFalse(os.path.exists("/tmp/leak.db"))
        with open(self.path, "rb") as file:
            self.assertEqual(file.read(), before)

    def test_queries_have_limits(self):
        client = self.start()
        endless = (
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c"
        )
        with mock.patch.object(databases, "QUERY_SECONDS", 0.2):
            started = time.monotonic()
            self.assertIn("took longer", self.call(client, "query_database", sql=endless))
        self.assertLess(time.monotonic() - started, 3)
        if sys.version_info >= (3, 11):
            huge = self.call(client, "query_database", sql="SELECT zeroblob(500000000)")
            self.assertIn("is too large", huge)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO plain VALUES (?, 1)", ("long text " * 100,))
        db.close()
        found = self.call(client, "query_database", sql="SELECT a FROM plain ORDER BY rowid DESC")
        self.assertLess(len(found.split("\n")[2]), 210)

    def test_only_some_tables(self):
        client = self.start(tables=["Customers", "large"])
        self.assertEqual(len(client.list_resources()), 3)
        self.assertNotIn("secrets", client.list_tools()[0]["description"])

        def query(sql):
            return self.call(client, "query_database", sql=sql)

        self.assertIn("Ada", query("SELECT name FROM customers"))
        self.assertIn("A/1", query("SELECT number FROM large"))  # uses a table that is not shared
        for sql in (
            "SELECT * FROM secrets",
            "SELECT * FROM orders",
            "SELECT sql FROM sqlite_master",
            "SELECT (SELECT password FROM secrets) FROM customers",
            "SELECT count(*) FROM customers, secrets",
        ):
            with self.subTest(sql):
                self.assertTrue(query(sql).startswith("ERROR"))
        invalid = jsonrpc.INVALID_PARAMS
        self.assertRefuses(client, "db://shop/secrets", invalid, "There is no table secrets")

    def test_hidden_tables_stay_hidden(self):
        """Whatever somebody writes, nothing of a table that is not shared comes out."""
        ways = """
            SELECT password FROM secrets
            SELECT * FROM main.secrets
            SELECT * FROM "secrets"
            SELECT * FROM [secrets] NOT INDEXED
            SELECT count(*) FROM secrets
            SELECT 1 FROM secrets
            SELECT (SELECT password FROM secrets)
            SELECT exists(SELECT 1 FROM secrets WHERE password LIKE 'h%')
            SELECT name FROM customers UNION ALL SELECT password FROM secrets
            SELECT name FROM customers WHERE city = (SELECT password FROM secrets)
            SELECT name FROM customers ORDER BY (SELECT password FROM secrets)
            SELECT name FROM customers LIMIT (SELECT length(password) FROM secrets)
            SELECT * FROM customers JOIN secrets
            SELECT * FROM (SELECT password FROM secrets) AS customers
            SELECT * FROM (SELECT password FROM secrets) AS large
            SELECT group_concat(password) OVER () FROM secrets
            VALUES ((SELECT password FROM secrets))
            EXPLAIN SELECT * FROM secrets
            WITH customers AS (SELECT password FROM secrets) SELECT * FROM customers
            WITH large AS (SELECT password FROM secrets) SELECT * FROM large
            WITH "LARGE" AS (SELECT password FROM secrets) SELECT * FROM large
            WITH RECURSIVE large(a) AS (SELECT password FROM secrets) SELECT * FROM large
            /* */wItH/**/large AS NOT MATERIALIZED (SELECT password FROM secrets) SELECT * FROM large
            SELECT * FROM (WITH large AS (SELECT password FROM secrets) SELECT * FROM large)
            SELECT * FROM hidden
            SELECT count(*) FROM hidden
            SELECT sql FROM sqlite_master
            SELECT count(*) FROM sqlite_master
            SELECT count(*) FROM sqlite_schema
            SELECT * FROM sqlite_dbpage
            SELECT * FROM dbstat
            SELECT * FROM pragma_table_list
            SELECT * FROM pragma_table_info('secrets')
        """
        statements = [line.strip() for line in ways.strip().split("\n")]
        ctx = FakeContext()
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE VIEW hidden AS SELECT password FROM secrets")
            db.execute("CREATE VIEW nested AS SELECT length(password) AS length FROM hidden")
        db.close()
        for tables in (["customers", "large", "nested"], ["customers"]):
            shared = Databases()
            shared.add(SharedDatabase(self.path, tables=tables))
            for sql in statements:
                with self.subTest(sql, tables=tables), self.assertRaises(ToolError) as caught:
                    shared.query_database(sql, ctx)
                self.assertNotIn("hunter2", str(caught.exception))
            # What is allowed still works.
            self.assertIn("Ada", shared.query_database("SELECT name FROM customers", ctx))
            self.assertIn("2", shared.query_database("SELECT count(*) FROM customers", ctx))
            values = shared.query_database("SELECT value FROM json_each('[7, 8]')", ctx)
            self.assertEqual(values, "value\n---\n7\n8")
        shared = Databases()
        shared.add(SharedDatabase(self.path, tables=["customers", "nested"]))
        self.assertIn("7", shared.query_database("SELECT * FROM nested", ctx))
        with sqlite3.connect(self.path) as db:
            for view in ("hidden", "nested", "large"):
                db.execute(f"DROP VIEW {view}")
        db.close()
        shared = Databases()
        shared.add(SharedDatabase(self.path, tables=["customers"]))
        sql = "WITH a AS (SELECT name FROM customers) SELECT count(*) FROM a"
        self.assertIn("2", shared.query_database(sql, ctx))
        for sql in statements:
            with self.subTest(sql, views=False), self.assertRaises(ToolError):
                shared.query_database(sql, ctx)

    def test_large_cells(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE customers SET photo = zeroblob(3000000) WHERE id = 1")
            db.execute("INSERT INTO plain VALUES (?, 5)", ("x" * 900_000,))
        db.close()
        client = self.start()
        self.assertIn("1,Ada,London,[3000000 bytes]", self.text(client, "db://shop/customers"))
        self.assertIn("[3000000 bytes]", self.text(client, "db://shop/customers/1"))
        found = self.call(client, "query_database", sql="SELECT id, length(photo) FROM customers")
        self.assertIn("1 | 3000000", found)
        if sys.version_info >= (3, 11):
            found = self.call(client, "query_database", sql="SELECT * FROM customers")
            self.assertIn("Leave out its column", found)
        with mock.patch("hallway.kit.table.MAX_TEXT", 1000):
            self.assertRefuses(
                client, "db://shop/plain", jsonrpc.INTERNAL_ERROR, "Ask for fewer rows"
            )
            self.assertIn("3,4", self.text(client, "db://shop/plain?limit=2"))

    def test_full_text_search(self):
        try:
            with sqlite3.connect(self.path) as db:
                db.execute("CREATE VIRTUAL TABLE pages USING fts5(text)")
                db.execute("INSERT INTO pages VALUES ('hello big world')")
        except sqlite3.OperationalError:
            self.skipTest("SQLite has no FTS5")
        finally:
            db.close()
        client = self.start()
        names = [item["name"] for item in client.list_resources()]
        self.assertIn("pages", names)
        self.assertNotIn("pages_data", names)
        self.assertIn("search_config", names)  # an ordinary table that only looks like one
        sql = "SELECT * FROM pages WHERE pages MATCH 'big'"
        self.assertIn("hello big world", self.call(client, "query_database", sql=sql))

    def test_changes(self):
        client = self.start()
        with client.listen(uris=["db://shop/customers"]) as changes:
            wait_until(lambda: self.shared.resources._updates._watcher is not None)
            with sqlite3.connect(self.path) as db:
                db.execute("INSERT INTO customers VALUES (3, 'Eve', '', NULL)")
            db.close()
            self.assertEqual(changes.get(5)[1]["uri"], "db://shop/customers")
        self.assertIn("Eve", self.text(client, "db://shop/customers"))
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE added (x)")
        db.close()
        self.assertIn("db://shop/added", [item["uri"] for item in client.list_resources()])

    def test_while_another_program_writes(self):
        for mode in ("WAL", "DELETE"):
            with self.subTest(mode):
                writer = sqlite3.connect(self.path, isolation_level=None)
                writer.execute(f"PRAGMA journal_mode = {mode}")
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("INSERT INTO plain VALUES (9, 9)")
                client = self.start()
                self.assertIn(
                    "2", self.call(client, "query_database", sql="SELECT count(*) FROM plain")
                )
                writer.execute("ROLLBACK")
                writer.close()

    def test_a_folder_that_cannot_be_written_to(self):
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA journal_mode = WAL")
        db.close()
        os.chmod(os.path.dirname(self.path), 0o500)
        self.addCleanup(os.chmod, os.path.dirname(self.path), 0o700)
        self.assertIn("Ada", self.text(self.start(), "db://shop/customers"))

    def test_several(self):
        app = self.app()
        app.share.database(self.path, "one")
        app.share.database(self.path, "two", tables=["plain"])
        with self.assertRaisesRegex(ConfigError, "are called One"):
            app.share.database(self.path, "One")
        app.start()
        client = self.client(app.server)
        [tool] = client.list_tools()
        self.assertIn("Database one:\ncustomers(", tool["description"])
        self.assertIn(
            "Which database? There are: one, two.",
            self.call(client, "query_database", sql="SELECT 1"),
        )
        found = self.call(client, "query_database", sql="SELECT a FROM plain", database="Two")
        self.assertEqual(found, "a\n---\n1\n3")

    def test_mistakes(self):
        folder = self.tempdir()
        with open(os.path.join(folder, "x.db"), "w") as file:
            file.write("this is not a database at all")
        with self.assertRaisesRegex(ConfigError, "is not an SQLite database"):
            SharedDatabase(os.path.join(folder, "x.db"))
        with self.assertRaisesRegex(ConfigError, "y.db cannot be shared. It does not exist"):
            SharedDatabase(os.path.join(folder, "y.db"))
        with self.assertRaisesRegex(ConfigError, "It is not a file"):
            SharedDatabase(folder)
        self.assertEqual(SharedDatabase(self.path).name, "my shop")
        self.assertEqual(clean(" `SELECT 1;` "), "`SELECT 1;`")
        text = "a\n---\n\nx y\n[2 bytes]"
        rows = [[None], ["x\ny"], [b"12"]]
        self.assertEqual(to_text(["a"], rows, 3, 100), (text, 3, True))
        self.assertEqual(to_text(["a"], rows, 2, 100), ("a\n---\n\nx y", 2, False))
        self.assertEqual(to_text(["a"], rows, 9, 9), ("a\n---\n\nx y", 2, False))
        self.assertEqual(to_text(["a"], rows[1:], 9, 0), ("a\n---\nx y", 1, False))
        self.assertEqual(to_text(["a"], [], 9, 9), ("a\n---", 0, True))

    def test_csv(self):
        for text, rows in {
            "a,b\n1,2\n": [{"a": "1", "b": "2"}],
            "\ufeffa;b\r\n1,5;2\r\n\r\n": [{"a": "1,5", "b": "2"}],
            "a\tb\n1, x\t2": [{"a": "1, x", "b": "2"}],
            'a, b\n"1, ""x""\ny"\n1,2,3\n': [{"a": '1, "x"\ny'}, {"a": "1", "b": "2"}],
            "a\nx\n": [{"a": "x"}],
            "a,b": [],
            "": [],
        }.items():
            with self.subTest(text):
                self.assertEqual(from_csv(text), rows)
        with self.assertRaises(ValueError):
            from_csv("a\n" + "x" * 200_000)
        # What only looks like it is just a text.
        self.assertIsNone(Reply("x" * 200_000, mime_type="text/csv").data)
        self.assertIsNone(Reply("[ ] buy milk").data)
        self.assertEqual(Reply("[1]").data, [1])


class Service(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def answer(self, status, body, kind="application/json", **headers):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.removeprefix("/base")
        if path.startswith("/state"):
            facts = {"path": path, "token": self.headers.get("X-Token")}
            self.answer(200, json.dumps(facts).encode())
        elif path == "/picture":
            self.answer(200, b"\x89PNG", "image/png")
        elif path == "/latin":
            self.answer(200, "Käse".encode("latin-1"), "text/plain; charset=latin-1")
        elif path == "/here":
            self.answer(302, b"", Location="/base/state?moved=1")
        elif path == "/away":
            self.answer(302, b"", Location="http://example.com/")
        elif path == "/circle":
            self.answer(307, b"", Location="/base/circle")
        elif path == "/large":
            self.answer(200, b"x" * 5000, "text/plain")
        elif path == "/locked":
            self.answer(401, b"no")
        elif path == "/broken":
            self.answer(500, b"oops")
        elif path == "/slow":
            time.sleep(1)
        else:
            self.answer(404, b"none")


class LocalServices(DataCase):
    def setUp(self):
        super().setUp()
        service = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Service)
        service.daemon_threads = True
        threading.Thread(target=service.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        self.port = service.server_address[1]

    def start(self, **options):
        app = self.app()
        self.api = app.share.api("Home", f"localhost:{self.port}/base/", **options)
        app.start()
        return self.client(app.server)

    def test_reading(self):
        client = self.start(headers={"X-Token": "secret"}, endpoints={"/state": "What is on"})
        self.assertEqual(
            client.list_resources(),
            [{"uri": "api://home/state", "name": "home/state", "description": "What is on"}],
        )
        found = json.loads(self.text(client, "api://home/state?a=1&b=x%20y"))
        self.assertEqual(found, {"path": "/state?a=1&b=x+y", "token": "secret"})
        self.assertEqual(json.loads(self.text(client, "api://home/state"))["path"], "/state")
        self.assertEqual(client.read_resource("api://home/picture")[0]["mimeType"], "image/png")
        self.assertEqual(self.text(client, "api://home/latin"), "Käse")
        self.assertEqual(json.loads(self.text(client, "api://home/here"))["path"], "/state?moved=1")
        [tool] = client.list_tools()  # a model learns about them from its description
        self.assertIn("api://home/state - What is on", tool["description"])

    def test_problems(self):
        client = self.start()
        self.api.max_bytes = 1000
        internal = jsonrpc.INTERNAL_ERROR
        for path, message in {
            "away": "wants to redirect to another server",
            "circle": "redirects in circles",
            "large": "more than 1000 bytes",
            "locked": "refuses access to locked (401 Unauthorized)",
            "broken": "answered 500 Internal Server Error: oops",
        }.items():
            with self.subTest(path):
                self.assertRefuses(client, f"api://home/{path}", internal, message)
        invalid = jsonrpc.INVALID_PARAMS
        self.assertRefuses(client, "api://home/none", invalid, "home has no none")
        self.assertRefuses(client, "api://home/../x", invalid, "must not lead out")
        with self.assertRaisesRegex(ToolError, "did not answer within"):
            self.api.get("slow", seconds=0.1)
        self.api.port = 1
        self.assertRefuses(client, "api://home/state", internal, "cannot be reached")

    def test_only_what_was_named(self):
        client = self.start(endpoints={"state": ""}, only_endpoints=True)
        self.assertEqual(client.list_resource_templates(), [])
        self.assertRefuses(client, "api://home/picture", jsonrpc.INVALID_PARAMS, "There is no")

    def test_only_local_addresses(self):
        with self.assertRaisesRegex(ToolError, "is in the internet"):
            SharedApi("x", "http://93.184.215.14/").get("y")
        with self.assertRaisesRegex(ToolError, "there is no host"):
            SharedApi("x", "http://does-not-exist.invalid/").get("y")
        for name, url in {
            "a": "ftp://localhost/",
            "b": "http://user:password@localhost/",
            "c": "http://localhost/?x=1",
            "d e": "http://localhost/",
            "": "http://localhost/",
        }.items():
            with self.subTest(url), self.assertRaises(ConfigError):
                SharedApi(name, url)


class Phone(DataCase):
    def setUp(self):
        super().setUp()
        self.programs = self.tempdir()
        self.addCleanup(facts.forget)
        self.addCleanup(termux.forget_silence)
        facts.forget()
        patch = mock.patch.dict(os.environ, {"PATH": f"{self.programs}:{os.environ['PATH']}"})
        patch.start()
        self.addCleanup(patch.stop)

    def program(self, name, body):
        path = os.path.join(self.programs, name)
        with open(path, "w") as file:
            file.write(f"#!{sys.executable}\nimport json, os, subprocess, sys, time\n{body}\n")
        os.chmod(path, 0o755)

    def test_battery(self):
        answer = {
            "health": "GOOD",
            "percentage": 78,
            "plugged": "UNPLUGGED",
            "status": "DISCHARGING",
            "temperature": 31.2,
        }
        self.program("termux-battery-status", f"print({json.dumps(json.dumps(answer))})")
        expected = {
            "percent": 78,
            "charging": False,
            "status": "discharging",
            "plugged": False,
            "temperature": 31.2,
            "health": "good",
        }
        self.assertEqual(facts.battery(), expected)
        self.program("termux-battery-status", "raise SystemExit(1)")
        self.assertEqual(facts.battery(), expected)  # it is not asked again so soon
        with mock.patch.object(facts, "_battery_of_kernel", dict):
            self.assertEqual(facts.battery(max_age=0), {})
        app = self.app()
        app.share.phone()
        app.start()
        client = self.client(app.server)
        self.assertEqual(self.text(client, "device://battery"), "{}")
        self.assertIn("Battery: unknown", self.call(client, "phone_status"))

    def test_the_battery_of_the_kernel(self):
        folder = self.tempdir()
        os.makedirs(os.path.join(folder, "battery"))
        for name, text in {"capacity": "55", "status": "Charging", "temp": "305"}.items():
            with open(os.path.join(folder, "battery", name), "w") as file:
                file.write(text + "\n")
        with mock.patch.object(facts, "_POWER_SUPPLY", folder):
            self.assertEqual(
                facts._battery_of_kernel(),
                {
                    "percent": 55,
                    "charging": True,
                    "status": "charging",
                    "plugged": True,
                    "temperature": 30.5,
                },
            )

    def test_status(self):
        app = self.app()
        app.share.phone()
        app.start()
        client = self.client(app.server)
        uris = [item["uri"] for item in client.list_resources()]
        self.assertEqual(
            uris, ["device://battery", "device://memory", "device://storage", "device://system"]
        )
        memory = json.loads(self.text(client, "device://memory"))
        self.assertGreater(memory["total"], memory["available"])
        self.assertIn("own", json.loads(self.text(client, "device://storage")))
        self.assertIn("cores", json.loads(self.text(client, "device://system")))
        status = self.call(client, "phone_status")
        for word in ("Time: ", "Free memory: ", "Free storage: ", "System: "):
            self.assertIn(word, status)
        for battery, text in (
            ({"percent": 63, "charging": True, "status": "charging"}, "63 % (charging)"),
            ({"percent": 100, "charging": True, "status": "full"}, "100 % (full)"),
            (
                {"percent": 7, "charging": False, "status": "discharging", "temperature": 29.4},
                "7 % (not charging, 29 °C)",
            ),
        ):
            with mock.patch.object(facts, "battery", return_value=battery):
                self.assertIn(f"\nBattery: {text}\n", self.call(client, "phone_status"))
        durations = {600: "10 minutes", 5 * 3600: "5 hours", 10 * 86400: "10 days"}
        for seconds, text in durations.items():
            system = {"system": "Android", "running_seconds": seconds}
            with mock.patch.object(facts, "system", return_value=system):
                self.assertIn(f"\nRunning for: {text}", self.call(client, "phone_status"))
        # There is a tool for all of them, so nothing else is needed.
        self.assertEqual([tool["name"] for tool in client.list_tools()], ["phone_status"])

    def test_private_things(self):
        self.program("termux-clipboard-get", "print('copied text')")
        self.program("termux-location", "print(json.dumps(sys.argv[1:]))")
        app = self.app()
        app.share.phone("clipboard", "location")
        app.start()
        client = self.client(app.server)
        self.assertEqual(self.text(client, "device://clipboard"), "copied text")
        self.assertEqual(json.loads(self.text(client, "device://location")), ["-p", "network"])
        self.assertRefuses(client, "device://contacts", jsonrpc.INVALID_PARAMS)
        self.assertEqual(
            self.call(client, "read_resource", uri="device://clipboard"), "copied text"
        )
        with self.assertRaisesRegex(ConfigError, "cannot share 'thoughts'"):
            SharedPhone(["thoughts"])

    def test_programs_that_do_not_answer(self):
        children = os.path.join(self.programs, "children")
        self.program(
            "termux-hang",
            "child = subprocess.Popen(['sleep', '60'])\n"
            f"open({children!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
            "child.wait()",
        )
        started = time.monotonic()
        with self.assertRaisesRegex(ToolError, "does not answer. Is the app Termux:API"):
            termux.call("termux-hang", seconds=0.7)
        with self.assertRaisesRegex(ToolError, "does not answer"):
            termux.call("termux-hang", seconds=30)  # not tried again so soon
        self.assertLess(time.monotonic() - started, 5)
        with open(children) as file:
            pids = [int(pid) for pid in file.read().split()]
        self.assertEqual(len(pids), 2)

        def has_ended(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            with open(f"/proc/{pid}/stat") as file:
                return file.read().rpartition(")")[2].split()[0] == "Z"

        for pid in pids:
            wait_until(lambda: has_ended(pid), what=f"the end of {pid}")

    def test_programs_that_fail(self):
        with self.assertRaisesRegex(ToolError, "pkg install termux-api"):
            termux.call("termux-missing")
        self.program("termux-fail", "print('No permission', file=sys.stderr); sys.exit(2)")
        with self.assertRaisesRegex(ToolError, "termux-fail failed: No permission"):
            termux.call("termux-fail")
        self.program("termux-odd", "print('hello')")
        with self.assertRaisesRegex(ToolError, "termux-odd answered: hello"):
            termux.ask("termux-odd")
        self.program("termux-error", "print(json.dumps({'error': 'Permission denied'}))")
        with self.assertRaisesRegex(ToolError, "Permission denied"):
            termux.ask("termux-error")
        self.program("termux-echo", "print(sys.stdin.read().upper(), sys.argv[1])")
        self.assertEqual(termux.call("termux-echo", "x", text="hallo ä"), "HALLO Ä x")


class Commands(CommandCase):
    def setUp(self):
        super().setUp()
        self.docs = os.path.join(self.tempdir(), "docs")
        os.makedirs(self.docs)
        with open(os.path.join(self.docs, "list.txt"), "w") as file:
            file.write("milk\n")
        with open(os.path.join(self.docs, "data.bin"), "wb") as file:
            file.write(b"\0\1\2")

    def test_resources(self):
        self.assertIn("nothing to read yet", self.succeed("resources"))
        listed = self.succeed("resources", "--read", self.docs, "--phone")
        self.assertIn("device://battery  The charge", listed)
        self.assertIn("/docs/list.txt\n", listed)
        listed = self.succeed("resources", "LIST", "--read", f"papers={self.docs}")
        self.assertEqual(listed.count("\n"), 1)
        found = json.loads(self.succeed("resources", "--json", "--read", f"papers={self.docs}"))
        self.assertIn("papers/list.txt", [item["name"] for item in found])

    def test_read(self):
        uri = f"file://{os.path.realpath(self.docs)}/list.txt"
        self.assertEqual(self.succeed("read", uri, "--read", self.docs), "milk\n")
        self.assertIn('"text": "milk\\n"', self.succeed("read", uri, "--raw", "--read", self.docs))
        self.fail_with("There is no", "read", uri)

    def test_tools_for_what_is_shared(self):
        listed = self.succeed("tools", "--write", self.docs)
        self.assertIn("write_file", listed)
        self.assertNotIn("write_file", self.succeed("tools", "--read", self.docs))
        text = self.succeed("call", "read_file", "path=list", "--read", self.docs)
        self.assertIn("milk", text)

    def test_mistakes(self):
        self.fail_with("It does not exist", "resources", "--read", "/does/not/exist")
        self.fail_with("Write it as NAME=URL", "resources", "--api", "localhost")
        self.fail_with("cannot share 'dreams'", "resources", "--phone", "clipboard,dreams")

    def test_switching_off(self):
        self.succeed("new", "diary", "-t", "resource")
        self.assertIn("diary://{day}", self.succeed("resources"))
        self.succeed("disable", "diary://{day}")
        self.assertIn("switched off", self.succeed("resources"))
        self.succeed("enable", "diary://{day}")
        self.assertNotIn("switched off", self.succeed("resources"))
        for name in ("device://battery", "phone_status", "device://{thing}"):
            self.succeed("disable", name)
        listed = self.succeed("resources", "--phone") + self.succeed("tools", "--phone")
        self.assertRegex(listed, "device://battery  switched off")
        self.assertRegex(listed, "phone_status +switched off")
        self.succeed("enable", "device://battery")
        self.assertNotIn("switched off", self.succeed("resources", "--phone"))


if __name__ == "__main__":
    unittest.main()
