"""``hallway prompts`` and ``hallway prompt``"""

from __future__ import annotations

import json
import sys

from ..errors import HallwayError, RpcError, ToolError
from .develop import (
    everything,
    open_app,
    parse_arguments,
    show_failures,
    show_log,
    show_progress,
    summary,
)
from .terminal import answer_form, answer_url, styled

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

    from ..device.model import LocalModel


def prompts(options: argparse.Namespace) -> int:
    app = open_app(options, reports_failures=True)
    with app:
        if options.json:
            listed = [entry.definition for entry in app.registry.entries("prompt")]
            print(json.dumps(listed, ensure_ascii=False, indent=2))
            return 0
        entries = everything(app, "prompt")
        for entry in entries:
            if not app.registry.is_enabled("prompt", entry.key):
                print(styled(f"{entry.key}  switched off", "dim"))
                continue
            text = entry.definition.get("description", "").split("\n")[0]
            arguments = "".join(
                f" {argument['name']}=" if argument.get("required") else f" [{argument['name']}=]"
                for argument in entry.definition.get("arguments", ())
            )
            print(f"{styled(entry.key, 'bold')}{arguments}  {styled(text, 'dim')}".rstrip())
        if not entries:
            print("There are no prompts yet. Start one with: hallway new NAME --template prompt")
        return show_failures(app)


def prompt(options: argparse.Namespace) -> int:
    app = open_app(options)
    if options.answered and app.model is None:
        from ..manifest import model_of

        assert app.manifest is not None
        app.use_model(model_of(app.manifest.config))
    with (
        app,
        app.client(
            on_elicit=answer_form, on_url=answer_url, on_log=show_log, log_level="debug"
        ) as client,
    ):
        try:
            result = client.get_prompt(
                options.prompt,
                parse_arguments(options.arguments, None),
                on_progress=show_progress,
                timeout=3600,
            )
        except RpcError as exc:
            if not app.registry.is_enabled("prompt", options.prompt):
                raise HallwayError(
                    f"{options.prompt} is switched off; use: hallway enable {options.prompt}"
                ) from None
            raise HallwayError(exc.message) from None
    if options.answered:
        assert app.model is not None
        return _answer(app.model, result["messages"], raw=options.raw)
    if options.raw:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    messages = result["messages"]
    has_roles = any(message["role"] != "user" for message in messages)
    for number, message in enumerate(messages):
        if number:
            print()
        if has_roles:
            print(styled(f"{message['role'].capitalize()}:", "bold"))
        block = message["content"]
        print(block["text"] if block["type"] == "text" else summary(block))
    return 0


def _answer(model: LocalModel, messages: list[dict[str, Any]], *, raw: bool) -> int:
    """Let the language model answer, and show the answer while it is being written."""

    def show(text: str) -> None:
        print(text, end="", flush=True)

    try:
        answer = model.generate({"messages": messages}, on_text=None if raw else show)
    except ToolError as exc:
        raise HallwayError(str(exc)) from None
    if raw:
        print(json.dumps(answer, ensure_ascii=False, indent=2))
        return 0
    print()
    if answer["stopReason"] == "maxTokens":
        text = "(The answer is not complete, because the model's memory is full.)"
        print(styled(text, "yellow", sys.stderr), file=sys.stderr)
    return 0
