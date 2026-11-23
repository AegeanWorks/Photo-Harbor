"""Body readers must reject framing that could block on read(-1)."""

import io
import unittest

from photo_harbor.body_readers import ChunkedReader, LengthReader
from photo_harbor.errors import HarborError


class LengthReaderTest(unittest.TestCase):
    def test_negative_length_is_rejected(self):
        with self.assertRaises(HarborError):
            LengthReader(io.BytesIO(b"data"), -1)

    def test_positive_length_still_works(self):
        reader = LengthReader(io.BytesIO(b"abcdef"), 3)
        self.assertEqual(reader.read(), b"abc")
        self.assertTrue(reader.exhausted)


class ChunkedReaderTest(unittest.TestCase):
    def test_negative_chunk_size_is_rejected_before_reading(self):
        reader = ChunkedReader(io.BytesIO(b"-1\r\nabcdef"))
        with self.assertRaises(HarborError) as caught:
            reader.read()
        self.assertIn("negative chunk size", caught.exception.why)

    def test_zero_terminates_the_body(self):
        reader = ChunkedReader(io.BytesIO(b"3\r\nabc\r\n0\r\n\r\n"))
        self.assertEqual(reader.read(), b"abc")
        self.assertEqual(reader.read(), b"")
        self.assertTrue(reader.exhausted)

    def test_positive_chunk_still_works(self):
        reader = ChunkedReader(io.BytesIO(b"4\r\nabcd\r\n0\r\n\r\n"))
        self.assertEqual(reader.read(), b"abcd")

    def test_malformed_chunk_size_is_still_rejected(self):
        reader = ChunkedReader(io.BytesIO(b"zz\r\nabcd"))
        with self.assertRaises(HarborError):
            reader.read()


if __name__ == "__main__":
    unittest.main()
