"""hb-alerts service: the check loop, the control socket and the health server.

Nothing here logs a target or ping URL; they contain secrets.
"""
import copy
import json
import os
import signal
import socket
import socketserver
import struct
import sys
import tempfile
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import monitor, senders, settings

MAX_REQUEST = 64 * 1024
# The helper waits only HB_LOCK_WAIT (3 s by default) for its lock before
# answering "busy", then gives hb versions up to HB_INFO_TIMEOUT (120 s);
# this leaves room for both.
HELPER_TIMEOUT = 200
# How long to wait before asking again when the restore watcher can't reach
# the helper (or the helper is too old to support jobs_wait).
JOBS_RETRY = 60
_ACTIVE = ("overdue", "error")


def log(msg):
    print(f"hb-alerts: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- helper client

class HelperUnavailable(Exception):
    """A transport-level failure talking to the helper; the message is user-facing."""


def helper_client(path, timeout=HELPER_TIMEOUT):
    """Return call_helper(request) -> reply dict, using the helper's framing."""
    def call(request):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(path)
                s.sendall(json.dumps(request).encode() + b"\n")
                chunks = []
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
        except (FileNotFoundError, ConnectionRefusedError):
            raise HelperUnavailable("Can't reach the helper. Check that hb-helper is running.")
        except (socket.timeout, TimeoutError):
            raise HelperUnavailable("The helper took too long to answer.")
        except OSError as e:
            raise HelperUnavailable(f"Can't talk to the helper ({e.strerror or type(e).__name__}).")
        try:
            reply = json.loads(b"".join(chunks))
        except ValueError:
            raise HelperUnavailable("The helper sent a reply that couldn't be read.")
        return reply
    return call


# ---------------------------------------------------------------- service

def _write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_state(path):
    fresh = monitor.new_state()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return fresh
    except (OSError, ValueError) as e:
        log(f"state file is unreadable ({e}); starting fresh")
        return fresh
    for key, default in fresh.items():
        if key in data and (default is None or isinstance(data[key], type(default))):
            fresh[key] = data[key]
    return fresh


class Service:
    """Owns settings and state. ``self.settings`` and ``self.state`` are only
    ever replaced, never mutated, so readers (status, test sends, a running
    check) work on a snapshot. ``_check_lock`` serialises checks and
    ``_settings_lock`` serialises saves; they are separate so a save never
    waits minutes behind a slow helper call."""

    def __init__(self, data_dir, call_helper, notify_factory=senders.apprise_notifier,
                 pinger=senders.ping, clock=lambda: datetime.now(timezone.utc)):
        self.settings_path = os.path.join(data_dir, "settings.json")
        self.state_path = os.path.join(data_dir, "state.json")
        self.call_helper = call_helper
        self.notify_factory = notify_factory
        self.pinger = pinger
        self.clock = clock
        self.settings = settings.load(self.settings_path)
        self.state = _load_state(self.state_path)
        self.last_ping = None
        self.last_notify = None
        self._check_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()

    # -- checks

    def _ask(self, request):
        """Returns (reply, error) for monitor.classify."""
        try:
            reply = self.call_helper(request)
        except HelperUnavailable as e:
            return None, str(e)
        except Exception as e:  # noqa: BLE001
            return None, f"Helper call failed ({type(e).__name__})."
        if not isinstance(reply, dict):
            return None, "The helper sent a reply that couldn't be read."
        return reply, None

    def check_once(self):
        with self._check_lock:
            try:
                self._check()
            except Exception as e:  # noqa: BLE001 - the loop must keep running
                log(f"check failed ({type(e).__name__})")

    def _check(self):
        cfg = self.settings
        result = monitor.classify(*self._ask({"cmd": "versions"}))
        jobs = None
        if result["kind"] != "busy":
            reply, _ = self._ask({"cmd": "jobs"})
            if reply and reply.get("ok") and isinstance(reply.get("jobs"), list):
                jobs = reply["jobs"]
        now = self.clock()
        state = self._deliver(monitor.evaluate(self.state, cfg, result, jobs, now), cfg, now)
        # Ping by the evaluated result (what /health reports), not the raw
        # classification: an "ok" read can still be overdue or have no date.
        kind = "busy" if result["kind"] == "busy" else state["last_result"]
        url = senders.ping_url_for(state, cfg, kind)
        if url:
            ok, error = self.pinger(url)
            self.last_ping = {"ok": ok, "error": error, "at": now.isoformat()}
            if not ok:
                log(f"ping failed: {error}")

    def _deliver(self, state, cfg, now):
        """Send pending notifications, then store and save the new state."""
        before = len(state["pending"])
        state, report = senders.send_pending(state, cfg["targets"], self.notify_factory)
        if report["sent"] or report["failed"]:
            self.last_notify = {"at": now.isoformat(), **report}
        if state["pending"]:
            log(f"{len(state['pending'])} of {before} notification(s) not delivered to every target; "
                "will retry next check")
        self.state = state
        try:
            _write_json(self.state_path, state)
        except OSError as e:
            log(f"can't save state ({e.strerror or type(e).__name__})")
        return state

    # -- restore watcher

    def jobs_changed(self, jobs):
        """Announce restores that finished since the last look."""
        with self._check_lock:
            try:
                cfg = self.settings
                self._deliver(monitor.evaluate_jobs(self.state, cfg, jobs), cfg, self.clock())
            except Exception as e:  # noqa: BLE001 - the watcher must keep running
                log(f"restore check failed ({type(e).__name__})")

    def watch_jobs(self, retry=JOBS_RETRY):
        """Hear about finished restores as they happen, by asking the helper to
        answer only once its restore list changes. The 15-minute check still
        looks at restores too, so nothing is lost if this falls behind."""
        gen, warned = None, False
        while not self._stop.is_set():
            reply, error = self._ask({"cmd": "jobs_wait", "since": gen})
            ok = (reply and reply.get("ok") and isinstance(reply.get("jobs"), list)
                  and isinstance(reply.get("gen"), int))
            if not ok:
                if not warned:
                    detail = error or (reply or {}).get("error") or "unexpected reply"
                    log(f"can't watch restores ({detail}); they'll be noticed at the next check")
                    warned = True
                self._stop.wait(retry)
                continue
            if warned:
                log("watching restores again")
                warned = False
            if reply["gen"] != gen:
                gen = reply["gen"]
                self.jobs_changed(reply["jobs"])

    def run_forever(self):
        threading.Thread(target=self.watch_jobs, daemon=True).start()
        while not self._stop.is_set():
            self.check_once()
            self._wake.wait(self.settings["check_minutes"] * 60)
            self._wake.clear()

    def stop(self):
        self._stop.set()
        self._wake.set()

    # -- queries and commands

    def health(self):
        return monitor.health(self.state, self.settings, self.clock())

    def status(self):
        state = self.state
        _, body = monitor.health(state, self.settings, self.clock())
        # The control socket only answers hb-web, so it gets hb's raw error
        # text; /health keeps the sanitised form.
        body["last_error"] = state.get("last_error")
        return {**body, "active": [k for k in _ACTIVE if state.get(k)],
                "last_ping": copy.deepcopy(self.last_ping),
                "last_notify": copy.deepcopy(self.last_notify), "pending": len(state["pending"])}

    def get_settings(self):
        return {"settings": settings.public_view(self.settings)}

    def save_settings(self, changes):
        if not isinstance(changes, dict):
            return {"saved": False, "errors": {"_": "Settings changes must be an object."}}
        with self._settings_lock:
            try:
                merged, errors = settings.validate(changes, self.settings, settings.apprise_valid)
            except Exception as e:  # noqa: BLE001 - e.g. apprise failing to import
                log(f"couldn't validate settings ({type(e).__name__})")
                return {"saved": False, "errors": {
                    "_": "Couldn't check the notification targets. See the hb-alerts log."}}
            if errors:
                return {"saved": False, "errors": errors}
            try:
                settings.save(self.settings_path, merged)
            except settings.SettingsError as e:
                log(str(e))
                return {"saved": False, "errors": {"_": str(e)}}
            self.settings = merged
        self._wake.set()
        return {"saved": True, "settings": settings.public_view(merged)}

    def test(self, kind, target_id=None):
        return senders.test_all(self.settings, kind, self.notify_factory, self.pinger, target_id)


# ---------------------------------------------------------------- control socket

class Refused(Exception):
    pass


def peer_uid(sock):
    """Uid of the connected peer. None where the platform has no SO_PEERCRED
    (then nobody is allowed); a failed lookup raises, and the caller refuses."""
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def dispatch(svc, req):
    cmd = req.get("cmd")
    if cmd == "status":
        return svc.status()
    if cmd == "get_settings":
        return svc.get_settings()
    if cmd == "save_settings":
        return svc.save_settings(req.get("changes"))
    if cmd == "test":
        kind = req.get("kind")
        if kind not in senders.TEST_KINDS:
            raise Refused('Test kind must be "notify" or "ping".')
        target_id = req.get("target_id")
        if target_id is not None and not isinstance(target_id, str):
            raise Refused("Malformed request.")
        return svc.test(kind, target_id)
    raise Refused("Unknown command.")


class ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                raise Refused("Request too large.")
            try:
                uid = peer_uid(self.request)
            except (OSError, struct.error) as e:
                log(f"peer uid lookup failed: {e!r}")  # fail closed
                uid = None
            if uid is None or uid != self.server.web_uid:
                raise Refused("Not allowed.")
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise Refused("Malformed request.")
            reply = {"ok": True, **dispatch(self.server.service, req)}
        except Refused as e:
            reply = {"ok": False, "error": str(e)}
        except ValueError:
            reply = {"ok": False, "error": "Malformed request."}
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:  # noqa: BLE001
            log(f"control request failed ({type(e).__name__})")
            reply = {"ok": False, "error": "hb-alerts hit an error. See its log."}
        try:
            self.wfile.write(json.dumps(reply).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


if hasattr(socketserver, "UnixStreamServer"):
    class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True


def make_control_server(path, svc, web_uid):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)
    server = ControlServer(path, ControlHandler)
    server.service, server.web_uid = svc, web_uid
    # Access is enforced by the peer's uid, not the file mode.
    os.chmod(path, 0o666)
    return server


# ---------------------------------------------------------------- health server

class HealthHandler(BaseHTTPRequestHandler):
    def _reply(self, with_body):
        if self.path.split("?", 1)[0] == "/health":
            code, body = self.server.service.health()
        else:
            code, body = 404, {"error": "Not found"}
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if with_body:
            self.wfile.write(data)

    def do_GET(self):
        self._reply(True)

    def do_HEAD(self):
        self._reply(False)

    def log_message(self, format, *args):
        pass


def make_health_server(host, port, svc):
    server = ThreadingHTTPServer((host, port), HealthHandler)
    server.service = svc
    return server


# ---------------------------------------------------------------- entry point

def _serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    helper_sock = os.environ.get("HB_SOCKET", "/run/hbui/helper.sock")
    control_sock = os.environ.get("ALERTS_SOCKET", "/run/hbui-alerts/alerts.sock")
    data_dir = os.environ.get("ALERTS_DATA", "/data")
    web_uid = int(os.environ.get("HB_WEB_UID", "10001"))
    port = int(os.environ.get("ALERTS_PORT", "8081"))

    svc = Service(data_dir, helper_client(helper_sock))
    cfg = svc.settings
    log(f"starting: {len(cfg['targets'])} notification target(s), checking every "
        f"{cfg['check_minutes']} min, overdue after {cfg['overdue_hours']} h")
    if not hasattr(socket, "SO_PEERCRED"):
        log("WARNING: SO_PEERCRED is unavailable; the control socket will refuse every caller")
    _serve(make_control_server(control_sock, svc, web_uid))
    _serve(make_health_server("0.0.0.0", port, svc))
    log(f"control socket {control_sock} (uid {web_uid} only); health on port {port}")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    svc.run_forever()
