"""
hb-ui web app. Runs unprivileged with no access to the backup; everything
goes through the helper's Unix socket.
"""
import hmac
import json
import os
import re
import socket
import threading
import time
from urllib.parse import quote

from flask import Flask, Response, jsonify, render_template, request

SOCKET_PATH = os.environ.get("HB_SOCKET", "/run/hbui/helper.sock")
START_PATH = os.environ.get("HB_START_PATH", "/")
UI_USER = os.environ.get("UI_USER", "admin")
UI_PASSWORD = os.environ.get("UI_PASSWORD", "")
AUTH_OFF = os.environ.get("UI_AUTH", "on").strip().lower() == "off"
CACHE_TTL = int(os.environ.get("HB_CACHE_TTL", "300"))

if not UI_PASSWORD and not AUTH_OFF:
    raise SystemExit("hb-ui: set UI_PASSWORD, or UI_AUTH=off if your reverse proxy handles login.")

app = Flask(__name__)


# ---------------------------------------------------------------- helper client

class HelperError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def call_helper(payload, timeout=300):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(SOCKET_PATH)
            s.sendall(json.dumps(payload).encode() + b"\n")
            chunks = []
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
    except (FileNotFoundError, ConnectionRefusedError):
        raise HelperError("Can't reach the helper container. Check that hb-helper is running.", 503)
    except socket.timeout:
        raise HelperError("HashBackup took too long to answer.", 504)
    try:
        reply = json.loads(b"".join(chunks))
    except ValueError:
        raise HelperError("The helper sent a reply that couldn't be read.")
    if not reply.get("ok"):
        raise HelperError(reply.get("error", "The helper refused the request."),
                          409 if reply.get("busy") else 400)
    return reply


def hb_failed(reply):
    return reply.get("timed_out") or (reply.get("code") not in (0, None) and not reply.get("truncated"))


def tail(lines, n=15):
    return [l for l in lines if l.strip()][-n:]


# ---------------------------------------------------------------- parsing hb output

# Long listing as hb prints it, e.g.
#   992 drwxr-xr-x 1 0 0 0 2024-02-10 19:35:43 2026-08-08 23:27:35 /usr
#   992 lrwxrwxrwx 1 0 0 33 2026-08-08 05:58:06 2026-08-08 23:27:55 /vmlinuz -> boot/vmlinuz-6.12
#   992 drwxrwxrwt 1 0 0 0 2026-08-08 23:27:32 2026-08-08 23:27:35 /tmp (partial)
# The leading backup version is optional so a plain ls -l style line also parses.
MODE_LINE = re.compile(r"^\s*(?:(\d+)\s+)?([-dlcbps])[-rwxsStT]{9}[.+@]?\s+(.*?)\s(/.*)$")
NOTE_SUFFIX = re.compile(r"\s\(([a-z][a-z ]*)\)$")
PLAIN_PATH = re.compile(r"^(/.*)$")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?")
SIZE_TOKEN = re.compile(r"^\d[\d.,]*[KMGTP]?i?B?$", re.I)
UNIT_TOKEN = re.compile(r"^[KMGTP]?i?B$", re.I)
VERSION_ROW = re.compile(r"^\s*(\d+)\s+(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)\s*(.*)$")
MOST_RECENT = re.compile(r"most recent backup version:?\s*(\d+)", re.I)
KINDS = {"d": "dir", "l": "link"}


def parse_details(middle):
    date = ISO_DATE.search(middle)
    toks = (middle[:date.start()] if date else middle).split()
    size_idx = next((i for i in range(len(toks) - 1, -1, -1) if SIZE_TOKEN.match(toks[i])), None)
    size = toks[size_idx] if size_idx is not None else None
    if size is not None and size_idx + 1 < len(toks) and UNIT_TOKEN.match(toks[size_idx + 1]):
        size += " " + toks[size_idx + 1]  # "1.2 MB"
        size_idx += 1
    if date:
        when = date.group(0)
    elif size_idx is not None:
        when = " ".join(toks[size_idx + 1:]) or None
    else:
        when = None
    return size, when


def parse_ls(lines):
    """Map of backup path -> entry, plus any non-listing lines hb printed."""
    entries, other = {}, []
    for raw in lines:
        line = raw.rstrip()
        m = MODE_LINE.match(line)
        if m:
            ver, kind, middle, path = m.groups()
            note = None
            n = NOTE_SUFFIX.search(path)
            if n:
                note, path = n.group(1), path[:n.start()]
            target = None
            if kind == "l" and " -> " in path:
                path, target = path.split(" -> ", 1)
            size, when = parse_details(middle)
            entries[path.rstrip("/") or "/"] = {"type": KINDS.get(kind, "file"), "size": size,
                                                "date": when, "target": target, "note": note,
                                                "saved_in": int(ver) if ver else None}
            continue
        m = PLAIN_PATH.match(line)
        if m:
            entries[m.group(1).rstrip("/") or "/"] = {"type": None}
        elif line:
            other.append(line)
    return entries, other


def children_of(entries, d):
    """Immediate children of d. Works whether hb ls is recursive or not:
    deeper paths imply that their first segment is a directory."""
    prefix = "/" if d == "/" else d + "/"
    out, recursive = {}, False
    for p, e in entries.items():
        if p == d or not p.startswith(prefix) or len(p) == len(prefix):
            continue
        name, sep, _ = p[len(prefix):].partition("/")
        child = prefix + name
        if sep:
            recursive = True
            out.setdefault(child, {"name": name, "path": child})["type"] = "dir"
        else:
            cur = out.get(child, {})
            out[child] = {"name": name, "path": child,
                          "type": cur.get("type") if cur.get("type") == "dir" else e.get("type"),
                          "size": e.get("size"), "date": e.get("date"), "target": e.get("target"),
                          "note": e.get("note"), "saved_in": e.get("saved_in")}
    for e in out.values():
        e["type"] = e.get("type") or "file"
    ordered = sorted(out.values(), key=lambda e: (e["type"] != "dir", e["name"].casefold()))
    return ordered, recursive


def norm_path(p):
    if not isinstance(p, str) or not p.startswith("/") or any(c in p for c in "\x00\n\r"):
        raise HelperError("Path must be an absolute path.", 400)
    parts = [x for x in p.split("/") if x]
    if any(x in (".", "..") for x in parts):
        raise HelperError("Path can't contain '.' or '..' segments.", 400)
    return "/" + "/".join(parts)


def parse_version(raw):
    if raw in (None, "", "latest"):
        return None
    if not str(raw).isdigit():
        raise HelperError("Version must be a whole number.", 400)
    return int(raw)


# ---------------------------------------------------------------- listing cache

_cache, _cache_lock = {}, threading.Lock()


def cache_get(version, path):
    """Exact hit, or a complete recursive listing of an ancestor we can reuse."""
    now, p = time.time(), path
    with _cache_lock:
        while True:
            hit = _cache.get((version, p))
            if hit and now - hit["at"] < CACHE_TTL and (
                    p == path or (hit["recursive"] and not hit["truncated"])):
                return hit
            if p == "/":
                return None
            p = p.rsplit("/", 1)[0] or "/"


def cache_put(version, path, value):
    with _cache_lock:
        if len(_cache) >= 128:
            del _cache[min(_cache, key=lambda k: _cache[k]["at"])]
        _cache[(version, path)] = value


# ---------------------------------------------------------------- auth & headers

@app.before_request
def guard():
    if request.method == "POST" and request.headers.get("X-HBUI") != "1":
        return jsonify(error="Missing request header."), 403  # blocks cross-site form posts
    if AUTH_OFF:
        return None
    a = request.authorization
    ok = (a is not None and a.type == "basic"
          and hmac.compare_digest((a.username or "").encode(), UI_USER.encode())
          and hmac.compare_digest((a.password or "").encode(), UI_PASSWORD.encode()))
    if not ok:
        return Response("Log in to browse backups.", 401,
                        {"WWW-Authenticate": 'Basic realm="HashBackup", charset="UTF-8"'})
    return None


@app.after_request
def headers(resp):
    resp.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(HelperError)
def helper_error(e):
    return jsonify(error=str(e)), e.status


# ---------------------------------------------------------------- routes

@app.get("/")
def index():
    return render_template("index.html", start_path=norm_path(START_PATH))


def parse_version_table(lines):
    """hb's pipe-separated table:
    Version | Owner  |     Backup Start    |      Backup End     |  Time  | Files | File Space | HB #
       11   | 0 root | 2023-12-10 00:00:10 | 2023-12-10 00:01:51 | 1m 41s |  7253 |    45 MB   | 3077
    """
    header = None
    rows = []
    for line in lines:
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.split("|")]
        if header is None:
            if cells and cells[0].lower() == "version":
                header = [c.lower() for c in cells]
            continue
        if not cells[0].isdigit():
            continue  # the ----+---- rule, or anything unexpected
        rec = dict(zip(header, cells))
        files, space = rec.get("files", ""), rec.get("file space", "")
        details = ", ".join(x for x in (
            f"{files} file{'s' if files != '1' else ''}" if files else "",
            space) if x)
        rows.append({"version": int(cells[0]),
                     "date": rec.get("backup start") or rec.get("backup date") or None,
                     "details": details})
    return rows


@app.get("/api/versions")
def versions():
    reply = call_helper({"cmd": "versions"})
    lines = reply["lines"]
    if hb_failed(reply):
        raise HelperError("hb versions failed: " + " / ".join(tail(lines, 4)))
    rows = parse_version_table(lines) or [
        {"version": int(m.group(1)), "date": m.group(2), "details": m.group(3).strip()}
        for m in map(VERSION_ROW.match, lines) if m]
    if not rows:
        latest = next((int(m.group(1)) for m in map(MOST_RECENT.search, lines) if m), None)
        if latest is not None:
            rows = [{"version": v, "date": None, "details": ""}
                    for v in range(latest, max(-1, latest - 500), -1)]
    rows.sort(key=lambda r: r["version"], reverse=True)
    return jsonify(versions=rows, raw=lines if not rows else [])


@app.get("/api/stats")
def stats():
    reply = call_helper({"cmd": "stats"})
    return jsonify(text="\n".join(reply["lines"]), failed=bool(hb_failed(reply)))


def get_listing(version, path):
    """Immediate children of path in a version, via the cache when possible."""
    hit = cache_get(version, path)
    if hit is None:
        reply = call_helper({"cmd": "ls", "version": version, "path": path})
        if hb_failed(reply):
            msg = "HashBackup took too long to list this folder." if reply.get("timed_out") \
                else "hb ls failed: " + " / ".join(tail(reply["lines"], 4))
            raise HelperError(msg)
        entries, other = parse_ls(reply["lines"])
        _, recursive = children_of(entries, path)
        hit = {"at": time.time(), "entries": entries, "other": other,
               "truncated": reply["truncated"], "recursive": recursive}
        cache_put(version, path, hit)
    kids, _ = children_of(hit["entries"], path)
    return kids, hit["truncated"], hit["other"]


@app.get("/api/ls")
def ls():
    version = parse_version(request.args.get("version"))
    path = norm_path(request.args.get("path") or "/")
    kids, truncated, other = get_listing(version, path)
    return jsonify(path=path, version=version, entries=kids, truncated=truncated,
                   messages=tail(other, 6) if not kids else [])


def _order(v):
    return float("inf") if v is None else v


@app.get("/api/compare")
def compare():
    """Changes in one folder between two versions (this folder only, not recursive)."""
    path = norm_path(request.args.get("path") or "/")
    a, b = parse_version(request.args.get("a")), parse_version(request.args.get("b"))
    old, new = sorted((a, b), key=_order)
    if old == new:
        raise HelperError("Pick two different versions to compare.", 400)
    old_kids, t1, _ = get_listing(old, path)
    new_kids, t2, _ = get_listing(new, path)
    before = {e["name"]: e for e in old_kids}
    after = {e["name"]: e for e in new_kids}
    changes = []
    for name in set(before) | set(after):
        o, n = before.get(name), after.get(name)
        if o and not n:
            changes.append({**o, "change": "removed", "version": old})
        elif n and not o:
            changes.append({**n, "change": "added", "version": new})
        else:
            differs = any(o.get(k) != n.get(k) for k in ("type", "size", "date", "target"))
            if o.get("saved_in") is not None and n.get("saved_in") is not None:
                differs = differs or o["saved_in"] != n["saved_in"]
            # Folders are listed so you can drill in; their own timestamps change too
            # often to be a useful "changed" signal.
            if n["type"] == "dir":
                changes.append({**n, "change": "changed" if differs else None, "version": new})
            elif differs:
                changes.append({**n, "change": "changed", "version": new})
    changes.sort(key=lambda e: (e["type"] != "dir", e["name"].casefold()))
    return jsonify(path=path, old=old, new=new, entries=changes, truncated=t1 or t2)


@app.get("/api/history")
def history():
    path = norm_path(request.args.get("path") or "/")
    if path == "/":
        raise HelperError("Pick a file to see its history.", 400)
    reply = call_helper({"cmd": "history", "path": path})
    if hb_failed(reply):
        raise HelperError("hb ls -a failed: " + " / ".join(tail(reply["lines"], 4)))
    copies = {}
    for raw in reply["lines"]:
        entries, _ = parse_ls([raw])
        e = entries.get(path)
        if e and e.get("saved_in") is not None:
            copies[e["saved_in"]] = e
    rows = [{**e, "saved_in": v} for v, e in sorted(copies.items(), reverse=True)]
    return jsonify(path=path, copies=rows, truncated=reply["truncated"])


@app.post("/api/download")
def download():
    body = request.get_json(silent=True) or {}
    version = parse_version(body.get("version"))
    path = norm_path(body.get("path"))
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(660)
        s.connect(SOCKET_PATH)
        s.sendall(json.dumps({"cmd": "download", "version": version, "path": path}).encode() + b"\n")
        f = s.makefile("rb")
        header = json.loads(f.readline() or b"{}")
    except (FileNotFoundError, ConnectionRefusedError):
        s.close()
        raise HelperError("Can't reach the helper container. Check that hb-helper is running.", 503)
    except (socket.timeout, ValueError):
        s.close()
        raise HelperError("The helper didn't answer the download request.")
    if not header.get("ok"):
        s.close()
        raise HelperError(header.get("error", "The helper refused the download."),
                          409 if header.get("busy") else 400)
    size = int(header["size"])

    def stream():
        left = size
        try:
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk
        finally:
            f.close()
            s.close()

    name = header.get("name") or "download"
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", name) or "download"
    return Response(stream(), mimetype="application/octet-stream", headers={
        "Content-Length": str(size),
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
    })


@app.post("/api/restore")
def restore():
    body = request.get_json(silent=True) or {}
    version = parse_version(body.get("version"))
    path = norm_path(body.get("path"))
    if path == "/":
        raise HelperError("Restoring the whole backup from here isn't supported. Pick a folder.", 400)
    return jsonify(call_helper({"cmd": "restore", "version": version, "path": path})["job"])


@app.get("/api/jobs")
def jobs():
    reply = call_helper({"cmd": "jobs"}, timeout=10)
    return jsonify(jobs=reply["jobs"], download_max=reply.get("download_max", 0))


@app.get("/api/jobs/<jid>")
def job(jid):
    return jsonify(call_helper({"cmd": "job", "id": jid}, timeout=10)["job"])


@app.post("/api/jobs/<jid>/cancel")
def cancel(jid):
    return jsonify(call_helper({"cmd": "cancel", "id": jid}, timeout=10))


@app.post("/api/jobs/<jid>/delete")
def delete(jid):
    return jsonify(call_helper({"cmd": "delete", "id": jid}, timeout=120))
