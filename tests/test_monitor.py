import json
from datetime import datetime, timedelta, timezone

from hbalerts.monitor import classify, evaluate, health, new_state
from hbalerts.settings import DEFAULTS

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
S = {**DEFAULTS, "name": "nas"}


def ok(version, hours_ago):
    start = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {"kind": "ok", "newest": {"version": version, "start_utc": start}, "error": None}


def busy():
    return {"kind": "busy", "newest": None, "error": None}


def err(msg):
    return {"kind": "error", "newest": None, "error": msg}


def job(id, status, path="/home/secret/file", version=3):
    return {"id": id, "version": version, "path": path, "folder": "/home/secret",
            "status": status, "started": "2026-12-01T10:00:00",
            "finished": "2026-12-01T10:04:12", "code": 0}


def test_overdue_starts_once_and_clears():
    st = evaluate(new_state(), S, ok(5, 30), [], NOW)
    assert st["last_result"] == "overdue" and [e["kind"] for e in st["pending"]] == ["overdue"]
    assert st["pending"][0]["title"].startswith("hb-ui: nas:")
    assert "30 hours" in st["pending"][0]["body"] and "5" in st["pending"][0]["body"]
    st["pending"] = []
    st = evaluate(st, S, ok(5, 31), [], NOW)
    assert st["pending"] == []
    st = evaluate(st, S, ok(6, 1), [], NOW)
    assert [e["kind"] for e in st["pending"]] == ["overdue_cleared"] and st["last_result"] == "ok"
    assert "6" in st["pending"][0]["body"]


def test_classify_busy_flag():
    assert classify({"ok": False, "busy": True}, None)["kind"] == "busy"


def test_classify_transport_and_helper_errors():
    assert classify(None, "connection refused") == {"kind": "error", "newest": None, "error": "connection refused"}
    assert classify({"ok": False, "error": "nope"}, None)["error"] == "nope"


def test_classify_hb_failed_uses_last_four_lines():
    lines = ["a", "", "b", "c", "d", "e"]
    r = classify({"ok": True, "lines": lines, "code": 1}, None)
    assert r["kind"] == "error" and r["error"] == "b / c / d / e"
    assert classify({"ok": True, "lines": ["x"], "code": None, "timed_out": True}, None)["kind"] == "error"
    # truncated output with a non-zero code is not a failure
    assert classify({"ok": True, "lines": [], "code": 1, "truncated": True}, None)["kind"] == "ok"


def test_classify_newest_converted_to_utc():
    lines = [
        "Version | Owner  |     Backup Start    |      Backup End     |  Time  | Files | File Space | HB #",
        "   10   | 0 root | 2026-11-30 03:00:00 | 2026-11-30 03:01:00 | 1m 00s |    10 |    1 MB    | 1",
        "   11   | 0 root | 2026-12-01 03:00:00 | 2026-12-01 03:01:51 | 1m 51s |    12 |    2 MB    | 2",
    ]
    r = classify({"ok": True, "lines": lines, "code": 0, "tz": None, "utc_offset": 3600}, None)
    assert r == {"kind": "ok", "error": None,
                 "newest": {"version": 11, "start_utc": "2026-12-01T02:00:00+00:00"}}


def test_classify_no_versions():
    r = classify({"ok": True, "lines": [], "code": 0}, None)
    assert r == {"kind": "ok", "newest": None, "error": None}


def test_busy_changes_nothing():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    st2 = evaluate(json.loads(json.dumps(st)), S, busy(), [], NOW)
    assert st2["fail_count"] == 0 and st2["last_result"] == "ok" and st2["pending"] == st["pending"]


def test_error_after_three_failures_then_clears():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    for _ in range(2):
        st = evaluate(st, S, err("key.conf missing"), [], NOW)
    assert not st["error"]
    st = evaluate(st, S, err("key.conf missing"), [], NOW)
    assert st["error"] and st["pending"][-1]["kind"] == "error" and "key.conf" in st["pending"][-1]["body"]
    assert st["last_result"] == "error"
    n = len(st["pending"])
    st = evaluate(st, S, err("key.conf missing"), [], NOW)
    assert len(st["pending"]) == n
    st = evaluate(st, S, ok(5, 1), [], NOW)
    assert st["pending"][-1]["kind"] == "error_cleared" and st["fail_count"] == 0
    assert st["last_result"] == "ok"


def test_overdue_left_alone_while_error_active():
    st = evaluate(new_state(), S, ok(5, 30), [], NOW)
    for _ in range(3):
        st = evaluate(st, S, err("boom"), [], NOW)
    assert st["error"] and st["overdue"]
    assert [e["kind"] for e in st["pending"]] == ["overdue", "error"]


def test_state_round_trips_json():
    st = evaluate(new_state(), S, ok(5, 30), [job("aaaaaaaa", "done")], NOW)
    assert json.loads(json.dumps(st)) == st


def test_first_run_marks_jobs_seen_then_notifies_new():
    st = evaluate(new_state(), S, ok(5, 1), [job("aaaaaaaa", "done")], NOW)
    assert not any(e["kind"] == "restore" for e in st["pending"])
    st = evaluate(st, S, ok(5, 1), [job("aaaaaaaa", "done"), job("bbbbbbbb", "failed"),
                                    job("cccccccc", "cancelled")], NOW)
    assert [e["kind"] for e in st["pending"]].count("restore") == 1
    st["pending"] = []
    st = evaluate(st, S, ok(5, 1), [job("bbbbbbbb", "failed")], NOW)
    assert st["pending"] == []


def test_jobs_none_skips_restore_processing():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    st = evaluate(st, S, ok(5, 1), None, NOW)
    assert st["pending"] == []
    st = evaluate(st, S, ok(5, 1), [job("bbbbbbbb", "done")], NOW)
    assert [e["kind"] for e in st["pending"]] == ["restore"]


def test_restore_alerts_disabled():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    st = evaluate(st, {**S, "restore_alerts": False}, ok(5, 1), [job("bbbbbbbb", "done")], NOW)
    assert st["pending"] == []


def test_restore_paths_only_when_enabled():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    off = evaluate(json.loads(json.dumps(st)), S, ok(5, 1), [job("bbbbbbbb", "done")], NOW)
    body = off["pending"][0]["body"]
    assert "/home/secret/file" not in body
    assert "4m 12s" in body and "/home/secret" in body and "3" in body
    on = evaluate(json.loads(json.dumps(st)), {**S, "include_paths": True}, ok(5, 1),
                  [job("bbbbbbbb", "done")], NOW)
    assert "/home/secret/file" in on["pending"][0]["body"]


def test_restore_without_version_or_duration():
    j = job("bbbbbbbb", "failed", version=None)
    j["finished"] = "garbage"
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    st = evaluate(st, S, ok(5, 1), [j], NOW)
    body = st["pending"][0]["body"]
    assert "latest" in body and "failed" in body and "took" not in body


def test_no_versions_is_unknown():
    st = evaluate(new_state(), S, {"kind": "ok", "newest": None, "error": None}, [], NOW)
    assert st["last_result"] == "unknown" and st["pending"] == []
    assert health(st, S, NOW)[1]["status"] == "unknown" and "No backups yet" in st["last_error"]


def test_unparsable_or_future_date_is_unknown():
    for start in (None, "2027-01-01T00:00:00+00:00"):
        st = evaluate(new_state(), S, {"kind": "ok", "newest": {"version": 5, "start_utc": start},
                                       "error": None}, [], NOW)
        assert st["last_result"] == "unknown" and not st["overdue"]
        assert st["last_error"] and st["pending"] == []


def test_unknown_still_clears_error_and_fail_count():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    for _ in range(3):
        st = evaluate(st, S, err("boom"), [], NOW)
    st = evaluate(st, S, {"kind": "ok", "newest": None, "error": None}, [], NOW)
    assert not st["error"] and st["fail_count"] == 0
    assert st["pending"][-1]["kind"] == "error_cleared" and st["last_result"] == "unknown"


def test_last_check_set_except_when_busy():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    assert st["last_check_utc"] == NOW.isoformat()
    later = NOW + timedelta(minutes=5)
    assert evaluate(st, S, busy(), [], later)["last_check_utc"] == NOW.isoformat()


def test_health_codes():
    assert health(new_state(), S, NOW)[0] == 200
    assert health(evaluate(new_state(), S, ok(5, 1), [], NOW), S, NOW)[0] == 200
    assert health(evaluate(new_state(), S, ok(5, 30), [], NOW), S, NOW)[0] == 503


def test_health_body():
    code, body = health(evaluate(new_state(), S, ok(5, 1.26), [], NOW), S, NOW)
    assert code == 200 and body["status"] == "ok" and body["newest_version"] == 5
    assert body["age_hours"] == 1.3 and body["overdue_hours"] == 26
    assert body["newest_backup_utc"] == (NOW - timedelta(hours=1.26)).isoformat()
    assert set(body) == {"status", "newest_version", "newest_backup_utc", "age_hours",
                         "overdue_hours", "last_check_utc", "last_error"}


def test_health_error_is_503():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    for _ in range(3):
        st = evaluate(st, S, err("boom"), [], NOW)
    code, body = health(st, S, NOW)
    assert code == 503 and body["status"] == "error" and body["last_error"] == "HashBackup couldn't be read"


def test_seen_jobs_not_pruned_so_old_job_not_renotified():
    jobs = [job(f"{i:08x}", "done") for i in range(51)]
    st = evaluate(new_state(), S, ok(5, 1), jobs[:50], NOW)
    st = evaluate(st, S, ok(5, 1), jobs[:50], NOW)
    # job 50 was never listed before; drop one from the top so it comes into view
    st = evaluate(st, S, ok(5, 1), jobs[1:], NOW)
    assert [e["kind"] for e in st["pending"]] == ["restore"]
    st["pending"] = []
    st = evaluate(st, S, ok(5, 1), jobs[:50], NOW)
    assert st["pending"] == []  # job 50 left the list and 0 returned: both already seen


def test_seen_jobs_capped_at_500_most_recent():
    jobs = [job(f"{i:08x}", "done") for i in range(600)]
    st = evaluate(new_state(), S, ok(5, 1), jobs, NOW)
    assert len(st["seen_jobs"]) == 500 and st["seen_jobs"][-1] == f"{599:08x}"
    assert json.loads(json.dumps(st)) == st


def test_health_last_error_is_path_free():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    for _ in range(3):
        st = evaluate(st, S, err("cannot open /backup/hb.db"), [], NOW)
    assert "/backup/hb.db" in st["last_error"]
    body = health(st, S, NOW)[1]
    assert "/backup/hb.db" not in json.dumps(body) and body["last_error"] == "HashBackup couldn't be read"
    # a single failed check (not yet an active error) is also sanitised
    st = evaluate(evaluate(new_state(), S, ok(5, 1), [], NOW), S, err("cannot open /backup/hb.db"), [], NOW)
    assert "/backup/hb.db" not in json.dumps(health(st, S, NOW)[1])


def test_health_keeps_public_messages():
    st = evaluate(new_state(), S, {"kind": "ok", "newest": None, "error": None}, [], NOW)
    assert health(st, S, NOW)[1]["last_error"] == "No backups yet"
    st = evaluate(new_state(), S, {"kind": "ok", "newest": {"version": 1, "start_utc": None}, "error": None}, [], NOW)
    assert health(st, S, NOW)[1]["last_error"] == "Couldn't read the date of the newest backup"
    assert health(new_state(), S, NOW)[1]["last_error"] is None


def test_restore_without_folder_omits_folder_clause():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    for missing in (None, ""):
        j = job("bbbbbbbb", "done")
        j["folder"] = missing
        body = evaluate(json.loads(json.dumps(st)), S, ok(5, 1), [j], NOW)["pending"][0]["body"]
        assert "None" not in body and "folder" not in body and "completed" in body
    j = job("bbbbbbbb", "done")
    del j["folder"]
    body = evaluate(json.loads(json.dumps(st)), S, ok(5, 1), [j], NOW)["pending"][0]["body"]
    assert "None" not in body and "folder" not in body
