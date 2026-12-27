"""Passes requests on to another MCP server, and its questions back to our client.

Two protocols meet here, on either side:

- A *modern* server that needs input answers with ``input_required`` and a state. Both
  are remembered in the state that our own client gets. When it comes back with the
  answers, the other server continues where it has stopped.
- A *legacy* server asks with a request of its own, and its tool waits for the
  answer. If our client is modern, it has to repeat its request for that. So the call
  goes on without it, as an *errand* in a thread of its own, and is waiting for the
  client when it comes back.
"""

from __future__ import annotations

import json
import os
import threading
from binascii import crc32

from ..errors import InputRequired, RpcError, ToolError
from ..protocol import jsonrpc, versions
from ..server import inner
from ..server.cancel import CancelToken
from ..server.clock import Clock
from ..server.interact import MAY_ASK, can_ask

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..client import Client
    from ..server.context import RequestContext

    Object = dict[str, Any]

#: Where somebody can be asked, even if a client may only answer in its own way.
_MAY_ASK = MAY_ASK | {inner.HANDLE_EVENT}
#: How long an errand waits for a client to come back with an answer.
PARK_SECONDS = 900.0


class Relay:
    """Sends requests to one other server on behalf of our clients."""

    def __init__(self, name: str, seconds: float | None) -> None:
        self._name = name
        #: The time that a request may take, not counting the user's.
        self._seconds = seconds or 3600.0
        self._lock = threading.Lock()
        self._errands: set[_Errand] = set()
        self._parked: dict[str, _Errand] = {}

    @property
    def is_waiting(self) -> bool:
        """Whether an errand waits for a client. The connection must stay open for it."""
        return bool(self._parked)

    def send(self, client: Client, method: str, params: Object, request: RequestContext) -> Object:
        """Send a request and return the result.

        Raises what :meth:`Client.request` does, and :class:`InputRequired` if our
        client has to be asked first.
        """
        if client.era == versions.MODERN:
            return self._send_modern(client, method, params, request)
        ticket = inner.recall(request, self._key("errand"))
        errand = self._unpark(str(ticket.get("id"))) if ticket else None
        if errand is None:
            if not _has_a_chance(request):
                return self._send_once(client, method, params, request)
            errand = _Errand(self, client, method, params, self._seconds)
            with self._lock:
                self._errands.add(errand)
            errand.start(request)
        try:
            return errand.wait_for(request)
        except InputRequired:
            self._park(errand)
            inner.remember(request, self._key("errand"), {"id": errand.id})
            raise

    def _send_once(
        self,
        client: Client,
        method: str,
        params: Object,
        request: RequestContext,
        **options: Any,
    ) -> Object:
        wants_progress = request.progress_token is not None
        return client.request(
            method,
            params,
            timeout=self._seconds,
            on_progress=_progress_of(request) if wants_progress else None,
            cancel=request.cancel,
            clock=request.clock,
            **options,
        )

    def _key(self, name: object) -> str:
        return f"{self._name}.{name}"

    # -- a modern server -------------------------------------------------

    def _send_modern(
        self, client: Client, method: str, params: Object, request: RequestContext
    ) -> Object:
        count = 0
        last = None
        # Each round with questions is remembered. Only the last one matters, because
        # the state in it contains whatever the other server wanted to keep.
        while (found := inner.recall(request, self._key(count))) is not None:
            last = found
            count += 1

        def answer(result: Object) -> Object:
            nonlocal count
            need = {"requests": result.get("inputRequests") or {}}
            if "requestState" in result:
                need["state"] = result["requestState"]
            inner.remember(request, self._key(count), need)
            count += 1
            return self._answers(request, count - 1, need)

        extra = {} if last is None else self._answers(request, count - 1, last)
        return self._send_once(
            client,
            method,
            {**params, **extra},
            request,
            on_input=answer,
            capabilities=_capabilities(request),
        )

    def _answers(self, request: RequestContext, count: int, need: Object) -> Object:
        """What the other server needs to continue. May raise :class:`InputRequired`."""
        requests = need.get("requests")
        extra: Object = {}
        if isinstance(requests, dict) and requests:
            extra["inputResponses"] = ask(request, self._key(count), requests)
        if "state" in need:
            extra["requestState"] = need["state"]
        return extra

    # -- a legacy server -------------------------------------------------

    def question(self, method: str, params: Object) -> Object:
        """Answer a question of the other server, on the thread that it came with.

        It does not say which call it is about, so there must be only one.
        """
        with self._lock:
            errands = list(self._errands)
        if len(errands) != 1:
            problem = "Several calls are running" if errands else "The app in use cannot be asked"
            raise RpcError(jsonrpc.INTERNAL_ERROR, problem)
        return errands[0].ask({"method": method, "params": _modernized(method, params)})

    def _done(self, errand: _Errand) -> None:
        with self._lock:
            self._errands.discard(errand)

    def _park(self, errand: _Errand) -> None:
        with self._lock:
            self._parked[errand.id] = errand
        errand.timer = threading.Timer(PARK_SECONDS, self._give_up, (errand,))
        errand.timer.daemon = True
        errand.timer.start()

    def _unpark(self, ticket: str) -> _Errand | None:
        with self._lock:
            errand = self._parked.pop(ticket, None)
        if errand is not None and errand.timer is not None:
            errand.timer.cancel()
        return errand

    def _give_up(self, errand: _Errand) -> None:
        if self._unpark(errand.id) is not None:
            errand.cancel.cancel("nobody has answered")

    def close(self) -> None:
        """Nothing can be answered any more."""
        with self._lock:
            errands = list(self._errands)
        for errand in errands:
            self._unpark(errand.id)
            errand.cancel.cancel("the connection was closed")


class _Question:
    """Something that a legacy server wants to know."""

    __slots__ = ("answer", "done", "key", "problem", "request")

    def __init__(self, key: str, request: Object) -> None:
        self.key = key
        self.request = request
        self.done = threading.Event()
        self.answer: Object = {}
        self.problem: RpcError | None = None


class _Errand:
    """A call that a legacy server is working on, for whoever waits for it."""

    def __init__(
        self, relay: Relay, client: Client, method: str, params: Object, seconds: float
    ) -> None:
        self.id = os.urandom(8).hex()
        self.cancel = CancelToken()
        self.timer: threading.Timer | None = None
        self._relay = relay
        self._work: Callable[[], Object] = lambda: client.request(
            method,
            params,
            timeout=seconds,
            on_progress=self._progress,
            cancel=self.cancel,
            clock=self._clock,
        )
        #: Stands still while a question is open.
        self._clock = Clock()
        self._news = threading.Condition()
        self._turn = threading.Lock()
        self._count = 0
        self._question: _Question | None = None
        self._request: RequestContext | None = None
        self._result: Object | None = None
        self._error: BaseException | None = None

    def start(self, request: RequestContext) -> None:
        self._request = request  # it may make progress before anybody waits
        threading.Thread(target=self._run, name="hallway-errand", daemon=True).start()

    def _run(self) -> None:
        result = error = None
        try:
            result = self._work()
        except BaseException as exc:
            error = exc
        self._relay._done(self)
        with self._news:
            self._result, self._error = result, error
            self._news.notify_all()
            question = self._question
        if question is not None:
            question.done.set()  # nobody wants to know the answer any more

    def _progress(self, done: Any, total: Any, message: Any) -> None:
        request = self._request
        if request is not None:
            _progress_of(request)(done, total, message)

    def ask(self, wanted: Object) -> Object:
        """Wait until somebody has answered, on the thread of the question."""
        with self._turn:
            self._count += 1
            # If the errand gets lost, the tool starts again. Then an answer from
            # before must not be taken for the one to another question.
            text = json.dumps(wanted, sort_keys=True).encode()
            name = f"{self._relay._name}.question{self._count}-{crc32(text):x}"
            question = _Question(name, wanted)
            self._clock.pause()
            try:
                with self._news:
                    if self._result is None and self._error is None:
                        self._question = question
                        self._news.notify_all()
                    else:
                        question.done.set()
                question.done.wait()
            finally:
                self._clock.resume()
        if question.problem is not None:
            raise question.problem
        return question.answer

    def wait_for(self, request: RequestContext) -> Object:
        """Wait for the result on behalf of a client, and ask it if necessary."""
        self._request = request
        forget = request.cancel.on_cancel(self._wake)
        try:
            while True:
                with self._news:
                    self._news.wait_for(lambda: self._has_news(request))
                    question = self._question
                if request.cancel.cancelled:
                    self.cancel.cancel(request.cancel.reason)
                    request.cancel.raise_if_cancelled()
                if self._error is not None:
                    raise self._error
                if self._result is not None:
                    return self._result
                if question is not None:
                    self._answer(question, request)
        finally:
            forget()
            self._request = None

    def _has_news(self, request: RequestContext) -> bool:
        return (
            self._result is not None
            or self._error is not None
            or self._question is not None
            or request.cancel.cancelled
        )

    def _wake(self) -> None:
        with self._news:
            self._news.notify_all()

    def _answer(self, question: _Question, request: RequestContext) -> None:
        """Our client may have to come back for this. Then the question stays open."""
        try:
            question.answer = ask(request, question.key, {"": question.request})[""]
        except RpcError as exc:
            question.problem = exc
        except ToolError as exc:
            question.problem = RpcError(jsonrpc.INTERNAL_ERROR, str(exc))
        with self._news:
            self._question = None
        question.done.set()


# -- asking our own client -----------------------------------------------


def ask(request: RequestContext, name: str, wanted: Object) -> Object:
    """Find the answers to the requests of another server.

    What a language model shall do is a matter for our own one, if there is one.
    Everything else is a matter for the client. May raise :class:`InputRequired`.
    """
    answers: Object = {}
    questions = {}
    for key, question in wanted.items():
        method = question.get("method")
        full = f"{name}.{key}" if key else name
        if method == "sampling/createMessage" and inner.MODEL in request.server.offers:
            params = question.get("params") or {}
            answers[key] = inner.use(request, inner.MODEL, full, params)
        elif method in ("elicitation/create", "sampling/createMessage"):
            questions[full] = key, question
        else:
            raise RpcError(jsonrpc.METHOD_NOT_FOUND, f"{method} is not supported here")
    found = request.ask_client({full: question for full, (_, question) in questions.items()})
    answers.update({questions[full][0]: answer for full, answer in found.items()})
    return answers


def _has_a_chance(request: RequestContext) -> bool:
    """Whether a question of the other server has a chance to be answered."""
    return bool(_capabilities(request))


def _capabilities(request: RequestContext) -> Object:
    """What another server can ask during this request."""
    may_ask = request.method in _MAY_ASK or not request.modern
    found: Object = {}
    modes = [mode for mode in ("form", "url") if can_ask(request, "elicitation", mode)]
    if modes and may_ask:
        found["elicitation"] = {mode: {} for mode in modes}
    if inner.MODEL in request.server.offers or (may_ask and request.client_supports("sampling")):
        found["sampling"] = {}
    return found


def _progress_of(request: RequestContext) -> Callable[[Any, Any, Any], None]:
    def report(done: Any, total: Any, message: Any) -> None:
        if isinstance(done, (int, float)):
            has_total = isinstance(total, (int, float))
            text = message if isinstance(message, str) else None
            request.progress(done, total if has_total else None, text)

    return report


def _modernized(method: str, params: Object) -> Object:
    """A question of a legacy server in the form of today."""
    if method != "elicitation/create":
        return params
    kept = {key: value for key, value in params.items() if key not in ("elicitationId", "_meta")}
    return {"mode": "form", **kept}
