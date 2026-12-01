"""Outbound delivery: Apprise notifications and Healthchecks-style pings.

Nothing here logs or returns a raw target/ping URL; they contain secrets.
"""
import copy
import logging
import socket
import sys
import urllib.error
import urllib.request

import apprise

from .settings import redact


# Apprise logs target URLs/hosts; keep it silent and off the last-resort handler.
_apprise_log = logging.getLogger("apprise")
_apprise_log.setLevel(logging.CRITICAL + 1)
_apprise_log.addHandler(logging.NullHandler())
_apprise_log.propagate = False


def _log(msg):
    print(f"hb-alerts: {msg}", file=sys.stderr, flush=True)


def apprise_notifier(urls):
    def notify(title, body):
        try:
            ap = apprise.Apprise()
            loaded = 0
            for url in urls:
                if ap.add(url):
                    loaded += 1
                else:
                    _log(f"notification target {redact(url)} couldn't be loaded; skipping it")
            if not loaded:
                return False
            return bool(ap.notify(title=title, body=body))
        except Exception as exc:
            _log(f"notification failed ({type(exc).__name__})")
            return False

    return notify


def send_pending(state, notify):
    """Send queued events oldest first; stop at the first failure.

    ``notify is None`` means no targets are configured: events are dropped.
    """
    out = copy.deepcopy(state)
    if notify is None:
        out["pending"] = []
        return out
    pending = out.get("pending", [])
    while pending:
        event = pending[0]
        if not notify(event["title"], event["body"]):
            break
        pending.pop(0)
    return out


def ping_url_for(state, settings, result_kind):
    kind = state.get("last_result") if result_kind == "busy" else result_kind
    if kind == "ok":
        return settings.get("ping_url", "")
    if kind in ("overdue", "error"):
        return settings.get("fail_ping_url", "")
    return ""


def ping(url, timeout=10):
    """GET ``url``. Returns (ok, error_text); never raises, never echoes the URL."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "hb-ui-alerts"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return True, None
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (socket.timeout, TimeoutError):
        return False, "timed out"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            return False, "timed out"
        return False, "connection failed"
    except ValueError:
        return False, "invalid URL"
    except Exception as exc:
        return False, f"request failed ({type(exc).__name__})"


def _test_target(target, notify_factory, name):
    try:
        ok = notify_factory([target["url"]])(
            "hb-ui test notification",
            f"Test notification from hb-ui{f' ({name})' if name else ''}.",
        )
        error = None if ok else "send failed"
    except Exception as exc:
        ok, error = False, f"send failed ({type(exc).__name__})"
    return {"id": target["id"], "target": redact(target["url"]), "ok": bool(ok), "error": error}


def test_all(settings, notify_factory=apprise_notifier, pinger=ping, target_id=None):
    targets = settings.get("targets", [])
    if target_id is not None:
        targets = [t for t in targets if t["id"] == target_id]
    name = settings.get("name", "")
    results = {"targets": [_test_target(t, notify_factory, name) for t in targets], "pings": []}
    for which in ("ping_url", "fail_ping_url"):
        url = settings.get(which, "")
        if url:
            ok, error = pinger(url)
            results["pings"].append({"which": which, "ok": ok, "error": error})
    return results
