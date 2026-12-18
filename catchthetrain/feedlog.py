"""Save one snapshot of BART's GTFS-Realtime TripUpdates feed, then prune old snapshots.

Run once a minute during the evening rush by deploy/catchthetrain-feedlog.timer:

    python -m catchthetrain.feedlog [--dir DIR] [--keep-days N] [--only-in-window]

Snapshots are the raw protobuf bytes, stored as DIR/YYYY-MM-DD/HHMMSS.pb (Pacific time), so they can
be re-analysed later (see catchthetrain.feedanalyze). Network errors are logged and the run exits 0.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

# BART's GTFS-Realtime TripUpdates feed: no key, regenerated per request.
# Source: docs/bart-api-investigation.md, https://www.bart.gov/schedules/developers/gtfs-realtime
FEED_URL = "https://api.bart.gov/gtfsrt/tripupdate.aspx"
TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_DIR = "/var/lib/catchthetrain/feedlog"
DEFAULT_KEEP_DAYS = 30
DEFAULT_DAYS = "0-4"  # Mon..Fri (Monday = 0)
WINDOW_START = time(17, 0)
WINDOW_END = time(20, 0)  # exclusive
TIMEOUT = 15.0

log = logging.getLogger("catchthetrain.feedlog")
_DAY_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_days(spec: str) -> set[int]:
    """'0-4' or '0,2,4' (Monday = 0) -> weekday numbers."""
    days: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            days.update(range(int(a), int(b) + 1))
        elif part:
            days.add(int(part))
    if not days or not days <= set(range(7)):
        raise ValueError(f"bad day spec {spec!r}; use weekday numbers 0-6, Monday = 0")
    return days


def in_window(now: datetime, days: set[int], start: time = WINDOW_START, end: time = WINDOW_END) -> bool:
    """True if `now` (converted to Pacific time) is on a commute day within [start, end)."""
    local = now.astimezone(TZ)
    return local.weekday() in days and start <= local.time() < end


def snapshot_path(root: Path, now: datetime) -> Path:
    local = now.astimezone(TZ)
    return root / local.strftime("%Y-%m-%d") / local.strftime("%H%M%S.pb")


def fetch(client: httpx.Client, url: str = FEED_URL) -> bytes | None:
    """Raw feed bytes, or None (with a warning logged) on any network/HTTP error."""
    try:
        r = client.get(url)
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("feed fetch failed: %s: %s", type(e).__name__, e)
        return None
    if not r.content:
        log.warning("feed fetch returned an empty body")
        return None
    return r.content


def save(root: Path, now: datetime, data: bytes) -> Path:
    path = snapshot_path(root, now)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".pb.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)  # atomic: readers never see a half-written file
    return path


def prune(root: Path, keep_days: int, today: date) -> list[Path]:
    """Delete YYYY-MM-DD folders older than `keep_days` days before `today`. Other entries are left alone."""
    if not root.is_dir():
        return []
    cutoff = today - timedelta(days=keep_days)
    removed = []
    for d in sorted(root.iterdir()):
        if not (d.is_dir() and _DAY_DIR.match(d.name)):
            continue
        try:
            day = date.fromisoformat(d.name)
        except ValueError:
            continue
        if day < cutoff:
            shutil.rmtree(d)
            removed.append(d)
    return removed


def run(root: Path, keep_days: int, now: datetime, client: httpx.Client, url: str = FEED_URL) -> Path | None:
    data = fetch(client, url)
    path = None
    if data is not None:
        path = save(root, now, data)
        log.info("saved %s (%d bytes)", path, len(data))
    for d in prune(root, keep_days, now.astimezone(TZ).date()):
        log.info("pruned %s", d)
    return path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m catchthetrain.feedlog", description=__doc__.splitlines()[0])
    p.add_argument("--dir", default=os.environ.get("FEEDLOG_DIR") or DEFAULT_DIR,
                   help=f"snapshot root (env FEEDLOG_DIR, default {DEFAULT_DIR})")
    p.add_argument("--keep-days", type=int, default=int(os.environ.get("FEEDLOG_KEEP_DAYS") or DEFAULT_KEEP_DAYS),
                   help=f"delete day folders older than this (env FEEDLOG_KEEP_DAYS, default {DEFAULT_KEEP_DAYS})")
    p.add_argument("--only-in-window", action="store_true",
                   help="do nothing outside 17:00-19:59 Pacific on commute days (safety net for the timer)")
    p.add_argument("--days", default=os.environ.get("FEEDLOG_DAYS") or DEFAULT_DAYS,
                   help="commute weekdays for --only-in-window, Monday = 0 (env FEEDLOG_DAYS, default 0-4)")
    p.add_argument("--url", default=FEED_URL, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # our own "saved ..." line is enough

    now = datetime.now(TZ)
    if args.only_in_window and not in_window(now, parse_days(args.days)):
        log.info("outside the logging window (%s); skipping", now.strftime("%a %H:%M %Z"))
        return 0
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True,
                      headers={"User-Agent": "catchthetrain-feedlog"}) as client:
        run(Path(args.dir), args.keep_days, now, client, args.url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
