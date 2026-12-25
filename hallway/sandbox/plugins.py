"""A folder of plugins: Python files that offer tools, resources and prompts."""

from __future__ import annotations

import os

from .. import log
from ..device.paths import expand_path, is_android, is_shared, shorten
from ..errors import Unavailable
from ..kit.inline import SHORT_SECONDS, abilities, client_name
from ..registry.definitions import KINDS
from ..registry.folder import Folder
from ..registry.registry import Entry
from ..server.inner import InnerRequest
from .needs import Needs
from .pool import Plugin, Sandbox

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..registry.registry import Registry
    from ..server.context import RequestContext

_log = log.get("plugins")


class PluginFolder(Folder):
    """Publishes what the plugins in a directory define. Runs them in a sandbox.

    Add it to a registry with :meth:`Registry.add_folder`. ``data`` is where
    each plugin gets a directory for its own files.
    """

    def __init__(
        self,
        path: str,
        *,
        data: str | None = None,
        sandbox: Sandbox | None = None,
        priority: int = 10,
    ) -> None:
        super().__init__(path, self._load, priority=priority)
        own = os.path.join(self.path, ".data") if data is None else expand_path(data)
        self.data = os.path.abspath(own)
        self.sandbox = sandbox or Sandbox()
        self.registry: Registry | None = None

    def start(self, registry: Registry) -> None:
        self.registry = registry
        if is_android() and is_shared(self.path):
            _log.warning("other apps can change the plugins in %s", shorten(self.path))
        self.sandbox.start(registry.server)

    def stop(self) -> None:
        self.sandbox.stop()

    def plugin(self, path: str, fingerprint: str, needs: Any) -> Plugin:
        return _FolderPlugin(self, path, fingerprint, Needs(needs))

    def _load(self, path: str, fingerprint: str) -> tuple[list[Entry], dict[str, Any]]:
        from ..kit.loader import read_needs

        plugin = self.plugin(path, fingerprint, read_needs(path))
        entries = [
            Entry(item["kind"], item["definition"], extra=item["extra"])
            for item in self.sandbox.load(plugin)["items"]
        ]
        if not entries:
            _log.warning("%s offers nothing; is there an @tool missing?", plugin.label)
        rights = plugin.needs.describe()
        _log.info("%s may %s", plugin.label, "; ".join(rights) or "only use its own folder")
        info = {"needs": plugin.needs.to_dict()}
        self.bind(path, fingerprint, info, entries)
        return entries, info

    def bind(self, path: str, fingerprint: str, info: dict[str, Any], entries: list[Entry]) -> None:
        plugin = self.plugin(path, fingerprint, info["needs"])
        for entry in entries:
            entry.target = PluginTarget(self.sandbox, plugin, entry)


class _FolderPlugin(Plugin):
    def __init__(self, folder: PluginFolder, path: str, fingerprint: str, needs: Needs) -> None:
        name = os.path.splitext(os.path.basename(path))[0]
        super().__init__(path, fingerprint, needs, os.path.join(folder.data, name))
        self._folder = folder

    def _source_error(self) -> str | None:
        registry = self._folder.registry
        source = None if registry is None else registry.source(self.path)
        if source is None or source.fingerprint != self.fingerprint:
            return None
        return source.error

    def check(self) -> None:
        if self._folder.fingerprint(self.path) != self.fingerprint:
            # What the client knows about the tool may not be true any more.
            error = self._source_error()
            raise Unavailable(
                f"{self.label} has a mistake: {error}"
                if error
                else f"{self.label} has just changed; try again"
            )

    def is_last_good(self) -> bool:
        return self._source_error() is not None

    def resolved_needs(self) -> dict[str, Any]:
        return self.needs.resolved()


class PluginTarget:
    """Carries out the calls for one tool, resource or prompt of a plugin."""

    __slots__ = ("_harmless", "_key", "_kind", "_sandbox", "_seconds", "plugin")

    def __init__(self, sandbox: Sandbox, plugin: Plugin, entry: Entry) -> None:
        self.plugin = plugin
        self._sandbox = sandbox
        self._kind = entry.kind
        self._key: str = entry.definition.get(KINDS[entry.kind].key, "")
        self._harmless = entry.is_harmless
        self._seconds: float | None = (
            entry.extra.get("timeout", sandbox.limits.call_seconds) or None
        )

    @property
    def data_dir(self) -> str:
        """The folder that belongs to the plugin."""
        return self.plugin.data_dir

    def serve(
        self, params: dict[str, Any], request: RequestContext, action: str = "handle"
    ) -> dict[str, Any]:
        """Let the plugin do its work, or another ``action`` of an :class:`Item`."""
        seconds = self._seconds
        if seconds is not None and action != "handle":
            seconds = min(seconds, SHORT_SECONDS)
        message = {
            "action": action,
            "kind": self._kind,
            "key": self._key,
            "params": params,
            "seconds": seconds,
            "abilities": sorted(abilities(request)),
            "client": client_name(request),
            "max_text": request.max_text,
            "inner": isinstance(request, InnerRequest),
            "harmless": self._harmless,
        }
        return self._sandbox.call(self.plugin, message, request)
