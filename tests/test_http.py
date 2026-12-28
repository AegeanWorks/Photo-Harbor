"""The server over a real socket on 127.0.0.1, as the Shortcut and the gallery use it."""

import http.client
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from photo_harbor.app import HarborApp
from photo_harbor.autostart import Autostart
from photo_harbor.backup import DailyBackup
from photo_harbor.config import load_or_create
from photo_harbor.http_server import HarborServer
from tests.library_fixture import FIXED_NOW, sha


class _NoPreviews:
    enabled = False

    def preview(self, record, original):
        return None


class _FakeRunKey:
    def __init__(self):
        self.value = None

    def read(self):
        return self.value

    def write(self, command):
        self.value = command

    def delete(self):
        self.value = None


class ServerTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="harbor_http_"))
        self.addCleanup(shutil.rmtree, root, True)
        self.settings = load_or_create(root)
        self.registry = _FakeRunKey()
        self.android_dir = root / "android"
        self.android_dir.mkdir()
        self.app = HarborApp(self.settings, port=0, thumbs=_NoPreviews(), now=lambda: FIXED_NOW,
                             autostart=Autostart(self.registry, 'pythonw Harbor.pyw', supported=True),
                             password_iterations=1000, android_dir=self.android_dir)
        self.addCleanup(self.app.close)
        self.server = HarborServer(("127.0.0.1", 0), self.app.router, self.app.guard,
                                   verbose=False)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, headers=None, key=True):
        # A fresh socket keeps each assertion independent: reusing one keep-alive
        # connection through hundreds of tests made Windows occasionally report a
        # stale ConnectionAbortedError. The dedicated keep-alive test below still
        # exercises connection reuse explicitly.
        sent = dict(headers or {})
        if key:
            sent["X-Harbor-Key"] = self.settings.key
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        sent.setdefault("Connection", "close")
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            return response, response.read()
        finally:
            connection.close()

    def upload(self, data, name="IMG_0001.HEIC", digest=None):
        headers = {"X-Name": name, "X-Sha256": digest or sha(data), "X-Taken": "2026-05-01T08:00:00Z"}
        return self.call("POST", "/api/upload", body=data, headers=headers)

    def test_keep_alive_serves_two_requests_on_one_connection(self):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        headers = {"X-Harbor-Key": self.settings.key, "Connection": "keep-alive"}
        for _ in range(2):
            connection.request("GET", "/api/status", headers=headers)
            response = connection.getresponse()
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertIn(b'"count"', body)

    def test_a_file_that_shrinks_mid_send_closes_the_connection(self):
        # Headers promise the size taken at stat(); if the file shrinks afterwards the frame
        # has no terminator, so the connection must close instead of being reused.
        data = b"w" * 8192
        self.upload(data, name="big.jpg")
        digest = sha(data)
        path = self.app.store.locate(digest, None)[0]
        real_open = open

        def shrink_before_read(file, mode="r", *args, **kwargs):
            if "r" in mode and "b" in mode and isinstance(file, (str, os.PathLike)) and Path(file) == path:
                with real_open(path, "r+b") as handle:
                    handle.truncate(1024)
            return real_open(file, mode, *args, **kwargs)

        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        with patch("builtins.open", side_effect=shrink_before_read):
            connection.request("GET", f"/media/{digest}",
                               headers={"X-Harbor-Key": self.settings.key,
                                        "Connection": "keep-alive"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Length"), str(len(data)))
            with self.assertRaises(http.client.IncompleteRead):
                response.read()
            self.assertIsNone(response.getheader("Connection"))

    def test_head_on_a_one_time_download_does_not_consume_the_token(self):
        # A download link works once. Probing it with HEAD must not spend that single use.
        self.upload(b"one", name="one.jpg")
        _, body = self.call("POST", "/api/download", {"sha256": sha(b"one")})
        url = json.loads(body)["url"]
        response, body = self.call("HEAD", url)
        self.assertEqual(response.status, 200)
        self.assertEqual(body, b"")
        response, body = self.call("GET", url)
        self.assertEqual(response.status, 200)
        self.assertTrue(body.startswith(b"PK"))

    def test_head_on_an_original_sends_no_body_bytes(self):
        # _send_file wrote the file unconditionally, so a HEAD streamed the whole original
        # after announcing Content-Length with no body - and left those bytes on a
        # keep-alive connection to corrupt the next response.
        data = b"z" * 4096
        self.upload(data, name="big.jpg")
        digest = sha(data)
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        connection.request("HEAD", f"/media/{digest}",
                           headers={"X-Harbor-Key": self.settings.key,
                                    "Connection": "keep-alive"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Length"), str(len(data)))
        self.assertEqual(response.read(), b"")
        connection.request("GET", "/api/status",
                           headers={"X-Harbor-Key": self.settings.key})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn(b'"count"', response.read())

    def test_head_reports_the_same_headers_as_get_without_a_body(self):
        # _send() already branches on HEAD, so the intent is supported HEAD requests.
        response, body = self.call("GET", "/api/status")
        get_length = response.getheader("Content-Length")
        response, body = self.call("HEAD", "/api/status")
        self.assertEqual(response.status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(response.getheader("Content-Length"), get_length)

    def test_head_on_an_original_sends_headers_without_reading_the_file(self):
        data = b"x" * 4096
        self.upload(data, name="big.jpg")
        digest = sha(data)
        _, body = self.call("GET", f"/media/{digest}", headers={"Range": "bytes=100-199"})
        self.assertEqual(body, data[100:200])
        response, body = self.call("HEAD", f"/media/{digest}")
        self.assertEqual(response.status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(response.getheader("Content-Length"), str(len(data)))

    def test_unsatisfiable_range_returns_416_not_the_whole_file(self):
        data = b"x" * 4096
        self.upload(data, name="big.jpg")
        digest = sha(data)
        for header in ("bytes=99999-", "bytes=5-3"):
            response, body = self.call("GET", f"/media/{digest}",
                                       headers={"Range": header})
            self.assertEqual(response.status, 416)
            self.assertEqual(response.getheader("Content-Range"), f"bytes */{len(data)}")
            self.assertEqual(body, b"")

    def test_a_full_sync_round(self):
        response, body = self.call("POST", "/api/sync/start", body={})
        start = json.loads(body)
        self.assertEqual(start["since"], "2000-01-01T00:00:00")
        response, body = self.upload(b"heic bytes")
        self.assertEqual((response.status, json.loads(body)["status"]), (200, "stored"))
        response, body = self.upload(b"heic bytes")
        self.assertEqual(json.loads(body)["status"], "duplicate")
        self.call("POST", "/api/sync/done", body={"started_at": start["started_at"]})
        _, body = self.call("POST", "/api/sync/start", body={})
        self.assertEqual(json.loads(body)["since"], "2026-10-24T11:50:00+00:00")

    def test_has_answers_yes_only_for_verified_photos(self):
        self.upload(b"kept")
        _, body = self.call("GET", f"/api/has?sha256={sha(b'kept')}")
        self.assertEqual(json.loads(body)["answer"], "yes")
        _, body = self.call("GET", f"/api/has?sha256={sha(b'not sent')}&name=IMG_6.HEIC")
        self.assertEqual(json.loads(body)["answer"], "no")
        self.call("GET", f"/api/has?sha256={sha(b'also not sent')}&name=IMG_7.HEIC&report=1")
        _, body = self.call("GET", "/api/status")
        self.assertEqual([m["name"] for m in json.loads(body)["missing"]], ["IMG_7.HEIC"])

    def test_a_mismatched_hash_is_rejected_and_counted(self):
        response, body = self.upload(b"actual", digest=sha(b"claimed"))
        self.assertEqual(response.status, 422)
        self.assertIn("why", json.loads(body))
        _, body = self.call("GET", "/api/status")
        self.assertEqual(json.loads(body)["last_day"]["rejected"], 1)

    def test_a_huge_page_offset_is_a_clear_400(self):
        response, body = self.call("GET", f"/api/photos?offset={2 ** 63}")
        self.assertEqual(response.status, 400)
        self.assertIn("error", json.loads(body))

    def test_a_huge_album_id_is_a_clear_400(self):
        response, body = self.call("GET", f"/api/photos?album={10 ** 30}")
        self.assertEqual(response.status, 400)
        self.assertIn("error", json.loads(body))

    def test_a_chunked_json_login_is_accepted(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/api/login")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.putheader("Content-Type", "application/json")
        conn.endheaders()
        payload = json.dumps({"key": self.settings.key}).encode()
        for part in (payload[:7], payload[7:]):
            conn.send(f"{len(part):X}\r\n".encode() + part + b"\r\n")
        conn.send(b"0\r\n\r\n")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("harbor_session", response.getheader("Set-Cookie", ""))

    def test_json_answers_are_never_browser_cached(self):
        for path in ("/api/status", "/api/people"):
            response, _ = self.call("GET", path)
            self.assertEqual(response.getheader("Cache-Control"), "no-store", path)

    def test_the_gallery_is_installable_as_a_pwa(self):
        response, body = self.call("GET", "/sw.js", key=False)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/javascript; charset=utf-8")
        self.assertEqual(response.getheader("Service-Worker-Allowed"), "/")
        self.assertIn(b"harbor-shell-v1", body)
        for name in ("icon-192.png", "icon-512.png"):
            response, body = self.call("GET", f"/static/{name}", key=False)
            self.assertEqual((response.status, response.getheader("Content-Type")),
                             (200, "image/png"))
        response, body = self.call("GET", "/static/manifest.webmanifest", key=False)
        self.assertIn(b"icon-192.png", body)

    def test_android_page_and_apk_are_public(self):
        (self.android_dir / "index.html").write_text("<html>Harbor for Android</html>",
                                                      encoding="utf-8")
        (self.android_dir / "meta.js").write_text("document.title = 'Harbor';",
                                                   encoding="utf-8")
        (self.android_dir / "style.css").write_text("body { color: #123; }",
                                                     encoding="utf-8")
        (self.android_dir / "Harbor.apk").write_bytes(b"fake apk")
        (self.android_dir / "Harbor.apk.json").write_text(
            json.dumps({"version": "1.0", "versionCode": 1, "size": 8,
                        "sha256": "a" * 64, "built_at": "2026-10-30T00:00:00+00:00"}),
            encoding="utf-8")
        response, body = self.call("GET", "/android/", key=False)
        self.assertEqual((response.status, b"Harbor for Android" in body), (200, True))
        response, body = self.call("GET", "/android/meta.js", key=False)
        self.assertEqual((response.status, response.getheader("Content-Type")),
                         (200, "text/javascript; charset=utf-8"))
        self.assertEqual(body, b"document.title = 'Harbor';")
        response, body = self.call("GET", "/android/style.css", key=False)
        self.assertEqual((response.status, response.getheader("Content-Type")),
                         (200, "text/css; charset=utf-8"))
        self.assertEqual(body, b"body { color: #123; }")
        response, body = self.call("GET", "/android/Harbor.apk", key=False)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"),
                         "application/vnd.android.package-archive")
        self.assertEqual(body, b"fake apk")
        response, body = self.call("GET", "/android/Harbor.apk.json", key=False)
        self.assertEqual((response.status, json.loads(body)["version"]), (200, "1.0"))
        response, body = self.call("GET", "/api/android", key=False)
        info = json.loads(body)
        self.assertEqual((response.status, info["available"], info["version"],
                          info["versionCode"], info["size"], info["sha256"]),
                         (200, True, "1.0", 1, 8, "a" * 64))
        self.assertEqual(info["apk"], "/android/Harbor.apk")
        (self.android_dir / "Harbor.apk.json").write_text("{broken", encoding="utf-8")
        response, body = self.call("GET", "/api/android", key=False)
        self.assertFalse(json.loads(body)["available"])
        self.app.android_dir = self.android_dir / "removed"
        response, _ = self.call("GET", "/android/Harbor.apk", key=False)
        self.assertEqual(response.status, 404)
        response, body = self.call("GET", "/api/android", key=False)
        self.assertFalse(json.loads(body)["available"])

    def test_calls_without_the_key_are_refused_but_the_page_loads(self):
        response, _ = self.call("GET", "/api/status", key=False)
        self.assertEqual(response.status, 401)
        response, body = self.call("GET", "/", key=False)
        self.assertEqual(response.status, 200)
        self.assertIn(b"<html", body)
        self.assertIn(b'data-scope="memories"', body)

    def test_login_sets_a_cookie_that_opens_the_api(self):
        response, _ = self.call("POST", "/api/login", body={"key": self.settings.key}, key=False)
        cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        response, _ = self.call("GET", "/api/status", headers={"Cookie": cookie}, key=False)
        self.assertEqual(response.status, 200)

    def test_photo_details_are_visible_only_with_the_photo(self):
        self.upload(b"one", name="one.jpg")
        response, body = self.call("GET", f"/api/details/{sha(b'one')}")
        details = json.loads(body)
        self.assertEqual((response.status, details["name"], details["type"]),
                         (200, "one.jpg", "image/jpeg"))
        self.assertIsNone(details["width"])
        response, _ = self.call("GET", f"/api/details/{sha(b'missing')}")
        self.assertEqual(response.status, 404)
        ayse = self.add_person()
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        response, _ = self.call("POST", "/api/login", body={"key": ayse["key"]}, key=False)
        as_her = {"Cookie": response.getheader("Set-Cookie").split(";", 1)[0]}
        response, _ = self.call("GET", f"/api/details/{sha(b'one')}", key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, body = self.call("GET", f"/api/details/{sha(b'hers')}", key=False,
                                   headers=as_her)
        self.assertEqual((response.status, json.loads(body)["name"]), (200, "hers.jpg"))

    def test_an_album_can_choose_its_cover(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        _, body = self.call("POST", "/api/albums", body={"name": "Cover"})
        album = json.loads(body)["id"]
        self.call("POST", "/api/album-photos",
                  body={"album": album, "sha256s": [sha(b"one"), sha(b"two")], "member": True})
        response, _ = self.call("POST", f"/api/albums/{album}", body={"cover": sha(b"one")})
        self.assertEqual(response.status, 200)
        _, body = self.call("GET", "/api/albums")
        self.assertEqual(json.loads(body)["albums"][0]["cover"], f"/thumb/{sha(b'one')}")
        self.call("POST", "/api/album-photos",
                  body={"album": album, "sha256": sha(b"one"), "member": False})
        _, body = self.call("GET", "/api/albums")
        self.assertEqual(json.loads(body)["albums"][0]["cover"], f"/thumb/{sha(b'two')}")
        response, _ = self.call("POST", f"/api/albums/{album}", body={"cover": "f" * 64})
        self.assertEqual(response.status, 400)
        ayse = self.add_person()
        response, _ = self.call("POST", f"/api/albums/{album}", body={"cover": sha(b"two")},
                                key=False, headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual(response.status, 404)

    def test_a_selection_and_an_album_download_as_one_zip(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        response, body = self.call("POST", "/api/download",
                                   body={"sha256s": [sha(b"one"), sha(b"two")]})
        download = json.loads(body)
        self.assertEqual(response.status, 200, body)
        self.assertIn("count", download, body)
        self.assertEqual(download["count"], 2)
        response, body = self.call("GET", download["url"])
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(sorted(archive.namelist()), ["one.jpg", "two.jpg"])
        for _ in range(10):
            if not list((self.settings.state_dir / "downloads").glob("*.zip")):
                break
            time.sleep(0.01)
        self.assertEqual(list((self.settings.state_dir / "downloads").glob("*.zip")), [])
        response, _ = self.call("GET", download["url"])
        self.assertEqual(response.status, 404)
        _, body = self.call("POST", "/api/albums", body={"name": "Trip"})
        album = json.loads(body)["id"]
        self.call("POST", "/api/album-photos",
                  body={"album": album, "sha256": sha(b"one"), "member": True})
        response, body = self.call("POST", "/api/download", body={"album": album})
        download = json.loads(body)
        self.assertEqual((response.status, download["count"]), (200, 1))
        response, body = self.call("GET", download["url"], key=False)
        self.assertEqual(response.status, 401)
        response, body = self.call("GET", download["url"])
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(archive.namelist(), ["one.jpg"])

    def test_trash_moves_restores_and_deletes(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        response, body = self.call("POST", "/api/trash",
                                   body={"sha256s": [sha(b"one")]})
        moved = json.loads(body)
        self.assertEqual((response.status, moved["moved"]), (200, 1))
        _, body = self.call("GET", "/api/photos")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["two.jpg"])
        _, body = self.call("GET", "/api/trash")
        items = json.loads(body)["items"]
        self.assertEqual([item["name"] for item in items], ["one.jpg"])
        response, body = self.call("POST", f"/api/trash/{moved['ids'][0]}",
                                   body={"restore": True})
        self.assertEqual((response.status, json.loads(body)["restored"]), (200, True))
        _, body = self.call("GET", "/api/photos")
        self.assertEqual(len(json.loads(body)["photos"]), 2)
        _, body = self.call("POST", "/api/trash", body={"sha256s": [sha(b"one")]})
        moved = json.loads(body)
        response, _ = self.call("POST", f"/api/trash/{moved['ids'][0]}",
                                body={"delete": True})
        self.assertEqual(response.status, 200)
        _, body = self.call("GET", "/api/trash")
        self.assertEqual(json.loads(body)["items"], [])
        _, body = self.call("POST", "/api/trash", body={"sha256s": [sha(b"two")]})
        response, body = self.call("POST", "/api/trash/empty", body={})
        self.assertEqual((response.status, json.loads(body)["deleted"]), (200, 1))
        _, body = self.call("GET", "/api/photos")
        self.assertEqual(json.loads(body)["photos"], [])

    def test_trash_never_crosses_people(self):
        self.upload(b"one", name="one.jpg")
        ayse = self.add_person()
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        _, body = self.call("POST", "/api/trash", body={"sha256s": [sha(b"one")]})
        moved = json.loads(body)
        response, _ = self.call("POST", "/api/login", body={"key": ayse["key"]}, key=False)
        as_her = {"Cookie": response.getheader("Set-Cookie").split(";", 1)[0]}
        _, body = self.call("GET", "/api/trash", key=False, headers=as_her)
        self.assertEqual(json.loads(body)["items"], [])
        response, _ = self.call("POST", f"/api/trash/{moved['ids'][0]}",
                                body={"restore": True}, key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, _ = self.call("POST", "/api/trash", body={"sha256s": [sha(b"one")]},
                                key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, _ = self.call("POST", "/api/trash", body={"sha256s": [sha(b"hers")]})
        self.assertEqual(response.status, 400)

    def test_hashes_match_the_filters_for_select_matching(self):
        for name, taken in (("a.jpg", "2026-05-01T10:00:00"),
                            ("b.jpg", "2026-05-02T10:00:00"),
                            ("c.jpg", "2026-06-01T10:00:00")):
            self.call("POST", "/api/upload", body=name.encode(),
                      headers={"X-Name": name, "X-Sha256": sha(name.encode()), "X-Taken": taken})
        _, body = self.call("GET", "/api/photos/hashes?order=oldest")
        self.assertEqual(json.loads(body)["hashes"],
                         [sha(b"a.jpg"), sha(b"b.jpg"), sha(b"c.jpg")])
        self.assertFalse(json.loads(body)["truncated"])
        _, body = self.call("GET", "/api/photos/hashes?from=2026-05-01&to=2026-05-31")
        self.assertEqual(json.loads(body)["hashes"], [sha(b"b.jpg"), sha(b"a.jpg")])
        response, _ = self.call("GET", "/api/photos/hashes?order=sideways")
        self.assertEqual(response.status, 400)

    def test_sort_order_changes_the_page(self):
        for name, body, taken in (("a.jpg", b"a", "2026-05-01T10:00:00"),
                                  ("b.jpg", b"bbb", "2026-05-02T10:00:00"),
                                  ("c.jpg", b"ccccc", "2026-05-03T10:00:00")):
            self.call("POST", "/api/upload", body=body,
                      headers={"X-Name": name, "X-Sha256": sha(body), "X-Taken": taken})
        _, body = self.call("GET", "/api/photos?order=oldest")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]],
                         ["a.jpg", "b.jpg", "c.jpg"])
        _, body = self.call("GET", "/api/photos?order=largest")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]],
                         ["c.jpg", "b.jpg", "a.jpg"])
        with self.app.db.lock:
            for name, stamp in (("a.jpg", "2026-05-03T10:00:00"),
                                ("b.jpg", "2026-05-01T10:00:00"),
                                ("c.jpg", "2026-05-02T10:00:00")):
                self.app.db.conn.execute(
                    "UPDATE photos SET received_at = ? WHERE original_name = ?", (stamp, name))
                self.app.db.conn.execute(
                    "UPDATE copies SET added_at = ? WHERE original_name = ?", (stamp, name))
        _, body = self.call("GET", "/api/photos?order=recent")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]],
                         ["a.jpg", "c.jpg", "b.jpg"])
        response, _ = self.call("GET", "/api/photos?order=sideways")
        self.assertEqual(response.status, 400)

    def test_a_date_range_narrows_the_gallery(self):
        for name, taken in (("may.jpg", "2026-05-01T10:00:00"),
                            ("june.jpg", "2026-06-01T10:00:00")):
            self.call("POST", "/api/upload", body=name.encode(),
                      headers={"X-Name": name, "X-Sha256": sha(name.encode()), "X-Taken": taken})
        _, body = self.call("GET", "/api/photos?from=2026-05-01&to=2026-05-31")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["may.jpg"])
        _, body = self.call("GET", "/api/photos?from=2026-06-01")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["june.jpg"])
        response, _ = self.call("GET", "/api/photos?from=05-01-2026")
        self.assertEqual(response.status, 400)
        response, _ = self.call("GET", "/api/photos?from=2026-13-01")
        self.assertEqual(response.status, 400)
        response, _ = self.call("GET", "/api/photos?to=2026-05-32")
        self.assertEqual(response.status, 400)
        response, _ = self.call("GET", "/api/photos?from=2026-02-30")
        self.assertEqual(response.status, 400)
        response, _ = self.call("GET", "/api/photos?to=2026-04-31")
        self.assertEqual(response.status, 400)
        response, _ = self.call("GET", "/api/photos?from=2025-02-29")
        self.assertEqual(response.status, 400)
        response, _ = self.call("GET", "/api/photos?from=2026-06-01&to=2026-05-01")
        self.assertEqual(response.status, 400)

    def test_a_month_day_matches_each_year(self):
        for name, taken in (("old.jpg", "2024-05-10T10:00:00"),
                            ("new.jpg", "2025-05-10T10:00:00"),
                            ("other.jpg", "2025-05-11T10:00:00")):
            self.call("POST", "/api/upload", body=name.encode(),
                      headers={"X-Name": name, "X-Sha256": sha(name.encode()), "X-Taken": taken})
        _, body = self.call("GET", "/api/photos?day=05-10")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]],
                         ["new.jpg", "old.jpg"])
        for bad in ("05-32", "02-30", "5-1", "13-01"):
            response, _ = self.call("GET", f"/api/photos?day={bad}")
            self.assertEqual(response.status, 400, bad)

    def test_archive_hides_restores_and_stays_out_of_the_timeline(self):
        for name in ("one.jpg", "two.jpg"):
            self.upload(name.encode(), name=name)
        one, two = sha(b"one.jpg"), sha(b"two.jpg")
        response, body = self.call("POST", "/api/archive",
                                   body={"sha256s": [one], "archived": True})
        self.assertEqual((response.status, json.loads(body)["changed"]), (200, 1))
        _, body = self.call("GET", "/api/photos")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["two.jpg"])
        _, body = self.call("GET", "/api/photos?archived=1")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])
        _, body = self.call("GET", "/api/outline")
        outline = json.loads(body)
        self.assertEqual((outline["total"], outline["archived"]), (1, 1))
        self.assertEqual(outline["months"], [{"month": "2026-05", "count": 1}])
        response, _ = self.call("POST", "/api/archive",
                                body={"sha256s": [two, "f" * 64], "archived": True})
        self.assertEqual(response.status, 404)
        _, body = self.call("GET", "/api/photos?archived=1")
        self.assertEqual(len(json.loads(body)["photos"]), 1)
        response, _ = self.call("POST", "/api/archive",
                                body={"sha256s": [one], "archived": "yes"})
        self.assertEqual(response.status, 400)
        response, body = self.call("POST", "/api/archive",
                                   body={"sha256": one, "archived": False})
        self.assertEqual((response.status, json.loads(body)["changed"]), (200, 1))
        _, body = self.call("GET", "/api/photos")
        self.assertEqual({p["name"] for p in json.loads(body)["photos"]},
                         {"one.jpg", "two.jpg"})

    def test_tags_are_personal_and_filter_the_gallery(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        one, two = sha(b"one"), sha(b"two")
        response, body = self.call("POST", "/api/tags", body={"name": "Keepers"})
        tag = json.loads(body)["id"]
        self.assertEqual(response.status, 201)
        response, body = self.call("POST", "/api/photo-tags",
                                   body={"tag": tag, "sha256s": [one], "member": True})
        self.assertEqual((response.status, json.loads(body)["changed"]), (200, 1))
        _, body = self.call("GET", f"/api/photos?tag={tag}")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])
        _, body = self.call("GET", f"/api/tags?sha256={one}")
        listing = json.loads(body)
        self.assertEqual((listing["tags"][0]["count"], listing["tags"][0]["member"]), (1, True))
        _, body = self.call("POST", "/api/tags", body={"name": "keepers"})
        self.assertEqual(json.loads(body)["id"], tag)
        response, _ = self.call("POST", "/api/photo-tags",
                                body={"tag": 999, "sha256": one, "member": True})
        self.assertEqual(response.status, 404)
        response, _ = self.call("GET", "/api/photos?tag=not-a-number")
        self.assertEqual(response.status, 400)

        ayse = self.add_person()
        as_her = {"X-Harbor-Key": ayse["key"]}
        response, _ = self.call("POST", "/api/photo-tags",
                                body={"tag": tag, "sha256": sha(b"hers"), "member": True},
                                key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, _ = self.call("GET", f"/api/photos?tag={tag}", key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, body = self.call("POST", "/api/tags", body={"name": "Hers"},
                                   key=False, headers=as_her)
        her_tag = json.loads(body)["id"]
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={**as_her, "X-Name": "hers.jpg", "X-Sha256": sha(b"hers")})
        response, body = self.call("POST", "/api/photo-tags",
                                   body={"tag": her_tag, "sha256": sha(b"hers"), "member": True},
                                   key=False, headers=as_her)
        self.assertEqual((response.status, json.loads(body)["changed"]), (200, 1))
        _, body = self.call("GET", f"/api/photos?tag={her_tag}", key=False, headers=as_her)
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["hers.jpg"])

    def test_places_group_and_filter_a_gps_point(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET latitude = ?, longitude = ? WHERE sha256 = ?",
                (37.04, 23.72, one))
        _, body = self.call("GET", "/api/outline")
        self.assertEqual(json.loads(body)["places"],
                         [{"lat": 37.0, "lon": 23.7, "count": 1, "key": "37.0,23.7"}])
        _, body = self.call("GET", "/api/photos?place=37.04,23.72")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])
        for bad in ("abc", "91,0", "0,181", "37.0"):
            response, _ = self.call("GET", f"/api/photos?place={bad}")
            self.assertEqual(response.status, 400, bad)

    def test_camera_metadata_groups_and_filters(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET camera = ?, lens = ? WHERE sha256 = ?",
                ("Acme Cam 1", "35 mm", one))
        _, body = self.call("GET", "/api/outline")
        self.assertEqual(json.loads(body)["cameras"], [{"name": "Acme Cam 1", "count": 1}])
        _, body = self.call("GET", "/api/photos?camera=Acme%20Cam%201")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])

    def test_similar_review_groups_hashes_without_deleting(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        one, two = sha(b"one"), sha(b"two")
        with self.app.db.lock:
            self.app.db.conn.executemany(
                "INSERT INTO photo_hashes (sha256, dhash) VALUES (?, ?)",
                [(one, "aaaaaaaaaaaaaaaa"), (two, "aaaaaaaaaaaa0000")])
        response, body = self.call("POST", "/api/similar/build", body={})
        self.assertEqual(response.status, 200)
        for _ in range(100):
            _, body = self.call("GET", "/api/similar")
            listing = json.loads(body)
            if not listing["building"]:
                break
            time.sleep(0.05)
        self.assertEqual(listing["status"]["indexed"], 2)
        self.assertEqual(listing["threshold"], 8)
        self.assertEqual(listing["groups"][0]["count"], 2)
        self.assertEqual({photo["name"] for photo in listing["groups"][0]["photos"]},
                         {"one.jpg", "two.jpg"})
        self.assertTrue(all(photo["media"].startswith("/media/")
                            for photo in listing["groups"][0]["photos"]))
        response, _ = self.call("POST", "/api/similar/scan", body={"limit": 0})
        self.assertEqual(response.status, 400)

    def test_sidecar_export_is_a_read_only_zip(self):
        self.upload(b"one", name="one.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET camera = ?, lens = ?, latitude = ?, longitude = ?"
                " WHERE sha256 = ?", ("Acme Cam 1", "35 mm", 37.04, 23.72, one))
        tag = self.app.tags.create("main", "Beach")
        self.app.tags.add("main", tag.id, one, True)
        response, body = self.call("POST", "/api/sidecar",
                                   body={"sha256s": [one], "format": "json"})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            data = json.loads(archive.read("one.json"))
        self.assertEqual((data["camera"], data["latitude"], data["tags"]),
                         ("Acme Cam 1", 37.04, ["Beach"]))
        response, body = self.call("POST", "/api/sidecar",
                                   body={"sha256s": [one], "format": "xmp"})
        self.assertEqual(response.status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertIn(b"<tiff:Model>Acme Cam 1</tiff:Model>",
                          archive.read("one.xmp"))
        response, _ = self.call("POST", "/api/sidecar",
                                body={"sha256s": [one], "format": "pdf"})
        self.assertEqual(response.status, 400)
        response, _ = self.call("POST", "/api/sidecar",
                                body={"sha256s": ["f" * 64]})
        self.assertEqual(response.status, 404)

    def test_lens_metadata_groups_and_filters(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET lens = ? WHERE sha256 = ?", ("35 mm", one))
        _, body = self.call("GET", "/api/outline")
        self.assertEqual(json.loads(body)["lenses"], [{"name": "35 mm", "count": 1}])
        _, body = self.call("GET", "/api/photos?lens=35%20mm")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])

    def test_folder_tree_follows_people_visibility(self):
        ayse = self.add_person()
        self.upload(b"mine", name="mine.jpg")
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        _, body = self.call("GET", "/api/folders")
        folders = json.loads(body)["folders"]
        self.assertEqual({folder["name"] for folder in folders}, {"Main", "Ayşe"})
        self.assertTrue(all(month["path"] for folder in folders for month in folder["months"]))
        _, body = self.call("GET", "/api/folders", key=False,
                            headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual([folder["name"] for folder in json.loads(body)["folders"]], ["Ayşe"])

    def test_timeline_outline_has_months_and_counts(self):
        for name, taken in (("dec.jpg", "2025-12-01T10:00:00"),
                            ("jan1.jpg", "2026-01-02T10:00:00"),
                            ("jan2.jpg", "2026-01-03T10:00:00")):
            self.call("POST", "/api/upload", body=name.encode(),
                      headers={"X-Name": name, "X-Sha256": sha(name.encode()), "X-Taken": taken})
        _, body = self.call("GET", "/api/outline")
        self.assertEqual(json.loads(body)["months"],
                         [{"month": "2026-01", "count": 2},
                          {"month": "2025-12", "count": 1}])

    def test_explore_outline_has_every_statistic_section(self):
        self.upload(b"one", name="one.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET camera = ?, lens = ?, latitude = ?, longitude = ?"
                " WHERE sha256 = ?", ("Acme Cam 1", "35 mm", 37.04, 23.72, one))
        _, body = self.call("GET", "/api/outline")
        outline = json.loads(body)
        for key in ("total", "months", "favorites", "videos", "archived",
                    "places", "cameras", "lenses"):
            self.assertIn(key, outline)
        self.assertEqual(outline["cameras"], [{"name": "Acme Cam 1", "count": 1}])
        self.assertEqual(outline["lenses"], [{"name": "35 mm", "count": 1}])
        self.assertEqual(len(outline["places"]), 1)

    def test_albums_overview_has_cover_and_count(self):
        self.upload(b"one", name="one.jpg")
        _, body = self.call("POST", "/api/albums", body={"name": "Keepers"})
        album = json.loads(body)["id"]
        self.call("POST", "/api/album-photos",
                  body={"album": album, "sha256": sha(b"one"), "member": True})
        _, body = self.call("GET", "/api/albums")
        item = json.loads(body)["albums"][0]
        self.assertEqual((item["name"], item["count"]), ("Keepers", 1))
        self.assertTrue(item["cover"].startswith("/thumb/"))

    def test_tags_overview_has_name_and_count(self):
        self.upload(b"one", name="one.jpg")
        _, body = self.call("POST", "/api/tags", body={"name": "Keepers"})
        tag = json.loads(body)["id"]
        self.call("POST", "/api/photo-tags",
                  body={"tag": tag, "sha256": sha(b"one"), "member": True})
        _, body = self.call("GET", "/api/tags")
        self.assertEqual(json.loads(body)["tags"][0]["name"], "Keepers")
        self.assertEqual(json.loads(body)["tags"][0]["count"], 1)

    def test_people_overview_has_counts_folders_and_last_sync(self):
        self.upload(b"one", name="one.jpg")
        _, body = self.call("GET", "/api/profiles")
        person = json.loads(body)["profiles"][0]
        self.assertEqual((person["name"], person["count"]), ("Main", 1))
        self.assertTrue(person["folder"])
        self.assertIn("last_sync", person)

    def test_activity_journal_is_recent_and_private(self):
        ayse = self.add_person()
        self.upload(b"mine", name="mine.jpg")
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        self.call("POST", "/api/sync/done", body={"started_at": "2026-05-01T08:00:00"})
        _, body = self.call("GET", "/api/activity?limit=10")
        events = json.loads(body)["events"]
        self.assertIn("stored", [event["kind"] for event in events])
        self.assertIn("sync_done", [event["kind"] for event in events])
        _, body = self.call("GET", "/api/activity", key=False,
                            headers={"X-Harbor-Key": ayse["key"]})
        hers = json.loads(body)["events"]
        self.assertTrue(hers)
        self.assertTrue(all(event["profile"] == "ayse" for event in hers))
        response, _ = self.call("GET", "/api/activity?limit=0")
        self.assertEqual(response.status, 400)

    def test_health_overview_sources_are_ready(self):
        self.upload(b"one", name="one.jpg")
        for path in ("/api/status", "/api/storage", "/api/backup", "/api/trash"):
            response, _ = self.call("GET", path)
            self.assertEqual(response.status, 200, path)
        _, body = self.call("GET", "/api/status")
        status = json.loads(body)
        self.assertEqual(status["count"], 1)
        self.assertIn("disk", status)
        _, body = self.call("GET", "/api/storage")
        storage = json.loads(body)
        self.assertIn("photos", storage)
        self.assertEqual([(f["media_type"], f["count"]) for f in storage["formats"]],
                         [("image/jpeg", 1)])
        _, body = self.call("GET", "/api/backup")
        self.assertFalse(json.loads(body)["configured"])
        _, body = self.call("GET", "/api/trash")
        self.assertEqual(json.loads(body)["items"], [])

    def test_status_reports_metadata_coverage(self):
        self.call("POST", "/api/upload", body=b"bare",
                  headers={"X-Name": "bare.jpg", "X-Sha256": sha(b"bare")})
        self.upload(b"full", name="full.jpg")
        full = sha(b"full")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET camera = ?, lens = ?, latitude = ?, longitude = ?"
                " WHERE sha256 = ?", ("Acme Cam 1", "35 mm", 37.04, 23.72, full))
        _, body = self.call("GET", "/api/status")
        coverage = json.loads(body)["coverage"]
        self.assertEqual(coverage, {"total": 2, "missing_dates": 1, "missing_places": 1,
                                    "missing_cameras": 1, "missing_lenses": 1})

    def test_format_filter_lists_one_media_type(self):
        self.upload(b"jpeg", name="one.jpg")
        self.upload(b"png", name="two.png")
        _, body = self.call("GET", "/api/photos?format=image/png")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["two.png"])
        _, body = self.call("GET", "/api/photos?format=image/jpeg")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])
        response, body = self.call("GET", "/api/photos?format=PNG")
        self.assertEqual(response.status, 400)
        self.assertIn("media type", json.loads(body)["error"])

    def test_missing_metadata_filter_narrows_to_gaps(self):
        self.call("POST", "/api/upload", body=b"undated",
                  headers={"X-Name": "undated.jpg", "X-Sha256": sha(b"undated")})
        self.upload(b"dated", name="dated.jpg")
        self.upload(b"full", name="full.jpg")
        full = sha(b"full")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET camera = ?, lens = ?, latitude = ?, longitude = ?"
                " WHERE sha256 = ?", ("Acme Cam 1", "35 mm", 37.04, 23.72, full))
        for field, expected in (("date", {"undated.jpg"}),
                                ("place", {"undated.jpg", "dated.jpg"}),
                                ("camera", {"undated.jpg", "dated.jpg"}),
                                ("lens", {"undated.jpg", "dated.jpg"})):
            _, body = self.call("GET", f"/api/photos?missing={field}")
            self.assertEqual({p["name"] for p in json.loads(body)["photos"]}, expected, field)
        response, body = self.call("GET", "/api/photos?missing=colour")
        self.assertEqual(response.status, 400)
        self.assertIn("metadata gap", json.loads(body)["error"])

    def test_missing_metadata_filter_respects_person_scope(self):
        ayse = self.add_person()
        self.call("POST", "/api/upload", body=b"mine",
                  headers={"X-Name": "mine.jpg", "X-Sha256": sha(b"mine")})
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        _, body = self.call("GET", "/api/photos?missing=date")
        self.assertEqual({p["name"] for p in json.loads(body)["photos"]},
                         {"mine.jpg", "hers.jpg"})
        _, body = self.call("GET", "/api/photos?missing=date", key=False,
                            headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["hers.jpg"])

    def test_place_filter_buckets_like_the_outline_preview(self):
        self.upload(b"edge", name="edge.jpg")
        digest = sha(b"edge")
        with self.app.db.lock:
            self.app.db.conn.execute(
                "UPDATE photos SET latitude = ?, longitude = ? WHERE sha256 = ?",
                (37.25, 23.72, digest))
        _, body = self.call("GET", "/api/outline")
        places = json.loads(body)["places"]
        keys = {place["key"] for place in places}
        self.assertIn("37.3,23.7", keys)
        _, body = self.call("GET", "/api/photos?place=37.3,23.7")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["edge.jpg"])
        # A pasted exact coordinate must land in the same bucket the rail lists.
        _, body = self.call("GET", "/api/photos?place=37.25,23.72")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["edge.jpg"])

    def test_integrity_status_is_owner_only_and_reads_the_journal(self):
        _, body = self.call("GET", "/api/integrity")
        self.assertEqual(json.loads(body), {"last": None, "damaged": []})
        self.upload(b"one", name="one.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.executemany(
                "INSERT INTO events (at, kind, sha256, detail, profile) VALUES (?, ?, ?, ?, ?)",
                [("2026-05-01T10:00:00", "checked", None, "3 checked, 0 damaged", None),
                 ("2026-05-02T10:00:00", "damaged", one,
                  "Main/2026/2026-05/one.jpg", "main")])
        _, body = self.call("GET", "/api/integrity")
        report = json.loads(body)
        self.assertEqual(report["last"], {"at": "2026-05-01T10:00:00",
                                          "checked": 3, "damaged": 0})
        self.assertEqual(report["damaged"], [{"path": "Main/2026/2026-05/one.jpg",
                                              "at": "2026-05-02T10:00:00", "sha256": one}])
        ayse = self.add_person()
        response, _ = self.call("GET", "/api/integrity", key=False,
                                headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual(response.status, 403)

    def test_integrity_forgets_damage_that_a_later_upload_repaired(self):
        self.upload(b"one", name="one.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.executemany(
                "INSERT INTO events (at, kind, sha256, detail, profile) VALUES (?, ?, ?, ?, ?)",
                [("2026-05-02T10:00:00", "damaged", one,
                  "Main/2026/2026-05/one.jpg", "main")])
        _, body = self.call("GET", "/api/integrity")
        self.assertEqual([item["sha256"] for item in json.loads(body)["damaged"]], [one])
        with self.app.db.lock:
            self.app.db.conn.execute(
                "INSERT INTO events (at, kind, sha256, detail, profile) VALUES (?, ?, ?, ?, ?)",
                ("2026-05-03T10:00:00", "stored", one, "one.jpg", "main"))
        _, body = self.call("GET", "/api/integrity")
        self.assertEqual(json.loads(body)["damaged"], [])

    def test_a_later_clean_check_clears_damage_repaired_on_disk(self):
        # The owner may repair a file in File Explorer; no upload event is recorded, so the
        # next full check finding nothing damaged is the only evidence the file is fine.
        self.upload(b"one", name="one.jpg")
        one = sha(b"one")
        with self.app.db.lock:
            self.app.db.conn.executemany(
                "INSERT INTO events (at, kind, sha256, detail, profile) VALUES (?, ?, ?, ?, ?)",
                [("2026-05-01T10:00:00", "damaged", one,
                  "Main/2026/2026-05/one.jpg", "main"),
                 ("2026-05-01T10:00:00", "checked", None, "1 checked, 1 damaged", None),
                 ("2026-05-03T10:00:00", "checked", None, "1 checked, 0 damaged", None)])
        _, body = self.call("GET", "/api/integrity")
        self.assertEqual(json.loads(body)["damaged"], [])

    def test_damage_a_later_check_also_reports_stays_listed(self):
        # Each check writes its damaged events before its checked summary. A file still
        # damaged at the next check must not be cleared by that check's own summary.
        self.upload(b"one", name="one.jpg")
        one = sha(b"one")
        rows = []
        for stamp in ("2026-05-01T10:00:00", "2026-05-03T10:00:00"):
            rows.append((stamp, "damaged", one, "Main/2026/2026-05/one.jpg", "main"))
            rows.append((stamp, "checked", None, "1 checked, 1 damaged", None))
        with self.app.db.lock:
            self.app.db.conn.executemany(
                "INSERT INTO events (at, kind, sha256, detail, profile) VALUES (?, ?, ?, ?, ?)",
                rows)
        _, body = self.call("GET", "/api/integrity")
        self.assertEqual([item["sha256"] for item in json.loads(body)["damaged"]], [one])

    def test_backup_status_is_visible_only_to_the_owner(self):
        _, body = self.call("GET", "/api/backup")
        self.assertEqual(json.loads(body), {"configured": False})
        backup = DailyBackup(self.settings.library, self.settings.library.parent / "backup",
                             log=lambda text: None)
        backup.run_once()
        self.app.backup = backup
        _, body = self.call("GET", "/api/backup")
        report = json.loads(body)
        self.assertTrue(report["configured"])
        self.assertIsNotNone(report["last_at"])
        self.assertIsNone(report["error"])
        ayse = self.add_person()
        response, body = self.call("POST", "/api/login", body={"key": ayse["key"]}, key=False)
        as_her = {"Cookie": response.getheader("Set-Cookie").split(";", 1)[0]}
        response, _ = self.call("GET", "/api/backup", key=False, headers=as_her)
        self.assertEqual(response.status, 403)

    def test_storage_report_follows_the_signed_in_person(self):
        self.upload(b"one", name="one.jpg")
        ayse = self.add_person()
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        _, body = self.call("GET", "/api/storage")
        report = json.loads(body)
        self.assertEqual((report["count"], report["photos"], len(report["people"])), (2, 2, 2))
        response, _ = self.call("POST", "/api/login", body={"key": ayse["key"]}, key=False)
        as_her = {"Cookie": response.getheader("Set-Cookie").split(";", 1)[0]}
        _, body = self.call("GET", "/api/storage", key=False, headers=as_her)
        report = json.loads(body)
        self.assertEqual((report["count"], report["people"]), (1, []))
        response, _ = self.call("GET", "/api/storage?profile=main", key=False, headers=as_her)
        self.assertEqual(response.status, 403)

    def test_media_serves_ranges_for_video_scrubbing(self):
        self.upload(b"0123456789", name="clip.MOV")
        response, body = self.call("GET", f"/media/{sha(b'0123456789')}", headers={"Range": "bytes=2-4"})
        self.assertEqual((response.status, body), (206, b"234"))
        self.assertEqual(response.getheader("Content-Type"), "video/quicktime")

    def test_photos_lists_newest_first_with_paging(self):
        self.upload(b"a", name="a.jpg")
        self.upload(b"b", name="b.jpg")
        _, body = self.call("GET", "/api/photos?limit=1")
        page = json.loads(body)
        self.assertEqual((len(page["photos"]), page["next"]), (1, 1))

    def test_a_chunked_upload_is_accepted(self):
        data = b"chunked photo"
        framed = b"%x\r\n%s\r\n0\r\n\r\n" % (len(data), data)
        headers = {"X-Name": "c.jpg", "X-Sha256": sha(data), "Transfer-Encoding": "chunked"}
        response, body = self.call("POST", "/api/upload", body=framed, headers=headers)
        self.assertEqual((response.status, json.loads(body)["status"]), (200, "stored"))

    def test_search_matches_every_word_and_stays_in_scope(self):
        self.upload(b"beach", name="trip-beach.jpg")
        self.upload(b"city", name="trip-city.jpg")
        self.upload(b"other", name="other.jpg")
        _, body = self.call("GET", "/api/photos?q=trip%20beach")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["trip-beach.jpg"])
        _, body = self.call("GET", "/api/photos?month=2026-05&q=trip")
        self.assertEqual(len(json.loads(body)["photos"]), 2)

    def test_browsing_by_month_kind_and_name(self):
        self.upload(b"may photo", name="IMG_0001.HEIC")
        self.call("POST", "/api/upload", body=b"clip", headers={
            "X-Name": "clip.MOV", "X-Taken": "2025-12-24T20:00:00"})
        _, body = self.call("GET", "/api/outline")
        outline = json.loads(body)
        self.assertEqual([m["month"] for m in outline["months"]], ["2026-05", "2025-12"])
        self.assertEqual(outline["videos"], 1)
        _, body = self.call("GET", "/api/photos?month=2025-12")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["clip.MOV"])
        _, body = self.call("GET", "/api/photos?kind=photo&q=img_")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["IMG_0001.HEIC"])
        response, _ = self.call("GET", "/api/photos?month=2025-13")
        self.assertEqual(response.status, 400)

    def test_a_browser_upload_needs_no_hash_and_keeps_a_non_ascii_name(self):
        response, body = self.call("POST", "/api/upload", body=b"from the browser", headers={
            "X-Name": "Tatil%20foto%C4%9Fraf%C4%B1.jpg", "X-Modified": "2024-03-02T10:00:00.000Z"})
        self.assertEqual(json.loads(body)["status"], "stored")
        _, body = self.call("GET", "/api/photos")
        photo = json.loads(body)["photos"][0]
        self.assertEqual((photo["name"], photo["time"][:7]), ("Tatil fotoğrafı.jpg", "2024-03"))

    def test_a_non_media_upload_downloads_instead_of_rendering(self):
        page = b"<script>alert(1)</script>"
        self.upload(page, name="evil.html")
        response, _ = self.call("GET", f"/media/{sha(page)}")
        self.assertEqual(response.getheader("Content-Type"), "application/octet-stream")
        self.assertEqual(response.getheader("Content-Disposition"), "attachment")

    @unittest.skipUnless(os.name == "nt", "port sharing is the Windows behaviour")
    def test_a_second_server_cannot_share_the_port(self):
        with self.assertRaises(OSError):
            HarborServer(self.server.server_address, self.app.router, self.app.guard, verbose=False)

    def add_person(self, name="Ayşe"):
        _, body = self.call("POST", "/api/profiles", body={"name": name})
        return json.loads(body)

    def test_a_persons_key_uploads_into_their_own_profile(self):
        ayse = self.add_person()
        data = b"her photo"
        self.call("POST", "/api/upload", body=data, key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "IMG.HEIC", "X-Sha256": sha(data)})
        _, body = self.call("GET", "/api/photos?profile=ayse")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["IMG.HEIC"])
        _, body = self.call("POST", "/api/sync/start", body={}, key=False,
                            headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual(json.loads(body)["since"], "2000-01-01T00:00:00")

    def test_only_the_owner_may_target_or_manage_other_profiles(self):
        ayse = self.add_person()
        as_ayse = {"X-Harbor-Key": ayse["key"]}
        response, _ = self.call("POST", "/api/upload", body=b"x", key=False,
                                headers={**as_ayse, "X-Name": "a.jpg", "X-Profile": "main"})
        self.assertEqual(response.status, 403)
        response, _ = self.call("POST", "/api/profiles", body={"name": "Bob"}, key=False, headers=as_ayse)
        self.assertEqual(response.status, 403)
        _, body = self.call("GET", "/api/profiles", key=False, headers=as_ayse)
        listing = json.loads(body)
        self.assertEqual((listing["me"], listing["owner"]), ("ayse", False))
        self.assertEqual([p["id"] for p in listing["profiles"]], ["ayse"])

    def test_a_rejected_upload_drains_its_body_before_closing(self):
        ayse = self.add_person()
        body = b"x" * (128 * 1024)
        response, reply = self.call(
            "POST", "/api/upload", body=body, key=False,
            headers={"X-Harbor-Key": ayse["key"], "X-Name": "a.jpg", "X-Profile": "main"})
        self.assertEqual(response.status, 403)
        self.assertIn("own profile", json.loads(reply)["error"])

    def test_a_rejected_profile_write_changes_nothing(self):
        self.add_person()
        response, _ = self.call("POST", "/api/profiles/ayse",
                                body={"name": "Renamed", "password": "x"})
        self.assertEqual(response.status, 400)
        response, _ = self.call("POST", "/api/profiles/main",
                                body={"name": "Renamed Main", "new_key": True})
        self.assertEqual(response.status, 403)
        response, _ = self.call("POST", "/api/profiles",
                                body={"name": "Bob", "password": "x"})
        self.assertEqual(response.status, 400)
        _, body = self.call("GET", "/api/profiles")
        people = {p["id"]: p for p in json.loads(body)["profiles"]}
        self.assertEqual((people["ayse"]["name"], people["ayse"]["folder"]),
                         ("Ayşe", "Ayşe"))
        self.assertEqual((people["main"]["name"], people["main"]["folder"]),
                         ("Main", "Main"))
        self.assertNotIn("bob", people)
        response, body = self.call("POST", "/api/upload", body=b"for her",
                                   headers={"X-Name": "b.jpg", "X-Profile": "ayse"})
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(self.call("GET", "/api/profiles")[1])["profiles"][1]["count"], 1)

    def test_a_retired_key_is_refused(self):
        ayse = self.add_person()
        self.call("POST", "/api/profiles/ayse", body={"new_key": True})
        response, _ = self.call("GET", "/api/status", key=False, headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual(response.status, 401)

    def test_a_client_hanging_up_prints_no_traceback(self):
        import contextlib
        import io as text_io
        captured = text_io.StringIO()
        with contextlib.redirect_stderr(captured):
            try:
                raise ConnectionAbortedError("client went away")
            except ConnectionAbortedError:
                self.server.handle_error(None, ("127.0.0.1", 1))
        self.assertEqual(captured.getvalue(), "")

    def test_the_owner_can_turn_starting_with_windows_on_and_off(self):
        _, body = self.call("GET", "/api/setup")
        self.assertEqual(json.loads(body)["startup"], {"supported": True, "enabled": False})
        _, body = self.call("POST", "/api/startup", body={"enabled": True})
        self.assertTrue(json.loads(body)["enabled"])
        self.assertEqual(self.registry.value, "pythonw Harbor.pyw")
        ayse = self.add_person()
        response, _ = self.call("POST", "/api/startup", body={"enabled": False}, key=False,
                                headers={"X-Harbor-Key": ayse["key"]})
        self.assertEqual(response.status, 403)
        self.call("POST", "/api/startup", body={"enabled": False})
        self.assertIsNone(self.registry.value)

    def sign_in(self, profile, password):
        response, body = self.call("POST", "/api/login", body={"profile": profile, "password": password},
                                   key=False)
        cookie = response.getheader("Set-Cookie")
        return response.status, (cookie.split(";", 1)[0] if cookie else None)

    def test_people_sign_in_with_a_password_and_see_only_their_own_photos(self):
        self.call("POST", "/api/profiles", body={"name": "Ayşe", "password": "deniz123"})
        self.upload(b"main's photo", name="mine.jpg")
        self.call("POST", "/api/upload", body=b"her photo",
                  headers={"X-Name": "hers.jpg", "X-Profile": "ayse"})
        _, body = self.call("GET", "/api/people", key=False)
        self.assertEqual([p["name"] for p in json.loads(body)["profiles"]], ["Main", "Ayşe"])
        status, cookie = self.sign_in("ayse", "deniz123")
        self.assertEqual(status, 200)
        as_her = {"Cookie": cookie}
        _, body = self.call("GET", "/api/photos", key=False, headers=as_her)
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["hers.jpg"])
        response, _ = self.call("GET", "/api/photos?profile=main", key=False, headers=as_her)
        self.assertEqual(response.status, 403)
        response, _ = self.call("GET", f"/media/{sha(b'main' + chr(39).encode() + b's photo')}",
                                key=False, headers=as_her)
        self.assertEqual(response.status, 404)

    def test_wrong_passwords_are_refused_then_braked(self):
        self.call("POST", "/api/profiles", body={"name": "Ayşe", "password": "deniz123"})
        for _ in range(5):
            self.assertEqual(self.sign_in("ayse", "wrong")[0], 401)
        self.assertEqual(self.sign_in("ayse", "deniz123")[0], 429)

    def test_changing_a_password_needs_the_current_one_and_signs_out_other_browsers(self):
        self.call("POST", "/api/profiles", body={"name": "Ayşe", "password": "deniz123"})
        _, first = self.sign_in("ayse", "deniz123")
        _, second = self.sign_in("ayse", "deniz123")
        response, _ = self.call("POST", "/api/password", body={"current": "nope", "new": "yeni-sifre"},
                                key=False, headers={"Cookie": first})
        self.assertEqual(response.status, 403)
        response, _ = self.call("POST", "/api/password", body={"current": "deniz123", "new": "yeni-sifre"},
                                key=False, headers={"Cookie": first})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.call("GET", "/api/status", key=False, headers={"Cookie": first})[0].status, 200)
        self.assertEqual(self.call("GET", "/api/status", key=False, headers={"Cookie": second})[0].status, 401)
        self.assertEqual(self.sign_in("ayse", "yeni-sifre")[0], 200)

    def test_a_successful_password_change_resets_the_brake(self):
        self.call("POST", "/api/profiles", body={"name": "Ayşe", "password": "deniz123"})
        _, cookie = self.sign_in("ayse", "deniz123")
        headers = {"Cookie": cookie}
        for _ in range(4):
            response, _ = self.call("POST", "/api/password",
                                    body={"current": "nope", "new": "yeni-sifre"},
                                    key=False, headers=headers)
            self.assertEqual(response.status, 403)
        response, _ = self.call("POST", "/api/password",
                                body={"current": "deniz123", "new": "sifre123"},
                                key=False, headers=headers)
        self.assertEqual(response.status, 200)
        for _ in range(2):
            response, _ = self.call("POST", "/api/password",
                                    body={"current": "nope", "new": "xxx"},
                                    key=False, headers=headers)
            self.assertEqual(response.status, 403)
        self.assertEqual(self.sign_in("ayse", "sifre123")[0], 200)

    def test_last_day_counts_follow_the_signed_in_person(self):
        self.call("POST", "/api/profiles", body={"name": "Ayşe", "password": "deniz123"})
        self.upload(b"main photo", name="mine.jpg")
        self.call("POST", "/api/upload", body=b"her photo",
                  headers={"X-Name": "hers.jpg", "X-Profile": "ayse"})
        _, body = self.call("GET", "/api/status")
        self.assertEqual(json.loads(body)["last_day"]["stored"], 2)
        status, cookie = self.sign_in("ayse", "deniz123")
        self.assertEqual(status, 200)
        _, body = self.call("GET", "/api/status", key=False, headers={"Cookie": cookie})
        self.assertEqual(json.loads(body)["last_day"]["stored"], 1)

    def test_the_owner_can_reset_a_password_and_a_key_still_signs_in(self):
        ayse = self.add_person()
        response, _ = self.call("POST", "/api/profiles/ayse", body={"password": "12"})
        self.assertEqual(response.status, 400)
        self.call("POST", "/api/profiles/ayse", body={"password": "baslangic"})
        self.assertEqual(self.sign_in("ayse", "baslangic")[0], 200)
        response, _ = self.call("POST", "/api/login", body={"key": ayse["key"]}, key=False)
        self.assertEqual(response.status, 200)

    def test_an_owner_password_reset_clears_the_brake(self):
        self.call("POST", "/api/profiles", body={"name": "Ayşe", "password": "deniz123"})
        for _ in range(5):
            self.assertEqual(self.sign_in("ayse", "wrong")[0], 401)
        self.assertEqual(self.sign_in("ayse", "deniz123")[0], 429)
        self.call("POST", "/api/profiles/ayse", body={"password": "yeni-sifre"})
        self.assertEqual(self.sign_in("ayse", "yeni-sifre")[0], 200)

    def test_albums_and_favorites_page_the_photos_they_hold(self):
        self.upload(b"one", name="one.jpg")
        self.upload(b"two", name="two.jpg")
        response, body = self.call("POST", "/api/albums", body={"name": "Keepers"})
        self.assertEqual(response.status, 201)
        album = json.loads(body)["id"]
        response, body = self.call("POST", "/api/album-photos",
                                   body={"album": album, "sha256": sha(b"one"), "member": True})
        self.assertEqual((response.status, json.loads(body)["changed"]), (200, True))
        _, body = self.call("GET", f"/api/photos?album={album}")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])
        _, body = self.call("GET", "/api/albums")
        listing = json.loads(body)
        self.assertEqual(listing["favorites"], 0)
        self.assertEqual((listing["albums"][0]["name"], listing["albums"][0]["count"]),
                         ("Keepers", 1))
        self.assertTrue(listing["albums"][0]["cover"].startswith("/thumb/"))
        response, body = self.call("POST", "/api/favorite",
                                   body={"sha256": sha(b"one"), "favorite": True})
        self.assertEqual((response.status, json.loads(body)["changed"]), (200, True))
        _, body = self.call("GET", "/api/photos?favorite=1")
        self.assertEqual([(p["name"], p["favorite"]) for p in json.loads(body)["photos"]],
                         [("one.jpg", True)])
        _, body = self.call("GET", "/api/outline")
        self.assertEqual(json.loads(body)["favorites"], 1)
        response, _ = self.call("POST", "/api/favorite",
                                body={"sha256": sha(b"one"), "favorite": "yes"})
        self.assertEqual(response.status, 400)
        response, _ = self.call("POST", f"/api/albums/{album}", body={"name": "Best"})
        self.assertEqual(response.status, 200)
        _, body = self.call("GET", "/api/albums")
        self.assertEqual(json.loads(body)["albums"][0]["name"], "Best")
        response, _ = self.call("POST", f"/api/albums/{album}", body={"delete": True})
        self.assertEqual(response.status, 200)
        response, _ = self.call("GET", f"/api/photos?album={album}")
        self.assertEqual(response.status, 404)
        _, body = self.call("GET", "/api/photos?favorite=1")
        self.assertEqual([p["name"] for p in json.loads(body)["photos"]], ["one.jpg"])

    def test_bulk_selection_writes_a_validated_batch(self):
        for name in ("one.jpg", "two.jpg", "three.jpg"):
            self.upload(name.encode(), name=name)
        _, body = self.call("POST", "/api/albums", body={"name": "Batch"})
        album = json.loads(body)["id"]
        one, two, three = (sha(name.encode()) for name in ("one.jpg", "two.jpg", "three.jpg"))
        response, body = self.call("POST", "/api/album-photos",
                                   body={"album": album, "sha256s": [one, two], "member": True})
        result = json.loads(body)
        self.assertEqual((response.status, result["changed"], result["count"]), (200, 2, 2))
        response, body = self.call("POST", "/api/favorite",
                                   body={"sha256s": [one, two, three], "favorite": True})
        self.assertEqual(json.loads(body)["changed"], 3)
        _, body = self.call("GET", "/api/photos?favorite=1")
        self.assertEqual(len(json.loads(body)["photos"]), 3)
        response, body = self.call("POST", "/api/album-photos",
                                   body={"album": album, "sha256s": [one, "f" * 64],
                                         "member": True})
        self.assertEqual(response.status, 404)
        _, body = self.call("GET", f"/api/photos?album={album}")
        self.assertEqual(len(json.loads(body)["photos"]), 2)
        response, _ = self.call("POST", "/api/favorite", body={"sha256s": [], "favorite": True})
        self.assertEqual(response.status, 400)
        response, _ = self.call("POST", "/api/favorite",
                                body={"sha256s": ["f" * 64] * 501, "favorite": True})
        self.assertEqual(response.status, 400)
        response, body = self.call("POST", "/api/album-photos",
                                   body={"album": album, "sha256": three, "member": True})
        self.assertEqual((response.status, json.loads(body)["count"]), (200, 1))

    def test_albums_and_favorites_never_cross_people(self):
        ayse = self.add_person()
        self.upload(b"one", name="one.jpg")
        self.call("POST", "/api/upload", body=b"hers", key=False,
                  headers={"X-Harbor-Key": ayse["key"], "X-Name": "hers.jpg",
                           "X-Sha256": sha(b"hers")})
        _, body = self.call("POST", "/api/albums", body={"name": "Main album"})
        main_album = json.loads(body)["id"]
        self.call("POST", "/api/album-photos",
                  body={"album": main_album, "sha256": sha(b"one"), "member": True})
        response, _ = self.call("POST", "/api/login", body={"key": ayse["key"]}, key=False)
        as_her = {"Cookie": response.getheader("Set-Cookie").split(";", 1)[0]}
        _, body = self.call("GET", "/api/albums", key=False, headers=as_her)
        self.assertEqual(json.loads(body), {"favorites": 0, "albums": []})
        response, _ = self.call("POST", f"/api/albums/{main_album}", body={"name": "Stolen"},
                                key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, _ = self.call("GET", f"/api/photos?album={main_album}", key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, _ = self.call("POST", "/api/album-photos",
                                body={"album": main_album, "sha256": sha(b"hers"), "member": True},
                                key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        response, _ = self.call("POST", "/api/favorite",
                                body={"sha256": sha(b"one"), "favorite": True},
                                key=False, headers=as_her)
        self.assertEqual(response.status, 404)
        _, body = self.call("POST", "/api/albums", body={"name": "Hers"}, key=False,
                            headers=as_her)
        her_album = json.loads(body)["id"]
        response, _ = self.call("POST", "/api/album-photos",
                                body={"album": her_album, "sha256": sha(b"hers"), "member": True},
                                key=False, headers=as_her)
        self.assertEqual(response.status, 200)
