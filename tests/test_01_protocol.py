"""Stage 1: JSON-RPC messages, protocol versions and framing."""

import json
import random
import threading
import unittest

from hallway.errors import RpcError
from hallway.protocol import jsonrpc, versions
from hallway.transport.framing import LineSplitter, Outbox

from .support import MODERN_META


class Decoding(unittest.TestCase):
    def assertRefused(self, data, code=jsonrpc.PARSE_ERROR):
        with self.assertRaises(RpcError) as caught:
            jsonrpc.decode(data)
        self.assertEqual(caught.exception.code, code)

    def test_valid_messages(self):
        self.assertEqual(jsonrpc.decode(b'{"a": [1, 2.5, "\xc3\xa9"]}'), {"a": [1, 2.5, "é"]})
        self.assertEqual(jsonrpc.decode("[]"), [])

    def test_invalid_json(self):
        for data in (b"", b"{", b"[1,]", b"{'a':1}", b"nul", b"\xff\xfe", b'{"a":1} x'):
            with self.subTest(data=data):
                self.assertRefused(data)

    def test_values_python_accepts_but_json_does_not(self):
        for data in (b"NaN", b"[Infinity]", b"-Infinity", b"1e999", b"[-1e999]"):
            with self.subTest(data=data):
                self.assertRefused(data)

    def test_resource_exhaustion(self):
        self.assertRefused(b"[" * 200_000)
        self.assertRefused(b"[" * 101 + b"]" * 101)
        self.assertRefused(b'{"a":' * 101 + b"1" + b"}" * 101)
        self.assertRefused(b"1" * 10_000)  # Python limits integer conversion

    def test_depth_is_measured_not_guessed(self):
        self.assertEqual(len(jsonrpc.decode(b"[" * 100 + b"]" * 100)), 1)
        wide = b"[" + b",".join([b"[]"] * 5000) + b"]"
        self.assertEqual(len(jsonrpc.decode(wide)), 5000)
        brackets_in_text = json.dumps({"text": "[" * 5000}).encode()
        self.assertEqual(jsonrpc.decode(brackets_in_text), {"text": "[" * 5000})

    def test_random_bytes_never_crash(self):
        rng = random.Random(1)
        alphabet = b'{}[]",:0123456789.eE+-truefalsn\\u \n\xc3\xa9\xff'
        for _ in range(3000):
            data = bytes(rng.choice(alphabet) for _ in range(rng.randrange(40)))
            try:
                jsonrpc.classify(jsonrpc.decode(data))
            except RpcError:
                pass


class Encoding(unittest.TestCase):
    def test_no_line_breaks_of_any_kind(self):
        text = "a\nb\r\nc\u2028d\u2029e\u0085f"
        data = jsonrpc.encode({"t": text})
        self.assertEqual(len(data.decode().splitlines()), 1)
        self.assertEqual(json.loads(data), {"t": text})

    def test_text_stays_readable(self):
        self.assertEqual(jsonrpc.encode({"t": "héllo 世界"}), '{"t":"héllo 世界"}'.encode())

    def test_lone_surrogates(self):
        data = jsonrpc.encode({"file": "bad\udcff"})
        self.assertEqual(data, b'{"file":"bad\\udcff"}')

    def test_unencodable_values(self):
        with self.assertRaises(ValueError):
            jsonrpc.encode(float("nan"))
        with self.assertRaises(TypeError):
            jsonrpc.encode({"a": object()})

    def test_round_trip_of_random_values(self):
        rng = random.Random(2)

        def value(depth=0):
            kind = rng.randrange(7 if depth < 4 else 5)
            if kind == 0:
                return rng.choice([None, True, False])
            if kind == 1:
                return rng.randrange(-(10**18), 10**18)
            if kind == 2:
                return rng.random() * 10 ** rng.randrange(-5, 6)
            if kind in (3, 4):
                return "".join(chr(rng.choice([rng.randrange(128), 0x2028, 0x1F600])) for _ in "ab")
            if kind == 5:
                return [value(depth + 1) for _ in range(rng.randrange(4))]
            return {str(i): value(depth + 1) for i in range(rng.randrange(4))}

        for _ in range(500):
            original = value()
            self.assertEqual(jsonrpc.decode(jsonrpc.encode(original)), original)


class Classification(unittest.TestCase):
    def test_kinds(self):
        cases = [
            ({"jsonrpc": "2.0", "id": 1, "method": "m"}, jsonrpc.REQUEST),
            ({"jsonrpc": "2.0", "id": "", "method": "m"}, jsonrpc.REQUEST),
            ({"jsonrpc": "2.0", "method": "m"}, jsonrpc.NOTIFICATION),
            ({"jsonrpc": "2.0", "id": 1, "result": {}}, jsonrpc.RESPONSE),
            ({"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": ""}}, jsonrpc.RESPONSE),
        ]
        for message, kind in cases:
            with self.subTest(message=message):
                self.assertEqual(jsonrpc.classify(message), kind)

    def test_invalid_requests(self):
        cases = [
            None,
            1,
            "text",
            {},
            {"id": 1, "method": "m"},
            {"jsonrpc": "1.0", "id": 1, "method": "m"},
            {"jsonrpc": "2.0", "id": 1},
            {"jsonrpc": "2.0", "id": 1, "method": 5},
            {"jsonrpc": "2.0", "id": 1, "method": ""},
            {"jsonrpc": "2.0", "id": None, "method": "m"},
            {"jsonrpc": "2.0", "id": True, "method": "m"},
            {"jsonrpc": "2.0", "id": 1.5, "method": "m"},
            {"jsonrpc": "2.0", "id": [], "method": "m"},
            {"jsonrpc": "2.0", "id": 1, "result": {}, "error": {}},
            {"jsonrpc": "2.0", "id": 1, "error": "text"},
        ]
        for message in cases:
            with self.subTest(message=message), self.assertRaises(RpcError) as caught:
                jsonrpc.classify(message)
            self.assertEqual(caught.exception.code, jsonrpc.INVALID_REQUEST)

    def test_params(self):
        self.assertEqual(jsonrpc.params_of({}), {})
        self.assertEqual(jsonrpc.params_of({"params": None}), {})
        with self.assertRaises(RpcError) as caught:
            jsonrpc.params_of({"params": [1]})
        self.assertEqual(caught.exception.code, jsonrpc.INVALID_PARAMS)

    def test_ids_of_different_types_stay_apart(self):
        self.assertNotEqual(jsonrpc.id_key(1), jsonrpc.id_key("1"))

    def test_error_without_id(self):
        message = jsonrpc.error(None, RpcError(-32700, "bad"))
        self.assertNotIn("id", message)


class Versions(unittest.TestCase):
    def test_order(self):
        self.assertTrue(versions.at_least("2026-07-28", "2025-11-25"))
        self.assertTrue(versions.at_least("2025-06-18", "2025-06-18"))
        self.assertFalse(versions.at_least("2024-11-05", "2025-03-26"))
        self.assertFalse(versions.at_least("9999-99-99", "2024-11-05"))

    def test_legacy_negotiation(self):
        self.assertEqual(versions.negotiate_legacy("2024-11-05"), "2024-11-05")
        for unknown in ("2024-10-07", "2026-07-28", "x", None, 5):
            self.assertEqual(versions.negotiate_legacy(unknown), "2025-11-25")

    def test_modern_metadata(self):
        meta = versions.parse_modern_meta({"_meta": {**MODERN_META, "progressToken": 7}})
        self.assertEqual(meta.protocol_version, "2026-07-28")
        self.assertEqual(meta.progress_token, 7)

    def test_broken_modern_metadata(self):
        version, capabilities = versions.META_PROTOCOL_VERSION, versions.META_CLIENT_CAPABILITIES
        cases = [
            ({}, jsonrpc.INVALID_PARAMS),
            ({"_meta": None}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {version: "2026-07-28"}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {capabilities: {}}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, capabilities: []}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, version: 5}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, versions.META_CLIENT_INFO: "x"}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, versions.META_LOG_LEVEL: "loud"}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, versions.META_LOG_LEVEL: []}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, "progressToken": {}}}, jsonrpc.INVALID_PARAMS),
            ({"_meta": {**MODERN_META, version: "x"}}, jsonrpc.UNSUPPORTED_PROTOCOL_VERSION),
        ]
        for params, code in cases:
            with self.subTest(params=params), self.assertRaises(RpcError) as caught:
                versions.parse_modern_meta(params)
            self.assertEqual(caught.exception.code, code)

    def test_unsupported_version_lists_alternatives(self):
        data = versions.unsupported_version("1900-01-01").data
        self.assertEqual(data["requested"], "1900-01-01")
        self.assertEqual(data["supported"][0], "2026-07-28")
        self.assertIn("2024-11-05", data["supported"])


class Lines(unittest.TestCase):
    def test_any_split_gives_the_same_lines(self):
        rng = random.Random(3)
        lines = [bytes(rng.choice(b"abc") for _ in range(rng.randrange(1, 20))) for _ in range(50)]
        stream = b"\n".join(lines) + b"\n"
        for _ in range(50):
            splitter, found, rest = LineSplitter(100), [], stream
            while rest:
                size = rng.randrange(1, 30)
                found += splitter.feed(rest[:size])
                rest = rest[size:]
            self.assertEqual(found, lines)
            self.assertIsNone(splitter.finish())

    def test_long_lines_are_skipped_without_buffering(self):
        splitter = LineSplitter(10)
        self.assertEqual(list(splitter.feed(b"x" * 11)), [])
        self.assertEqual(len(splitter._buffer), 0)
        self.assertEqual(list(splitter.feed(b"x" * 1000)), [])
        self.assertEqual(list(splitter.feed(b"x\nok\n")), [None, b"ok"])
        self.assertEqual(list(splitter.feed(b"y" * 11 + b"\nok\n")), [None, b"ok"])

    def test_blank_lines_and_carriage_returns(self):
        self.assertEqual(list(LineSplitter(10).feed(b"\r\n \n a \r\n")), [b"a"])

    def test_last_line_without_newline(self):
        splitter = LineSplitter(10)
        list(splitter.feed(b"a\nb"))
        self.assertEqual(splitter.finish(), b"b")


class OutboxBehaviour(unittest.TestCase):
    def test_order_and_sizes(self):
        outbox = Outbox()
        for payload in (b"a", b"bb"):
            self.assertTrue(outbox.put(payload))
        self.assertEqual(outbox.pending_bytes, 3)
        self.assertEqual(outbox.take(), [b"a", b"bb"])
        self.assertEqual(outbox.pending_bytes, 0)
        self.assertEqual(outbox.take(), [])

    def test_messages_with_a_key_are_merged(self):
        outbox = Outbox()
        outbox.put(b"first", key="k")
        outbox.put(b"other")
        outbox.put(b"second", key="k")
        self.assertEqual(outbox.take(), [b"second", b"other"])
        outbox.put(b"third", key="k")
        self.assertEqual(outbox.take(), [b"third"])

    def test_only_optional_messages_are_dropped(self):
        outbox = Outbox(max_droppable=2)
        results = [outbox.put(b"p", droppable=True) for _ in range(4)]
        self.assertEqual(results, [True, True, False, False])
        self.assertTrue(outbox.put(b"response"))
        self.assertEqual(len(outbox.take()), 3)
        self.assertTrue(outbox.put(b"p", droppable=True))

    def test_close_keeps_what_is_queued(self):
        outbox = Outbox()
        outbox.put(b"last")
        outbox.close()
        self.assertFalse(outbox.put(b"late"))
        self.assertEqual(outbox.take(None), [b"last"])
        self.assertIsNone(outbox.take(None))

    def test_take_waits_for_a_message(self):
        outbox = Outbox()
        threading.Timer(0.05, outbox.put, (b"x",)).start()
        self.assertEqual(outbox.take(5), [b"x"])

    def test_waiting_until_there_is_room(self):
        outbox = Outbox()
        outbox.put(b"x" * 100)
        self.assertFalse(outbox.wait_until_below(50, timeout=0.01))
        threading.Timer(0.05, outbox.take).start()
        self.assertTrue(outbox.wait_until_below(50, timeout=5))


if __name__ == "__main__":
    unittest.main()
