"""Alert settings: defaults, validation, redaction and atomic storage."""
import copy
import json
import os
import secrets
import socket
import sys
import tempfile
from urllib.parse import urlsplit

DEFAULTS = {
    "name": socket.gethostname(),
    "overdue_hours": 26,
    "check_minutes": 15,
    "fail_checks": 3,
    "restore_alerts": True,
    "include_paths": False,
    "ping_url": "",
    "fail_ping_url": "",
    "targets": [],
}

_RANGES = {"overdue_hours": (1, 720), "check_minutes": (1, 1440), "fail_checks": (1, 100)}
_BOOLS = ("restore_alerts", "include_paths")
_PINGS = ("ping_url", "fail_ping_url")


class SettingsError(Exception):
    pass


def apprise_valid(url):
    import apprise
    return bool(apprise.Apprise().add(url))


def _to_int(value):
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value.strip())
    raise ValueError


def _http_url(value):
    try:
        parts = urlsplit(value)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def validate(changes, current, is_valid_target=apprise_valid):
    merged = copy.deepcopy(current)
    errors = {}

    if "name" in changes:
        name = changes["name"]
        if isinstance(name, str) and 1 <= len(name.strip()) and len(name.strip()) <= 64:
            merged["name"] = name.strip()
        else:
            errors["name"] = "Name must be 1-64 characters."

    for key, (lo, hi) in _RANGES.items():
        if key in changes:
            try:
                n = _to_int(changes[key])
                if not lo <= n <= hi:
                    raise ValueError
                merged[key] = n
            except (ValueError, TypeError):
                errors[key] = f"Must be a whole number from {lo} to {hi}."

    for key in _BOOLS:
        if key in changes:
            if isinstance(changes[key], bool):
                merged[key] = changes[key]
            else:
                errors[key] = "Must be true or false."

    for key in _PINGS:
        if key in changes:
            value = changes[key]
            if value == "":
                merged[key] = ""
            elif isinstance(value, str) and _http_url(value.strip()):
                merged[key] = value.strip()
            else:
                errors[key] = "Must be an http or https URL."

    remove = changes.get("remove_targets") or []
    if remove:
        merged["targets"] = [t for t in merged["targets"] if t["id"] not in set(remove)]

    for i, url in enumerate(changes.get("add_targets") or []):
        ok = False
        if isinstance(url, str) and url.strip():
            try:
                ok = bool(is_valid_target(url.strip()))
            except Exception:
                ok = False
        if ok:
            merged["targets"].append({"id": secrets.token_hex(4), "url": url.strip()})
        else:
            errors[f"add_targets.{i}"] = "Not a valid notification URL."

    if errors:
        return copy.deepcopy(current), errors
    return merged, errors


def redact(url):
    if not url:
        return ""
    tail = url[-4:]
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return "…" + tail
    if parts.scheme and host:
        return f"{parts.scheme}://{host}/…{tail}"
    return "…" + tail


def public_view(settings):
    view = copy.deepcopy(settings)
    view["targets"] = [{"id": t["id"], "target": redact(t["url"])} for t in settings.get("targets", [])]
    for key in _PINGS:
        view[key] = redact(settings.get(key, ""))
    return view


def load(path):
    result = copy.deepcopy(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("settings file is not an object")
    except FileNotFoundError:
        return result
    except (OSError, ValueError) as e:
        print(f"hb-alerts: ignoring unreadable settings file {path}: {e}", file=sys.stderr)
        return result
    for key in DEFAULTS:
        if key in data:
            result[key] = data[key]
    return result


def save(path, settings):
    directory = os.path.dirname(os.path.abspath(path))
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".settings-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as e:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise SettingsError(f"Can't save settings: {e}") from e
