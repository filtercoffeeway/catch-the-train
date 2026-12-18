"""BART's GTFS-Realtime TripUpdates feed: the same predictions bart.gov shows, per trip and platform,
with absolute timestamps. Cached briefly so every user and the alert loop share one fetch."""
from __future__ import annotations

import asyncio
import logging
import time as systime
from collections.abc import Container
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo

import httpx
from google.transit import gtfs_realtime_pb2 as rt

log = logging.getLogger(__name__)

TRIP_UPDATES_URL = "https://api.bart.gov/gtfsrt/tripupdate.aspx"

CANCELED = rt.TripDescriptor.CANCELED
SKIPPED = rt.TripUpdate.StopTimeUpdate.SKIPPED


@dataclass(frozen=True)
class StopPred:
    arrive: datetime | None
    depart: datetime | None
    skipped: bool = False

    @property
    def leave(self) -> datetime | None:
        return self.depart or self.arrive

    @property
    def reach(self) -> datetime | None:
        return self.arrive or self.depart


@dataclass(frozen=True)
class TripPred:
    trip_id: str
    canceled: bool = False
    stops: dict[str, StopPred] = field(default_factory=dict)  # platform stop_id -> prediction


class Feed:
    def __init__(self, trips: dict[str, TripPred], fetched: datetime):
        self.trips, self.fetched = trips, fetched

    @classmethod
    def parse(cls, data: bytes, tz: tzinfo) -> Feed:
        msg = rt.FeedMessage()
        msg.ParseFromString(data)

        def ts(ev) -> datetime | None:
            # Use the predicted absolute `time`; BART's `delay` stays 0 for trains that are a minute behind.
            return datetime.fromtimestamp(ev.time, tz) if ev.time else None

        trips = {}
        for e in msg.entity:
            if not e.HasField("trip_update"):
                continue
            tu = e.trip_update
            stops = {
                s.stop_id: StopPred(ts(s.arrival) if s.HasField("arrival") else None,
                                    ts(s.departure) if s.HasField("departure") else None,
                                    s.schedule_relationship == SKIPPED)
                for s in tu.stop_time_update
            }
            tid = tu.trip.trip_id or e.id
            trips[tid] = TripPred(tid, tu.trip.schedule_relationship == CANCELED, stops)
        stamp = msg.header.timestamp
        return cls(trips, datetime.fromtimestamp(stamp, tz) if stamp else datetime.now(tz))

    def trip(self, trip_id: str) -> TripPred | None:
        return self.trips.get(trip_id)

    def nearest(self, stop_id: str, scheduled: datetime, known: Container[str],
                early: timedelta = timedelta(minutes=2), late: timedelta = timedelta(minutes=20)) -> TripPred | None:
        """Fallback for trips whose live id isn't in the timetable (eBART): the unknown live trip at this
        platform whose predicted departure is closest to the scheduled one."""
        best, gap = None, None
        for tid, tp in self.trips.items():
            if tid in known or tp.canceled or stop_id not in tp.stops:
                continue
            t = tp.stops[stop_id].leave
            if t is None or not scheduled - early <= t <= scheduled + late:
                continue
            d = abs(t - scheduled)
            if gap is None or d < gap:
                best, gap = tp, d
        return best


class Realtime:
    def __init__(self, http: httpx.AsyncClient, tz: tzinfo, ttl: float = 20, max_stale: float = 120,
                 url: str = TRIP_UPDATES_URL):
        self.http, self.tz, self.ttl, self.max_stale, self.url = http, tz, ttl, max_stale, url
        self._feed: Feed | None = None
        self._at = self._next = 0.0
        self._lock = asyncio.Lock()

    async def feed(self) -> Feed | None:
        """The current feed, refetched at most every `ttl` seconds. None if BART can't be reached (and no
        fetch in the last `max_stale` seconds worked), so callers fall back to the timetable."""
        async with self._lock:
            now = systime.monotonic()
            if now >= self._next:
                self._next = now + self.ttl  # also backs off after a failure
                try:
                    r = await self.http.get(self.url, timeout=10)
                    r.raise_for_status()
                    self._feed, self._at = Feed.parse(r.content, self.tz), now
                except Exception as e:  # noqa: BLE001 — real time is an overlay; never break a plan over it
                    log.warning("GTFS-RT fetch failed: %s", e)
            if self._feed is not None and now - self._at > self.max_stale:
                return None
            return self._feed
