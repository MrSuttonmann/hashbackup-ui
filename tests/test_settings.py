import json

import pytest

from hbalerts.settings import DEFAULTS, SettingsError, load, public_view, redact, save, validate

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
    assert "fail_ping_url" in validate({"fail_ping_url": "http://"}, s, ok)[1]


def test_numbers_accept_int_like_reject_bool_and_float():
    s, err = validate({"overdue_hours": "30", "check_minutes": 5}, DEFAULTS, ok)
    assert not err and s["overdue_hours"] == 30 and s["check_minutes"] == 5
    _, err = validate({"overdue_hours": True, "fail_checks": 2.5}, DEFAULTS, ok)
    assert set(err) == {"overdue_hours", "fail_checks"}


def test_name_bools_and_no_mutation():
    cur = json.loads(json.dumps(DEFAULTS))
    _, err = validate({"name": ""}, cur, ok)
    assert "name" in err
    _, err = validate({"name": "x" * 65}, cur, ok)
    assert "name" in err
    s, err = validate({"name": "box", "restore_alerts": False, "add_targets": ["ntfy://x/y"]}, cur, ok)
    assert not err and s["name"] == "box" and s["restore_alerts"] is False
    assert cur == DEFAULTS


def test_redaction():
    assert redact("ntfys://ntfy.sh/my-topic") == "ntfys://ntfy.sh/…opic"
    view = public_view({**DEFAULTS, "ping_url": "https://hc-ping.com/secret-uuid-1234"})
    assert "secret" not in json.dumps(view) and view["ping_url"].endswith("1234")


@pytest.mark.parametrize("url", ["ntfys://tok", "abc", "x", "", "http://[bad", "ntfy://user:pw@host"])
def test_redact_never_returns_full_url(url):
    r = redact(url)
    assert r != url or url == ""
    assert "pw" not in r


def test_public_view_targets():
    v = public_view({**DEFAULTS, "targets": [{"id": "abcd1234", "url": "ntfys://ntfy.sh/my-topic"}]})
    assert v["targets"] == [{"id": "abcd1234", "target": "ntfys://ntfy.sh/…opic"}]
    assert v["ping_url"] == ""


def test_load_corrupt_file_gives_defaults(tmp_path):
    p = tmp_path / "settings.json"; p.write_text("{not json")
    assert load(str(p)) == DEFAULTS


def test_load_missing_and_unknown_keys(tmp_path):
    assert load(str(tmp_path / "nope.json")) == DEFAULTS
    p = tmp_path / "s.json"; p.write_text(json.dumps({"overdue_hours": 7, "bogus": 1}))
    s = load(str(p))
    assert s["overdue_hours"] == 7 and "bogus" not in s


def test_save_roundtrip_and_unwritable_raises_settings_error(tmp_path):
    p = tmp_path / "settings.json"
    save(str(p), {**DEFAULTS, "overdue_hours": 30}); assert load(str(p))["overdue_hours"] == 30
    with pytest.raises(SettingsError):
        save(str(tmp_path / "missing-dir" / "settings.json"), DEFAULTS)
