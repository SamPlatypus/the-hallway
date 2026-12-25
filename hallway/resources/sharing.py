"""Sharing folders, databases, web services and facts about the phone.

Whatever is shared becomes resources, and tools if there are useful ones.
"""

from __future__ import annotations

import os

from ..device.paths import expand_path
from ..errors import ConfigError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any

    from .databases import Databases, SharedDatabase
    from .feature import Resources
    from .file_tools import Files
    from .files import SharedFolder
    from .local_api import SharedApi
    from .phone import SharedPhone


class Sharing:
    """What an application shares, as :attr:`Hallway.share`::

        app.share.folder("documents:")
        app.share.folder("~/notes", write=True)
        app.share.database("~/budget.db")
        app.share.api("syncthing", "http://localhost:8384/rest")
        app.share.phone()

    Everything can be added at any time, also while the server is running.
    """

    def __init__(
        self,
        tools: Any,
        resources: Resources,
        *,
        keep: str = "",
        closed: Iterable[str] = (),
        data: str = "",
    ) -> None:
        """
        ``keep`` is a folder for the old versions of files that a model replaces.
        ``closed`` are the folders that belong to the server itself, such as those
        with plugins. ``data`` is the one in there that may be shared by name.
        """
        self._tools = tools
        self._resources = resources
        self._keep = keep
        self._closed = list(closed)
        self._data = data
        # If the end of a result was cut off, so was what a model has to know to
        # get the rest. So the tools have to stay below the general limit.
        self._max_text = max(500, min(16_000, tools.max_text - 500))
        self._files: Files | None = None
        self._databases: Databases | None = None
        self._phones: list[SharedPhone] = []
        self.apis: list[SharedApi] = []

    @property
    def folders(self) -> list[SharedFolder]:
        return [] if self._files is None else list(self._files.folders)

    @property
    def databases(self) -> list[SharedDatabase]:
        return [] if self._databases is None else list(self._databases.databases)

    def folder(
        self,
        path: str,
        name: str = "",
        *,
        write: bool = False,
        description: str | None = None,
        max_bytes: int = 4_000_000,
    ) -> SharedFolder:
        """Let clients read the files in a folder, and change them if ``write``.

        ``max_bytes`` is the most that is read of one file at once.
        """
        from .file_tools import Files
        from .files import SharedFolder, is_inside

        full = os.path.realpath(expand_path(path))
        is_data = bool(self._data) and is_inside(full, os.path.realpath(self._data))
        folder = SharedFolder(
            path,
            name,
            write=write,
            description=description,
            max_bytes=max_bytes,
            closed=() if is_data else self._closed,
        )
        if self._files is None:
            self._files = Files(keep=self._keep, max_text=self._max_text)
            self._resources.short_names = self._files.address
            self._resources.locate = self._files.locate
        self._files.add(folder)
        self._resources.add(*folder.resources())
        # The descriptions contain the names of all folders.
        self._tools.add(*self._files.tools())
        return folder

    def database(
        self,
        path: str,
        name: str = "",
        *,
        description: str | None = None,
        tables: Iterable[str] | None = None,
    ) -> SharedDatabase:
        """Let clients read an SQLite database, or only some of its tables."""
        from .databases import Databases, SharedDatabase

        if self._databases is None:
            self._databases = Databases(max_text=self._max_text)
        shown = None if tables is None else list(tables)
        database = SharedDatabase(path, name, description=description, tables=shown)
        self._databases.add(database)
        self._resources.add(*database.resources())
        self._tools.add(*self._databases.tools())
        return database

    def api(
        self,
        name: str,
        url: str,
        *,
        description: str | None = None,
        endpoints: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        only_endpoints: bool = False,
        max_bytes: int = 2_000_000,
    ) -> SharedApi:
        """Let clients ask a web service on this phone or in the local network.

        See :class:`SharedApi` for the options.
        """
        from .local_api import SharedApi

        api = SharedApi(
            name,
            url,
            description=description,
            endpoints=endpoints,
            headers=headers,
            only_endpoints=only_endpoints,
            max_bytes=max_bytes,
        )
        if any(other.name == api.name for other in self.apis):
            raise ConfigError(f"two web services are called {api.name}")
        self._resources.add(*api.resources())
        self.apis = [*self.apis, api]
        return api

    def phone(self, *private: str) -> SharedPhone:
        """Tell clients about the battery, the memory and so on.

        What says something about a person has to be named: ``"clipboard"``,
        ``"location"``, ``"wifi"``, ``"contacts"``, ``"notifications"``,
        ``"messages"`` or ``"calls"``.
        """
        from .phone import SharedPhone

        phone = SharedPhone(private)
        self._resources.add(*phone.resources())
        self._tools.add(*phone.tools())
        self._phones = [*self._phones, phone]
        return phone

    def remove(self, name: str) -> bool:
        """Stop sharing the folder, database or web service with this name.

        ``"phone"`` also stands for the facts about the phone.
        """
        groups: list[tuple[Any, str]] = [
            (self._files, "folders"),
            (self._databases, "databases"),
            (self, "apis"),
            (self, "_phones"),
        ]
        for group, things in groups:
            for thing in getattr(group, things, ()):
                if thing.name.lower() == name.lower():
                    self._withdraw(thing, group, things)
                    return True
        return False

    def _withdraw(self, thing: Any, group: Any, things: str) -> None:
        self._resources.remove(*(resource.uri for resource in thing.resources()))
        owner = thing if group is self else group
        before = owner.tools() if hasattr(owner, "tools") else []
        # A new list, because calls may be going through the old one.
        left = [other for other in getattr(group, things) if other is not thing]
        setattr(group, things, left)
        # The rest of the group needs the tools, but with other descriptions.
        after = owner.tools() if before and left else []
        kept = {tool.name for tool in after}
        self._tools.remove(*(tool.name for tool in before if tool.name not in kept))
        if after:
            self._tools.add(*after)
        if not self.folders:
            self._resources.short_names = self._resources.locate = None
