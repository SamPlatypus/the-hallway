"""Hallway: a local-first Model Context Protocol (MCP) server framework for phones.

Importing this package is deliberately cheap. Public names are loaded the first
time they are used, because on a phone every module that is imported "just in
case" costs start-up time and memory that the language model needs more.
"""

from __future__ import annotations

__version__ = "0.1.0"

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .aio import AsyncClient as AsyncClient
    from .app import Hallway as Hallway
    from .client import Client as Client, ClientError as ClientError
    from .connectors.base import Connector as Connector
    from .device.model import LocalModel as LocalModel
    from .device.paths import expand_path as expand_path
    from .errors import (
        CannotAsk as CannotAsk,
        ConfigError as ConfigError,
        HallwayError as HallwayError,
        LifecycleError as LifecycleError,
        NotFound as NotFound,
        RpcError as RpcError,
        ToolError as ToolError,
        TransportError as TransportError,
    )
    from .events.event import Event as Event
    from .events.handler import on as on
    from .events.journal import EventLog as EventLog
    from .kit.content import (
        Audio as Audio,
        Embedded as Embedded,
        Image as Image,
        Link as Link,
        Result as Result,
        Text as Text,
    )
    from .kit.context import Context as Context
    from .kit.hints import Field as Field
    from .kit.reply import Reply as Reply
    from .prompts.feature import Prompts as Prompts
    from .prompts.files import PromptFolder as PromptFolder
    from .prompts.prompt import (
        Assistant as Assistant,
        Prompt as Prompt,
        TextPrompt as TextPrompt,
        User as User,
        prompt as prompt,
    )
    from .registry.definitions import DefinitionError as DefinitionError
    from .registry.folder import Folder as Folder
    from .registry.registry import Entry as Entry, Registry as Registry
    from .resources.feature import Resources as Resources
    from .resources.resource import Resource as Resource, resource as resource
    from .sandbox.plugins import PluginFolder as PluginFolder
    from .sandbox.pool import Sandbox as Sandbox, SandboxLimits as SandboxLimits
    from .server.core import Limits as Limits, Server as Server
    from .tools.feature import Tools as Tools
    from .tools.tool import Tool as Tool, tool as tool
    from .transport.http import HttpTransport as HttpTransport
    from .transport.stdio import StdioTransport as StdioTransport
    from .transport.unix import UnixTransport as UnixTransport

_EXPORTS = {
    "Assistant": "hallway.prompts.prompt",
    "AsyncClient": "hallway.aio",
    "Audio": "hallway.kit.content",
    "CannotAsk": "hallway.errors",
    "Client": "hallway.client",
    "ClientError": "hallway.client",
    "ConfigError": "hallway.errors",
    "Connector": "hallway.connectors.base",
    "Context": "hallway.kit.context",
    "DefinitionError": "hallway.registry.definitions",
    "Embedded": "hallway.kit.content",
    "Entry": "hallway.registry.registry",
    "Event": "hallway.events.event",
    "EventLog": "hallway.events.journal",
    "Field": "hallway.kit.hints",
    "Folder": "hallway.registry.folder",
    "Hallway": "hallway.app",
    "HallwayError": "hallway.errors",
    "HttpTransport": "hallway.transport.http",
    "Image": "hallway.kit.content",
    "LifecycleError": "hallway.errors",
    "Limits": "hallway.server.core",
    "Link": "hallway.kit.content",
    "LocalModel": "hallway.device.model",
    "NotFound": "hallway.errors",
    "PluginFolder": "hallway.sandbox.plugins",
    "Prompt": "hallway.prompts.prompt",
    "PromptFolder": "hallway.prompts.files",
    "Prompts": "hallway.prompts.feature",
    "Registry": "hallway.registry.registry",
    "Reply": "hallway.kit.reply",
    "Resource": "hallway.resources.resource",
    "Resources": "hallway.resources.feature",
    "Result": "hallway.kit.content",
    "RpcError": "hallway.errors",
    "Sandbox": "hallway.sandbox.pool",
    "SandboxLimits": "hallway.sandbox.pool",
    "Server": "hallway.server.core",
    "StdioTransport": "hallway.transport.stdio",
    "Text": "hallway.kit.content",
    "TextPrompt": "hallway.prompts.prompt",
    "Tool": "hallway.tools.tool",
    "ToolError": "hallway.errors",
    "Tools": "hallway.tools.feature",
    "TransportError": "hallway.errors",
    "UnixTransport": "hallway.transport.unix",
    "User": "hallway.prompts.prompt",
    "expand_path": "hallway.device.paths",
    "on": "hallway.events.handler",
    "prompt": "hallway.prompts.prompt",
    "resource": "hallway.resources.resource",
    "tool": "hallway.tools.tool",
}

__all__ = ["__version__", *_EXPORTS]  # noqa: PLE0604


def __getattr__(name: str) -> object:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORTS))
