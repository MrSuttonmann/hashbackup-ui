import base64
from datetime import datetime, timedelta, timezone

import pytest

import app as webapp
from app import HelperError

AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:test").decode()}
POST = {**AUTH, "X-HBUI": "1"}

TABLE = [
    "Version | Owner  |     Backup Start    |      Backup End     |  Time  | Files | File Space | HB #",
    "--------+--------+---------------------+---------------------+--------+-------+------------+-----",
    "   11   | 0 root | 2023-12-10 00:00:10 | 2023-12-10 00:01:51 | 1m 41s |  7253 |    45 MB   | 3077",
    "   12   | 0 root | 2023-12-11 00:00:09 | 2023-12-11 00:02:00 | 1m 51s |  7301 |    46 MB   | 3080",
]
DOWN = HelperError(webapp.ALERTS_DOWN, 503)


@pytest.fixture
def client():
    webapp.app.config["TESTING"] = True
    return webapp.app.test_client()


def versions_reply(lines=TABLE):
    return {"ok": True, "lines": lines, "code": 0, "tz": "UTC", "utc_offset": 0}


def raiser(err):
    def f(*a, **k):
        raise err
    return f


def test_status_without_alerts(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_helper", lambda *a, **k: versions_reply())
    monkeypatch.setattr(webapp, "call_alerts", raiser(DOWN))
    body = client.get("/api/status", headers=AUTH).get_json()
    newest = body["backup"]["newest"]
    assert newest["version"] == 12 and newest["date"] == "2023-12-11 00:00:09"
    assert newest["start_utc"].startswith("2023-12-11T00:00:09")
    assert newest["duration"] == "1m 51s" and newest["files"] == "7301" and newest["space"] == "46 MB"
    assert isinstance(newest["age_hours"], float)
    assert body["backup"]["error"] is None
    assert [r["version"] for r in body["backup"]["recent"]] == [12, 11]
    assert body["alerts"] is None and body["overdue_hours"] is None
    assert body["alerts_error"] == ("Alerts aren't running: start the hb-alerts container "
                                    "(it's in the current docker-compose.yml).")


def test_status_recent_capped_and_age(client, monkeypatch):
    start = datetime.now(timezone.utc) - timedelta(hours=5, minutes=3)
    rows = [f"   {v}   | 0 root | {(start - timedelta(days=20 - v)).strftime('%Y-%m-%d %H:%M:%S')} | x | 1m | 1 | 1 MB | 1"
            for v in range(1, 21)]
    lines = [TABLE[0], TABLE[1]] + rows
    monkeypatch.setattr(webapp, "call_helper", lambda *a, **k: versions_reply(lines))
    status = {"ok": True, "status": "ok", "active": [], "overdue_hours": 36}
    calls = []

    def fake(p, timeout=30):
        calls.append(p["cmd"])
        assert p["cmd"] == "status", "the limit comes from the status reply"
        return status
    monkeypatch.setattr(webapp, "call_alerts", fake)
    body = client.get("/api/status", headers=AUTH).get_json()
    assert calls == ["status"]
    assert len(body["backup"]["recent"]) == 14
    assert body["backup"]["newest"]["version"] == 20
    assert body["backup"]["newest"]["age_hours"] == pytest.approx(5.05, abs=0.1)
    assert body["alerts"]["status"] == "ok" and body["overdue_hours"] == 36
    assert body["alerts_error"] is None


def test_status_helper_busy(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_helper",
                        raiser(HelperError("HashBackup is busy with another job.", 409)))
    monkeypatch.setattr(webapp, "call_alerts", raiser(DOWN))
    r = client.get("/api/status", headers=AUTH)
    assert r.status_code == 200
    b = r.get_json()["backup"]
    assert "busy" in b["error"] and b["newest"] is None and b["recent"] == []


def test_status_helper_unreachable_still_200(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_helper", raiser(HelperError("Can't reach the helper container.", 503)))
    monkeypatch.setattr(webapp, "call_alerts", raiser(DOWN))
    r = client.get("/api/status", headers=AUTH)
    assert r.status_code == 200 and "helper" in r.get_json()["backup"]["error"]


def test_get_settings(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_alerts",
                        lambda p, timeout=30: {"ok": True, "settings": {"name": "x"}})
    assert client.get("/api/alerts/settings", headers=AUTH).get_json() == {"settings": {"name": "x"}}


def test_settings_save_and_errors(client, monkeypatch):
    seen = []

    def fake(p, timeout=30):
        seen.append(p)
        if p["changes"].get("overdue_hours") == 0:
            return {"ok": True, "saved": False, "errors": {"overdue_hours": "Too small"}}
        return {"ok": True, "saved": True, "settings": {"overdue_hours": 12}}

    monkeypatch.setattr(webapp, "call_alerts", fake)
    r = client.post("/api/alerts/settings", json={"overdue_hours": 0}, headers=POST)
    assert r.status_code == 400 and r.get_json() == {"errors": {"overdue_hours": "Too small"}}
    r = client.post("/api/alerts/settings", json={"overdue_hours": 12}, headers=POST)
    assert r.status_code == 200 and r.get_json() == {"settings": {"overdue_hours": 12}}
    assert seen[1] == {"cmd": "save_settings", "changes": {"overdue_hours": 12}}


def test_settings_post_requires_header_and_object(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_alerts", raiser(AssertionError("must not be called")))
    assert client.post("/api/alerts/settings", json={}, headers=AUTH).status_code == 403
    assert client.post("/api/alerts/test", json={}, headers=AUTH).status_code == 403
    r = client.post("/api/alerts/settings", json=[1], headers=POST)
    assert r.status_code == 400 and "error" in r.get_json()


def test_alerts_test(client, monkeypatch):
    seen = []
    monkeypatch.setattr(webapp, "call_alerts", lambda p, timeout=30: (
        seen.append((p, timeout)) or {"ok": True, "kind": p["kind"], "targets": [], "pings": []}))
    assert client.post("/api/alerts/test", json={"kind": "notify", "target_id": "t1"},
                       headers=POST).get_json() == {"ok": True, "kind": "notify", "targets": [], "pings": []}
    client.post("/api/alerts/test", json={"kind": "ping"}, headers=POST)
    assert seen[0] == ({"cmd": "test", "kind": "notify", "target_id": "t1"}, 120)
    assert seen[1] == ({"cmd": "test", "kind": "ping"}, 120)


def test_alerts_test_needs_kind(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_alerts", raiser(AssertionError("must not be called")))
    for body in (None, {}, {"kind": "all"}, {"kind": 1}, ["notify"]):
        r = client.post("/api/alerts/test", headers=POST, **({} if body is None else {"json": body}))
        assert r.status_code == 400 and "error" in r.get_json()


def test_call_alerts_relabels_timeout(monkeypatch):
    monkeypatch.setattr(webapp, "call_helper", raiser(HelperError("HashBackup took too long to answer.", 504)))
    with pytest.raises(HelperError) as exc:
        webapp.call_alerts({"cmd": "status"})
    assert exc.value.status == 504 and str(exc.value) == "hb-alerts took too long to answer."


def test_alerts_unreachable_503(client, monkeypatch):
    monkeypatch.setattr(webapp, "call_helper",
                        raiser(HelperError("Can't reach the helper container.", 503)))  # real call_alerts wraps it
    for method, url in (("get", "/api/alerts/settings"), ("post", "/api/alerts/settings"),
                        ("post", "/api/alerts/test")):
        r = getattr(client, method)(url, headers=POST, **({"json": {"kind": "ping"}} if method == "post" else {}))
        assert r.status_code == 503 and "Alerts aren't running" in r.get_json()["error"]
