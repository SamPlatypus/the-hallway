"""``config.json``: what a server offers and how it runs.

The file is in the home directory of the server. With it, a server needs no
options, so that it can start by itself when the phone does, and be copied to
another phone. Nobody has to edit it: ``hallway share`` and ``hallway config``
do that, which is easier than writing JSON with the keyboard of a phone.

All settings are optional, and :data:`SETTINGS` describes them.
"""

from __future__ import annotations

import json
import os
import re

from .device.paths import name_of, shorten
from .errors import ConfigError, HallwayError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any, TextIO


def _text(description: str, **more: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **more}


def _switch(description: str, default: bool) -> dict[str, Any]:
    return {"type": "boolean", "description": description, "default": default}


def _number(description: str, default: float, minimum: float = 0) -> dict[str, Any]:
    kind = "integer" if isinstance(default, int) else "number"
    return {"type": kind, "description": description, "default": default, "minimum": minimum}


def _several(description: str, items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "description": description, "items": items, "default": []}


def _group(description: str, properties: dict[str, Any], *required: str) -> dict[str, Any]:
    found = {"type": "object", "description": description, "properties": properties}
    return {**found, "required": list(required)} if required else found


_NAME = _text("What clients call it", minLength=1)
_DESCRIPTION = _text("What is in there, for the model")
_TEXTS = {"type": "object", "additionalProperties": {"type": "string"}}

#: A JSON Schema of the file, with a description of every setting.
SETTINGS = _group(
    "The settings of a Hallway server",
    {
        "name": _text("How the server calls itself", default="hallway", minLength=1),
        "instructions": _text("What a model should know about this server"),
        "folders": _several(
            "Folders that clients may read, and maybe change",
            _group(
                "A folder, or only its path",
                {
                    "path": _text("Such as documents:letters or ~/notes", minLength=1),
                    "name": _NAME,
                    "write": _switch("Whether clients may change the files", False),
                    "description": _DESCRIPTION,
                },
                "path",
            ),
        ),
        "databases": _several(
            "SQLite databases that clients may query",
            _group(
                "A database, or only its path",
                {
                    "path": _text("The file", minLength=1),
                    "name": _NAME,
                    "description": _DESCRIPTION,
                    "tables": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Only these tables can be seen",
                    },
                },
                "path",
            ),
        ),
        "apis": {
            "type": "object",
            "description": "Web services on the phone or in the local network, by name",
            "default": {},
            "additionalProperties": _group(
                "A web service, or only its address",
                {
                    "url": _text("Such as http://localhost:8384/rest", minLength=1),
                    "description": _DESCRIPTION,
                    "headers": {**_TEXTS, "description": "Sent along, such as a password: $NAME"},
                    "endpoints": {**_TEXTS, "description": "Paths, and what they are good for"},
                    "only_endpoints": _switch("Whether other paths are refused", False),
                },
                "url",
            ),
        },
        "connectors": {
            "type": "object",
            "description": "What is plugged in, by name: other MCP servers, programs, web "
            "services, the phone. See: hallway plug",
            "default": {},
            "additionalProperties": {"type": "object"},
        },
        "phone": {
            "type": ["boolean", "array"],
            "items": {"type": "string"},
            "description": "Tell clients about battery, memory and storage. A list adds what is "
            "private, such as clipboard or location",
            "default": False,
        },
        "model": {
            "type": ["boolean", "string"],
            "description": "A language model that answers the steps of prompts and what tools "
            "ask: its address, or on for http://127.0.0.1:8080",
            "default": False,
        },
        "model_key": _text("The password of the model. $NAME takes it from a variable"),
        "model_thinks": _switch(
            "Whether the model may think before it answers, if it can. That takes a phone a "
            "minute or more",
            False,
        ),
        "ask_by_notification": _switch(
            "Whether the question of a tool becomes a notification if the app in use cannot "
            "show it",
            True,
        ),
        "chat": _group(
            "What a model may do in a chat with the user",
            {
                "system": _text("Who the model is, such as: You are a friendly pirate"),
                "allow": {
                    "type": ["boolean", "array"],
                    "items": {"type": "string"},
                    "description": "Tools that it may use without asking, although they change "
                    "something. on: all of them",
                    "default": False,
                },
            },
        ),
        "events": _group(
            "What happens on the phone",
            {
                "share": {
                    "type": ["boolean", "array"],
                    "items": {"type": "string"},
                    "description": "Events that clients may see, such as lamp.*. on: all of them",
                    "default": False,
                },
                "keep": _number("How many events are remembered", 1000, 10),
            },
        ),
        "plugins": _several("More folders with plugins", {"type": "string"}),
        "prompts": _several("More folders with prompts", {"type": "string"}),
        "builtin": _switch("Whether to offer the tools now and calculate", True),
        "limits": _group(
            "What tools may use up",
            {
                "timeout": _number("Seconds that a call may take", 30, 1),
                "memory_mb": _number("Memory of a plugin, in megabytes", 256, 32),
                "processes": _number("How many plugins may have a process", 3, 1),
                "idle_seconds": _number("How long a process stays without work", 60, 1),
                "calls_per_minute": _number("Calls of tools by one client. 0: any number", 120),
                "max_text": _number("Characters in the result of a tool", 20_000, 500),
            },
        ),
        "power": _group(
            "When to go easy on the phone",
            {
                "saving_below": _number("Save energy when the battery is at this percentage", 20),
                "hot_above": _number("The same when the battery has this temperature", 45),
                "min_memory": _number("Save memory when only this percentage of it is left", 8),
            },
        ),
        "background": _group(
            "The server that hallway start runs",
            {
                "http": {
                    "type": ["boolean", "integer"],
                    "description": "Whether apps and web pages can connect, or at which port",
                    "default": True,
                    "minimum": 1024,  # Android keeps the others for itself
                    "maximum": 65535,
                },
                "password": _switch("Whether they need the password in the file token", True),
                "wake_lock": _switch("Whether to keep the phone awake, which costs energy", False),
                "log": {
                    "enum": ["debug", "info", "warning", "error"],
                    "description": "How much to write into server.log",
                    "default": "info",
                },
            },
        ),
    },
)
#: What a server can only change by starting again.
FIXED = ("name", "plugins", "prompts", "limits", "power", "background")

_YES = ("on", "yes", "true")
_NO = ("off", "no", "false")
_VARIABLE = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})")


class Config:
    """The content of a ``config.json``. Raises :class:`ConfigError` if it is wrong."""

    def __init__(self, values: Any = None, path: str = "") -> None:
        self.path = path
        #: As in the file, where a folder can be a mere path.
        self.values: dict[str, Any] = {} if values is None else values
        #: Names of settings that do not exist. They are ignored, because the
        #: file may come from a newer version.
        self.unknown: list[str] = []
        self._full: dict[str, Any] = {}
        self._check()

    @classmethod
    def read(cls, path: str) -> Config:
        try:
            with open(path, encoding="utf-8") as file:
                text = file.read()
        except FileNotFoundError:
            return cls(path=path)
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"{shorten(path)} cannot be read: {exc}") from None
        try:
            return cls(json.loads(text), path)
        except ConfigError as exc:
            raise ConfigError(f"{shorten(path)}: {exc}") from None
        except ValueError as exc:
            raise ConfigError(f"{shorten(path)}: {_explain(exc, text)}") from None

    def write(self) -> None:
        """Save it. A crash in the middle leaves the old version."""
        text = json.dumps(self.values, ensure_ascii=False, indent=2) + "\n"
        temporary = f"{self.path}.new"
        try:
            with _open_private(temporary) as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            raise ConfigError(f"{shorten(self.path)} cannot be written: {exc.strerror}") from None

    def _check(self) -> None:
        if self.values == {}:
            self._full = {}
            return  # as on every phone where nobody has changed anything yet
        from .registry.schema import Schema

        full = _complete(self.values)
        problems = Schema(SETTINGS).problems(full)
        if problems:
            raise ConfigError(str(problems[0]))
        self._full = full
        self.unknown = list(_unknown(full, SETTINGS))

    # -- single settings -------------------------------------------------

    def __getitem__(self, key: str) -> Any:
        """The value of a setting such as ``limits.timeout``, or its default."""
        schema = describe(key)
        if "properties" in schema:
            return {name: self[f"{key}.{name}"] for name in schema["properties"]}
        value: Any = self._full
        for name in key.split("."):
            value = value.get(name) if isinstance(value, dict) else None
        return schema.get("default") if value is None else value

    def is_set(self, key: str) -> bool:
        value: Any = self.values
        for name in key.split("."):
            if not isinstance(value, dict) or name not in value:
                return False
            value = value[name]
        return True

    def set(self, key: str, value: Any) -> None:
        """Change a setting. A text becomes whatever the setting needs."""
        if isinstance(value, str):
            value = parse(value, describe(key))
        self._change(key, value)

    def reset(self, key: str) -> None:
        """Go back to the default."""
        describe(key)
        if self.is_set(key):
            self._change(key, None)

    def _change(self, key: str, value: Any) -> None:
        values: dict[str, Any] = json.loads(json.dumps(self.values))
        *groups, name = key.split(".")
        target = values
        for group in groups:
            target = target.setdefault(group, {})
        if value is None:
            target.pop(name, None)
        else:
            target[name] = value
        if groups and not target:
            values.pop(groups[0], None)
        before, self.values = self.values, values
        try:
            self._check()
        except ConfigError:
            self.values = before
            raise

    # -- what clients may see --------------------------------------------

    def shares(self) -> list[tuple[str, dict[str, Any]]]:
        """Everything that is shared, as pairs of a kind and its options."""
        found = [("folder", entry) for entry in self["folders"]]
        found += [("database", entry) for entry in self["databases"]]
        found += [("api", {"name": name, **api}) for name, api in self["apis"].items()]
        phone = self["phone"]
        if phone is not False:
            found.append(("phone", {"private": [] if phone is True else phone}))
        return found

    def add(self, kind: str, options: dict[str, Any]) -> None:
        """Share something else, or the same with other options.

        A name that is given here stands for this from now on, and no longer for
        what had it before.
        """
        options = {name: value for name, value in options.items() if value not in (None, "", False)}
        if kind == "phone":
            known = self["phone"] if isinstance(self["phone"], list) else []
            self.set("phone", sorted({*known, *options.get("private", ())}) or True)
        elif kind == "api":
            name = options.pop("name")
            self.set("apis", {**self.values.get("apis", {}), name: options})
        else:
            key, path = f"{kind}s", options["path"]
            replaced = {path, self.namesake(kind, options) if "name" in options else path}
            others = [e for e in self.values.get(key, []) if _options(e)["path"] not in replaced]
            self.set(key, [*others, options if len(options) > 1 else path])

    def namesake(self, kind: str, options: dict[str, Any]) -> str:
        """The path of another folder or database that is shared with the same name.

        It is empty if there is none.
        """
        if kind not in ("folder", "database"):
            return ""
        name = _name(kind, options)
        for other in map(_options, self.values.get(f"{kind}s", [])):
            if name and other["path"] != options["path"] and _name(kind, other) == name:
                return str(other["path"])
        return ""

    def remove(self, name: str) -> bool:
        """Do not share what has this name or path any more."""
        wanted = name.lower()
        same = {wanted, shorten(name).lower()}  # the shell replaces ~
        for key in ("folders", "databases"):
            entries = self.values.get(key, [])
            left = [entry for entry in entries if not same & _names(entry)]
            if len(left) < len(entries):
                self._change(key, left or None)
                return True
        for api in self.values.get("apis", {}):
            if api.lower() == wanted:
                others = {k: v for k, v in self.values["apis"].items() if k != api}
                self._change("apis", others or None)
                return True
        if wanted == "phone" and self["phone"] is not False:
            self.reset("phone")
            return True
        return False

    # -- what is plugged in ------------------------------------------------

    def plug(self, name: str, settings: dict[str, Any]) -> None:
        """Set up a connector, in place of another one with this name."""
        short: Any = settings or True
        if [*settings] == ["use"] or ([*settings] == ["url"] and "://" in settings["url"]):
            [short] = settings.values()
        self._change("connectors", {**self.values.get("connectors", {}), name: short})

    def unplug(self, name: str) -> bool:
        """Take a connector away. False if there is none with this name."""
        known = self.values.get("connectors", {})
        if name not in known:
            return False
        others = {key: value for key, value in known.items() if key != name}
        self._change("connectors", others or None)
        return True


def _options(entry: Any) -> dict[str, Any]:
    """A folder or a database may be a mere path in the file."""
    return {"path": entry} if isinstance(entry, str) else entry


def _name(kind: str, options: dict[str, Any]) -> str:
    """What clients call a folder or a database, in small letters."""
    name = options.get("name", "")
    if not name:
        try:
            name = name_of(options["path"])
        except HallwayError:  # there is no memory card
            return ""
        if kind == "database":
            name = name.partition(".")[0]
    return str(name).lower()


def _names(entry: Any) -> set[str]:
    """What a person may call a folder or a database."""
    options = _options(entry)
    path = options["path"]
    try:
        usual = name_of(path)
    except HallwayError:  # there is no memory card
        usual = path
    names = {path, options.get("name") or usual, os.path.splitext(usual)[0]}
    return {name.lower() for name in names}


def describe(key: str) -> dict[str, Any]:
    """The schema of a setting such as ``limits.timeout``."""
    schema: dict[str, Any] = SETTINGS
    for name in key.split("."):
        known = schema.get("properties", {})
        if name not in known:
            from difflib import get_close_matches

            similar = get_close_matches(key, list(keys()), n=1)
            hint = f". Did you mean {similar[0]}?" if similar else ""
            raise ConfigError(f"there is no setting {key}{hint}")
        schema = known[name]
    return schema


def keys(schema: dict[str, Any] = SETTINGS, start: str = "") -> Iterator[str]:
    """The names of all settings, such as ``limits.timeout``."""
    for name, inner in schema["properties"].items():
        if "properties" in inner:
            yield from keys(inner, f"{start}{name}.")
        else:
            yield f"{start}{name}"


# -- reading what people write -------------------------------------------


def _complete(values: Any) -> Any:
    """Write short forms in full: a path becomes ``{"path": path}``."""
    if not isinstance(values, dict):
        return values
    full = dict(values)
    for key in ("folders", "databases"):
        entries = full.get(key)
        if isinstance(entries, str):
            entries = [entries]
        if isinstance(entries, list):
            full[key] = [{"path": each} if isinstance(each, str) else each for each in entries]
    apis = full.get("apis")
    if isinstance(apis, dict):
        full["apis"] = {
            name: {"url": api} if isinstance(api, str) else api for name, api in apis.items()
        }
    connectors = full.get("connectors")
    if isinstance(connectors, dict):
        full["connectors"] = {name: _connector(each) for name, each in connectors.items()}
    return full


def _connector(settings: Any) -> Any:
    if isinstance(settings, bool):
        return {} if settings else {"disabled": True}
    if isinstance(settings, str):
        return {"url" if "://" in settings else "use": settings}
    return settings


def _unknown(value: Any, schema: dict[str, Any], start: str = "") -> Iterator[str]:
    """The names in a value that the schema does not know."""
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _unknown(item, schema.get("items", {}), f"{start.rstrip('.')}[{index}].")
    if not isinstance(value, dict):
        return
    known = schema.get("properties")
    others = schema.get("additionalProperties", {})
    for name, item in value.items():
        if known is None:
            yield from _unknown(item, others, f"{start}{name}.")
        elif name in known:
            yield from _unknown(item, known[name], f"{start}{name}.")
        else:
            yield f"{start}{name}"


def parse(text: str, schema: dict[str, Any]) -> Any:
    """What a person means who writes ``off``, ``8765`` or ``clipboard,location``."""
    from .tools.repair import repair, types_of

    kinds = types_of(schema)
    if "boolean" in kinds and text.strip().lower() in (*_YES, *_NO):
        return text.strip().lower() in _YES
    if "array" in kinds and "string" not in kinds and text.lstrip()[:1] not in ("[", "{"):
        return [part.strip() for part in text.split(",") if part.strip()]
    return repair({"value": text}, {"properties": {"value": schema}}).get("value", text)


def _explain(exc: ValueError, text: str) -> str:
    """Where the mistake is. The keyboards of phones like to change quotes."""
    if not isinstance(exc, json.JSONDecodeError):
        return str(exc)
    if text[exc.pos : exc.pos + 1] in tuple("“”„«»‘’'"):
        return f'line {exc.lineno}: use " and not {text[exc.pos]}'
    return f"line {exc.lineno}: {exc.msg}"


# -- variables -----------------------------------------------------------


#: What was put into the environment of this process.
_loaded: dict[str, str] = {}


def load_variables(path: str) -> None:
    """Add the variables in a file to those of this process.

    When the phone starts a server, there is no shell that has set any. Those
    that the shell did set count more than the file.
    """
    for name, value in read_variables(path).items():
        if os.environ.get(name, "") in ("", _loaded.get(name)):
            os.environ[name] = _loaded[name] = value


def own_environment() -> dict[str, str]:
    """The variables of this process without those that came from a file."""
    return {name: value for name, value in os.environ.items() if _loaded.get(name) != value}


def read_variables(path: str) -> dict[str, str]:
    """The variables in a file with lines such as ``LAMP_TOKEN=abc``."""
    found = {}
    try:
        with open(path, encoding="utf-8") as file:
            for line in file:
                name, equals, value = line.strip().removeprefix("export ").partition("=")
                value = value.strip()
                if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if equals and name.strip().isidentifier():
                    found[name.strip()] = value
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{shorten(path)} cannot be read: {exc}") from None
    return found


def write_variables(path: str, variables: dict[str, str]) -> None:
    with _open_private(path) as file:
        file.writelines(f"{name}={value}\n" for name, value in variables.items())


def _open_private(path: str) -> TextIO:
    """Write a file that nobody else may read."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return open(fd, "w", encoding="utf-8")


def fill_in(text: str) -> str:
    """Replace ``$NAME`` by the variable. Raises :class:`ConfigError` without one."""

    def value(match: re.Match[str]) -> str:
        name = match[1] or match[2]
        if name not in os.environ:
            raise ConfigError(f"there is no variable {name}. Set it with: hallway secret {name}")
        return os.environ[name]

    return _VARIABLE.sub(value, text)
