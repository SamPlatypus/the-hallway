"""Folders of a phone: names that work everywhere, and what is allowed where."""

from __future__ import annotations

import errno
import os
import sys
import unittest
from unittest import mock

import hallway
from hallway import Hallway, Image, SandboxLimits
from hallway.device import facts, paths
from hallway.device.paths import (
    expand_path,
    folders_behind,
    is_place,
    is_shared,
    name_of,
    places,
    private_folder,
    shorten,
    why_not,
)
from hallway.errors import ConfigError, NotFound, RpcError, ToolError
from hallway.home import Home
from hallway.resources.files import SharedFolder, explain
from hallway.sandbox.needs import Needs
from hallway.sandbox.pool import Sandbox

from .support import ServerCase, wait_until
from .test_03_cli import CommandCase

IS_ROOT = os.geteuid() == 0


class PhoneCase(ServerCase):
    """With folders like those of a phone, in a temporary directory."""

    has_card = True
    is_set_up = True

    def setUp(self):
        super().setUp()
        self.root = os.path.realpath(self.tempdir())
        self.user = self.folder("data/com.termux/files/home")
        self.shared = self.folder("storage/emulated/0")
        for name in ("Documents", "Download", "DCIM/Camera", "Pictures", "Music", "Movies"):
            self.folder(f"storage/emulated/0/{name}")
        self.folder("storage/self")
        self.link(self.shared, "storage/self/primary")
        self.link(f"{self.root}/storage/self/primary", "sdcard")
        self.card = f"{self.root}/storage/1234-5678"
        if self.has_card:
            self.folder("storage/1234-5678/Android/data/com.termux/files")
        if self.is_set_up:
            self.set_up_storage()
        patches = [
            mock.patch.object(paths, "_STORAGE", f"{self.root}/storage"),
            mock.patch.object(paths, "is_android", return_value=True),
            mock.patch.object(facts, "is_android", return_value=True),
            mock.patch("hallway.home.is_android", return_value=True),
            mock.patch("hallway.sandbox.plugins.is_android", return_value=True),
            mock.patch.dict(os.environ, self.variables()),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def variables(self):
        return {
            "HOME": self.user,
            "EXTERNAL_STORAGE": f"{self.root}/sdcard",
            "TERMUX_VERSION": "0.118.3",
            "HALLWAY_HOME": "",
        }

    def folder(self, path):
        full = os.path.join(self.root, path)
        os.makedirs(full, exist_ok=True)
        return full

    def link(self, target, path):
        os.symlink(target, os.path.join(self.root, path))

    def set_up_storage(self):
        """What termux-setup-storage does."""
        links = {"shared": "", "documents": "Documents", "downloads": "Download", "dcim": "DCIM"}
        folder = os.path.join(self.user, "storage")
        os.mkdir(folder)
        for name, path in links.items():
            os.symlink(os.path.join(self.shared, path).rstrip("/"), os.path.join(folder, name))
        if self.has_card:
            own = f"{self.card}/Android/data/com.termux/files"
            os.symlink(own, os.path.join(folder, "external-1"))

    def write(self, path, text="hello"):
        with open(expand_path(path), "w", encoding="utf-8") as file:
            file.write(text)
        return expand_path(path)


class Places(PhoneCase):
    def test_names(self):
        for path, expected in {
            "documents:": f"{self.shared}/Documents",
            "documents:letters/2024": f"{self.shared}/Documents/letters/2024",
            "documents:/letters/": f"{self.shared}/Documents/letters",
            "Documents:a b.txt": f"{self.shared}/Documents/a b.txt",
            "downloads:": f"{self.shared}/Download",
            "download:x": f"{self.shared}/Download/x",
            "camera:": f"{self.shared}/DCIM",
            "photos:Camera": f"{self.shared}/DCIM/Camera",
            "pictures:": f"{self.shared}/Pictures",
            "music:": f"{self.shared}/Music",
            "movies:": f"{self.shared}/Movies",
            "videos:": f"{self.shared}/Movies",
            "recordings:": f"{self.shared}/Recordings",
            "shared:": self.shared,
            "sdcard:Android": f"{self.shared}/Android",
            "card:": self.card,
            "card:DCIM": f"{self.card}/DCIM",
        }.items():
            with self.subTest(path):
                self.assertEqual(expand_path(path), expected)
                self.assertTrue(is_place(path))

    def test_everything_else(self):
        for path in ("/a/b", "a/b", "a:b", "notes:x", "documents", "10:30.txt", "music://y", ""):
            with self.subTest(path):
                self.assertEqual(expand_path(path), path)
                self.assertFalse(is_place(path))
        self.assertEqual(expand_path("~/x"), f"{self.user}/x")
        self.assertEqual(expand_path("file:///sdcard/a%20b.txt"), "/sdcard/a b.txt")
        for path in ("documents:../x", "shared:a/../../x"):
            with self.subTest(path), self.assertRaisesRegex(NotFound, "must not contain .."):
                expand_path(path)
        with self.assertRaisesRegex(NotFound, "not a file on this device"):
            expand_path("file://server/x")

    def test_addresses_of_other_apps(self):
        files = "content://com.android.externalstorage.documents"
        downloads = "content://com.android.providers.downloads.documents"
        for address, expected in {
            f"{files}/tree/primary%3ADocuments": f"{self.shared}/Documents",
            f"{files}/document/primary%3ADocuments%2Fa%20b.txt": f"{self.shared}/Documents/a b.txt",
            f"{files}/tree/primary%3Aa/document/primary%3Aa%2Fb": f"{self.shared}/a/b",
            f"{files}/tree/primary%3A": self.shared,
            f"{files}/document/home%3Ax.txt": f"{self.shared}/Documents/x.txt",
            f"{files}/document/1234-5678%3Ax.txt": f"{self.card}/x.txt",
            f"{downloads}/document/raw%3A%2Fstorage%2Femulated%2F0%2FDownload%2Fx.pdf": (
                "/storage/emulated/0/Download/x.pdf"
            ),
        }.items():
            with self.subTest(address):
                self.assertEqual(expand_path(address), expected)
        for address in (
            f"{downloads}/document/msf%3A1234",
            f"{files}/document/primary%3A..%2F..%2Fx",
            f"{files}/document/..%2F1-2%3Ax",
            "content://media/external/file/12",
        ):
            with self.subTest(address), self.assertRaisesRegex(NotFound, "does not say where"):
                expand_path(address)

    def test_names_for_people(self):
        for path, expected in {
            f"{self.shared}/Documents/letters": "documents:letters",
            f"{self.shared}/Documents": "documents:",
            f"{self.shared}/DCIM/Camera/1.jpg": "camera:Camera/1.jpg",
            f"{self.shared}/Podcasts": "shared:Podcasts",
            f"{self.card}/x": "card:x",
            f"{self.user}/.hallway": "~/.hallway",
            self.user: "~",
            f"{self.user}2": f"{self.user}2",
            "/etc/x": "/etc/x",
        }.items():
            with self.subTest(path):
                self.assertEqual(shorten(path), expected)
                self.assertEqual(expand_path(expected), path)

    def test_what_to_call_a_folder(self):
        for path, expected in {
            "documents:": "documents",
            "camera:": "camera",
            "documents:letters": "letters",
            "shared:": "shared",
            self.shared: "shared",
            f"{self.root}/sdcard": "shared",
            self.card: "card",
            f"{self.shared}/Documents/": "Documents",
            "~/notes": "notes",
        }.items():
            with self.subTest(path):
                self.assertEqual(name_of(path), expected)

    def test_a_folder_of_links(self):
        self.assertEqual(folders_behind(f"{self.user}/storage"), [self.shared, self.card])
        self.assertEqual(folders_behind(f"{self.user}/notes"), [f"{self.user}/notes"])
        self.write("documents:a.txt")
        folder = SharedFolder("~/storage")
        self.assertEqual(folder.path, self.shared)
        self.assertEqual([folder.label(p) for p, _ in folder.walk()], ["storage/Documents/a.txt"])

    def test_storage(self):
        self.assertEqual(sorted(facts.storage()), ["card", "own", "shared"])

    def test_where_things_are(self):
        self.assertTrue(is_shared(f"{self.shared}/Documents"))
        self.assertTrue(is_shared(f"{self.user}/storage/shared/x"))
        self.assertTrue(is_shared(self.card))
        self.assertTrue(is_shared("/mnt/x"))
        self.assertFalse(is_shared(self.user))


class WithoutSetup(PhoneCase):
    """Before anybody ran termux-setup-storage."""

    has_card = False
    is_set_up = False

    def test_places(self):
        self.assertEqual(expand_path("documents:"), f"{self.shared}/Documents")
        self.assertNotIn("card", places())
        with self.assertRaisesRegex(NotFound, "no memory card"):
            expand_path("card:x")

    def test_another_user_of_the_phone(self):
        other = self.folder("storage/emulated/10")
        os.unlink(f"{self.root}/storage/self/primary")
        self.link(other, "storage/self/primary")
        self.assertEqual(expand_path("documents:"), f"{other}/Documents")

    def test_nothing_known(self):
        with mock.patch.dict(os.environ, EXTERNAL_STORAGE="/does/not/exist"):
            if not os.path.isdir("/sdcard"):
                self.assertEqual(expand_path("shared:"), self.shared)

    def test_a_card_that_termux_knows_nothing_about(self):
        self.folder("storage/ABCD-1234")
        self.assertEqual(expand_path("card:"), f"{self.root}/storage/ABCD-1234")
        self.assertEqual(facts.storage().keys(), {"own", "shared", "card"})


class Reasons(PhoneCase):
    is_set_up = False

    def deny(self):
        """Android without the permission: the folder is there, but closed."""

        def scan(path):
            if is_shared(path):
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return os_scandir(path)

        os_scandir = os.scandir
        patch = mock.patch.object(paths.os, "scandir", scan)
        patch.start()
        self.addCleanup(patch.stop)

    def test_everything_is_fine(self):
        self.assertIsNone(why_not(f"{self.shared}/Documents"))
        self.assertIsNone(why_not(self.write("documents:a.txt")))
        self.assertEqual(why_not(f"{self.shared}/x"), "It does not exist")

    def test_no_permission_yet(self):
        self.deny()
        for path in (f"{self.shared}/Documents", f"{self.shared}/does/not/exist"):
            self.assertIn("Run termux-setup-storage", why_not(path))
        with self.assertRaisesRegex(ConfigError, "documents: cannot be shared. Termux may not"):
            SharedFolder("documents:")

    def test_no_permission_any_more(self):
        self.set_up_storage()
        self.deny()
        self.assertIn("take the permission", why_not(f"{self.shared}/Documents"))

    def test_another_app(self):
        self.deny()
        variables = {"TERMUX_VERSION": "", "PREFIX": ""}
        with mock.patch.dict(os.environ, variables):
            del os.environ["TERMUX_VERSION"]
            self.assertIn("This app may not", why_not(f"{self.shared}/Documents"))

    def test_a_memory_card_cannot_be_changed(self):
        problem = PermissionError(errno.EACCES, "Permission denied", f"{self.card}/x.txt")
        self.assertIn("only their own folders on a memory card", why_not(f"{self.card}/x", problem))
        error = explain(problem, "card/x.txt")
        self.assertIn("card/x.txt is not possible. Android lets", str(error))
        read_only = OSError(errno.EROFS, "Read-only file system", f"{self.card}/x.txt")
        self.assertIn("memory card", str(explain(read_only, "x")))
        read_only = OSError(errno.EROFS, "Read-only file system", "/system/x")
        self.assertIn("has no right", str(explain(read_only, "x")))
        with (
            mock.patch("hallway.resources.files.os.makedirs", side_effect=problem),
            self.assertRaisesRegex(ConfigError, "cannot be created. Android lets apps"),
        ):
            SharedFolder("card:new", write=True)

    @unittest.skipIf(IS_ROOT, "root may read everything")
    def test_no_right(self):
        path = self.write("~/closed")
        os.chmod(path, 0)
        self.assertEqual(why_not(path), "This user has no right to do that")


class Computer(ServerCase):
    """Places on something that is no phone."""

    def setUp(self):
        super().setUp()
        self.user = os.path.realpath(self.tempdir())
        patches = [
            mock.patch.object(paths, "is_android", return_value=False),
            mock.patch.object(facts, "is_android", return_value=False),
            mock.patch.dict(os.environ, HOME=self.user, XDG_CONFIG_HOME=""),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_usual_folders(self):
        self.assertEqual(expand_path("documents:a"), f"{self.user}/Documents/a")
        self.assertEqual(expand_path("downloads:"), f"{self.user}/Downloads")
        self.assertEqual(expand_path("shared:a"), f"{self.user}/a")
        self.assertEqual(shorten(f"{self.user}/Documents/a"), "~/Documents/a")
        self.assertEqual(name_of("~/Documents"), "Documents")
        self.assertEqual(folders_behind(f"{self.user}/storage"), [f"{self.user}/storage"])
        with self.assertRaises(NotFound):
            expand_path("card:")

    def test_in_another_language(self):
        os.mkdir(f"{self.user}/.config")
        with open(f"{self.user}/.config/user-dirs.dirs", "w", encoding="utf-8") as file:
            file.write(
                '# from xdg-user-dirs\nXDG_DOCUMENTS_DIR="$HOME/Dokumente"\n'
                'XDG_DOWNLOAD_DIR="/data/Heruntergeladen/"\nXDG_MUSIC_DIR="$HOME/"\nnonsense\n'
            )
        self.assertEqual(expand_path("documents:"), f"{self.user}/Dokumente")
        self.assertEqual(expand_path("downloads:x"), "/data/Heruntergeladen/x")
        self.assertEqual(expand_path("music:"), f"{self.user}/Music")

    def test_iphone(self):
        with mock.patch.object(sys, "platform", "ios"):
            self.assertEqual(expand_path("shared:a"), f"{self.user}/Documents/a")

    def test_other_storage(self):
        self.assertEqual(list(facts.storage()), ["own"])


class Homes(PhoneCase):
    def test_in_termux(self):
        self.assertEqual(Home().path, f"{self.user}/.hallway")
        with mock.patch.dict(os.environ, HALLWAY_HOME="~/other"):
            self.assertEqual(Home().path, f"{self.user}/other")
        self.assertEqual(Home("~/this").path, f"{self.user}/this")

    def test_not_where_others_could_change_it(self):
        for path in ("documents:hallway", "~/storage/shared/hallway", f"{self.card}/x"):
            with self.subTest(path), self.assertRaisesRegex(ConfigError, "other apps could change"):
                Home(path)

    def test_plugins_where_others_could_change_them(self):
        app = Hallway("test", home="~/home", plugins=["documents:plugins"])
        with app:
            self.assertLogged("other apps can change the plugins in documents:plugins")

    def test_apps_without_a_home(self):
        own = self.folder("own")
        with mock.patch.dict(os.environ, HOME="/", ANDROID_PRIVATE=own):
            self.assertEqual(private_folder(), own)
        with mock.patch.dict(os.environ, ANDROID_PRIVATE=own):
            self.assertEqual(private_folder(), self.user)

    @unittest.skipIf(IS_ROOT, "root may write everywhere")
    def test_on_an_iphone(self):
        self.folder("app/Documents")
        os.chmod(f"{self.root}/app", 0o500)
        self.addCleanup(os.chmod, f"{self.root}/app", 0o700)
        with mock.patch.dict(os.environ, HOME=f"{self.root}/app"):
            self.assertEqual(private_folder(), f"{self.root}/app/Documents")


class Sharing(PhoneCase):
    def setUp(self):
        super().setUp()
        self.write("documents:letter.txt", "Dear Ada")
        self.app = Hallway("test", home="~/home", calls_per_minute=0)

    def start(self):
        self.app.start()
        self.addCleanup(self.app.stop)
        return self.client(self.app.server)

    def text(self, client, tool, **arguments):
        result = client.call_tool(tool, arguments)
        text = result["content"][0]["text"]
        return f"ERROR {text}" if result.get("isError") else text

    def test_ways_to_name_a_file(self):
        folder = self.app.share.folder("documents:", write=True)
        self.assertEqual(folder.name, "documents")
        client = self.start()
        for path in (
            "documents/letter.txt",
            "documents:letter.txt",
            "Documents:letter.txt",
            f"{self.shared}/Documents/letter.txt",
            f"{self.root}/sdcard/Documents/letter.txt",
            "~/storage/documents/letter.txt",
            "~/storage/shared/Documents/letter.txt",
            f"file://{self.shared}/Documents/letter.txt",
            "content://com.android.externalstorage.documents/document/primary%3ADocuments%2Fletter.txt",
        ):
            with self.subTest(path):
                self.assertIn("Dear Ada", self.text(client, "read_file", path=path))
        self.assertIn("Created", self.text(client, "write_file", path="documents:b.txt", text="x"))
        self.assertTrue(os.path.exists(f"{self.shared}/Documents/b.txt"))
        for path in ("downloads:x.txt", "content://media/1", "card:x"):
            with self.subTest(path):
                self.assertIn("ERROR", self.text(client, "read_file", path=path))
        from_app = "content://com.android.externalstorage.documents/document/"
        for name in (
            "documents/letter.txt",
            "documents:letter.txt",
            f"{from_app}primary%3ADocuments%2Fletter.txt",
        ):
            self.assertIn("Dear Ada", client.read_resource(name)[0]["text"])
        with self.assertRaisesRegex(RpcError, "does not say where"):
            client.read_resource("content://media/1")

    def test_addresses_that_look_like_places(self):
        self.app.share.folder("documents:")

        @self.app.resource("music:{song}")
        def music(song):
            return f"la la {song}"

        client = self.start()
        self.assertEqual(client.read_resource("music:x")[0]["text"], "la la x")

    def test_a_folder_that_is_only_called_like_a_place(self):
        os.mkdir(f"{self.user}/work")
        self.write("~/work/plan.txt", "Think first")
        self.app.share.folder("~/work", "documents")
        client = self.start()
        self.assertIn("Think first", self.text(client, "read_file", path="documents:plan.txt"))

    def test_names_that_only_the_file_system_understands(self):
        """Such as sdcard/documents, where capital letters do not matter."""
        folder = self.app.share.folder("documents:")
        # A second way to the same folder, which is no link.
        other = self.folder("mount")
        real = os.stat

        def stat(path, *arguments, **options):
            path = os.fspath(path) if not isinstance(path, int) else path
            if isinstance(path, str) and path.startswith(other):
                path = self.shared + path[len(other) :].replace("documents", "Documents")
            return real(path, *arguments, **options)

        with mock.patch("hallway.resources.files.os.stat", stat):
            self.assertEqual(folder.find(f"{other}/documents/letter.txt"), "letter.txt")
            self.assertEqual(folder.find(f"{other}/documents/new/x.txt"), "new/x.txt")
            self.assertEqual(folder.find(f"{other}/documents"), "")
            self.assertIsNone(folder.find(f"{other}/Download/x.txt"))
        self.assertIsNone(folder.find("/etc/x"))

    def test_values_that_are_paths(self):
        self.write("documents:a.png", "")
        with open(expand_path("documents:a.png"), "wb") as file:
            file.write(b"\x89PNG\r\n\x1a\n")
        self.assertEqual(Image("documents:a.png").mime_type, "image/png")
        convert = hallway.kit.hints.shape_of(__import__("pathlib").Path)[1]
        self.assertEqual(str(convert("documents:a.png")), f"{self.shared}/Documents/a.png")


PLUGIN = '''
import os
from hallway import expand_path, resource, tool

NEEDS = {"read": ["documents:"], "write": ["music:lists"]}

@tool
def show(path: str) -> str:
    """Reads a file."""
    with open(expand_path(path), encoding="utf-8") as file:
        return file.read()

@resource("songs://{name}", watch="music:lists/{name}.m3u", index=lambda: ["a"])
def songs(name: str) -> str:
    """A list of songs."""
    with open(expand_path(f"music:lists/{name}.m3u"), encoding="utf-8") as file:
        return file.read()
'''


class InPlugins(PhoneCase):
    """``NEEDS`` with places."""

    #: A process of its own would not know that this is a phone.
    isolate = False

    def setUp(self):
        super().setUp()
        self.write("documents:a.txt", "from the phone")
        self.write("downloads:b.txt", "private")
        self.folder("storage/emulated/0/Music/lists")
        self.write("music:lists/a.m3u", "song 1")

    def test_places(self):
        app = Hallway("test", home="~/home", sandbox=Sandbox(SandboxLimits(), isolate=self.isolate))
        app.home.create()
        self.write("~/home/plugins/demo.py", PLUGIN)
        with app:
            client = self.client(app.server)
            result = client.call_tool("show", {"path": "documents:a.txt"})
            self.assertEqual(result["content"][0]["text"], "from the phone")
            self.assertNothingLoggedAbove("warning")
            result = client.call_tool("show", {"path": "downloads:b.txt"})
            self.assertIn("is not allowed to read", result["content"][0]["text"])
            self.assertEqual(client.read_resource("songs://a")[0]["text"], "song 1")
            with client.listen(uris=["songs://a"]) as changes:
                wait_until(lambda: app.resources._updates._watcher is not None)
                self.write("music:lists/a.m3u", "song 1, song 2")
                self.assertEqual(changes.get(10)[1]["uri"], "songs://a")

    def test_what_they_stand_for(self):
        needs = Needs({"read": ["documents:x", "card:", "~/storage"], "write": ["~/a"]})
        self.assertEqual(
            needs.resolved(),
            {
                "read": [
                    f"{self.shared}/Documents/x",
                    self.card,
                    f"{self.user}/storage",
                    self.shared,
                    self.card,
                ],
                "write": [f"{self.user}/a"],
            },
        )
        self.assertEqual(needs.describe(), ["read documents:x, card:, ~/storage", "change ~/a"])
        with self.assertRaisesRegex(ValueError, "'documnets:' must begin with /, with ~ or with"):
            Needs({"read": ["documnets:"]})

    def test_without_a_card(self):
        with mock.patch.object(paths, "_memory_card", return_value=None):
            self.assertEqual(Needs({"read": ["card:"]}).resolved(), {"read": []})


class InPluginProcesses(InPlugins):
    """The same on a computer, where a plugin with its own process agrees."""

    isolate = True

    def setUp(self):
        super().setUp()
        for name in ("Documents", "Music", "Downloads"):
            source = name.replace("Downloads", "Download")
            os.symlink(f"{self.shared}/{source}", f"{self.user}/{name}")
        for module in (paths, facts):
            patch = mock.patch.object(module, "is_android", return_value=False)
            patch.start()
            self.addCleanup(patch.stop)

    test_what_they_stand_for = None
    test_without_a_card = None


class Commands(CommandCase):
    def test_places(self):
        user = os.path.realpath(self.tempdir())
        os.mkdir(f"{user}/Documents")
        with open(f"{user}/Documents/a.txt", "w") as file:
            file.write("hello")
        with (
            mock.patch.object(paths, "is_android", return_value=False),
            mock.patch.dict(os.environ, HOME=user, XDG_CONFIG_HOME=""),
        ):
            listed = self.succeed("resources", "--read", "documents:")
            self.assertIn("documents/a.txt", listed)
            text = self.succeed("read", "documents/a.txt", "--read", "documents:")
            self.assertEqual(text, "hello\n")
            text = self.succeed("read", "mine/a.txt", "--read", "mine=documents:")
            self.assertEqual(text, "hello\n")
            self.fail_with("documnets: cannot be shared", "resources", "--read", "documnets:")
            self.fail_with("no memory card", "resources", "--read", "card:")


class PublicName(unittest.TestCase):
    def test_exported(self):
        self.assertIs(hallway.expand_path, expand_path)
        self.assertTrue(issubclass(NotFound, ToolError))


if __name__ == "__main__":
    unittest.main()
