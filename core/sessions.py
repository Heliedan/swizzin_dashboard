"""Sessions of the panel: a cookie that keeps a browser signed in, so that the password is not asked again each time
the browser forgets it (Safari on an iPad forgets the Basic login whenever it sleeps). See "Keeping ruTorrent signed
in" in the README.

The password stays: a session starts only after a request whose Basic login is right, and the answer to that request
sets the cookie swizzin_session (Path=/, so that ruTorrent, served by the same site, gets it too; HttpOnly;
SameSite=Strict, so that no other site makes the browser send it, not even with a link, such as one to ruTorrent's
addtorrent.php with a magnet; Secure when the request came in HTTPS; Max-Age: the days left). When a request carries
several cookies of that name (another app of the same site may set one), the first valid one counts, among the first
few. The cookie holds a random token
(secrets.token_urlsafe(32), 256 bits); the panel keeps only its SHA-256, with the account, when the session started and
when it ends (SESSION_DAYS later, whatever is done meanwhile), and a check of the account's password: an HMAC, keyed
with the token, of the account's hash in the htpasswd file. When the password changes, or the account goes, the
session no longer matches and is removed; whoever reads the file without the cookie can test no password with it.
core/htpasswd.py accepts a valid session as a login (see HtPasswdAuth.authenticate for the order of the checks);
/logout revokes the session of the request and expires its cookie.

The sessions live in memory, and in sessions.json next to swizzin.cfg (core/statefile.py: readable by the panel's
account only), so that they survive a restart of the panel. Only the sessions a browser has sent back are on disk: a
client that ignores cookies (a script, an app with the password) gets a new session at each request, kept in memory
until its first use, so that it never makes the panel write its disk. The file is written when a session is used for
the first time, and when one that was used ends (logout, expired, password changed, pushed out by a newer one): never
for a request that only shows a cookie. SESSION_MAX sessions per account at most (20): a new one pushes out the oldest
one never used, or else the oldest. Only the panel that serves (python swizzin.py) keeps them on disk: imported, as
the tests do, in memory only.

SESSION_DAYS = 0 in swizzin.cfg: no session at all, the panel answers as before (the cookie is ignored and never set)
and the file is removed. GET /auth/session answers nginx's auth_request in both cases."""
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time

import flask

from core import statefile
from core.htpasswd import COOKIE, COOKIES_READ  # swizzin_session, and how many of them are read

FILE = "sessions.json"  # in the panel's folder, next to swizzin.cfg
DAYS, MAX_DAYS = 30, 365  # SESSION_DAYS: its default, and the most it may say
MOST, MAX_MOST = 20, 1000  # SESSION_MAX: its default, and the most it may say
DAY = 86400
HEX64 = re.compile(r"[0-9a-f]{64}")

log = logging.getLogger(__name__)


def settings(config, logger=log):
    """(SESSION_DAYS, SESSION_MAX) from swizzin.cfg. An invalid value falls back to its default, with a warning in the
    log: a badly written setting must not stop the panel."""
    found = []
    for name, default, low, high in (("SESSION_DAYS", DAYS, 0, MAX_DAYS), ("SESSION_MAX", MOST, 1, MAX_MOST)):
        value = config.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            logger.warning("swizzin.cfg: %s = %r is invalid (expected: %d to %d), %d used instead",
                           name, value, low, high, default)
            value = default
        found.append(value)
    return tuple(found)


def _key(token):
    """What the panel keeps of a token: its SHA-256. None for what cannot be a token of the panel."""
    if not isinstance(token, str) or not 0 < len(token) <= 128 or not token.isascii():
        return None
    return hashlib.sha256(token.encode()).hexdigest()


def _check(token, user, password_hash):
    """The account's password as the session knows it: only the token's holder can compute it."""
    return hmac.new(token.encode(), user.encode() + b"\0" + password_hash, hashlib.sha256).hexdigest()


def _time(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class Sessions:
    """The sessions of the panel: in memory, and in a file once keep_in() names one."""

    def __init__(self, days=DAYS, most=MOST, logger=log):
        self.days = days
        self.most = most
        self.logger = logger
        self.clock = time.time
        self.lock = threading.Lock()  # green under eventlet (swizzin.py patches threading)
        self.file = None  # a statefile.StateFile once keep_in() names one; None: in memory only
        self.sessions = {}  # SHA-256 of the token -> {"user", "created", "expires", "check", "used"}
        self.problem = None  # the last error logged, so that it is logged once

    def keep_in(self, path):
        """Keep the sessions in the file `path` from now on, and read the ones it holds (ended, or that cannot be read,
        are left out, and the file is written again without them). The panel calls it once it serves, never when it is
        imported. With 0 days, nothing is kept: a file left by an earlier setting is removed (its sessions end)."""
        with self.lock:
            if not self.days:
                try:
                    os.remove(path)
                    self.logger.warning("Panel sessions: SESSION_DAYS = 0, %s removed (no session)", path)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    self.logger.warning("Panel sessions: %s could not be removed (%s)", path, e)
                return
            self.file = statefile.StateFile(path)
            data = self.file.load(self.logger, "the sessions start empty")
            now = self._now()
            rows = data.get("sessions")
            rows = rows if isinstance(rows, dict) else {}
            for key, row in rows.items():
                if not isinstance(key, str) or not HEX64.fullmatch(key) or not isinstance(row, dict):
                    continue
                user, created, expires, check = row.get("user"), _time(row.get("created")), \
                    _time(row.get("expires")), row.get("check")
                if not isinstance(user, str) or not 0 < len(user) <= 255 or created is None or expires is None or \
                        not isinstance(check, str) or not HEX64.fullmatch(check):
                    continue
                expires = min(expires, created + self.days * DAY)  # a shorter SESSION_DAYS applies to them too
                if expires > now:
                    self.sessions.setdefault(key, {"user": user, "created": created, "expires": expires,
                                                   "check": check, "used": True})
            for user in {row["user"] for row in self.sessions.values()}:
                self._limit(user)
            if data and (data.get("version") != 1 or self._on_disk() != rows):
                self._write()

    def create(self, user, password_hash):
        """A new session of `user`, whose hash in the htpasswd file is `password_hash`: (token, seconds it lasts), or
        None when the account has no password. In memory until a browser sends it back."""
        if not self.days or not isinstance(user, str) or not user or not isinstance(password_hash, bytes):
            return None
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = self._now()
            ended = [key for key, row in self.sessions.items() if row["expires"] <= now]
            changed = self._drop(ended)
            self.sessions[_key(token)] = {"user": user, "created": now, "expires": now + self.days * DAY,
                                          "check": _check(token, user, password_hash), "used": False}
            changed = self._limit(user, keep=_key(token)) or changed
            if changed:
                self._write()
        return token, self.days * DAY

    def user(self, token, password_of):
        """The account of the session `token`, or None (unknown, ended, revoked, or its account's password changed
        since: such a session is removed). `password_of(user)`: the account's hash in the htpasswd file, None when it
        is not an account. Never writes for a session already used: an open page sends its cookie every few seconds."""
        key = _key(token)
        if key is None:
            return None
        with self.lock:
            row = self.sessions.get(key)
            if row is None:
                return None
            current = password_of(row["user"]) if row["expires"] > self._now() else None
            if not isinstance(current, bytes) or \
                    not hmac.compare_digest(row["check"], _check(token, row["user"], current)):
                if self._drop([key]):
                    self._write()
                return None
            if not row["used"]:  # its first use: from now on it survives a restart of the panel
                row["used"] = True
                self._write()
            return row["user"]

    def revoke(self, token):
        """End the session `token` (logout). True when there was one."""
        key = _key(token)
        with self.lock:
            if key not in self.sessions:
                return False
            if self._drop([key]):
                self._write()
            return True

    def sign_out(self, response):
        """/logout: the session of this request ends, and `response` expires its cookie. Nothing with SESSION_DAYS = 0,
        which never sets a cookie."""
        if not self.days:
            return
        flask.g.pop("session_for", None)  # a logout made with the password must not start a new session either
        for token in flask.request.cookies.getlist(COOKIE)[:COOKIES_READ]:  # the one in use, whichever it is
            self.revoke(token)
        response.delete_cookie(COOKIE, path="/", secure=flask.request.is_secure, httponly=True, samesite="Strict")

    # Under the lock.
    def _now(self):
        return int(self.clock())

    def _drop(self, keys):
        """Remove these sessions. True when one of them was on disk (the file must be written again)."""
        on_disk = False
        for key in keys:
            row = self.sessions.pop(key, None)
            on_disk = on_disk or bool(row and row["used"])
        return on_disk

    def _limit(self, user, keep=None):
        """At most `most` sessions of `user`: the oldest never used go first, then the oldest. True when one that was on
        disk went."""
        mine = [key for key, row in self.sessions.items() if row["user"] == user and key != keep]
        extra = len(mine) + (keep is not None) - self.most
        if extra <= 0:
            return False
        mine.sort(key=lambda k: (self.sessions[k]["used"], self.sessions[k]["created"]))
        return self._drop(mine[:extra])

    def _on_disk(self):
        return {key: {k: row[k] for k in ("user", "created", "expires", "check")}
                for key, row in self.sessions.items() if row["used"]}

    def _write(self):
        if self.file is None:
            return
        try:
            self.file.write({"version": 1, "sessions": self._on_disk()})
        except OSError as e:  # kept in memory, and written with the next change
            self._log("Panel sessions: %s could not be written (%s)", self.file.path, e.strerror or e)

    def _log(self, message, *args):
        text = message % args
        if text != self.problem:
            self.problem = text
            self.logger.warning(text)


def register(app, htpasswd):
    """Make the sessions of this panel, tell core/htpasswd.py to accept them (unless SESSION_DAYS = 0), set the cookie
    of a new session on the answer that started it, and add GET /auth/session. Returns the sessions: swizzin.py names
    their file once the panel serves (Sessions.keep_in), and its /logout calls htpasswd.sessions.sign_out. Reads and
    writes no file."""
    days, most = settings(app.config, app.logger)
    sessions = Sessions(days, most, app.logger)
    bp = flask.Blueprint("sessions", __name__)

    @bp.route("/auth/session")
    def check():
        """For nginx's auth_request, before each request to ruTorrent: 204 when the client is logged in (with the cookie
        of a new session after a right password), 401 asking for the password, 403 when the address is refused after
        too many failed logins (nginx would turn a 429 into an error 500). Built here, never through abort(401): with
        FORMS_LOGIN, swizzin.py would redirect to /login, and nginx takes a redirect for an error."""
        is_valid, user = htpasswd.authenticate()
        retry_after = flask.g.get("login_retry_after")
        if is_valid:
            response = flask.Response(status=204)
            response.headers["X-Panel-User"] = user  # for nginx ($remote_user is empty with the cookie alone)
        elif retry_after:
            response = flask.Response(status=403)
            response.headers["Retry-After"] = str(retry_after)
        else:
            response = flask.Response(status=401)
            response.headers["WWW-Authenticate"] = 'basic realm="{0}"'.format(app.config["FLASK_AUTH_REALM"])
        response.headers["Cache-Control"] = "no-store"
        return response

    app.register_blueprint(bp)

    @app.after_request
    def hand_out(response):
        """The cookie of the session that authenticate() asked for (a right password, without a session of that
        account), on a successful answer only."""
        user, store = flask.g.pop("session_for", None), htpasswd.sessions
        if user is None or store is None or response.status_code >= 400:
            return response
        try:
            made = store.create(user, htpasswd.users.get_hash(user))
        except Exception:  # pylint: disable=broad-except
            app.logger.exception("Panel sessions: no session could be started")  # the password goes on working
            made = None
        if made:
            token, seconds = made
            response.set_cookie(COOKIE, token, max_age=seconds, path="/", secure=flask.request.is_secure,
                                httponly=True, samesite="Strict")
        return response

    if days:
        htpasswd.sessions = sessions
    app.extensions["sessions"] = sessions
    return sessions
