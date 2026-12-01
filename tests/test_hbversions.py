from hbversions import parse_versions, to_utc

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
