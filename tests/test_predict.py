"""Real-time overlay: canned static GTFS + GTFS-RT TripUpdates, no network."""
import asyncio
import io
import zipfile
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from google.transit import gtfs_realtime_pb2 as rt

from catchthetrain import alerts
from catchthetrain.bart import Leg, Trip
from catchthetrain.gtfs import Timetable
from catchthetrain.planner import Option, Planner
from catchthetrain.predict import Predictor, later_equivalent, overlay
from catchthetrain.profile import Profile
from catchthetrain.realtime import Feed, Realtime

TZ = ZoneInfo("America/Los_Angeles")
MIN = timedelta(minutes=1)
DAY = datetime(2026, 12, 18, tzinfo=TZ)  # a Friday


def hm(h, m, s=0):
    return DAY.replace(hour=h, minute=m, second=s)


STOPS = {"M50-2": "CIVC", "K10-1": "12TH", "K10-2": "12TH", "A50-1": "BAYF", "A80-1": "UCTY",
         "E30-1": "ANTC", "E30-2": "ANTC", "E20-2": "PCTR", "C80-2": "PITT"}
TRIPS = {  # trip_id: (route, headsign, [(stop_id, "HH:MM")])
    "G0": ("6", "Berryessa", [("M50-2", "19:13"), ("A80-1", "20:00")]),
    "G1": ("6", "Berryessa", [("M50-2", "19:33"), ("A80-1", "20:20")]),
    "D1": ("12", "Dublin/Pleasanton", [("M50-2", "19:41"), ("A50-1", "20:13")]),
    "R1": ("8", "Richmond", [("M50-2", "19:44"), ("K10-1", "20:00")]),
    "B1": ("4", "Berryessa", [("K10-2", "20:11"), ("A50-1", "20:29"), ("A80-1", "20:43")]),
    "Y1": ("1", "SFO", [("E30-2", "18:27"), ("E20-2", "18:34"), ("C80-2", "18:46"), ("M50-2", "19:30")]),
}


def gtfs_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("stops.txt", "stop_id,stop_name,parent_station\n" +
                   "".join(f"{s},x,{p}\n" for s, p in STOPS.items()))
        z.writestr("trips.txt", "route_id,service_id,trip_id,trip_headsign\n" +
                   "".join(f"{r},WK,{t},{h}\n" for t, (r, h, _) in TRIPS.items()))
        z.writestr("stop_times.txt", "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n" + "".join(
            f"{t},{c}:00,{c}:00,{s},{i}\n" for t, (_, _, sts) in TRIPS.items() for i, (s, c) in enumerate(sts)))
        z.writestr("calendar.txt", "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
                                   "start_date,end_date\nWK,1,1,1,1,1,0,0,20260101,20271231\n")
        z.writestr("calendar_dates.txt", "service_id,date,exception_type\n")
    return buf.getvalue()


TT = Timetable.from_zip(gtfs_zip(), TZ)


def feed_bytes(trips: dict) -> bytes:
    """trips: trip_id -> "CANCELED" or {stop_id: (arrive, depart)} with datetimes."""
    msg = rt.FeedMessage()
    msg.header.gtfs_realtime_version = "1.0"
    msg.header.timestamp = int(hm(19, 0).timestamp())
    for tid, stops in trips.items():
        e = msg.entity.add(id=tid)
        e.trip_update.trip.trip_id = tid
        if stops == "CANCELED":
            e.trip_update.trip.schedule_relationship = rt.TripDescriptor.CANCELED
            continue
        for sid, (arr, dep) in stops.items():
            u = e.trip_update.stop_time_update.add(stop_id=sid)
            u.arrival.time, u.arrival.delay = int(arr.timestamp()), 0  # delay stays 0, as BART sends it
            u.departure.time, u.departure.delay = int(dep.timestamp()), 0
    return msg.SerializeToString()


def feed(trips: dict) -> Feed:
    return Feed.parse(feed_bytes(trips), TZ)


def direct(dep, arr, route="6"):
    return Trip("CIVC", "UCTY", dep, arr, ["Berryessa"], (Leg("CIVC", "UCTY", dep, arr, "Berryessa", route),))


def via_bayf():
    return Trip("CIVC", "UCTY", hm(19, 41), hm(20, 43), ["Dublin/Pleasanton", "Berryessa"], (
        Leg("CIVC", "BAYF", hm(19, 41), hm(20, 13), "Dublin/Pleasanton", "12"),
        Leg("BAYF", "UCTY", hm(20, 29), hm(20, 43), "Berryessa", "4")))


NOW = hm(19, 20)


def test_overlay_uses_predicted_timestamps_not_delay():
    f = feed({"G1": {"M50-2": (hm(19, 35, 40), hm(19, 36, 10)), "A80-1": (hm(20, 23, 30), hm(20, 24))}})
    t = overlay(TT, f, direct(hm(19, 33), hm(20, 20)), NOW)
    assert t.live and t.depart == hm(19, 36, 10) and t.arrive == hm(20, 23, 30)
    assert (t.planned_depart, t.planned_arrive) == (hm(19, 33), hm(20, 20))
    assert t.late == timedelta(minutes=3, seconds=10)
    assert t.legs[0].trip_id == "G1"


def test_overlay_keeps_timetable_beyond_horizon_and_when_unmatched():
    f = feed({"G1": {"M50-2": (hm(19, 40), hm(19, 40)), "A80-1": (hm(20, 27), hm(20, 27))}})
    trip = direct(hm(19, 33), hm(20, 20))
    assert overlay(TT, f, trip, hm(17, 0)) == trip  # more than 90 min out
    assert not overlay(TT, feed({}), trip, NOW).live  # no prediction for this train
    odd = direct(hm(19, 35), hm(20, 22))  # no such timetable train
    assert overlay(TT, f, odd, NOW) == odd


def test_cancelled_train_is_dropped():
    assert overlay(TT, feed({"G1": "CANCELED"}), direct(hm(19, 33), hm(20, 20)), NOW) is None


def test_missed_transfer_is_dropped_and_good_one_kept():
    late = feed({"D1": {"M50-2": (hm(19, 49), hm(19, 50)), "A50-1": (hm(20, 30), hm(20, 30, 30))},
                 "B1": {"A50-1": (hm(20, 29), hm(20, 29, 30)), "A80-1": (hm(20, 43, 40), hm(20, 44))}})
    assert overlay(TT, late, via_bayf(), NOW) is None
    ok = feed({"D1": {"M50-2": (hm(19, 42), hm(19, 42, 20)), "A50-1": (hm(20, 14), hm(20, 14, 30))},
               "B1": {"A50-1": (hm(20, 29), hm(20, 29, 50)), "A80-1": (hm(20, 43, 40), hm(20, 44))}})
    t = overlay(TT, ok, via_bayf(), NOW)
    assert t.depart == hm(19, 42, 20) and t.arrive == hm(20, 43, 40)
    assert [leg.trip_id for leg in t.legs] == ["D1", "B1"]


def test_ebart_falls_back_to_platform_and_nearest_time():
    # Live eBART trips carry ids the timetable doesn't know; the right platform (E30-2) and nearest time win.
    f = feed({"714": {"E30-1": (hm(18, 28), hm(18, 28))},  # other direction
              "716": {"E30-2": (hm(18, 30), hm(18, 31)), "E20-2": (hm(18, 38), hm(18, 38))},
              "718": {"E30-2": (hm(18, 47), hm(18, 47))}})
    trip = Trip("ANTC", "CIVC", hm(18, 27), hm(19, 30), ["SFO"], (Leg("ANTC", "CIVC", hm(18, 27), hm(19, 30), "SFO", "1"),))
    t = overlay(TT, f, trip, hm(18, 0))
    assert t.depart == hm(18, 31) and t.legs[0].trip_id == "716"
    assert t.arrive == hm(19, 34)  # no prediction at CIVC: timetable arrival pushed by the departure delay
    # The BART part of the same train is in the feed under its timetable id: use its CIVC arrival.
    f2 = feed({"716": {"E30-2": (hm(18, 30), hm(18, 31))}, "Y1": {"M50-2": (hm(19, 35), hm(19, 35, 30))}})
    assert overlay(TT, f2, trip, hm(18, 0)).arrive == hm(19, 35)
    # Nothing close enough → timetable.
    assert not overlay(TT, feed({"718": {"E30-2": (hm(18, 50), hm(18, 50))}}), trip, hm(18, 0)).live


def test_later_itinerary_with_same_arrival_replaces_transfer():
    # §3b: 7:41 via Bay Fair and 7:44 via 12th St both reach Union City at 8:43.
    t = later_equivalent(TT, via_bayf())
    assert (t.depart, t.arrive) == (hm(19, 44), hm(20, 43))
    assert [(leg.orig, leg.dest, leg.trip_id) for leg in t.legs] == [("CIVC", "12TH", "R1"), ("12TH", "UCTY", "B1")]


# ---- through the planner ----

P = Profile(
    home_stations=("UCTY",), office_station="CIVC", drive={"UCTY": 20 * MIN},
    park_walk=7 * MIN, office_walk=10 * MIN, buffer=3 * MIN, days=frozenset({4}),
    morning=(time(9, 30), time(10, 30)), evening=(time(19), time(20)), lead=10 * MIN,
)


class FakeBart:
    def __init__(self):
        self.calls = []

    async def depart(self, orig, dest, at, after=4, before=0):
        self.calls.append(before)
        trips = [direct(hm(19, 13), hm(20, 0)), direct(hm(19, 33), hm(20, 20))]
        return [t for t in trips if t.depart >= at] if before == 0 else trips


class Source:
    def __init__(self, tt):
        self.tt = tt

    def current(self):
        return self.tt


class FixedRealtime:
    def __init__(self, f):
        self.f = f

    async def feed(self):
        return self.f


def to_home(f, tt=TT):
    bart = FakeBart()
    opts = asyncio.run(Planner(bart, Predictor(Source(tt), FixedRealtime(f))).to_home(P, hm(19, 5), "UCTY", 4, hm(19, 5)))
    return bart, opts


def test_late_train_scheduled_in_the_past_is_still_offered():
    # On the platform by 19:05 + 10 walk + 3 buffer = 19:18. The 19:13 is 9 min late → leaves 19:22.
    f = feed({"G0": {"M50-2": (hm(19, 21, 30), hm(19, 22)), "A80-1": (hm(20, 9), hm(20, 9))}})
    bart, opts = to_home(f)
    assert bart.calls == [2]  # asked for earlier trains too
    assert [(o.trip.depart, o.trip.planned_depart) for o in opts] == [(hm(19, 22), hm(19, 13)), (hm(19, 33), hm(19, 33))]
    assert opts[0].leave == hm(19, 9) and opts[0].arrive == hm(20, 9) + 27 * MIN
    # Without a prediction it's gone.
    assert [o.trip.depart for o in to_home(feed({}))[1]] == [hm(19, 33)]


def test_cancelled_train_not_offered():
    assert [o.trip.depart for o in to_home(feed({"G1": "CANCELED"}))[1]] == []


def test_feed_failure_falls_back_to_timetable():
    async def run():
        transport = httpx.MockTransport(lambda req: httpx.Response(503, text="down"))
        async with httpx.AsyncClient(transport=transport) as http:
            return await Planner(FakeBart(), Predictor(Source(TT), Realtime(http, TZ))).to_home(
                P, hm(19, 5), "UCTY", 4, hm(19, 5))

    opts = asyncio.run(run())
    assert [(o.trip.depart, o.trip.live) for o in opts] == [(hm(19, 33), False)]
    # No timetable loaded yet: also plain timetable.
    assert [o.trip.depart for o in to_home(feed({"G0": "CANCELED"}), tt=None)[1]] == [hm(19, 33)]


def test_realtime_is_cached_between_calls():
    hits = []

    def handler(req):
        hits.append(req)
        return httpx.Response(200, content=feed_bytes({"G1": "CANCELED"}))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            r = Realtime(http, TZ)
            return await r.feed(), await r.feed()

    a, b = asyncio.run(run())
    assert a is b and a.trip("G1").canceled and len(hits) == 1


def test_alert_key_stable_when_prediction_moves():
    trip = direct(hm(19, 33), hm(20, 20))
    f1 = feed({"G1": {"M50-2": (hm(19, 34), hm(19, 34)), "A80-1": (hm(20, 21), hm(20, 21))}})
    f2 = feed({"G1": {"M50-2": (hm(19, 38), hm(19, 38)), "A80-1": (hm(20, 25), hm(20, 25))}})
    keys = set()
    for f in (f1, f2):
        t = overlay(TT, f, trip, NOW)
        keys.add(alerts.key("home", Option("UCTY", t, 20 * MIN, t.depart - 13 * MIN, t.arrive)))
    assert keys == {"home|UCTY|19:33"}
    # And once alerted, the moved prediction isn't alerted again.
    t = overlay(TT, f2, trip, NOW)
    o = Option("UCTY", t, 20 * MIN, t.depart - 13 * MIN, t.arrive)
    assert alerts.due("home", [o], hm(19, 20), hm(19, 0), hm(20, 0), 10 * MIN, keys) is None
    assert alerts.due("home", [o], hm(19, 20), hm(19, 0), hm(20, 0), 10 * MIN, set()) == o  # fires on predicted leave


def test_train_time_shows_lateness():
    from catchthetrain.bot import train_time
    assert train_time(hm(20, 6), hm(20, 3)) == "8:06 PM (+3 late, sched 8:03)"
    assert train_time(hm(20, 4, 10), hm(20, 3)) == "8:04 PM"  # BART's usual ~1 min offset: no noise
