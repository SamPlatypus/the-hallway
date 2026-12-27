"""Who decides whether a model may change something.

Tools that only read are free to use, and so are those that their author calls
harmless. For all others the user is asked, once per call or once and for all.
"""

from __future__ import annotations

from ..errors import ToolError
from ..protocol.versions import META_ASKS, META_VIA

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from typing import Any

    from ..home import Home
    from ..server.cancel import CancelToken
    from .form import Call

YES, ALWAYS, NO = "Yes", "Always", "No"
#: How long a notification waits for the user.
SECONDS = 90.0


class ChatSettings:
    """What was decided about chats with this server."""

    __slots__ = ("allow", "remember", "system")

    def __init__(self, home: Home | None = None) -> None:
        #: Tells the model who it is, if an app does not.
        self.system = ""
        #: Tools that may be used without asking, or True for all of them.
        self.allow: bool | Collection[str] = ()
        #: Called with the name of a tool that is always allowed from now on.
        self.remember: Callable[[str], object] | None = None
        if home is not None:
            self.follow(home)

    def follow(self, home: Home) -> None:
        """Do what the ``config.json`` of a home says."""
        from ..config import Config

        def remember(name: str) -> None:
            config = Config.read(home.config)
            allow = config["chat.allow"]
            if allow is not True and name not in (allow or ()):
                config.set("chat.allow", [*(allow or ()), name])
                config.write()

        config = Config.read(home.config)
        self.system = config["chat.system"] or ""
        self.allow = config["chat.allow"]
        self.remember = remember

    def allows(self, name: str) -> bool:
        return self.allow is True or (self.allow is not False and name in self.allow)

    def how_to_allow(self, name: str) -> str:
        """What to tell a user who cannot be asked."""
        names = ",".join([*(() if isinstance(self.allow, bool) else self.allow), name])
        return f"This has to be allowed first, with: hallway config chat.allow {names}"

    def always(self, name: str) -> None:
        """Do not ask for this tool any more."""
        if self.allows(name):
            return
        self.allow = [*(self.allow or ()), name] if not isinstance(self.allow, bool) else [name]
        if self.remember is not None:
            self.remember(name)


def is_harmless(tool: dict[str, Any]) -> bool:
    """Whether a tool can be used without asking anybody."""
    hints = tool.get("annotations") or {}
    if hints.get("readOnlyHint"):
        return True
    # Such as a flashlight: nothing is lost, and nobody else is concerned.
    return hints.get("destructiveHint") is False and hints.get("openWorldHint") is False


def _asks_itself(tool: dict[str, Any]) -> bool:
    """Whether the user is asked anyway. Another server may claim that too easily."""
    meta = tool.get("_meta") or {}
    return meta.get(META_ASKS) is True and META_VIA not in meta


class Approval:
    """Decides about the calls of a model.

    ``ask`` shows the question and returns ``Yes``, ``Always`` or ``No``. Without
    it, the question is a notification of the phone.
    """

    def __init__(
        self,
        settings: ChatSettings,
        *,
        ask: Callable[[Call], str] | None = None,
        cancel: CancelToken | None = None,
    ) -> None:
        self._settings = settings
        self._ask = ask or self._notify
        self._cancel = cancel

    def __call__(self, call: Call, tool: dict[str, Any]) -> bool | str:
        """Whether the model may do it. A text says why not."""
        if is_harmless(tool) or self._settings.allows(call.name) or _asks_itself(tool):
            return True
        answer = self._ask(call)
        if answer == ALWAYS:
            self._settings.always(call.name)
        if answer in (YES, ALWAYS, NO):
            return answer != NO
        return answer

    def _notify(self, call: Call) -> str:
        from ..device import question

        how = self._settings.how_to_allow(call.name)
        if not question.is_possible():
            return how
        try:
            answer = question.ask(
                "May the assistant do this?",
                str(call),
                (YES, ALWAYS, NO),
                seconds=SECONDS,
                cancel=self._cancel,
            )
        except ToolError:
            return how
        return answer or "Nobody has answered the notification about it, so nothing was done."
