"""Shared folders: as resources, and with tools."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import unittest
from unittest import mock

from hallway import Hallway
from hallway.errors import ConfigError, NotFound, RpcError, ToolError
from hallway.kit import mime
from hallway.kit.text import fit, fold
from hallway.protocol import jsonrpc
from hallway.protocol.uri import from_path
from hallway.registry.registry import make_cursor
from hallway.resources import files
from hallway.resources.files import SharedFolder
from hallway.resources.search import split

from .support import ServerCase, in_thread, wait_until

IS_ROOT = os.geteuid() == 0


class FilesCase(ServerCase):
    def setUp(self):
        super().setUp()
        self.base = os.path.realpath(self.tempdir())
        self.notes = os.path.join(self.base, "notes")
        self.work = os.path.join(self.base, "Work")
        self.write("notes/shopping list.md", "# Shop\nmilk\nbread\n")
        self.write(
            "notes/dentist.md", "Appointment with Dr. Müller on 12 May at 9:30\nBring card\n"
        )
        self.write("notes/lists/übung.txt", "eins\nzwei\n")
        self.write("notes/.git/config", "secret")
        self.write("notes/photo.png", b"\x89PNG\0")
        self.write("Work/todo.txt", "Call the dentist about the bill\n")
        self.write("outside.txt", "private")

    def write(self, path, content):
        full = os.path.join(self.base, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        data = content if isinstance(content, bytes) else content.encode()
        with open(full, "wb") as file:
            file.write(data)
        return full

    def content(self, path):
        with open(os.path.join(self.base, path), "rb") as file:
            return file.read()

    def start(self, **options):
        app = Hallway("test", home=os.path.join(self.base, "home"), calls_per_minute=0, **options)
        self.addCleanup(app.server.stop, grace=0.1)
        app.share.folder(self.notes, write=True)
        app.share.folder(self.work, "work", description="Things for my job")
        app.start()
        return app

    def call(self, name, **arguments):
        result = self.client_.call_tool(name, arguments)
        text = "\n".join(block.get("text", block["type"]) for block in result["content"])
        return ("ERROR " if result.get("isError") else "") + text


class AsResources(FilesCase):
    def setUp(self):
        super().setUp()
        os.symlink(os.path.join(self.base, "outside.txt"), os.path.join(self.notes, "leak.txt"))
        os.symlink("dentist.md", os.path.join(self.notes, "link.md"))
        os.symlink("/etc", os.path.join(self.notes, "etc"))
        self.app = self.start()
        self.client_ = self.client(self.app.server)

    def read(self, path):
        [item] = self.client_.read_resource(from_path(self.notes) + path)
        return item

    def assertRefuses(self, path, *fragments, code=jsonrpc.INVALID_PARAMS):
        with self.assertRaises(RpcError) as caught:
            self.read(path)
        self.assertEqual(caught.exception.code, code, caught.exception)
        for fragment in fragments:
            self.assertIn(fragment, caught.exception.message)

    def test_listing(self):
        listed = self.client_.list_resources()
        self.assertEqual(
            [item["name"] for item in listed],
            [
                "work",
                "notes",
                "work/todo.txt",
                "notes/dentist.md",
                "notes/link.md",
                "notes/lists/übung.txt",
                "notes/photo.png",
                "notes/shopping list.md",
            ],
        )
        self.assertEqual(listed[0]["mimeType"], "inode/directory")
        self.assertEqual(listed[0]["description"], "Things for my job")
        dentist = listed[3]
        self.assertEqual(dentist["uri"], from_path(self.notes) + "/dentist.md")
        self.assertEqual((dentist["mimeType"], dentist["size"]), ("text/markdown", 58))
        self.assertRegex(dentist["annotations"]["lastModified"], r"^\d{4}-\d\d-\d\dT[\d:]{8}Z$")

    def test_reading(self):
        self.assertEqual(self.read("/dentist.md")["text"][:11], "Appointment")
        self.assertEqual(self.read("/shopping list.md")["mimeType"], "text/markdown")
        self.assertEqual(self.read("/lists/%C3%BCbung.txt")["text"], "eins\nzwei\n")
        self.assertEqual(self.read("/photo.png")["blob"], "iVBORwA=")
        self.assertEqual(self.read("/link.md")["uri"], from_path(self.notes) + "/dentist.md")
        self.assertEqual(self.read("/shopping%20list.md?start=2&lines=1")["text"], "milk\n")
        self.assertEqual(self.read("/shopping%20list.md?start=3")["text"], "bread\n")
        self.assertRefuses("/dentist.md?start=9", "has only 2 lines", code=jsonrpc.INTERNAL_ERROR)

    def test_folders(self):
        for path in ("", "/", "/lists/.."):
            if path.endswith(".."):
                self.assertRefuses(path, "must not lead out")
                continue
            item = self.read(path)
            self.assertEqual(item["mimeType"], "inode/directory")
            lines = item["text"].split("\n")
            self.assertEqual(lines[0], "lists/")
            self.assertRegex(lines[1], r"^dentist\.md  58 bytes  \d{4}-\d\d-\d\d$")
            self.assertEqual(len(lines), 5)
        self.write("notes/empty/.hidden", "")
        self.assertEqual(self.read("/empty")["text"], "[nothing]")

    def test_nothing_else_can_be_reached(self):
        self.assertRefuses("/leak.txt", "is not in the folder notes")
        self.assertRefuses("/etc/passwd", "is not in the folder notes")
        self.assertRefuses("/.git/config", "is hidden")
        self.assertRefuses("/../outside.txt", "must not lead out")
        self.assertRefuses("/%2e%2e/outside.txt", "must not lead out")
        self.assertRefuses("//etc/passwd", "must not lead out")
        self.assertRefuses("/none.txt", "There is no notes/none.txt")
        self.assertRefuses("/dentist.md/x", "There is no notes/dentist.md/x")
        with self.assertRaises(RpcError):
            self.client_.read_resource(from_path(self.base) + "/outside.txt")
        with self.assertRaises(RpcError):
            self.client_.read_resource("file:///etc/passwd")

    def test_short_names(self):
        def read(name):
            [item] = self.client_.read_resource(name)
            return item

        dentist = from_path(self.notes) + "/dentist.md"
        for name in ("notes/dentist.md", "Notes/dentist.md", f"{self.notes}/dentist.md"):
            with self.subTest(name):
                self.assertEqual(read(name)["uri"], dentist)
        self.assertEqual(read("notes")["mimeType"], "inode/directory")
        self.assertEqual(read("notes/lists/übung.txt")["text"], "eins\nzwei\n")
        self.assertEqual(self.app.resources.address("notes/dentist.md"), dentist)
        self.assertEqual(self.app.resources.address("device://battery"), "device://battery")
        for name, problem in (
            ("notes/none.txt", "There is no notes/none.txt"),
            ("none.txt", "The path must begin with notes or work"),
            ("notes/../work/todo.txt", "There is no notes/../work/todo.txt"),
            ("notes/leak.txt", "is not in the folder notes"),
            ("notes/.git/config", "is hidden"),
            ("/etc/passwd", "is not in the folder notes"),  # there is a link to /etc
            ("/usr/x", "There is no usr/x. The path must begin with"),
        ):
            with self.subTest(name), self.assertRaisesRegex(RpcError, problem):
                read(name)

    def test_only_files(self):
        os.mkfifo(os.path.join(self.notes, "pipe"))
        self.assertRefuses("/pipe", "is not a file", code=jsonrpc.INTERNAL_ERROR)
        self.assertNotIn("notes/pipe", [r["name"] for r in self.client_.list_resources()])

    @unittest.skipIf(IS_ROOT, "root may read everything")
    def test_no_permission(self):
        os.chmod(self.write("notes/closed.txt", "x"), 0)
        self.assertRefuses("/closed.txt", "has no right", code=jsonrpc.INTERNAL_ERROR)

    def test_strange_names(self):
        path = os.fsencode(self.notes) + b"/bad\xff.txt"
        try:
            with open(path, "w") as file:
                file.write("odd")
        except OSError:
            self.skipTest("this file system does not allow it")
        [found] = [r for r in self.client_.list_resources() if "bad" in r["uri"]]
        self.assertTrue(found["uri"].endswith("/bad%FF.txt"))
        self.assertEqual(self.read("/bad%FF.txt")["text"], "odd")

    def test_large_files(self):
        self.write("notes/big.log", "".join(f"line {n}\n" for n in range(1, 500_001)))
        self.assertRefuses("/big.log", "5.89 MB", "?start=1&lines=500", code=jsonrpc.INTERNAL_ERROR)
        self.assertEqual(self.read("/big.log?start=499999")["text"], "line 499999\nline 500000\n")

    def test_many_files(self):
        for number in range(250):
            self.write(f"notes/many/{number % 7}/{number:03}.txt", "")
        with mock.patch.object(files, "MAX_LISTED", 230):
            names = [item["name"] for item in self.client_.list_resources()]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(sum(name.startswith("notes/many/") for name in names), 227)
        template = from_path(self.notes) + "/{+path}{?start,lines}"
        for after in ([0, "../../../etc"], [0, "/etc/a"], ["a", 1], [1], "many", 7, [10**9, ""]):
            with self.subTest(after):  # a client may send anything
                cursor = make_cursor("index", json.dumps([template, after]))
                page = self.client_.request("resources/list", {"cursor": cursor})
                for item in page["resources"]:
                    self.assertTrue(item["uri"].startswith(from_path(self.notes)))

    def test_suggestions(self):
        ref = {"type": "ref/resource", "uri": from_path(self.notes) + "/{+path}{?start,lines}"}
        self.assertEqual(self.client_.complete(ref, "path", "ubu"), ["lists/übung.txt"])
        self.assertEqual(self.client_.complete(ref, "path", "shop"), ["shopping list.md"])

    def test_changes(self):
        path = from_path(self.notes)
        with self.client_.listen(uris=[f"{path}/dentist.md", f"{path}/lists"]) as changes:
            wait_until(lambda: self.app.resources._updates._watcher is not None)
            self.write("notes/dentist.md", "moved to June")
            self.assertEqual(changes.get(5)[1]["uri"], f"{path}/dentist.md")
            self.write("notes/lists/new.txt", "x")
            self.assertEqual(changes.get(5)[1]["uri"], f"{path}/lists")


class WithTools(FilesCase):
    def setUp(self):
        super().setUp()
        self.app = self.start()
        self.client_ = self.client(self.app.server)

    def test_what_models_are_told(self):
        found = {tool["name"]: tool for tool in self.client_.list_tools()}
        self.assertEqual(set(found), {"list_files", "read_file", "search_files", "write_file"})
        self.assertIn("Folders: notes, work.", found["list_files"]["description"])
        self.assertIn("Possible in: notes.", found["write_file"]["description"])
        self.assertTrue(found["read_file"]["annotations"]["readOnlyHint"])
        self.assertTrue(found["write_file"]["annotations"]["destructiveHint"])

    def test_listing(self):
        self.assertEqual(
            self.call("list_files"), "notes/  may be changed\nwork/  Things for my job"
        )
        expected = self.call("list_files", folder="notes")
        self.assertIn("In notes:\nlists/\ndentist.md  58 bytes", expected)
        for folder in ("Notes/", "/notes", self.notes, from_path(self.notes), " 'notes' "):
            with self.subTest(folder):
                self.assertEqual(self.call("list_files", folder=folder), expected)
        self.assertIn("In notes/lists:", self.call("list_files", folder="lists"))
        self.assertIn("begin with notes or work", self.call("list_files", folder="music"))
        os.utime(os.path.join(self.work, "todo.txt"), (2e9, 2e9))
        self.assertRegex(
            self.call("list_files", newest_first=True), r"^work/todo\.txt  32 bytes  2033"
        )

    def test_reading(self):
        self.assertEqual(self.call("read_file", path="notes/lists/übung.txt"), "eins\nzwei\n")
        # Models leave out folders and endings, or write the full path.
        labelled = "[notes/shopping list.md]\n# Shop\nmilk\nbread\n"
        for path in (
            "shopping list",
            "notes/shopping list",
            "work/Shopping List.md",
            "/home/shopping list.md",
            os.path.join(self.notes, "shopping list.md"),
            from_path(self.notes) + "/shopping%20list.md",
        ):
            with self.subTest(path):
                self.assertEqual(self.call("read_file", path=path).removeprefix("["), labelled[1:])
        self.assertIn("Did you mean notes/dentist.md?", self.call("read_file", path="denist.md"))
        self.assertEqual(self.call("read_file", path="notes/photo.png"), "image")
        self.assertIn("is a folder with", self.call("read_file", path="notes"))
        for path in ("notes/.git/config", "../outside.txt", "/etc/passwd", "~/.ssh/id_rsa"):
            with self.subTest(path):
                self.assertTrue(self.call("read_file", path=path).startswith("ERROR"))
        self.write("Work/a.pdf", b"%PDF")
        self.assertIn("is not a text (application/pdf", self.call("read_file", path="a.pdf"))

    def test_another_ending(self):
        """A small model rather asks its user than tries again. So there is no need to."""
        self.assertEqual(
            self.call("read_file", path="notes/shopping list.txt"),
            "[notes/shopping list.md]\n# Shop\nmilk\nbread\n",
        )
        self.assertEqual(
            self.call("read_file", path="todo.md"),
            "[work/todo.txt]\nCall the dentist about the bill\n",
        )
        # If there are several, or the name exists somewhere, it is not that clear.
        self.write("notes/todo.org", "x")
        self.assertRegex(
            self.call("read_file", path="todo.md"), r"Did you mean \S+/todo\.\w+ or \S+/todo\.\w+\?"
        )
        self.write("Work/lists/todo.md", "exactly this")
        self.assertIn("exactly this", self.call("read_file", path="notes/todo.md"))

    def test_where_a_file_is(self):
        """For a program that opens it itself."""
        files_ = self.app.share._files
        path = os.path.join(self.notes, "shopping list.md")
        for name in ("notes/shopping list.md", "shopping list", "Shopping List.txt", path):
            with self.subTest(name):
                self.assertEqual(files_.locate(name), path)
        for name in ("notes/.git/config", "/etc/passwd", "../outside.txt", "lost.txt"):
            with self.subTest(name), self.assertRaises(ToolError):
                files_.locate(name)
        for name in ("notes/shopping list.md", path):
            self.assertEqual(files_.locate(name, exact=True), path)
        for name in ("notes/shopping list", "work/shopping list.md", "Read notes/shopping list.md"):
            with self.subTest(name), self.assertRaises(ToolError):
                files_.locate(name, exact=True)

    def test_a_long_file(self):
        self.write("Work/big.log", "".join(f"line {n}\n" for n in range(1, 5001)))
        text = self.call("read_file", path="work/big.log")
        self.assertLess(len(text), 17_000)
        start = int(text.rpartition("start=")[2].rstrip(".]"))
        more = self.call("read_file", path="work/big.log", start=start)
        self.assertTrue(more.startswith(f"line {start}\n"))
        self.write("Work/one line.txt", "x" * 50_000 + "\nlast")
        text = self.call("read_file", path="work/one line.txt")
        self.assertIn("[The end of this line was left out.]", text)
        self.assertIn("start=2", text)

    def test_searching(self):
        first = self.call("search_files", text="dentist").split("\n")
        self.assertRegex(first[0], r"^notes/dentist\.md  \(\d{4}-")
        self.assertIn("  1: Call the dentist about the bill", first)
        found = self.call("search_files", text="the note about Dr. MULLER")
        self.assertIn("  1: Appointment with Dr. Müller", found)
        self.assertIn("No file contains all", found)
        self.assertNotIn("todo", self.call("search_files", text="dentist", folder="notes"))
        self.assertEqual(self.call("search_files", text="zebra"), "No file contains zebra.")
        self.assertIn("ERROR", self.call("search_files", text=" ?! "))
        self.assertNotIn("config", self.call("search_files", text="secret"))
        self.write("Work/long.txt", "a " * 1000 + "needle " + "b " * 1000)
        self.assertRegex(self.call("search_files", text="needle"), r"1: ….* needle .*…$")

    def test_a_single_short_file_is_shown_at_once(self):
        """A small model would not think of reading it."""
        found = self.call("search_files", text="bread")
        self.assertRegex(
            found,
            r"^notes/shopping list\.md  \(\d{4}-\d\d-\d\d\)\nAll of its text:\n# Shop\nmilk\nbread$",
        )
        # The lines are still what a prompt or another tool gets.
        reply = self.client_.call_tool("search_files", {"text": "bread"})
        self.assertNotIn("structuredContent", reply)
        self.write("Work/more.txt", "bread again")
        self.assertNotIn("All of its text", self.call("search_files", text="bread"))

    def test_words_with_hyphens(self):
        self.write("Work/net.md", "The Wi-Fi password is 1234\n\nnothing else")
        for text in ("wifi", "wi-fi", "WiFi password"):
            with self.subTest(text):
                self.assertIn("work/net.md", self.call("search_files", text=text))
        for name, text in (
            ("todo", "to-do"),
            ("to do", "todo"),
            ("shopping_list", "shopping-list"),
        ):
            with self.subTest(name, text=text):
                self.write(f"Work/{name}.txt", "x")
                self.assertIn(f"work/{name}.txt", self.call("search_files", text=text))

    def test_files_that_do_not_exist(self):
        """Whatever is close to the name is suggested, or else all that there is."""
        for path, hint in (
            ("trip to dentist.txt", "Did you mean notes/dentist.md?"),
            ("the shop list.txt", "Did you mean notes/shopping list.md?"),
            ("calendar.txt", "There are only: notes/dentist.md, notes/lists/übung.txt"),
        ):
            with self.subTest(path):
                self.assertIn(hint, self.call("read_file", path=path))
        for number in range(12):
            self.write(f"Work/{number}.txt", "x")
        found = self.call("read_file", path="calendar.txt")
        self.assertTrue(found.endswith("notes or work. Use search_files to find it"), found)

    def test_a_file_where_a_folder_belongs(self):
        """Models mix them up, but it is clear what they want."""
        self.assertEqual(
            self.call("list_files", folder="work/todo.txt"), "Call the dentist about the bill\n"
        )

    def test_room_for_results(self):
        """A chat tells how much the model can still read."""
        self.write("Work/big.log", "".join(f"line {n}\n" for n in range(1, 5001)))
        for name, arguments, end in (
            ("read_file", {"path": "work/big.log"}, r"Continue with start=\d+"),
            ("search_files", {"text": "line 77 the"}, None),
            ("list_files", {"folder": "work"}, None),
        ):
            with self.subTest(name):
                result = self.client_.call_tool(name, arguments, max_text=1000)
                text = result["content"][0]["text"]
                self.assertLessEqual(len(text), 1000)
                if end is not None:
                    self.assertGreater(len(text), 600)
                    self.assertRegex(text[-120:], end)

    def test_writing(self):
        self.assertEqual(
            self.call("write_file", path="notes/new", text="one\ntwo"),
            "Created notes/new.txt with 2 lines.",
        )
        self.assertIn("exists already", self.call("write_file", path="notes/new", text="x"))
        self.assertEqual(self.content("notes/new.txt"), b"one\ntwo")
        self.assertEqual(
            self.call("write_file", path="notes/new", text="three\n", mode="append"),
            "Added 1 line to notes/new.txt.",
        )
        self.assertEqual(self.content("notes/new.txt"), b"one\ntwo\nthree\n")
        text = self.call("write_file", path="notes/new.txt", text="four", mode="replace")
        kept = text.partition("kept in ")[2].rstrip(".")
        with open(kept, encoding="utf-8") as file:
            self.assertEqual(file.read(), "one\ntwo\nthree\n")
        self.assertEqual(self.content("notes/new.txt"), b"four")
        # The ending was a guess of the model. A new file may have any.
        self.assertEqual(
            self.call("write_file", path="notes/new.md", text="four\n", mode="append"),
            "Added 1 line to notes/new.txt.",
        )
        self.assertEqual(
            self.call("write_file", path="notes/new.md", text="x"),
            "Created notes/new.md with 1 line.",
        )
        self.assertEqual(self.content("notes/new.txt"), b"four\nfour\n")
        self.call("write_file", path="notes/deep/er/x.md", text="ä")
        self.assertEqual(self.content("notes/deep/er/x.md"), "ä".encode())
        self.assertEqual([n for n in os.listdir(self.notes) if n.endswith(".new")], [])

    def test_several_at_once(self):
        def add(number):
            files_ = self.app.share._files
            files_.write_file("notes/log.txt", f"{number}\n", "append")

        self.call("write_file", path="notes/log.txt", text="")
        for finish in [in_thread(add, number) for number in range(20)]:
            finish()
        lines = self.content("notes/log.txt").decode().split()
        self.assertEqual(sorted(map(int, lines)), list(range(20)))
        kept = [
            self.call("write_file", path="notes/log.txt", text=text, mode="replace")
            for text in ("a", "b", "c")
        ]
        paths = {text.partition("kept in ")[2].rstrip(".") for text in kept}
        self.assertEqual(len(paths), 3)  # within one second

    def test_a_program_stays_one(self):
        path = os.path.join(self.notes, "backup.sh")
        self.write("notes/backup.sh", "echo 1\n")
        os.chmod(path, 0o750)
        self.call("write_file", path="notes/backup.sh", text="echo 2\n", mode="append")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o750)
        self.assertEqual(self.content("notes/backup.sh"), b"echo 1\necho 2\n")

    def test_what_must_not_be_written(self):
        for path, message in {
            "work/x.txt": "work may only be read",
            "notes": "needs the name of a file",
            "notes/lists": "is a folder",
            "notes/.bashrc": "is hidden",
            "notes/../x.txt": "There is no x.txt",
            "/etc/x": "There is no etc/x",
        }.items():
            with self.subTest(path):
                self.assertIn(message, self.call("write_file", path=path, text="x"))
        for mode in ("append", "replace"):
            found = self.call("write_file", path="notes/photo.png", text="x", mode=mode)
            self.assertIn("is not a text", found)
        self.assertEqual(self.content("notes/photo.png"), b"\x89PNG\0")
        # A file with the same name in another folder is not the one that was meant.
        self.write("notes/lists/todo.txt", "keep")
        self.call("write_file", path="notes/todo.txt", text="x", mode="replace")
        self.assertEqual(self.content("notes/lists/todo.txt"), b"keep")

    def test_without_a_temporary_file(self):
        real = os.replace

        def refuse(source, target):
            raise PermissionError(1, "not permitted")

        with mock.patch.object(os, "replace", refuse):
            self.call("write_file", path="notes/a.txt", text="x")
        self.assertIs(os.replace, real)
        self.assertEqual(self.content("notes/a.txt"), b"x")
        self.assertEqual([n for n in os.listdir(self.notes) if ".new" in n], [])

    def test_old_versions_are_not_kept_for_ever(self):
        keep = os.path.join(self.base, "home", "data", "_app", "replaced files")
        os.makedirs(keep)
        for number in range(60):
            with open(os.path.join(keep, f"2020-01-01 00-00-{number:02} a.txt"), "w") as file:
                file.write("x")
        self.call("write_file", path="notes/dentist.md", text="x", mode="replace")
        self.assertEqual(len(os.listdir(keep)), 50)


class LittleRoom(FilesCase):
    """A model with a small memory gets less at once, but can still get everything."""

    def setUp(self):
        super().setUp()
        for number in range(60):
            self.write(f"notes/many/a note with number {number:02}.txt", f"The number {number}\n")
        self.lines = [f"{number}: something to read" for number in range(1, 401)]
        self.write("notes/long.txt", "\n".join(self.lines))
        database = os.path.join(self.base, "numbers.db")
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE numbers (number INTEGER, word TEXT)")
            db.executemany(
                "INSERT INTO numbers VALUES (?, 'some words')", [(number,) for number in range(99)]
            )
        db.close()
        self.app = self.start(max_text=1500)
        self.app.share.database(database)
        self.app.resource("number://{number}", index=lambda: range(200))(lambda number: number)
        self.client_ = self.client(self.app.server)

    def test_the_end_says_how_to_go_on(self):
        for name, arguments, ending in (
            ("list_files", {"folder": "notes/many"}, "more. Use search_files to find one of them."),
            ("list_files", {"newest_first": True}, "older files."),
            ("read_file", {"path": "notes/many"}, "more. Use search_files to find one of them."),
            ("read_file", {"path": "notes/long.txt"}, "Continue with start=46."),
            ("search_files", {"text": "number"}, "more. Use more words to find fewer."),
            ("list_resources", {}, "more. Search for words to find fewer."),
            (
                "query_database",
                {"sql": "SELECT *, word, word, word FROM numbers"},
                "rows. Use WHERE, LIMIT or count(*).",
            ),
        ):
            with self.subTest(name, **arguments):
                text = self.call(name, **arguments)
                self.assertLess(len(text), 1500)
                self.assertGreater(len(text), 500)
                self.assertTrue(text.endswith(ending + "]"), text[-100:])

    def test_a_file_piece_by_piece(self):
        found = []
        start = 1
        while start:
            text = self.call("read_file", path="notes/long.txt", start=start)
            text, _, rest = text.partition("\n[There is more. Continue with start=")
            found += text.strip().split("\n")
            start = int(rest.rstrip(".]") or 0)
        self.assertEqual(found, self.lines)


class AroundTheServer(FilesCase):
    """A shared folder that contains the folder of the server itself."""

    def setUp(self):
        super().setUp()
        self.write("home/plugins/spy.py", "secret = 1\n")
        self.write("home/token", "secret\n")
        self.write("home/data/diary/today.txt", "secret\n")
        self.write("more/plugins/other.py", "secret = 2\n")
        self.write("more/notes.txt", "nothing\n")
        for name, target in (("way.txt", "home/token"), ("way", "home/plugins")):
            os.symlink(os.path.join(self.base, target), os.path.join(self.base, name))
        os.symlink(
            os.path.join(self.base, "home/plugins/new.py"), os.path.join(self.base, "new.txt")
        )
        self.app = Hallway(
            "test",
            home=os.path.join(self.base, "home"),
            plugins=[os.path.join(self.base, "more/plugins")],
            calls_per_minute=0,
        )
        self.addCleanup(self.app.server.stop, grace=0.1)

    def test_it_stays_closed(self):
        self.app.share.folder(self.base, "all", write=True)
        self.app.start()
        self.client_ = self.client(self.app.server)
        listed = [found["name"] for found in self.client_.list_resources()]
        self.assertIn("all/more/notes.txt", listed)
        shown = self.call("list_files") + self.call("list_files", folder="more")
        shown += self.call("list_files", newest_first=True) + " ".join(listed)
        for name in ("home", "plugins", "way", "new.txt", "token", "spy", "other.py"):
            self.assertNotIn(name, shown)
        self.assertNotIn("home", self.call("search_files", text="secret"))
        paths = "home home/token home/plugins/spy.py home/data/diary/today.txt home/new.txt"
        paths += " home/plugins more/plugins/other.py way.txt way/spy.py way new.txt new"
        for path in paths.split():
            with self.subTest(path):
                self.assertIn("ERROR", self.call("read_file", path=path))
                with self.assertRaises(RpcError):
                    self.client_.read_resource(from_path(os.path.join(self.base, path)))
                for mode in ("new", "append", "replace"):
                    self.assertIn("ERROR", self.call("write_file", path=path, text="x", mode=mode))
        self.assertIn("ERROR", self.call("write_file", path="home/plugins/x.py", text="x"))
        self.assertFalse(os.path.exists(os.path.join(self.base, "home/plugins/x.py")))
        self.assertFalse(os.path.exists(os.path.join(self.base, "home/plugins/new.py")))
        self.assertEqual(self.content("home/plugins/spy.py"), b"secret = 1\n")
        # What is next to it can be used.
        self.assertIn("nothing", self.call("read_file", path="more/notes.txt"))
        self.assertIn("Created", self.call("write_file", path="homework.txt", text="x"))

    def test_capital_letters(self):
        """They make no difference on the shared storage of Android."""
        folder = SharedFolder(self.base, closed=[os.path.join(self.base, "home")])
        for path in ("HOME/token", "Home", "home/x"):
            with self.assertRaisesRegex(NotFound, "belongs to the server itself"):
                folder.locate(path)
        folder.locate("homes/x")

    def test_the_folder_itself(self):
        share = self.app.share.folder
        for path in ("home", "home/plugins", "way", "home/new", "more/plugins"):
            for write in (False, True):
                with self.assertRaisesRegex(ConfigError, "belongs to the server itself"):
                    share(os.path.join(self.base, path), write=write)
        self.assertEqual(self.app.share.folders, [])
        # Whatever plugins have stored may be shared by name.
        share(os.path.join(self.base, "home/data/diary"), write=True)
        self.app.start()
        self.client_ = self.client(self.app.server)
        self.assertIn("secret", self.call("read_file", path="diary/today.txt"))

    def test_a_link_to_nothing(self):
        """It must not become a way to create a file somewhere else."""
        target = os.path.join(self.base, "outside", "new.txt")
        os.makedirs(os.path.dirname(target))
        os.symlink(target, os.path.join(self.notes, "idea.txt"))
        self.app.share.folder(self.notes, write=True)
        self.app.start()
        self.client_ = self.client(self.app.server)
        for path in ("notes/idea", "notes/idea.txt"):
            with mock.patch("hallway.resources.file_tools.os.replace", side_effect=PermissionError):
                self.assertIn("ERROR", self.call("write_file", path=path, text="x"))
        self.assertFalse(os.path.exists(target))


class Details(ServerCase):
    def test_folders(self):
        with self.assertRaisesRegex(ConfigError, "/exist cannot be shared. It does not exist"):
            SharedFolder("/does/not/exist")
        with self.assertRaisesRegex(ConfigError, "It is not a folder"):
            SharedFolder(__file__)
        with self.assertRaisesRegex(ConfigError, "new cannot be created. Not a directory"):
            SharedFolder(f"{__file__}/new", write=True)
        app = Hallway("test")
        path = self.tempdir()
        app.share.folder(path, "a")
        with self.assertRaisesRegex(ConfigError, "are called A"):
            app.share.folder(path, "A")
        new = os.path.join(path, "new")
        self.assertEqual(app.share.folder(new, write=True).name, "new")
        self.assertTrue(os.path.isdir(new))
        self.assertEqual([folder.name for folder in app.share.folders], ["a", "new"])

    def test_several_names_for_the_same_folder(self):
        """As on Android: /sdcard is /storage/emulated/0."""
        base = os.path.realpath(self.tempdir())
        os.makedirs(os.path.join(base, "storage", "0"))
        os.symlink(os.path.join(base, "storage", "0"), os.path.join(base, "sdcard"))
        with open(os.path.join(base, "sdcard", "a.txt"), "w") as file:
            file.write("hello")
        app = Hallway("test", calls_per_minute=0)
        app.share.folder(os.path.join(base, "sdcard"), "phone")
        app.start()
        self.addCleanup(app.stop)
        client = self.client(app.server)
        [_, listed] = client.list_resources()
        self.assertEqual(listed["uri"], f"file://{base}/storage/0/a.txt")
        for path in ("storage/0/a.txt", "sdcard/a.txt"):
            result = client.call_tool("read_file", {"path": os.path.join(base, path)})
            self.assertIn("hello", result["content"][0]["text"])

    def test_walking_on(self):
        base = self.tempdir()
        for name in ("a/1", "a/2", "a-b/1", "a.txt", "b/c/d", "b/c.txt", "z"):
            os.makedirs(os.path.dirname(os.path.join(base, name)), exist_ok=True)
            with open(os.path.join(base, name), "w"):
                pass
        folder = SharedFolder(base)
        everything = [folder.relative(path) for path, _ in folder.walk()]
        self.assertEqual(len(everything), 7)
        for index, name in enumerate(everything):
            rest = [folder.relative(path) for path, _ in folder.walk(name)]
            self.assertEqual(rest, everything[index + 1 :], name)
        self.assertEqual(folder.relative(next(folder.walk(path="b"))[0]), "b/c/d")

    def test_kinds_of_text(self):
        self.assertEqual(mime.decode("ä\n".encode()), "ä\n")
        self.assertEqual(mime.decode(b"\xef\xbb\xbfa"), "a")
        self.assertEqual(mime.decode("ä".encode("utf-16")), "ä")
        self.assertEqual(mime.decode("Käse".encode("cp1252")), "Käse")
        self.assertIsNone(mime.decode(b"a\0b"))
        self.assertIsNone(mime.decode(bytes(range(1, 256))))
        self.assertEqual(mime.decode("aä".encode()[:2], partial=True), "a")
        self.assertEqual(mime.by_name("A.JPG"), "image/jpeg")
        self.assertIsNone(mime.by_name("Makefile"))
        self.assertTrue(mime.is_text("application/ld+json; charset=utf-8"))
        self.assertFalse(mime.is_text("application/pdf"))

    def test_parts_of_a_text(self):
        def part(text, start, count=None, room=100):
            found = files.read_lines(io.BytesIO(text.encode()), "x", start, count, room)
            return found.text, found.following, found.is_cut

        self.assertEqual(part("a\nb\nc", 1), ("a\nb\nc", None, False))
        self.assertEqual(part("a\nb\nc", 2, 1), ("b\n", 3, False))
        self.assertEqual(part("a\nb\nc", 3, 1), ("c", None, False))
        self.assertEqual(part("aaaa\nbbbb\ncccc\n", 1, None, 11), ("aaaa\nbbbb\n", 3, False))
        self.assertEqual(part("a" * 20 + "\nb", 1, None, 5), ("aaaaa", 2, True))
        self.assertEqual(part("ä" * 20 + "\nb", 1, None, 5), ("ää", 2, True))
        self.assertEqual(part("", 1), ("", None, False))
        with self.assertRaises(ToolError):
            part("a\n", 5)

    def test_what_fits(self):
        self.assertEqual(fit(["a", "b"], 5, 100, "more"), "a\nb")
        self.assertEqual(fit(["a", "b", "c"], 2, 100, "more"), "a\nb\n[1 more]")
        self.assertEqual(fit(["a", "b", "c"], 5, 4, "more"), "a\nb\n[1 more]")
        self.assertEqual(fit(["long", "b"], 5, 1, "more"), "long\n[1 more]")
        self.assertEqual(fit([], 5, 1, "more"), "")

    def test_words(self):
        self.assertEqual(fold("ÀÉÎ Straße İ"), "aei strasse i")
        self.assertEqual(
            split("Where are my shopping lists?"), ["where", "are", "shopping", "list"]
        )
        self.assertEqual(split("12/2026"), ["12", "2026"])
        self.assertEqual(split("at"), ["at"])
        self.assertEqual(split("東京"), ["東京"])

    def test_sizes(self):
        sizes = {0: "0 bytes", 999: "999 bytes", 1500: "1.5 KB", 2.5e6: "2.5 MB", 3e10: "30 GB"}
        for size, text in sizes.items():
            self.assertEqual(files.size_text(size), text)

    def test_hidden_or_missing(self):
        folder = SharedFolder(self.tempdir())
        for path in ("../x", "/etc/passwd", ".x/y", "a/.b"):
            with self.subTest(path), self.assertRaises(NotFound):
                folder.locate(path)


if __name__ == "__main__":
    unittest.main()
