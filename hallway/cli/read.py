"""``hallway resources`` and ``hallway read``"""

from __future__ import annotations

import base64
import json
import sys

from ..errors import HallwayError, RpcError
from .develop import everything, open_app, show_failures
from .terminal import answer_form, answer_url, styled

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse


def resources(options: argparse.Namespace) -> int:
    from ..kit.text import fold

    app = open_app(options, reports_failures=True)
    with app, app.client() as client:
        found = [*client.list_resources(), *client.list_resource_templates()]
        if options.json:
            print(json.dumps(found, ensure_ascii=False, indent=2))
            return 0
        lines = []
        for definition in found:
            uri = definition.get("uri") or definition["uriTemplate"]
            text = definition.get("description") or definition["name"]
            lines.append((uri, text.split("\n")[0]))
        lines += [
            (entry.key, "switched off")
            for entry in everything(app, "resource", "template")
            if not app.registry.is_enabled(entry.kind, entry.key)
        ]
        wanted = fold(options.search)
        shown = [line for line in lines if wanted in fold(" ".join(line))]
        for uri, text in shown:
            print(uri if text in uri else f"{uri}  {styled(text, 'dim')}")
        if not lines:
            print("There is nothing to read yet. Share a folder with --read DIR, or start a plugin")
            print("with: hallway new NAME --template resource")
        return show_failures(app)


def read(options: argparse.Namespace) -> int:
    app = open_app(options)
    with app, app.client(on_elicit=answer_form, on_url=answer_url) as client:
        try:
            contents = client.read_resource(options.uri, timeout=3600)
        except RpcError as exc:
            raise HallwayError(exc.message) from None
    if options.raw:
        print(json.dumps(contents, ensure_ascii=False, indent=2))
        return 0
    for item in contents:
        if "text" in item:
            print(item["text"], end="" if item["text"].endswith("\n") else "\n")
            continue
        data = base64.b64decode(item["blob"])
        if sys.stdout.isatty():
            print(f"[{item.get('mimeType', 'data')}, {len(data)} bytes; write it to a file with >]")
        else:
            sys.stdout.flush()
            sys.stdout.buffer.write(data)
    return 0
