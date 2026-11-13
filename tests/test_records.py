"""Unit tests for photo_harbor.records: immutable value objects."""

import unittest

from photo_harbor.records import (
    Album,
    FormatStorage,
    Identity,
    IngestResult,
    LibraryStats,
    MetadataCoverage,
    Outline,
    PersonStorage,
    PhotoFilter,
    PhotoRecord,
    Profile,
    StorageFile,
    StorageReport,
    Tag,
    TrashItem,
    UploadClaim,
)


class PhotoRecordTest(unittest.TestCase):
    def test_sort_time_uses_taken_at(self):
        record = PhotoRecord(
            sha256="abc", rel_path="p/a.jpg", size=100,
            original_name="a.jpg", media_type="image/jpeg",
            taken_at="2026-01-01", received_at="2026-01-02"
        )
        self.assertEqual(record.sort_time, "2026-01-01")

    def test_sort_time_falls_back_to_received_at(self):
        record = PhotoRecord(
            sha256="abc", rel_path="p/a.jpg", size=100,
            original_name="a.jpg", media_type="image/jpeg",
            taken_at=None, received_at="2026-01-02"
        )
        self.assertEqual(record.sort_time, "2026-01-02")

    def test_is_video_true(self):
        record = PhotoRecord(
            sha256="abc", rel_path="p/a.mp4", size=100,
            original_name="a.mp4", media_type="video/mp4",
            taken_at=None, received_at="2026-01-02"
        )
        self.assertTrue(record.is_video)

    def test_is_video_false(self):
        record = PhotoRecord(
            sha256="abc", rel_path="p/a.jpg", size=100,
            original_name="a.jpg", media_type="image/jpeg",
            taken_at=None, received_at="2026-01-02"
        )
        self.assertFalse(record.is_video)

    def test_frozen(self):
        record = PhotoRecord(
            sha256="abc", rel_path="p/a.jpg", size=100,
            original_name="a.jpg", media_type="image/jpeg",
            taken_at=None, received_at="2026-01-02"
        )
        with self.assertRaises(AttributeError):
            record.sha256 = "new"


class PhotoFilterTest(unittest.TestCase):
    def test_defaults(self):
        f = PhotoFilter()
        self.assertIsNone(f.month)
        self.assertIsNone(f.query)
        self.assertIsNone(f.kind)
        self.assertEqual(f.favorite, False)
        self.assertEqual(f.order, "newest")

    def test_all_fields_can_be_set(self):
        f = PhotoFilter(
            month="2026-01",
            query="test",
            kind="photo",
            profile="alice",
            viewer="alice",
            favorite=True,
            album=1,
            tag=2,
            place=(37.0, 23.7),
            camera="Camera",
            lens="Lens",
            missing="date",
            media_format="image/jpeg",
            start="2026-01-01",
            end="2026-01-31",
            day="01-15",
            archived=True,
            order="oldest"
        )
        self.assertEqual(f.month, "2026-01")
        self.assertEqual(f.query, "test")
        self.assertEqual(f.order, "oldest")


class IdentityTest(unittest.TestCase):
    def test_owner_flag(self):
        owner = Identity(profile="main", owner=True)
        self.assertTrue(owner.owner)

        user = Identity(profile="alice", owner=False)
        self.assertFalse(user.owner)

    def test_profile(self):
        id = Identity(profile="alice", owner=False)
        self.assertEqual(id.profile, "alice")

    def test_frozen(self):
        id = Identity(profile="alice", owner=False)
        with self.assertRaises(AttributeError):
            id.profile = "bob"


class DataclassFrozenTest(unittest.TestCase):
    """Verify all dataclasses are frozen (immutable)."""

    def test_upload_claim_frozen(self):
        claim = UploadClaim(original_name="test.jpg")
        with self.assertRaises(AttributeError):
            claim.original_name = "new.jpg"

    def test_ingest_result_frozen(self):
        record = PhotoRecord(
            sha256="abc", rel_path="p/a.jpg", size=100,
            original_name="a.jpg", media_type="image/jpeg",
            taken_at=None, received_at="2026-01-02"
        )
        result = IngestResult(status="stored", record=record)
        with self.assertRaises(AttributeError):
            result.status = "duplicate"

    def test_library_stats_frozen(self):
        stats = LibraryStats(count=10, total_bytes=1000, last_received=None)
        with self.assertRaises(AttributeError):
            stats.count = 11

    def test_metadata_coverage_frozen(self):
        cov = MetadataCoverage(
            total=100, missing_dates=10, missing_places=5,
            missing_cameras=2, missing_lenses=1
        )
        with self.assertRaises(AttributeError):
            cov.total = 101

    def test_outline_frozen(self):
        outline = Outline(months=(("2026-01", 10),), videos=5)
        with self.assertRaises(AttributeError):
            outline.videos = 6

    def test_album_frozen(self):
        album = Album(id=1, name="Test", count=5, cover=None)
        with self.assertRaises(AttributeError):
            album.name = "New"

    def test_tag_frozen(self):
        tag = Tag(id=1, name="Test", count=5)
        with self.assertRaises(AttributeError):
            tag.name = "New"

    def test_person_storage_frozen(self):
        storage = PersonStorage(profile="alice", count=10, bytes=1000)
        with self.assertRaises(AttributeError):
            storage.count = 11

    def test_storage_file_frozen(self):
        file = StorageFile(sha256="abc", name="a.jpg", size=100, time=None)
        with self.assertRaises(AttributeError):
            file.size = 101

    def test_format_storage_frozen(self):
        fmt = FormatStorage(media_type="image/jpeg", count=10, bytes=1000)
        with self.assertRaises(AttributeError):
            fmt.count = 11

    def test_storage_report_frozen(self):
        report = StorageReport(
            count=10, bytes=1000, photos=8, videos=2, shared=0, largest=()
        )
        with self.assertRaises(AttributeError):
            report.count = 11

    def test_trash_item_frozen(self):
        item = TrashItem(
            id=1, sha256="abc", name="a.jpg", size=100,
            media_type="image/jpeg", taken_at=None, trashed_at="2026-01-02"
        )
        with self.assertRaises(AttributeError):
            item.name = "b.jpg"

    def test_profile_frozen(self):
        profile = Profile(id="alice", name="Alice", key="key", folder="Alice")
        with self.assertRaises(AttributeError):
            profile.name = "Bob"
