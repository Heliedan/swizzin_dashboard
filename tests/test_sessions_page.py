"""Sessions in the panel (core/sessions.py with core/htpasswd.py): the cookie a right password hands out and its
attributes, the pages and the websocket with the cookie alone, its end, a changed password, the order of the session,
the login protection and the Basic login, the sign-ins, /auth/session for nginx, the login form, the logout, and
SESSION_DAYS = 0 answering as before. The sessions themselves are tested in tests/test_sessions.py.

Run from the repository root: python tests/test_sessions_page.py
(a throwaway htpasswd file, a fake clock and throwaway folders: nothing on the machine is touched)."""
import base64
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

# The panel reads its users from /etc/htpasswd: point it to a throwaway file before importing it.
_tmp = tempfile.mkdtemp()
HTPASSWD = os.path.join(_tmp, "htpasswd")
from passlib.apache import HtpasswdFile  # noqa: E402


def write_users(**passwords):
    ht = HtpasswdFile(HTPASSWD, new=True)
    for user, password in passwords.items():
        ht.set_password(user, password)
    ht.save()


USERS = {"tester": "right", "friend": "friend"}
write_users(**USERS)
with open(os.path.join(ROOT, "swizzin.cfg"), "w") as f:
    f.write(f"FLASK_HTPASSWD_PATH = '{HTPASSWD}'\nADMIN_USER = 'tester'\n")
LEFT_BEFORE = os.path.exists(os.path.join(ROOT, "sessions.json"))  # a file of a panel run from this folder

import swizzin  # noqa: E402  (first: it runs eventlet.monkey_patch(), as when the panel runs)
import flask  # noqa: E402
from core import sessions, signins  # noqa: E402
from core.htpasswd import FailedLogins, HtPasswdAuth  # noqa: E402

CLIENT = "203.0.113.5"  # documentation addresses (RFC 5737)
OTHER = "203.0.113.6"
COOKIE = "swizzin_session"
NOW = 1797465600  # 16 December 2026, 00:00 UTC
DAY = 86400
PAGES = [{"name": "rtorrent", "pretty_name": "rTorrent", "url": False, "systemd": "rtorrent@", "img": "rtorrent"}]


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def set_cookies(response):
    """{name: (value, {attribute: value})} of the Set-Cookie headers of `response`; flags map to True."""
    found = {}
    for header in response.headers.getlist("Set-Cookie"):
        first, *rest = header.split("; ")
        name, value = first.split("=", 1)
        attributes = {}
        for part in rest:
            key, _, val = part.partition("=")
            attributes[key.lower()] = val or True
        found[name] = (value, attributes)
    return found


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.clock = Clock()
        self.store = sessions.Sessions(30, 20, swizzin.app.logger)
        self.store.clock = self.clock
        self.history = signins.History(30, swizzin.app.logger)
        self.limit = FailedLogins(5, 600, 900)
        for patcher in (mock.patch.object(swizzin.htpasswd, "sessions", self.store),
                        mock.patch.object(swizzin.htpasswd, "signin_history", self.history),
                        mock.patch.dict(swizzin.app.extensions, {"signins": self.history}),
                        mock.patch.object(swizzin.htpasswd, "failed_logins", self.limit),
                        mock.patch.object(swizzin.layout_choices, "path", os.path.join(self.dir, "layouts.json")),
                        mock.patch.object(swizzin.limiter, "enabled", False)):  # it caps anonymous requests
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(write_users, **USERS)
        self.client = swizzin.app.test_client(use_cookies=False)  # each test says which cookie it sends

    def get(self, path="/stats/loadavg", user=None, password=None, cookie=None, client=CLIENT, headers=None):
        """A request as the local nginx forwards it (peer 127.0.0.1 + X-Forwarded-For), with the Basic login of `user`
        (its right password unless `password` says otherwise) and the cookie `cookie`."""
        sent = {"X-Requested-With": "XMLHttpRequest", "X-Forwarded-For": client}
        if user is not None:
            sent["Authorization"] = basic(user, USERS.get(user, "") if password is None else password)
        if cookie is not None:
            sent["Cookie"] = f"{COOKIE}={cookie}"
        sent.update(headers or {})
        return self.client.get(path, headers=sent, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def login(self, user="tester", **kwargs):
        """A right password: the token of the cookie it got."""
        r = self.get(user=user, **kwargs)
        self.assertEqual(r.status_code, 200)
        return set_cookies(r)[COOKIE][0]

    def block(self, client=CLIENT):
        for i in range(5):
            self.assertEqual(self.get(user="tester", password=f"wrong-{i}", client=client).status_code, 401)
        self.assertTrue(self.limit.retry_after(client))

    def failures(self):
        return [(r["user"], r["count"]) for r in self.history.recent(None)["failures"]][::-1]


class TheCookie(PanelTest):
    def test_a_right_password_hands_it_out(self):
        r = self.get(user="tester")
        self.assertEqual(r.status_code, 200)
        token, attributes = set_cookies(r)[COOKIE]
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual(attributes["path"], "/")  # ruTorrent, at /rutorrent on the same site, gets it too
        self.assertIs(attributes["httponly"], True)
        self.assertEqual(attributes["samesite"], "Strict")  # no other site makes the browser send it, a link included
        self.assertEqual(attributes["max-age"], str(30 * DAY))
        self.assertIn("expires", attributes)
        self.assertNotIn("secure", attributes)  # plain HTTP: a Secure cookie would never come back
        self.assertNotIn("domain", attributes)
        self.assertEqual(len(self.store.sessions), 1)

    def test_secure_in_https(self):
        """The local nginx says the client came in HTTPS (X-Forwarded-Proto, read by ProxyFix in swizzin.py)."""
        r = self.get(user="tester", headers={"X-Forwarded-Proto": "https"})
        self.assertIs(set_cookies(r)[COOKIE][1]["secure"], True)

    def test_the_cookie_alone_is_enough(self):
        token = self.login()
        r = self.get(cookie=token)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        self.assertIn("1m", r.get_json())

    def test_with_the_password_too_no_new_session(self):
        token = self.login()
        r = self.get(user="tester", cookie=token)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        self.assertEqual(len(self.store.sessions), 1)

    def test_another_account_s_password_starts_its_own(self):
        token = self.login()
        with mock.patch.dict(swizzin.app.config, {"ADMIN_USER": "tester"}):
            r = self.get("/signins", user="friend", cookie=token)
        self.assertEqual(r.status_code, 403)  # friend, not the admin of the cookie
        r = self.get(user="friend", cookie=token)
        friend = set_cookies(r)[COOKIE][0]
        self.assertEqual(self.store.user(friend, swizzin.htpasswd.users.get_hash), "friend")
        self.assertEqual(self.store.user(token, swizzin.htpasswd.users.get_hash), "tester")  # still valid

    def test_no_cookie_on_a_refusal_or_an_error(self):
        self.assertNotIn("Set-Cookie", self.get(user="tester", password="wrong").headers)
        r = self.get(user="tester", password="wrong", headers={"X-Requested-With": ""})
        self.assertEqual(r.status_code, 302)  # FORMS_LOGIN: to /login, an answer below 400 that must not get one
        self.assertNotIn("Set-Cookie", r.headers)
        with mock.patch.dict(swizzin.app.config, {"ADMIN_USER": "someone"}):
            self.assertEqual(self.get("/signins", user="tester").status_code, 403)
        self.assertEqual(self.store.sessions, {})

    def test_a_problem_with_the_sessions_leaves_the_password(self):
        broken = mock.Mock()
        broken.user.side_effect = broken.create.side_effect = RuntimeError("broken sessions")
        with mock.patch.object(swizzin.htpasswd, "sessions", broken), self.assertLogs(level="ERROR"):
            self.assertEqual(self.get(user="tester", cookie="x").status_code, 200)
            self.assertEqual(self.get(cookie="x").status_code, 401)


class Refused(PanelTest):
    def test_without_anything(self):
        self.assertEqual(self.get().status_code, 401)

    def test_a_forged_cookie_is_not_a_failed_login(self):
        self.login()
        for i in range(20):
            self.assertEqual(self.get(cookie=f"forged-{i}").status_code, 401)
        self.assertEqual(self.limit.retry_after(CLIENT), 0)
        self.assertEqual(self.failures(), [])
        self.assertEqual(self.get(user="tester").status_code, 200)

    def test_an_ended_session(self):
        token = self.login()
        self.clock.now += 30 * DAY - 1
        self.assertEqual(self.get(cookie=token).status_code, 200)
        self.clock.now += 1
        for _ in range(10):
            self.assertEqual(self.get(cookie=token).status_code, 401)
        self.assertEqual(self.limit.retry_after(CLIENT), 0)
        self.assertEqual(self.failures(), [])
        self.assertEqual(self.store.sessions, {})

    def test_a_changed_password(self):
        token = self.login()
        write_users(tester="new password", friend="friend")  # the panel reads the file again at each request
        self.assertEqual(self.get(cookie=token).status_code, 401)
        self.assertEqual(self.store.sessions, {})
        write_users(**USERS)  # the old password back: the session is gone all the same
        self.assertEqual(self.get(cookie=token).status_code, 401)
        self.assertEqual(self.failures(), [])

    def test_a_removed_account(self):
        token = self.login("friend")
        write_users(tester="right")
        self.assertEqual(self.get(cookie=token).status_code, 401)

    def test_a_wrong_password_with_a_valid_cookie(self):
        """The cookie never makes a wrong password right: refused and counted, as without sessions."""
        token = self.login()
        self.assertEqual(self.get(user="tester", password="typo", cookie=token).status_code, 401)
        self.assertEqual(self.failures(), [("tester", 1)])
        self.assertEqual(self.get(cookie=token).status_code, 200)  # the session itself goes on


class SeveralCookies(PanelTest):
    """Another app of the same site may set a cookie of the same name: the first valid one counts."""

    def send(self, *tokens, path="/stats/loadavg"):
        cookie = "; ".join(f"{COOKIE}={t}" for t in tokens)
        return self.client.get(path, headers={"Cookie": cookie, "X-Forwarded-For": CLIENT,
                                              "X-Requested-With": "XMLHttpRequest"},
                               environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def test_the_first_valid_one(self):
        token = self.login()
        self.assertEqual(self.send("planted-by-another-app", token).status_code, 200)
        self.assertEqual(self.send(token, "planted").status_code, 200)
        self.assertEqual(self.send("", "x", token).status_code, 200)
        self.assertEqual(self.send(*[f"x{i}" for i in range(4)], token).status_code, 200)

    def test_a_few_only_and_never_a_failure(self):
        token = self.login()
        with mock.patch.object(self.store, "user", wraps=self.store.user) as checked:
            self.assertEqual(self.send(*[f"x{i}" for i in range(50)], token).status_code, 401)
        self.assertEqual(checked.call_count, 5)  # what the limiter and authenticate() read: 5 at most each
        self.assertEqual(self.limit.retry_after(CLIENT), 0)
        self.assertEqual(self.failures(), [])

    def test_the_logout_ends_the_one_in_use(self):
        token = self.login()
        self.assertEqual(self.send("planted", token, path="/logout").status_code, 200)
        self.assertEqual(self.get(cookie=token).status_code, 401)


class Blocked(PanelTest):
    """An address refused after too many failed logins: a session still gets in, the password is not checked."""

    def test_a_session_gets_in(self):
        token = self.login()
        self.block()
        with mock.patch.object(HtPasswdAuth, "check_basic_auth", wraps=swizzin.htpasswd.check_basic_auth) as check:
            self.assertEqual(self.get(cookie=token).status_code, 200)
            # its own account named by the Basic login, even with a wrong password: not checked
            self.assertEqual(self.get(user="tester", password="anything", cookie=token).status_code, 200)
            self.assertEqual(self.get(user="tester", cookie=token).status_code, 200)
        check.assert_not_called()
        self.assertTrue(self.limit.retry_after(CLIENT))  # still refused for the others

    def test_nothing_else_does(self):
        token = self.login()
        self.block()
        with mock.patch.object(HtPasswdAuth, "check_basic_auth", wraps=swizzin.htpasswd.check_basic_auth) as check:
            for kwargs in ({"user": "tester"}, {}, {"cookie": "forged"}, {"user": "friend", "cookie": token}):
                with self.subTest(**kwargs):
                    r = self.get(**kwargs)
                    self.assertEqual(r.status_code, 429)
                    self.assertEqual(r.headers["Retry-After"], "900")
        check.assert_not_called()
        self.assertEqual(self.failures(), [("tester", 5)])


class SignIns(PanelTest):
    def test_a_session_is_a_sign_in(self):
        token = self.login()
        self.get(cookie=token, client=OTHER)
        self.assertEqual([(r["user"], r["address"]) for r in self.history.recent(None)["signins"]][::-1],
                         [("tester", CLIENT), ("tester", OTHER)])

    def test_through_the_same_call_as_the_password(self):
        token = self.login()
        seen = mock.Mock()
        with mock.patch.object(swizzin.htpasswd, "signin_history", seen):
            self.get(cookie=token)
        seen.checked.assert_called_once_with("tester", CLIENT, True, 0)


class ForNginx(PanelTest):
    """GET /auth/session, nginx's auth_request before each request to ruTorrent."""

    def check(self, **kwargs):
        r = self.get("/auth/session", **kwargs)
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertEqual(r.get_data(), b"")
        self.assertNotIn("Location", r.headers)
        return r

    def test_204_with_the_cookie(self):
        token = self.login()
        r = self.check(cookie=token)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers["X-Panel-User"], "tester")
        self.assertNotIn("Set-Cookie", r.headers)

    def test_204_and_the_cookie_with_the_password(self):
        r = self.check(user="tester", headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(r.status_code, 204)
        token, attributes = set_cookies(r)[COOKIE]
        self.assertEqual((attributes["path"], attributes["samesite"]), ("/", "Strict"))
        self.assertIs(attributes["secure"], True)
        self.assertEqual(self.check(cookie=token).status_code, 204)
        self.assertEqual(self.get(cookie=token).status_code, 200)  # the panel too

    def test_401_asks_for_the_password(self):
        for kwargs in ({}, {"user": "tester", "password": "wrong"}, {"cookie": "forged"}, {"user": "ghost"}):
            with self.subTest(**kwargs):
                r = self.check(**kwargs)
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.headers["WWW-Authenticate"], 'basic realm="%s"' %
                                 swizzin.app.config["FLASK_AUTH_REALM"])
                self.assertNotIn("Set-Cookie", r.headers)

    def test_never_a_redirect(self):
        """With FORMS_LOGIN, the panel's 401 handler redirects to /login: nginx would take it for an error."""
        for forms in (True, False):
            for headers in ({}, {"X-Requested-With": ""}, {"Referer": "http://localhost/login"},
                            {"Accept": "text/html"}):
                with self.subTest(forms=forms, headers=headers), \
                        mock.patch.dict(swizzin.app.config, {"FORMS_LOGIN": forms}):
                    self.assertEqual(self.check(headers=headers).status_code, 401)
        self.assertEqual(self.client.get("/").status_code, 302)  # the pages do redirect (FORMS_LOGIN by default)

    def test_403_when_the_address_is_refused(self):
        self.block()
        r = self.check(user="tester")
        self.assertEqual(r.status_code, 403)  # nginx turns a 429 into an error 500
        self.assertEqual(r.headers["Retry-After"], "900")
        self.assertNotIn("WWW-Authenticate", r.headers)

    def test_not_limited(self):
        """ruTorrent asks every few seconds; Flask-Limiter caps the requests without a login at 5 a minute."""
        token = self.login()
        with mock.patch.object(swizzin.limiter, "enabled", True):
            swizzin.limiter.reset()
            for _ in range(20):
                self.assertEqual(self.check().status_code, 401)
                self.assertEqual(self.check(cookie=token).status_code, 204)
            for _ in range(20):  # nor the pages read with the cookie alone
                self.assertEqual(self.get(cookie=token).status_code, 200)
            for _ in range(5):
                self.get()
            self.assertEqual(self.get().status_code, 429)  # requests without anything are still limited
            swizzin.limiter.reset()


class LoginForm(PanelTest):
    """templates/login.html: static/js/httpauth.js sends the password with an XMLHttpRequest to the dashboard, then
    goes there; the browser must get the cookie from that request and need nothing else afterwards."""

    def dashboard(self, client, headers):
        real_isfile = os.path.isfile
        with mock.patch.object(swizzin, "get_mounts", return_value=["/"]), \
                mock.patch.object(swizzin, "generate_page_list", return_value=PAGES), \
                mock.patch.object(swizzin.os.path, "isfile",
                                  side_effect=lambda p: False if p.startswith("/install/") else real_isfile(p)):
            return client.get("/", headers=headers, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def test_the_cookie_after_the_form(self):
        browser = swizzin.app.test_client()  # keeps its cookies, as a browser does
        self.assertEqual(browser.get("/").status_code, 302)  # to /login
        r = self.dashboard(browser, {"Authorization": basic("tester", "right"), "X-Requested-With": "XMLHttpRequest",
                                     "X-Forwarded-For": CLIENT})
        self.assertEqual(r.status_code, 200)
        self.assertIn(COOKIE, set_cookies(r))
        r = self.dashboard(browser, {"X-Forwarded-For": CLIENT})  # document.location = url: no password sent
        self.assertEqual(r.status_code, 200)
        self.assertIn("tester - swizzin dashboard", r.get_data(as_text=True))
        self.assertEqual(self.dashboard(browser, {}).status_code, 200)  # later, after Safari forgot the password

    def test_the_form_is_unchanged(self):
        with open(os.path.join(ROOT, "static", "js", "httpauth.js"), encoding="utf-8") as f:
            script = f.read()
        self.assertIn('http.open("get", url, false, username, password);', script)  # same origin: cookies kept


class Logout(PanelTest):
    def test_it_ends_the_session(self):
        token = self.login()
        other = self.login()  # another browser of the same account
        r = self.get("/logout", cookie=token)
        self.assertEqual(r.status_code, 200)
        self.assertIn("You have been logged out.", r.get_data(as_text=True))
        value, attributes = set_cookies(r)[COOKIE]
        self.assertEqual(value, "")
        self.assertEqual(attributes["max-age"], "0")
        self.assertEqual((attributes["path"], attributes["samesite"], attributes["httponly"]), ("/", "Strict", True))
        self.assertEqual(self.get(cookie=token).status_code, 401)  # revoked on the server: a copy of it is no use
        self.assertEqual(self.get(cookie=other).status_code, 200)

    def test_with_the_password_no_new_session(self):
        token = self.login()
        r = self.get("/logout", user="tester", cookie=token)
        self.assertEqual(set_cookies(r)[COOKIE][0], "")
        self.assertEqual(self.store.sessions, {})
        r = self.get("/logout", user="tester")
        self.assertEqual(set_cookies(r)[COOKIE][0], "")
        self.assertEqual(self.store.sessions, {})


class Websocket(PanelTest):
    def connect(self, cookie=None, headers=None):
        browser = swizzin.app.test_client()
        if cookie is not None:
            browser.set_cookie(COOKIE, cookie)
        # pretend the background threads already run, so that connecting does not start them
        with mock.patch.object(swizzin, "thread", object()), mock.patch.object(swizzin, "thread2", object()), \
                mock.patch.object(swizzin, "thread3", object()):
            tab = swizzin.socketio.test_client(swizzin.app, namespace="/websocket", flask_test_client=browser,
                                               headers={"X-Forwarded-For": CLIENT, **(headers or {})})
        connected = tab.is_connected("/websocket")
        if connected:
            tab.disconnect(namespace="/websocket")
        return connected

    def test_the_cookie_alone(self):
        token = self.login()
        self.assertTrue(self.connect(token))
        self.assertFalse(self.connect())
        self.assertFalse(self.connect("forged"))
        self.assertEqual(self.failures(), [])

    def test_no_session_started_by_a_websocket(self):
        """Its answer cannot carry a cookie: a right password there starts no session."""
        self.assertTrue(self.connect(headers={"Authorization": basic("tester", "right")}))
        self.assertEqual(self.store.sessions, {})


class NoSessions(PanelTest):
    """SESSION_DAYS = 0: the panel answers as before, the cookie ignored and never set."""

    def test_register_wires_nothing(self):
        app = flask.Flask("test")
        app.config.update(SESSION_DAYS=0, FLASK_HTPASSWD_PATH=HTPASSWD)
        auth = HtPasswdAuth(app)
        found = sessions.register(app, auth)
        self.assertIsNone(auth.sessions)
        self.assertEqual(found.days, 0)
        self.assertIn("sessions.check", app.view_functions)  # /auth/session still answers nginx
        app = flask.Flask("test2")
        app.config.update(SESSION_DAYS=7, SESSION_MAX=3, FLASK_HTPASSWD_PATH=HTPASSWD)
        auth = HtPasswdAuth(app)
        self.assertIs(sessions.register(app, auth), auth.sessions)
        self.assertEqual((auth.sessions.days, auth.sessions.most), (7, 3))

    def test_as_before(self):
        token = self.login()
        with mock.patch.object(swizzin.htpasswd, "sessions", None):
            for kwargs, status in (({"user": "tester"}, 200), ({"cookie": token}, 401),
                                   ({"user": "tester", "cookie": token}, 200)):
                with self.subTest(**kwargs):
                    r = self.get(**kwargs)
                    self.assertEqual(r.status_code, status)
                    self.assertNotIn("Set-Cookie", r.headers)
            r = self.get("/logout", user="tester", cookie=token)
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("Set-Cookie", r.headers)
            r = self.get("/auth/session", user="tester")
            self.assertEqual(r.status_code, 204)
            self.assertNotIn("Set-Cookie", r.headers)
            self.assertEqual(self.get("/auth/session", cookie=token).status_code, 401)
            self.block()
            self.assertEqual(self.get(cookie=token).status_code, 429)
            self.assertEqual(self.get("/auth/session", cookie=token).status_code, 403)

    def test_the_cookie_is_never_read(self):
        with mock.patch.object(swizzin.htpasswd, "sessions", None), \
                mock.patch.object(sessions.Sessions, "user") as read, \
                mock.patch.object(sessions.Sessions, "create") as create:
            self.assertEqual(self.get(cookie="x").status_code, 401)
            self.assertEqual(self.get(user="tester", cookie="x").status_code, 200)
            self.assertEqual(self.get("/auth/session", user="tester", cookie="x").status_code, 204)
        read.assert_not_called()
        create.assert_not_called()


class Hygiene(unittest.TestCase):
    def test_importing_the_panel_writes_no_file(self):
        """The requests of these tests were kept in memory only: no sessions.json next to swizzin.cfg."""
        if not LEFT_BEFORE:
            self.assertFalse(os.path.exists(os.path.join(ROOT, "sessions.json")))
        self.assertIsNone(swizzin.session_store.file)

    def test_the_panel_names_its_file_only_when_it_serves(self):
        with open(os.path.join(ROOT, "swizzin.py"), encoding="utf-8") as f:
            source = f.read()
        main = source[source.index("if __name__ == '__main__':"):]
        self.assertIn("session_store.keep_in(os.path.join(app.root_path, sessions.FILE))", main)
        self.assertLess(main.index("session_store.keep_in"), main.index("socketio.run"))
        self.assertEqual(sessions.FILE, "sessions.json")

    def test_on_by_default(self):
        self.assertEqual((swizzin.app.config["SESSION_DAYS"], swizzin.app.config["SESSION_MAX"]), (30, 20))
        self.assertIs(swizzin.htpasswd.sessions, swizzin.session_store)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        os.remove(os.path.join(ROOT, "swizzin.cfg"))
