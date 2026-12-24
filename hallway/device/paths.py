"""Folders by names that are the same on every phone, such as ``documents:letters``.

The folder "Documents" is ``/storage/emulated/0/Documents`` on most phones, but
not for the second user of one. ``/sdcard/Documents`` leads there as well, and so
does ``~/storage/shared/Documents``. A memory card is called differently on every
phone. A *place* such as ``documents:`` always means the right folder, also on a
computer, so that a plugin or a configuration works wherever it is copied to.
"""

from __future__ import annotations

import errno
import os
import sys

from ..errors import NotFound

#: Below the shared storage of Android; as ``XDG_..._DIR`` in the settings of a
#: Linux desktop; and below the home directory of every other computer.
_FOLDERS = {
    "documents": ("Documents", "DOCUMENTS", "Documents"),
    "downloads": ("Download", "DOWNLOAD", "Downloads"),
    "pictures": ("Pictures", "PICTURES", "Pictures"),
    "camera": ("DCIM", "PICTURES", "Pictures"),
    "music": ("Music", "MUSIC", "Music"),
    "movies": ("Movies", "VIDEOS", "Movies" if sys.platform == "darwin" else "Videos"),
    "recordings": ("Recordings", "", "Recordings"),
}
#: ``shared`` is everything that apps have in common, ``card`` a memory card.
PLACES = (*_FOLDERS, "shared", "card")
_OTHER_NAMES = {
    "download": "downloads",
    "dcim": "camera",
    "photos": "camera",
    "videos": "movies",
    "sdcard": "shared",  # Android means this by it, and not a card
}
#: Where Android has the shared storage of every user, and memory cards.
_STORAGE = "/storage"
_OTHER_STORAGE = ("/sdcard/", "/mnt/")
_FORBIDDEN = (errno.EACCES, errno.EPERM, errno.EROFS)
#: Termux makes a folder with links to the shared storage and to memory cards.
_LINKS = "~/storage"
#: The addresses that Android's file manager and its list of downloads give to
#: other apps.
_FROM_FILES = "content://com.android.externalstorage.documents/"
_FROM_DOWNLOADS = "content://com.android.providers.downloads.documents/"


def is_android() -> bool:
    return sys.platform == "android" or "ANDROID_ROOT" in os.environ


def is_termux() -> bool:
    return "TERMUX_VERSION" in os.environ or os.environ.get("PREFIX", "").endswith(
        "com.termux/files/usr"
    )


# -- from a name to a folder ---------------------------------------------


def expand_path(path: str) -> str:
    """The path for what a person, a plugin or another app writes.

    Like ``os.path.expanduser``, but besides ``~`` it knows places such as
    ``documents:letters``, ``file:`` addresses, and the ``content:`` addresses of
    Android as far as they say where the file is. What it does not know stays as
    it is. Raises :class:`NotFound` if there is no such file or place here, such
    as ``card:`` without a memory card.
    """
    if path[:5].lower() == "file:":
        from ..protocol.uri import to_path

        found = to_path(path)
        if found is None:
            raise NotFound(f"{path} is not a file on this device")
        return found
    if is_from_app(path):
        return _from_app(path)
    name, inside = _split(path)
    if not name:
        return os.path.expanduser(path)
    folder = places().get(name)
    if folder is None:
        raise NotFound("There is no memory card in this device")
    if ".." in inside.split("/"):
        raise NotFound(f"{path} must not contain ..")
    return os.path.normpath(os.path.join(folder, inside.lstrip("/")))


def _split(path: str) -> tuple[str, str]:
    """The name of a place, and what comes behind it. ``("", path)`` without one."""
    name, colon, inside = path.partition(":")
    name = name.lower()
    name = _OTHER_NAMES.get(name, name)
    if not colon or name not in PLACES or inside.startswith("//"):
        return "", path  # music://songs is the address of something else
    return name, inside


def is_place(path: str) -> bool:
    """Whether a path begins with the name of a place."""
    return bool(_split(path)[0])


def is_from_app(path: str) -> bool:
    """Whether this is how Android calls a file when one app gives it to another."""
    return path[:8].lower() == "content:"


def places() -> dict[str, str]:
    """The folders behind all places that exist here."""
    home = os.path.expanduser("~")
    if is_android():
        shared = _shared_storage()
        found = {name: os.path.join(shared, names[0]) for name, names in _FOLDERS.items()}
        found["shared"] = shared
        card = _memory_card(shared)
        if card is not None:
            found["card"] = card
        return found
    chosen = _chosen_on_linux(home)
    found = {
        name: chosen.get(key) or os.path.join(home, usual)
        for name, (_, key, usual) in _FOLDERS.items()
    }
    # On an iPhone, people see nothing but the folder Documents of an app.
    found["shared"] = found["documents"] if sys.platform == "ios" else home
    return found


def signposts() -> list[str]:
    """What has to be read to find the places. It contains only names of folders."""
    return [os.path.expanduser(_LINKS), _STORAGE, _user_dirs()]


def _shared_storage() -> str:
    for path in (f"{_LINKS}/shared", os.environ.get("EXTERNAL_STORAGE", ""), "/sdcard"):
        full = os.path.expanduser(path)
        if path and os.path.isdir(full):
            return os.path.realpath(full)
    return f"{_STORAGE}/emulated/0"


def _memory_card(shared: str) -> str | None:
    """The first memory card, or drive that is plugged in."""
    # Apps may not always list /storage. But Termux has links to its own folders
    # on every card, such as /storage/1234-5678/Android/data/com.termux/files.
    own = [os.path.realpath(path) for path in _inside(os.path.expanduser(_LINKS))]
    found = [path.partition("/Android/")[0] for path in own if "/Android/" in path]
    found += [
        path
        for path in _inside(_STORAGE)
        if os.path.basename(path) not in ("emulated", "self") and os.path.isdir(path)
    ]
    for path in found:
        if _is_below(path, _STORAGE) and not _is_below(path, shared):
            return path
    return None


def _inside(folder: str) -> list[str]:
    try:
        return sorted(os.path.join(folder, name) for name in os.listdir(folder))
    except OSError:
        return []


def _user_dirs() -> str:
    folder = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(folder, "user-dirs.dirs")


def _chosen_on_linux(home: str) -> dict[str, str]:
    """The folders of a desktop user, whose names depend on the language."""
    found = {}
    try:
        with open(_user_dirs(), encoding="utf-8") as file:
            for line in file:
                key, _, value = line.strip().partition("=")
                path = value.strip('"').replace("$HOME", home).rstrip("/")
                # The home directory itself stands for "there is none".
                if key.startswith("XDG_") and path.startswith("/") and path != home.rstrip("/"):
                    found[key[len("XDG_") :].removesuffix("_DIR")] = path
    except (OSError, ValueError):
        pass
    return found


def _from_app(address: str) -> str:
    from ..protocol.uri import unquote

    if address.startswith((_FROM_FILES, _FROM_DOWNLOADS)):
        # .../tree/primary%3ADocuments/document/primary%3ADocuments%2Fnote.txt
        volume, _, inside = unquote(address.rpartition("/")[2]).partition(":")
        if volume == "raw" and inside.startswith("/"):
            return os.path.normpath(inside)
        folder = {"primary": "shared", "home": "documents"}.get(volume)
        start = f"{_STORAGE}/{volume}" if "-" in volume and "/" not in volume else None
        if folder is not None:
            start = places().get(folder)
        if start is not None and ".." not in inside.split("/"):
            return os.path.normpath(os.path.join(start, inside.lstrip("/")))
    raise NotFound(
        f"{address} does not say where the file is. Save it to a folder first, such as Download"
    )


def folders_behind(path: str) -> list[str]:
    """The folders that a path stands for, which is almost always itself.

    But ``~/storage`` in Termux has nothing in it except for links.
    """
    if path == os.path.expanduser(_LINKS) and is_android():
        found = places()
        return [found[name] for name in ("shared", "card") if name in found]
    return [path]


# -- from a folder to a name ---------------------------------------------


def name_of(path: str) -> str:
    """What to call a folder: its own name, unless that is a mere number."""
    name, inside = _split(path)
    if name and not inside.strip("/"):
        return name
    full = os.path.abspath(expand_path(path))
    if is_android():
        real, found = os.path.realpath(full), places()
        for name in ("shared", "card"):
            if found.get(name) == real:
                return name
    return os.path.basename(full)


def shorten(path: str) -> str:
    """The way a person writes a path: ``documents:letters`` or ``~/notes``."""
    if is_android():
        for name, folder in places().items():
            if _is_below(path, folder):
                return f"{name}:{path[len(folder) :].lstrip('/')}"
    home = os.path.expanduser("~").rstrip("/")
    if home and _is_below(path, home):
        return "~" + path[len(home) :]
    return path


def _is_below(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


# -- what is possible where ----------------------------------------------


def is_shared(path: str) -> bool:
    """Whether a path is in the storage that apps have in common, or on a card.

    Every app that may use the storage can read and change what is there. It
    knows no owners, no links and no sockets, and programs cannot be started.
    """
    return f"{os.path.realpath(path)}/".startswith((f"{_STORAGE}/", *_OTHER_STORAGE))


def private_folder() -> str:
    """Where this program can keep files of its own.

    That is the home directory. An app with Python inside does not always have
    one, and on an iPhone only the folder Documents in it can be written to.
    """
    home = os.path.expanduser("~")
    for folder in (home, os.environ.get("ANDROID_PRIVATE", ""), os.path.join(home, "Documents")):
        if folder not in ("", "~", "/") and os.access(folder, os.W_OK):
            return folder
    return home


def why_not(path: str, problem: OSError | None = None) -> str | None:
    """Why a file or folder cannot be read, and what helps. None if it can.

    ``problem`` is an error that has just happened with it, maybe while writing.
    """
    problem = problem or _try(path)
    if problem is None:
        return None
    if is_android() and is_shared(path):
        found = places()
        if _try(found["shared"]) is not None:
            return _no_permission()
        if problem.errno in _FORBIDDEN and _is_below(path, found.get("card", "?")):
            return "Android lets apps change only their own folders on a memory card"
    if isinstance(problem, FileNotFoundError):
        return "It does not exist"
    if problem.errno in _FORBIDDEN:
        return "This user has no right to do that"
    return problem.strerror or str(problem)


def _no_permission() -> str:
    if not is_termux():
        return "This app may not use the shared storage. Allow it in the settings of Android"
    if os.path.isdir(os.path.expanduser(_LINKS)):
        return (
            "Termux may not use the shared storage any more. In the settings of Android, take the "
            "permission for files away from Termux and give it again"
        )
    return "Termux may not use the shared storage yet. Run termux-setup-storage and allow it"


def _try(path: str) -> OSError | None:
    """Android decides about its shared storage only when something is opened."""
    try:
        if os.path.isdir(path):
            os.scandir(path).close()
        else:
            os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC))
    except OSError as exc:
        return exc
    return None
