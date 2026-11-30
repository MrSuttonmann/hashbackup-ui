#!/usr/bin/env python3
"""
hb-ui privileged helper.

Runs as root (HashBackup needs it) and listens on a Unix socket shared only
with the web container. It runs a fixed allowlist of HashBackup commands:

    versions, stats, ls        read-only
    get                        restore, always into a NEW folder under /restore

It never runs backup, retain, rm, config, dest or anything else, never uses a
shell, and never restores to a file's original location.
"""
import json
import os
import re
import secrets
import signal
import socketserver
import subprocess
import sys
import threading
from datetime import datetime

HB_BIN = os.environ.get("HB_BIN", "/usr/local/bin/hb")
BACKUP_DIR = os.environ.get("HB_BACKUP_DIR", "/backup")
RESTORE_ROOT = os.environ.get("HB_RESTORE_DIR", "/restore")
SOCKET_PATH = os.environ.get("HB_SOCKET", "/run/hbui/helper.sock")
MAX_LS_LINES = int(os.environ.get("HB_MAX_LS_LINES", "50000"))
LS_TIMEOUT = int(os.environ.get("HB_LS_TIMEOUT", "180"))
INFO_TIMEOUT = int(os.environ.get("HB_INFO_TIMEOUT", "120"))
LOCK_WAIT = float(os.environ.get("HB_LOCK_WAIT", "3"))
JOBS_DIR = os.path.join(RESTORE_ROOT, ".hbui-jobs")
MAX_REQUEST = 64 * 1024
JOB_ID_RE = re.compile(r"^[0-9a-f]{8}$")

# One hb command at a time: avoids fighting over HashBackup's own lock and
# stops the UI from piling work onto the server.
HB_LOCK = threading.Lock()
JOBS = {}
JOBS_LOCK = threading.Lock()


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


# ---------------------------------------------------------------- running hb

def hb_env():
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
            "TMPDIR": "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


def hb_argv(cmd, *extra):
    # Every command is pinned to the mounted backup directory.
    return [HB_BIN, cmd, "-c", BACKUP_DIR, *extra]


def acquire():
    if not HB_LOCK.acquire(timeout=LOCK_WAIT):
        raise Busy()


def run_capture(argv, timeout, max_lines=0):
    timed_out = threading.Event()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, cwd="/tmp", env=hb_env(),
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


def run_info(cmd):
    acquire()
    try:
        return run_capture(hb_argv(cmd), INFO_TIMEOUT)
    finally:
        HB_LOCK.release()


def run_ls(version, path):
    extra = ["-l"]
    if version is not None:
        extra += ["-r", str(version)]
    extra.append(path)
    acquire()
    try:
        return run_capture(hb_argv("ls", *extra), LS_TIMEOUT, MAX_LS_LINES)
    finally:
        HB_LOCK.release()


# ---------------------------------------------------------------- restores

def job_file(jid, ext):
    return os.path.join(JOBS_DIR, f"{jid}.{ext}")


def save_job(job):
    tmp = job_file(job["id"], "json.tmp")
    with open(tmp, "w") as f:
        json.dump(job, f)
    os.replace(tmp, job_file(job["id"], "json"))


def load_jobs():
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
    extra = []
    if job["version"] is not None:
        extra += ["-r", str(job["version"])]
    extra.append(job["path"])
    try:
        with open(job_file(job["id"], "log"), "w") as logf:
            # Run from the new empty folder so hb get restores into it.
            # --orig is deliberately never passed.
            proc = subprocess.run(hb_argv("get", *extra), stdin=subprocess.DEVNULL,
                                  stdout=logf, stderr=subprocess.STDOUT,
                                  cwd=target, env=hb_env())
        code = proc.returncode
        status = "done" if code == 0 else "failed"
    except Exception as e:  # noqa: BLE001
        log(f"restore {job['id']} crashed: {e}")
        code, status = None, "failed"
    finally:
        HB_LOCK.release()
    with JOBS_LOCK:
        job.update(status=status, code=code, finished=now())
        save_job(job)
    log(f"restore {job['id']} {status} (exit {code})")


def get_job(jid):
    if not isinstance(jid, str) or not JOB_ID_RE.match(jid):
        raise Refused("Unknown restore.")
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

def dispatch(req):
    cmd = req.get("cmd")
    if cmd in ("versions", "stats"):
        return run_info(cmd)
    if cmd == "ls":
        return run_ls(check_version(req.get("version")), check_path(req.get("path")))
    if cmd == "restore":
        return {"job": start_restore(check_version(req.get("version")),
                                     check_path(req.get("path")))}
    if cmd == "jobs":
        return {"jobs": list_jobs()}
    if cmd == "job":
        return {"job": get_job(req.get("id"))}
    raise Refused("That command isn't allowed.")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                raise Refused("Request too large.")
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise Refused("Malformed request.")
            reply = {"ok": True, **dispatch(req)}
        except Busy:
            reply = {"ok": False, "busy": True,
                     "error": "HashBackup is busy with another command, "
                              "such as a restore. Try again shortly."}
        except Refused as e:
            reply = {"ok": False, "error": str(e)}
        except ValueError:
            reply = {"ok": False, "error": "Malformed request."}
        except Exception as e:  # noqa: BLE001
            log(f"error: {e!r}")
            reply = {"ok": False, "error": f"Helper error: {e}"}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    if not os.access(HB_BIN, os.X_OK):
        log(f"WARNING: {HB_BIN} is missing or not executable; check the hb binary mount")
    if not os.path.exists(os.path.join(BACKUP_DIR, "key.conf")):
        log(f"WARNING: no key.conf in {BACKUP_DIR}; check the backup directory mount")
    load_jobs()
    os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    server = Server(SOCKET_PATH, Handler)
    # The socket lives in a volume shared only with the web container.
    os.chmod(SOCKET_PATH, 0o666)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log(f"listening on {SOCKET_PATH}; backup dir {BACKUP_DIR}; restores go to {RESTORE_ROOT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
