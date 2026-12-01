"""Alert state machine: pure functions, no I/O, no clock reads, no network.

State is a JSON-serialisable dict (ISO strings for times, lists not sets).
"""
import copy
from datetime import datetime, timedelta, timezone

from hbversions import parse_versions, to_utc

_FINISHED = ("done", "failed", "cancelled")
_SEEN_CAP = 500
_PUBLIC_ERRORS = ("No backups yet", "Couldn't read the date of the newest backup")


def _hb_failed(reply):
    return reply.get("timed_out") or (reply.get("code") not in (0, None) and not reply.get("truncated"))


def classify(reply, error):
    """Turn a helper `versions` reply (or a transport error) into a check result."""
    def bad(msg):
        return {"kind": "error", "newest": None, "error": msg}

    if reply is None:
        return bad(error or "No reply from the helper")
    if reply.get("busy"):
        return {"kind": "busy", "newest": None, "error": None}
    if not reply.get("ok"):
        return bad(reply.get("error") or error or "The helper reported an error")
    lines = reply.get("lines") or []
    if _hb_failed(reply):
        tail = [l.strip() for l in lines if l.strip()][-4:]
        if tail:
            return bad(" / ".join(tail))
        return bad("hb timed out" if reply.get("timed_out") else f"hb failed (exit code {reply.get('code')})")
    rows = parse_versions(lines)
    if not rows:
        return {"kind": "ok", "newest": None, "error": None}
    top = rows[0]
    start = to_utc(top.get("date"), reply.get("tz"), reply.get("utc_offset"))
    return {"kind": "ok", "error": None,
            "newest": {"version": top["version"], "start_utc": start.isoformat() if start else None}}


def new_state():
    return {"initialized": False, "overdue": False, "error": False, "fail_count": 0,
            "newest_version": None, "newest_start_utc": None, "seen_jobs": [], "pending": [],
            "last_check_utc": None, "last_result": "unknown", "last_error": None}


def _parse_iso(value):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _duration(job):
    try:
        secs = int((datetime.fromisoformat(job["finished"]) - datetime.fromisoformat(job["started"])).total_seconds())
    except (KeyError, TypeError, ValueError):
        return None
    if secs < 0:
        return None
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s" if m else f"{s}s"


def _event(state, settings, kind, summary, body):
    state["pending"].append({"kind": kind, "title": f"hb-ui: {settings['name']}: {summary}", "body": body})


def _restore_events(state, settings, jobs):
    first = not state["initialized"]
    seen = set(state["seen_jobs"])
    for j in jobs:
        if j.get("status") not in _FINISHED or j["id"] in seen:
            continue
        if not first and settings.get("restore_alerts") and j["status"] != "cancelled":
            version = f"version {j['version']}" if j.get("version") is not None else "the latest version"
            result = "completed" if j["status"] == "done" else "failed"
            body = f"Restore of {version} {result}."
            dur = _duration(j)
            if dur:
                body += f" It took {dur}."
            if j.get("folder"):
                body += f" Destination folder: {j['folder']}."
            if settings.get("include_paths"):
                body += f" Path: {j.get('path')}."
            _event(state, settings, "restore", f"restore {result}", body)
    # Merge, don't replace: the helper lists only recent jobs, so an old job can
    # reappear after another is deleted and must not be announced twice.
    merged = list(state["seen_jobs"])
    merged += [j["id"] for j in jobs if j.get("status") in _FINISHED and j["id"] not in seen]
    state["seen_jobs"] = merged[-_SEEN_CAP:]
    state["initialized"] = True


def _check_overdue(state, settings, newest, now):
    start = _parse_iso(newest["start_utc"]) if newest and newest.get("start_utc") else None
    if start is None or start > now:
        state["last_result"] = "unknown"
        state["last_error"] = "Couldn't read the date of the newest backup"
        return
    state["newest_version"] = newest["version"]
    state["newest_start_utc"] = start.isoformat()
    hours = (now - start).total_seconds() / 3600
    over = (now - start) > timedelta(hours=settings["overdue_hours"])
    if over and not state["overdue"]:
        _event(state, settings, "overdue", "backup overdue",
               f"The last backup was {round(hours)} hours ago (limit {settings['overdue_hours']} hours). "
               f"The newest is version {newest['version']}, started {start.strftime('%Y-%m-%d %H:%M')} UTC.")
    elif not over and state["overdue"]:
        _event(state, settings, "overdue_cleared", "backup back on schedule",
               f"A new backup, version {newest['version']}, has completed and is within the limit.")
    state["overdue"] = over
    state["last_result"] = "overdue" if over else "ok"


def evaluate(state, settings, result, jobs, now):
    """Advance the state for one check; returns a new state dict."""
    st = copy.deepcopy(state)
    if result["kind"] == "busy":
        return st
    st["last_check_utc"] = now.isoformat()
    if result["kind"] == "error":
        st["fail_count"] += 1
        st["last_error"] = result["error"]
        if not st["error"] and st["fail_count"] >= settings["fail_checks"]:
            st["error"] = True
            _event(st, settings, "error", "can't check backups",
                   f"The last {st['fail_count']} checks failed. Last error: {result['error']}")
        if st["error"]:
            st["last_result"] = "error"
    else:
        st["fail_count"] = 0
        st["last_error"] = None
        if st["error"]:
            st["error"] = False
            _event(st, settings, "error_cleared", "checks working again",
                   "Backup checks are working again.")
        newest = result.get("newest")
        if newest is None:
            st["last_result"] = "unknown"
            st["last_error"] = "No backups yet"
        else:
            _check_overdue(st, settings, newest, now)
    if jobs is not None:
        _restore_events(st, settings, jobs)
    return st


def evaluate_jobs(state, settings, jobs):
    """Advance the state for a restore-list change alone; returns a new state
    dict. The backup check result is left as it is."""
    st = copy.deepcopy(state)
    _restore_events(st, settings, jobs)
    return st


def health(state, settings, now):
    """Return (http status, body) for the /health endpoint."""
    start = _parse_iso(state.get("newest_start_utc"))
    age = round((now - start).total_seconds() / 3600, 1) if start else None
    status = state["last_result"]
    err = state.get("last_error")
    if err and err not in _PUBLIC_ERRORS:
        err = "HashBackup couldn't be read"  # raw hb output may contain paths
    body = {"status": status, "newest_version": state.get("newest_version"),
            "newest_backup_utc": state.get("newest_start_utc"), "age_hours": age,
            "overdue_hours": settings["overdue_hours"], "last_check_utc": state.get("last_check_utc"),
            "last_error": err}
    return (503 if status in ("overdue", "error") else 200), body
