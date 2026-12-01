"""Shared parsing of `hb versions` output and local-time conversion."""
import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

VERSION_ROW = re.compile(r"^\s*(\d+)\s+(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)\s*(.*)$")
MOST_RECENT = re.compile(r"most recent backup version:?\s*(\d+)", re.I)
LOCAL_TIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?$")


def _row(version, date=None, end=None, duration=None, files=None, space=None, details=""):
    return {"version": version, "date": date, "end": end, "duration": duration,
            "files": files, "space": space, "details": details}


def _parse_table(lines):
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
        rows.append(_row(int(cells[0]),
                         date=rec.get("backup start") or rec.get("backup date") or None,
                         end=rec.get("backup end") or None,
                         duration=rec.get("time") or None,
                         files=files or None, space=space or None,
                         details=details))
    return rows


def parse_versions(lines):
    """Parse `hb versions` output into rows, newest first."""
    rows = _parse_table(lines) or [
        _row(int(m.group(1)), date=m.group(2), details=m.group(3).strip())
        for m in map(VERSION_ROW.match, lines) if m]
    if not rows:
        latest = next((int(m.group(1)) for m in map(MOST_RECENT.search, lines) if m), None)
        if latest is not None:
            rows = [_row(v) for v in range(latest, max(-1, latest - 500), -1)]
    rows.sort(key=lambda r: r["version"], reverse=True)
    return rows


def to_utc(local, tz, utc_offset):
    """Convert a naive local timestamp to an aware UTC datetime.

    Uses the named zone `tz` if it resolves, else the fixed `utc_offset`
    (seconds east of UTC), else treats the time as UTC. None if unparsable.
    """
    m = LOCAL_TIME.match((local or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(g) if g else 0 for g in m.groups())
    try:
        naive = datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None
    zone = None
    if tz and ZoneInfo is not None:
        try:
            zone = ZoneInfo(tz)
        except Exception:
            zone = None
    if zone is None:
        zone = timezone(timedelta(seconds=utc_offset or 0))
    return naive.replace(tzinfo=zone).astimezone(timezone.utc)
