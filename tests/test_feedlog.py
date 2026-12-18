import logging
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from catchthetrain import feedlog

TZ = ZoneInfo("America/Los_Angeles")
WEEKDAYS = {0, 1, 2, 3, 4}


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), timeout=feedlog.TIMEOUT)


def test_parse_days():
    assert feedlog.parse_days("0-4") == WEEKDAYS
    assert feedlog.parse_days("0,2, 4") == {0, 2, 4}
    with pytest.raises(ValueError):
        feedlog.parse_days("7")


@pytest.mark.parametrize("when, expected", [
    (datetime(2026, 12, 18, 17, 0, tzinfo=TZ), True),     # Fri 5:00 PM
    (datetime(2026, 12, 18, 19, 59, 59, tzinfo=TZ), True),
    (datetime(2026, 12, 18, 20, 0, tzinfo=TZ), False),    # 8:00 PM is past the window
    (datetime(2026, 12, 18, 16, 59, tzinfo=TZ), False),
    (datetime(2026, 12, 19, 18, 0, tzinfo=TZ), False),    # Saturday
    (datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc), True),  # = Fri 6:00 PM PST
    (datetime(2026, 7, 1, 0, 30, tzinfo=timezone.utc), True),   # = Tue 5:30 PM PDT
])
def test_in_window(when, expected):
    assert feedlog.in_window(when, WEEKDAYS) is expected


def test_snapshot_path_uses_pacific_time(tmp_path):
    utc = datetime(2026, 12, 19, 1, 5, 9, tzinfo=timezone.utc)  # Fri 2026-12-18 17:05:09 PST
    assert feedlog.snapshot_path(tmp_path, utc) == tmp_path / "2026-12-18" / "170509.pb"


def test_run_saves_raw_bytes(tmp_path):
    body = b"\x0a\x0b\x00raw-protobuf\xff"
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, content=body)

    now = datetime(2026, 12, 18, 18, 30, 0, tzinfo=TZ)
    with client(handler) as c:
        path = feedlog.run(tmp_path, 30, now, c)
    assert seen == [feedlog.FEED_URL]
    assert path == tmp_path / "2026-12-18" / "183000.pb"
    assert path.read_bytes() == body
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("handler", [
    lambda req: httpx.Response(503, text="busy"),
    lambda req: httpx.Response(200, content=b""),
    lambda req: (_ for _ in ()).throw(httpx.ConnectTimeout("timed out", request=req)),
    lambda req: (_ for _ in ()).throw(httpx.ConnectError("no route", request=req)),
])
def test_network_errors_are_logged_and_skipped(tmp_path, caplog, handler):
    now = datetime(2026, 12, 18, 18, 30, tzinfo=TZ)
    with caplog.at_level(logging.WARNING, logger="catchthetrain.feedlog"), client(handler) as c:
        assert feedlog.run(tmp_path, 30, now, c) is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert not list(tmp_path.rglob("*.pb"))


def test_main_exits_zero_on_network_failure(tmp_path, monkeypatch):
    def boom(self, url, *a, **kw):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.Client, "get", boom)
    assert feedlog.main(["--dir", str(tmp_path)]) == 0
    assert not list(tmp_path.rglob("*.pb"))


def test_main_outside_window_does_nothing(tmp_path, monkeypatch):
    def fail(*a, **kw):
        raise AssertionError("should not fetch")

    monkeypatch.setattr(httpx.Client, "get", fail)
    monkeypatch.setattr(feedlog, "in_window", lambda now, days: False)
    assert feedlog.main(["--dir", str(tmp_path), "--only-in-window"]) == 0


def test_prune_removes_only_old_day_folders(tmp_path: Path):
    for name in ["2026-11-01", "2026-11-17", "2026-11-18", "2026-12-18", "notes", "2026-13-45"]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "170000.pb").write_bytes(b"x")
    (tmp_path / "2026-01-01").write_text("a file, not a folder")

    removed = feedlog.prune(tmp_path, 30, date(2026, 12, 18))

    assert sorted(p.name for p in removed) == ["2026-11-01", "2026-11-17"]
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["2026-01-01", "2026-11-18", "2026-12-18", "2026-13-45", "notes"]


def test_prune_missing_root(tmp_path):
    assert feedlog.prune(tmp_path / "nope", 30, date(2026, 12, 18)) == []


def test_run_prunes_even_when_fetch_fails(tmp_path):
    (tmp_path / "2026-01-01").mkdir()
    with client(lambda req: httpx.Response(500)) as c:
        feedlog.run(tmp_path, 30, datetime(2026, 12, 18, 18, 0, tzinfo=TZ), c)
    assert not (tmp_path / "2026-01-01").exists()
