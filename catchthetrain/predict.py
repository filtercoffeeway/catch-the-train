"""Lays BART's real-time predictions over timetable trips from the Legacy planner.

For trains in the next ~90 minutes, each leg is matched to its GTFS trip and its departure/arrival
replaced with the predicted timestamps. Cancelled trains and transfers that no longer connect are
dropped. If the timetable or the feed is unavailable, trips are returned unchanged."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta

from .bart import Leg, Trip
from .gtfs import Timetable, TimetableSource
from .realtime import Feed, Realtime

log = logging.getLogger(__name__)

HORIZON = timedelta(minutes=90)  # predictions further out are just the timetable
PAST = timedelta(minutes=30)  # how far behind schedule a train can be and still be looked up
MIN_TRANSFER = timedelta(0)  # BART times transfers to the minute; a late arrival misses the train

DROP = object()  # a leg that can't be ridden (cancelled, skipped, already gone)


class Predictor:
    def __init__(self, timetable: TimetableSource, realtime: Realtime, horizon: timedelta = HORIZON):
        self.timetable, self.realtime, self.horizon = timetable, realtime, horizon

    async def apply(self, trips: list[Trip], now: datetime) -> list[Trip]:
        tt = self.timetable.current()
        if tt is None:
            return trips
        try:
            trips = _dedupe([later_equivalent(tt, t) for t in trips])
        except Exception:  # noqa: BLE001
            log.exception("later-itinerary search failed")
        if not any(now - PAST <= t.planned_depart <= now + self.horizon for t in trips):
            return trips
        feed = await self.realtime.feed()
        if feed is None:
            return trips
        try:
            out = [overlay(tt, feed, t, now, self.horizon) for t in trips]
        except Exception:  # noqa: BLE001 — never lose a plan over real-time data
            log.exception("prediction overlay failed; using timetable")
            return trips
        return [t for t in out if t is not None]


def overlay(tt: Timetable, feed: Feed, trip: Trip, now: datetime, horizon: timedelta = HORIZON) -> Trip | None:
    """`trip` with predicted times, or None if it can't be made (cancelled or broken transfer)."""
    if not trip.legs or not now - PAST <= trip.planned_depart <= now + horizon:
        return trip
    legs = []
    for leg in trip.legs:
        new = _leg(tt, feed, leg)
        if new is DROP:
            return None
        legs.append(new)
    for a, b in zip(legs, legs[1:]):
        if a.arrive + MIN_TRANSFER > b.depart:
            log.info("transfer at %s missed: arrive %s, train leaves %s", a.dest, a.arrive, b.depart)
            return None
    if not any(leg.live for leg in legs):
        return replace(trip, legs=tuple(legs))
    return replace(trip, depart=legs[0].depart, arrive=legs[-1].arrive, legs=tuple(legs),
                   sched_depart=trip.planned_depart, sched_arrive=trip.planned_arrive, live=True)


def _leg(tt: Timetable, feed: Feed, leg: Leg) -> Leg | object:
    sched_dep, sched_arr = leg.sched_depart or leg.depart, leg.sched_arrive or leg.arrive
    m = tt.match(leg.orig, leg.route, sched_dep)
    if m is None:
        return leg
    t, i, _ = m
    j = t.index(leg.dest, i)
    if j is None:
        return leg
    board, alight = t.stops[i].stop_id, t.stops[j].stop_id
    main = feed.trip(t.trip_id)
    if main is not None and main.canceled:
        return DROP
    po = main.stops.get(board) if main else None
    pd = main.stops.get(alight) if main else None
    ebart = None
    if po is None:
        # eBART: live ids don't match the timetable (and the BART part of a through train keeps the timetable
        # id but starts at Pittsburg/Bay Point). Match the boarding platform by nearest predicted time.
        ebart = feed.nearest(board, sched_dep, tt.trips)
        if ebart is not None:
            po, pd = ebart.stops.get(board), pd or ebart.stops.get(alight)
    if main is None and ebart is None:
        return leg
    if (po and po.skipped) or (pd and pd.skipped):
        return DROP
    dep, arr = po.leave if po else None, pd.reach if pd else None
    if dep is None and arr is None:
        return leg
    if dep is None:
        if pd is not None and ebart is None:  # the feed only lists stops ahead: it has left the boarding station
            return DROP
        dep = sched_dep + max(timedelta(0), arr - sched_arr)
    if arr is None:
        arr = sched_arr + max(timedelta(0), dep - sched_dep)
    return replace(leg, depart=dep, arrive=arr, trip_id=(ebart or main).trip_id,
                   sched_depart=sched_dep, sched_arrive=sched_arr, live=True)


def later_equivalent(tt: Timetable, trip: Trip) -> Trip:
    """For a transfer itinerary, a timetable itinerary that leaves later but arrives no later, if there is
    one. The Legacy planner sometimes misses these (7:41 PM CIVC→UCTY via Bay Fair vs. a 7:44 train
    via 12th St reaching Union City at the same 8:43 PM)."""
    if len(trip.legs) < 2 or trip.live:
        return trip
    found = tt.later_itinerary(trip.orig, trip.dest, trip.depart, trip.arrive)
    if not found:
        return trip
    day, hops = found
    legs = tuple(
        Leg(h.trip.stops[h.board].station, h.trip.stops[h.alight].station,
            tt.at(day, h.trip.stops[h.board].depart), tt.at(day, h.trip.stops[h.alight].arrive),
            h.trip.headsign, h.trip.route, h.trip.trip_id)
        for h in hops)
    if legs[0].depart <= trip.depart or legs[-1].arrive > trip.arrive:
        return trip
    return Trip(trip.orig, trip.dest, legs[0].depart, legs[-1].arrive, [leg.head for leg in legs], legs)


def _dedupe(trips: list[Trip]) -> list[Trip]:
    seen, out = set(), []
    for t in trips:
        k = (t.depart, t.arrive)
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out
