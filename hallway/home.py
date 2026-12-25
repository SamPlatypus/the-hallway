"""The directory in which a server keeps its files."""

from __future__ import annotations

import os
import time

from .device.paths import expand_path, is_android, is_shared, private_folder
from .errors import ConfigError


class Home:
    """The directory in which a server keeps its files.

    Usually ``~/.hallway``, or what ``HALLWAY_HOME`` says.
    """

    def __init__(self, path: str | None = None) -> None:
        chosen = path or os.environ.get("HALLWAY_HOME") or f"{private_folder()}/.hallway"
        self.path = os.path.abspath(expand_path(chosen))
        if is_android() and is_shared(self.path):
            raise ConfigError(
                f"{chosen} cannot be the home of a server, because other apps could change the "
                "plugins there. Use a folder below ~"
            )
        #: Python files that offer tools, resources and prompts.
        self.plugins = os.path.join(self.path, "plugins")
        #: Text files that are prompts.
        self.prompts = os.path.join(self.path, "prompts")
        #: Python files with kinds of connectors, see :mod:`hallway.connectors`.
        self.connectors = os.path.join(self.path, "connectors")
        #: One directory per plugin, for the plugin's own files.
        self.data = os.path.join(self.path, "data")
        self.registry = os.path.join(self.path, "registry.db")
        self.socket = os.path.join(self.path, "server.sock")
        #: Of the server in the background, see :mod:`hallway.background`.
        self.lock = os.path.join(self.path, "server.lock")
        self.log = os.path.join(self.path, "server.log")
        self.token = os.path.join(self.path, "token")
        self.secret = os.path.join(self.path, "secret")
        self.identity = os.path.join(self.path, "id")
        #: The settings, see :mod:`hallway.config`.
        self.config = os.path.join(self.path, "config.json")
        #: Variables that plugins and settings need, such as passwords.
        self.variables = os.path.join(self.path, "env")
        #: What has happened, see :mod:`hallway.events`.
        self.events = os.path.join(self.path, "events")
        #: What belongs to ``hallway llama``, and the password of its model.
        self.llama = os.path.join(self.path, "llama")
        self.model_key = os.path.join(self.llama, "key")

    def create(self) -> None:
        """Make sure that it exists. Nobody else may look into it."""
        os.makedirs(self.path, mode=0o700, exist_ok=True)
        for path in (self.plugins, self.prompts, self.data):
            os.makedirs(path, mode=0o700, exist_ok=True)

    def read_token(self) -> str:
        """The password for HTTP clients. Invented on first use."""
        return self._random_text(self.token)

    def read_model_key(self) -> str:
        """The password of the model that ``hallway llama`` starts. Invented on first use."""
        self.create()
        os.makedirs(self.llama, mode=0o700, exist_ok=True)
        return self._random_text(self.model_key)

    def read_secret(self) -> bytes:
        """Signs what clients have to bring back.

        Because it lasts, a person can take the time to answer a question of a
        tool, even if Android ends the server in the meantime.
        """
        try:
            return self._random_text(self.secret).encode()
        except OSError:
            return os.urandom(32)  # nothing can be written, so it is for this server only

    def read_identity(self) -> str:
        """Distinguishes the servers of this home from all others."""
        try:
            return self._random_text(self.identity)
        except OSError:
            return os.urandom(16).hex()

    def _random_text(self, path: str) -> str:
        """What a file contains. If it does not exist, it is written now."""
        for _ in range(50):
            try:
                with open(path, encoding="ascii") as file:
                    text = file.read().strip()
            except FileNotFoundError:
                self.create()
                text = os.urandom(16).hex()
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    continue
                try:
                    with open(fd, "w", encoding="ascii") as file:
                        file.write(text + "\n")
                except OSError:
                    os.unlink(path)
                    raise
            if text:
                return text
            time.sleep(0.02)  # another process is just writing it
        raise ConfigError(f"{path} is empty. Delete it, and there will be another one")
