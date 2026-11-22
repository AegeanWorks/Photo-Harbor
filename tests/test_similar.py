import io
import json
import threading
import time
import unittest

from photo_harbor.archive import ArchiveBook
from photo_harbor.database import SCHEMA_VERSION, Database
from photo_harbor.messages import Request
from photo_harbor.phash import hash_bands, hash_components, hash_pixels, hamming
from photo_harbor.records import Identity
from photo_harbor.similar_api import SimilarApi
from photo_harbor.similar_builder import SimilarBuilder
from tests.library_fixture import FIXED_NOW, Library, sha


class HashTest(unittest.TestCase):
    def test_a_gradient_becomes_a_hex_difference_hash(self):
        self.assertEqual(hash_pixels([0] * 72), "0000000000000000")
        self.assertEqual(hash_pixels(list(range(8, -1, -1)) * 8),
                         "ffffffffffffffff")
        self.assertIsNone(hash_pixels([0] * 71))

    def test_hamming_distance_and_connected_groups(self):
        self.assertEqual(hamming("0000000000000000", "0000000000000000"), 0)
        self.assertEqual(hamming("0000000000000000", "0000000000000001"), 1)
        self.assertEqual(hamming("0000000000000000", "000000000000000f"), 4)
        self.assertEqual(hamming("0000000000000000", "00000000000000ff"), 8)
        self.assertEqual(hamming("0000000000000000", "00000000000001ff"), 9)
        groups = hash_components(["0000000000000000", "000000000000000f",
                                   "1111111111111111"], radius=4)
        self.assertEqual(sorted(len(group) for group in groups), [1, 2])
        self.assertEqual(hash_components(["0000000000000000",
                                          "00000000000001ff"], radius=4),
                         [["0000000000000000"], ["00000000000001ff"]])
        self.assertEqual(len(hash_bands("0000000000000000", radius=8)), 10)
        self.assertEqual(hash_components(["0000000000000000",
                                          "0101010101010101"], radius=8),
                         [["0000000000000000", "0101010101010101"]])


class SimilarCatalogTest(unittest.TestCase):
    def setUp(self):
        self.lib = Library(self)
        self.one = self.lib.put(b"one", name="one.jpg").record.sha256
        self.two = self.lib.put(b"two", name="two.jpg").record.sha256
        self.three = self.lib.put(b"three", name="three.jpg").record.sha256
        self.four = self.lib.put(b"four", name="four.jpg").record.sha256
        self.lib.catalog.set_hash(self.one, "aaaaaaaaaaaaaaaa")
        self.lib.catalog.set_hash(self.two, "aaaaaaaaaaaa0000")
        self.lib.catalog.set_hash(self.three, "bbbbbbbbbbbbbbbb")
        self.lib.catalog.set_hash(self.four, "skip")

    def test_status_and_cached_groups_are_read_only(self):
        status = self.lib.catalog.similar_status(viewer="main")
        self.assertEqual(status, {"total": 4, "missing": 0, "skipped": 1, "indexed": 3,
                                  "ungrouped": 3, "grouped": 0})
        self.assertEqual(self.lib.catalog.rebuild_groups(radius=8), 2)
        status = self.lib.catalog.similar_status(viewer="main")
        self.assertEqual((status["ungrouped"], status["grouped"]), (0, 3))
        groups = self.lib.catalog.similar_groups(viewer="main")
        self.assertEqual(len(groups), 1)
        _, records = groups[0]
        self.assertEqual({record.sha256 for record in records}, {self.one, self.two})
        self.assertEqual(self.lib.catalog.stats().count, 4)

    def test_existing_hashes_are_grouped_by_a_rebuild(self):
        lib = Library(self)
        one = lib.put(b"one", name="one.jpg").record.sha256
        two = lib.put(b"two", name="two.jpg").record.sha256
        with lib.db.lock:
            lib.db.conn.executemany(
                "INSERT INTO photo_hashes (sha256, dhash) VALUES (?, ?)",
                [(one, "aaaaaaaaaaaaaaaa"), (two, "aaaaaaaaaaaa0000")])
        self.assertEqual(lib.catalog.rebuild_groups(radius=8), 1)
        self.assertEqual(lib.catalog.similar_status(viewer="main")["ungrouped"], 0)
        self.assertEqual(len(lib.catalog.similar_groups(viewer="main")), 1)

    def test_archiving_removes_a_photo_from_the_review(self):
        self.lib.catalog.rebuild_groups(radius=8)
        ArchiveBook(self.lib.db, now=lambda: FIXED_NOW).set("main", self.one, True)
        self.assertEqual(self.lib.catalog.similar_groups(viewer="main"), [])
        self.assertEqual(self.lib.catalog.similar_status(viewer="main")["total"], 3)

    def test_another_person_sees_only_their_copies(self):
        status = self.lib.catalog.similar_status(profile="ayse", viewer="ayse")
        self.assertEqual(status["total"], 0)
        self.assertEqual(self.lib.catalog.similar_groups(profile="ayse", viewer="ayse"), [])

    def test_rebuild_groups_honours_a_pre_set_cancel(self):
        cancel_event = threading.Event()
        cancel_event.set()
        self.assertEqual(self.lib.catalog.rebuild_groups(radius=8,
                                                          cancel_event=cancel_event), 0)
        self.assertEqual(self.lib.catalog.similar_groups(), [])

    def test_hash_components_stops_mid_scan_when_cancelled(self):
        hashes = [f"{i:016x}" for i in range(200)]
        self.assertEqual(len(hash_components(hashes, radius=8)), 1)
        event = threading.Event()
        calls = {"n": 0}
        # A large set makes the union-find loop long enough that a mid-flight
        # cancel must return before all candidates are visited.
        def stop_early(_value):
            calls["n"] += 1
            if calls["n"] == 5:
                event.set()

        original = hash_components
        try:
            import photo_harbor.phash as phash
            real_union = phash.hash_components
            def watched(values, radius=4, cancel_event=None):
                # Drive the real function with an event that flips mid-scan.
                class Flip:
                    def is_set(self):
                        stop_early(None)
                        return event.is_set()
                return real_union(values, radius=radius, cancel_event=Flip())
            phash.hash_components = watched
            self.assertEqual(watched(hashes, 8, event), [])
            self.assertGreaterEqual(calls["n"], 5)
        finally:
            phash.hash_components = original

    def test_concurrent_scan_changes_the_hash_set_and_the_write_is_skipped(self):
        import photo_harbor.catalog as catalog_module
        real = catalog_module.hash_components

        def inject_scan(_values, radius=8, cancel_event=None):
            # Stands in for a scan committing a new hash while the compute runs
            # outside the DB lock; the write phase must notice the change.
            self.lib.catalog.set_hash("ffffffffffffffff", "ffffffffffffffff")
            return [["aaaaaaaaaaaaaaaa", "aaaaaaaaaaaa0000"]]

        self.assertEqual(self.lib.catalog.rebuild_groups(radius=8), 2)
        before = self.lib.catalog.similar_groups(viewer="main")
        try:
            catalog_module.hash_components = inject_scan
            result = self.lib.catalog.rebuild_groups(radius=8)
        finally:
            catalog_module.hash_components = real
        self.assertEqual(result, 0)
        self.assertEqual(self.lib.catalog.similar_groups(viewer="main"), before)
        with self.lib.db.lock:
            inserted = self.lib.db.conn.execute(
                "SELECT COUNT(*) FROM photo_hashes WHERE dhash = ?",
                ("ffffffffffffffff",)).fetchone()[0]
        self.assertEqual(inserted, 1)

    def test_cancel_fired_at_the_write_lock_does_not_commit_stale_groups(self):
        import photo_harbor.catalog as catalog_module
        real = catalog_module.hash_components
        event = threading.Event()
        def cancel_at_compute(_values, radius=8, cancel_event=None):
            event.set()
            return [["0000000000000000"]]
        try:
            catalog_module.hash_components = cancel_at_compute
            result = self.lib.catalog.rebuild_groups(radius=8, cancel_event=event)
        finally:
            catalog_module.hash_components = real
        self.assertEqual(result, 0)
        self.assertEqual(self.lib.catalog.similar_groups(), [])


class SimilarApiTest(unittest.TestCase):
    def setUp(self):
        self.lib = Library(self)
        self.api = SimilarApi(self.lib.catalog, self.lib.store,
                              dhash=lambda path: "0123456789abcdef")
        self.one = self.lib.put(b"one", name="one.jpg").record.sha256
        self.two = self.lib.put(b"two", name="two.jpg").record.sha256

    def _request(self, method="GET", path="/api/similar", body=None):
        payload = json.dumps(body or {}).encode()
        return Request(method, path, body=io.BytesIO(payload), length=len(payload),
                       identity=Identity("main", True))

    def test_scan_indexes_visible_photos_and_listing_groups_them(self):
        scan = json.loads(self.api.scan(self._request("POST", "/api/similar/scan",
                                                      {"limit": 10})).body)
        self.assertEqual((scan["processed"], scan["indexed"], scan["skipped"]), (2, 2, 0))
        self.lib.catalog.rebuild_groups(radius=8)
        listing = json.loads(self.api.listing(self._request()).body)
        self.assertEqual(listing["status"]["indexed"], 2)
        self.assertEqual(listing["threshold"], 8)
        self.assertEqual(listing["groups"][0]["count"], 2)
        self.assertEqual({photo["sha256"] for photo in listing["groups"][0]["photos"]},
                         {self.one, self.two})

    def test_build_endpoint_starts_the_background_worker(self):
        class _Builder:
            def __init__(self):
                self.started = 0

            def start(self):
                self.started += 1
                return True

            def running(self):
                return False

            def error(self):
                return None

            def cancel(self):
                return False

        builder = _Builder()
        api = SimilarApi(self.lib.catalog, self.lib.store,
                         dhash=lambda path: None, builder=builder)
        result = json.loads(api.build(self._request("POST", "/api/similar/build")).body)
        self.assertEqual((result["started"], builder.started), (True, 1))

    def test_cancel_endpoint_signals_a_real_background_worker(self):
        class SlowCatalog:
            def __init__(self):
                self.started = threading.Event()

            def rebuild_groups(self, radius=8, cancel_event=None):
                self.started.set()
                while not cancel_event.is_set():
                    time.sleep(0.001)
                return 0

        catalog = SlowCatalog()
        builder = SimilarBuilder(catalog)
        api = SimilarApi(self.lib.catalog, self.lib.store,
                         dhash=lambda path: None, builder=builder)
        self.assertTrue(json.loads(api.build(self._request(
            "POST", "/api/similar/build")).body)["started"])
        self.assertTrue(catalog.started.wait(2))
        self.assertTrue(builder.running())
        result = json.loads(api.cancel(self._request("POST", "/api/similar/cancel")).body)
        self.assertEqual((result["cancelled"], result["building"]), (True, True))
        deadline = time.time() + 2
        while builder.running() and time.time() < deadline:
            time.sleep(0.005)
        self.assertFalse(builder.running())
        self.assertTrue(builder.cancelled())
        listing = json.loads(api.listing(self._request()).body)
        self.assertTrue(listing["cancelled"])

    def test_start_clears_a_previous_cancel(self):
        class BlockOnceCatalog:
            def __init__(self):
                self.calls = 0
                self.started = threading.Event()

            def rebuild_groups(self, radius=8, cancel_event=None):
                self.calls += 1
                if self.calls == 1:
                    self.started.set()
                    while not cancel_event.is_set():
                        time.sleep(0.001)
                return 0

        catalog = BlockOnceCatalog()
        builder = SimilarBuilder(catalog)
        self.assertTrue(builder.start())
        self.assertTrue(catalog.started.wait(2))
        self.assertTrue(builder.cancel())
        deadline = time.time() + 2
        while builder.running() and time.time() < deadline:
            time.sleep(0.005)
        self.assertTrue(builder.cancelled())

        self.assertTrue(builder.start())
        deadline = time.time() + 2
        while builder.running() and time.time() < deadline:
            time.sleep(0.005)
        self.assertFalse(builder.cancelled())

    def test_cancel_route_is_registered(self):
        import shutil
        import tempfile
        from pathlib import Path
        from photo_harbor.app import HarborApp
        from photo_harbor.config import load_or_create

        class NoPreviews:
            enabled = False

            def preview(self, *args, **kwargs):
                return None

        root = Path(tempfile.mkdtemp(prefix="harbor_cancel_"))
        self.addCleanup(shutil.rmtree, root, True)
        app = HarborApp(load_or_create(root), port=0, thumbs=NoPreviews(),
                        now=lambda: FIXED_NOW, password_iterations=1000)
        self.addCleanup(app.close)
        self.assertIsNotNone(app.router.match("POST", "/api/similar/cancel"))

    def test_unreadable_files_are_skipped_once(self):
        api = SimilarApi(self.lib.catalog, self.lib.store, dhash=lambda path: None)
        first = json.loads(api.scan(self._request("POST", "/api/similar/scan",
                                                  {"limit": 10})).body)
        self.assertEqual((first["indexed"], first["skipped"]), (0, 2))
        second = json.loads(api.scan(self._request("POST", "/api/similar/scan",
                                                   {"limit": 10})).body)
        self.assertEqual(second["processed"], 0)
        self.assertEqual(second["status"]["missing"], 0)


class SimilarMigrationTest(unittest.TestCase):
    def test_a_format_11_catalog_gains_the_hash_cache(self):
        lib = Library(self)
        path = lib.root / "v11.sqlite3"
        old = Database(path)
        old.conn.executescript("DROP TABLE photo_hashes; PRAGMA user_version=11;")
        old.close()
        db = Database(path)
        self.addCleanup(db.close)
        self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(db.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='photo_hashes'"
        ).fetchone()[0], 1)
        self.assertTrue((lib.root / "v11.sqlite3.v11.bak").exists())

    def test_a_format_12_catalog_gains_the_cached_group_tables(self):
        lib = Library(self)
        path = lib.root / "v12.sqlite3"
        old = Database(path)
        old.conn.executescript("DROP TABLE photo_groups;"
                               "DROP TABLE hash_groups; PRAGMA user_version=12;")
        old.close()
        db = Database(path)
        self.addCleanup(db.close)
        self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        for table in ("hash_groups", "photo_groups"):
            self.assertEqual(db.conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()[0], 1)
        self.assertTrue((lib.root / "v12.sqlite3.v12.bak").exists())
