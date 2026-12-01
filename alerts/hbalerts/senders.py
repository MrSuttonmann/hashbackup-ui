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


def new_apprise():
    """An Apprise instance that keeps its persistent store in memory, so it
    never writes under ~ (hb-alerts has a read-only root and no home)."""
    return apprise.Apprise(asset=apprise.AppriseAsset(storage_mode="memory"))


def apprise_notifier(urls):
    def notify(title, body):
        try:
            ap = new_apprise()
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


def _sent_to(event):
    ids = event.get("sent_to")
    if not isinstance(ids, list):
        return []
    return [i for i in ids if isinstance(i, str)]


def send_pending(state, targets, notify_factory):
    """Deliver queued events to each target that hasn't had them yet.

    ``targets`` is the current list of {"id", "url"}; ``notify_factory([url])``
    returns notify(title, body) -> bool, one Apprise instance per target, so
    success is known per target. Each event records the target ids it reached
    in ``sent_to`` and is done once every *current* target has it (targets
    removed from settings no longer count). A target that fails is not tried
    again in this pass, so it gets events in order and a broken target costs
    one timeout per check, while the other targets still get later events.

    No targets: pending events are dropped. Returns (new state, report) where
    report is {"sent": deliveries, "failed": failed attempts, "error": str|None}.
    """
    out = copy.deepcopy(state)
    report = {"sent": 0, "failed": 0, "error": None}
    if not targets:
        out["pending"] = []
        return out, report
    current = [t["id"] for t in targets]
    notifiers, broken, exc_name = {}, set(), None
    remaining = []
    for event in out.get("pending", []):
        if not isinstance(event, dict):
            continue
        done = [i for i in _sent_to(event) if i in current]
        for t in targets:
            if t["id"] in done or t["id"] in broken:
                continue
            try:
                if t["id"] not in notifiers:
                    notifiers[t["id"]] = notify_factory([t["url"]])
                ok = bool(notifiers[t["id"]](event.get("title", ""), event.get("body", "")))
            except Exception as exc:  # noqa: BLE001 - one target must not stop the rest
                _log(f"notification to {redact(t['url'])} failed ({type(exc).__name__})")
                exc_name, ok = type(exc).__name__, False
            if ok:
                done.append(t["id"])
                report["sent"] += 1
            else:
                broken.add(t["id"])
                report["failed"] += 1
        event["sent_to"] = done
        if not all(i in done for i in current):
            remaining.append(event)
    out["pending"] = remaining
    if broken:
        report["error"] = exc_name or f"{len(broken)} target(s) failed"
    return out, report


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


TEST_KINDS = ("notify", "ping")


def test_all(settings, kind, notify_factory=apprise_notifier, pinger=ping, target_id=None):
    """Send a test. ``kind`` "notify": every target (or the one with
    ``target_id``), no pings. ``kind`` "ping": the failure ping first and the
    OK ping last, so a Healthchecks-style monitor ends up "up"."""
    if kind not in TEST_KINDS:
        raise ValueError("Test kind must be \"notify\" or \"ping\".")
    results = {"kind": kind, "targets": [], "pings": []}
    if kind == "notify":
        targets = settings.get("targets", [])
        if target_id is not None:
            targets = [t for t in targets if t["id"] == target_id]
        name = settings.get("name", "")
        results["targets"] = [_test_target(t, notify_factory, name) for t in targets]
        return results
    for which in ("fail_ping_url", "ping_url"):
        url = settings.get(which, "")
        if url:
            ok, error = pinger(url)
            results["pings"].append({"which": which, "ok": ok, "error": error})
    if len(results["pings"]) == 2:
        results["note"] = ("The failure ping was sent first and the OK ping last, "
                           "so your monitor should end up showing as up.")
    return results
