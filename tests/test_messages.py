"""Unit tests for photo_harbor.messages: request/reply/range parsing."""

import io
import json
import unittest
from pathlib import Path

from photo_harbor.messages import (
    MAX_JSON_BYTES,
    NO_STORE,
    Request,
    Reply,
    error_reply,
    json_reply,
    parse_range,
    range_unsatisfiable,
)
from photo_harbor.errors import HarborError
from photo_harbor.records import Identity


class RequestTest(unittest.TestCase):
    def test_method_path_required(self):
        with self.assertRaises(TypeError):
            Request()
        req = Request("GET", "/api/test")
        self.assertEqual(req.method, "GET")
        self.assertEqual(req.path, "/api/test")

    def test_default_query(self):
        req = Request("GET", "/api/test")
        self.assertEqual(req.query, {})

    def test_default_headers(self):
        req = Request("GET", "/api/test")
        self.assertEqual(req.headers, {})

    def test_default_cookies(self):
        req = Request("GET", "/api/test")
        self.assertEqual(req.cookies, {})

    def test_profile_defaults_to_main(self):
        req = Request("GET", "/api/test")
        self.assertEqual(req.profile, "main")

    def test_profile_from_identity(self):
        identity = Identity(profile="alice", owner=False)
        req = Request("GET", "/api/test", identity=identity)
        self.assertEqual(req.profile, "alice")

    def test_owner_flag(self):
        self.assertFalse(Request("GET", "/api/test").owner)
        identity = Identity(profile="alice", owner=True)
        req = Request("GET", "/api/test", identity=identity)
        self.assertTrue(req.owner)

    def test_header_lookup_case_insensitive(self):
        # Headers dict uses lowercase keys for case-insensitive lookup
        req = Request("GET", "/api/test", headers={"content-type": "text/plain"})
        self.assertEqual(req.header("Content-Type"), "text/plain")
        self.assertEqual(req.header("content-type"), "text/plain")
        self.assertEqual(req.header("CONTENT-TYPE"), "text/plain")
        self.assertEqual(req.header("X-Custom"), "")

    def test_arg_lookup(self):
        req = Request("GET", "/api/test", query={"offset": "10", "limit": "20"})
        self.assertEqual(req.arg("offset"), "10")
        self.assertEqual(req.arg("limit"), "20")
        self.assertEqual(req.arg("missing"), "")
        self.assertEqual(req.arg("missing", "default"), "default")

    def test_json_empty_body(self):
        req = Request("POST", "/api/test", body=io.BytesIO(b""))
        self.assertEqual(req.json(), {})

    def test_json_simple_object(self):
        body = io.BytesIO(b'{"key": "value"}')
        req = Request("POST", "/api/test", body=body, length=17)
        self.assertEqual(req.json(), {"key": "value"})

    def test_json_oversized_body_raises(self):
        body = io.BytesIO(b"x" * (MAX_JSON_BYTES + 1))
        req = Request("POST", "/api/test", body=body, length=MAX_JSON_BYTES + 1)
        with self.assertRaises(HarborError) as ctx:
            req.json()
        self.assertEqual(ctx.exception.status, 413)

    def test_json_invalid_utf8_raises(self):
        body = io.BytesIO(b"\xff\xfe")
        req = Request("POST", "/api/test", body=body)
        with self.assertRaises(HarborError):
            req.json()

    def test_json_not_object_raises(self):
        body = io.BytesIO(b'["not", "a", "dict"]')
        req = Request("POST", "/api/test", body=body)
        with self.assertRaises(HarborError):
            req.json()


class ReplyTest(unittest.TestCase):
    def test_simple_reply(self):
        rep = Reply(200, b"body", "text/plain")
        self.assertEqual(rep.status, 200)
        self.assertEqual(rep.body, b"body")
        self.assertEqual(rep.content_type, "text/plain")
        self.assertEqual(rep.headers, ())
        self.assertIsNone(rep.file)
        self.assertFalse(rep.delete_after)

    def test_no_store_headers(self):
        rep = json_reply({"key": "value"})
        self.assertIn(("Cache-Control", "no-store"), rep.headers)


class JsonReplyTest(unittest.TestCase):
    def test_creates_valid_json(self):
        rep = json_reply({"name": "test", "value": 42})
        self.assertEqual(rep.status, 200)
        self.assertEqual(json.loads(rep.body), {"name": "test", "value": 42})

    def test_escapes_unicode(self):
        rep = json_reply({"text": "hello \u00e9"})
        # ensure_ascii=False means unicode is encoded as UTF-8 bytes, not escaped
        self.assertIn(b"\xc3\xa9", rep.body)  # UTF-8 encoding of e-acute
        self.assertEqual(json.loads(rep.body), {"text": "hello \u00e9"})

    def test_custom_status(self):
        rep = json_reply({"error": "not found"}, status=404)
        self.assertEqual(rep.status, 404)

    def test_extra_headers(self):
        rep = json_reply({}, headers=[("X-Custom", "value")])
        self.assertIn(("X-Custom", "value"), rep.headers)


class ErrorReplyTest(unittest.TestCase):
    def test_creates_error_json(self):
        error = HarborError("test error", "why", "fix")
        rep = error_reply(error)
        self.assertEqual(rep.status, 400)  # HarborError default status is 400
        data = json.loads(rep.body)
        self.assertIn("error", data)


class ParseRangeTest(unittest.TestCase):
    def test_none_value(self):
        self.assertIsNone(parse_range(None, 100))

    def test_empty_value(self):
        self.assertIsNone(parse_range("", 100))

    def test_not_bytes_prefix(self):
        self.assertIsNone(parse_range("items=0-9", 100))

    def test_multiple_ranges(self):
        self.assertIsNone(parse_range("bytes=0-9,10-19", 100))

    def test_closed_range(self):
        self.assertEqual(parse_range("bytes=2-4", 10), (2, 4))

    def test_suffix_range(self):
        self.assertEqual(parse_range("bytes=7-", 10), (7, 9))

    def test_prefix_range(self):
        self.assertEqual(parse_range("bytes=-3", 10), (7, 9))

    def test_unsatisfiable_range(self):
        self.assertIsNone(parse_range("bytes=12-20", 10))

    def test_invalid_range_format(self):
        self.assertIsNone(parse_range("bytes=abc-def", 10))

    def test_first_exceeds_last(self):
        self.assertIsNone(parse_range("bytes=5-3", 10))

    def test_negative_first(self):
        self.assertIsNone(parse_range("bytes=-5--1", 10))

    def test_zero_size(self):
        self.assertIsNone(parse_range("bytes=0-5", 0))


class UnsatisfiableRangeTest(unittest.TestCase):
    def test_only_well_formed_out_of_bounds_ranges_are_errors(self):
        self.assertTrue(range_unsatisfiable("bytes=99999-", 100))
        self.assertTrue(range_unsatisfiable("bytes=5-3", 100))
        self.assertTrue(range_unsatisfiable("bytes=100-", 100))
        self.assertFalse(range_unsatisfiable(None, 100))
        self.assertFalse(range_unsatisfiable("", 100))
        self.assertFalse(range_unsatisfiable("items=0-9", 100))
        self.assertFalse(range_unsatisfiable("bytes=0-9,10-19", 100))
        self.assertFalse(range_unsatisfiable("bytes=abc-def", 100))
        self.assertFalse(range_unsatisfiable("bytes=-5", 100))
        self.assertFalse(range_unsatisfiable("bytes=0-5", 0))
