import copy
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hbalerts import senders
from hbalerts.monitor import new_state
from hbalerts.settings import DEFAULTS


def ev(title):
    return {"kind": "overdue", "title": title, "body": "b"}


def state_with(*titles):
    return {**new_state(), "pending": [ev(t) for t in titles]}


def test_failed_send_retried_once():
    st = state_with("t")
    calls = []
    st = senders.send_pending(st, lambda t, b: calls.append(t) or False)
    assert len(st["pending"]) == 1
    st = senders.send_pending(st, lambda t, b: calls.append(t) or True)
    assert st["pending"] == []
    st = senders.send_pending(st, lambda t, b: calls.append(t) or True)
    assert len(calls) == 2


def test_stops_at_first_failure_keeps_order():
    st = state_with("one", "two")
    calls = []
    out = senders.send_pending(st, lambda t, b: calls.append(t) or False)
    assert calls == ["one"]
    assert [e["title"] for e in out["pending"]] == ["one", "two"]


def test_sends_in_order_and_removes_sent_before_failure():
    st = state_with("one", "two", "three")
    calls = []

    def notify(t, b):
        calls.append(t)
        return t != "two"

    out = senders.send_pending(st, notify)
    assert calls == ["one", "two"]
    assert [e["title"] for e in out["pending"]] == ["two", "three"]


def test_send_pending_does_not_mutate_input():
    st = state_with("one")
    before = copy.deepcopy(st)
    out = senders.send_pending(st, lambda t, b: True)
    assert st == before
    assert out["pending"] == []


def test_no_targets_drops_pending():
    assert senders.send_pending(state_with("t"), None)["pending"] == []


def test_ping_url_for():
    s = {**DEFAULTS, "ping_url": "https://p/ok", "fail_ping_url": "https://p/ok/fail"}
    assert senders.ping_url_for({"last_result": "ok"}, s, "ok") == "https://p/ok"
    assert senders.ping_url_for({"last_result": "ok"}, s, "overdue") == "https://p/ok/fail"
    assert senders.ping_url_for({"last_result": "ok"}, s, "error") == "https://p/ok/fail"
    assert senders.ping_url_for({"last_result": "error"}, s, "busy") == "https://p/ok/fail"
    assert senders.ping_url_for({"last_result": "ok"}, s, "busy") == "https://p/ok"
    assert senders.ping_url_for({"last_result": "unknown"}, s, "busy") == ""
    assert senders.ping_url_for({"last_result": "ok"}, s, "unknown") == ""


# --- ping against a local server -------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        _Handler.seen.append(self.headers.get("User-Agent"))
        self.send_response(200 if self.path == "/ok" else 500)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def test_ping_success(server):
    assert senders.ping(server + "/ok") == (True, None)
    assert "hb-ui-alerts" in _Handler.seen


def test_ping_http_error_hides_url(server):
    ok, err = senders.ping(server + "/boom/secret-token")
    assert ok is False
    assert "500" in err
    assert "secret-token" not in err and server not in err


def test_ping_unreachable_never_raises_and_hides_url():
    ok, err = senders.ping("http://127.0.0.1:1/tok3n", timeout=1)
    assert ok is False
    assert err and "tok3n" not in err and "127.0.0.1" not in err


def test_ping_garbage_url_never_raises():
    ok, err = senders.ping("not a url")
    assert ok is False and err


# --- test_all ---------------------------------------------------------------

T1 = {"id": "aaaaaaaa", "url": "json://user:hunter2@host.example/path"}
T2 = {"id": "bbbbbbbb", "url": "mailto://u:pw12345@mail.example"}


def fake_factory(failing):
    def factory(urls):
        def notify(title, body):
            return urls[0] not in failing
        return notify
    return factory


def test_test_all_reports_per_target():
    s = {**DEFAULTS, "targets": [T1, T2], "name": "nas"}
    out = senders.test_all(s, notify_factory=fake_factory({T2["url"]}))
    assert [t["id"] for t in out["targets"]] == ["aaaaaaaa", "bbbbbbbb"]
    assert [t["ok"] for t in out["targets"]] == [True, False]
    assert out["targets"][0]["error"] is None
    assert out["targets"][1]["error"]
    assert out["pings"] == []
    blob = repr(out)
    assert "hunter2" not in blob and "pw12345" not in blob
    assert all(t["target"] for t in out["targets"])


def test_test_all_single_target_and_unknown_id():
    s = {**DEFAULTS, "targets": [T1, T2]}
    out = senders.test_all(s, notify_factory=fake_factory(set()), target_id="bbbbbbbb")
    assert [t["id"] for t in out["targets"]] == ["bbbbbbbb"]
    out = senders.test_all(s, notify_factory=fake_factory(set()), target_id="cccccccc")
    assert out["targets"] == []


def test_test_all_factory_exception_is_reported_without_url():
    def boom(urls):
        raise RuntimeError("bad " + urls[0])

    s = {**DEFAULTS, "targets": [T1]}
    out = senders.test_all(s, notify_factory=boom)
    assert out["targets"][0]["ok"] is False
    assert "hunter2" not in repr(out)


def test_test_all_pings():
    s = {**DEFAULTS, "ping_url": "https://p/ok", "fail_ping_url": "https://p/fail?tok=SECRET"}
    calls = []

    def pinger(url):
        calls.append(url)
        return (url.endswith("ok"), None if url.endswith("ok") else "HTTP 500")

    out = senders.test_all(s, pinger=pinger)
    assert calls == ["https://p/ok", "https://p/fail?tok=SECRET"]
    assert out["pings"] == [
        {"which": "ping_url", "ok": True, "error": None},
        {"which": "fail_ping_url", "ok": False, "error": "HTTP 500"},
    ]


def test_test_all_only_set_pings():
    s = {**DEFAULTS, "ping_url": "https://p/ok", "fail_ping_url": ""}
    out = senders.test_all(s, pinger=lambda u: (True, None))
    assert [p["which"] for p in out["pings"]] == ["ping_url"]


# --- apprise_notifier -------------------------------------------------------

def test_apprise_notifier_exception_returns_false(monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("leaks secret://x")

    monkeypatch.setattr(senders.apprise, "Apprise", boom)
    notify = senders.apprise_notifier(["json://u:secret@h"])
    assert notify("t", "b") is False
    err = capsys.readouterr().err
    assert err.startswith("hb-alerts:") and "secret" not in err


def test_apprise_notifier_reports_apprise_result(monkeypatch):
    class FakeApprise:
        def __init__(self):
            self.urls = []

        def add(self, u):
            self.urls.append(u)
            return True

        def notify(self, title, body):
            return len(self.urls) == 2

    monkeypatch.setattr(senders.apprise, "Apprise", FakeApprise)
    assert senders.apprise_notifier(["a://x", "b://y"])("t", "b") is True
    assert senders.apprise_notifier(["a://x"])("t", "b") is False


def test_apprise_unparseable_url_not_leaked(capsys, caplog):
    caplog.set_level(0)
    notify = senders.apprise_notifier(["bogus://user:TOPSECRET123@nowhere.invalid/TOPSECRET123"])
    assert notify("t", "b") is False
    err = capsys.readouterr()
    assert "TOPSECRET123" not in err.err + err.out
    assert "TOPSECRET123" not in caplog.text
    assert all("TOPSECRET123" not in r.getMessage() for r in caplog.records)


def test_apprise_skips_bad_target_but_sends_to_good(monkeypatch, capsys):
    class FakeApprise:
        def __init__(self):
            self.urls = []

        def add(self, u):
            if u.startswith("bad"):
                return False
            self.urls.append(u)
            return True

        def notify(self, title, body):
            return True

    monkeypatch.setattr(senders.apprise, "Apprise", FakeApprise)
    notify = senders.apprise_notifier(["bad://user:SEKRET99@h", "good://x"])
    assert notify("t", "b") is True
    err = capsys.readouterr().err
    assert "hb-alerts: notification target" in err
    assert "couldn't be loaded; skipping it" in err
    assert "SEKRET99" not in err


def test_apprise_no_target_loads_returns_false(monkeypatch):
    class FakeApprise:
        def add(self, u):
            return False

        def notify(self, title, body):
            raise AssertionError("must not notify with no targets")

    monkeypatch.setattr(senders.apprise, "Apprise", FakeApprise)
    assert senders.apprise_notifier(["bad://a", "bad://b"])("t", "b") is False
