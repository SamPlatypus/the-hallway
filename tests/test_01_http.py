"""Stage 1: the HTTP parser and the Streamable HTTP transport."""

import base64
import http.server
import json
import random
import threading
import time
import unittest
import unittest.mock

from hallway import ConfigError, RpcError
from hallway.client import Client, ClientError, http_link
from hallway.client.http_link import EventStream, HttpLink, encode_header_value
from hallway.errors import TransportError
from hallway.protocol import jsonrpc
from hallway.transport import http1
from hallway.transport.http import HttpTransport, decode_header_value
from hallway.transport.http1 import HttpError, RequestParser

from .support import (
    TOKEN,
    RawSocket,
    ServerCase,
    http_bytes,
    in_thread,
    initialize,
    legacy,
    modern,
    post,
    read_reply,
    wait_until,
)


def parse(data, **options):
    parser = RequestParser(**options)
    parser.feed(data)
    found = []
    while True:
        request = parser.next()
        if request is None:
            return found
        found.append(request)


class Parser(unittest.TestCase):
    SIMPLE = b"POST /mcp?x=1 HTTP/1.1\r\nHost: a\r\nContent-Length: 5\r\nX-Y:  v \t\r\n\r\nhello"
    CHUNKED = (
        b"POST / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"3;ext=1\r\nhel\r\n02\r\nlo\r\n0\r\nTrailer: x\r\n\r\n"
    )

    def test_simple(self):
        (request,) = parse(self.SIMPLE)
        self.assertEqual((request.method, request.path, request.query), ("POST", "/mcp", "x=1"))
        self.assertEqual(request.headers["x-y"], "v")
        self.assertEqual(request.body, b"hello")
        self.assertTrue(request.keep_alive)

    def test_input_in_any_pieces(self):
        stream = self.SIMPLE + self.CHUNKED + self.SIMPLE
        for size in (1, 2, 3, 7, 50):
            parser, bodies = RequestParser(), []
            for start in range(0, len(stream), size):
                parser.feed(stream[start : start + size])
                while (request := parser.next()) is not None:
                    bodies.append(request.body)
            self.assertEqual(bodies, [b"hello"] * 3)
            self.assertTrue(parser.idle)

    def test_connection_header(self):
        for version, connection, expected in (
            ("1.1", None, True),
            ("1.1", "close", False),
            ("1.1", "Upgrade, Close", False),
            ("1.0", None, False),
            ("1.0", "Keep-Alive", True),
        ):
            header = f"Connection: {connection}\r\n" if connection else ""
            (request,) = parse(f"GET / HTTP/{version}\r\nHost: a\r\n{header}\r\n".encode())
            self.assertEqual(request.keep_alive, expected)

    def test_absolute_target(self):
        (request,) = parse(b"POST http://127.0.0.1:8642/mcp HTTP/1.1\r\nHost: a\r\n\r\n")
        self.assertEqual(request.path, "/mcp")

    def test_refusals(self):
        def head(*lines, version="1.1"):
            return "\r\n".join([f"POST / HTTP/{version}", *lines, "", ""]).encode("latin-1")

        cases = [
            (b"nonsense\r\n\r\n", 400),
            (b"GET /a b HTTP/1.1\r\nHost: a\r\n\r\n", 400),
            (b"GET / HTTP/1.1\nHost: a\n\n" + b" " * 70_000, 431),
            (b"GET evil HTTP/1.1\r\nHost: a\r\n\r\n", 400),
            (head(version="2.0"), 505),
            (head(), 400),  # no Host
            (head("Host: a", "Host: b"), 400),
            (head("Host : a"), 400),
            (head("Host: a", " folded"), 400),
            (head("Host: a", "no colon"), 400),
            (head("Host: a", "X: a\0b"), 400),
            (head("Host: a", "X: a\rb"), 400),
            (head("Host: a", "Content-Length: 5", "Content-Length: 5"), 400),
            (head("Host: a", "Content-Length: +5"), 400),
            (head("Host: a", "Content-Length: 5, 5"), 400),
            (head("Host: a", "Content-Length: -1"), 400),
            (head("Host: a", "Content-Length: 1_0"), 400),
            (head("Host: a", "Content-Length: 5", "Transfer-Encoding: chunked"), 400),
            (head("Host: a", "Transfer-Encoding: gzip, chunked"), 501),
            (head("Host: a", "Transfer-Encoding: chunked", version="1.0"), 501),
            (head("Host: a", "Content-Length: 999999999"), 413),
            (head("Host: a", "Expect: magic"), 417),
            (head("Host: a", "Authorization: a", "Authorization: b"), 400),
            (head("Host: a", "Origin: http://a", "Origin: http://b"), 400),
            (head(*(["Host: a"] + ["X: y"] * 200)), 431),
            (head("Host: a", "X: " + "y" * 70_000), 431),
            (head("Host: a", "Transfer-Encoding: chunked") + b"xyz\r\n", 400),
            (head("Host: a", "Transfer-Encoding: chunked") + b"-1\r\n", 400),
            (head("Host: a", "Transfer-Encoding: chunked") + b"3\r\nabcd\r\n", 400),
            (head("Host: a", "Transfer-Encoding: chunked") + b"ffffffff\r\n", 413),
            (head("Host: a", "Transfer-Encoding: chunked") + b"0" * 5000, 400),
            (head("Host: a", "Transfer-Encoding: chunked") + b"0\r\n" + b"x" * 70_000, 431),
        ]
        for data, status in cases:
            with self.subTest(data=data[:90]), self.assertRaises(HttpError) as caught:
                parse(data)
            self.assertEqual(caught.exception.status, status)

    def test_chunks_cannot_exceed_the_body_limit_together(self):
        data = b"POST / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n"
        with self.assertRaises(HttpError) as caught:
            parse(data + b"5\r\nhello\r\n" * 3, max_body=12)
        self.assertEqual(caught.exception.status, 413)

    def test_the_limit_can_depend_on_the_request(self):
        data = b"POST /%s HTTP/1.1\r\nHost: a\r\nContent-Length: 15\r\n\r\nhellohellohello"

        def room(request):
            return 20 if request.path == "/large" else 10

        self.assertEqual(parse(data % b"large", max_body=room)[0].body, b"hellohellohello")
        with self.assertRaises(HttpError) as caught:
            parse(data % b"small", max_body=room)
        self.assertEqual(
            (caught.exception.status, "10 bytes" in caught.exception.detail), (413, True)
        )

    def test_damaged_input_never_crashes(self):
        rng = random.Random(4)
        for _ in range(4000):
            data = bytearray(rng.choice([self.SIMPLE, self.CHUNKED]))
            for _ in range(rng.randrange(1, 5)):
                position = rng.randrange(len(data))
                action = rng.randrange(3)
                if action == 0:
                    data[position] = rng.randrange(256)
                elif action == 1:
                    del data[position : position + rng.randrange(1, 10)]
                else:
                    data[position:position] = rng.choice([b"\r\n", b"\0", b":", b"99", b" "])
                if not data:
                    break
            try:
                parse(bytes(data))
            except HttpError:
                pass

    def test_accept(self):
        cases = [
            (None, True),
            ("*/*", True),
            ("text/*", True),
            ("application/json, text/event-stream", True),
            ("Text/Event-Stream; q=0.5", True),
            ("application/json", False),
            ("text/event-stream;q=0", False),
            ("text/event-stream; q=0.00", False),
            ("", False),
        ]
        for accept, expected in cases:
            header = f"Accept: {accept}\r\n" if accept is not None else ""
            (request,) = parse(f"GET / HTTP/1.1\r\nHost: a\r\n{header}\r\n".encode())
            self.assertEqual(request.accepts("text/event-stream"), expected, accept)

    def test_dates_do_not_depend_on_the_locale(self):
        self.assertEqual(http1.http_date(784111777), "Sun, 06 Nov 1994 08:49:37 GMT")


class HeaderValues(unittest.TestCase):
    def test_round_trip(self):
        for value in (
            "plain",
            "with space",
            " edges ",
            "tab\t",
            "ünïcode",
            "a\nb",
            "",
            "=?base64?eA==?=",
            "x" * 500,
        ):
            encoded = encode_header_value(value)
            self.assertTrue(
                encoded.isascii() and "\n" not in encoded and encoded == encoded.strip()
            )
            self.assertEqual(decode_header_value(encoded), value)
        self.assertEqual(encode_header_value(True), "true")
        self.assertEqual(encode_header_value(12), "12")

    def test_invalid_base64(self):
        for value in ("=?base64?***?=", "=?base64?/w==?=", "=?base64?abc?="):
            with self.assertRaises(RpcError) as caught:
                decode_header_value(value)
            self.assertEqual(caught.exception.code, jsonrpc.HEADER_MISMATCH)

    def test_event_streams(self):
        stream = b": comment\n\ndata: a\ndata:b\n\nevent: x\nid: 1\n\ndata: c\r\n\r\ndata: lost"
        events = EventStream()
        self.assertEqual(list(events.read(iter(stream.splitlines(True)))), [b"a\nb", b"c"])
        self.assertEqual((events.last_id, events.pause), ("1", 1.0))
        # Servers begin with an event that has no data, but says where to go on.
        stream = (
            b"id: 7\nretry: 250\ndata: \n\nretry: soon\nid: a\0b\ndata: d\n\nid: 9\ndata: lost\n"
        )
        self.assertEqual(list(events.read(iter(stream.splitlines(True)))), [b"d"])
        self.assertEqual((events.last_id, events.pause), ("7", 0.25))


class HttpCase(ServerCase):
    def serve(self, server=None, **options):
        options.setdefault("token", TOKEN)
        self.transport = HttpTransport(port=0, **options)
        self.srv = server or self.server(start=False)
        self.srv.add_transport(self.transport)
        self.srv.start()
        return self.srv

    def post(self, message, headers=None, **options):
        return post(self.transport, message, headers, **options)

    def raw(self):
        raw = RawSocket(("127.0.0.1", self.transport.port))
        self.addCleanup(raw.close)
        return raw

    def assertError(self, reply, status, code):
        self.assertEqual((reply.status, reply.json["error"]["code"]), (status, code), reply.body)


class ModernHttp(HttpCase):
    def test_success(self):
        self.serve()
        reply = self.post(modern(1, "server/discover"))
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.headers["content-type"], "application/json")
        self.assertEqual(reply.json["id"], 1)
        self.assertNotIn("mcp-session-id", reply.headers)
        wait_until(lambda: not self.srv.connections)

    def test_statuses(self):
        self.serve()

        def refuse(ctx, params):
            raise RpcError(params["code"], "handler says no")

        self.srv.method("x/refuse", refuse)
        cases = [
            (b"{", {}, 400, jsonrpc.PARSE_ERROR),
            (b"5", {}, 400, jsonrpc.INVALID_REQUEST),
            ([modern(1, "server/discover")], {}, 400, jsonrpc.INVALID_REQUEST),
            (modern(1, "x/unknown"), {}, 404, jsonrpc.METHOD_NOT_FOUND),
            (modern(1, "ping"), {}, 404, jsonrpc.METHOD_NOT_FOUND),
            (modern(1, "server/discover", clientInfo=5), {}, 400, jsonrpc.INVALID_PARAMS),
            (
                modern(1, "server/discover", protocolVersion="2030-01-01"),
                {},
                400,
                jsonrpc.UNSUPPORTED_PROTOCOL_VERSION,
            ),
            (
                legacy(1, "server/discover", {}),
                {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"},
                400,
                jsonrpc.INVALID_PARAMS,
            ),
            (modern(1, "x/refuse", {"code": -32602}), {}, 200, jsonrpc.INVALID_PARAMS),
            (modern(1, "x/refuse", {"code": -32603}), {}, 200, jsonrpc.INTERNAL_ERROR),
            (modern(1, "x/refuse", {"code": 77}), {}, 200, 77),
            (
                modern(1, "x/refuse", {"code": -32021}),
                {},
                400,
                jsonrpc.MISSING_CLIENT_CAPABILITY,
            ),
        ]
        for message, headers, status, code in cases:
            with self.subTest(message=message):
                self.assertError(self.post(message, headers), status, code)

    def test_mirrored_headers(self):
        self.serve()
        for method in ("tools/call", "resources/read"):
            self.srv.method(method, lambda ctx, params: {})
        call = modern(1, "tools/call", {"name": "add"})
        name64 = "=?base64?" + base64.b64encode(b"add").decode() + "?="
        good = [
            {},
            {"Mcp-Name": "  add  "},
            {"Mcp-Name": name64},
        ]
        for headers in good:
            with self.subTest(headers=headers):
                self.assertEqual(self.post(call, headers).status, 200)
        bad = [
            {"MCP-Protocol-Version": None},
            {"MCP-Protocol-Version": "2025-11-25"},
            {"Mcp-Method": None},
            {"Mcp-Method": "tools/list"},
            {"Mcp-Method": "TOOLS/CALL"},
            {"Mcp-Name": None},
            {"Mcp-Name": "sub"},
            {"Mcp-Name": "=?base64?!!?="},
            {"Mcp-Method": "tools/call\r\nMcp-Method: tools/call"},
        ]
        for headers in bad:
            with self.subTest(headers=headers):
                self.assertError(self.post(call, headers), 400, jsonrpc.HEADER_MISMATCH)
        read = modern(1, "resources/read", {"uri": "file:///ä"})
        encoded = encode_header_value("file:///ä")
        self.assertEqual(self.post(read, {"Mcp-Name": encoded}).status, 200)

    def test_parameter_headers(self):
        self.serve()
        self.srv.method("tools/call", lambda ctx, params: {})
        self.srv.param_headers = lambda tool: {"Region": ("region",), "Count": ("deep", "count")}

        def status(arguments, **headers):
            message = modern(1, "tools/call", {"name": "t", "arguments": arguments})
            headers = {f"Mcp-Param-{name}": value for name, value in headers.items()}
            return self.post(message, headers).status

        self.assertEqual(status({"region": "eu"}, Region="eu"), 200)
        self.assertEqual(
            status({"region": "eu", "deep": {"count": 42}}, Region="eu", Count="42.0"), 200
        )
        self.assertEqual(status({"region": None}), 200)
        self.assertEqual(status({}), 200)
        self.assertEqual(status({"region": "eu"}), 400)
        self.assertEqual(status({"region": "eu"}, Region="us"), 400)
        self.assertEqual(status({}, Region="eu"), 400)
        self.assertEqual(status({"deep": {"count": 42}}, Count="43"), 400)
        self.assertEqual(status({"deep": {"count": 42}}, Count="x"), 400)

    def test_notifications(self):
        self.serve()
        notice = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}
        reply = self.post(notice, {"MCP-Protocol-Version": "2026-07-28"})
        self.assertEqual((reply.status, reply.body), (202, b""))

    def test_progress_makes_a_stream(self):
        self.serve()
        self.srv.limits.progress_interval = 0

        def run(ctx, params):
            ctx.progress(1, 2)
            ctx.progress(2, 2)
            return {"ok": True}

        self.srv.method("x/run", run)
        request = modern(1, "x/run")
        request["params"]["_meta"]["progressToken"] = "t"
        reply = self.post(request)
        self.assertEqual(reply.headers["content-type"], "text/event-stream")
        self.assertEqual(reply.headers["x-accel-buffering"], "no")
        self.assertEqual(
            [event.get("method", event.get("id")) for event in reply.events],
            ["notifications/progress", "notifications/progress", 1],
        )
        plain = self.post(request, {"Accept": "application/json"})
        self.assertEqual(plain.headers["content-type"], "application/json")
        self.assertTrue(plain.json["result"]["ok"])

    def test_slow_requests_become_streams(self):
        self.serve(stream_after_seconds=0.05, keepalive_seconds=0.05)
        release = threading.Event()
        self.srv.method("x/run", lambda ctx, params: release.wait(5) and {"ok": True})
        raw = self.raw()
        raw.send(http_bytes(modern(1, "x/run")))
        self.assertIn(b"text/event-stream", raw.read_until(b"\r\n\r\n"))
        for _ in range(3):
            raw.read_until(b":\n\n")  # comments keep the stream alive
        release.set()
        self.assertIn(b'"ok":true', raw.read_until(b"0\r\n\r\n"))
        # The connection can be used again.
        raw.send(http_bytes(modern(2, "server/discover")))
        self.assertEqual(read_reply(raw).json["id"], 2)

    def test_disconnecting_cancels(self):
        self.serve(stream_after_seconds=0.02)
        reasons, started = [], threading.Event()

        def run(ctx, params):
            started.set()
            ctx.cancel.wait(10)
            reasons.append(ctx.cancel.reason)
            return {}

        self.srv.method("x/run", run)
        for wait in (0, 0.1):  # before and after the stream has started
            started.clear()
            raw = self.raw()
            raw.send(http_bytes(modern(1, "x/run")))
            started.wait(5)
            time.sleep(wait)
            raw.close()
        wait_until(lambda: reasons == ["the client disconnected"] * 2)
        wait_until(lambda: not self.srv.connections)

    def test_subscriptions(self):
        self.serve()
        self.srv.hub.offer("tools")
        with Client.http(self.transport.url, token=TOKEN, timeout=10) as client:
            with client.listen(tools=True) as events:
                self.srv.hub.list_changed("tools")
                self.assertEqual(events.get(5)[0], "notifications/tools/list_changed")
            wait_until(lambda: self.srv.status()["subscriptions"] == 0)
            events = client.listen(tools=True)
            self.srv.stop()
            self.assertEqual(list(events), [])  # a proper end, not an error

    def test_large_messages(self):
        self.serve()
        self.srv.method("x/echo", lambda ctx, params: {"value": params["value"]})
        value = "ü" * 500_000  # six bytes each once json.dumps has escaped them
        reply = self.post(modern(1, "x/echo", {"value": value}))
        self.assertEqual(reply.json["result"]["value"], value)
        self.assertEqual(self.post(modern(1, "x/echo", {"value": "x" * 5_000_000})).status, 413)

    def test_expect_continue(self):
        self.serve()
        data = http_bytes(modern(1, "server/discover"), {"Expect": "100-continue"})
        head, _, body = data.partition(b"\r\n\r\n")
        raw = self.raw()
        raw.send(head + b"\r\n\r\n")
        self.assertEqual(raw.read_until(b"\r\n\r\n"), b"HTTP/1.1 100 Continue\r\n\r\n")
        raw.send(body)
        self.assertEqual(read_reply(raw).status, 200)

    def test_http_1_0(self):
        self.serve()
        data = http_bytes(modern(1, "server/discover")).replace(b"HTTP/1.1", b"HTTP/1.0", 1)
        raw = self.raw()
        raw.send(data)
        reply = read_reply(raw)
        self.assertEqual((reply.status, reply.headers["connection"]), (200, "close"))
        self.assertEqual(raw.read_all(), b"")

    def test_pipelined_requests_are_answered_in_order(self):
        self.serve()
        self.srv.method("x/run", lambda ctx, params: time.sleep(params["t"]) or {})
        raw = self.raw()
        requests = [modern(n, "x/run", {"t": 0.05 if n % 2 else 0}) for n in range(6)]
        raw.send(b"".join(http_bytes(request) for request in requests))
        self.assertEqual([read_reply(raw).json["id"] for _ in requests], list(range(6)))


class Access(HttpCase):
    REQUEST = modern(1, "server/discover")

    def test_token(self):
        self.serve()
        for value in (
            None,
            "Bearer",
            "Bearer wrong",
            f"Basic {TOKEN}",
            TOKEN,
            f"Bearer {TOKEN}x",
            "Bearer \xe9",
        ):
            with self.subTest(value=value):
                reply = self.post(self.REQUEST, {"Authorization": value})
                self.assertEqual(reply.status, 401)
                self.assertIn("Bearer", reply.headers["www-authenticate"])
        self.assertEqual(self.post(self.REQUEST, {"Authorization": f"bearer {TOKEN}"}).status, 200)

    def test_configuration_must_be_deliberate(self):
        with self.assertRaisesRegex(ConfigError, "token"):
            HttpTransport()
        with self.assertRaisesRegex(ConfigError, "at least 8"):
            HttpTransport(token="short")
        with self.assertRaisesRegex(ConfigError, "other devices"):
            HttpTransport("0.0.0.0", token=TOKEN)
        with self.assertRaises(ConfigError):
            HttpTransport(token=TOKEN, path="mcp")
        self.serve(token=None, allow_anonymous=True)
        self.assertEqual(self.post(self.REQUEST, {"Authorization": None}).status, 200)
        self.assertLogged("every app on this device", "warning")

    def test_origin(self):
        self.serve(allowed_origins=["https://app.example"])
        cases = {
            "http://localhost:3000": 200,
            "http://127.0.0.1:8080": 200,
            "http://[::1]:8080": 200,
            "https://app.example": 200,
            "https://evil.example": 403,
            "https://app.example.evil.example": 403,
            "http://localhost.evil.example": 403,
            "http://127.0.0.1.evil.example": 403,
            "null": 403,
            "file://": 403,
            "": 403,
        }
        for origin, status in cases.items():
            with self.subTest(origin=origin):
                reply = self.post(self.REQUEST, {"Origin": origin})
                self.assertEqual(reply.status, status)
                allowed = reply.headers.get("access-control-allow-origin")
                self.assertEqual(allowed, origin if status == 200 else None)

    def test_host(self):
        self.serve(allowed_hosts=["phone.local"])
        cases = {
            "127.0.0.1": 200,
            "localhost:1234": 200,
            "[::1]:80": 200,
            "phone.local:8642": 200,
            "evil.example": 403,
            "evil.example:8642": 403,
            "127.0.0.1.evil.example": 403,
            "192.168.1.5": 403,
        }
        for host, status in cases.items():
            with self.subTest(host=host):
                self.assertEqual(self.post(self.REQUEST, {"Host": host}).status, status)

    def test_remote_hosts_by_address_only(self):
        self.serve(allow_remote=True)
        self.assertEqual(self.post(self.REQUEST, {"Host": "192.168.1.5:8642"}).status, 200)
        self.assertEqual(self.post(self.REQUEST, {"Host": "evil.example"}).status, 403)

    def test_simple_cross_site_requests_are_refused(self):
        self.serve()
        for content_type in ("text/plain", "application/x-www-form-urlencoded", None, "json"):
            with self.subTest(content_type=content_type):
                reply = self.post(self.REQUEST, {"Content-Type": content_type})
                self.assertEqual(reply.status, 415)
        reply = self.post(self.REQUEST, {"Content-Type": "Application/JSON; charset=utf-8"})
        self.assertEqual(reply.status, 200)

    def test_preflight(self):
        self.serve()
        headers = {
            "Origin": "http://localhost:3000",
            "Authorization": None,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type, mcp-method, mcp-param-x, x-other",
            "Access-Control-Request-Private-Network": "true",
        }
        reply = self.post(None, headers, method="OPTIONS")
        self.assertEqual(reply.status, 204)
        self.assertEqual(
            reply.headers["access-control-allow-headers"], "content-type, mcp-method, mcp-param-x"
        )
        self.assertEqual(reply.headers["access-control-allow-private-network"], "true")
        headers["Origin"] = "https://evil.example"
        self.assertEqual(self.post(None, headers, method="OPTIONS").status, 403)

    def test_paths_and_methods(self):
        self.serve()
        self.assertEqual(self.post(self.REQUEST, path="/other").status, 404)
        self.assertEqual(self.post(self.REQUEST, path="/mcp/").status, 200)
        reply = self.post(None, method="PUT")
        self.assertEqual((reply.status, reply.headers["allow"]), (405, "POST, GET, DELETE"))
        self.assertEqual(self.post(None, method="GET").status, 405)
        health = self.post(None, {"Authorization": None}, method="GET", path="/healthz")
        self.assertEqual((health.status, health.body), (200, b"ok\n"))

    def test_unacceptable(self):
        self.serve()
        self.assertEqual(self.post(self.REQUEST, {"Accept": "text/html"}).status, 406)

    def test_port_in_use(self):
        self.serve()
        other = self.server(HttpTransport(port=self.transport.port, token=TOKEN), start=False)
        with self.assertRaisesRegex(TransportError, "cannot listen"):
            other.start()


class Connections(HttpCase):
    def test_garbage(self):
        self.serve()
        raw = self.raw()
        raw.send(b"\x16\x03\x01 this is TLS\r\n\r\n")
        self.assertTrue(raw.read_all().startswith(b"HTTP/1.1 400 "))

    def test_slow_requests_time_out(self):
        self.serve(request_seconds=0.2)
        raw = self.raw()
        for byte in b"POST /mcp HTTP/1.1\r\nHost":
            raw.send(bytes([byte]))
            time.sleep(0.02)
            if self.transport._clients == set():
                break
        self.assertTrue(raw.read_all().startswith(b"HTTP/1.1 408 "))

    def test_idle_connections_are_closed(self):
        self.serve(idle_seconds=0.1)
        raw = self.raw()
        raw.send(http_bytes(modern(1, "server/discover")))
        self.assertEqual(read_reply(raw).status, 200)
        self.assertEqual(raw.read_all(), b"")

    def test_a_full_server_drops_the_longest_idle_connection(self):
        self.serve(max_clients=2)
        old, recent = self.raw(), self.raw()
        for raw in (old, recent):
            raw.send(http_bytes(modern(1, "server/discover")))
            read_reply(raw)
        self.assertEqual(self.post(modern(1, "server/discover")).status, 200)
        self.assertEqual(old.read_all(), b"")
        recent.send(http_bytes(modern(1, "server/discover")))
        self.assertEqual(read_reply(recent).status, 200)

    def test_a_full_server_without_idle_connections(self):
        self.serve(max_clients=1)
        self.srv.hub.offer("tools")
        raw = self.raw()
        wanted = {"notifications": {"toolsListChanged": True}}
        raw.send(http_bytes(modern(1, "subscriptions/listen", wanted)))
        raw.read_until(b"acknowledged")
        with self.raw() as other:
            self.assertTrue(other.read_all().startswith(b"HTTP/1.1 503 "))

    def test_many_requests_at_once(self):
        self.serve()
        self.srv.method("x/run", lambda ctx, params: {"n": params["n"]})

        def work(start):
            with Client.http(self.transport.url, token=TOKEN, timeout=20) as client:
                return [client.request("x/run", {"n": n})["n"] for n in range(start, start + 25)]

        results = [in_thread(work, start) for start in range(0, 200, 25)]
        self.assertEqual(sorted(n for result in results for n in result()), list(range(200)))
        self.assertNothingLoggedAbove("warning")

    def test_cancelled_timers_do_not_pile_up(self):
        self.serve()
        raw = self.raw()
        for number in range(300):
            raw.send(http_bytes(modern(number, "server/discover")))
            read_reply(raw)
        self.assertLess(len(self.srv.reactor._timers), 150)


class LegacyHttp(HttpCase):
    def open(self, version="2025-06-18", **capabilities):
        reply = self.post(initialize(version=version, capabilities=capabilities))
        self.assertEqual(reply.status, 200)
        self.session = {
            "Mcp-Session-Id": reply.headers["mcp-session-id"],
            "MCP-Protocol-Version": version,
        }
        done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertEqual(self.post(done, self.session).status, 202)
        return reply

    def test_session(self):
        self.serve()
        reply = self.open()
        self.assertEqual(reply.json["result"]["protocolVersion"], "2025-06-18")
        self.assertRegex(self.session["Mcp-Session-Id"], r"^[!-~]{32}$")
        self.assertEqual(self.post(legacy(2, "ping"), self.session).json["result"], {})
        # The first version of this transport had no version header.
        del self.session["MCP-Protocol-Version"]
        self.assertEqual(self.post(legacy(2, "ping"), self.session).status, 200)

    def test_missing_and_unknown_sessions(self):
        self.serve()
        reply = self.post(legacy(1, "ping"))
        self.assertError(reply, 400, jsonrpc.INVALID_REQUEST)
        self.assertIn("Mcp-Session-Id", reply.json["error"]["message"])
        self.assertEqual(self.post(legacy(1, "ping"), {"Mcp-Session-Id": "x"}).status, 404)
        self.open()
        self.session["MCP-Protocol-Version"] = "2020-01-01"
        self.assertError(self.post(legacy(1, "ping"), self.session), 400, jsonrpc.INVALID_PARAMS)

    def test_modern_headers_do_not_make_a_modern_request(self):
        self.serve()
        headers = {"Mcp-Method": "initialize", "MCP-Protocol-Version": "2025-11-25"}
        reply = self.post(initialize(version="2025-11-25"), headers)
        self.assertEqual(reply.json["result"]["protocolVersion"], "2025-11-25")

    def test_errors_use_status_200(self):
        self.serve()
        self.open()
        reply = self.post(legacy(2, "x/unknown"), self.session)
        self.assertError(reply, 200, jsonrpc.METHOD_NOT_FOUND)  # 404 would end the session

    def test_delete(self):
        self.serve()
        self.open()
        reply = self.post(None, self.session, method="DELETE")
        self.assertEqual(reply.status, 204)
        self.assertEqual(self.post(legacy(2, "ping"), self.session).status, 404)
        self.assertEqual(self.srv.connections, set())

    def stream(self):
        raw = self.raw()
        raw.send(http_bytes(None, {**self.session, "Accept": "text/event-stream"}, method="GET"))
        self.assertIn(b"200 OK", raw.read_until(b"\r\n\r\n"))
        raw.read_until(b":\n\n")
        return raw

    def test_standalone_stream(self):
        self.serve()
        self.srv.hub.offer("tools", "resource_updates")
        self.open()
        raw = self.stream()
        self.srv.hub.list_changed("tools")
        self.assertIn(b"tools/list_changed", raw.read_until(b"\n\n"))
        second = self.stream()  # replaces the first one
        raw.read_until(b"0\r\n\r\n")
        self.srv.hub.list_changed("tools")
        self.assertIn(b"tools/list_changed", second.read_until(b"\n\n"))

    def test_disconnecting_does_not_cancel(self):
        self.serve()
        started, release, outcome = threading.Event(), threading.Event(), []

        def run(ctx, params):
            started.set()
            release.wait(5)
            outcome.append(ctx.cancel.cancelled)
            return {}

        self.srv.method("x/run", run)
        self.open()
        raw = self.raw()
        raw.send(http_bytes(legacy(2, "x/run"), self.session))
        started.wait(5)
        raw.close()
        wait_until(lambda: len(self.transport._clients) == 0)
        release.set()
        wait_until(lambda: outcome == [False])
        session = next(iter(self.transport.sessions.values()))
        wait_until(lambda: session.exchanges == 0)

    def test_cancelling(self):
        self.serve()
        started = threading.Event()
        self.srv.method("x/run", lambda ctx, params: started.set() or (ctx.cancel.wait(5) and {}))
        self.open()
        reply = in_thread(self.post, legacy(2, "x/run"), self.session)
        started.wait(5)
        notice = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
        self.assertEqual(self.post(notice, self.session).status, 202)
        self.assertEqual(reply().status, 204)

    def test_questions_to_the_client(self):
        self.serve()

        def run(ctx, params):
            return {"answer": ctx.ask_client({"r": {"method": "roots/list"}})["r"]}

        self.srv.method("tools/call", run)
        self.open(roots={})
        raw = self.raw()
        raw.send(http_bytes(legacy(2, "tools/call"), self.session))
        raw.read_until(b"\r\n\r\n")
        raw.read_until(b"data: ")
        question = json.loads(raw.read_until(b"\n"))
        self.assertEqual(question["method"], "roots/list")
        answer = {"jsonrpc": "2.0", "id": question["id"], "result": {"roots": []}}
        self.assertEqual(self.post(answer, self.session).status, 202)
        self.assertIn(b'"answer":{"roots":[]}', raw.read_until(b"0\r\n\r\n"))

    def test_batches(self):
        self.serve()
        self.open("2025-03-26")
        reply = self.post([legacy(1, "ping"), legacy(2, "nope")], self.session)
        self.assertEqual({part["id"] for part in reply.json}, {1, 2})
        notice = {"jsonrpc": "2.0", "method": "notifications/x"}
        self.assertEqual(self.post([notice, notice], self.session).status, 202)

    def test_session_limit_and_expiry(self):
        self.serve(max_sessions=2)
        self.open()
        first = self.session
        self.open()
        self.open()
        self.assertEqual(self.post(legacy(1, "ping"), first).status, 404)
        streams = []
        for _ in range(2):
            self.open()
            streams.append(self.stream())
        self.assertEqual(self.post(initialize()).status, 503)  # all sessions are in use
        for raw in streams:
            raw.close()
        wait_until(lambda: not any(s.busy for s in self.transport.sessions.values()))
        self.transport.session_idle_seconds = 0
        self.open()
        self.assertEqual(len(self.transport.sessions), 1)

    def test_legacy_can_be_switched_off(self):
        self.serve(legacy=False)
        self.assertError(self.post(initialize()), 400, jsonrpc.INVALID_PARAMS)
        self.assertEqual(self.post(None, method="GET").status, 405)
        reply = self.post(modern(1, "server/discover"))
        self.assertEqual(reply.json["result"]["supportedVersions"], ["2026-07-28"])

    def test_client_class(self):
        self.serve()
        self.srv.hub.offer("tools")
        changes = []
        client = Client.http(
            self.transport.url,
            token=TOKEN,
            timeout=10,
            protocol="legacy",
            on_change=lambda method, params: changes.append(method),
        )
        with client:
            wait_until(lambda: any(s.stream for s in self.transport.sessions.values()))
            self.srv.hub.list_changed("tools")
            wait_until(lambda: changes == ["notifications/tools/list_changed"])
        self.assertEqual(self.transport.sessions, {})


class ResumedStreams(ServerCase):
    """Servers of 2025 may close a stream at any time, and the client has to come back."""

    def serve(self, *streams, standing=(405, "")):
        """A server whose tool answers with these streams, one after the other."""
        case = self
        case.asked = []  # when, and with which Last-Event-ID
        answers = iter(streams)
        hello = {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "sleepy", "version": "1"},
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, text, media_type="text/event-stream"):
                self.send_response(status)
                self.send_header("Content-Type", media_type)
                self.send_header("Mcp-Session-Id", "s1")
                self.end_headers()
                self.wfile.write(text.encode())

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.request_id = message.get("id")
                method = message.get("method")
                if method == "initialize":
                    reply = {"jsonrpc": "2.0", "id": message["id"], "result": hello}
                    self.answer(200, json.dumps(reply), "application/json")
                elif method == "tools/call":
                    case.asked.append((time.monotonic(), None))
                    self.answer(200, next(answers).replace("ID", str(case.request_id)))
                else:
                    self.answer(400 if "id" in message else 202, "", "text/plain")

            def do_GET(self):
                last_id = self.headers.get("Last-Event-ID")
                if last_id is None or last_id.startswith("standing"):
                    case.standing.append(last_id)
                    if len(case.standing) > 3:
                        self.answer(404, "")
                    else:
                        self.answer(*standing)
                    return
                case.asked.append((time.monotonic(), last_id))
                text = next(answers, None)
                if text is None:
                    self.answer(400, "")
                else:
                    self.answer(200, text.replace("ID", str(case.request_id)))

            def do_DELETE(self):
                self.answer(200, "")

        case.standing = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/mcp"

    ANSWER = (
        'id: 9\ndata: {"jsonrpc": "2.0", "id": ID, "result": {"content": [], "isError": false}}\n\n'
    )

    def test_going_on(self):
        url = self.serve(
            "id: 1\nretry: 60\ndata: \n\n",
            'id: 2\ndata: {"jsonrpc": "2.0", "method": "notifications/progress", "params": '
            '{"progressToken": ID, "progress": 1}}\n\nid: 3\nretry: 90\ndata:\n\n',
            self.ANSWER,
        )
        progress = []
        with Client.http(url, timeout=5) as client:
            result = client.call_tool("x", on_progress=lambda *step: progress.append(step))
        self.assertEqual(result["content"], [])
        self.assertEqual(progress, [(1, None, None)])
        self.assertEqual([last_id for _, last_id in self.asked], [None, "1", "3"])
        first, second, third = (when for when, _ in self.asked)
        self.assertGreaterEqual(second - first, 0.06)  # it has to wait as long as it is told
        self.assertGreaterEqual(third - second, 0.09)

    def test_without_a_place_to_go_on(self):
        """Then the server cannot know what was lost."""
        with (
            Client.http(self.serve('data: {"jsonrpc": "2.0"}\n\n'), timeout=5) as client,
            self.assertRaisesRegex(ClientError, "the stream ended without an answer"),
        ):
            client.call_tool("x")
        self.assertEqual(len(self.asked), 1)

    def test_giving_up(self):
        with Client.http(self.serve("id: 1\nretry: 10\ndata:\n\n"), timeout=5) as client:
            with self.assertRaisesRegex(ClientError, "the stream ended without an answer"):
                client.call_tool("x")
            self.assertEqual([last_id for _, last_id in self.asked], [None, "1"])

    def test_no_longer_than_somebody_waits(self):
        polls = ["id: 1\nretry: 30\ndata:\n\n"] * 100
        with Client.http(self.serve(*polls), timeout=0.3) as client:
            with self.assertRaisesRegex(ClientError, "not answered within 0.3 s"):
                client.call_tool("x")
            time.sleep(0.1)
            count = len(self.asked)
            time.sleep(0.1)
            self.assertEqual(len(self.asked), count)

    def test_standing_stream(self):
        """The one for changes goes on as well, and the client says when it is over."""
        change = '{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}'
        events = f"id: standing\nretry: 20\ndata: {change}\n\n"
        changes, problems = [], []
        client = Client.http(
            self.serve(standing=(200, events)),
            timeout=5,
            on_change=lambda method, params: changes.append(method),
            on_lost=problems.append,
        )
        with client:
            wait_until(lambda: problems, what="the end of the stream")
        self.assertEqual(self.standing, [None, "standing", "standing", "standing"])
        self.assertEqual(changes, ["notifications/tools/list_changed"] * 3)
        self.assertEqual(problems, ["the server does not report changes any more"])


MOVES = {
    "/mcp/": (307, "/mcp"),
    "/old": (308, "/mcp/"),
    "/away": (307, "http://127.0.0.1:1/mcp"),
    "/a": (307, "/b"),
    "/b": (307, "/a"),
    "/get": (302, "/mcp"),
    "/nowhere": (307, None),
}


class Redirects(ServerCase):
    """Many servers send a client from /mcp/ to /mcp, or the other way round."""

    def setUp(self):
        super().setUp()
        self.seen = seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, message["method"], self.headers["Authorization"]))
                status, location = MOVES.get(self.path, (200, None))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if status == 200:
                    result = {"resultType": "complete", "tools": [], "ttlMs": 0, "cacheScope": "x"}
                    if message["method"] == "server/discover":
                        result = {"supportedVersions": ["2026-07-28"], "capabilities": {}, **result}
                    reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                    self.wfile.write(json.dumps(reply).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_on_the_same_server(self):
        for path in ("/mcp/", "/old"):
            self.seen.clear()
            with Client.http(f"{self.url}{path}", token=TOKEN, timeout=5) as client:
                client.list_tools()
            asked = [each for each in self.seen if each[1] == "tools/list"]
            self.assertEqual(asked, [("/mcp", "tools/list", f"Bearer {TOKEN}")])

    def test_not_to_another_one(self):
        """Our password does not belong there."""
        for path, problem in (
            ("/away", "it has moved to http://127.0.0.1:1/mcp"),
            ("/get", "it has moved to /mcp"),
            ("/a", "it has moved to /"),
            ("/nowhere", "it has moved to None"),
        ):
            self.seen.clear()
            with self.subTest(path), self.assertRaisesRegex(ClientError, problem):
                Client.http(f"{self.url}{path}", token=TOKEN, timeout=5).connect()
            self.assertLess(len(self.seen), 20)


class HttpClientErrors(HttpCase):
    def test_wrong_token(self):
        self.serve()
        with self.assertRaisesRegex(ClientError, "HTTP 401: a valid bearer token"):
            Client.http(self.transport.url, token="wrong-token", timeout=5).connect()

    def test_nothing_listens(self):
        self.serve()
        self.srv.stop()
        with self.assertRaisesRegex(ClientError, "cannot connect"):
            Client.http(self.transport.url, timeout=5).connect()

    def test_connection_breaks(self):
        self.serve()
        started = threading.Event()
        self.srv.method("x/run", lambda ctx, params: started.set() or (ctx.cancel.wait(5) and {}))
        with Client.http(self.transport.url, token=TOKEN, timeout=10) as client:
            result = in_thread(client.request, "x/run")
            started.wait(5)
            reactor = self.srv.reactor
            reactor.run_and_wait(lambda: [c.channel.close() for c in list(self.transport._clients)])
            with self.assertRaises(ClientError):
                result()


class EndingConnections(ServerCase):
    """Whatever the other side does, nothing stays open and nobody waits forever."""

    def setUp(self):
        super().setUp()
        self.gone = gone = threading.Event()
        ending = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "id" in message:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b'data: {"jsonrpc": "2.0", "method": "x"}\n\n')
                    self.connection.recv(1)  # returns when the client has hung up
                    gone.set()
                ending.wait(10)

            def do_DELETE(self):
                ending.wait(10)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(ending.set)
        in_thread(server.serve_forever, 0.02)
        self.url = f"http://127.0.0.1:{server.server_port}/mcp"

    def link(self, **options):
        link = HttpLink(self.url, **options)
        self.heard = []
        link.on_message = self.heard.append
        link.on_closed = lambda reason: None
        self.addCleanup(link.close)
        return link

    def send(self, link, **message):
        message = {"jsonrpc": "2.0", "method": "x/run", **message}
        link.send(json.dumps(message).encode(), message)

    def test_a_stream_at_the_end_of_a_connection(self):
        """Then the socket belongs to the response, and not to the connection any more."""
        for end in (lambda link: link.cancel(1), HttpLink.close):
            self.gone.clear()
            link = self.link()
            self.send(link, id=1)
            wait_until(lambda: self.heard)
            end(link)
            self.assertTrue(self.gone.wait(5))
            wait_until(lambda link=link: not link._open)

    def test_closed_while_connecting(self):
        connect = HttpLink._connect

        def late(link):
            connection = connect(link)
            link._session_id = None
            link.close()  # by another thread
            return connection

        with unittest.mock.patch.object(HttpLink, "_connect", late):
            link = self.link()
            with self.assertRaisesRegex(TransportError, "closed"):
                self.send(link, id=1)
            self.assertEqual(link._open, {})
            link = self.link()
            with self.assertRaisesRegex(TransportError, "closed"), link._get(EventStream()):
                self.fail("it is closed")
            self.assertEqual(link._open, {})

    def test_a_server_that_does_not_answer(self):
        started = time.monotonic()
        link = self.link(connect_seconds=0.1)
        self.send(link)  # nobody waits for the answer to a notification
        link._session_id = "x"
        with unittest.mock.patch.object(http_link, "_BYE_SECONDS", 0.1):
            link.close()
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
