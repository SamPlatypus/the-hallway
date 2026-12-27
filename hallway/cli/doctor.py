"""``hallway doctor``: looks for what keeps a server from working well.

It finds out as much as it can by trying: it opens the shared storage, asks
Termux:API for the battery, starts a process for a plugin, and builds the same
server as ``hallway start``. What Android does not tell, it asks the user.
"""

from __future__ import annotations

import os
import time

from .. import __version__, log
from ..config import Config
from ..device import facts, paths, termux
from ..device.paths import shorten
from ..errors import CannotAsk, HallwayError, ToolError
from ..home import Home
from .terminal import styled, wrap

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterator
    from typing import Any

    from ..app import Hallway

#: As it should be, worth knowing, something that only the user can see, and wrong.
OK, NOTE, LOOK, FIX = "ok", "note", "look", "fix"
_COLOURS = {OK: "green", NOTE: "dim", LOOK: "yellow", FIX: "red"}

_LITTLE_STORAGE = 500 << 20
#: Its name in the settings, in which Android keeps it.
_WATCHES_PROCESSES = "settings_enable_monitor_phantom_procs"


class Finding:
    __slots__ = ("advice", "kind", "text")

    def __init__(self, kind: str, text: str, advice: str = "") -> None:
        self.kind = kind
        self.text = text
        #: What to do about it.
        self.advice = advice


def doctor(options: argparse.Namespace) -> int:
    if not options.log:
        log.configure("info", lambda *_: None)  # everything is among the findings
    examination = _Examination(options)
    areas: list[tuple[str, Callable[[], Iterator[Finding]]]] = [
        ("This phone" if paths.is_android() else "This computer", examination.device),
        ("Storage", examination.storage),
        ("Settings", examination.settings),
        ("Plugins and prompts", examination.plugins),
        ("Plugged in", examination.connectors),
        ("Server in the background", examination.background),
    ]
    if paths.is_android():
        areas.insert(1, ("Android", examination.android))
    found = []
    try:
        for area, examine in areas:
            if not options.json:
                print(styled(area, "bold"))
            for finding in examine():
                found.append((area, finding))
                if not options.json:
                    _show(finding)
    finally:
        examination.close()
    wrong = sum(finding.kind == FIX for _, finding in found)
    if options.json:
        import json

        parts = [
            {"area": area, "kind": f.kind, "text": f.text, "advice": f.advice or None}
            for area, f in found
        ]
        print(json.dumps(parts, indent=2, ensure_ascii=False))
    elif wrong:
        print(f"\n{wrong} thing{'' if wrong == 1 else 's'} to fix.")
    else:
        print("\nNothing is wrong.")
    return 1 if wrong else 0


def _show(finding: Finding) -> None:
    first, *rest = wrap(finding.text, " " * 7).split("\n")
    print(f"  {styled(f'{finding.kind:<4}', _COLOURS[finding.kind])} {first[7:]}")
    for line in rest:
        print(line)
    if finding.advice:
        print(styled(wrap(finding.advice, " " * 9), "dim"))


class _Examination:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        #: None if it cannot be used.
        self.home: Home | None = None
        #: None if there is a mistake in the settings.
        self.app: Hallway | None = None

    def close(self) -> None:
        if self.app is not None:
            self.app.stop()

    # -- the device --------------------------------------------------------

    def device(self) -> Iterator[Finding]:
        import sqlite3

        system = facts.system()
        model = " ".join(str(system[key]) for key in ("maker", "model") if key in system)
        parts = [
            model,
            f"{system['system']} {system.get('version', '')}".strip(),
            str(system.get("processor", "")),
            f"{system['cores']} cores" if system.get("cores") else "",
        ]
        yield Finding(OK, ", ".join(part for part in parts if part))
        versions = f"Hallway {__version__}, Python {system['python']}"
        versions += f", SQLite {sqlite3.sqlite_version}"
        if os.environ.get("TERMUX_VERSION"):
            versions += f", Termux {os.environ['TERMUX_VERSION']}"
        yield Finding(OK, versions)
        memory = facts.memory()
        if "available" in memory:
            free = f"{_size(memory['available'])} of {_size(memory['total'])}"
            least = self._setting("power.min_memory", 8)
            if memory["available"] < memory["total"] * least / 100:
                yield Finding(
                    NOTE,
                    f"Only {free} of memory are free, so plugins run one at a time",
                    "A smaller language model, or a shorter context, leaves more room.",
                )
            else:
                yield Finding(OK, f"{free} of memory are free")
        battery = facts.battery()
        if "percent" in battery:
            state = ", and it is charging" if battery.get("charging") else ""
            text = f"The battery is at {battery['percent']:.0f} %{state}"
            least = self._setting("power.saving_below", 20)
            if not state and battery["percent"] <= least:
                yield Finding(
                    NOTE,
                    f"{text}, so the server saves energy",
                    f"To change the limit of {least} %: hallway config power.saving_below",
                )
            else:
                yield Finding(OK, text)

    def _setting(self, key: str, usual: Any) -> Any:
        try:
            return Config.read(Home(self.options.home).config)[key]
        except HallwayError:
            return usual  # the mistake is mentioned later

    # -- Android -----------------------------------------------------------

    def android(self) -> Iterator[Finding]:
        if not paths.is_termux():
            yield Finding(NOTE, "This is not Termux, so its programs cannot be used")
            return
        yield from self._termux_api()
        yield from self._child_processes()
        yield Finding(
            LOOK,
            "Android ends programs in the background to save energy",
            "In the settings of Android, open Apps, Termux, Battery and choose Unrestricted. Some "
            "makers have more switches like this: https://dontkillmyapp.com",
        )

    def _termux_api(self) -> Iterator[Finding]:
        if not termux.is_available():
            yield Finding(
                NOTE,
                "Termux:API is not installed, so the battery and other parts of the phone are "
                "out of reach",
                "Install the app Termux:API from the same source as Termux, and then run: "
                "pkg install termux-api",
            )
            return
        termux.forget_silence()
        try:
            termux.ask("termux-battery-status")
        except ToolError as exc:
            yield Finding(FIX, str(exc))
        else:
            yield Finding(OK, "Termux:API answers")

    def _child_processes(self) -> Iterator[Finding]:
        """Since version 12, Android ends processes that apps have started."""
        version = str(facts.system().get("version", ""))
        number = int(version.partition(".")[0]) if version[:1].isdigit() else 0
        if 0 < number < 12:
            return
        for command in (
            ("getprop", f"persist.sys.fflag.override.{_WATCHES_PROCESSES}"),
            ("settings", "get", "global", _WATCHES_PROCESSES),
        ):
            try:
                if termux.call(*command, seconds=3) == "false":
                    yield Finding(OK, "Android does not restrict child processes")
                    return
            except ToolError:
                pass  # Android does not tell everybody
        advice = (
            "In the developer options of Android, switch on: Disable child process restrictions"
        )
        if number in (12, 13):
            advice = (
                "On a computer that is connected to the phone, run: "
                f'adb shell "settings put global {_WATCHES_PROCESSES} false"'
            )
        yield Finding(
            LOOK,
            "Android may end the server or a language model in Termux with signal 9, if there are "
            "many processes or they work hard",
            advice,
        )

    # -- storage -----------------------------------------------------------

    def storage(self) -> Iterator[Finding]:
        for name, space in facts.storage().items():
            where = {"own": "programs like this one", "shared": "shared files"}.get(
                name, "the card"
            )
            text = f"{_size(space['free'])} of {_size(space['total'])} are free for {where}"
            if space["free"] < _LITTLE_STORAGE:
                advice = "If nothing can be written, the server forgets what it has just learned."
                yield Finding(FIX if name == "own" else NOTE, f"Only {text}", advice)
            else:
                yield Finding(OK, text)
        if paths.is_android():
            problem = paths.why_not(paths.places()["shared"])
            if problem is None:
                yield Finding(OK, "Shared files such as documents: and downloads: can be read")
            else:
                yield Finding(FIX, problem)
        try:
            home = Home(self.options.home)
            home.create()
            others = os.stat(home.path).st_mode & 0o077
        except HallwayError as exc:
            yield Finding(FIX, str(exc))
            return
        except OSError as exc:
            yield Finding(FIX, f"{shorten(home.path)} cannot be used: {exc.strerror}")
            return
        if not os.access(home.path, os.W_OK):
            yield Finding(FIX, f"Nothing can be written to {shorten(home.path)}")
            return
        self.home = home
        if others and not paths.is_android():  # which closes everything of an app to others
            yield Finding(
                NOTE,
                f"Other users may look into {shorten(home.path)}",
                f"Change that with: chmod 700 {shorten(home.path)}",
            )
        else:
            yield Finding(OK, f"Everything of the server is in {shorten(home.path)}")

    # -- settings ----------------------------------------------------------

    def settings(self) -> Iterator[Finding]:
        from ..manifest import build

        home = self.home
        if home is None:
            yield Finding(NOTE, "Skipped")
            return
        try:
            config = Config.read(home.config)
            app = build(home.path, governor=False)
        except (HallwayError, ValueError) as exc:
            yield Finding(FIX, str(exc))
            return
        # What has happened is a matter for a real server.
        app.events.is_passive = app.connectors.is_passive = True
        app.connectors.is_curious = False
        self.app = app
        where = shorten(home.config)
        if not os.path.exists(home.config):
            yield Finding(OK, "Nothing is set, which is fine")
        else:
            yield Finding(OK, f"{where} has no mistakes")
        if config.unknown:
            names = ", ".join(config.unknown)
            yield Finding(NOTE, f"{where} says something about {names}, which this version ignores")
        manifest = app.manifest
        assert manifest is not None
        for shared in manifest.shared():
            if shared.problem:
                yield Finding(FIX, shared.problem)
            elif shared.kind == "phone":
                yield Finding(OK, "Tells clients about the phone")
            else:
                yield Finding(OK, f"Shares the {shared.kind} {shared.name}")
        yield from self._model(config, home)

    def _model(self, config: Config, home: Home) -> Iterator[Finding]:
        from ..manifest import model_of

        wanted = config["model"]
        try:
            model = model_of(config, home)
            about = model.about()
        except CannotAsk as exc:
            if wanted:
                yield Finding(NOTE, f"{exc} Prompts and tools cannot ask it now")
            return
        except HallwayError as exc:
            if wanted:
                yield Finding(FIX, str(exc))
            return
        name = f"The language model {about['name']}" if about["name"] else "A language model"
        room = f", with room for {about['context']} tokens" if "context" in about else ""
        rests = ", and rests until the next question" if about.get("asleep") else ""
        yield Finding(OK, f"{name} answers at {model.origin}{room}{rests}")
        if about.get("tools") is False:
            yield Finding(
                NOTE,
                "Its chat template knows nothing about tools. Other apps offer some in vain, "
                "because llama-server does not even tell the model",
                "Start it with: hallway llama",
            )
        if not wanted:
            yield Finding(
                NOTE,
                "Prompts and tools could ask this model as well",
                "Allow it with: hallway config model on",
            )

    # -- plugins and prompts -----------------------------------------------

    def plugins(self) -> Iterator[Finding]:
        app, home = self.app, self.home
        if app is None or home is None:
            yield Finding(NOTE, "Skipped")
            return
        yield from self._isolation(home)
        app.start()
        errors = app.registry.status()["errors"]
        for source, problem in errors.items():
            text = (
                problem if os.path.basename(source) in problem else f"{shorten(source)}: {problem}"
            )
            yield Finding(FIX, text)
        yield from self._needs(home, set(errors))
        counts = [
            f"{len(app.registry.entries(kind))} {name}"
            for kind, name in (
                ("tool", "tools"),
                ("resource", "resources"),
                ("template", "patterns for resources"),
                ("prompt", "prompts"),
            )
        ]
        yield Finding(OK, f"Offers {', '.join(counts[:-1])} and {counts[-1]}")

    def _isolation(self, home: Home) -> Iterator[Finding]:
        """Start a plugin that does nothing, to see how well plugins are contained."""
        from tempfile import TemporaryDirectory

        from ..kit.loader import read_needs
        from ..sandbox.plugins import PluginFolder

        with TemporaryDirectory(dir=home.data, prefix=".doctor-") as place:
            path = os.path.join(place, "nothing.py")
            with open(path, "w", encoding="utf-8"):
                pass
            folder = PluginFolder(place, data=place)
            started = time.perf_counter()
            try:
                plugin = folder.plugin(path, folder.fingerprint(path), read_needs(path))
                ready = folder.sandbox.load(plugin)
            except (HallwayError, ValueError) as exc:
                yield Finding(FIX, f"Plugins cannot be started: {exc}")
                return
            finally:
                took = (time.perf_counter() - started) * 1000
                folder.stop()
            if not folder.sandbox.isolate:
                yield Finding(
                    NOTE,
                    "This system does not allow other processes, so plugins run inside the server",
                    "It cannot protect itself from those that crash or never end.",
                )
                return
        limits = [
            text
            for name, text in (("memory_limited", "memory"), ("network_blocked", "network"))
            if ready.get(name)
        ]
        kept = f", and the kernel limits their {' and '.join(limits)}" if limits else ""
        text = f"Plugins run in processes of their own, which start in {took:.0f} ms{kept}"
        yield Finding(OK, text)

    def _needs(self, home: Home, broken: set[str]) -> Iterator[Finding]:
        """What plugins want to use, but which is not there."""
        from ..kit.loader import read_needs
        from ..sandbox.needs import Needs
        from ..sandbox.plugins import PluginFolder

        for path in PluginFolder(home.plugins, data=home.data).units():
            if path in broken:
                continue
            name = os.path.basename(path)
            needs = Needs(read_needs(path))
            for program in needs.programs if isinstance(needs.programs, list) else ():
                if not _find_program(program):
                    package = "termux-api" if program.startswith("termux-") else program
                    advice = f"Maybe this installs it: pkg install {package}"
                    yield Finding(
                        FIX,
                        f"{name} needs the program {program}, which is missing",
                        advice if paths.is_termux() else "",
                    )
            for variable in needs.env:
                if not os.environ.get(variable):
                    yield Finding(
                        NOTE,
                        f"{name} would like to know ${variable}, which has no value",
                        f"Give it one with: hallway secret {variable}",
                    )
            for place in dict.fromkeys((*needs.read, *needs.write)):
                problem = _why_not(place)
                if problem is not None:
                    yield Finding(NOTE, f"{name} wants to use {place}. {problem}")

    # -- connectors --------------------------------------------------------

    def connectors(self) -> Iterator[Finding]:
        """Open each of them, as if somebody wanted to use it."""
        app = self.app
        if app is None:
            yield Finding(NOTE, "Skipped")
            return
        assert app.manifest is not None
        problems = [
            problem
            for name, problem in app.manifest.problems.items()
            if name.startswith("connectors.")
        ]
        for problem in problems:
            yield Finding(FIX, problem)
        known = app.connectors.status()
        if not known and not problems:
            yield Finding(OK, "Nothing, which is fine. To change that: hallway plug")
        for name, status in known.items():
            if status["state"] == "off":
                yield Finding(NOTE, f"{name} is switched off")
                continue
            if f"connectors.{name}" in app.manifest.problems:
                continue
            started = time.perf_counter()
            try:
                app.connectors.refresh(name)
            except HallwayError as exc:
                text = str(exc)
                yield Finding(FIX, text if name in text else f"{name}: {text}")
                continue
            took = (time.perf_counter() - started) * 1000
            offers = sum(map(len, app.connectors.status()[name]["offers"].values()))
            offered = f" and offers {offers} thing{'' if offers == 1 else 's'}" if offers else ""
            yield Finding(OK, f"{name} works{offered} ({took:.0f} ms)")

    # -- the server in the background --------------------------------------

    def background(self) -> Iterator[Finding]:
        from ..background import autostart, control
        from ..background.logfile import last_lines

        home = self.home
        if home is None:
            yield Finding(NOTE, "Skipped")
            return
        state = control.status(home.path)
        if state is None:
            last = last_lines(home.log, 1)
            if last and " stopped" not in last[0]:
                yield Finding(
                    LOOK,
                    "It does not run any more, although nobody has stopped it. Its last words: "
                    f"{last[0]}",
                    "Android ends programs without telling them why." if paths.is_android() else "",
                )
            else:
                yield Finding(OK, "It does not run. Programs that need it start it")
        elif "since" not in state:
            yield Finding(
                FIX,
                f"It runs as process {state['pid']}, but does not answer",
                "Try: hallway stop, and then: hallway start",
            )
        else:
            yield Finding(OK, f"It runs as process {state['pid']}")
            for problem in state["problems"].values():
                yield Finding(FIX, problem)
            if state["version"] != __version__:
                text = f"It still has version {state['version']}"
                yield Finding(NOTE, text, "Renew it with: hallway restart")
        if autostart.is_on():
            yield Finding(
                LOOK,
                "It starts together with the phone, if the app Termux:Boot is there",
                "Install it from the same source as Termux, open it once, and allow it to run in "
                "the background as well.",
            )


def _why_not(place: str) -> str | None:
    try:
        path = paths.expand_path(place)
    except ToolError as exc:
        return str(exc)
    return paths.why_not(path)


def _find_program(name: str) -> bool:
    from shutil import which

    return which(name) is not None


def _size(number: float) -> str:
    """In units of 1000, as phones show it."""
    for unit in ("bytes", "kB", "MB"):
        if number < 1000:
            return f"{number:.0f} {unit}"
        number /= 1000
    return f"{number:.1f} GB" if number < 100 else f"{number:.0f} GB"
