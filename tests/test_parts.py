import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from photo_harbor.auth import is_home_network
from photo_harbor.backup import DailyBackup, mirror, verify
from photo_harbor.body_readers import ChunkedReader, LengthReader
from photo_harbor.config import load_or_create, rotate_key
from photo_harbor.errors import HarborError
from photo_harbor.messages import Request, parse_range
from photo_harbor.router import Router


def temp_dir(test_case) -> Path:
    path = Path(tempfile.mkdtemp(prefix="harbor_parts_"))
    test_case.addCleanup(shutil.rmtree, path, True)
    return path


class RangeTest(unittest.TestCase):
    def test_closed_open_and_suffix_ranges(self):
        self.assertEqual(parse_range("bytes=2-4", 10), (2, 4))
        self.assertEqual(parse_range("bytes=7-", 10), (7, 9))
        self.assertEqual(parse_range("bytes=-3", 10), (7, 9))

    def test_unsatisfiable_or_multiple_ranges_mean_the_whole_file(self):
        self.assertIsNone(parse_range("bytes=12-20", 10))
        self.assertIsNone(parse_range("bytes=0-1,4-5", 10))
        self.assertIsNone(parse_range("items=0-1", 10))


class BodyReaderTest(unittest.TestCase):
    def test_length_reader_stops_at_the_length(self):
        reader = LengthReader(io.BytesIO(b"abcdef"), 4)
        self.assertEqual(reader.read(), b"abcd")
        self.assertTrue(reader.exhausted)

    def test_chunked_reader_decodes_and_consumes_the_trailer(self):
        raw = io.BytesIO(b"3\r\nabc\r\n2;ext=1\r\nde\r\n0\r\n\r\nNEXT")
        reader = ChunkedReader(raw)
        self.assertEqual(reader.read(10) + reader.read(10) + reader.read(10), b"abcde")
        self.assertTrue(reader.exhausted)
        self.assertEqual(raw.read(), b"NEXT")

    def test_json_body_must_be_an_object(self):
        request = Request("POST", "/", body=io.BytesIO(b"[1]"), length=3)
        with self.assertRaises(HarborError):
            request.json()

    def test_a_json_body_split_over_chunks_is_read_whole(self):
        raw = io.BytesIO(b'7\r\n{"a": 1\r\n1\r\n}\r\n0\r\n\r\n')
        request = Request("POST", "/", body=ChunkedReader(raw), length=None)
        self.assertEqual(request.json(), {"a": 1})

    def test_a_chunked_json_body_over_the_cap_is_refused(self):
        from photo_harbor.messages import MAX_JSON_BYTES
        payload = b"x" * (MAX_JSON_BYTES + 10)
        raw = io.BytesIO(f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n")
        request = Request("POST", "/", body=ChunkedReader(raw), length=None)
        with self.assertRaises(HarborError) as caught:
            request.json()
        self.assertEqual(caught.exception.status, 413)


class AtomicPlacementTest(unittest.TestCase):
    def test_concurrent_writes_to_one_path_do_not_share_a_temp_file(self):
        # Two writers that pick the same temp name break each other: the first os.replace()
        # takes the second's temp file, and the loser raises FileNotFoundError after the
        # winner's bytes are already durable.
        from photo_harbor.atomic_file import write_atomic
        root = temp_dir(self)
        target = root / "state.json"
        seen = []
        real_replace = os.replace

        def record_replace(src, dst):
            seen.append(src.name)
            return real_replace(src, dst)

        with patch("photo_harbor.atomic_file.os.replace", side_effect=record_replace):
            for payload in (b"a" * 100, b"b" * 100):
                write_atomic(target, payload)
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1], "each write needs its own temp file")

    def test_placing_a_new_name_refuses_an_existing_file(self):
        from photo_harbor.atomic_file import place_exclusive
        root = temp_dir(self)
        source, target = root / "incoming", root / "month" / "photo.jpg"
        target.parent.mkdir(parents=True)
        source.write_bytes(b"new bytes")
        target.write_bytes(b"older bytes")
        with self.assertRaises(FileExistsError):
            place_exclusive(source, target)
        self.assertEqual(target.read_bytes(), b"older bytes")
        self.assertEqual(source.read_bytes(), b"new bytes")

    def test_placing_moves_the_bytes_and_removes_the_source(self):
        from photo_harbor.atomic_file import place_exclusive
        root = temp_dir(self)
        source, target = root / "incoming", root / "month" / "photo.jpg"
        source.write_bytes(b"new bytes")
        place_exclusive(source, target)
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"new bytes")

    def test_a_copy_fallback_also_refuses_an_existing_file(self):
        from unittest.mock import patch
        from photo_harbor.atomic_file import place_exclusive
        root = temp_dir(self)
        source, target = root / "incoming", root / "month" / "photo.jpg"
        target.parent.mkdir(parents=True)
        source.write_bytes(b"new bytes")
        target.write_bytes(b"older bytes")
        with patch("photo_harbor.atomic_file.os.link", side_effect=OSError("no links here")):
            with self.assertRaises(FileExistsError):
                place_exclusive(source, target)
        self.assertEqual(target.read_bytes(), b"older bytes")

    def test_a_copy_fallback_still_places_the_bytes(self):
        from unittest.mock import patch
        from photo_harbor.atomic_file import place_exclusive
        root = temp_dir(self)
        source, target = root / "incoming", root / "month" / "photo.jpg"
        source.write_bytes(b"new bytes")
        with patch("photo_harbor.atomic_file.os.link", side_effect=OSError("no links here")):
            place_exclusive(source, target)
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"new bytes")


class RouterTest(unittest.TestCase):
    def test_exact_and_prefix_routes(self):
        router = Router()
        router.add("GET", "/", "index", public=True)
        router.add("GET", "/media/", "media")
        self.assertEqual(router.match("GET", "/").handler, "index")
        self.assertEqual(router.match("GET", "/media/abc").param, "abc")
        self.assertIsNone(router.match("GET", "/media/a/b"))
        self.assertIsNone(router.match("POST", "/media/abc"))

    def test_an_exact_trailing_slash_route_is_not_a_prefix(self):
        router = Router()
        router.add_exact("GET", "/android/", "page")
        self.assertEqual(router.match("GET", "/android/").handler, "page")
        self.assertIsNone(router.match("GET", "/android/other"))


class HomeNetworkTest(unittest.TestCase):
    def test_private_addresses_are_home(self):
        for address in ("192.168.1.20", "10.0.0.5", "127.0.0.1", "::ffff:192.168.1.9", "fe80::1%12"):
            self.assertTrue(is_home_network(address), address)

    def test_public_addresses_are_not(self):
        self.assertFalse(is_home_network("8.8.8.8"))
        self.assertFalse(is_home_network("not an ip"))


class ConfigTest(unittest.TestCase):
    def test_first_run_creates_a_key_that_later_runs_reuse(self):
        library = temp_dir(self)
        first = load_or_create(library)
        self.assertGreaterEqual(len(first.key), 16)
        self.assertEqual(load_or_create(library).key, first.key)

    def test_a_damaged_file_is_restored_from_its_backup(self):
        library = temp_dir(self)
        rotate_key(library)
        second = rotate_key(library)
        config = library / ".harbor" / "config.json"
        config.write_text("{broken", encoding="utf-8")
        restored = load_or_create(library)
        self.assertNotEqual(restored.key, second.key)
        self.assertTrue((library / ".harbor" / "config.json.corrupt").exists())

    def test_an_unknown_version_is_refused_without_touching_the_file(self):
        library = temp_dir(self)
        config = library / ".harbor" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"version": 9, "key": "x" * 20}), encoding="utf-8")
        with self.assertRaises(HarborError):
            load_or_create(library)
        self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["version"], 9)


class BackupTest(unittest.TestCase):
    def test_copies_new_files_and_skips_ones_already_there(self):
        root = temp_dir(self)
        source, target = root / "photos", root / "backup"
        (source / "2026" / "10").mkdir(parents=True)
        (source / "2026" / "10" / "a.heic").write_bytes(b"aaa")
        first = mirror(source, target)
        second = mirror(source, target)
        self.assertEqual((first.copied, second.copied, second.unchanged), (1, 0, 1))
        self.assertEqual((target / "2026" / "10" / "a.heic").read_bytes(), b"aaa")

    def test_refuses_a_target_inside_the_library(self):
        root = temp_dir(self)
        with self.assertRaises(HarborError):
            mirror(root, root / "inside")

    def test_verify_hashes_every_copy_and_reports_damage(self):
        root = temp_dir(self)
        source, target = root / "photos", root / "backup"
        (source / "2026" / "10").mkdir(parents=True)
        (source / "2026" / "10" / "a.heic").write_bytes(b"aaa")
        (source / "2026" / "10" / "b.heic").write_bytes(b"bbb")
        mirror(source, target)
        clean = verify(source, target)
        self.assertTrue(clean.ok)
        self.assertEqual((clean.checked, clean.bytes_checked, clean.extra), (2, 6, 0))
        (target / "2026" / "10" / "a.heic").write_bytes(b"zzz")
        (target / "2026" / "10" / "b.heic").unlink()
        (target / "2026" / "10" / "old.heic").write_bytes(b"old")
        damaged = verify(source, target)
        self.assertFalse(damaged.ok)
        self.assertEqual((damaged.checked, damaged.missing, damaged.different, damaged.extra),
                         (2, 1, 1, 1))
        self.assertEqual(sorted(kind for _, kind in damaged.problems), ["different", "missing"])

    def test_mirror_recopies_same_size_content_change(self):
        root = temp_dir(self)
        source, target = root / "photos", root / "backup"
        (source / "2026" / "10").mkdir(parents=True)
        (source / "2026" / "10" / "a.jpg").write_bytes(b"original-bytes!!")
        self.assertEqual(mirror(source, target).copied, 1)
        (target / "2026" / "10" / "a.jpg").write_bytes(b"tampered-xxxxxxx")
        report = mirror(source, target)
        self.assertEqual((report.copied, report.unchanged), (1, 0))
        self.assertEqual((target / "2026" / "10" / "a.jpg").read_bytes(),
                         b"original-bytes!!")
        self.assertTrue(verify(source, target).ok)

    def test_verify_refuses_a_target_that_is_not_there(self):
        root = temp_dir(self)
        with self.assertRaises(HarborError):
            verify(root, root / "missing")

    def test_a_missing_source_is_refused_instead_of_an_empty_success(self):
        root = temp_dir(self)
        target = root / "backup"
        target.mkdir()
        with self.assertRaises(HarborError):
            mirror(root / "missing", target)
        with self.assertRaises(HarborError):
            verify(root / "missing", target)
        missing = DailyBackup(root / "missing", target, log=lambda text: None)
        self.assertIsNotNone(missing.run_once().error)

    def test_a_backup_run_records_its_last_status(self):
        root = temp_dir(self)
        source, target = root / "photos", root / "backup"
        source.mkdir()
        (source / "a.jpg").write_bytes(b"aaa")
        backup = DailyBackup(source, target, log=lambda text: None)
        status = backup.run_once()
        self.assertIsNotNone(status.last_at)
        self.assertEqual((status.copied, status.unchanged, status.bytes_copied),
                         (1, 0, 3))
        self.assertIsNone(status.error)
        self.assertEqual(backup.status(), status)
        backup.stop()
        broken = DailyBackup(source, source / "inside", log=lambda text: None)
        self.assertIsNotNone(broken.run_once().error)


class ThumbnailerTest(unittest.TestCase):
    def test_without_pillow_previews_are_off(self):
        from photo_harbor.thumbs import Thumbnailer
        thumbs = Thumbnailer(temp_dir(self), pillow=lambda: None)
        self.assertFalse(thumbs.enabled)

    def test_prune_removes_only_previews_of_photos_that_are_gone(self):
        from photo_harbor.thumbs import Thumbnailer
        cache = temp_dir(self)
        live = "a" * 64
        gone = "b" * 64
        for digest in (live, gone):
            path = cache / digest[:2] / f"{digest}.jpg"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"jpeg")
        thumbs = Thumbnailer(cache, pillow=lambda: None)
        self.assertEqual(thumbs.prune({live}), 1)
        self.assertTrue((cache / live[:2] / f"{live}.jpg").exists())
        self.assertFalse((cache / gone[:2] / f"{gone}.jpg").exists())


class ArchiveUiTest(unittest.TestCase):
    def test_gallery_archive_is_reachable_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-scope="archive"', 'id="rail-archived"',
                        'id="viewer-archive"', 'id="select-archive"'):
            self.assertIn(element, page)
        self.assertIn('params.set("archived", "1")', script)
        self.assertIn("/api/archive", script)
        self.assertIn("selectArchive", script)
        self.assertIn("bulkArchive", script)
        self.assertIn("toggleArchiveCurrent", script)


class TagUiTest(unittest.TestCase):
    def test_gallery_tags_are_reachable_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('id="rail-tags"', 'id="tag-new"', 'id="select-tag"',
                        'id="select-tags"', 'id="viewer-tag-add"', 'id="viewer-tags"'):
            self.assertIn(element, page)
        self.assertIn('params.set("tag", String(state.scope.tag))', script)
        self.assertIn("/api/tags", script)
        self.assertIn("/api/photo-tags", script)
        self.assertIn("selectTag", script)
        self.assertIn("bulkTag", script)
        self.assertIn("toggleTagMenu", script)


class PlaceUiTest(unittest.TestCase):
    def test_gallery_places_are_reachable_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="rail-places"', page)
        self.assertIn('params.set("place", state.scope.place)', script)
        self.assertIn("placeLabel", script)
        self.assertIn("selectPlace", script)
        self.assertIn("data-place", script)


class CameraUiTest(unittest.TestCase):
    def test_gallery_cameras_are_reachable_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="rail-cameras"', page)
        self.assertIn('params.set("camera", state.scope.camera)', script)
        self.assertIn("selectCamera", script)
        self.assertIn("data-camera", script)


class SimilarUiTest(unittest.TestCase):
    def test_similar_review_is_read_only_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="similar"', 'id="view-similar"',
                        'id="similar-scan"', 'id="similar-build"',
                        'id="similar-groups"', 'id="similar-threshold"',
                        'id="similar-compare"', 'id="compare-stage"',
                        'id="compare-close"'):
            self.assertIn(element, page)
        self.assertIn("/api/similar", script)
        self.assertIn("/api/similar/scan", script)
        self.assertIn("/api/similar/build", script)
        self.assertIn('id="similar-cancel"', page)
        self.assertIn("/api/similar/cancel", script)
        self.assertIn("cancelSimilarBuild", script)
        self.assertIn('$("similar-cancel").addEventListener', script)
        self.assertIn("data.cancelled", script)
        self.assertIn("loadSimilar", script)
        self.assertIn("scanSimilar", script)
        self.assertIn("startSimilarBuild", script)
        self.assertIn("openCompare", script)
        self.assertIn("closeCompare", script)
        self.assertIn("Compare side by side", script)
        self.assertIn("data.threshold", script)
        self.assertIn("data.building", script)
        self.assertNotIn("deleteSimilar", script)


class ClientStateFixUiTest(unittest.TestCase):
    def test_upload_label_uses_the_frozen_target(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("const active = uploads.queue[0];", script)
        self.assertIn("active.profile", script)
        self.assertIn("const target = (active && active.profile)", script)

    def test_album_menu_resets_its_aria_state(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('$("viewer-album-add").setAttribute("aria-expanded", "false");', script)
        self.assertIn('$("viewer-album-add").setAttribute("aria-expanded", "true");', script)

    def test_similar_scan_has_an_abort_flag_checked_between_batches(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("similarAbort", script)
        self.assertIn("state.similarAbort = false", script)
        self.assertIn("batch < 100 && !state.similarAbort", script)
        self.assertIn("state.similarAbort = true", script)
        self.assertIn("Scan stopped after", script)


class BackupTempTest(unittest.TestCase):
    def test_two_mirrors_use_distinct_temporary_files(self):
        import shutil
        import tempfile
        import threading
        from pathlib import Path
        import photo_harbor.backup as backup_module

        root = Path(tempfile.mkdtemp(prefix="harbor_backup_tmp_"))
        self.addCleanup(shutil.rmtree, root, True)
        source, target = root / "library", root / "backup"
        source.mkdir()
        target.mkdir()
        (source / "one.jpg").write_bytes(b"a" * 16)

        real_copy = backup_module.shutil.copyfile
        temps = []
        gate = threading.Event()
        entered = threading.Event()

        def recording_copy(src, dst):
            temps.append(str(dst))
            entered.set()
            if not gate.wait(2):
                raise AssertionError("mirror never released")
            return real_copy(src, dst)

        errors = []

        def mirror():
            try:
                backup_module.mirror(source, target)
            except Exception as exc:  # collect and assert in the main thread
                errors.append(exc)

        original = backup_module.shutil.copyfile
        try:
            backup_module.shutil.copyfile = recording_copy
            first = threading.Thread(target=mirror)
            first.start()
            self.assertTrue(entered.wait(2))
            second = threading.Thread(target=mirror)
            second.start()
            gate.set()
            first.join(4)
            second.join(4)
        finally:
            backup_module.shutil.copyfile = original

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(temps), 2)
        self.assertEqual(len(set(temps)), 2, "two mirrors shared one temp file")
        self.assertEqual((target / "one.jpg").read_bytes(), b"a" * 16)
        self.assertEqual(list(target.glob(".tmp_*")), [])


class ConfigRecoveryTest(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        from pathlib import Path

        self.root = Path(tempfile.mkdtemp(prefix="harbor_cfg_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = self.root / ".harbor"
        self.state.mkdir()
        self.path = self.state / "config.json"
        import json
        self.key = "test-key-0000000000000000"
        self.backup_bytes = json.dumps({"version": 1, "key": self.key}).encode()

    def test_damaged_config_restores_the_backup_key(self):
        from photo_harbor.config import load_or_create
        self.path.write_bytes(b"{damaged")
        self.path.with_name("config.json.bak").write_bytes(self.backup_bytes)
        settings = load_or_create(self.root)
        self.assertEqual(settings.key, self.key)
        self.assertEqual(self.path.read_bytes(), self.backup_bytes)
        self.assertEqual(self.path.with_name("config.json.corrupt").read_bytes(), b"{damaged")

    def test_failed_restore_keeps_the_damaged_file_for_a_retry(self):
        import photo_harbor.config as config_module
        from photo_harbor.config import load_or_create

        self.path.write_bytes(b"{damaged")
        self.path.with_name("config.json.bak").write_bytes(self.backup_bytes)
        real = config_module.write_atomic
        calls = []

        def failing_once(path, data, **kwargs):
            calls.append(path)
            if path == self.path and len(calls) == 1:
                raise OSError("disk full")
            return real(path, data, **kwargs)

        try:
            config_module.write_atomic = failing_once
            with self.assertRaises(OSError):
                load_or_create(self.root)
        finally:
            config_module.write_atomic = real
        # The damaged file is still in place; no key rotation happened.
        self.assertEqual(self.path.read_bytes(), b"{damaged")
        self.assertFalse(self.path.with_name("config.json.corrupt").exists())
        self.assertEqual(load_or_create(self.root).key, self.key)

    def test_no_backup_raises_and_leaves_the_damaged_file(self):
        from photo_harbor.config import load_or_create
        from photo_harbor.errors import HarborError

        self.path.write_bytes(b"{damaged")
        with self.assertRaises(HarborError):
            load_or_create(self.root)
        self.assertEqual(self.path.read_bytes(), b"{damaged")


class BackupDaemonTest(unittest.TestCase):
    def test_an_unexpected_error_is_recorded_without_killing_the_daemon(self):
        import shutil
        import tempfile
        import time
        from pathlib import Path
        from photo_harbor.backup import DailyBackup

        root = Path(tempfile.mkdtemp(prefix="harbor_daemon_"))
        self.addCleanup(shutil.rmtree, root, True)
        source, target = root / "library", root / "backup"
        source.mkdir()
        target.mkdir()

        daemon = DailyBackup(source, target, log=lambda *_: None)
        calls = []

        def failing_once():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("unexpected fault")
            daemon.stop()

        daemon.run_once = failing_once
        self.addCleanup(daemon.stop)
        daemon.start()
        deadline = time.time() + 3
        while time.time() < deadline and not calls:
            time.sleep(0.01)
        # The thread is still alive after the exception; status carries the error.
        deadline = time.time() + 3
        while time.time() < deadline and "unexpected" not in (daemon.status().error or ""):
            time.sleep(0.01)
        self.assertIn("unexpected fault", daemon.status().error or "")
        self.assertTrue(daemon._thread.is_alive() or daemon._stop.is_set())


class MapUiTest(unittest.TestCase):
    def test_offline_map_is_embedded_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="map"', 'id="view-map"', 'id="photo-map"',
                        'id="map-points"', 'id="map-list"', 'id="map-status"'):
            self.assertIn(element, page)
        self.assertIn("map-land", page)
        self.assertIn("loadMap", script)
        self.assertIn("mapPoint", script)
        self.assertIn("/api/outline", script)
        self.assertNotIn("tile.openstreetmap", page)
        self.assertNotIn("mapbox", page.lower())


class SidecarUiTest(unittest.TestCase):
    def test_sidecar_export_is_reachable_for_selection_and_viewer(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('id="select-sidecar"', 'id="select-sidecars"',
                        'id="sidecar-json"', 'id="sidecar-xmp"',
                        'id="viewer-sidecar"'):
            self.assertIn(element, page)
        self.assertIn("/api/sidecar", script)
        self.assertIn("downloadSidecars", script)
        self.assertIn("sidecarCurrent", script)


class LensUiTest(unittest.TestCase):
    def test_gallery_lenses_are_reachable_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="rail-lenses"', page)
        self.assertIn('params.set("lens", state.scope.lens)', script)
        self.assertIn("selectLens", script)
        self.assertIn("data-lens", script)
        self.assertIn("outline.lenses", script)


class FolderUiTest(unittest.TestCase):
    def test_read_only_folders_view_is_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="folders"', 'id="view-folders"',
                        'id="folders-tree"', 'id="folders-status"'):
            self.assertIn(element, page)
        self.assertIn("/api/folders", script)
        self.assertIn("loadFolders", script)
        self.assertIn("openFolder", script)


class ScrubberUiTest(unittest.TestCase):
    def test_timeline_scrubber_is_wired_to_outline_months(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('id="timeline-scrubber"', 'id="scrubber-year"',
                        'id="scrubber-month"', 'id="scrubber-newer"',
                        'id="scrubber-older"', 'id="scrubber-current"'):
            self.assertIn(element, page)
        self.assertIn("renderScrubber", script)
        self.assertIn("jumpToMonth", script)
        self.assertIn("stepScrubber", script)
        self.assertIn("state.months", script)


class SortUiTest(unittest.TestCase):
    def test_recently_added_sort_is_offered_and_sent(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('<option value="recent">Recently added</option>', page)
        self.assertIn('params.set("order", state.scope.order)', script)


class VirtualGridUiTest(unittest.TestCase):
    def test_day_grid_is_windowed_and_keeps_scroll_height(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        style = (root / "photo_harbor" / "web" / "app.css").read_text(encoding="utf-8")
        for symbol in ("dayList", "layoutDays", "renderDay", "unrenderDay",
                       "renderWindow", "scheduleWindow", "gridTemplateRows"):
            self.assertIn(symbol, script)
        self.assertIn("virtual-day", style)
        self.assertIn("window.addEventListener(\"scroll\", scheduleWindow", script)
        self.assertIn("window.addEventListener(\"resize\"", script)


class ExploreUiTest(unittest.TestCase):
    def test_explore_statistics_are_wired_to_outline(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="explore"', 'id="view-explore"',
                        'id="explore-cards"', 'id="explore-status"',
                        'id="explore-sections"'):
            self.assertIn(element, page)
        self.assertIn("loadExplore", script)
        self.assertIn("exploreList", script)
        self.assertIn("outline.places", script)
        self.assertIn("outline.cameras", script)
        self.assertIn("outline.lenses", script)
        self.assertIn("/api/outline", script)


class AlbumsUiTest(unittest.TestCase):
    def test_albums_overview_is_wired_to_covers_and_counts(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="albums"', 'id="view-albums"',
                        'id="albums-grid"', 'id="albums-status"'):
            self.assertIn(element, page)
        self.assertIn("/api/albums", script)
        self.assertIn("loadAlbumOverview", script)
        self.assertIn("selectAlbum", script)
        self.assertIn("album.cover", script)


class TagsOverviewUiTest(unittest.TestCase):
    def test_tags_overview_is_wired_to_counts(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="tags"', 'id="view-tags"',
                        'id="tags-grid"', 'id="tags-status"'):
            self.assertIn(element, page)
        self.assertIn("/api/tags", script)
        self.assertIn("loadTagOverview", script)
        self.assertIn("selectTag", script)
        self.assertIn("tag.count", script)


class PeopleOverviewUiTest(unittest.TestCase):
    def test_people_overview_is_wired_to_profiles(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="people"', 'id="view-people"',
                        'id="people-grid"', 'id="people-status"'):
            self.assertIn(element, page)
        self.assertIn("/api/profiles", script)
        self.assertIn("loadPeopleOverview", script)
        self.assertIn("selectPerson", script)
        self.assertIn("last_sync", script)
        self.assertIn("person.folder", script)


class ActivityUiTest(unittest.TestCase):
    def test_activity_overview_is_read_only_and_wired(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="activity"', 'id="view-activity"',
                        'id="activity-list"', 'id="activity-status"'):
            self.assertIn(element, page)
        self.assertIn("/api/activity", script)
        self.assertIn("loadActivity", script)
        self.assertIn("ACTIVITY_LABELS", script)
        self.assertNotIn("deleteActivity", script)


class HealthUiTest(unittest.TestCase):
    def test_health_overview_is_read_only_and_aggregates_apis(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for element in ('data-view="health"', 'id="view-health"',
                        'id="health-cards"', 'id="health-panels"',
                        'id="health-status"'):
            self.assertIn(element, page)
        for endpoint in ("/api/status", "/api/storage", "/api/backup", "/api/trash"):
            self.assertIn(endpoint, script)
        self.assertIn("loadHealth", script)
        self.assertIn("healthPanel", script)
        self.assertIn("status.coverage", script)
        self.assertIn("storage.formats", script)
        self.assertIn("formatLabel", script)
        for label in ("Metadata coverage", "Missing dates", "Missing places",
                      "Missing cameras", "Missing lenses", "Formats"):
            self.assertIn(label, script)
        self.assertNotIn("emptyTrash", script.split("async function loadHealth")[1].split("const ACTIVITY_LABELS")[0])

    def test_health_coverage_rows_open_missing_filters(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        styles = (root / "photo_harbor" / "web" / "app.css").read_text(encoding="utf-8")
        for text in ('params.set("missing"', "selectMissing", "health-action",
                     "Click a missing row to see those photos."):
            self.assertIn(text, script)
        self.assertIn(".health-action", styles)

    def test_health_format_rows_open_format_filters(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for text in ('params.set("format"', "selectFormat", "formatLabel",
                     "Click a format to see those files."):
            self.assertIn(text, script)

    def test_health_integrity_panel_reads_the_check_journal(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        for text in ('state.owner ? api("/api/integrity")', "integrity.last",
                     '"Integrity"', "No damaged files reported.", "Check all files",
                     '"Damaged then"', "Every damaged file has since been stored again."):
            self.assertIn(text, script)

    def test_start_loads_people_before_the_persisted_view(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        start = script.split("async function start()", 1)[1].split("function ", 1)[0]
        self.assertIn("await loadPeople();", start)
        self.assertLess(start.index("await loadPeople();"), start.index("show(view);"))

    def test_health_waits_for_owner_status_when_opened_early(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        health = script.split("async function loadHealth()", 1)[1].split("async function", 1)[0]
        self.assertIn("state.people.length === 0", health)
        self.assertIn("await loadPeople();", health)


class AndroidVersionTest(unittest.TestCase):
    def test_gallery_android_card_has_live_download_controls(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="android-download"', page)
        self.assertIn('id="android-meta"', page)
        self.assertIn("/android/Harbor.apk", page)
        self.assertIn("/api/android", script)
        self.assertIn("loadAndroid", script)

    def test_android_page_loads_its_script_from_a_csp_allowed_file(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "photo_harbor" / "web" / "android" / "index.html").read_text(
            encoding="utf-8")
        self.assertNotIn("<script>", page)
        self.assertNotIn("<style>", page)
        self.assertIn('src="/android/meta.js"', page)
        self.assertIn('href="/android/style.css"', page)
        self.assertTrue((root / "photo_harbor" / "web" / "android" / "meta.js").is_file())
        self.assertTrue((root / "photo_harbor" / "web" / "android" / "style.css").is_file())

    def test_android_requests_partial_media_access(self):
        root = Path(__file__).resolve().parents[1]
        activity = (root / "android" / "src" / "works" / "aegean" / "harbor"
                    / "MainActivity.java").read_text(encoding="utf-8")
        engine = (root / "android" / "src" / "works" / "aegean" / "harbor"
                  / "SyncEngine.java").read_text(encoding="utf-8")
        self.assertIn("READ_MEDIA_VISUAL_USER_SELECTED", activity)
        self.assertIn("hasMediaAccess", engine)
        self.assertIn("READ_MEDIA_VISUAL_USER_SELECTED", engine)

    def test_android_version_constants_match_the_build(self):
        import hashlib
        import json
        import re
        root = Path(__file__).resolve().parents[1]
        build = (root / "android" / "build.py").read_text(encoding="utf-8")
        activity = (root / "android" / "src" / "works" / "aegean" / "harbor"
                    / "MainActivity.java").read_text(encoding="utf-8")
        manifest_text = (root / "android" / "AndroidManifest.xml").read_text(encoding="utf-8")
        sidecar_path = root / "photo_harbor" / "web" / "android" / "Harbor.apk.json"
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        version = re.search(r'VERSION\s*=\s*"([^"]+)"', build).group(1)
        code = re.search(r"VERSION_CODE\s*=\s*(\d+)", build).group(1)
        self.assertEqual(version, re.search(r'VERSION_NAME\s*=\s*"([^"]+)"', activity).group(1))
        self.assertEqual(code, re.search(r"VERSION_CODE\s*=\s*(\d+)", activity).group(1))
        self.assertEqual(version, re.search(r'versionName="([^"]+)"', manifest_text).group(1))
        self.assertEqual(code, re.search(r'versionCode="(\d+)"', manifest_text).group(1))
        self.assertEqual((version, code), (sidecar["version"], str(sidecar["versionCode"])))
        apk = (root / "photo_harbor" / "web" / "android" / "Harbor.apk").read_bytes()
        self.assertEqual(sidecar["size"], len(apk))
        self.assertEqual(sidecar["sha256"], hashlib.sha256(apk).hexdigest())


class CliErrorTest(unittest.TestCase):
    def test_an_oserror_is_a_clear_failure_not_a_traceback(self):
        import contextlib
        import io
        from unittest.mock import patch
        from photo_harbor.__main__ import main
        root = temp_dir(self)
        target = root / "backup"
        with patch("photo_harbor.backup.verify", side_effect=OSError("locked file")):
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                code = main(["--library", str(root), "backup", "--to", str(target), "--check"])
        self.assertEqual(code, 1)
        text = errors.getvalue()
        self.assertIn("Error:", text)
        self.assertIn("Why:", text)
        self.assertNotIn("Traceback", text)


class PasswordHashTest(unittest.TestCase):
    def test_malformed_stored_hash_returns_false_not_500(self):
        from photo_harbor.accounts import password_matches
        self.assertFalse(password_matches("x", "pbkdf2_sha256$notanint$c2FsdA==$aGFzaA=="))
        self.assertFalse(password_matches("x", "pbkdf2_sha256$240000$!!!$AAA="))
        self.assertFalse(password_matches("x", "not-a-hash"))

    def test_lan_address_falls_back_when_socket_creation_fails(self):
        import socket
        from unittest.mock import patch
        from photo_harbor.setup_api import lan_address
        with patch.object(socket, "socket", side_effect=OSError("too many open files")):
            self.assertEqual(lan_address(), "127.0.0.1")

    def test_sync_done_rejects_a_future_started_at(self):
        import io
        import json
        from photo_harbor.errors import HarborError
        from photo_harbor.messages import Request
        from photo_harbor.records import Identity
        from photo_harbor.sync_api import SyncApi
        from tests.library_fixture import Library
        lib = Library(self)
        api = SyncApi(lib.store, lib.journal, None)
        body = json.dumps({"started_at": "2999-01-01T00:00:00+00:00"}).encode()
        req = Request("POST", "/api/sync/done", body=io.BytesIO(body), length=len(body),
                      identity=Identity("main", True))
        with self.assertRaises(HarborError) as ctx:
            api.done(req)
        self.assertEqual(ctx.exception.status, 400)

    def test_sync_done_rejects_a_naive_future_started_at(self):
        import io
        import json
        from photo_harbor.errors import HarborError
        from photo_harbor.messages import Request
        from photo_harbor.records import Identity
        from photo_harbor.sync_api import SyncApi
        from tests.library_fixture import Library
        lib = Library(self)
        api = SyncApi(lib.store, lib.journal, None)
        body = json.dumps({"started_at": "2999-01-01T00:00:00"}).encode()
        req = Request("POST", "/api/sync/done", body=io.BytesIO(body), length=len(body),
                      identity=Identity("main", True))
        with self.assertRaises(HarborError) as ctx:
            api.done(req)
        self.assertEqual(ctx.exception.status, 400)

    def test_sync_done_rejects_future_when_clocks_mix_naive_and_aware(self):
        import io
        import json
        from datetime import datetime
        from photo_harbor.errors import HarborError
        from photo_harbor.messages import Request
        from photo_harbor.records import Identity
        from photo_harbor.sync_api import SyncApi
        from tests.library_fixture import Library
        lib = Library(self)
        api = SyncApi(lib.store, lib.journal, None,
                      now=lambda: datetime(2026, 5, 1, 12, 0, 0))
        body = json.dumps({"started_at": "2999-01-01T00:00:00+00:00"}).encode()
        req = Request("POST", "/api/sync/done", body=io.BytesIO(body), length=len(body),
                      identity=Identity("main", True))
        with self.assertRaises(HarborError) as ctx:
            api.done(req)
        self.assertEqual(ctx.exception.status, 400)

    def test_start_ignores_a_future_cursor_left_by_an_old_clock(self):
        import json
        from datetime import datetime, timezone
        from photo_harbor.journal import SYNC_DONE
        from photo_harbor.messages import Request
        from photo_harbor.records import Identity
        from photo_harbor.sync_api import FIRST_SYNC_SINCE, SyncApi
        from tests.library_fixture import Library
        lib = Library(self)
        now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
        for cursor in ("2999-01-01T00:00:00+00:00", "2999-01-01T00:00:00"):
            lib.journal.record("2026-05-01T12:00:00+00:00", SYNC_DONE, None, cursor)
            api = SyncApi(lib.store, lib.journal, None, now=lambda: now)
            reply = api.start(Request("POST", "/api/sync/start",
                                      identity=Identity("main", True)))
            self.assertEqual(json.loads(reply.body)["since"], FIRST_SYNC_SINCE, cursor)

    def test_media_and_thumb_vary_by_cookie(self):
        import io
        from photo_harbor.albums import AlbumBook
        from photo_harbor.library_api import LibraryApi
        from photo_harbor.messages import Request
        from photo_harbor.records import Identity
        from photo_harbor.tags import TagBook
        from tests.library_fixture import Library
        lib = Library(self)
        rec = lib.put(b"img", name="a.jpg").record

        class _Thumbs:
            def preview(self, record, original):
                return original

        api = LibraryApi(lib.store, lib.catalog, lib.journal, _Thumbs(),
                          AlbumBook(lib.db), TagBook(lib.db), now=lambda: None)
        ident = Identity("main", True)
        for reply in (api.media(Request("GET", f"/media/{rec.sha256}",
                                        identity=ident), rec.sha256),
                      api.thumb(Request("GET", f"/thumb/{rec.sha256}",
                                        identity=ident), rec.sha256)):
            headers = dict(reply.headers)
            self.assertIn("must-revalidate", headers.get("Cache-Control", ""))
            self.assertNotIn("immutable", headers.get("Cache-Control", ""))
            self.assertEqual(headers.get("Vary"), "Cookie")

    def test_warmer_survives_a_catalog_failure(self):
        import queue
        import time
        from photo_harbor.thumbs import PreviewWarmer

        class BoomOnce:
            def __init__(self):
                self.calls = 0
                self.records = []

            def page(self, offset, limit):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("db boom")
                return []

        class FakeStore:
            def locate(self, sha):
                return None

        class FakeThumbs:
            def preview(self, *args):
                return None

        warmer = PreviewWarmer(FakeThumbs(), BoomOnce(), FakeStore(), page=10)
        warmer.start()
        self.addCleanup(warmer.stop)
        deadline = time.time() + 5
        while not warmer._thread.is_alive() and time.time() < deadline:
            time.sleep(0.01)
        time.sleep(0.5)
        self.assertTrue(warmer._thread.is_alive())

    def test_warmer_retries_backlog_after_a_transient_failure(self):
        import time
        from photo_harbor.records import PhotoRecord
        from photo_harbor.thumbs import PreviewWarmer

        record = PhotoRecord(sha256="a" * 64, rel_path="Main/2026/2026-10/a.jpg",
                             size=3, original_name="a.jpg", media_type="image/jpeg",
                             taken_at=None, received_at="2026-10-24T12:00:00")

        class FlakyCatalog:
            def __init__(self):
                self.calls = 0

            def page(self, offset, limit):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("transient db boom")
                if offset == 0:
                    return [record]
                return []

        class FakeStore:
            def __init__(self):
                self.lookups = 0

            def locate(self, sha):
                self.lookups += 1
                return ("original-path", record)

        class FakeThumbs:
            def __init__(self):
                self.previews = 0

            def preview(self, *args):
                self.previews += 1
                return "preview-path"

        catalog, store, thumbs = FlakyCatalog(), FakeStore(), FakeThumbs()
        warmer = PreviewWarmer(thumbs, catalog, store, page=10)
        warmer.start()
        self.addCleanup(warmer.stop)
        deadline = time.time() + 10
        while thumbs.previews == 0 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(thumbs.previews, 1)

    def test_too_long_password_names_the_maximum(self):
        from photo_harbor.accounts import check_new_password
        from photo_harbor.errors import HarborError
        with self.assertRaises(HarborError) as ctx:
            check_new_password("x" * 201)
        self.assertIn("at most 200", ctx.exception.fix)
        with self.assertRaises(HarborError) as ctx:
            check_new_password("x" * 5)
        self.assertIn("at least 6", ctx.exception.fix)

    def test_details_corrupt_exif_returns_file_facts(self):
        from unittest.mock import patch
        from photo_harbor.details import read_details
        from tests.test_details import record_for
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.jpg"
            path.write_bytes(b"not jpeg")

            class BadExif(dict):
                def get(self, k, d=None):
                    raise ValueError("bad tag decode")

                def get_ifd(self, _):
                    return {}

            class FakeImg:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                @property
                def size(self):
                    return (10, 10)

                def getexif(self):
                    return BadExif()

            with patch("photo_harbor.details.load_image") as loader:
                loader.return_value = type("M", (), {"open": staticmethod(lambda p: FakeImg())})
                facts = read_details(record_for(path, "x.jpg"), path)
            self.assertEqual(facts["name"], "x.jpg")
            self.assertIsNone(facts["width"])


class ReadmeApiTest(unittest.TestCase):
    def test_every_registered_route_is_in_the_http_api_table(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "photo_harbor" / "app.py").read_text(encoding="utf-8")
        api_docs = (root / "docs" / "API.md").read_text(encoding="utf-8")
        table = api_docs.split("## Endpoints", 1)[1].split("\n## ", 1)[0]
        documented = set()
        for cell in table.split("|")[1:]:
            for line in cell.splitlines():
                for match in re.finditer(r"`(GET|POST)\s+([^`\s?]+)", line):
                    path = re.sub(r"<[^>]*>", "", match.group(2)).rstrip("/")
                    documented.add((match.group(1), path))
        routes = set()
        for method, path in re.findall(r'add(?:_exact)?\("(\w+)",\s*"([^"]+)"', source):
            if path.startswith(("/api", "/media", "/thumb")):
                routes.add((method, path.rstrip("/")))
        undocumented = sorted(routes - documented)
        self.assertEqual([], [f"{m} {p}" for m, p in undocumented],
                         "every route the server registers belongs in the README table")

    def test_every_photo_filter_is_in_the_photos_row(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "photo_harbor" / "library_api.py").read_text(encoding="utf-8")
        api_docs = (root / "docs" / "API.md").read_text(encoding="utf-8")
        table = api_docs.split("## Endpoints", 1)[1].split("\n## ", 1)[0]
        row = next(line for line in table.splitlines() if "/api/photos?" in line)
        narrowing = source.split("def _narrowing", 1)[1].split("def _", 1)[0]
        for name in sorted(set(re.findall(r'request\.arg\("([^"]+)"', narrowing))):
            self.assertIn(f"{name}=", row, f"?{name}= is missing from the README photos row")


class StateMachineTest(unittest.TestCase):
    """The client state machines named in .aikit/state_machines.md stay explicit."""

    def script(self):
        root = Path(__file__).resolve().parents[1]
        return (root / "photo_harbor" / "web" / "app.js").read_text(encoding="utf-8")

    def page(self):
        root = Path(__file__).resolve().parents[1]
        return (root / "photo_harbor" / "web" / "index.html").read_text(encoding="utf-8")

    def test_paging_has_a_failed_state_that_stops_the_loop(self):
        script = self.script()
        body = script.split("async function loadMore()", 1)[1].split("function renderPagingError", 1)[0]
        # The guard, the state write, and the early return in finally are the whole fix.
        self.assertIn('state.paging === "failed"', body.split("state.loading = true", 1)[0])
        self.assertIn('state.paging = "failed"', body)
        self.assertIn('if (state.paging === "failed") return;', body)
        self.assertIn('id="paging-error"', self.page())
        self.assertIn(".paging-error", (Path(__file__).resolve().parents[1]
                                        / "photo_harbor" / "web" / "app.css").read_text(encoding="utf-8"))

    def test_replacing_the_photo_list_closes_the_viewer(self):
        # state.viewing indexes state.photos; every viewer action no-ops when the index is stale.
        script = self.script()
        reset = script.split("function resetPhotos()", 1)[1].split("// ----------", 1)[0]
        self.assertIn("if (state.viewing >= 0) closeViewer();", reset)
        self.assertLess(reset.index("closeViewer();"), reset.index("state.photos = []"))

    def test_sign_out_closes_overlays_and_clears_identity(self):
        script = self.script()
        show = script.split("async function showLogin", 1)[1].split("let people = []", 1)[0]
        for needed in ("closeViewer()", "closeCompare()", '$("uploads").hidden = true',
                       '$("drop").hidden = true', "state.profile = null",
                       "state.me = null", "state.owner = false", "login.profile = null"):
            self.assertIn(needed, show)

    def test_a_failed_first_status_fetch_still_shows_a_screen(self):
        script = self.script()
        start = script.split("async function start()", 1)[1].split("$(\"login\").hidden = true", 1)[0]
        self.assertIn("showLogin(", start)

    def test_bulk_actions_hold_a_busy_state(self):
        script = self.script()
        self.assertIn("async function withBulkBusy", script)
        self.assertIn("state.bulkBusy", script)
        for name in ("bulkFavorite", "bulkArchive", "bulkAlbum", "bulkTag", "trashPhotos"):
            body = script.split(f"async function {name}(", 1)[1].split("\nasync function", 1)[0]
            self.assertIn("await withBulkBusy(", body.split("try {", 1)[0], name)

    def test_every_scope_rebuild_uses_one_builder(self):
        script = self.script()
        self.assertIn("function blankScope(", script)
        # Exactly one field list may exist: the builder's own. Three hand-written literals had
        # already drifted, losing `format` and `missing` on two of them.
        self.assertEqual(script.count("favorite: false, album: null, tag: null"), 1)
        # A full rebuild must never be a literal; only a spread (a sort change) may be.
        self.assertEqual(script.count("state.scope = { kind: null"), 0)
        # Every rebuild goes through the builder and keeps the chosen order.
        self.assertEqual(script.count("blankScope("), 5,
                         "definition + init + setScope + person + album")


class DamagedConfigTest(unittest.TestCase):
    def test_both_copies_damaged_is_a_clear_error(self):
        library = temp_dir(self)
        rotate_key(library)
        rotate_key(library)
        state = library / ".harbor"
        (state / "config.json").write_text("{", encoding="utf-8")
        (state / "config.json.bak").write_text("{", encoding="utf-8")
        with self.assertRaises(HarborError):
            load_or_create(library)
