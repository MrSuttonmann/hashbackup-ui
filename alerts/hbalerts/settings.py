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
    from .senders import new_apprise  # imports apprise; only needed when adding targets
    return bool(new_apprise().add(url))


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

    remove = changes.get("remove_targets", [])
    if not isinstance(remove, list) or not all(isinstance(r, str) for r in remove):
        errors["remove_targets"] = "Must be a list of target ids."
    elif remove:
        gone = set(remove)
        merged["targets"] = [t for t in merged["targets"] if t["id"] not in gone]

    add = changes.get("add_targets", [])
    if not isinstance(add, list):
        errors["add_targets"] = "Must be a list of notification URLs."
        add = []
    for i, url in enumerate(add):
        if isinstance(url, str) and url.strip() and is_valid_target(url.strip()):
            merged["targets"].append({"id": secrets.token_hex(4), "url": url.strip()})
        else:
            errors[f"add_targets.{i}"] = "Not a valid notification URL."

    if errors:
        return copy.deepcopy(current), errors
    return merged, errors


def redact(url):
    """Show scheme, a domain-like host and the last 4 chars; never the full URL.

    Hosts that don't look like domains (tokens, ids, bot credentials) are hidden.
    """
    if not url:
        return ""
    tail = url[-4:]
    try:
        parts = urlsplit(url)
    except ValueError:
        return "…" + tail
    if not parts.scheme:
        return "…" + tail
    host = parts.netloc.rpartition("@")[2]
    name, sep, port = host.rpartition(":")
    if sep and port.isdigit():
        host = name
    if "." in host and ":" not in host and "@" not in host and len(host) <= 64:
        return f"{parts.scheme}://{host}/…{tail}"
    return f"{parts.scheme}://…{tail}"


def public_view(settings):
    view = copy.deepcopy(settings)
    view["targets"] = [{"id": t["id"], "target": redact(t["url"])} for t in settings.get("targets", [])]
    for key in _PINGS:
        view[key] = redact(settings.get(key, ""))
    return view


def _clean_targets(value):
    if not isinstance(value, list):
        return None
    out = []
    for t in value:
        if (isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"]
                and isinstance(t.get("url"), str) and t["url"]):
            out.append({"id": t["id"], "url": t["url"]})
    return out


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
        if key not in data:
            continue
        if key == "targets":
            cleaned = _clean_targets(data[key])
            if cleaned is None or len(cleaned) != len(data[key]):
                print("hb-alerts: dropped malformed targets in settings file", file=sys.stderr)
            if cleaned is not None:
                result[key] = cleaned
            continue
        merged, errors = validate({key: data[key]}, DEFAULTS, lambda u: True)
        if errors:
            print(f"hb-alerts: invalid {key} in settings file, using default", file=sys.stderr)
        else:
            result[key] = merged[key]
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
