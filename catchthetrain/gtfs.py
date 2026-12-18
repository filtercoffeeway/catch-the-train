"""BART's static GTFS timetable: maps planned legs to GTFS trip ids and stops, so real-time
predictions (keyed by trip id and platform stop id) can be laid over them."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import time as systime
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

import httpx

log = logging.getLogger(__name__)

GTFS_URL = "https://www.bart.gov/dev/schedules/google_transit.zip"
REFRESH = timedelta(days=1)
DAY = 86400


@dataclass(frozen=True)
class StopTime:
    stop_id: str  # platform, e.g. "A80-1"
    station: str  # parent station code, e.g. "UCTY"
    arrive: int  # seconds after the service day's midnight (may exceed 24h)
    depart: int


@dataclass(frozen=True)
class TTrip:
    trip_id: str
    route: str
    service: str
    headsign: str
    stops: tuple[StopTime, ...]

    def index(self, station: str, after: int = -1) -> int | None:
        for i in range(after + 1, len(self.stops)):
            if self.stops[i].station == station:
                return i
        return None


@dataclass(frozen=True)
class Hop:
    """One train ride found in the timetable (used for the one-transfer search)."""
    trip: TTrip
    board: int  # stop index
    alight: int


def _secs(s: str) -> int | None:
    try:
        h, m, sec = s.strip().split(":")
        return int(h) * 3600 + int(m) * 60 + int(sec)
    except ValueError:
        return None


class Timetable:
    def __init__(self, trips: dict[str, TTrip], calendar: dict[str, tuple], exceptions: dict[tuple[str, date], int],
                 tz: tzinfo):
        self.trips, self.tz = trips, tz
        self._calendar, self._exceptions = calendar, exceptions
        self._services: dict[date, frozenset[str]] = {}
        self.by_station: dict[str, list[tuple[int, str, int]]] = {}  # station -> (depart secs, trip_id, index)
        for t in trips.values():
            for i, st in enumerate(t.stops):
                self.by_station.setdefault(st.station, []).append((st.depart, t.trip_id, i))
        for v in self.by_station.values():
            v.sort()

    @classmethod
    def from_zip(cls, data: bytes, tz: tzinfo) -> Timetable:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            def rows(name: str):
                with z.open(name) as f:
                    yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))

            station = {}
            for r in rows("stops.txt"):
                station[r["stop_id"]] = r.get("parent_station") or r["stop_id"]
            times: dict[str, list[tuple[int, StopTime]]] = {}
            for r in rows("stop_times.txt"):
                arr, dep = _secs(r["arrival_time"]), _secs(r["departure_time"])
                if arr is None and dep is None:
                    continue
                arr, dep = arr if arr is not None else dep, dep if dep is not None else arr
                times.setdefault(r["trip_id"], []).append(
                    (int(r["stop_sequence"]), StopTime(r["stop_id"], station.get(r["stop_id"], r["stop_id"]), arr, dep)))
            trips = {}
            for r in rows("trips.txt"):
                st = times.get(r["trip_id"])
                if st:
                    trips[r["trip_id"]] = TTrip(r["trip_id"], r["route_id"], r["service_id"], r.get("trip_headsign", ""),
                                                tuple(s for _, s in sorted(st, key=lambda x: x[0])))
            calendar = {}
            names = ("calendar.txt", "calendar_dates.txt")
            present = set(z.namelist())
            if names[0] in present:
                for r in rows(names[0]):
                    days = tuple(r[d] == "1" for d in
                                 ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
                    calendar[r["service_id"]] = (_date(r["start_date"]), _date(r["end_date"]), days)
            exceptions = {}
            if names[1] in present:
                for r in rows(names[1]):
                    exceptions[(r["service_id"], _date(r["date"]))] = int(r["exception_type"])
        return cls(trips, calendar, exceptions, tz)

    # ---- service days ----

    def services(self, d: date) -> frozenset[str]:
        if d not in self._services:
            on = {s for s, (start, end, days) in self._calendar.items() if start <= d <= end and days[d.weekday()]}
            for (s, ed), kind in self._exceptions.items():
                if ed == d:
                    (on.add if kind == 1 else on.discard)(s)
            self._services[d] = frozenset(on)
        return self._services[d]

    def _midnight(self, d: date) -> datetime:
        return datetime.combine(d, time(0), self.tz)

    def at(self, d: date, secs: int) -> datetime:
        return self._midnight(d) + timedelta(seconds=secs)

    def _days(self, when: datetime) -> list[tuple[date, int]]:
        """(service day, seconds into it) pairs that `when` could belong to (after-midnight trips run on the
        previous day's service)."""
        when = when.astimezone(self.tz)
        out = []
        for back in (0, 1):
            d = when.date() - timedelta(days=back)
            out.append((d, int((when - self._midnight(d)).total_seconds())))
        return out

    # ---- lookups ----

    def match(self, station: str, route: str, when: datetime, slack: int = 59) -> tuple[TTrip, int, date] | None:
        """The trip on `route` leaving `station` at the scheduled time `when` (minute resolution)."""
        for d, secs in self._days(when):
            active = self.services(d)
            for dep, tid, i in self.by_station.get(station, ()):
                if abs(dep - secs) > slack:
                    continue
                t = self.trips[tid]
                if t.service in active and (not route or t.route == route):
                    return t, i, d
        return None

    def later_itinerary(self, orig: str, dest: str, depart: datetime, arrive: datetime,
                        min_transfer: int = 60) -> tuple[date, list[Hop]] | None:
        """The latest way from orig (leaving after `depart`) to dest that still arrives by `arrive`, with at
        most one transfer. None if nothing leaves later than `depart`."""
        best: tuple | None = None  # (depart secs, -arrive secs, -transfers, day, hops)
        for d, dep_secs in self._days(depart):
            arr_secs = int((arrive.astimezone(self.tz) - self._midnight(d)).total_seconds())
            active = self.services(d)
            # Latest time you can leave each station and still reach dest by `arrive`, with the ride that does it.
            reach: dict[str, tuple[int, Hop]] = {}
            for t in self.trips.values():
                if t.service not in active:
                    continue
                j = t.index(dest)
                if j is None or t.stops[j].arrive > arr_secs or t.stops[j].arrive < arr_secs - 3 * 3600:
                    continue
                for i in range(j):
                    st = t.stops[i]
                    if st.station not in reach or st.depart > reach[st.station][0]:
                        reach[st.station] = (st.depart, Hop(t, i, j))
            for dep, tid, i in self.by_station.get(orig, ()):
                if not dep_secs < dep <= arr_secs:
                    continue
                t = self.trips[tid]
                if t.service not in active:
                    continue
                for k in range(i + 1, len(t.stops)):
                    st = t.stops[k]
                    if st.station == dest:
                        hops = [Hop(t, i, k)] if st.arrive <= arr_secs else None
                    elif st.station in reach and st.station != orig and st.arrive + min_transfer <= reach[st.station][0]:
                        hops = [Hop(t, i, k), reach[st.station][1]]
                    else:
                        continue
                    if hops:
                        cand = (dep, -hops[-1].trip.stops[hops[-1].alight].arrive, -len(hops), d, hops)
                        if best is None or cand[:3] > best[:3]:
                            best = cand
        return (best[3], best[4]) if best else None


def _date(s: str) -> date:
    return datetime.strptime(s.strip(), "%Y%m%d").date()


class TimetableSource:
    """Keeps a Timetable loaded and refreshes it daily. Never blocks a caller on a download: `current()`
    returns what's loaded (possibly None) and starts a background refresh when it's stale."""

    def __init__(self, http: httpx.AsyncClient, tz: tzinfo, cache_path: str = "", url: str = GTFS_URL):
        self.http, self.tz, self.cache_path, self.url = http, tz, cache_path, url
        self.table: Timetable | None = None
        self.loaded_at = 0.0
        self._task: asyncio.Task | None = None

    def current(self) -> Timetable | None:
        if systime.time() - self.loaded_at > REFRESH.total_seconds() and (self._task is None or self._task.done()):
            try:
                self._task = asyncio.get_running_loop().create_task(self.refresh())
            except RuntimeError:  # no running loop (sync tests)
                pass
        return self.table

    async def refresh(self) -> None:
        try:
            data = await self._fetch()
            self.table = await asyncio.to_thread(Timetable.from_zip, data, self.tz)
            log.info("GTFS timetable loaded: %d trips", len(self.table.trips))
        except Exception:  # noqa: BLE001 — keep the old table; plans fall back to the Legacy API alone
            log.exception("GTFS timetable load failed")
        self.loaded_at = systime.time() if self.table else systime.time() - REFRESH.total_seconds() + 900

    async def _fetch(self) -> bytes:
        path = self.cache_path
        if path and self.table is None and os.path.exists(path) and \
                systime.time() - os.path.getmtime(path) < REFRESH.total_seconds():
            with open(path, "rb") as f:
                return f.read()
        r = await self.http.get(self.url, follow_redirects=True, timeout=60,
                                headers={"User-Agent": "catchthetrain/1.0"})
        r.raise_for_status()
        if not r.content.startswith(b"PK"):
            raise ValueError(f"GTFS download is not a zip ({r.headers.get('content-type')})")
        if path:
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(r.content)
            os.replace(tmp, path)
        return r.content
