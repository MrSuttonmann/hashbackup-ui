#!/usr/bin/env python3
"""
hb-ui privileged helper.

Runs as root (HashBackup needs it) and listens on a Unix socket shared with
hb-web and hb-alerts; what each caller may run is decided by its uid. It
runs a fixed allowlist of HashBackup commands:

    versions, stats, ls, ls -a      read-only
    get                             restore, always into a NEW folder under /restore,
                                    or into a private temp folder for a single-file download

It never runs backup, retain, rm, config, dest or anything else, never uses a
shell, and never restores to a file's original location. The only things it
deletes are folders it created itself under /restore.
"""
import json
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime

HB_BIN = os.environ.get("HB_BIN", "/usr/local/bin/hb")
BACKUP_DIR = os.environ.get("HB_BACKUP_DIR", "/backup")
RESTORE_ROOT = os.environ.get("HB_RESTORE_DIR", "/restore")
SOCKET_PATH = os.environ.get("HB_SOCKET", "/run/hbui/helper.sock")
MAX_LS_LINES = int(os.environ.get("HB_MAX_LS_LINES", "50000"))
LS_TIMEOUT = int(os.environ.get("HB_LS_TIMEOUT", "180"))
INFO_TIMEOUT = int(os.environ.get("HB_INFO_TIMEOUT", "120"))
DOWNLOAD_TIMEOUT = int(os.environ.get("HB_DOWNLOAD_TIMEOUT", "600"))
DOWNLOAD_MAX = int(float(os.environ.get("DOWNLOAD_MAX_MB", "50")) * 1024 * 1024)
LOCK_WAIT = float(os.environ.get("HB_LOCK_WAIT", "3"))
ZONEINFO_DIR = "/usr/share/zoneinfo"
JOBS_DIR = os.path.join(RESTORE_ROOT, ".hbui-jobs")
TMP_ROOT = os.path.join(RESTORE_ROOT, ".hbui-tmp")
MAX_REQUEST = 64 * 1024
# The hb-alerts container (its own uid) may only read versions and jobs.
# Every other caller, such as the web container, keeps full access.
ALERTS_UID = int(os.environ.get("HB_ALERTS_UID", "10002"))
ALERTS_COMMANDS = {"versions", "jobs", "jobs_wait"}
JOB_ID_RE = re.compile(r"^[0-9a-f]{8}$")
FOLDER_RE = re.compile(r"^\d{8}-\d{6}-(?:latest|v\d+)-[0-9a-f]{8}$")

# Same long-listing format the web app parses; used here only to check a
# file's type and size before a download.
LS_LINE = re.compile(r"^\s*(?:\d+\s+)?([-dlcbps])[-rwxsStT]{9}[.+@]?\s+(.*?)\s(/.*)$")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
NOTE_SUFFIX = re.compile(r"\s\(([a-z][a-z ]*)\)$")

# One hb command at a time: avoids fighting over HashBackup's own lock and
# stops the UI from piling work onto the server.
HB_LOCK = threading.Lock()
JOBS = {}
PROCS = {}
CANCELLED = set()
JOBS_LOCK = threading.Lock()
# Bumped whenever a restore finishes, so jobs_wait callers hear about it at
# once. It starts at a random value so a restarted helper never matches a
# number a caller saw before the restart.
JOBS_CHANGED = threading.Condition(JOBS_LOCK)
JOBS_GEN = secrets.randbelow(2 ** 31)
JOBS_WAIT = 110  # seconds; keeps a jobs_wait reply inside the caller's timeout


class Refused(Exception):
    pass


class Busy(Exception):
    pass


def log(msg):
    print(f"[hbhelper] {msg}", flush=True)


# ---------------------------------------------------------------- validation

def check_version(v):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10_000_000:
        raise Refused("Version must be a whole number.")
    return v


def check_path(p):
    if not isinstance(p, str) or not p.startswith("/") or len(p) > 4096:
        raise Refused("Path must be an absolute path.")
    if any(c in p for c in "\x00\n\r"):
        raise Refused("Path contains characters that aren't allowed.")
    parts = [x for x in p.split("/") if x]
    if any(x in (".", "..") for x in parts):
        raise Refused("Path can't contain '.' or '..' segments.")
    return "/" + "/".join(parts)


def check_job_id(jid):
    if not isinstance(jid, str) or not JOB_ID_RE.match(jid):
        raise Refused("Unknown restore.")
    return jid


# ---------------------------------------------------------------- running hb

def hb_env():
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
            "TMPDIR": "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


def hb_argv(cmd, *extra):
    # Every command is pinned to the mounted backup directory.
    return [HB_BIN, cmd, "-c", BACKUP_DIR, *extra]


def version_args(version):
    return [] if version is None else ["-r", str(version)]


def acquire():
    if not HB_LOCK.acquire(timeout=LOCK_WAIT):
        raise Busy()


def run_capture(argv, timeout, max_lines=0, cwd="/tmp"):
    timed_out = threading.Event()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, cwd=cwd, env=hb_env(),
                            text=True, errors="replace")

    def on_timeout():
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, on_timeout)
    timer.start()
    lines, truncated = [], False
    try:
        for line in proc.stdout:
            lines.append(line.rstrip("\n"))
            if max_lines and len(lines) >= max_lines:
                truncated = True
                proc.kill()
                break
    finally:
        timer.cancel()
        proc.stdout.close()
        proc.wait()
    return {"lines": lines, "code": proc.returncode,
            "truncated": truncated, "timed_out": timed_out.is_set()}


def locked(fn, *args, **kwargs):
    acquire()
    try:
        return fn(*args, **kwargs)
    finally:
        HB_LOCK.release()


def run_info(cmd):
    return locked(run_capture, hb_argv(cmd), INFO_TIMEOUT)


def zone_name():
    """TZ as a zone name, only if this container has that zone. Otherwise
    (unset, a POSIX rule string, or a zone missing here) None, and consumers
    fall back to the UTC offset, which is what the helper's clock really uses."""
    name = (os.environ.get("TZ") or "").lstrip(":")
    parts = name.split("/")
    if not name or name.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return None
    return name if os.path.isfile(os.path.join(ZONEINFO_DIR, *parts)) else None


def tz_info():
    """The helper's time zone. `hb versions` prints local times, so callers
    need this to turn them into UTC."""
    if hasattr(time, "tzset"):
        time.tzset()
    return {"tz": zone_name(), "utc_offset": int(time.localtime().tm_gmtoff or 0)}


def run_ls(version, path):
    return locked(run_capture, hb_argv("ls", "-l", *version_args(version), path),
                  LS_TIMEOUT, MAX_LS_LINES)


def run_history(path):
    # -a lists every saved copy of the path, not just the one in one version.
    return locked(run_capture, hb_argv("ls", "-a", "-l", path), LS_TIMEOUT, MAX_LS_LINES)


# ---------------------------------------------------------------- downloads

def file_size_in_backup(version, path):
    """Size of a regular file in the backup, or None if it isn't one.
    Caller holds HB_LOCK."""
    res = run_capture(hb_argv("ls", "-l", *version_args(version), path), LS_TIMEOUT, 1000)
    for line in res["lines"]:
        m = LS_LINE.match(line.rstrip())
        if not m:
            continue
        kind, middle, p = m.groups()
        n = NOTE_SUFFIX.search(p)
        if n:
            p = p[:n.start()]
        if p != path:
            continue
        if kind != "-":
            return None
        d = ISO_DATE.search(middle)
        toks = (middle[:d.start()] if d else middle).split()
        nums = [t for t in toks if t.isdigit()]
        return int(nums[-1]) if nums else None
    return None


def run_download(version, path, wfile):
    if DOWNLOAD_MAX <= 0:
        raise Refused("Direct downloads are turned off. Use Restore instead.")
    acquire()
    tmp = None
    try:
        size = file_size_in_backup(version, path)
        if size is None:
            raise Refused("Only single files can be downloaded. Use Restore for folders and links.")
        if size > DOWNLOAD_MAX:
            raise Refused(f"This file is over the {DOWNLOAD_MAX // (1024 * 1024)} MB download limit. "
                          "Use Restore instead.")
        os.makedirs(TMP_ROOT, mode=0o700, exist_ok=True)
        tmp = tempfile.mkdtemp(dir=TMP_ROOT)
        res = run_capture(hb_argv("get", *version_args(version), path), DOWNLOAD_TIMEOUT, cwd=tmp)
        if res["timed_out"]:
            raise Refused("HashBackup took too long to fetch this file.")
        if res["code"] != 0:
            tail = [l for l in res["lines"] if l.strip()][-3:]
            raise Refused("hb get failed: " + " / ".join(tail))
        found = [os.path.join(r, f) for r, _, fs in os.walk(tmp) for f in fs]
        name = os.path.basename(path)
        if (len(found) != 1 or os.path.islink(found[0]) or not os.path.isfile(found[0])
                or os.path.basename(found[0]) != name):
            raise Refused("hb didn't restore a single file for this path. Use Restore instead.")
        real_size = os.path.getsize(found[0])
        if real_size > DOWNLOAD_MAX:
            raise Refused("This file is over the download limit. Use Restore instead.")
        header = {"ok": True, "name": name, "size": real_size}
        wfile.write(json.dumps(header).encode() + b"\n")
        with open(found[0], "rb") as f:
            shutil.copyfileobj(f, wfile, 256 * 1024)
        wfile.flush()
    finally:
        HB_LOCK.release()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- restores

def job_file(jid, ext):
    return os.path.join(JOBS_DIR, f"{jid}.{ext}")


def save_job(job):
    tmp = job_file(job["id"], "json.tmp")
    with open(tmp, "w") as f:
        json.dump(job, f)
    os.replace(tmp, job_file(job["id"], "json"))


def load_jobs():
    shutil.rmtree(TMP_ROOT, ignore_errors=True)  # leftovers from interrupted downloads
    if not os.path.isdir(JOBS_DIR):
        return
    for name in os.listdir(JOBS_DIR):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(JOBS_DIR, name)) as f:
                job = json.load(f)
        except (OSError, ValueError):
            continue
        if job.get("status") == "running":
            job["status"] = "interrupted"
            save_job(job)
        JOBS[job["id"]] = job


def now():
    return datetime.now().isoformat(timespec="seconds")


def start_restore(version, path):
    acquire()  # held until the restore thread finishes
    try:
        jid = secrets.token_hex(4)
        label = "latest" if version is None else f"v{version}"
        folder = f"{datetime.now():%Y%m%d-%H%M%S}-{label}-{jid}"
        target = os.path.join(RESTORE_ROOT, folder)
        os.makedirs(JOBS_DIR, mode=0o700, exist_ok=True)
        os.makedirs(target, mode=0o700)
        job = {"id": jid, "version": version, "path": path, "folder": folder,
               "status": "running", "started": now(), "finished": None, "code": None}
        with JOBS_LOCK:
            JOBS[jid] = job
            save_job(job)
    except BaseException:
        HB_LOCK.release()
        raise
    threading.Thread(target=restore_worker, args=(job, target), daemon=True).start()
    return dict(job)


def restore_worker(job, target):
    jid = job["id"]
    code, status = None, "failed"
    try:
        with open(job_file(jid, "log"), "w") as logf:
            # Run from the new empty folder so hb get restores into it.
            # --orig is deliberately never passed.
            proc = subprocess.Popen(hb_argv("get", *version_args(job["version"]), job["path"]),
                                    stdin=subprocess.DEVNULL, stdout=logf,
                                    stderr=subprocess.STDOUT, cwd=target, env=hb_env())
            with JOBS_LOCK:
                PROCS[jid] = proc
            code = proc.wait()
        if jid in CANCELLED:
            status = "cancelled"
        else:
            status = "done" if code == 0 else "failed"
    except Exception as e:  # noqa: BLE001
        log(f"restore {jid} crashed: {e}")
    finally:
        HB_LOCK.release()
    with JOBS_LOCK:
        PROCS.pop(jid, None)
        CANCELLED.discard(jid)
        job.update(status=status, code=code, finished=now())
        save_job(job)
        jobs_changed()
    log(f"restore {jid} {status} (exit {code})")


def jobs_changed():
    """Wake jobs_wait callers. The caller must hold JOBS_LOCK."""
    global JOBS_GEN
    JOBS_GEN = (JOBS_GEN + 1) % 2 ** 31
    JOBS_CHANGED.notify_all()


def wait_jobs(since, timeout=None):
    """Block until a restore finishes after the caller's last look (``since``,
    the ``gen`` it was last given), or until the timeout; then return the job
    list with the current gen. ``since`` None answers at once."""
    if since is not None and (isinstance(since, bool) or not isinstance(since, int)):
        raise Refused("Malformed request.")
    with JOBS_CHANGED:
        if since is not None:
            JOBS_CHANGED.wait_for(lambda: JOBS_GEN != since,
                                  JOBS_WAIT if timeout is None else timeout)
        gen = JOBS_GEN
    return {"jobs": list_jobs(), "gen": gen}


def cancel_job(jid):
    with JOBS_LOCK:
        job = JOBS.get(jid)
        proc = PROCS.get(jid)
        if not job:
            raise Refused("Unknown restore.")
        if job["status"] != "running" or proc is None:
            raise Refused("That restore isn't running.")
        CANCELLED.add(jid)
    proc.terminate()
    threading.Timer(10, lambda: proc.poll() is None and proc.kill()).start()
    return {"cancelling": True}


def delete_job(jid):
    with JOBS_LOCK:
        job = JOBS.get(jid)
        if not job:
            raise Refused("Unknown restore.")
        if job["status"] == "running":
            raise Refused("Cancel the restore before deleting it.")
        folder = job.get("folder", "")
        if not FOLDER_RE.match(folder):
            raise Refused("That restore's folder name doesn't look like one hb-ui created; leaving it alone.")
        root = os.path.realpath(RESTORE_ROOT)
        target = os.path.realpath(os.path.join(RESTORE_ROOT, folder))
        if os.path.dirname(target) != root:
            raise Refused("That restore's folder isn't inside the restore directory; leaving it alone.")
        if os.path.lexists(target):
            shutil.rmtree(target)  # does not follow symlinks
        for ext in ("json", "log"):
            try:
                os.unlink(job_file(jid, ext))
            except FileNotFoundError:
                pass
        JOBS.pop(jid, None)
    log(f"deleted restore {jid} ({folder})")
    return {"deleted": True}


def get_job(jid):
    with JOBS_LOCK:
        job = dict(JOBS.get(jid) or {})
    if not job:
        raise Refused("Unknown restore.")
    try:
        with open(job_file(jid, "log"), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 64 * 1024))
            job["log"] = f.read().decode("utf-8", "replace")
    except OSError:
        job["log"] = ""
    return job


def list_jobs():
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)
        return [dict(j) for j in jobs[:50]]


# ---------------------------------------------------------------- server

def dispatch(req, wfile):
    """Returns a reply dict, or None if the command wrote its own reply."""
    cmd = req.get("cmd")
    if cmd == "versions":
        return {**run_info(cmd), **tz_info()}
    if cmd == "stats":
        return run_info(cmd)
    if cmd == "ls":
        return run_ls(check_version(req.get("version")), check_path(req.get("path")))
    if cmd == "history":
        return run_history(check_path(req.get("path")))
    if cmd == "download":
        run_download(check_version(req.get("version")), check_path(req.get("path")), wfile)
        return None
    if cmd == "restore":
        return {"job": start_restore(check_version(req.get("version")),
                                     check_path(req.get("path")))}
    if cmd == "jobs":
        return {"jobs": list_jobs(), "download_max": DOWNLOAD_MAX}
    if cmd == "jobs_wait":
        return wait_jobs(req.get("since"))
    if cmd == "job":
        return {"job": get_job(check_job_id(req.get("id")))}
    if cmd == "cancel":
        return cancel_job(check_job_id(req.get("id")))
    if cmd == "delete":
        return delete_job(check_job_id(req.get("id")))
    raise Refused("That command isn't allowed.")


def allowed(cmd, uid):
    """Whether the peer with this uid may run cmd. Only the hb-alerts uid is
    restricted. uid None means this platform has no SO_PEERCRED (see
    peer_uid), so callers can't be told apart and keep the full command set,
    as before uid checks existed; a failed lookup never gets here, because
    the handler refuses it."""
    if uid is not None and uid == ALERTS_UID:
        return cmd in ALERTS_COMMANDS
    return True


def peer_uid(sock):
    """Uid of the connected peer. None only where the platform has no
    SO_PEERCRED at all; a failed lookup raises, and the caller refuses."""
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                            struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                raise Refused("Request too large.")
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise Refused("Malformed request.")
            try:
                uid = peer_uid(self.request)
            except (OSError, struct.error) as e:
                # Fail closed: without a known uid we can't tell who is asking.
                log(f"peer uid lookup failed: {e!r}")
                raise Refused("That command isn't allowed.")
            if not allowed(req.get("cmd"), uid):
                raise Refused("That command isn't allowed.")
            result = dispatch(req, self.wfile)
            if result is None:
                return
            reply = {"ok": True, **result}
        except Busy:
            reply = {"ok": False, "busy": True,
                     "error": "HashBackup is busy with another command, "
                              "such as a restore. Try again shortly."}
        except Refused as e:
            reply = {"ok": False, "error": str(e)}
        except ValueError:
            reply = {"ok": False, "error": "Malformed request."}
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:  # noqa: BLE001
            log(f"error: {e!r}")
            reply = {"ok": False, "error": f"Helper error: {e}"}
        try:
            self.wfile.write(json.dumps(reply).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    if not os.access(HB_BIN, os.X_OK):
        log(f"WARNING: {HB_BIN} is missing or not executable; check the hb binary mount")
    if not os.path.exists(os.path.join(BACKUP_DIR, "key.conf")):
        log(f"WARNING: no key.conf in {BACKUP_DIR}; check the backup directory mount")
    if not hasattr(socket, "SO_PEERCRED"):
        log("WARNING: SO_PEERCRED is unavailable; callers are not told apart by uid")
    load_jobs()
    os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    server = Server(SOCKET_PATH, Handler)
    # The socket lives in a volume shared with hb-web and hb-alerts. Anyone who
    # can reach it may connect; access is enforced by the peer's uid (allowed()).
    os.chmod(SOCKET_PATH, 0o666)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log(f"listening on {SOCKET_PATH}; backup dir {BACKUP_DIR}; restores go to {RESTORE_ROOT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
