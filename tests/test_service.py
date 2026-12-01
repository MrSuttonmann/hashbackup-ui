import http.client
import json
import os
import socket
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from hbalerts import service, settings as settings_mod
from hbalerts.service import Service

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
HAS_PEERCRED = hasattr(socket, "SO_PEERCRED")
needs_peercred = pytest.mark.skipif(not HAS_PEERCRED, reason="needs Unix sockets with SO_PEERCRED")


def table(version, start):
    stamp = start.strftime("%Y-%m-%d %H:%M:%S")
    return [
        "Version | Owner  |     Backup Start    |      Backup End     |  Time  | Files | File Space | HB #",
        "--------+--------+---------------------+---------------------+--------+-------+------------+-----",
        f"   {version}   | 0 root | {stamp} | {stamp} | 1m 41s |  7253 |    45 MB   | 3077",
    ]


class FakeHelper:
    def __init__(self, hours_ago=1, version=5, jobs=None, versions_reply=None, raise_exc=None):
        self.calls = []
        self.hours_ago, self.version = hours_ago, version
        self.jobs = [] if jobs is None else jobs
        self.versions_reply = versions_reply
        self.raise_exc = raise_exc

    def __call__(self, req):
        self.calls.append(req["cmd"])
        if self.raise_exc:
            raise self.raise_exc
        if req["cmd"] == "versions":
            if self.versions_reply is not None:
                return self.versions_reply
            start = NOW - timedelta(hours=self.hours_ago)
            return {"ok": True, "lines": table(self.version, start), "code": 0, "tz": "UTC", "utc_offset": 0}
        if req["cmd"] == "jobs":
            return {"ok": True, "jobs": self.jobs}
        if req["cmd"] == "jobs_wait":
            return {"ok": True, "jobs": self.jobs, "gen": 1}
        return {"ok": False, "error": "That command isn't allowed."}


class FakeNotify:
    def __init__(self, ok=True):
        self.sent, self.factory_urls, self.ok = [], [], ok

    def __call__(self, urls):
        self.factory_urls.append(list(urls))

        def notify(title, body):
            self.sent.append((title, body))
            return self.ok
        return notify


class FakePinger:
    def __init__(self, result=(True, None)):
        self.urls, self.result = [], result

    def __call__(self, url):
        self.urls.append(url)
        return self.result


def write_settings(path, **values):
    settings_mod.save(os.path.join(str(path), "settings.json"), {**settings_mod.DEFAULTS, **values})


def make(tmp_path, helper=None, notify=None, pinger=None):
    return Service(str(tmp_path), helper or FakeHelper(), notify_factory=notify or FakeNotify(),
                   pinger=pinger or FakePinger(), clock=lambda: NOW)


TARGET = {"id": "t1", "url": "json://example.com/hook"}


# ---------------------------------------------------------------- check loop

def test_check_once_overdue_notifies_and_persists(tmp_path):
    write_settings(tmp_path, name="nas", targets=[TARGET])
    notify = FakeNotify()
    helper = FakeHelper(hours_ago=30)
    svc = make(tmp_path, helper, notify)
    svc.check_once()
    assert helper.calls == ["versions", "jobs"]
    assert len(notify.sent) == 1 and "overdue" in notify.sent[0][0] and "nas" in notify.sent[0][0]
    assert notify.factory_urls == [[TARGET["url"]]]
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["overdue"] is True and saved["pending"] == []

    notify2 = FakeNotify()
    svc2 = make(tmp_path, FakeHelper(hours_ago=31), notify2)
    svc2.check_once()
    assert notify2.sent == []
    assert svc2.status()["status"] == "overdue"


def test_failed_send_kept_for_next_check(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify(ok=False)
    svc = make(tmp_path, FakeHelper(hours_ago=30), notify)
    svc.check_once()
    assert svc.status()["pending"] == 1
    notify.ok = True
    svc.check_once()
    assert svc.status()["pending"] == 0 and len(notify.sent) == 2


def test_no_targets_drops_events(tmp_path):
    notify = FakeNotify()
    svc = make(tmp_path, FakeHelper(hours_ago=30), notify)
    svc.check_once()
    assert notify.factory_urls == [] and svc.status()["pending"] == 0


def test_ping_sent_after_ok_check(tmp_path):
    write_settings(tmp_path, ping_url="https://p/ok", fail_ping_url="https://p/fail")
    pinger = FakePinger()
    svc = make(tmp_path, FakeHelper(hours_ago=1), pinger=pinger)
    svc.check_once()
    assert pinger.urls == ["https://p/ok"]
    assert svc.status()["last_ping"] == {"ok": True, "error": None, "at": NOW.isoformat()}


def test_fail_ping_when_overdue_and_ping_error_recorded(tmp_path):
    write_settings(tmp_path, ping_url="https://p/ok", fail_ping_url="https://p/fail")
    pinger = FakePinger(result=(False, "timed out"))
    svc = make(tmp_path, FakeHelper(hours_ago=30), pinger=pinger)
    svc.check_once()
    assert pinger.urls == ["https://p/fail"]
    assert svc.status()["last_ping"]["ok"] is False and svc.status()["last_ping"]["error"] == "timed out"


def test_fail_ping_only_once_cant_read_is_active(tmp_path):
    write_settings(tmp_path, ping_url="https://p/ok", fail_ping_url="https://p/fail", fail_checks=2)
    pinger = FakePinger()
    helper = FakeHelper(hours_ago=1)
    svc = make(tmp_path, helper, pinger=pinger)
    svc.check_once()
    helper.versions_reply = {"ok": False, "error": "hb exploded"}
    svc.check_once()
    svc.check_once()
    assert pinger.urls == ["https://p/ok", "https://p/ok", "https://p/fail"]


def test_no_ping_when_unknown(tmp_path):
    write_settings(tmp_path, ping_url="https://p/ok")
    pinger = FakePinger()
    svc = make(tmp_path, FakeHelper(versions_reply={"ok": True, "lines": [], "code": 0}), pinger=pinger)
    svc.check_once()
    assert pinger.urls == [] and svc.status()["last_ping"] is None


def test_busy_skips_jobs_and_repings_last_result(tmp_path):
    write_settings(tmp_path, ping_url="https://p/ok")
    pinger = FakePinger()
    helper = FakeHelper(hours_ago=1)
    svc = make(tmp_path, helper, pinger=pinger)
    svc.check_once()
    helper.versions_reply = {"ok": False, "busy": True, "error": "busy"}
    helper.calls.clear()
    svc.check_once()
    assert helper.calls == ["versions"]
    assert pinger.urls == ["https://p/ok", "https://p/ok"]


def test_helper_transport_error_counts_failure(tmp_path):
    svc = make(tmp_path, FakeHelper(raise_exc=service.HelperUnavailable("Can't reach the helper")))
    svc.check_once()
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["fail_count"] == 1 and st["last_error"] == "Can't reach the helper"


def test_unexpected_helper_exception_is_a_failed_check(tmp_path):
    svc = make(tmp_path, FakeHelper(raise_exc=RuntimeError("boom")))
    svc.check_once()
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["fail_count"] == 1 and "RuntimeError" in st["last_error"]


def test_notify_factory_exception_is_contained(tmp_path, capsys):
    write_settings(tmp_path, targets=[TARGET])

    def factory(urls):
        raise ValueError("json://example.com/hook")
    svc = make(tmp_path, FakeHelper(hours_ago=30), notify=factory)
    svc.check_once()
    err = capsys.readouterr().err
    assert "json://example.com/hook" not in err and "check failed" not in err
    st = svc.status()
    assert st["pending"] == 1 and st["status"] == "overdue"
    assert st["last_notify"] == {"at": NOW.isoformat(), "sent": 0, "failed": 1, "error": "ValueError"}


def test_last_notify_recorded(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify(ok=False)
    helper = FakeHelper(hours_ago=1)
    svc = make(tmp_path, helper, notify)
    svc.check_once()
    assert svc.status()["last_notify"] is None  # nothing to send yet
    helper.hours_ago = 30
    svc.check_once()
    assert svc.status()["last_notify"] == {"at": NOW.isoformat(), "sent": 0, "failed": 1,
                                           "error": "1 target(s) failed"}
    notify.ok = True
    svc.check_once()
    assert svc.status()["last_notify"] == {"at": NOW.isoformat(), "sent": 1, "failed": 0, "error": None}
    assert "json://" not in json.dumps(svc.status())


def test_broken_target_does_not_spam_working_one(tmp_path):
    bad = {"id": "t2", "url": "json://broken.example/h"}
    write_settings(tmp_path, targets=[TARGET, bad])
    sent = []

    def factory(urls):
        def notify(title, body):
            sent.append(urls[0])
            return urls[0] != bad["url"]
        return notify
    svc = make(tmp_path, FakeHelper(hours_ago=30), notify=factory)
    for _ in range(3):
        svc.check_once()
    assert sent.count(TARGET["url"]) == 1 and sent.count(bad["url"]) == 3
    assert svc.status()["pending"] == 1
    assert svc.save_settings({"remove_targets": ["t2"]})["saved"]
    svc.check_once()
    assert svc.status()["pending"] == 0 and sent.count(TARGET["url"]) == 1


def test_unreadable_state_starts_fresh(tmp_path, capsys):
    (tmp_path / "state.json").write_text("{not json")
    svc = make(tmp_path)
    assert svc.status()["status"] == "unknown"
    assert "state" in capsys.readouterr().err


def test_first_start_marks_finished_jobs_seen(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    jobs = [{"id": "j1", "status": "done", "version": 3, "folder": "f", "path": "p",
             "started": "2026-12-01T10:00:00", "finished": "2026-12-01T10:01:00"}]
    notify = FakeNotify()
    svc = make(tmp_path, FakeHelper(hours_ago=1, jobs=jobs), notify)
    svc.check_once()
    assert notify.sent == []
    jobs.append({**jobs[0], "id": "j2"})
    svc.check_once()
    assert len(notify.sent) == 1 and "restore completed" in notify.sent[0][0]


def test_status_shape(tmp_path):
    svc = make(tmp_path, FakeHelper(hours_ago=30))
    svc.check_once()
    st = svc.status()
    for key in ("status", "newest_version", "newest_backup_utc", "age_hours", "overdue_hours",
                "last_check_utc", "last_error", "active", "last_ping", "last_notify", "pending"):
        assert key in st
    assert st["active"] == ["overdue"] and st["newest_version"] == 5 and st["age_hours"] == 30.0


# ---------------------------------------------------------------- settings

def test_save_settings_errors_and_success(tmp_path):
    svc = make(tmp_path)
    bad = svc.save_settings({"overdue_hours": 0})
    assert bad["saved"] is False and "overdue_hours" in bad["errors"]
    good = svc.save_settings({"overdue_hours": 30})
    assert good["saved"] is True and good["settings"]["overdue_hours"] == 30
    assert settings_mod.load(str(tmp_path / "settings.json"))["overdue_hours"] == 30
    assert svc.get_settings()["settings"]["overdue_hours"] == 30


def test_save_settings_redacts_and_wakes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "apprise_valid", lambda url: True)
    svc = make(tmp_path)
    out = svc.save_settings({"add_targets": ["json://example.com/secret-hook"], "ping_url": "https://hc.example/abcd1234"})
    assert out["saved"] is True
    text = json.dumps(out) + json.dumps(svc.get_settings())
    assert "secret-hook" not in text and "abcd1234" not in text
    assert svc._wake.is_set()


def test_save_settings_validator_crash_is_reported(tmp_path, monkeypatch, capsys):
    def broken(url):
        raise ImportError("no apprise")
    monkeypatch.setattr(settings_mod, "apprise_valid", broken)
    svc = make(tmp_path)
    out = svc.save_settings({"add_targets": ["json://example.com/x"]})
    assert out["saved"] is False and out["errors"]["_"]
    assert "json://" not in capsys.readouterr().err


def test_save_settings_storage_error(tmp_path, monkeypatch):
    def fail(path, s):
        raise settings_mod.SettingsError("Can't save settings: disk full")
    monkeypatch.setattr(settings_mod, "save", fail)
    svc = make(tmp_path)
    out = svc.save_settings({"overdue_hours": 30})
    assert out == {"saved": False, "errors": {"_": "Can't save settings: disk full"}}
    assert svc.get_settings()["settings"]["overdue_hours"] == 26 and not svc._wake.is_set()


def test_save_settings_rejects_non_object(tmp_path):
    assert make(tmp_path).save_settings(None)["saved"] is False


def test_test_sends_to_targets(tmp_path):
    write_settings(tmp_path, targets=[TARGET, {"id": "t2", "url": "json://example.org/h"}],
                   ping_url="https://p/ok", fail_ping_url="https://p/ok/fail")
    notify, pinger = FakeNotify(), FakePinger()
    svc = make(tmp_path, notify=notify, pinger=pinger)
    out = svc.test("notify")
    assert [t["id"] for t in out["targets"]] == ["t1", "t2"] and out["pings"] == []
    assert pinger.urls == []
    out = svc.test("notify", "t2")
    assert [t["id"] for t in out["targets"]] == ["t2"]
    sent_before = len(notify.sent)
    out = svc.test("ping")
    assert pinger.urls == ["https://p/ok/fail", "https://p/ok"] and out["targets"] == []
    assert len(notify.sent) == sent_before


def test_dispatch_test_kind():
    calls = []

    class Svc:
        def test(self, kind, target_id=None):
            calls.append((kind, target_id))
            return {"kind": kind}
    assert service.dispatch(Svc(), {"cmd": "test", "kind": "ping"}) == {"kind": "ping"}
    service.dispatch(Svc(), {"cmd": "test", "kind": "notify", "target_id": "t1"})
    assert calls == [("ping", None), ("notify", "t1")]
    for bad in ({"cmd": "test"}, {"cmd": "test", "kind": "all"}, {"cmd": "test", "kind": 1}):
        with pytest.raises(service.Refused):
            service.dispatch(Svc(), bad)


def test_save_and_test_dont_wait_for_a_running_check(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    entered, release = threading.Event(), threading.Event()
    inner = FakeHelper(hours_ago=1)

    def slow_helper(req):
        entered.set()
        release.wait(10)
        return inner(req)
    svc = make(tmp_path, slow_helper)
    t = threading.Thread(target=svc.check_once, daemon=True)
    t.start()
    try:
        assert entered.wait(2)
        done = {}

        def act():
            done["save"] = svc.save_settings({"overdue_hours": 30})
            done["test"] = svc.test("notify", "t1")
        worker = threading.Thread(target=act, daemon=True)
        worker.start()
        worker.join(1)
        assert not worker.is_alive(), "save_settings/test blocked behind check_once"
        assert done["save"]["saved"] is True and done["test"]["targets"][0]["ok"] is True
        assert t.is_alive()  # the check really was still running
    finally:
        release.set()
        t.join(5)
    assert not t.is_alive()


def test_status_reports_raw_error_but_health_is_sanitised(tmp_path):
    write_settings(tmp_path, fail_checks=1)
    raw = "ERROR: can't open /srv/backup/hb.db"
    svc = make(tmp_path, FakeHelper(versions_reply={"ok": True, "lines": [raw], "code": 1}))
    svc.check_once()
    assert svc.status()["last_error"] == raw
    code, body = svc.health()
    assert code == 503 and body["last_error"] == "HashBackup couldn't be read"


def test_run_forever_wakes_on_save(tmp_path):
    helper = FakeHelper()
    svc = make(tmp_path, helper)
    t = threading.Thread(target=svc.run_forever, daemon=True)
    t.start()
    try:
        for _ in range(200):
            if helper.calls.count("versions") >= 1:
                break
            threading.Event().wait(0.01)
        assert svc.save_settings({"overdue_hours": 30})["saved"]
        for _ in range(200):
            if helper.calls.count("versions") >= 2:
                break
            threading.Event().wait(0.01)
        assert helper.calls.count("versions") >= 2
    finally:
        svc.stop()
        t.join(2)
    assert not t.is_alive()


# ---------------------------------------------------------------- restore watcher

JOB = {"id": "j1", "status": "done", "version": 3, "folder": "f", "path": "p",
       "started": "2026-12-01T10:00:00", "finished": "2026-12-01T10:01:00"}


class ScriptedHelper:
    """Answers jobs_wait from a list of replies, then stops the service."""
    def __init__(self, replies):
        self.replies, self.requests, self.svc = list(replies), [], None

    def __call__(self, req):
        self.requests.append(req)
        if not self.replies:
            self.svc.stop()
            return {"ok": False, "error": "done"}
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _watch(tmp_path, replies, notify=None):
    helper = ScriptedHelper(replies)
    svc = make(tmp_path, helper, notify)
    helper.svc = svc
    t = threading.Thread(target=svc.watch_jobs, kwargs={"retry": 0}, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive()
    return svc, helper


def test_watcher_announces_a_restore_as_it_finishes(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify()
    svc, helper = _watch(tmp_path, [
        {"ok": True, "jobs": [], "gen": 7},
        {"ok": True, "jobs": [JOB], "gen": 8},
    ], notify)
    assert [r.get("since") for r in helper.requests[:3]] == [None, 7, 8]
    assert len(notify.sent) == 1 and "restore completed" in notify.sent[0][0]
    assert svc.state["seen_jobs"] == ["j1"]
    saved = json.load(open(os.path.join(str(tmp_path), "state.json")))
    assert saved["seen_jobs"] == ["j1"]


def test_watcher_first_look_marks_old_restores_seen(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify()
    svc, _ = _watch(tmp_path, [{"ok": True, "jobs": [JOB], "gen": 1}], notify)
    assert notify.sent == [] and svc.state["seen_jobs"] == ["j1"]


def test_watcher_ignores_a_timeout_with_no_change(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify()
    svc, helper = _watch(tmp_path, [
        {"ok": True, "jobs": [], "gen": 1},
        {"ok": True, "jobs": [JOB], "gen": 1},  # same gen: nothing finished
    ], notify)
    assert notify.sent == []


def test_watcher_survives_errors_and_old_helpers(tmp_path, capsys):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify()
    _watch(tmp_path, [
        {"ok": False, "error": "That command isn't allowed."},
        service.HelperUnavailable("Can't reach the helper."),
        "not a dict",
        {"ok": True, "jobs": [], "gen": 1},
        {"ok": True, "jobs": [JOB], "gen": 2},
    ], notify)
    err = capsys.readouterr().err
    # One warning for the first run of failures, however many; the last line
    # is the script running out.
    first, _, _ = err.partition("watching restores again")
    assert first.count("can't watch restores") == 1 and "watching restores again" in err
    assert len(notify.sent) == 1


def test_watcher_and_check_announce_a_restore_once(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    notify = FakeNotify()
    svc, _ = _watch(tmp_path, [
        {"ok": True, "jobs": [], "gen": 1},
        {"ok": True, "jobs": [JOB], "gen": 2},
    ], notify)
    svc.call_helper = FakeHelper(hours_ago=1, jobs=[JOB])
    svc.check_once()
    assert len(notify.sent) == 1


# ---------------------------------------------------------------- health HTTP

def test_health_http(tmp_path):
    svc = make(tmp_path, FakeHelper(hours_ago=1))
    svc.check_once()
    server = service.make_health_server("127.0.0.1", 0, svc)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/health") as resp:
            assert resp.status == 200
            assert resp.headers["Cache-Control"] == "no-store"
            assert resp.headers["Content-Type"].startswith("application/json")
            assert json.loads(resp.read())["status"] == "ok"
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/x")
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_health_http_head(tmp_path):
    svc = make(tmp_path, FakeHelper(hours_ago=30))
    svc.check_once()
    server = service.make_health_server("127.0.0.1", 0, svc)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("HEAD", "/health")
        resp = conn.getresponse()
        assert resp.status == 503 and resp.read() == b""
        assert resp.headers["Content-Type"].startswith("application/json")
        assert resp.headers["Cache-Control"] == "no-store"
        assert int(resp.headers["Content-Length"]) > 0
        conn.request("HEAD", "/nope")
        resp = conn.getresponse()
        assert resp.status == 404 and resp.read() == b""
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_health_http_503_when_overdue(tmp_path):
    svc = make(tmp_path, FakeHelper(hours_ago=30))
    svc.check_once()
    server = service.make_health_server("127.0.0.1", 0, svc)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/health")
        assert exc.value.code == 503 and json.loads(exc.value.read())["status"] == "overdue"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- control socket

def _serve_control(svc, web_uid):
    path = os.path.join(tempfile.mkdtemp(), "alerts.sock")
    server = service.make_control_server(path, svc, web_uid)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return path, server


def _ask(path, req):
    c = socket.socket(socket.AF_UNIX)
    try:
        c.connect(path)
        c.sendall(json.dumps(req).encode() + b"\n")
        return json.loads(c.makefile().readline())
    finally:
        c.close()


@needs_peercred
def test_control_socket_rejects_wrong_uid(tmp_path):
    path, server = _serve_control(make(tmp_path), os.getuid() + 1)
    try:
        assert _ask(path, {"cmd": "status"}) == {"ok": False, "error": "Not allowed."}
        assert oct(os.stat(path).st_mode & 0o777) == oct(0o666)
    finally:
        server.shutdown()
        server.server_close()


@needs_peercred
def test_control_socket_refuses_when_peer_lookup_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "SO_PEERCRED", 9999)
    path, server = _serve_control(make(tmp_path), os.getuid())
    try:
        assert _ask(path, {"cmd": "status"}) == {"ok": False, "error": "Not allowed."}
    finally:
        server.shutdown()
        server.server_close()


@needs_peercred
def test_control_socket_commands(tmp_path):
    write_settings(tmp_path, targets=[TARGET])
    svc = make(tmp_path, FakeHelper(hours_ago=1))
    svc.check_once()
    path, server = _serve_control(svc, os.getuid())
    try:
        st = _ask(path, {"cmd": "status"})
        assert st["ok"] is True and st["status"] == "ok" and st["active"] == []
        gs = _ask(path, {"cmd": "get_settings"})
        assert gs["ok"] is True and set(gs) == {"ok", "settings"}
        assert gs["settings"]["targets"][0]["id"] == "t1" and "url" not in gs["settings"]["targets"][0]
        bad = _ask(path, {"cmd": "save_settings", "changes": {"overdue_hours": 0}})
        assert bad["ok"] is True and bad["saved"] is False and "overdue_hours" in bad["errors"]
        good = _ask(path, {"cmd": "save_settings", "changes": {"overdue_hours": 30}})
        assert good["ok"] is True and good["saved"] is True and good["settings"]["overdue_hours"] == 30
        tr = _ask(path, {"cmd": "test", "kind": "notify", "target_id": "t1"})
        assert tr["ok"] is True and [t["id"] for t in tr["targets"]] == ["t1"]
        assert _ask(path, {"cmd": "nope"})["ok"] is False
        assert _ask(path, {"cmd": "test", "kind": "notify", "target_id": 5}) ==             {"ok": False, "error": "Malformed request."}
        assert _ask(path, {"cmd": "test"})["ok"] is False
        assert _ask(path, ["status"]) == {"ok": False, "error": "Malformed request."}
    finally:
        server.shutdown()
        server.server_close()
