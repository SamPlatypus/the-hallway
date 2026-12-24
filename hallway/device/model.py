"""A language model on this phone or in the local network, such as llama-server.

It answers the steps of a prompt, and whatever tools ask with ``ctx.sample``.
Anything that speaks the protocol of OpenAI will do, which all the usual servers
for local models offer.
"""

from __future__ import annotations

import json
import time

from ..errors import CannotAsk, ToolError
from ..server import inner
from .service import LocalService

TYPE_CHECKING = False
if TYPE_CHECKING:
    import http.client
    import socket
    from collections.abc import Callable, Iterator, Mapping
    from typing import Any

    from ..server.cancel import CancelToken
    from ..server.context import RequestContext
    from ..server.core import Server

DEFAULT_URL = "http://127.0.0.1:8080"
#: Reading a long text takes a phone minutes before the first word is written.
SECONDS = 600.0
_MAX_ANSWER_CHARS = 1_000_000
#: How often to report how far it is.
_REPORT_SECONDS = 2.0


class _Refused(ToolError):
    """The model's server answers with an error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class LocalModel(LocalService):
    """Lets a language model answer.

    ``url`` is where it can be reached, and ``key`` its password, if it has one.
    A ``model`` has to be named only if there are several. ``seconds`` is how
    long it may be silent.
    """

    def __init__(
        self,
        url: str = DEFAULT_URL,
        *,
        key: str = "",
        model: str = "",
        seconds: float = SECONDS,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__("The language model", url, headers)
        self.base = self.base.removesuffix("/v1")
        if key:
            self.headers["Authorization"] = f"Bearer {key}"
        self.model = model
        self.seconds = seconds

    def about(self, seconds: float = 3.0) -> dict[str, Any]:
        """What the server of the model says about it.

        ``name``, and from llama-server also ``context`` (for how many tokens
        there is room), ``tools`` (whether its chat template knows them),
        ``system`` (the same for a system prompt) and ``images``. Raises
        :class:`ToolError` if nobody answers.
        """
        try:
            facts = self._get("/props", seconds)
        except _Refused as exc:
            if exc.status not in (404, 405, 501):
                raise
            models = self._get("/v1/models", seconds).get("data") or [{}]
            return {"name": self.model or str(models[0].get("id", "")).rpartition("/")[2]}
        path = str(facts.get("model_alias") or facts.get("model_path") or "")
        found: dict[str, Any] = {"name": path.rpartition("/")[2] or self.model}
        room = (facts.get("default_generation_settings") or {}).get("n_ctx")
        abilities = facts.get("chat_template_caps") or {}
        for name, value in (
            ("context", room),
            ("tools", abilities.get("supports_tools")),
            ("system", abilities.get("supports_system_role")),
            ("images", (facts.get("modalities") or {}).get("vision")),
        ):
            if value is not None:
                found[name] = value
        return found

    def _get(self, path: str, seconds: float) -> dict[str, Any]:
        import http.client

        connection = self.connect(seconds)
        try:
            connection.request("GET", self.base + path, headers=self.headers)
            answer = connection.getresponse()
            body = answer.read(_MAX_ANSWER_CHARS)
        except ConnectionRefusedError:
            raise self._absent() from None
        except (OSError, http.client.HTTPException) as exc:
            raise ToolError(f"The language model at {self.origin} does not answer: {exc}") from exc
        finally:
            connection.close()
        if answer.status != 200:
            raise _Refused(answer.status, _explain(answer.status, body))
        try:
            facts = json.loads(body)
        except ValueError:
            facts = None
        if not isinstance(facts, dict):
            raise ToolError(f"What answers at {self.origin} is not a language model.")
        return facts

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        server.offers[inner.MODEL] = self._answer

    def capabilities(self, era: str) -> dict[str, Any]:
        return {}

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def _answer(self, request: RequestContext, _: str, params: dict[str, Any]) -> dict[str, Any]:
        length = 0
        reported = time.monotonic()

        def report(message: str) -> None:
            nonlocal reported
            if time.monotonic() - reported >= _REPORT_SECONDS:
                reported = time.monotonic()
                request.pulse(message)

        def written(text: str) -> None:
            nonlocal length
            length += len(text)
            report(f"The language model has written {length} characters")

        def read(done: int, total: int) -> None:
            report(f"The language model has read {done} of {total} tokens")

        return self.generate(params, cancel=request.cancel, on_text=written, on_read=read)

    # -- asking it --------------------------------------------------------

    def generate(
        self,
        params: dict[str, Any],
        *,
        cancel: CancelToken | None = None,
        on_text: Callable[[str], object] | None = None,
        on_read: Callable[[int, int], object] | None = None,
    ) -> dict[str, Any]:
        """Answer a ``sampling/createMessage`` request. Returns its result.

        ``on_text`` gets the answer piece by piece while it is being written, and
        ``on_read`` how many tokens of the question are read, out of how many.
        Raises :class:`CannotAsk` if there is no model at the address, and
        another :class:`ToolError` if it cannot answer.
        """
        import http.client

        from ..kit.failure import duration

        connection = self.connect(self.seconds)
        stream: socket.socket | None = None
        # The connection itself forgets the socket if the answer is the last one.
        remove = cancel and cancel.on_cancel(lambda: _shut(stream or connection.sock))
        try:
            body = json.dumps(self._request(params)).encode("ascii")
            headers = {"Content-Type": "application/json", **self.headers}
            connection.request("POST", f"{self.base}/v1/chat/completions", body, headers)
            stream = connection.sock
            with connection.getresponse() as answer:
                if answer.status != 200:
                    raise ToolError(_explain(answer.status, answer.read(100_000)))
                return self._collect(answer, params, on_text, on_read)
        except TimeoutError:
            raise ToolError(
                f"The language model has said nothing for {duration(self.seconds)}."
            ) from None
        except ConnectionRefusedError:
            raise self._absent() from None
        except (OSError, http.client.HTTPException, ToolError) as exc:
            if cancel is not None:
                cancel.raise_if_cancelled()  # then that is the reason
            if isinstance(exc, ToolError):
                raise
            raise ToolError(
                f"The connection to the language model at {self.origin} broke: {exc}"
            ) from exc
        finally:
            if remove:
                remove()
            connection.close()

    def _absent(self) -> CannotAsk:
        text = f"There is no language model at {self.origin}. Is it running?"
        return CannotAsk(text, "sampling")

    def _request(self, params: dict[str, Any]) -> dict[str, Any]:
        from ..kit.content import clean

        messages: list[dict[str, Any]] = []
        if params.get("systemPrompt"):
            messages.append({"role": "system", "content": clean(params["systemPrompt"])})
        for message in params["messages"]:
            content = message["content"]
            pieces = [
                _piece(block) for block in (content if isinstance(content, list) else [content])
            ]
            last = messages[-1] if messages else None
            if last is not None and last["role"] == message["role"]:
                last["content"] += pieces  # many models insist on taking turns
            else:
                messages.append({"role": message["role"], "content": pieces})
        for message in messages:
            pieces = message["content"]
            if isinstance(pieces, list) and all(piece["type"] == "text" for piece in pieces):
                message["content"] = "\n\n".join(piece["text"] for piece in pieces)
        # Others than llama-server do not know "return_progress", and ignore it.
        body: dict[str, Any] = {"messages": messages, "stream": True, "return_progress": True}
        for ours, theirs in (("maxTokens", "max_tokens"), ("stopSequences", "stop")):
            if params.get(ours):
                body[theirs] = params[ours]
        if params.get("temperature") is not None:
            body["temperature"] = params["temperature"]
        if self.model:
            body["model"] = self.model
        choices = _choices(params)
        if choices:
            schema = {"type": "string", "enum": choices}
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": schema, "strict": True},
            }
        return body

    def _collect(
        self,
        answer: http.client.HTTPResponse,
        params: dict[str, Any],
        on_text: Callable[[str], object] | None,
        on_read: Callable[[int, int], object] | None,
    ) -> dict[str, Any]:
        """Put the pieces of an answer together."""
        text = ""
        reason = None
        model = self.model
        for event in _events(answer):
            model = event.get("model") or model
            progress = event.get("prompt_progress")
            if progress and on_read is not None:
                on_read(progress.get("processed", 0), progress.get("total", 0))
            for choice in event.get("choices") or ():
                piece = (choice.get("delta") or {}).get("content") or ""
                text += piece
                reason = choice.get("finish_reason") or reason
                if piece and on_text is not None:
                    on_text(piece)
            if len(text) > _MAX_ANSWER_CHARS:
                break
        if reason is None:
            raise ToolError("The language model has stopped in the middle of its answer.")
        if _choices(params):
            try:
                text = str(json.loads(text))
            except ValueError:
                pass  # it does not know how to be bound to a schema
        return {
            "role": "assistant",
            "content": {"type": "text", "text": text},
            "model": model.rpartition("/")[2] or "local",
            "stopReason": "maxTokens" if reason == "length" else "endTurn",
        }


def _choices(params: dict[str, Any]) -> list[str]:
    """The answers that are possible, if there are only a few. See ``{% step %}``."""
    found: list[str] = (params.get("metadata") or {}).get("choices") or []
    return found


def _piece(block: dict[str, Any]) -> dict[str, Any]:
    """A piece of a message in the protocol of OpenAI."""
    from ..kit.content import clean

    if block["type"] == "image":
        url = f"data:{block['mimeType']};base64,{block['data']}"
        return {"type": "image_url", "image_url": {"url": url}}
    if block["type"] == "audio":
        form = block["mimeType"].rpartition("/")[2].removeprefix("x-")
        sound = {"data": block["data"], "format": "mp3" if form == "mpeg" else form}
        return {"type": "input_audio", "input_audio": sound}
    return {"type": "text", "text": clean(block.get("text", ""))}


def _events(answer: http.client.HTTPResponse) -> Iterator[dict[str, Any]]:
    """The events of a stream, up to ``[DONE]``."""
    for line in answer:
        field, _, data = line.partition(b":")
        if field != b"data" or not data.strip() or data.strip() == b"[DONE]":
            continue
        try:
            event = json.loads(data)
        except ValueError:
            continue
        if "error" in event:
            raise ToolError(_explain(500, data))
        yield event


def _explain(status: int, body: bytes) -> str:
    """What an error means, in words that help."""
    try:
        error = json.loads(body)["error"]
        message = str(error["message"])
    except (ValueError, KeyError, TypeError):
        error, message = {}, body[:200].decode("utf-8", "replace").strip()
    if error.get("type") == "exceed_context_size_error":
        return (
            f"The text is too long for the language model: {error.get('n_prompt_tokens')} tokens, "
            f"but there is only room for {error.get('n_ctx')}."
        )
    if status == 503:
        return "The language model is not ready yet. Try again in a moment."
    if status in (401, 403):
        return "The language model needs a key. Start the server with the right one."
    return f"The language model refuses to answer ({status}): {message[:300]}"


def _shut(stream: socket.socket | None) -> None:
    """Wake up a thread that waits for an answer. The model then stops as well."""
    import socket

    if stream is not None:
        try:
            stream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
