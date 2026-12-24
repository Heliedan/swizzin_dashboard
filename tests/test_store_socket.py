"""Installing from the App Store page: the panel's /store namespace, relaying to the real helper (fake box).

Run from the repository root: python tests/test_store_socket.py
(throwaway htpasswd file, helper without root on temporary folders: nothing is installed)."""
import base64
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.chdir(ROOT)

_tmp = tempfile.mkdtemp()
from passlib.apache import HtpasswdFile  # noqa: E402
_ht = HtpasswdFile(os.path.join(_tmp, "htpasswd"), new=True)
_ht.set_password("tester", "tester")
_ht.set_password("other", "other")
_ht.save()
with open(os.path.join(ROOT, "swizzin.cfg"), "w") as f:
    f.write(f"FLASK_HTPASSWD_PATH = '{_tmp}/htpasswd'\nADMIN_USER = 'tester'\nAPP_STORE = True\n")

import swizzin  # noqa: E402  (first: it runs eventlet.monkey_patch())
import eventlet  # noqa: E402
from unittest import mock  # noqa: E402
from core.htpasswd import FailedLogins  # noqa: E402
from test_store_helper import Helper  # noqa: E402
from test_store_install import fake_installers  # noqa: E402


def auth(user):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{user}".encode()).decode()}


class StoreSocket(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.helper = Helper(self.base, extra=fake_installers(self.base))
        swizzin.app.config["STORE_SOCKET"] = self.helper.path
        swizzin.htpasswd.failed_logins = FailedLogins(5, 600, 900)
        # Without cookies: each request carries only what the test gives it, as before the sessions (a right
        # password would hand out a session cookie, which tests/test_sessions_page.py tests).
        self.client = swizzin.app.test_client(use_cookies=False)
        self.tabs = []
        self.pending = {}
        # pretend the dashboard's background threads already run: connecting must not start them
        self.saved = swizzin.thread, swizzin.thread2, swizzin.thread3
        swizzin.thread = swizzin.thread2 = swizzin.thread3 = object()

    def tearDown(self):
        for tab in self.tabs:
            if tab.is_connected("/store"):
                tab.disconnect(namespace="/store")
        eventlet.sleep(0.1)
        swizzin.thread, swizzin.thread2, swizzin.thread3 = self.saved
        self.helper.stop()
        shutil.rmtree(self.base, ignore_errors=True)

    def token(self, user="tester"):
        return self.client.get("/store/token", headers=auth(user)).get_json()["token"]

    def tab(self, user="tester", token=None, headers=None, namespace="/store"):
        tab = swizzin.socketio.test_client(swizzin.app, namespace=namespace, flask_test_client=self.client,
                                           headers={**(auth(user) if user else {}), **(headers or {})},
                                           auth={"token": self.token() if token is None else token} if namespace == "/store" else None)
        self.tabs.append(tab)
        return tab

    def wait(self, tab, test, timeout=15):
        """Helper messages relayed to this tab, until one passes `test`; returns (that one, all seen).
        Messages received after it in the same batch are kept for the next wait."""
        pending = self.pending.setdefault(id(tab), [])
        end, seen = time.time() + timeout, []
        while True:
            pending += [e["args"][0] for e in tab.get_received("/store") if e["name"] == "helper"]
            while pending:
                msg = pending.pop(0)
                seen.append(msg)
                if test(msg):
                    return msg, seen
            if time.time() > end:
                raise AssertionError("timed out, seen: {}".format(seen))
            eventlet.sleep(0.05)

    def output(self, seen):
        return "".join(m.get("output", "") for m in seen)

    def test_token_for_the_admin_only(self):
        r = self.client.get("/store/token", headers=auth("tester"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertTrue(r.get_json()["token"])
        self.assertEqual(self.client.get("/store/token", headers=auth("other")).status_code, 403)
        self.assertNotEqual(self.client.get("/store/token").status_code, 200)

    def test_connection_needs_the_admin_and_the_page_token(self):
        self.assertTrue(self.tab().is_connected("/store"))
        self.assertTrue(self.tab(headers={"Sec-Fetch-Site": "same-origin"}).is_connected("/store"))
        self.assertFalse(self.tab(token="guess").is_connected("/store"))
        self.assertFalse(self.tab(user="other", token=self.token()).is_connected("/store"))
        self.assertFalse(self.tab(headers={"Sec-Fetch-Site": "cross-site"}).is_connected("/store"))
        self.assertFalse(self.tab(headers={"Sec-Fetch-Site": "same-site"}).is_connected("/store"))

    def test_the_admin_s_session_cookie_works_too(self):
        """Once the password was typed, the session cookie alone opens the page's token and the namespace (Safari on an
        iPad forgets the password when it sleeps); another account's session does not."""
        browser = swizzin.app.test_client()  # keeps its cookies, as a browser does
        self.assertIn("swizzin_session=", browser.get("/store/token", headers=auth("tester")).headers["Set-Cookie"])
        r = browser.get("/store/token")
        self.assertEqual(r.status_code, 200)
        tab = swizzin.socketio.test_client(swizzin.app, namespace="/store", flask_test_client=browser,
                                           auth={"token": r.get_json()["token"]})
        self.tabs.append(tab)
        self.assertTrue(tab.is_connected("/store"))
        other = swizzin.app.test_client()
        self.assertEqual(other.get("/store/token", headers=auth("other")).status_code, 403)
        self.assertIsNone(other.get_cookie("swizzin_session"))  # no session from an answer that refuses
        other.get("/stats/loadavg", headers=auth("other"))
        self.assertIsNotNone(other.get_cookie("swizzin_session"))
        self.assertEqual(other.get("/store/token").status_code, 403)
        tab = swizzin.socketio.test_client(swizzin.app, namespace="/store", flask_test_client=other,
                                           auth={"token": r.get_json()["token"]})
        self.tabs.append(tab)
        self.assertFalse(tab.is_connected("/store"))

    def session_tab(self, headers=None):
        """A tab of a browser that typed the password once, then sends its session cookie alone (headers: more)."""
        browser = swizzin.app.test_client()  # keeps its cookies, as a browser does
        browser.get("/store/token", headers=auth("tester"))
        self.assertIsNotNone(browser.get_cookie("swizzin_session"))
        token = browser.get("/store/token").get_json()["token"]  # the cookie alone
        tab = swizzin.socketio.test_client(swizzin.app, namespace="/store", flask_test_client=browser,
                                           headers=headers or {}, auth={"token": token})
        self.tabs.append(tab)
        self.assertTrue(tab.is_connected("/store"))
        return browser, tab

    def test_with_the_session_alone_the_password_is_always_asked(self):
        """STORE_ASK_PASSWORD = False spares a browser that sent the password, never one logged in with the session
        cookie alone: a cookie that lasts for days must never be enough to run box install as root."""
        swizzin.app.config["STORE_ASK_PASSWORD"] = False
        try:
            browser, tab = self.session_tab()  # the page shows the password fields too: tests/test_store.py
            tab.emit("install", {"app": "sonarr", "rows": 24, "cols": 80}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
            tab.emit("attach", {"take": True}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
            self.assertEqual(swizzin.app.extensions["store"]["links"], {})  # nothing reached the helper
            tab.emit("install", {"app": "sonarr", "password": "tester", "rows": 24, "cols": 80}, namespace="/store")
            started, _ = self.wait(tab, lambda m: "started" in m or "error" in m)
            self.assertTrue(started["ok"], started)
            self.wait(tab, lambda m: "Continue?" in m.get("output", ""))
            _, second = self.session_tab()  # another tab of that browser, to take control
            second.emit("attach", {"take": True}, namespace="/store")
            self.assertEqual(self.wait(second, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
            second.emit("attach", {"take": True, "password": "tester"}, namespace="/store")
            taken, _ = self.wait(second, lambda m: "attached" in m)
            self.assertTrue(taken["controller"])
            second.emit("input", {"data": "y\r"}, namespace="/store")
            self.assertEqual(self.wait(second, lambda m: "done" in m)[0]["done"]["result"], "installed")
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]

    def test_the_login_of_the_connection_counts(self):
        """Each connection is judged when it opens (its events carry the request of its connect; a reconnection is a
        new one, judged again): with the password, as before; with the cookie alone, asked."""
        swizzin.app.config["STORE_ASK_PASSWORD"] = False
        try:
            browser, by_cookie = self.session_tab()
            by_password = swizzin.socketio.test_client(  # the same browser, its password sent again with the cookie
                swizzin.app, namespace="/store", flask_test_client=browser, headers=auth("tester"),
                auth={"token": browser.get("/store/token").get_json()["token"]})
            self.tabs.append(by_password)
            logins = swizzin.app.extensions["store"]["logins"]
            self.assertEqual(sorted(logins.values()), [("tester", False), ("tester", True)])
            by_cookie.emit("attach", {"take": True}, namespace="/store")
            self.assertEqual(self.wait(by_cookie, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
            by_password.emit("attach", {"take": True}, namespace="/store")
            self.assertEqual(self.wait(by_password, lambda m: "error" in m or "attached" in m)[0],
                             {"ok": False, "error": "no-job"})  # it got through to the helper: no password asked
            by_cookie.disconnect(namespace="/store")
            by_password.disconnect(namespace="/store")
            eventlet.sleep(0.1)
            self.assertEqual(logins, {})
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]

    def test_a_connection_of_unknown_login_is_asked(self):
        """Should a connection be accepted without its login noted, it is asked, as one by the session alone."""
        swizzin.app.config["STORE_ASK_PASSWORD"] = False
        try:
            tab = self.tab()
            swizzin.app.extensions["store"]["logins"].clear()
            tab.emit("install", {"app": "sonarr"}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]

    def test_a_blocked_address_with_a_session_is_asked(self):
        """Refused after too many failed logins, an address gets in with its session only, its Basic login unchecked
        even when it names the admin: that is a login by the session alone."""
        swizzin.app.config["STORE_ASK_PASSWORD"] = False
        try:
            browser = swizzin.app.test_client()
            browser.get("/store/token", headers=auth("tester"))
            token = browser.get("/store/token").get_json()["token"]
            for i in range(5):
                swizzin.htpasswd.failed_logins.failed("127.0.0.1", ["basic", "tester", f"wrong-{i}"])
            tab = swizzin.socketio.test_client(swizzin.app, namespace="/store", flask_test_client=browser,
                                               headers={"Authorization": "Basic " + base64.b64encode(
                                                   b"tester:anything").decode()}, auth={"token": token})
            self.tabs.append(tab)
            self.assertTrue(tab.is_connected("/store"))
            tab.emit("install", {"app": "sonarr"}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]

    def test_the_journal_names_the_account(self):
        """The requester of an uninstallation, in the service's journal: the account, logged in with the password or
        with its session (it used to be "?" without a Basic login)."""
        from core.custom import store
        sent = []
        real = store.HelperLink.send
        with mock.patch.object(store.HelperLink, "send", autospec=True,
                               side_effect=lambda link, request: (sent.append(request), real(link, request))):
            for tab in (self.session_tab()[1], self.tab()):
                tab.emit("remove", {"app": "sonarr", "confirm": "sonarr", "password": "tester", "ticket": "t"},
                         namespace="/store")
                self.wait(tab, lambda m: "error" in m or "started" in m)
        self.assertEqual([r["requester"] for r in sent if r["op"] == "remove"],
                         ["tester from 127.0.0.1", "tester from 127.0.0.1"])

    def test_malformed_authorization_is_refused(self):
        """An Authorization header that is not Basic must be refused, not make the connect handler fail
        (a failing handler leaves the connection open, and its events would then be handled)."""
        for headers in ({"Authorization": "token junk"}, {"Authorization": "Bearer x"}, {"Authorization": "Basic !!!"}):
            self.assertFalse(self.tab(user=None, token="", headers=headers).is_connected("/store"), headers)
            self.assertFalse(self.tab(user=None, token=self.token(), headers=headers).is_connected("/store"), headers)
        token = self.token()
        with mock.patch.object(swizzin.htpasswd, "authenticate", side_effect=RuntimeError("check failed")):
            self.assertFalse(self.tab(token=token).is_connected("/store"))  # fail closed
        self.assertEqual(swizzin.app.extensions["store"]["authorized"], set())

    def test_events_are_handled_only_for_accepted_connections(self):
        swizzin.app.config["STORE_ASK_PASSWORD"] = False  # the worst case: installing needs no password
        try:
            tab = self.tab()
            authorized = swizzin.app.extensions["store"]["authorized"]
            self.assertEqual(len(authorized), 1)
            authorized.clear()  # as if its connect handler had not accepted it
            tab.emit("install", {"app": "sonarr"}, namespace="/store")
            tab.emit("attach", {}, namespace="/store")
            tab.emit("remove-preview", {"app": "sonarr"}, namespace="/store")
            tab.emit("remove", {"app": "sonarr", "confirm": "sonarr", "password": "tester"}, namespace="/store")
            eventlet.sleep(0.5)
            self.assertEqual([e for e in tab.get_received("/store") if e["name"] == "helper"], [])
            self.assertEqual(swizzin.app.extensions["store"]["links"], {})  # no helper connection was opened
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]

    def test_dashboard_websocket_refuses_malformed_authorization(self):
        for headers in ({"Authorization": "token junk"}, {}):
            tab = self.tab(user=None, token="", headers=headers, namespace="/websocket")
            self.assertFalse(tab.is_connected("/websocket"), headers)
        with mock.patch.object(swizzin.htpasswd, "authenticate", side_effect=RuntimeError("check failed")):
            self.assertFalse(self.tab(namespace="/websocket").is_connected("/websocket"))  # fail closed
        self.assertTrue(self.tab(namespace="/websocket").is_connected("/websocket"))

    def test_incomplete_basic_credentials_are_refused_not_an_error(self):
        with swizzin.app.test_request_context("/"):
            for user, password in ((None, None), ("tester", None), (None, "tester"), (b"tester", b"tester")):
                self.assertEqual(swizzin.htpasswd.check_basic_auth(user, password), (False, None), (user, password))
            self.assertEqual(swizzin.htpasswd.check_basic_auth("tester", "tester"), (True, "tester"))

    def test_install_and_answer_a_question(self):
        tab = self.tab()
        tab.emit("install", {"app": "sonarr", "password": "tester", "rows": 24, "cols": 80}, namespace="/store")
        started, _ = self.wait(tab, lambda m: "started" in m or "error" in m)
        self.assertTrue(started["ok"], started)
        self.assertTrue(started["control_key"])
        _, seen = self.wait(tab, lambda m: "Continue?" in m.get("output", ""))
        tab.emit("input", {"data": "y\r"}, namespace="/store")
        done, seen = self.wait(tab, lambda m: "done" in m)
        self.assertEqual((done["done"]["result"], done["done"]["test"]), ("installed", "passed"))
        self.assertIn("sonarr installed", self.output(seen))

    def test_wrong_password_installs_nothing_and_counts_as_a_failed_login(self):
        tab = self.tab()
        tab.emit("install", {"app": "sonarr", "password": "nope"}, namespace="/store")
        self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
        self.assertFalse(os.path.exists(os.path.join(self.base, "locks", ".sonarr.lock")))
        for i in range(4):  # 5 different wrong passwords in all
            tab.emit("install", {"app": "sonarr", "password": f"nope{i}"}, namespace="/store")
            self.wait(tab, lambda m: "error" in m)
        tab.emit("install", {"app": "sonarr", "password": "tester"}, namespace="/store")
        self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})

    def test_second_tab_watches_until_it_takes_control_with_the_password(self):
        first = self.tab()
        first.emit("install", {"app": "sonarr", "password": "tester"}, namespace="/store")
        self.wait(first, lambda m: "Continue?" in m.get("output", ""))
        second = self.tab()
        second.emit("attach", {}, namespace="/store")
        attached, seen = self.wait(second, lambda m: "Continue?" in self.output([m]) or "attached" in m)
        if "attached" in attached:
            self.assertFalse(attached["controller"])
            self.wait(second, lambda m: "Continue?" in m.get("output", ""))  # replayed
        second.emit("input", {"data": "y\r"}, namespace="/store")
        self.assertEqual(self.wait(second, lambda m: "error" in m)[0], {"ok": False, "error": "not-controller"})
        second.emit("attach", {"take": True, "password": "wrong"}, namespace="/store")
        self.assertEqual(self.wait(second, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
        second.emit("attach", {"take": True, "password": "tester"}, namespace="/store")
        taken, _ = self.wait(second, lambda m: "attached" in m)
        self.assertTrue(taken["controller"])
        second.emit("input", {"data": "y\r"}, namespace="/store")
        self.assertEqual(self.wait(second, lambda m: "done" in m)[0]["done"]["result"], "installed")

    def test_no_password_when_swizzin_cfg_turns_it_off(self):
        swizzin.app.config["STORE_ASK_PASSWORD"] = False
        try:
            first = self.tab()
            first.emit("install", {"app": "sonarr", "rows": 24, "cols": 80}, namespace="/store")
            started, _ = self.wait(first, lambda m: "started" in m or "error" in m)
            self.assertTrue(started["ok"], started)
            self.wait(first, lambda m: "Continue?" in m.get("output", ""))
            second = self.tab()
            second.emit("attach", {"take": True}, namespace="/store")
            taken, _ = self.wait(second, lambda m: "attached" in m)
            self.assertTrue(taken["controller"])
            second.emit("input", {"data": "y\r"}, namespace="/store")
            self.assertEqual(self.wait(second, lambda m: "done" in m)[0]["done"]["result"], "installed")
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]

    def test_only_false_turns_the_password_off(self):
        for value in (True, "False", "no", 0, None):
            swizzin.app.config["STORE_ASK_PASSWORD"] = value
            try:
                tab = self.tab()
                tab.emit("install", {"app": "sonarr"}, namespace="/store")
                self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"}, value)
                tab.emit("attach", {"take": True}, namespace="/store")
                self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"}, value)
            finally:
                del swizzin.app.config["STORE_ASK_PASSWORD"]
        self.assertFalse(os.path.exists(os.path.join(self.base, "locks", ".sonarr.lock")))

    def test_uninstalling_always_asks_for_the_password(self):
        swizzin.app.config["STORE_ASK_PASSWORD"] = False  # turns it off for installing, never for uninstalling
        try:
            tab = self.tab()
            tab.emit("remove", {"app": "sonarr", "confirm": "sonarr", "ticket": "x"}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
            tab.emit("remove", {"app": "sonarr", "confirm": "sonarr", "password": "wrong"}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "password"})
        finally:
            del swizzin.app.config["STORE_ASK_PASSWORD"]
        self.assertEqual(swizzin.app.extensions["store"]["links"], {})  # nothing reached the helper

    def test_uninstalling_needs_the_apps_name_typed_in(self):
        tab = self.tab()
        for confirm in ("", "sonar", "radarr", None, 5):
            tab.emit("remove", {"app": "sonarr", "confirm": confirm, "password": "tester"}, namespace="/store")
            self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "confirm-mismatch"},
                             confirm)
        self.assertEqual(swizzin.app.extensions["store"]["links"], {})

    def test_uninstall_requests_reach_the_helper(self):
        tab = self.tab()
        tab.emit("remove-preview", {"app": "sonarr"}, namespace="/store")
        # Sonarr is not uninstalled from the App Store (its removal never stops it): the helper says so
        self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "not-removable"})
        tab.emit("remove", {"app": "sonarr", "confirm": " Sonarr ", "password": "tester", "ticket": "t"},
                 namespace="/store")
        self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "not-removable"})

    def test_closing_the_tab_closes_its_helper_connection(self):
        tab = self.tab()
        tab.emit("attach", {}, namespace="/store")
        self.wait(tab, lambda m: "error" in m or "attached" in m)  # no job yet: "no-job"
        links = swizzin.app.extensions["store"]["links"]
        self.assertEqual(len(links), 1)
        tab.disconnect(namespace="/store")
        eventlet.sleep(0.1)
        self.assertEqual(links, {})

    def test_helper_not_running(self):
        swizzin.app.config["STORE_SOCKET"] = os.path.join(self.base, "missing.sock")
        tab = self.tab()
        tab.emit("install", {"app": "sonarr", "password": "tester"}, namespace="/store")
        self.assertEqual(self.wait(tab, lambda m: "error" in m)[0], {"ok": False, "error": "unavailable"})


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        os.remove(os.path.join(ROOT, "swizzin.cfg"))
