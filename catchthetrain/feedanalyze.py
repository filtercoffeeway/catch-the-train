"""Compare a day of feed snapshots (catchthetrain.feedlog) with BART's static GTFS timetable.

    pip install '.[feedlog]'          # needs gtfs-realtime-bindings
    python -m catchthetrain.feedanalyze /var/lib/catchthetrain/feedlog/2026-12-18 --gtfs google_transit.zip

Prints, per train, predicted minus scheduled minutes for
  - departures from Civic Center on eastbound (transbay) trains, i.e. trips that later stop at West Oakland;
  - arrivals at Union City on southbound trains, i.e. trips that earlier stop at Bay Fair.
"final" is the last prediction seen before the train left the feed (closest to what really happened);
"max" is the largest delay predicted at any point.
"""
from __future__ import annotations

import argparse
import csv
import io
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
GTFS_URL = "https://www.bart.gov/dev/schedules/google_transit.zip"


@dataclass(frozen=True)
class Leg:
    station: str  # parent station code, e.g. CIVC
    event: str  # "departure" or "arrival"
    via: str  # another station the trip must also serve...
    via_after: bool  # ...after (True) or before (False) this station
    label: str


LEGS = [
    Leg("CIVC", "departure", "WOAK", True, "Civic Center departures (eastbound)"),
    Leg("UCTY", "arrival", "BAYF", False, "Union City arrivals (from Bay Fair)"),
]


@dataclass
class Static:
    station_of: dict[str, str]  # platform stop_id -> parent station code
    headsign: dict[str, str]  # trip_id -> headsign
    stops: dict[str, list[tuple[int, str, int, int]]]  # trip_id -> [(seq, station, arr_s, dep_s)]


def _secs(hms: str) -> int:
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def load_static(zip_bytes: bytes) -> Static:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        def rows(name):
            with z.open(name) as f:
                yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))

        station_of = {}
        for r in rows("stops.txt"):
            station_of[r["stop_id"]] = r.get("parent_station") or r["stop_id"]
        headsign = {r["trip_id"]: r.get("trip_headsign", "") for r in rows("trips.txt")}
        stops: dict[str, list] = {}
        for r in rows("stop_times.txt"):
            st = station_of.get(r["stop_id"], r["stop_id"])
            stops.setdefault(r["trip_id"], []).append(
                (int(r["stop_sequence"]), st, _secs(r["arrival_time"]), _secs(r["departure_time"])))
    for v in stops.values():
        v.sort()
    return Static(station_of, headsign, stops)


def scheduled(service_day: date, secs: int) -> datetime:
    """GTFS times count from noon minus 12h of the service day (and may exceed 24:00)."""
    noon = datetime(service_day.year, service_day.month, service_day.day, 12, tzinfo=TZ)
    return (noon - timedelta(hours=12) + timedelta(seconds=secs)).astimezone(TZ)


def leg_sched(static: Static, trip_id: str, leg: Leg) -> int | None:
    """Scheduled seconds for this leg on this trip, if the trip fits the leg's direction filter."""
    seq = static.stops.get(trip_id)
    if not seq:
        return None
    idx = next((i for i, s in enumerate(seq) if s[1] == leg.station), None)
    if idx is None:
        return None
    others = seq[idx + 1:] if leg.via_after else seq[:idx]
    if not any(s[1] == leg.via for s in others):
        return None
    return seq[idx][3] if leg.event == "departure" else seq[idx][2]


@dataclass
class Row:
    trip_id: str
    headsign: str
    sched: datetime
    final: datetime | None = None
    max_delta: float | None = None
    canceled: bool = False
    deltas: list[float] = field(default_factory=list)


def analyse(snapshots: list[bytes], static: Static, day: date, leg: Leg) -> list[Row]:
    from google.transit import gtfs_realtime_pb2  # optional extra: pip install '.[feedlog]'

    rows: dict[str, Row] = {}
    for raw in snapshots:
        msg = gtfs_realtime_pb2.FeedMessage()
        try:
            msg.ParseFromString(raw)
        except Exception:  # noqa: BLE001 - a corrupt snapshot shouldn't stop the report
            continue
        for ent in msg.entity:
            if not ent.HasField("trip_update"):
                continue
            tu = ent.trip_update
            tid = tu.trip.trip_id
            secs = leg_sched(static, tid, leg)
            if secs is None:
                continue
            sday = datetime.strptime(tu.trip.start_date, "%Y%m%d").date() if tu.trip.start_date else day
            row = rows.get(tid)
            if row is None:
                row = rows[tid] = Row(tid, static.headsign.get(tid, ""), scheduled(sday, secs))
            if tu.trip.schedule_relationship == gtfs_realtime_pb2.TripDescriptor.CANCELED:
                row.canceled = True
                continue
            for stu in tu.stop_time_update:
                if static.station_of.get(stu.stop_id, stu.stop_id) != leg.station:
                    continue
                ev = getattr(stu, leg.event)
                if not stu.HasField(leg.event) or not ev.time:
                    continue
                pred = datetime.fromtimestamp(ev.time, TZ)
                delta = (pred - row.sched).total_seconds() / 60
                row.final = pred
                row.deltas.append(delta)
                row.max_delta = delta if row.max_delta is None else max(row.max_delta, delta)
    return sorted(rows.values(), key=lambda r: r.sched)


def format_rows(leg: Leg, rows: list[Row]) -> str:
    out = [leg.label, f"  {'sched':>5}  {'final':>8}  {'final Δ':>8}  {'max Δ':>6}  {'n':>3}  trip / headsign"]
    for r in rows:
        if r.canceled and r.final is None:
            out.append(f"  {r.sched:%H:%M}  {'CANCELED':>8}  {'':>8}  {'':>6}  {0:>3}  {r.trip_id} {r.headsign}")
            continue
        if r.final is None:
            continue
        fd = r.deltas[-1]
        out.append(f"  {r.sched:%H:%M}  {r.final:%H:%M:%S}  {fd:+8.1f}  {r.max_delta:+6.1f}  {len(r.deltas):>3}  "
                   f"{r.trip_id} {r.headsign}{'  (canceled later)' if r.canceled else ''}")
    if len(out) == 2:
        out.append("  (no matching trains in these snapshots)")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m catchthetrain.feedanalyze", description=__doc__.splitlines()[0])
    p.add_argument("day_dir", type=Path, help="a feedlog day folder, e.g. .../feedlog/2026-12-18")
    p.add_argument("--gtfs", default=GTFS_URL, help="static GTFS zip: a path or URL (default: BART's current feed)")
    args = p.parse_args(argv)

    if args.gtfs.startswith(("http://", "https://")):
        import httpx
        zip_bytes = httpx.get(args.gtfs, timeout=60, follow_redirects=True).raise_for_status().content
    else:
        zip_bytes = Path(args.gtfs).read_bytes()
    static = load_static(zip_bytes)
    files = sorted(args.day_dir.glob("*.pb"))
    if not files:
        print(f"no snapshots in {args.day_dir}", file=sys.stderr)
        return 1
    day = date.fromisoformat(args.day_dir.name)
    snaps = [f.read_bytes() for f in files]
    print(f"{day}  {len(files)} snapshots {files[0].stem}-{files[-1].stem}; Δ = predicted - scheduled, minutes\n")
    for leg in LEGS:
        print(format_rows(leg, analyse(snaps, static, day, leg)))
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
