#!/usr/bin/env python
#Prep the websockets with eventlet workers
import eventlet
eventlet.monkey_patch()

import flask
from core.htpasswd import HtPasswdAuth
from core.middleware import PrefixMiddleware
from flask_socketio import SocketIO, emit
from threading import Thread, Lock
from packaging import version
import os
import core.config
import requests
import time
from werkzeug.middleware.proxy_fix import ProxyFix
import logging

logging.basicConfig(level=logging.WARN)

async_mode = None

#Prep flask
app = flask.Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app)

#Config the app
app.config.from_object('core.config.Config')
app.config.from_pyfile('swizzin.cfg', silent=True)
admin_user = app.config['ADMIN_USER']
htpasswd = HtPasswdAuth(app)

#Config the base url
if app.config['URLBASE'] == "/":
    app.config['URLBASE'] = ""

app.wsgi_app = PrefixMiddleware(app.wsgi_app, prefix=app.config['URLBASE'])
socketio = SocketIO(app,  path='{}/socket.io'.format(app.config['URLBASE']), async_mode=async_mode)

#Config rate limiting
def check_authorization():
    # nginx asks /auth/session before each request to ruTorrent (core/sessions.py): its failed logins are counted by
    # the login protection, and a limit here would turn into errors 500 in ruTorrent.
    if flask.request.endpoint == "sessions.check":
        return True
    if htpasswd.session_user():  # an open page that keeps its session cookie, without the password
        return True
    if flask.request.authorization:
        try:
            authreq = flask.request.authorization.username 
            return True
        except:
            return False
    else:
        return False


if app.config['RATELIMIT_ENABLED'] == True:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    limiter = Limiter(
        get_remote_address,
        app=app,
        default_limits=[app.config['RATELIMIT_DEFAULT']],
        default_limits_exempt_when=check_authorization,
        default_limits_per_method=True
    )

from core.util import *
from core.custom.live_stats import live_stats, read_thresholds, alert_level, mount_devices, mounts_read_apart, PROBE  # live CPU/RAM/disk cards (see LIVE-CARDS in the README)
from core import layouts, overview_blocks
try:  # App Store page (core/custom/store, see the README): a problem there must not stop the panel
    from core.custom import store as app_store
    app_store.register(app, socketio, htpasswd)
except Exception:
    app.config["APP_STORE"] = False
    app.logger.exception("App Store disabled: it could not be loaded")
try:  # Logs buttons of Service Info (core/service_logs.py, see the README): a problem there must not stop the panel
    from core import service_logs
    service_logs.register(app, htpasswd)
except Exception:
    app.config["SERVICE_LOGS"] = False
    app.logger.exception("Service logs disabled: they could not be loaded")
try:  # Panel sign-ins, for the admin's Overview (core/signins.py, see the README): must not stop the panel either
    from core import signins
    signin_history = signins.register(app, htpasswd)
except Exception:
    signin_history, app.config["SIGNINS_CARD"] = None, False
    app.logger.exception("Panel sign-ins disabled: they could not be loaded")
try:  # Sessions: a cookie keeps a browser signed in (core/sessions.py, see the README); else the password alone
    from core import sessions
    session_store = sessions.register(app, htpasswd)
except Exception:
    session_store, htpasswd.sessions = None, None
    app.logger.exception("Panel sessions disabled: they could not be loaded")
try:  # Top processes, in the Details of Overview (core/processes.py, see the README): a problem there must not stop it
    from core import processes
    processes.register(app, htpasswd)
except Exception:
    app.config["TOP_PROCESSES"] = False
    app.logger.exception("Top processes disabled: they could not be loaded")

# Layout of the dashboard chosen by each account, Classic or Overview (see the README): kept next to swizzin.cfg.
layout_choices = layouts.Choices(os.path.join(app.root_path, layouts.FILE), layouts.configured(app.config, app.logger))
app.jinja_env.globals["dashboard_layouts"] = layouts.LAYOUTS  # the choices of the account menu (templates/macros.html)
app.jinja_env.globals["overview_blocks"] = overview_blocks  # the blocks of Overview (templates/overview.html)
# Reboot required and pending updates, for the admin's Overview (see the README): apt-get runs in the background.
from core.system_status import PendingUpdates, reboot_status, updates_check
pending_updates = PendingUpdates(app.logger, updates_check(app.config, app.logger))

#Prepare the background threads
thread = None
thread_lock = Lock()
thread2 = None
thread2_lock = Lock()
thread3 = None  # live_stats
thread3_lock = Lock()


#Background thread functions
def current_speed(app):
    """ Thread for interface speed """
    #Modified for our uses from https://stackoverflow.com/a/26853086
    with app.app_context():
        #print("Starting current speed for", interface)
        interface = get_default_interface()
        (tx_prev, rx_prev, total_prev) = (0, 0, 0)
        while(True):
            tx = get_nic_bytes('tx', interface)
            rx = get_nic_bytes('rx', interface)
            total = tx + rx
            if tx_prev > 0:
                tx_speed = tx - tx_prev
                #print('TX: ', tx_speed, 'bps')
                tx_speed = str(GetHumanReadableBi(tx_speed)) + "/s"
            if rx_prev > 0:
                rx_speed = rx - rx_prev
                #print('RX: ', rx_speed, 'bps')
                rx_speed = str(GetHumanReadableBi(rx_speed)) + "/s"
            if total_prev > 0:
                total_speed = total - total_prev
                #print("TOTAL: ', total_speed, 'bps')
                total_speed = str(GetHumanReadableBi(total_speed)) + "/s"
                emit('speed', {'interface': interface, 'tx': tx_speed, 'rx': rx_speed, 'total': total_speed}, namespace='/websocket', broadcast=True)
            time.sleep(1)
            tx_prev = tx
            rx_prev = rx
            total_prev = total

def io_wait(app):
    """ Thread for iowait emission """
    #https://stackoverflow.com/a/7299268
    tick = os.sysconf(os.sysconf_names['SC_CLK_TCK'])
    numcpu = os.cpu_count()
    interval = 10
    with app.app_context():
        while(True):
            readstats = open('/proc/stat')
            procstats = readstats.readlines()[0].split()
            user, nice, sys, idle, iowait, irq, sirq = ( float(procstats[1]), float(procstats[2]),
                                            float(procstats[3]), float(procstats[4]),
                                            float(procstats[5]), float(procstats[6]),
                                            float(procstats[7]) )
            readstats.close()
            time.sleep(interval)
            readstats = open('/proc/stat')
            procstats = readstats.readlines()[0].split()
            userd, niced, sysd, idled, iowaitd, irqd, sirqd = ( float(procstats[1]), float(procstats[2]),
                                            float(procstats[3]), float(procstats[4]),
                                            float(procstats[5]), float(procstats[6]),
                                            float(procstats[7]) )
            readstats.close()
            iowait = '{0:.1f}'.format(((iowaitd - iowait)* 100 / tick ) / numcpu / interval)
            #times = psutil.cpu_times_percent(interval=10)
            emit('iowait', {'iowait': iowait}, namespace='/websocket', broadcast=True)


@app.before_request
def reload_htpasswd():
    """ 
    This function ensures htpasswd is reloaded and up-to-date before every request.
    """ 
    htpasswd.load_users(app)

#@app.after_request
#def apply_headers(response):
#    if flask.request.referrer == "{}login".format(flask.request.host_url):
#        response.headers["WWW-Authenticate"] = 'basic realm="{0}"'.format(current_app.config['FLASK_AUTH_REALM'])
#    if flask.request.referrer == "{}login/auth".format(flask.request.host_url):
#        response.headers["WWW-Authenticate"] = 'basic realm="{0}"'.format(current_app.config['FLASK_AUTH_REALM'])
#    if flask.request.referrer == "{}logout".format(flask.request.host_url):
#        response.headers["WWW-Authenticate"] = 'basic realm="{0}"'.format(current_app.config['FLASK_AUTH_REALM'])
#    return response

@app.errorhandler(401)
def unauthorized(e):
    if app.config['FORMS_LOGIN']:
        if app.config['URLBASE'] == "":
            urlbase = app.config['URLBASE']
        elif app.config['URLBASE'].startswith("/"):
            urlbase = app.config['URLBASE'][1:]
        if not urlbase == "" and not urlbase.endswith("/"):
            urlbase = urlbase + "/"
        if flask.request.referrer == "{host}{urlbase}login".format(host=flask.request.host_url, urlbase=urlbase):
            return authenticate()
        elif flask.request.referrer == "{host}{urlbase}login/auth".format(host=flask.request.host_url, urlbase=urlbase):
            return authenticate()
        elif flask.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return "UNAUTHORIZED", 401
        else:
            return flask.redirect(flask.url_for('login'))
    else:
        return authenticate()

def authenticate():
    """
    Sends a 401 response that enables basic auth
    """
    return flask.Response(
        'Could not verify your access level for that URL.\n'
        'You have to login with proper credentials',
        401,
        {'WWW-Authenticate': 'basic realm="{0}"'.format(
            current_app.config['FLASK_AUTH_REALM']
        )}
    )

#Begin routes
@app.route('/')
@htpasswd.required
def index(user):
    #global thread
    #if thread is None:
    #    thread = Thread(target=current_speed)
    #    thread.start()
    pages = generate_page_list(user)
    mounts = get_mounts()
    if os.path.isfile("/install/.quota.lock"):
        quota = True
    else:
        quota = False
    if os.path.isfile("/install/.sbio.lock"):
        vendor = "sbio"
    else:
        vendor = "swizzin"
    layout = layout_choices.get(user)  # never fails: a broken file gives the default layout
    arrangement = layout_choices.arrangement(user) if layout == 'overview' else None  # never fails either
    return flask.render_template('index.html', title='{user} - swizzin dashboard'.format(user=user), user=user, pages=pages, quota=quota, vendor=vendor, mounts=mounts, async_mode=socketio.async_mode, layout=layout, overview_zones=layouts.zones(arrangement))

@app.route('/layout', methods=['POST'])
@htpasswd.required
def set_layout(user):
    """The layout chosen in the account menu (see the README), kept for the account logged in: never for one named in
    the request. JSON only, like /apps/service: a form of another site cannot send it."""
    data = flask.request.get_json(silent=True)  # None for another content type or a body that is not JSON
    name = data.get('layout') if isinstance(data, dict) else None
    if not layouts.known(name):
        return flask.jsonify(error='unknown layout'), 400
    try:
        layout_choices.set(user, name)
    except OSError as e:
        app.logger.warning("The layout of %s could not be saved in %s: %s", user, layout_choices.path, e)
        return flask.jsonify(error='not saved'), 503
    return flask.jsonify(layout=name)

@app.route('/layout/arrange', methods=['POST'])
@htpasswd.required
def arrange_overview(user):
    """The arrangement of Overview made with Customize (see the README), kept for the account logged in: never for one
    named in the request. JSON only, like /layout: {"order": [...], "hidden": [...], "other_column": [...]}, or
    {"reset": true} for the default one."""
    data = flask.request.get_json(silent=True)  # None for another content type or a body that is not JSON
    try:
        arrangement = None if data == {'reset': True} and data['reset'] is True else layouts.checked(data)
    except ValueError as e:
        return flask.jsonify(error=str(e)), 400
    try:
        layout_choices.arrange(user, arrangement)
    except OSError as e:
        app.logger.warning("The arrangement of %s could not be saved in %s: %s", user, layout_choices.path, e)
        return flask.jsonify(error='not saved'), 503
    return flask.jsonify(arrangement=arrangement)

@socketio.on('connect', namespace='/websocket')
def socket_connect(auth=None):  # auth: what a client may send; not used here, but must not make the handler fail
    global thread
    global thread2
    global thread3
    # The HTTP routes are protected by @htpasswd.required, but this handler was not:
    # anyone able to reach the panel could open the websocket and receive the live
    # broadcasts (network speed, iowait). Refuse clients that are not logged in.
    try:
        is_valid, user = htpasswd.authenticate()
    except Exception:  # fail closed: if this handler failed, the connection would stay open
        app.logger.exception("Websocket: authentication check failed")
        is_valid = False
    if not is_valid:
        return False
    with thread_lock:
        if thread is None:
            thread = socketio.start_background_task(current_speed, (flask.current_app._get_current_object()))
    with thread2_lock:
        if thread2 is None:
            thread2 = socketio.start_background_task(io_wait, (flask.current_app._get_current_object()))
    with thread3_lock:
        if thread3 is None:
            thread3 = socketio.start_background_task(live_stats, flask.current_app._get_current_object(), socketio)
    emit('my_response', {'data': 'Connected', 'count': 0})

@app.route('/stats')
@app.route('/stats/')
@htpasswd.required
def stats(user):
    pages = generate_page_list(user)
    return flask.render_template('stats.html', title='Stats', user=user, pages=pages)

@app.route('/stats/netdata/')
@app.route('/stats/netdata/<path:p>',methods=['GET'])
@htpasswd.required
def netdataproxy(user, p = ''):
    SITE = 'http://127.0.0.1:19999/{}'.format(p)
    if flask.request.method=='GET':
        if flask.request.args:
            querystring = flask.request.query_string.decode('utf-8')
            resp = requests.get("{SITE}?{querystring}".format(SITE=SITE,querystring=querystring))
        else:
            resp = requests.get("{SITE}".format(SITE=SITE))
        excluded_headers = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
        headers = [(name, value) for (name, value) in  resp.raw.headers.items() if name.lower() not in excluded_headers]
        response = flask.Response(resp.content, resp.status_code, headers)
        return response
    #elif flask.request.method=='POST':
    #    resp = requests.post(f'{SITE}',json=request.get_json())
    #    excluded_headers = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
    #    headers = [(name, value) for (name, value) in resp.raw.headers.items() if name.lower() not in excluded_headers]
    #    response = flask.Response(resp.content, resp.status_code, headers)
    #    return response
    #elif flask.request.method=='DELETE':
    #    resp = requests.delete(f'{SITE}').content
    #    response = flask.Response(resp.content, resp.status_code, headers)
    #    return response


@app.route('/apps/status')
@htpasswd.required
def app_status(user):
    apps = apps_status(user)
    return flask.jsonify(apps)

@app.route('/apps/service', methods=['POST'])
@htpasswd.required
def service(user):
    if flask.request.method == 'POST':
        data = flask.request.get_json()
        application = data['application']
        try:
            profile = str_to_class(application+"_meta")(user)
        except:
            try:
                profile = str_to_class(application+"_meta")
            except:
                return """Application profile not found."""
        try:
            multiuser = profile.multiuser
        except:
            multiuser = False
        if multiuser == False and user != admin_user:
            return """Access denied"""
        try:
            application = profile.systemd
        except:
            pass

        if application.endswith("@"):
            application = application+user
        result = systemctl(data['function'], application)
        return str(result)


@app.route('/stats/loadavg')
@htpasswd.required
def loadavg(user):
    loadavg = open("/proc/loadavg").readline().split(" ")[:3]
    numcpu = os.cpu_count()
    perutil = '{0:.2f}'.format((float(loadavg[0]) / numcpu) * 100)
    return flask.jsonify({"1m": loadavg[0], "5m": loadavg[1], "15m": loadavg[2], "perutil": perutil})

@app.route('/stats/system-status')
@htpasswd.required
def system_status(user):
    # The pills Reboot required and pending updates of Overview (core/system_status.py), for the admin only. Answers
    # at once: the count of updates is worked out in the background, and the page asks again while it is.
    if user != app.config['ADMIN_USER']:
        flask.abort(403)
    response = flask.jsonify(reboot=reboot_status(), updates=pending_updates.status())
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.route('/stats/vnstat')
@htpasswd.required
def vnstat(user):
    # Bandwidth totals and history of the Network Info card, which only the admin sees (templates/netinfo.html):
    # nobody else makes the panel run vnstat. One vnstat call per request, and a message in the card instead of an
    # HTTP 500 when vnstat has nothing to give (see the README).
    if user != app.config['ADMIN_USER']:
        flask.abort(403)
    interface = get_default_interface()
    top_count = app.config['NETWORK_INFO_TOPSTATS'] if app.config['NETWORK_INFO_TOP'] else 0
    try:
        cutoff = top_cutoff(app.config['NETWORK_INFO_CUTOFF'])
    except (ValueError, TypeError):
        app.logger.warning("NETWORK_INFO_CUTOFF %r is not a date written YYYY-MM-DD: ignored",
                           app.config['NETWORK_INFO_CUTOFF'])
        cutoff = None
    try:
        stats = bandwidth(vnstat_traffic(interface), top_count, cutoff)
    except VnstatUnavailable as e:
        if e.detail is not None:  # what the admin can look into: vnstat's own error, a timeout, an odd answer
            app.logger.warning("Bandwidth of %s: %s", interface, e)
        return flask.render_template('top.html', user=user, interface=interface, error=e.reason)
    return flask.render_template('top.html', user=user, interface=interface, error=None, **stats)

@app.route('/stats/disk')
@htpasswd.required
def disk_free(user):
    mounts = get_mounts()
    # Disk almost full alert (see the README): the same levels as the live cards, so that both paint a disk alike.
    # An invalid setting is logged by the live cards, not here at every request.
    thresholds = read_thresholds(app.config)
    # Mounts without a /dev/ device (ZFS, NFS...), and disks mounted inside one, are read apart, as for the live cards:
    # a network share that stopped answering is left out after a few seconds instead of freezing the whole panel
    # (see the README).
    apart = PROBE.read(mounts_read_apart(mount_devices(mounts)), wait=True)
    data = {}
    for mount in mounts:
        try:
            if mount in apart:
                if apart[mount] is None:
                    raise OSError("unreadable, or no answer within %g seconds" % PROBE.timeout)
                total, used, free, usage = apart[mount]
            else:
                total, used, free, usage = disk_usage(mount)
        except OSError as e:
            # One unreadable mount (removed disk, stale network share...) must not hide the others.
            app.logger.warning("disk stats: skipping %s (%s)", mount, e)
            continue
        data[mount] = {"disktotal": total, "diskused": used, "diskfree": free, "perutil": usage,
                       "alert": alert_level(float(usage), thresholds)}
    return flask.jsonify(data)

@app.route('/stats/quota')
@htpasswd.required
def quota_free(user):
    if os.path.isfile("/install/.quota.lock"):
        total, used, free, usage = quota_usage(user)
        return flask.jsonify({"quota": {"disktotal": total, "diskused": used, "diskfree": free, "perutil": usage}})
    else:
        return """Quota not installed"""

@app.route('/stats/boot')
@htpasswd.required
def boot_time(user):
    return boottimeutc

@app.route('/stats/ram')
@htpasswd.required
def ram_stats(user):
    ramstats = dict((i.split()[0].rstrip(':'),int(i.split()[1])) for i in open('/proc/meminfo').readlines())
    ramtotal = GetHumanReadableKiB(ramstats['MemTotal'])
    ramfree = GetHumanReadableKiB(ramstats['MemAvailable'])
    ramused = GetHumanReadableKiB(ramstats['MemTotal'] - ramstats['MemAvailable'])
    perutil = '{0:.2f}'.format((ramstats['MemTotal'] - ramstats['MemAvailable']) / ramstats['MemTotal'] * 100)
    return flask.jsonify({"ramtotal": ramtotal, "ramfree": ramfree, "ramused": ramused, "perutil": perutil})

@app.route('/stats/network')
@htpasswd.required
def network_quota(user):
    if app.config['SHAREDSERVER'] is True:
        total, used, free, usage = network_quota_usage(user)
    return flask.jsonify({"nettotal": total, "netused": used, "netfree": free, "perutil": usage})


@app.route('/login')
def login():
    return flask.render_template('login.html', title='swizzin login')

@app.route('/login/auth')
@htpasswd.required
def auth(user):
    return """
        <div>You have been logged in. Redirecting to home...</div>    

<script>
    setTimeout(function () {{
        window.location.href = "{}";
    }}, 500);
</script>
    """.format(flask.url_for('index'))


@app.route('/logout')
@htpasswd.required
def logout(user):
    response = flask.make_response(flask.render_template('logout.html'))
    if htpasswd.sessions is not None:  # the session of this browser ends, and its cookie (core/sessions.py)
        htpasswd.sessions.sign_out(response)
    return response

if __name__ == '__main__':
    if signin_history is not None:  # on disk once the panel serves: never when it is imported (the tests do)
        signin_history.keep_in(os.path.join(app.root_path, signins.FILE))
    if session_store is not None:  # the same for the sessions: SESSION_DAYS = 0 removes their file
        session_store.keep_in(os.path.join(app.root_path, sessions.FILE))
    socketio.run(app, host=app.config['HOST'], port=app.config['PORT'])

    #app.run(debug=True,host='0.0.0.0', port=8333)
