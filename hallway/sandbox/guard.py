"""Refuses whatever a plugin has not declared in ``NEEDS``. Runs inside it.

Python reports sensitive operations to *audit hooks* before they happen. A hook
cannot be removed again, and it covers the standard library as well as every
package written in Python. In addition the kernel refuses to open network
sockets if a plugin has not asked for the network, which also covers libraries
written in C and the programs that a plugin starts.

This protects against mistakes: above all, against a language model that passes
a path or an address the author did not think of. It does not stop a plugin that
was written to do harm. Do not install plugins that you do not trust.
"""

from __future__ import annotations

import errno
import os
import sys

from ..device.paths import signposts

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any, NoReturn

    from .needs import Needs

#: Harmless and needed by many libraries: programs, settings, time zones, ...
_SYSTEM = ("/usr", "/lib", "/lib64", "/bin", "/etc", "/dev", "/sys", "/system", "/apex", "/vendor")
#: The same below the directory that Python is installed in. In Termux, it also
#: holds "tmp" and "var" with the files of all other programs.
_INSTALLED = ("bin", "etc", "include", "lib", "lib64", "libexec", "share")
_DEVICES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/tty")
_WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_LOCAL = ("localhost", "127.0.0.1", "::1")
_INET_FAMILIES = (2, 10, 30)  # AF_INET, AF_INET6 on Linux, AF_INET6 on Apple systems
#: How many different refusals are reported.
_MAX_REPORTS = 20


class NotAllowed(PermissionError):
    """The plugin has not declared that it needs this."""

    def __init__(self, text: str) -> None:
        super().__init__(errno.EACCES, text)

    def __str__(self) -> str:
        return str(self.args[1])


def refusal_in(exc: BaseException) -> NotAllowed | None:
    """The refusal that led to an error, if there was one.

    Libraries like to replace an error with one of their own.
    """
    seen: list[BaseException] = []
    pending: list[Any] = [exc]
    while pending and len(seen) < 20:
        found = pending.pop()
        if isinstance(found, NotAllowed):
            return found
        if isinstance(found, BaseException) and found not in seen:
            seen.append(found)
            pending += [found.__context__, found.__cause__, getattr(found, "reason", None)]
    return None


def code_folders() -> list[str]:
    """Where Python may look for code while a plugin runs.

    That is its search path, except for folders that include the user's own
    files. The home directory gets into the search path if Python is started
    there, or if Hallway was copied into it.
    """
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    home = os.path.join(os.path.realpath(os.path.expanduser("~")), "")
    return [
        package,
        *(
            path
            for path in sys.path
            if path and not home.startswith(os.path.join(os.path.realpath(path), ""))
        ),
    ]


class Guard:
    """Decides about every operation that Python reports.

    ``report`` is told about each refusal, because a plugin may handle the error
    in a way that hides the reason.
    """

    def __init__(
        self,
        label: str,
        needs: Needs,
        *,
        own: str,
        code: Iterable[str],
        report: Callable[[str], object],
    ) -> None:
        self._label = label
        self._needs = needs
        self._report = report
        self._reported: set[str] = set()
        #: Directories with Python code, which is read all the time.
        self._code = tuple(path.rstrip("/") + "/" for path in code)
        self._writable = [os.path.realpath(path) for path in (own, *needs.write)]
        self._readable: list[str] = [
            *self._writable,
            *(os.path.realpath(path) for path in (*needs.read, *self._code)),
            *(
                os.path.realpath(os.path.join(prefix, name))
                for prefix in {sys.prefix, sys.base_prefix}
                for name in _INSTALLED
            ),
            *_SYSTEM,
        ]
        #: These may be read, but not what they lead to.
        self._signposts = [os.path.realpath(path) for path in signposts()]
        self._looked_up = False
        self._checks: dict[str, Callable[..., None]] = {
            "open": self._open,
            "os.listdir": self._list,
            "os.scandir": self._list,
            "os.chdir": self._list,
            "os.rename": self._move,
            "os.link": self._move,
            "os.symlink": self._symlink,
            "sqlite3.connect": self._sqlite,
            "socket.__new__": self._socket,
            "socket.connect": self._connect,
            "socket.sendto": self._connect,
            "socket.sendmsg": self._connect,
            "socket.bind": self._bind,
            "socket.getaddrinfo": self._look_up,
            "socket.gethostbyname": self._look_up,
            "subprocess.Popen": self._run,
            "os.posix_spawn": self._run,
            "os.exec": self._run,
            "os.spawn": lambda _mode, path, *_: self._run(path),
            "os.system": lambda _command: self._run("sh"),
            "pty.spawn": lambda argv: self._run(argv if isinstance(argv, str) else argv[0]),
            "os.kill": self._kill,
            "os.killpg": self._kill,
        }
        for name in ("remove", "rmdir", "mkdir", "chmod", "chown", "utime"):
            self._checks[f"os.{name}"] = self._change
        self._checks["os.truncate"] = lambda path, _length: self._change(path)

    def __call__(self, event: str, args: tuple[Any, ...]) -> None:
        check = self._checks.get(event)
        if check is not None:
            check(*args)

    # -- files -----------------------------------------------------------

    def _open(self, path: Any, _mode: Any = None, flags: Any = 0, *_: Any) -> None:
        if isinstance(path, int):
            return  # opened before
        if isinstance(flags, int) and flags & _WRITING:
            self._check_write(path)
        elif not (type(path) is str and path.startswith(self._code) and "/../" not in path):
            self._check_read(path)

    def _list(self, path: Any = None, *_: Any) -> None:
        if not isinstance(path, int):
            self._check_read(os.curdir if path is None else path)

    def _change(self, path: Any, *details: Any) -> None:
        if not isinstance(path, int):
            self._check_write(_under(path, details[-1] if details else -1))

    def _move(self, source: Any, target: Any, source_fd: Any = -1, target_fd: Any = -1) -> None:
        self._check_write(_under(source, source_fd))
        self._check_write(_under(target, target_fd))

    def _symlink(self, _source: Any, target: Any, target_fd: Any = -1) -> None:
        self._check_write(_under(target, target_fd))

    def _sqlite(self, database: Any, *_: Any) -> None:
        path = os.fsdecode(database)
        options = ""
        if path.startswith("file:"):
            from urllib.parse import unquote

            location, _separator, options = path[5:].partition("?")
            path = unquote(location[2:] if location.startswith("//") else location)
        if path in ("", ":memory:") or "mode=memory" in options:
            return
        if "mode=ro" in options or "immutable=1" in options:
            self._check_read(path)
            return
        try:
            self._check_write(path)
        except NotAllowed as exc:
            if self._is_within(path, self._readable):
                raise NotAllowed(
                    f'{exc} To read only, use sqlite3.connect("file:{path}?mode=ro", uri=True).'
                ) from None
            raise

    def _check_read(self, path: Any) -> None:
        if self._is_within(path, self._readable):
            return
        if os.path.realpath(os.fsdecode(path)) not in self._signposts:
            self._refuse("read", path, [*self._needs.read, *self._needs.write])

    def _check_write(self, path: Any) -> None:
        if self._is_within(path, self._writable):
            return
        text = os.fsdecode(path)
        if text in _DEVICES:
            return
        if "/__pycache__" in text and text.startswith(self._code):
            return  # Python stores compiled code next to its source
        self._refuse("change", path, self._needs.write)

    def _is_within(self, path: Any, places: list[str]) -> bool:
        real = os.path.realpath(os.fsdecode(path))
        if real.startswith("/proc/"):
            # Facts about the system and this process, but not about others.
            owner = real.split("/")[2]
            if places is self._readable and (not owner.isdigit() or owner == str(os.getpid())):
                return True
        return any(real == place or real.startswith(place.rstrip("/") + "/") for place in places)

    def _refuse(self, verb: str, path: Any, allowed: list[str]) -> None:
        where = f"only in {', '.join(allowed)}" if allowed else "no files"
        self._deny(f"{verb} {os.fsdecode(path)}", f"let it {verb} {where}")

    # -- network ---------------------------------------------------------

    def _socket(self, _self: Any, family: Any = 0, *_: Any) -> None:
        if not self._needs.network and family in _INET_FAMILIES:
            self._refuse_network("the network")

    def _connect(self, _self: Any, address: Any = None, *_: Any) -> None:
        if isinstance(address, tuple) and address:
            # A number that follows a lookup is fine: the lookup was checked.
            host = address[0]
            is_number = isinstance(host, str) and (":" in host or host.replace(".", "").isdigit())
            if not (self._looked_up and is_number):
                self._check_host(host)

    def _bind(self, _self: Any, address: Any = None, *_: Any) -> None:
        if isinstance(address, tuple) and self._needs.network is not True:
            port = address[1] if len(address) > 1 else 0
            if port:  # port 0 is part of every ordinary connection
                self._refuse_network(f"port {port}")

    def _look_up(self, host: Any = None, *_: Any) -> None:
        self._check_host(host)
        self._looked_up = True

    def _check_host(self, host: Any) -> None:
        allowed = self._needs.network
        if allowed is True:
            return
        name = os.fsdecode(host) if isinstance(host, (str, bytes)) else "localhost"
        name = name.lower().rstrip(".")
        names = {entry.lower() for entry in allowed} if allowed else set()
        if name in names or (name in _LOCAL and names & set(_LOCAL)):
            return
        self._refuse_network(name)

    def _refuse_network(self, what: str) -> None:
        allowed = self._needs.network
        if isinstance(allowed, list) and allowed:
            self._deny(f"use {what}", f"let it use only {', '.join(allowed)}")
        self._deny(f"use {what}", "do not mention the network")

    # -- processes -------------------------------------------------------

    def _run(self, program: Any, *_: Any) -> None:
        allowed = self._needs.programs
        if allowed is True:
            return
        path = os.fsdecode(program)
        names = allowed or []
        if path in names or os.path.basename(path) in names:
            return
        which = f"let it run only {', '.join(names)}" if names else "do not mention programs"
        self._deny(f"run {os.path.basename(path)}", which)

    def _kill(self, pid: Any, *_: Any) -> None:
        if not self._needs.programs and pid not in (0, os.getpid(), os.getpgrp()):
            self._deny("send signals to other processes", "do not mention programs")

    def _deny(self, what: str, needs: str) -> NoReturn:
        text = f"{self._label} is not allowed to {what}. Its NEEDS {needs}."
        if text not in self._reported and len(self._reported) < _MAX_REPORTS:
            self._reported.add(text)
            self._report(text)
        raise NotAllowed(text)


def _under(path: Any, directory: Any) -> Any:
    """Resolve a path that is relative to an open directory."""
    if type(directory) is int and directory >= 0 and not os.path.isabs(path):
        try:
            return os.path.join(os.readlink(f"/proc/self/fd/{directory}"), os.fsdecode(path))
        except OSError:
            pass
    return path


# -- the kernel's part ---------------------------------------------------

#: Per machine: how the kernel identifies it, and the number of ``socket``.
_MACHINES = {
    "aarch64": (0xC00000B7, 198),
    "x86_64": (0xC000003E, 41),
    "armv7l": (0x40000028, 281),
    "armv8l": (0x40000028, 281),  # 32-bit Python on a 64-bit phone
    "riscv64": (0xC00000F3, 198),
}
_IO_URING_SETUP = 425  # could open sockets too, unseen by the filter
_AF_INET, _AF_INET6, _AF_PACKET = 2, 10, 17


def block_network() -> bool:
    """Let the kernel refuse network sockets, also for programs started later.

    Uses seccomp, which web browsers on Android rely on as well. Cannot be
    undone. Returns False if the system does not support it.
    """
    machine = _MACHINES.get(os.uname().machine)
    if machine is None or not sys.platform.startswith(("linux", "android")):
        return False
    try:
        import ctypes
        import struct

        libc = ctypes.CDLL(None, use_errno=True)
    except (ImportError, OSError):
        return False
    architecture, socket_call = machine
    load, equal, answer = 0x20, 0x15, 0x06
    # Offsets into the data the kernel passes: call 0, machine 4, argument 16.
    program = [
        (load, 0, 0, 4),
        (equal, 0, 8, architecture),
        (load, 0, 0, 0),
        (equal, 5, 0, _IO_URING_SETUP),
        (equal, 0, 5, socket_call),
        (load, 0, 0, 16),
        (equal, 2, 0, _AF_INET),
        (equal, 1, 0, _AF_INET6),
        (equal, 0, 1, _AF_PACKET),
        (answer, 0, 0, 0x00050000 | errno.EACCES),
        (answer, 0, 0, 0x7FFF0000),  # everything else is fine
    ]
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *step) for step in program))

    class Program(ctypes.Structure):
        _fields_ = (("length", ctypes.c_ushort), ("steps", ctypes.c_void_p))

    filter_ = Program(len(program), ctypes.addressof(code))
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    no_new_privileges, set_seccomp, filter_mode = 38, 22, 2
    if libc.prctl(no_new_privileges, 1, 0, 0, 0) != 0:
        return False
    done: int = libc.prctl(set_seccomp, filter_mode, ctypes.addressof(filter_), 0, 0)
    return done == 0
