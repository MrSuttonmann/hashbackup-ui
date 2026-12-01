"""hb-web routes against a real hb-alerts Service, joined where the control
socket would be: call_alerts -> service.dispatch, wrapped like ControlHandler."""
import base64
import json

import pytest

import app as webapp
from app import HelperError
from hbalerts import service, settings as settings_mod
from test_service import NOW, FakeHelper, FakeNotify, FakePinger, make, write_settings

AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:test").decode()}
POST = {**AUTH, "X-HBUI": "1"}
TARGET = {"id": "t1", "url": "json://example.com/secret-hook"}


@pytest.fixture
def seam(tmp_path, monkeypatch):
    write_settings(tmp_path, name="nas", targets=[TARGET], overdue_hours=20,
                   ping_url="https://hc.example/ping/abcd1234",
                   fail_ping_url="https://hc.example/ping/abcd1234/fail")
    notify, pinger = FakeNotify(), FakePinger()
    svc = make(tmp_path, FakeHelper(hours_ago=30), notify, pinger)
    svc.check_once()
    monkeypatch.setattr(settings_mod, "apprise_valid", lambda url: True)

    def call_alerts(payload, timeout=30):
        # What ControlHandler + call_helper do: ok replies pass through,
        # refusals become a 400 HelperError.
        try:
            reply = {"ok": True, **service.dispatch(svc, json.loads(json.dumps(payload)))}
        except service.Refused as e:
            raise HelperError(str(e), 400)
        return json.loads(json.dumps(reply))

    monkeypatch.setattr(webapp, "call_alerts", call_alerts)
    monkeypatch.setattr(webapp, "call_helper", FakeHelper(hours_ago=30))
    webapp.app.config["TESTING"] = True
    return webapp.app.test_client(), svc, notify, pinger


def test_status_through_the_seam(seam):
    client, svc, notify, _ = seam
    body = client.get("/api/status", headers=AUTH).get_json()
    assert body["alerts_error"] is None
    assert body["overdue_hours"] == 20
    a = body["alerts"]
    assert a["status"] == "overdue" and a["active"] == ["overdue"] and a["pending"] == 0
    assert a["last_notify"] == {"at": NOW.isoformat(), "sent": 1, "failed": 0, "error": None}
    assert a["last_ping"]["ok"] is True
    assert "secret-hook" not in json.dumps(body) and "abcd1234" not in json.dumps(body)


def test_settings_round_trip_through_the_seam(seam):
    client, svc, _, _ = seam
    got = client.get("/api/alerts/settings", headers=AUTH).get_json()
    assert set(got) == {"settings"}
    s = got["settings"]
    assert s["name"] == "nas" and s["targets"][0]["id"] == "t1" and "url" not in s["targets"][0]
    assert "abcd1234" not in json.dumps(got)

    r = client.post("/api/alerts/settings", json={"overdue_hours": 0}, headers=POST)
    assert r.status_code == 400 and "overdue_hours" in r.get_json()["errors"]

    r = client.post("/api/alerts/settings", headers=POST,
                    json={"overdue_hours": 40, "add_targets": ["json://example.org/other-secret"]})
    assert r.status_code == 200
    saved = r.get_json()["settings"]
    assert saved["overdue_hours"] == 40 and len(saved["targets"]) == 2
    assert "other-secret" not in r.get_data(as_text=True)
    assert svc.settings["overdue_hours"] == 40


def test_test_kinds_through_the_seam(seam):
    client, svc, notify, pinger = seam
    sent, pinged = len(notify.sent), len(pinger.urls)

    r = client.post("/api/alerts/test", json={"kind": "notify"}, headers=POST).get_json()
    assert r["ok"] is True and r["kind"] == "notify" and r["pings"] == []
    assert [t["id"] for t in r["targets"]] == ["t1"] and r["targets"][0]["ok"] is True
    assert len(notify.sent) == sent + 1 and len(pinger.urls) == pinged

    r = client.post("/api/alerts/test", json={"kind": "ping"}, headers=POST).get_json()
    assert r["targets"] == [] and [p["which"] for p in r["pings"]] == ["fail_ping_url", "ping_url"]
    assert pinger.urls[-2:] == ["https://hc.example/ping/abcd1234/fail", "https://hc.example/ping/abcd1234"]
    assert r["note"] and "abcd1234" not in json.dumps(r)
    assert len(notify.sent) == sent + 1

    r = client.post("/api/alerts/test", json={"kind": "notify", "target_id": "nope"}, headers=POST)
    assert r.status_code == 200 and r.get_json()["targets"] == []
    assert client.post("/api/alerts/test", json={}, headers=POST).status_code == 400
