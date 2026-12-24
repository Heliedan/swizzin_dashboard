"""The sessions of the panel (core/sessions.py), without the panel: the settings, what a session is and what is kept of
it, its fixed end, a changed password, the limit per account, the file (only once a file is named, mode 0600, the
sessions used only, read again after a restart, broken, 0 days) and when it is written. The panel itself (the cookie,
the login, /auth/session, the logout, the websocket) is tested in tests/test_sessions_page.py.

Run from the repository root: python tests/test_sessions.py
(a fake clock and throwaway folders: nothing on the machine is touched)."""
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import sessions, statefile  # noqa: E402
from core.sessions import DAY, Sessions  # noqa: E402

NOW = 1797465600  # 16 December 2026, 00:00 UTC
HASH = b"$apr1$salt$hashofthepassword"  # what passlib's get_hash gives: the line of the htpasswd file, as bytes
OTHER_HASH = b"$apr1$salt$anotherpassword"


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class Accounts:
    """password_of(user) of the tests: the hash of each account, None for a name that is not one."""

    def __init__(self, **hashes):
        self.hashes = hashes

    def __call__(self, user):
        return self.hashes.get(user)


class SessionsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, sessions.FILE)
        self.logger = logging.getLogger("test_sessions")
        self.clock = Clock()
        self.accounts = Accounts(admin=HASH, friend=HASH)
        self.writes = []  # the objects written, in order
        real = statefile.StateFile.write

        def write(file, data):
            self.writes.append(json.loads(json.dumps(data)))
            return real(file, data)
        patcher = mock.patch.object(statefile.StateFile, "write", write)
        patcher.start()
        self.addCleanup(patcher.stop)

    def store(self, days=30, most=20, keep=True):
        """Sessions on the fake clock; keep: in the file of the test, as the panel that serves does."""
        s = Sessions(days, most, self.logger)
        s.clock = self.clock
        if keep:
            s.keep_in(self.path)
        return s

    def new(self, store, user="admin", used=True):
        token, _ = store.create(user, self.accounts(user))
        if used:
            self.assertEqual(store.user(token, self.accounts), user)
        return token

    def file(self):
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def at(self, seconds):
        self.clock.now = NOW + seconds


class Settings(unittest.TestCase):
    def test_valid_values(self):
        logger = mock.Mock()
        for days, most in ((0, 1), (1, 20), (30, 20), (365, 1000)):
            with self.subTest(days=days, most=most):
                self.assertEqual(sessions.settings({"SESSION_DAYS": days, "SESSION_MAX": most}, logger), (days, most))
        self.assertEqual(sessions.settings({}, logger), (30, 20))
        logger.warning.assert_not_called()

    def test_an_invalid_value_gives_its_default_and_a_warning(self):
        for name, values, default in (("SESSION_DAYS", (-1, 366, "30", 3.5, True, None), 30),
                                      ("SESSION_MAX", (0, -1, 1001, "20", 2.5, False, None), 20)):
            for value in values:
                with self.subTest(name=name, value=value), self.assertLogs(level="WARNING") as logs:
                    found = dict(zip(("SESSION_DAYS", "SESSION_MAX"), sessions.settings({name: value})))
                self.assertEqual(found[name], default)
                self.assertIn("%s = %r is invalid" % (name, value), logs.output[0])


class ASession(SessionsTest):
    def test_a_token_for_the_account(self):
        s = self.store()
        token, seconds = s.create("admin", HASH)
        self.assertEqual(seconds, 30 * DAY)
        self.assertGreaterEqual(len(token), 43)  # 32 random bytes, URL-safe base64
        self.assertEqual(s.user(token, self.accounts), "admin")
        self.assertNotEqual(self.new(s), token)

    def test_only_its_sha256_is_kept(self):
        s = self.store()
        token = self.new(s)
        self.assertEqual(list(s.sessions), [hashlib.sha256(token.encode()).hexdigest()])
        kept = json.dumps(self.file())
        self.assertNotIn(token, kept)
        self.assertNotIn(HASH.decode(), kept)
        self.assertNotIn(hashlib.sha256(HASH).hexdigest(), kept)
        self.assertEqual(sorted(self.file()["sessions"].popitem()[1]), ["check", "created", "expires", "user"])

    def test_the_check_needs_the_token(self):
        """Whoever reads the file cannot test a password with it: the check is keyed with the token."""
        s = self.store()
        self.new(s)
        row = self.file()["sessions"].popitem()[1]
        self.assertNotEqual(row["check"], sessions._check("another-token", "admin", HASH))
        self.assertNotEqual(row["check"], hashlib.sha256(b"admin\0" + HASH).hexdigest())

    def test_what_is_not_a_session(self):
        s = self.store()
        token = self.new(s)
        for given in ("", None, 42, b"x", token[:-1], token + "x", "é" * 43, "x" * 129, token.upper()):
            with self.subTest(given=given):
                self.assertIsNone(s.user(given, self.accounts))
        self.assertEqual(s.user(token, self.accounts), "admin")

    def test_no_session_without_a_password(self):
        s = self.store()
        self.assertIsNone(s.create("ghost", None))
        self.assertIsNone(s.create("", HASH))
        self.assertEqual(s.sessions, {})

    def test_zero_days_makes_none(self):
        s = self.store(days=0)
        self.assertIsNone(s.create("admin", HASH))
        self.assertEqual(s.sessions, {})

    def test_revoked(self):
        s = self.store()
        token, other = self.new(s), self.new(s)
        self.assertTrue(s.revoke(token))
        self.assertFalse(s.revoke(token))
        self.assertFalse(s.revoke(None))
        self.assertIsNone(s.user(token, self.accounts))
        self.assertEqual(s.user(other, self.accounts), "admin")


class End(SessionsTest):
    def test_a_fixed_end(self):
        """Using a session does not make it last longer."""
        s = self.store()
        token = self.new(s)
        for t in range(0, 30 * DAY, DAY):
            self.at(t)
            self.assertEqual(s.user(token, self.accounts), "admin")
        self.at(30 * DAY - 1)
        self.assertEqual(s.user(token, self.accounts), "admin")
        self.at(30 * DAY)
        self.assertIsNone(s.user(token, self.accounts))
        self.assertEqual(s.sessions, {})  # removed
        self.at(0)  # the clock going back does not bring it back
        self.assertIsNone(s.user(token, self.accounts))

    def test_a_changed_password_ends_it(self):
        s = self.store()
        token, friend = self.new(s), self.new(s, "friend")
        self.accounts.hashes["admin"] = OTHER_HASH
        self.assertIsNone(s.user(token, self.accounts))
        self.assertEqual(len(s.sessions), 1)  # removed; the other account's stays
        self.accounts.hashes["admin"] = HASH  # even the old password back: it is gone
        self.assertIsNone(s.user(token, self.accounts))
        self.assertEqual(s.user(friend, self.accounts), "friend")

    def test_a_removed_account_ends_it(self):
        s = self.store()
        token = self.new(s)
        del self.accounts.hashes["admin"]
        self.assertIsNone(s.user(token, self.accounts))
        self.assertEqual(s.sessions, {})


class Limit(SessionsTest):
    def test_the_oldest_goes(self):
        s = self.store(most=3)
        tokens = []
        for t in range(5):
            self.at(t)
            tokens.append(self.new(s))
        self.assertEqual([s.user(t, self.accounts) for t in tokens], [None, None, "admin", "admin", "admin"])

    def test_per_account(self):
        s = self.store(most=2)
        admin = [self.new(s) for _ in range(2)]
        friend = [self.new(s, "friend") for _ in range(2)]
        self.assertEqual([s.user(t, self.accounts) for t in admin + friend], ["admin"] * 2 + ["friend"] * 2)

    def test_the_ones_never_used_go_first(self):
        """A client that ignores cookies (a script with the password) gets a new session at each request: it must not
        push out the browsers' sessions."""
        s = self.store(most=3)
        ipad = self.new(s)
        self.at(10)
        laptop = self.new(s)
        for t in range(50):
            self.at(20 + t)
            self.new(s, used=False)
        self.assertEqual(s.user(ipad, self.accounts), "admin")
        self.assertEqual(s.user(laptop, self.accounts), "admin")
        self.assertEqual(len(s.sessions), 3)

    def test_the_new_one_always_stays(self):
        s = self.store(most=1)
        old = self.new(s)
        token = self.new(s, used=False)
        self.assertIsNone(s.user(old, self.accounts))
        self.assertEqual(s.user(token, self.accounts), "admin")


class File(SessionsTest):
    def test_nothing_on_disk_until_a_file_is_named(self):
        s = self.store(keep=False)
        self.new(s)
        self.assertEqual(self.writes, [])
        self.assertFalse(os.path.exists(self.path))

    def test_written_for_the_panel_only(self):
        s = self.store()
        self.new(s)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(os.listdir(self.dir), [sessions.FILE])  # no temporary file left

    def test_the_sessions_used_only(self):
        s = self.store()
        token, _ = s.create("admin", HASH)
        self.assertEqual(self.writes, [])
        self.assertFalse(os.path.exists(self.path))
        s.user(token, self.accounts)
        key = hashlib.sha256(token.encode()).hexdigest()
        self.assertEqual(self.file(), {"version": 1, "sessions": {key: {
            "user": "admin", "created": NOW, "expires": NOW + 30 * DAY,
            "check": sessions._check(token, "admin", HASH)}}})

    def test_kept_across_a_restart_of_the_panel(self):
        s = self.store()
        self.at(100)
        token = self.new(s)
        never_used, _ = s.create("friend", HASH)
        self.at(200)
        again = self.store()  # the panel started again: it reads the file
        self.assertEqual(again.user(token, self.accounts), "admin")
        self.assertIsNone(again.user(never_used, self.accounts))
        self.assertEqual(again.sessions[hashlib.sha256(token.encode()).hexdigest()]["expires"], NOW + 100 + 30 * DAY)
        self.at(100 + 30 * DAY)  # its end is the same
        self.assertIsNone(again.user(token, self.accounts))

    def test_ended_sessions_leave_the_file_when_the_panel_starts(self):
        s = self.store()
        old = self.new(s)
        self.at(DAY)
        recent = self.new(s)
        self.at(30 * DAY)
        writes = len(self.writes)
        again = self.store()
        self.assertEqual(len(self.writes), writes + 1)
        self.assertEqual(len(self.file()["sessions"]), 1)
        self.assertIsNone(again.user(old, self.accounts))
        self.assertEqual(again.user(recent, self.accounts), "admin")

    def test_a_shorter_setting_applies_to_them(self):
        s = self.store()
        token = self.new(s)
        self.at(6 * DAY)
        again = self.store(days=7)
        self.assertEqual(again.user(token, self.accounts), "admin")
        self.at(7 * DAY)
        self.assertIsNone(again.user(token, self.accounts))
        self.assertIsNone(self.store(days=30).user(token, self.accounts))  # a longer one later does not bring it back

    def test_a_smaller_limit_applies_to_them(self):
        s = self.store()
        tokens = []
        for t in range(4):
            self.at(t)
            tokens.append(self.new(s))
        again = self.store(most=2)
        self.assertEqual([again.user(t, self.accounts) for t in tokens], [None, None, "admin", "admin"])
        self.assertEqual(len(self.file()["sessions"]), 2)

    def test_a_broken_file_starts_empty(self):
        for content in ("{", "[]", '"x"', "null", '{"version": 1, "sessions": []}'):
            with self.subTest(content=content):
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(content)
                with self.assertLogs(self.logger, "WARNING") if content in ("{", "[]", '"x"', "null") else \
                        mock.patch.object(self.logger, "warning"):
                    s = self.store()
                self.assertEqual(s.sessions, {})
                self.assertEqual(s.user(self.new(s), self.accounts), "admin")  # and it works

    def test_a_folder_in_its_place(self):
        os.mkdir(self.path)
        with self.assertLogs(self.logger, "WARNING") as logs:
            s = self.store()
            token, _ = s.create("admin", HASH)
            self.assertEqual(s.user(token, self.accounts), "admin")  # kept in memory
            self.assertEqual(s.user(self.new(s), self.accounts), "admin")
        self.assertTrue(any("could not be written" in line for line in logs.output))
        self.assertEqual(sum("could not be written" in line for line in logs.output), 1)  # logged once

    def test_lines_that_cannot_be_read_are_left_out(self):
        s = self.store()
        token = self.new(s)
        data = self.file()
        good = dict(next(iter(data["sessions"].values())))
        for i, bad in enumerate(({**good, "user": ""}, {**good, "user": 3}, {**good, "created": "1"},
                                 {**good, "expires": None}, {**good, "check": "abc"}, {**good, "created": True},
                                 "x", None)):
            data["sessions"]["%064x" % i] = bad
        data["sessions"]["not-a-sha256"] = good
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        again = self.store()
        self.assertEqual(len(again.sessions), 1)
        self.assertEqual(again.user(token, self.accounts), "admin")
        self.assertEqual(len(self.file()["sessions"]), 1)  # written again without them

    def test_zero_days_removes_the_file(self):
        s = self.store()
        token = self.new(s)
        with self.assertLogs(self.logger, "WARNING") as logs:
            off = self.store(days=0)
        self.assertIn("SESSION_DAYS = 0", logs.output[0])
        self.assertFalse(os.path.exists(self.path))
        self.assertIsNone(off.user(token, self.accounts))
        self.assertIsNone(off.file)
        self.store(days=0)  # no file: nothing to say


class Writes(SessionsTest):
    def test_using_a_session_writes_once(self):
        s = self.store()
        token, _ = s.create("admin", HASH)
        for _ in range(100):
            self.assertEqual(s.user(token, self.accounts), "admin")
        self.assertEqual(len(self.writes), 1)

    def test_cookies_that_are_no_session_never_write(self):
        s = self.store()
        self.new(s)
        writes = len(self.writes)
        for i in range(100):
            s.user("forged-%d" % i, self.accounts)
        self.assertEqual(len(self.writes), writes)

    def test_a_client_that_ignores_cookies_never_writes(self):
        s = self.store(most=3)
        self.new(s)
        writes = len(self.writes)
        for t in range(100):
            self.at(t)
            s.create("admin", HASH)
        self.assertEqual(len(self.writes), writes)

    def test_an_ended_session_is_written_once(self):
        s = self.store()
        token = self.new(s)
        writes = len(self.writes)
        self.assertTrue(s.revoke(token))
        self.assertEqual(len(self.writes), writes + 1)
        self.assertEqual(self.file()["sessions"], {})
        never_used, _ = s.create("admin", HASH)
        s.revoke(never_used)  # it was not on disk
        self.assertEqual(len(self.writes), writes + 1)

    def test_a_changed_password_is_written(self):
        s = self.store()
        token = self.new(s)
        self.accounts.hashes["admin"] = OTHER_HASH
        s.user(token, self.accounts)
        self.assertEqual(self.file()["sessions"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
