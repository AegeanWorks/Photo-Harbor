"""Identity resolution: key header, session cookie and legacy key cookie."""

import shutil
import tempfile
import unittest
from pathlib import Path

from photo_harbor.accounts import Passwords, Sessions
from photo_harbor.auth import KEY_COOKIE, KEY_HEADER, SESSION_COOKIE, KeyGuard
from photo_harbor.database import Database, OWNER_PROFILE
from photo_harbor.messages import Request
from photo_harbor.profiles import ProfileBook
from tests.library_fixture import FIXED_NOW


class KeyGuardTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="harbor_auth_"))
        self.addCleanup(shutil.rmtree, root, True)
        self.db = Database(root / ".harbor" / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        self.owner_key = "test-key-owner-000000"
        self.profiles = ProfileBook(self.db, self.owner_key)
        self.sessions = Sessions(self.db, now=lambda: FIXED_NOW)
        self.person = self.profiles.create("ayse")
        self.guard = KeyGuard(self.profiles, Passwords(self.db, iterations=1000), self.sessions)

    def _request(self, headers=None, cookies=None):
        return Request("GET", "/api/status", headers=headers or {}, cookies=cookies or {})

    def test_valid_key_header_wins(self):
        identity = self.guard.identify(self._request(
            headers={KEY_HEADER: self.owner_key},
            cookies={SESSION_COOKIE: "bogus"}))
        self.assertEqual((identity.profile, identity.owner), (OWNER_PROFILE, True))

    def test_stale_key_header_falls_through_to_a_valid_session(self):
        token = self.sessions.start(self.person.id)
        identity = self.guard.identify(self._request(
            headers={KEY_HEADER: "an-old-key-that-no-longer-matches"},
            cookies={SESSION_COOKIE: token}))
        self.assertEqual(identity.profile, self.person.id)
        self.assertFalse(identity.owner)

    def test_stale_key_header_falls_through_to_a_valid_key_cookie(self):
        identity = self.guard.identify(self._request(
            headers={KEY_HEADER: "an-old-key-that-no-longer-matches"},
            cookies={KEY_COOKIE: self.person.key}))
        self.assertEqual(identity.profile, self.person.id)

    def test_bad_key_header_without_credentials_is_anonymous(self):
        self.assertIsNone(self.guard.identify(self._request(
            headers={KEY_HEADER: "an-old-key-that-no-longer-matches"})))

    def test_bad_key_header_does_not_mask_a_bad_session(self):
        self.assertIsNone(self.guard.identify(self._request(
            headers={KEY_HEADER: "an-old-key-that-no-longer-matches"},
            cookies={SESSION_COOKIE: "not-a-session"})))


    def test_owner_key_rotation_revokes_owner_sessions_on_restart(self):
        token = self.sessions.start(OWNER_PROFILE)
        self.assertEqual(self.sessions.find(token), OWNER_PROFILE)
        # A new ProfileBook is what startup does after `key --new` rewrites config.json.
        ProfileBook(self.db, "test-key-owner-rotated-0000")
        self.assertIsNone(self.sessions.find(token))

    def test_unchanged_owner_key_keeps_sessions(self):
        token = self.sessions.start(OWNER_PROFILE)
        ProfileBook(self.db, self.owner_key)
        self.assertEqual(self.sessions.find(token), OWNER_PROFILE)

    def test_person_key_change_does_not_revoke_owner_sessions(self):
        token = self.sessions.start(OWNER_PROFILE)
        self.profiles.update(self.person.id, new_key="test-key-person-rotated")
        self.assertEqual(self.sessions.find(token), OWNER_PROFILE)


if __name__ == "__main__":
    unittest.main()
