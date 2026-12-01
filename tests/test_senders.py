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


A = {"id": "aaaa", "url": "json://a.example/x"}
B = {"id": "bbbb", "url": "json://b.example/x"}


class Factory:
    """notify_factory fake: records (url, title) per attempt; `failing` urls return False."""

    def __init__(self, failing=()):
        self.failing, self.calls = set(failing), []

    def __call__(self, urls):
        assert len(urls) == 1, "one Apprise instance per target"

        def notify(title, body):
            self.calls.append((urls[0], title))
            return urls[0] not in self.failing
        return notify


def test_failed_send_retried_once():
    st = state_with("t")
    f = Factory(failing={A["url"]})
    st, rep = senders.send_pending(st, [A], f)
    assert len(st["pending"]) == 1 and rep == {"sent": 0, "failed": 1, "error": "1 target(s) failed"}
    f.failing.clear()
    st, rep = senders.send_pending(st, [A], f)
    assert st["pending"] == [] and rep == {"sent": 1, "failed": 0, "error": None}
    st, rep = senders.send_pending(st, [A], f)
    assert len(f.calls) == 2 and rep == {"sent": 0, "failed": 0, "error": None}


def test_working_target_gets_each_event_once_while_other_keeps_failing():
    st = state_with("one")
    f = Factory(failing={B["url"]})
    for _ in range(3):
        st, _ = senders.send_pending(st, [A, B], f)
    assert [c for c in f.calls if c[0] == A["url"]] == [(A["url"], "one")]
    assert len([c for c in f.calls if c[0] == B["url"]]) == 3
    assert st["pending"][0]["sent_to"] == ["aaaa"]


def test_removing_broken_target_lets_event_complete():
    st = state_with("one")
    f = Factory(failing={B["url"]})
    st, _ = senders.send_pending(st, [A, B], f)
    assert len(st["pending"]) == 1
    st, rep = senders.send_pending(st, [A], f)
    assert st["pending"] == [] and rep["sent"] == 0 and rep["failed"] == 0
    assert len([c for c in f.calls if c[0] == A["url"]]) == 1


def test_no_head_of_line_blocking_and_order_kept():
    st = state_with("one", "two", "three")
    f = Factory(failing={B["url"]})
    st, rep = senders.send_pending(st, [A, B], f)
    assert [t for u, t in f.calls if u == A["url"]] == ["one", "two", "three"]
    # A broken target is tried once per pass, not once per event.
    assert [t for u, t in f.calls if u == B["url"]] == ["one"]
    assert [e["title"] for e in st["pending"]] == ["one", "two", "three"]
    assert all(e["sent_to"] == ["aaaa"] for e in st["pending"])
    assert rep == {"sent": 3, "failed": 1, "error": "1 target(s) failed"}
    f.failing.clear()
    st, _ = senders.send_pending(st, [A, B], f)
    assert st["pending"] == []
    assert [t for u, t in f.calls if u == B["url"]] == ["one", "one", "two", "three"]


def test_new_target_receives_still_pending_event():
    st = state_with("one")
    f = Factory(failing={B["url"]})
    st, _ = senders.send_pending(st, [A, B], f)
    C = {"id": "cccc", "url": "json://c.example/x"}
    st, _ = senders.send_pending(st, [A, C], f)
    assert st["pending"] == [] and (C["url"], "one") in f.calls


def test_legacy_event_without_sent_to_and_garbage_sent_to():
    st = {**new_state(), "pending": [ev("old"), {**ev("bad"), "sent_to": "nope"}]}
    st, _ = senders.send_pending(st, [A], Factory())
    assert st["pending"] == []


def test_factory_exception_is_a_failed_target_without_url(capsys):
    def boom(urls):
        raise RuntimeError("leak " + urls[0])
    st, rep = senders.send_pending(state_with("one"), [A], boom)
    assert len(st["pending"]) == 1 and rep == {"sent": 0, "failed": 1, "error": "RuntimeError"}
    err = capsys.readouterr().err
    assert err.startswith("hb-alerts:") and A["url"] not in err and "leak" not in err


def test_send_pending_does_not_mutate_input():
    st = state_with("one")
    before = copy.deepcopy(st)
    out, _ = senders.send_pending(st, [A], Factory())
    assert st == before
    assert out["pending"] == []


def test_no_targets_drops_pending():
    out, rep = senders.send_pending(state_with("t"), [], Factory())
    assert out["pending"] == [] and rep == {"sent": 0, "failed": 0, "error": None}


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
    s = {**DEFAULTS, "targets": [T1, T2], "name": "nas", "ping_url": "https://p/ok"}
    calls = []
    out = senders.test_all(s, "notify", notify_factory=fake_factory({T2["url"]}),
                           pinger=lambda u: calls.append(u) or (True, None))
    assert calls == []  # a notification test never pings
    assert out["kind"] == "notify"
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
    out = senders.test_all(s, "notify", notify_factory=fake_factory(set()), target_id="bbbbbbbb")
    assert [t["id"] for t in out["targets"]] == ["bbbbbbbb"]
    out = senders.test_all(s, "notify", notify_factory=fake_factory(set()), target_id="cccccccc")
    assert out["targets"] == []


def test_test_all_factory_exception_is_reported_without_url():
    def boom(urls):
        raise RuntimeError("bad " + urls[0])

    s = {**DEFAULTS, "targets": [T1]}
    out = senders.test_all(s, "notify", notify_factory=boom)
    assert out["targets"][0]["ok"] is False
    assert "hunter2" not in repr(out)


def test_test_all_ping_sends_fail_first_then_ok_and_no_notifications():
    s = {**DEFAULTS, "targets": [T1], "ping_url": "https://p/ok", "fail_ping_url": "https://p/ok/fail?tok=SECRET"}
    calls = []

    def pinger(url):
        calls.append(url)
        return (url.endswith("ok"), None if url.endswith("ok") else "HTTP 500")

    def no_notify(urls):
        raise AssertionError("a ping test must not notify")

    out = senders.test_all(s, "ping", notify_factory=no_notify, pinger=pinger)
    assert calls == ["https://p/ok/fail?tok=SECRET", "https://p/ok"]
    assert out["kind"] == "ping" and out["targets"] == []
    assert out["pings"] == [
        {"which": "fail_ping_url", "ok": False, "error": "HTTP 500"},
        {"which": "ping_url", "ok": True, "error": None},
    ]
    assert "first" in out["note"] and "SECRET" not in repr(out)


def test_test_all_only_set_pings():
    s = {**DEFAULTS, "ping_url": "https://p/ok", "fail_ping_url": ""}
    out = senders.test_all(s, "ping", pinger=lambda u: (True, None))
    assert [p["which"] for p in out["pings"]] == ["ping_url"] and "note" not in out
    s = {**DEFAULTS, "ping_url": "", "fail_ping_url": "https://p/f"}
    out = senders.test_all(s, "ping", pinger=lambda u: (True, None))
    assert [p["which"] for p in out["pings"]] == ["fail_ping_url"]


def test_test_all_rejects_bad_kind():
    for kind in (None, "", "both", 5):
        with pytest.raises(ValueError):
            senders.test_all(DEFAULTS, kind)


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
        def __init__(self, asset=None):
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
        def __init__(self, asset=None):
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
        def __init__(self, asset=None):
            pass

        def add(self, u):
            return False

        def notify(self, title, body):
            raise AssertionError("must not notify with no targets")

    monkeypatch.setattr(senders.apprise, "Apprise", FakeApprise)
    assert senders.apprise_notifier(["bad://a", "bad://b"])("t", "b") is False


def test_apprise_uses_in_memory_storage(monkeypatch):
    seen = []

    class FakeApprise:
        def __init__(self, asset=None):
            seen.append(asset)

        def add(self, u):
            return True

        def notify(self, title, body):
            return True

    monkeypatch.setattr(senders.apprise, "Apprise", FakeApprise)
    assert senders.apprise_notifier(["json://x.example"])("t", "b") is True
    assert len(seen) == 1 and seen[0] is not None
    assert seen[0].storage_mode == senders.apprise.PersistentStoreMode.MEMORY


def test_real_apprise_instance_is_memory_backed():
    ap = senders.new_apprise()
    assert ap.asset.storage_mode == senders.apprise.PersistentStoreMode.MEMORY
