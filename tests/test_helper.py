import json
import os
import socket
import tempfile
import threading

import pytest

pytestmark = pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"),
                                reason="needs Unix sockets with SO_PEERCRED")

if hasattr(socket, "SO_PEERCRED"):
    import hbhelper
    from hbhelper import allowed, tz_info


def test_alerts_uid_limited():
    assert allowed("versions", 10002) and allowed("jobs", 10002)
    for cmd in ("restore", "download", "delete", "cancel", "ls", "history", "stats", "job"):
        assert not allowed(cmd, 10002)


def test_other_uids_full_access():
    assert allowed("restore", 10001) and allowed("delete", 0) and allowed("restore", None)


def _zoneinfo(tmp_path, monkeypatch, *names):
    for name in names:
        f = tmp_path.joinpath(*name.split("/"))
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"TZif")
    monkeypatch.setattr(hbhelper, "ZONEINFO_DIR", str(tmp_path))


def test_tz_info(monkeypatch, tmp_path):
    _zoneinfo(tmp_path, monkeypatch, "Europe/London")
    monkeypatch.setenv("TZ", "Europe/London")
    assert tz_info()["tz"] == "Europe/London" and isinstance(tz_info()["utc_offset"], int)


def test_tz_info_only_reports_zones_the_helper_has(monkeypatch, tmp_path):
    _zoneinfo(tmp_path, monkeypatch, "Europe/London")
    for tz in ("Europe/Paris", "../../etc/passwd", "/etc/localtime", "Europe"):
        monkeypatch.setenv("TZ", tz)
        info = tz_info()
        assert info["tz"] is None and isinstance(info["utc_offset"], int)
    monkeypatch.setenv("TZ", ":Europe/London")
    assert tz_info()["tz"] == "Europe/London"
    monkeypatch.delenv("TZ")
    assert tz_info()["tz"] is None


def test_versions_reply_has_tz(monkeypatch, tmp_path):
    _zoneinfo(tmp_path, monkeypatch, "UTC")
    monkeypatch.setattr(hbhelper, "run_info", lambda cmd: {"lines": []})
    monkeypatch.setenv("TZ", "UTC")
    reply = hbhelper.dispatch({"cmd": "versions"}, None)
    assert reply["tz"] == "UTC" and reply["utc_offset"] == 0
    assert "tz" not in hbhelper.dispatch({"cmd": "stats"}, None)


def test_socket_refuses_alerts_uid(monkeypatch):
    monkeypatch.setattr(hbhelper, "ALERTS_UID", os.getuid())
    d = tempfile.mkdtemp()
    path = os.path.join(d, "s.sock")
    server = hbhelper.Server(path, hbhelper.Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        c = socket.socket(socket.AF_UNIX)
        c.connect(path)
        # A disallowed command that would change nothing even if it ran.
        c.sendall(json.dumps({"cmd": "delete", "id": "zzzzzzzz"}).encode() + b"\n")
        reply = json.loads(c.makefile().readline())
        c.close()
    finally:
        server.shutdown()
        server.server_close()
    assert reply["ok"] is False and "isn't allowed" in reply["error"]


def test_socket_refuses_when_peer_lookup_fails(monkeypatch):
    # A bogus option number makes getsockopt raise OSError.
    monkeypatch.setattr(socket, "SO_PEERCRED", 9999)
    d = tempfile.mkdtemp()
    path = os.path.join(d, "s.sock")
    server = hbhelper.Server(path, hbhelper.Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        c = socket.socket(socket.AF_UNIX)
        c.connect(path)
        c.sendall(json.dumps({"cmd": "jobs"}).encode() + b"\n")
        reply = json.loads(c.makefile().readline())
        c.close()
    finally:
        server.shutdown()
        server.server_close()
    assert reply["ok"] is False and "isn't allowed" in reply["error"]


# ---------------------------------------------------------------- jobs_wait

def test_alerts_uid_may_wait_for_jobs():
    assert allowed("jobs_wait", 10002)


def test_wait_jobs_without_since_answers_at_once():
    reply = hbhelper.wait_jobs(None, timeout=5)
    assert reply["gen"] == hbhelper.JOBS_GEN and isinstance(reply["jobs"], list)


def test_wait_jobs_times_out_with_same_gen():
    gen = hbhelper.wait_jobs(None)["gen"]
    assert hbhelper.wait_jobs(gen, timeout=0.05)["gen"] == gen


def test_wait_jobs_wakes_when_a_restore_finishes():
    gen = hbhelper.wait_jobs(None)["gen"]
    got = {}
    t = threading.Thread(target=lambda: got.update(hbhelper.wait_jobs(gen, timeout=10)))
    t.start()
    threading.Event().wait(0.1)
    with hbhelper.JOBS_LOCK:
        hbhelper.jobs_changed()
    t.join(5)
    assert not t.is_alive() and got["gen"] != gen


@pytest.mark.parametrize("since", ["1", 1.5, True, [1]])
def test_wait_jobs_rejects_bad_since(since):
    with pytest.raises(hbhelper.Refused):
        hbhelper.wait_jobs(since, timeout=0)


def test_jobs_wait_dispatch():
    reply = hbhelper.dispatch({"cmd": "jobs_wait"}, None)
    assert set(reply) == {"jobs", "gen"}
