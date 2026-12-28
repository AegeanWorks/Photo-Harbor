"""Unit tests for photo_harbor.naming: pure name/date/path logic."""

import unittest
from datetime import datetime
from unittest.mock import patch

from photo_harbor.naming import (
    MAX_STEM,
    folder_name,
    media_type,
    month_folder,
    parse_taken,
    safe_name,
)


class SafeNameTest(unittest.TestCase):
    def test_plain_name_passes(self):
        self.assertEqual(safe_name("IMG_1234.jpg"), "IMG_1234.jpg")

    def test_backslash_converted(self):
        # Backslash is replaced with forward slash, then path takes basename
        # and forbidden chars (forward slash) are replaced with underscore
        # Result: foo\bar.png -> foo/bar.png -> bar.png (basename) -> but / is forbidden -> bar.png
        # Actually the implementation replaces \ with / first, then PurePosixPath takes basename
        # So "foo\bar.png" becomes "foo/bar.png" -> basename is "bar.png"
        self.assertEqual(safe_name("foo\\bar.png"), "bar.png")

    def test_forbidden_chars_replaced(self):
        self.assertEqual(safe_name("aux<test>.txt"), "aux_test_.txt")
        self.assertEqual(safe_name('file"name.jpg'), "file_name.jpg")
        self.assertEqual(safe_name("a|b:c.jpg"), "a_b_c.jpg")

    def test_reserved_names_prefixed(self):
        self.assertEqual(safe_name("CON.jpg"), "_CON.jpg")
        self.assertEqual(safe_name("PRN.png"), "_PRN.png")
        self.assertEqual(safe_name("COM1.txt"), "_COM1.txt")
        self.assertEqual(safe_name("LPT9.dat"), "_LPT9.dat")

    def test_empty_becomes_photo(self):
        self.assertEqual(safe_name(""), "photo")
        self.assertEqual(safe_name("   "), "photo")
        self.assertEqual(safe_name("... . ."), "photo")

    def test_leading_dots_stripped(self):
        self.assertEqual(safe_name("...photo.jpg"), "photo.jpg")

    def test_long_stem_truncated(self):
        long_name = "a" * 200 + ".jpg"
        result = safe_name(long_name)
        self.assertEqual(len(result.split(".")[0]), MAX_STEM)

    def test_extension_lowercased(self):
        self.assertEqual(safe_name("Photo.JPG"), "Photo.jpg")

    def test_no_extension_keeps_name(self):
        self.assertEqual(safe_name("Makefile"), "Makefile")

    def test_control_chars_replaced(self):
        self.assertEqual(safe_name("file\x00name.txt"), "file_name.txt")
        self.assertEqual(safe_name("file\x1f.txt"), "file_.txt")


class ParseTakenTest(unittest.TestCase):
    def test_none_passes(self):
        self.assertIsNone(parse_taken(None))

    def test_iso_format(self):
        dt = parse_taken("2026-01-15T10:30:00")
        self.assertEqual(dt, datetime(2026, 1, 15, 10, 30, 0))

    def test_z_suffix_converted(self):
        dt = parse_taken("2026-01-15T10:30:00Z")
        self.assertEqual(dt, datetime(2026, 1, 15, 10, 30, 0, tzinfo=__import__('datetime').timezone.utc))

    def test_lowercase_z(self):
        dt = parse_taken("2026-01-15T10:30:00z")
        self.assertEqual(dt, datetime(2026, 1, 15, 10, 30, 0, tzinfo=__import__('datetime').timezone.utc))

    def test_offset_format(self):
        import datetime as dt_mod
        dt = parse_taken("2026-01-15T10:30:00+02:00")
        expected = datetime(2026, 1, 15, 10, 30, 0, tzinfo=dt_mod.timezone(dt_mod.timedelta(hours=2)))
        self.assertEqual(dt, expected)

    def test_whitespace_stripped(self):
        dt = parse_taken("  2026-01-15T10:30:00  ")
        self.assertEqual(dt, datetime(2026, 1, 15, 10, 30, 0))

    def test_invalid_returns_none(self):
        self.assertIsNone(parse_taken("not-a-date"))
        self.assertIsNone(parse_taken(""))


class MonthFolderTest(unittest.TestCase):
    def test_standard_date(self):
        dt = datetime(2026, 1, 15, 10, 30, 0)
        self.assertEqual(month_folder(dt), "2026/2026-01")

    def test_year_boundary(self):
        dt = datetime(2025, 12, 31)
        self.assertEqual(month_folder(dt), "2025/2025-12")

    def test_leap_year(self):
        dt = datetime(2024, 2, 29)
        self.assertEqual(month_folder(dt), "2024/2024-02")


class FolderNameTest(unittest.TestCase):
    def test_plain_name_passes(self):
        self.assertEqual(folder_name("Alice"), "Alice")

    def test_unicode_preserved(self):
        self.assertEqual(folder_name("Ayşe"), "Ayşe")
        self.assertEqual(folder_name("日本語"), "日本語")

    def test_forbidden_chars_replaced(self):
        self.assertEqual(folder_name("John<Doe"), "John_Doe")
        self.assertEqual(folder_name("Jane|Smith"), "Jane_Smith")

    def test_whitespace_collapsed(self):
        self.assertEqual(folder_name("John  Doe"), "John Doe")
        self.assertEqual(folder_name("  John  "), "John")

    def test_reserved_names_appended(self):
        # folder_name adds " photos" suffix for reserved folder/device names
        self.assertEqual(folder_name("CON"), "CON photos")
        self.assertEqual(folder_name("PRN"), "PRN photos")
        self.assertEqual(folder_name("photos"), "photos photos")
        # .harbor has leading dot stripped, so "harbor" is not in RESERVED_FOLDERS
        self.assertEqual(folder_name(".harbor"), "harbor")

    def test_long_name_truncated(self):
        long_name = "a" * 200
        result = folder_name(long_name)
        self.assertLessEqual(len(result), MAX_STEM + len(" photos"))

    def test_empty_becomes_person(self):
        self.assertEqual(folder_name(""), "Person")
        self.assertEqual(folder_name("   "), "Person")


class MediaTypeTest(unittest.TestCase):
    def test_extra_types(self):
        self.assertEqual(media_type("photo.heic"), "image/heic")
        self.assertEqual(media_type("photo.HEIC"), "image/heic")
        self.assertEqual(media_type("video.mov"), "video/quicktime")
        self.assertEqual(media_type("photo.dng"), "image/x-adobe-dng")
        self.assertEqual(media_type("video.m4v"), "video/x-m4v")
        self.assertEqual(media_type("video.heif"), "image/heif")

    def test_standard_types(self):
        self.assertEqual(media_type("photo.jpg"), "image/jpeg")
        self.assertEqual(media_type("photo.png"), "image/png")
        self.assertEqual(media_type("video.mp4"), "video/mp4")

    def test_unknown_fallback(self):
        with patch("mimetypes.guess_type", return_value=(None, None)):
            self.assertEqual(media_type("file.xyz"), "application/octet-stream")
        self.assertEqual(media_type("file"), "application/octet-stream")
