# Health and Alerts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a backup Status view, a UI-configured Settings screen, and a new `hb-alerts` container that watches the backup and sends Apprise notifications, heartbeat pings and a health URL — released as v1.1.0.

**Architecture:** A shared `hbversions` module parses `hb versions` for both hb-web and hb-alerts. hb-alerts is a stdlib Python service: a pure state machine (`monitor.py`) fed by a check loop that talks to the helper's socket; it stores settings/state on its own volume and serves a control socket (only hb-web's uid) and an HTTP `/health`. The helper gains uid-based permissions and reports its time zone. hb-web gets API routes and two dialogs.

**Tech Stack:** Python 3.12, Flask (hb-web, existing), Apprise (hb-alerts), stdlib `socketserver` / `http.server` / `urllib`, pytest, vanilla JS, Docker Compose, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-01-health-and-alerts-design.md`

## Global Constraints

- Work on branch `health-alerts`; nothing merges to `main` until the release candidate passes on the owner's server (Task 11).
- The helper gains no network needs, no dependencies, no settings storage, and no commands that change anything.
- uid 10001 = hb-web, uid 10002 = hb-alerts. Env overrides: `HB_ALERTS_UID` (helper), `HB_WEB_UID` (hb-alerts).
- hb-alerts may call only helper commands `versions` and `jobs`.
- Defaults: overdue 26 h, check every 15 min, 3 failed checks, restore notifications on, include paths off.
- Busy never counts as failed. On busy, ping the last known result again.
- Each condition notifies once on start and once on clear, survives restarts without repeating; a transition counts as notified only once sending succeeds.
- Secrets (notification targets, ping URLs) are never returned in full after saving; redacted form is scheme + host + `…` + last 4 chars.
- Notification titles start with `hb-ui:` and include the server name.
- Health URL: container port 8081, default bind `127.0.0.1:8089` via `ALERTS_BIND`; no auth; no file names or paths in it.
- Only new `.env` variable: `ALERTS_BIND`.
- Tests: `pytest`. Anything needing `AF_UNIX`/`SO_PEERCRED` is marked `@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), ...)` and runs in CI on Linux.

## Review Focus

1. **A backup is running when a check happens.** `hb versions` may block or print a lock error. Expected: treated as busy, never as overdue or failed. Pinned by `test_classify_busy_flag` (Task 4) and verified for real in Task 11.
2. **The backup has no versions yet** (fresh setup). Expected: status `unknown` with "No backups yet", no overdue alert. Pinned by `test_no_versions_is_unknown` (Task 4).
3. **A version date that won't parse, or is in the future** (clock skew, odd hb output). Expected: age unknown, no overdue alert, `last_error` explains. Pinned by `test_unparsable_or_future_date_is_unknown` (Task 4).
4. **A notification target that saves fine but fails to send** (DNS down, token revoked). Expected: event stays pending and is retried next check, sent exactly once when it works. Pinned by `test_failed_send_retried_once` (Task 5).
5. **A corrupt or unwritable `/data`** (hand-edited file, wrong volume ownership). Expected: start with defaults, log a warning, and a save attempt returns a clear error to the UI instead of crashing. Pinned by `test_load_corrupt_file_gives_defaults` and `test_save_unwritable_raises_settings_error` (Task 3).

---

## File structure

```
shared/hbversions.py            parse `hb versions` output; date → UTC conversion   (new)
helper/hbhelper.py              + peer uid permissions, + tz in versions reply
alerts/Dockerfile               (new)
alerts/requirements.txt         apprise                                              (new)
alerts/hbalerts/__init__.py     (new)
alerts/hbalerts/settings.py     defaults, validation, redaction, load/save           (new)
alerts/hbalerts/monitor.py      pure state machine + health computation              (new)
alerts/hbalerts/senders.py      Apprise notify, pings, test sends                    (new)
alerts/hbalerts/service.py      helper client, check loop, control socket, /health, main/CLI (new)
web/app.py                      use shared parsing; + alerts client and API routes
web/static/app.js, app.css      + Status and Settings dialogs
web/templates/index.html        + header buttons, dialogs
tests/conftest.py               sys.path for shared/, web/, alerts/, helper/; env for web (new)
tests/test_*.py                 (new)
requirements-dev.txt            pytest, flask, apprise                               (new)
.dockerignore                   root build context                                   (new)
docker-compose.yml, .env.example, README.md, dockerhub/alerts.md, .github/workflows/docker-publish.yml
```

Build contexts move to the repo root so web and alerts can copy `shared/hbversions.py`; each Dockerfile stays in its component folder.

---

### Task 1: Test harness and shared version parsing

**Files:**
- Create: `shared/hbversions.py`, `tests/conftest.py`, `tests/test_hbversions.py`, `requirements-dev.txt`, `.dockerignore`
- Modify: `web/app.py` (remove `parse_version_table`, `VERSION_ROW`, `MOST_RECENT`; `/api/versions` uses `parse_versions`), `web/Dockerfile`, `helper/Dockerfile` (paths relative to root context), `docker-compose.yml` (build contexts only), `.github/workflows/docker-publish.yml`, `.gitignore` (+ `.venv/`)

**Interfaces:**
- Produces:
  - `parse_versions(lines: list[str]) -> list[dict]` — newest first; each `{"version": int, "date": str|None, "end": str|None, "duration": str|None, "files": str|None, "space": str|None, "details": str}`. Same fallbacks as today's `/api/versions` (pipe table → `VERSION_ROW` lines → `MOST_RECENT` synthesised rows with `date: None`).
  - `to_utc(local: str|None, tz: str|None, utc_offset: int|None) -> datetime|None` — parses `YYYY-MM-DD HH:MM[:SS]` (space or `T`); uses `zoneinfo.ZoneInfo(tz)` when `tz` resolves, else fixed `utc_offset` seconds, else UTC; returns an aware UTC datetime, or `None` if unparsable.

- [ ] **Step 1: Set up a venv and dev requirements**

`requirements-dev.txt`: `pytest`, `flask==3.0.3`, `apprise`, `tzdata`. Run `python -m venv .venv && .venv/Scripts/python -m pip install -r requirements-dev.txt` (Windows) — CI uses `pip install -r requirements-dev.txt`. `tests/conftest.py` inserts `shared/`, `web/`, `alerts/`, `helper/` on `sys.path` and sets `UI_PASSWORD=test` before anything imports `app`.

- [ ] **Step 2: Write failing tests in `tests/test_hbversions.py`**

```python
TABLE = [
    "Version | Owner  |     Backup Start    |      Backup End     |  Time  | Files | File Space | HB #",
    "--------+--------+---------------------+---------------------+--------+-------+------------+-----",
    "   11   | 0 root | 2023-12-10 00:00:10 | 2023-12-10 00:01:51 | 1m 41s |  7253 |    45 MB   | 3077",
    "   12   | 0 root | 2023-12-11 00:00:09 | 2023-12-11 00:02:00 | 1m 51s |  7301 |    46 MB   | 3080",
]

def test_parse_table_newest_first():
    rows = parse_versions(TABLE)
    assert [r["version"] for r in rows] == [12, 11]
    assert rows[0]["date"] == "2023-12-11 00:00:09"
    assert rows[0]["end"] == "2023-12-11 00:02:00"
    assert rows[0]["duration"] == "1m 51s"
    assert rows[0]["files"] == "7301" and rows[0]["space"] == "46 MB"
    assert rows[0]["details"] == "7301 files, 46 MB"

def test_parse_most_recent_fallback():
    rows = parse_versions(["Most recent backup version: 3"])
    assert [r["version"] for r in rows] == [3, 2, 1, 0] and rows[0]["date"] is None

def test_to_utc_named_zone_handles_dst():
    assert to_utc("2026-07-01 12:00:00", "Europe/London", 0).isoformat() == "2026-07-01T11:00:00+00:00"
    assert to_utc("2026-01-01 12:00:00", "Europe/London", 3600).isoformat() == "2026-01-01T12:00:00+00:00"

def test_to_utc_offset_fallback_and_bad_input():
    assert to_utc("2026-01-01 12:00", None, 3600).isoformat() == "2026-01-01T11:00:00+00:00"
    assert to_utc("2026-01-01 12:00", "Not/AZone", 0).isoformat() == "2026-01-01T12:00:00+00:00"
    assert to_utc("yesterday", None, 0) is None and to_utc(None, None, 0) is None
```

- [ ] **Step 3: Run** `.venv/Scripts/python -m pytest tests/test_hbversions.py -v` — expected FAIL (module missing).

- [ ] **Step 4: Implement `shared/hbversions.py`**, moving the parsing out of `web/app.py`; `/api/versions` returns the same JSON as before (`version`, `date`, `details`, plus the new fields).

- [ ] **Step 5: Run** the tests — expected PASS.

- [ ] **Step 6: Root build context**

Dockerfiles copy from root paths (`COPY web/requirements.txt .`, `COPY shared/hbversions.py web/app.py ./`, etc.; helper `COPY helper/hbhelper.py /app/hbhelper.py`). Root `.dockerignore`: `.git`, `.github`, `.venv`, `docs`, `tests`, `**/__pycache__`, `*.md`. Workflow: `context: .`, `file: ./${{ matrix.component }}/Dockerfile`; add a `test` job (ubuntu, Python 3.12, `pip install -r requirements-dev.txt`, `pytest -v`) and `needs: test` on `build`. `web/requirements.txt` gains `tzdata`. Delete `web/.dockerignore` and `helper/.dockerignore`. In `docker-compose.yml`, change hb-helper and hb-web to `build: { context: ., dockerfile: helper/Dockerfile }` / `build: { context: ., dockerfile: web/Dockerfile }` so local builds keep working.

- [ ] **Step 7: Commit** — `git commit -m "Share hb versions parsing; add tests and root build context"`

---

### Task 2: Helper permissions and time zone

**Files:**
- Modify: `helper/hbhelper.py`
- Test: `tests/test_helper.py`

**Interfaces:**
- Produces:
  - `ALERTS_UID = int(os.environ.get("HB_ALERTS_UID", "10002"))`, `ALERTS_COMMANDS = {"versions", "jobs"}`
  - `allowed(cmd: str, uid: int|None) -> bool`
  - `peer_uid(sock) -> int|None` (`SO_PEERCRED`, struct `"3i"`; `None` if unavailable)
  - `tz_info() -> dict` → `{"tz": os.environ.get("TZ") or None, "utc_offset": int}`
  - `versions` reply gains `tz` and `utc_offset` keys (merged from `tz_info()`).
  - `Handler.handle` refuses disallowed commands with `{"ok": False, "error": "That command isn't allowed."}`.

- [ ] **Step 1: Write failing tests** (whole module `skipif(not hasattr(socket, "SO_PEERCRED"))`, since `hbhelper` defines a `UnixStreamServer`):

```python
def test_alerts_uid_limited():
    assert allowed("versions", 10002) and allowed("jobs", 10002)
    for cmd in ("restore", "download", "delete", "cancel", "ls", "history", "stats", "job"):
        assert not allowed(cmd, 10002)

def test_other_uids_full_access():
    assert allowed("restore", 10001) and allowed("delete", 0) and allowed("restore", None)

def test_tz_info(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    assert tz_info()["tz"] == "Europe/London" and isinstance(tz_info()["utc_offset"], int)

def test_socket_refuses_alerts_uid(tmp_path, monkeypatch):
    # start Server on tmp_path/"s.sock" in a thread; monkeypatch hbhelper.ALERTS_UID = os.getuid();
    # send {"cmd": "restore", "version": None, "path": "/x"}; expect ok False, "isn't allowed"
```

- [ ] **Step 2: Run** in CI or WSL (`pytest tests/test_helper.py -v`) — expected FAIL.
- [ ] **Step 3: Implement.** Check `allowed()` in `Handler.handle` before `dispatch`. Log once at startup if `SO_PEERCRED` is unavailable.
- [ ] **Step 4: Run** — expected PASS.
- [ ] **Step 5: Commit** — `git commit -m "Helper: limit hb-alerts to versions/jobs; report time zone"`

---

### Task 3: Alert settings

**Files:**
- Create: `alerts/hbalerts/__init__.py`, `alerts/hbalerts/settings.py`
- Test: `tests/test_settings.py`

**Interfaces:**
- Produces:
  - `DEFAULTS = {"name": socket.gethostname(), "overdue_hours": 26, "check_minutes": 15, "fail_checks": 3, "restore_alerts": True, "include_paths": False, "ping_url": "", "fail_ping_url": "", "targets": []}` (`targets`: list of `{"id": 8-hex str, "url": str}`)
  - `class SettingsError(Exception)`
  - `validate(changes: dict, current: dict, is_valid_target=apprise_valid) -> tuple[dict, dict[str, str]]` → (merged settings, field errors). `changes` keys: any scalar setting; `ping_url`/`fail_ping_url` omitted = keep, `""` = clear; `add_targets: list[str]`; `remove_targets: list[str]` (ids). Ranges: `overdue_hours` 1–720, `check_minutes` 1–1440, `fail_checks` 1–100 (ints); `name` 1–64 chars; ping URLs must be `http`/`https`. If any error, merged settings are returned unchanged from `current`. Error keys are the field names; target errors use `add_targets.<index>`.
  - `redact(url: str) -> str`
  - `public_view(settings: dict) -> dict` — `targets` → `[{"id", "target": redact(url)}]`; `ping_url`/`fail_ping_url` → redacted or `""`.
  - `load(path: str) -> dict` — defaults merged with file; corrupt/missing → defaults (logs a warning on corrupt).
  - `save(path: str, settings: dict) -> None` — atomic (`tmp` + `os.replace`), mode `0o600`; raises `SettingsError("Can't save settings: …")` on `OSError`.

- [ ] **Step 1: Write failing tests:**

```python
ok = lambda url: url.startswith(("ntfy", "ntfys", "discord"))

def test_defaults_and_ranges():
    s, err = validate({"overdue_hours": 0, "check_minutes": 2000, "fail_checks": "x"}, DEFAULTS, ok)
    assert set(err) == {"overdue_hours", "check_minutes", "fail_checks"} and s == DEFAULTS

def test_add_and_remove_targets():
    s, err = validate({"add_targets": ["ntfys://ntfy.sh/my-topic"]}, DEFAULTS, ok)
    assert not err and len(s["targets"]) == 1 and len(s["targets"][0]["id"]) == 8
    s2, _ = validate({"remove_targets": [s["targets"][0]["id"]]}, s, ok)
    assert s2["targets"] == []

def test_invalid_target_rejected():
    _, err = validate({"add_targets": ["ntfys://a/b", "nope://x"]}, DEFAULTS, ok)
    assert list(err) == ["add_targets.1"]

def test_ping_url_keep_clear_set():
    s, _ = validate({"ping_url": "https://hc-ping.com/abc"}, DEFAULTS, ok)
    assert validate({}, s, ok)[0]["ping_url"] == "https://hc-ping.com/abc"
    assert validate({"ping_url": ""}, s, ok)[0]["ping_url"] == ""
    assert "ping_url" in validate({"ping_url": "ftp://x"}, s, ok)[1]

def test_redaction():
    assert redact("ntfys://ntfy.sh/my-topic") == "ntfys://ntfy.sh/…opic"
    view = public_view({**DEFAULTS, "ping_url": "https://hc-ping.com/secret-uuid-1234"})
    assert "secret" not in json.dumps(view) and view["ping_url"].endswith("1234")

def test_load_corrupt_file_gives_defaults(tmp_path):
    p = tmp_path / "settings.json"; p.write_text("{not json")
    assert load(str(p)) == DEFAULTS

def test_save_roundtrip_and_unwritable_raises_settings_error(tmp_path):
    p = tmp_path / "settings.json"
    save(str(p), {**DEFAULTS, "overdue_hours": 30}); assert load(str(p))["overdue_hours"] == 30
    with pytest.raises(SettingsError):
        save(str(tmp_path / "missing-dir" / "settings.json"), DEFAULTS)
```

- [ ] **Step 2: Run** `pytest tests/test_settings.py -v` — FAIL.
- [ ] **Step 3: Implement.** `apprise_valid(url)` = `apprise.Apprise().add(url)`. Ids via `secrets.token_hex(4)`.
- [ ] **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** — `git commit -m "hb-alerts: settings validation, redaction and storage"`

---

### Task 4: Alert state machine and health

**Files:**
- Create: `alerts/hbalerts/monitor.py`
- Test: `tests/test_monitor.py`

**Interfaces:**
- Consumes: `parse_versions`, `to_utc` (Task 1); settings dict (Task 3).
- Produces:
  - `classify(reply: dict|None, error: str|None) -> dict` — turns a helper `versions` reply (or a transport error) into a check result, parsing `reply["lines"]` with `parse_versions` and converting the newest row's `date` with `to_utc(date, reply.get("tz"), reply.get("utc_offset"))`; the result `{"kind": "ok"|"busy"|"error", "newest": {"version": int, "start_utc": str|None}|None, "error": str|None}`. Busy when `reply.get("busy")`. Error when transport failed or hb failed (same rule as web's `hb_failed`), with `error` = last 4 non-blank lines joined by ` / `.
  - `new_state() -> dict` → `{"initialized": False, "overdue": False, "error": False, "fail_count": 0, "newest_version": None, "newest_start_utc": None, "seen_jobs": [], "pending": [], "last_check_utc": None, "last_result": "unknown", "last_error": None}`
  - `evaluate(state: dict, settings: dict, result: dict, jobs: list[dict]|None, now: datetime) -> dict` — returns the new state; appends events to `state["pending"]` as `{"kind": "overdue"|"overdue_cleared"|"error"|"error_cleared"|"restore", "title": str, "body": str}`. `last_result` ∈ `ok|overdue|error|unknown`; unchanged on busy.
  - `health(state: dict, settings: dict, now: datetime) -> tuple[int, dict]` — `(200|503, body)` with keys `status`, `newest_version`, `newest_backup_utc`, `age_hours`, `overdue_hours`, `last_check_utc`, `last_error`.

Rules (from spec §4): overdue when `now - newest_start_utc > overdue_hours`; clears when a newer version is within the limit. Error starts after `fail_checks` consecutive errors, clears on next ok. While error is active the overdue flag is left alone. Restore events for jobs with status `done`/`failed` not in `seen_jobs` (if `restore_alerts`); path included in body only if `include_paths`; body otherwise names version, result, duration, folder. First evaluation (`initialized` False): mark all finished jobs seen, emit no restore events, no cleared events. Title format: `f"hb-ui: {settings['name']}: {summary}"`.

- [ ] **Step 1: Write failing tests** (use a fixed `NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)`, `S = {**DEFAULTS, "name": "nas"}`, helpers `ok(version, hours_ago)`, `busy()`, `err(msg)`, `job(id, status)`):

```python
def test_overdue_starts_once_and_clears():
    st = evaluate(new_state(), S, ok(5, 30), [], NOW)
    assert st["last_result"] == "overdue" and [e["kind"] for e in st["pending"]] == ["overdue"]
    assert st["pending"][0]["title"].startswith("hb-ui: nas:")
    st["pending"] = []
    st = evaluate(st, S, ok(5, 31), [], NOW); assert st["pending"] == []
    st = evaluate(st, S, ok(6, 1), [], NOW)
    assert [e["kind"] for e in st["pending"]] == ["overdue_cleared"] and st["last_result"] == "ok"

def test_classify_busy_flag():
    assert classify({"ok": False, "busy": True}, None)["kind"] == "busy"

def test_busy_changes_nothing():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    st2 = evaluate(json.loads(json.dumps(st)), S, busy(), [], NOW)
    assert st2["fail_count"] == 0 and st2["last_result"] == "ok" and st2["pending"] == st["pending"]

def test_error_after_three_failures_then_clears():
    st = evaluate(new_state(), S, ok(5, 1), [], NOW)
    for _ in range(2): st = evaluate(st, S, err("key.conf missing"), [], NOW)
    assert not st["error"]
    st = evaluate(st, S, err("key.conf missing"), [], NOW)
    assert st["error"] and st["pending"][-1]["kind"] == "error" and "key.conf" in st["pending"][-1]["body"]
    st = evaluate(st, S, ok(5, 1), [], NOW); assert st["pending"][-1]["kind"] == "error_cleared"

def test_first_run_marks_jobs_seen_then_notifies_new():
    st = evaluate(new_state(), S, ok(5, 1), [job("aaaaaaaa", "done")], NOW)
    assert not any(e["kind"] == "restore" for e in st["pending"])
    st = evaluate(st, S, ok(5, 1), [job("aaaaaaaa", "done"), job("bbbbbbbb", "failed"), job("cccccccc", "cancelled")], NOW)
    assert [e["kind"] for e in st["pending"]].count("restore") == 1

def test_restore_paths_only_when_enabled():
    # job path "/home/secret/file"; body excludes it with include_paths False, includes it when True

def test_no_versions_is_unknown():
    st = evaluate(new_state(), S, {"kind": "ok", "newest": None, "error": None}, [], NOW)
    assert st["last_result"] == "unknown" and st["pending"] == []
    assert health(st, S, NOW)[1]["status"] == "unknown" and "No backups yet" in st["last_error"]

def test_unparsable_or_future_date_is_unknown():
    for start in (None, "2027-01-01T00:00:00+00:00"):
        st = evaluate(new_state(), S, {"kind": "ok", "newest": {"version": 5, "start_utc": start}, "error": None}, [], NOW)
        assert st["last_result"] == "unknown" and not st["overdue"]

def test_health_codes():
    assert health(new_state(), S, NOW)[0] == 200
    assert health(evaluate(new_state(), S, ok(5, 1), [], NOW), S, NOW)[0] == 200
    assert health(evaluate(new_state(), S, ok(5, 30), [], NOW), S, NOW)[0] == 503
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** — `git commit -m "hb-alerts: alert state machine and health"`

---

### Task 5: Notifications and pings

**Files:**
- Create: `alerts/hbalerts/senders.py`
- Test: `tests/test_senders.py`

**Interfaces:**
- Consumes: state/events (Task 4), settings + `redact` (Task 3).
- Produces:
  - `apprise_notifier(urls: list[str]) -> Callable[[str, str], bool]`
  - `send_pending(state: dict, notify: Callable[[str, str], bool]|None) -> dict` — sends events in order, stops at the first failure, removes sent events; `notify is None` (no targets) drops pending events. Returns the state.
  - `ping_url_for(state: dict, settings: dict, result_kind: str) -> str` — `ok` → `ping_url`; `overdue`/`error` → `fail_ping_url`; busy → by `state["last_result"]`; `unknown` → `""`.
  - `ping(url: str, timeout: float = 10) -> tuple[bool, str|None]` — HTTP GET via `urllib.request`, no retries.
  - `test_all(settings: dict, notify_factory=apprise_notifier, pinger=ping, target_id: str|None = None) -> dict` → `{"targets": [{"id", "target", "ok", "error"}], "pings": [{"which": "ping_url"|"fail_ping_url", "ok", "error"}]}`.

- [ ] **Step 1: Write failing tests:**

```python
def test_failed_send_retried_once():
    st = {**new_state(), "pending": [{"kind": "overdue", "title": "t", "body": "b"}]}
    calls = []
    st = send_pending(st, lambda t, b: calls.append(t) or False); assert len(st["pending"]) == 1
    st = send_pending(st, lambda t, b: calls.append(t) or True);  assert st["pending"] == []
    st = send_pending(st, lambda t, b: calls.append(t) or True);  assert len(calls) == 2

def test_stops_at_first_failure_keeps_order():
    # two pending; notifier fails on the first → both remain, second not attempted

def test_no_targets_drops_pending():
    st = {**new_state(), "pending": [{"kind": "overdue", "title": "t", "body": "b"}]}
    assert send_pending(st, None)["pending"] == []

def test_ping_url_for():
    s = {**DEFAULTS, "ping_url": "https://p/ok", "fail_ping_url": "https://p/ok/fail"}
    assert ping_url_for({"last_result": "ok"}, s, "ok") == "https://p/ok"
    assert ping_url_for({"last_result": "ok"}, s, "overdue") == "https://p/ok/fail"
    assert ping_url_for({"last_result": "error"}, s, "busy") == "https://p/ok/fail"
    assert ping_url_for({"last_result": "unknown"}, s, "busy") == ""

def test_test_all_reports_per_target():
    # two targets; fake factory succeeds for one, fails for the other; results carry redacted target + ok flags
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** — `git commit -m "hb-alerts: notifications, pings and test sends"`

---

### Task 6: hb-alerts service, sockets, health server and image

**Files:**
- Create: `alerts/hbalerts/service.py`, `alerts/hbalerts/__main__.py`, `alerts/Dockerfile`, `alerts/requirements.txt` (`apprise`, `tzdata`)
- Test: `tests/test_service.py`

**Interfaces:**
- Consumes: Tasks 1, 3, 4, 5.
- Produces:
  - Env: `HB_SOCKET` (`/run/hbui/helper.sock`), `ALERTS_SOCKET` (`/run/hbui-alerts/alerts.sock`), `ALERTS_DATA` (`/data`), `HB_WEB_UID` (10001), `ALERTS_PORT` (8081).
  - `class Service(data_dir: str, call_helper: Callable[[dict], dict], notify_factory=apprise_notifier, pinger=ping, clock=lambda: datetime.now(timezone.utc))` with:
    - `check_once() -> None` — `versions` → `classify` (which does the UTC conversion), `jobs`, `evaluate`, `send_pending`, ping, save state. Holds a lock.
    - `status() -> dict` — `health()` body + `{"active": [...], "last_ping": {"ok", "error", "at"}|None, "pending": int}`
    - `get_settings() -> dict` (public view), `save_settings(changes: dict) -> dict` → `{"saved": True, "settings": …}` or `{"saved": False, "errors": {...}}`; a successful save wakes the loop for an immediate check.
    - `test(target_id: str|None) -> dict` (`test_all`)
    - `run_forever()` — loop with `threading.Event` wake-ups every `check_minutes`.
  - Control socket protocol (one JSON line each way, like the helper): `{"cmd": "status"|"get_settings"|"save_settings"|"test", ...}` → `{"ok": True, **method_result}` (`ok` means the request was handled; a rejected save is `{"ok": True, "saved": False, "errors": …}`); `save_settings` takes its changes under `"changes"`, `test` takes optional `"target_id"`; callers whose `SO_PEERCRED` uid ≠ `HB_WEB_UID` get `{"ok": False, "error": "Not allowed."}`.
  - HTTP `GET /health` on `ALERTS_PORT` → `health()`; other paths 404.
  - Entry point: `python -m hbalerts` runs the service. Startup logs the number of targets, never the URLs. (Testing sends happens from the UI; no CLI test command.)

- [ ] **Step 1: Write failing tests** (pure `Service` tests run everywhere; socket tests skip without `SO_PEERCRED`):

```python
def test_check_once_overdue_notifies_and_persists(tmp_path):
    # fake call_helper returns a versions table with newest start 30h before clock, tz "UTC", and jobs []
    # with one target configured: notifier called once with title containing "No backup"
    # state.json written; a second Service on the same dir does not re-notify

def test_ping_sent_after_ok_check(tmp_path):
    # ping_url set; pinger records URLs; after check_once → ["https://p/ok"]

def test_save_settings_errors_and_success(tmp_path):
    svc = Service(str(tmp_path), fake_helper)
    assert svc.save_settings({"overdue_hours": 0})["saved"] is False
    assert svc.save_settings({"overdue_hours": 30})["settings"]["overdue_hours"] == 30

def test_health_http(tmp_path):
    # start the health server on port 0 in a thread; GET /health → 200 and JSON "status"; GET /x → 404

def test_control_socket_rejects_wrong_uid(tmp_path):   # skipif no SO_PEERCRED
    # HB_WEB_UID set to os.getuid()+1 → {"ok": False, "error": "Not allowed."}
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.**
- [ ] **Step 4: Dockerfile:** `python:3.12-slim`; `useradd --uid 10002 hbalerts`; `mkdir -p /data /run/hbui-alerts && chown 10002:10002 /data /run/hbui-alerts` (so the fresh named volumes inherit that ownership); copy `shared/hbversions.py` and `alerts/hbalerts/`; `USER 10002`; `EXPOSE 8081`; `CMD ["python", "-m", "hbalerts"]`. Control socket created with mode `0o666` (access is enforced by uid, not file mode); settings file `0o600`.
- [ ] **Step 5: Run** — PASS.
- [ ] **Step 6: Commit** — `git commit -m "hb-alerts: service, control socket, health server and image"`

---

### Task 7: Compose, publishing and docs

**Files:**
- Modify: `docker-compose.yml`, `.env.example`, `.github/workflows/docker-publish.yml` (matrix `[web, helper, alerts]`), `README.md`
- Create: `dockerhub/alerts.md`

- [ ] **Step 1: Compose.** Add:

```yaml
  hb-alerts:
    image: ${HBUI_IMAGE_NS:-mrsuttonmann}/hb-ui-alerts:${HBUI_TAG:-latest}
    build: { context: ., dockerfile: alerts/Dockerfile }
    container_name: hbui-alerts
    restart: unless-stopped
    init: true
    depends_on: [hb-helper]
    user: "10002:10002"
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    read_only: true
    tmpfs: [/tmp]
    volumes:
      - hbui-sock:/run/hbui
      - hbui-alerts-sock:/run/hbui-alerts
      - hbui-alerts:/data
    networks: [alerts]
    ports:
      - "${ALERTS_BIND:-127.0.0.1:8089}:8081"
```

hb-web and hb-helper: `build: { context: ., dockerfile: <c>/Dockerfile }`, `networks: [default]`; hb-web mounts `hbui-alerts-sock:/run/hbui-alerts`. Declare volumes `hbui-alerts`, `hbui-alerts-sock` and network `alerts: {}`.

- [ ] **Step 2: Verify** — `docker compose config -q` succeeds (in CI: add a step to the `test` job running `docker compose config -q` with `HB_BACKUP_DIR=/tmp UI_PASSWORD=x`).
- [ ] **Step 3: Docs.** `.env.example` gains `ALERTS_BIND=127.0.0.1:8089` with a comment. README: "Health and alerts" section (Status/Settings screens, Apprise URL docs link https://github.com/caronc/apprise/wiki, ping setup for Healthchecks incl. `/fail`, `/health` for Uptime Kuma, include-paths warning), containers table gains hb-alerts column, env var tables gain `ALERTS_BIND`, `HB_ALERTS_UID`, `HB_WEB_UID`, and a note that the uid check assumes containers aren't user-namespace remapped differently. `dockerhub/alerts.md` follows the style of `dockerhub/helper.md`.
- [ ] **Step 4: Commit** — `git commit -m "Compose, publishing and docs for hb-alerts"`

---

### Task 8: hb-web API for status and settings

**Files:**
- Modify: `web/app.py`
- Test: `tests/test_web_api.py`

**Interfaces:**
- Consumes: control socket protocol (Task 6), `parse_versions`/`to_utc` (Task 1), helper `versions` `tz`/`utc_offset` (Task 2).
- Produces:
  - `ALERTS_SOCKET = os.environ.get("ALERTS_SOCKET", "/run/hbui-alerts/alerts.sock")`; `call_helper(payload, timeout=300, path=SOCKET_PATH)` gains `path`; `call_alerts(payload, timeout=30)` wraps it with "Alerts aren't running: start the hb-alerts container." on connect failure.
  - `GET /api/status` → `{"backup": {"newest": {"version", "date", "start_utc", "age_hours", "duration", "files", "space"}|None, "recent": [≤14 rows], "error": str|None}, "alerts": <status>|None, "alerts_error": str|None, "overdue_hours": int|None}` (`overdue_hours` from hb-alerts settings when reachable). Backup facts work without hb-alerts; helper busy → `backup.error` = the busy message, HTTP 200.
  - `GET /api/alerts/settings` → public settings; `POST /api/alerts/settings` (body = `changes`) → 200 `{"settings"}` or 400 `{"errors"}`; `POST /api/alerts/test` (`{"target_id"?}`) → `test` result. All return 503 with `alerts_error` text if hb-alerts is unreachable. POSTs go through the existing `X-HBUI` guard.

- [ ] **Step 1: Write failing tests** with Flask's test client, basic-auth header, and `monkeypatch` on `app.call_helper` / `app.call_alerts`:

```python
def test_status_without_alerts(client, monkeypatch):
    # call_helper → versions table + tz "UTC"; call_alerts raises HelperError(…, 503)
    body = client.get("/api/status", headers=AUTH).get_json()
    assert body["backup"]["newest"]["version"] == 12 and body["alerts"] is None
    assert "Alerts aren't running" in body["alerts_error"] and len(body["backup"]["recent"]) <= 14

def test_status_helper_busy(client, monkeypatch):
    # call_helper raises HelperError(busy msg, 409) → 200, backup.error contains "busy"

def test_settings_roundtrip_and_errors(client, monkeypatch):
    # call_alerts returns {"ok": True, "saved": False, "errors": {"overdue_hours": "…"}} → 400 with errors
    # POST without X-HBUI header → 403

def test_alerts_unreachable_503(client, monkeypatch): ...
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** — `git commit -m "hb-web: status and alert settings API"`

---

### Task 9: Mockups for the owner

The spec promises the owner sees the Status and Settings screens before they're built.

- [x] **Step 1:** Make text or HTML mockups of both dialogs in the existing visual style (header buttons, `dialog.wide`, tables, `.notice` banners), covering: Status with a healthy backup; Status overdue with alerts down; Settings with two targets, field errors, and test results.
- [x] **Step 2:** Show them to the owner and record the agreed layout in this plan (below this task) before starting Task 10. **Do not start Task 10 without approval.**

**Agreed layout (owner approved 2026-12-01):** header buttons `[Status] [Settings] [Backup stats]`. Status dialog "Backup status": newest backup line (version · local start · "x hours ago" · took), recent-versions table (Version / Started / Took / Files / Added, ≤14 rows), yellow overdue banner when hb-alerts reports a limit and it's exceeded, Alerts block (status, last check, last ping, active conditions, raw last error) or red "Alerts aren't running" banner; helper busy shows the busy text in the backup section. Settings dialog "Alert settings": redacted target list with per-target test results and Remove, Add URL input (pending until Save) with Apprise docs link, fields for name / overdue hours / check minutes / failed checks / restore notifications / include paths (with warning), ping + failure ping URLs (redacted placeholder, empty = keep, Clear sends "", Healthchecks `/fail` hint), field errors beside fields, buttons Send test notification / Send test ping / Cancel / Save, whole form disabled with the red banner when hb-alerts is unreachable.

---

### Task 10: Status and Settings dialogs

**Files:**
- Modify: `web/templates/index.html`, `web/static/app.js`, `web/static/app.css`

**Interfaces:**
- Consumes: Task 8 routes; Task 9's approved layout.

- [ ] **Step 1: Status dialog** — header button `#status-btn` "Status" left of "Backup stats". Loads `/api/status`; shows newest backup (local date, "x hours ago", duration), recent versions table, overdue `.notice` when `age_hours > overdue_hours`, alerts block (last check, active conditions, last ping) or the `alerts_error` text.
- [ ] **Step 2: Settings dialog** — header button `#settings-btn`. Form fields for every setting; targets listed redacted with Remove; Add target input (multiple allowed before saving); ping URL fields show the redacted current value as placeholder (empty field = keep, explicit Clear button sends `""`); help text with the Apprise wiki link, the Healthchecks `/fail` hint, and the include-paths warning; field errors rendered next to fields from the 400 `errors` map (`add_targets.N` maps to the Nth pending target); **Send test notification** and **Send test ping** buttons render per-target results. Show `alerts_error` and disable the form when hb-alerts is unreachable.
- [ ] **Step 3: Manual check** — run Flask locally against fakes: `UI_PASSWORD=x` and a small script that monkeypatches `call_helper`/`call_alerts` with the fixtures from Task 8, then exercise both dialogs in a browser (healthy, overdue, alerts down, validation errors, test results). Confirm the CSP (`default-src 'self'`) isn't violated (no inline scripts/styles).
- [ ] **Step 4: Commit** — `git commit -m "hb-web: Status and Settings dialogs"`

---

### Task 11: Release candidate on the owner's server, then release

- [ ] **Step 1:** Push the branch; open a PR (CI runs tests and builds). Tag `v1.1.0-rc.1` on the branch and push the tag — publishes `1.1.0-rc.1` images only (no `latest`, no `1`/`1.1`).
- [ ] **Step 2: Owner verifies on their server** with `HBUI_TAG=1.1.0-rc.1` and the new compose file:
  - all three containers start; `docker compose logs hb-alerts` shows 0 targets
  - `curl 127.0.0.1:8089/health` → 200 `ok`
  - Settings: add an ntfy target, Send test notification arrives; set a ping URL, Send test ping works
  - start a restore and check the restore notification; run `hb versions` checks **while a backup is running** and record what hb prints — adjust `classify` if it's a lock error rather than a wait (spec "to verify")
  - check whether an interrupted backup appears in `hb versions` (spec "to verify")
  - `docker compose exec hb-alerts python -c "import socket,json;s=socket.socket(socket.AF_UNIX);s.connect('/run/hbui/helper.sock');s.sendall(b'{\"cmd\":\"restore\",\"version\":null,\"path\":\"/etc\"}\n');print(s.recv(999))"` → "isn't allowed" (uid check works on this host)
- [ ] **Step 3:** Fix anything found (new rc tag per round). Then merge the PR, `gh release create v1.1.0 --generate-notes`, and update `dockerhub/*.md` tag lists if needed.
