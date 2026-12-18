import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from catchthetrain.bart import Bart, one_or_many

TZ = ZoneInfo("America/Los_Angeles")


def test_one_or_many():
    assert one_or_many(None) == []
    assert one_or_many({"a": 1}) == [{"a": 1}]
    assert one_or_many([1, 2]) == [1, 2]


def test_sched_parses_single_and_multi_leg_trips():
    payload = {"root": {"schedule": {"request": {"trip": [
        {"@origTimeMin": "9:52 AM", "@origTimeDate": "09/21/2026 ", "@destTimeMin": "10:25 AM",
         "@destTimeDate": "09/21/2026 ", "leg": {"@trainHeadStation": "Richmond"}},
        {"@origTimeMin": "11:58 PM", "@origTimeDate": "09/21/2026 ", "@destTimeMin": "12:31 AM",
         "@destTimeDate": "09/22/2026 ", "leg": [{"@trainHeadStation": "Daly City"}, {"@trainHeadStation": "SFO"}]},
    ]}}}}
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(req.url.params)
        return httpx.Response(200, json=payload)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await Bart("k", TZ, http).depart("UCTY", "CIVC", datetime(2026, 9, 21, 9, 40, tzinfo=TZ))

    trips = asyncio.run(run())
    assert seen["time"] == "9:40am" and seen["date"] == "09/21/2026" and seen["cmd"] == "depart"
    assert trips[0].depart == datetime(2026, 9, 21, 9, 52, tzinfo=TZ)
    assert trips[0].heads == ["Richmond"]
    assert trips[1].arrive == datetime(2026, 9, 22, 0, 31, tzinfo=TZ)
    assert trips[1].heads == ["Daly City", "SFO"]
    assert trips[0].legs == ()  # this canned payload has no leg details


def test_live_summary_skips_cancelled_trains():
    payload = {"root": {"station": {"abbr": "UCTY", "etd": [
        {"destination": "Richmond", "abbreviation": "RICH", "estimate": [
            {"minutes": "Leaving", "delay": "238", "cancelflag": "1"},
            {"minutes": "12", "delay": "0", "cancelflag": "0"},
            {"minutes": "20", "delay": "130", "cancelflag": "0"},
        ]},
        {"destination": "Berryessa", "abbreviation": "BERY", "estimate":
            {"minutes": "5", "delay": "0", "cancelflag": "1"}},
    ]}}}

    async def run():
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
        async with httpx.AsyncClient(transport=transport) as http:
            return await Bart("k", TZ, http).live_summary("UCTY", [], datetime(2026, 9, 21, 21, 50, tzinfo=TZ))

    # Clock times, not "12m": the line stays right however late the message is read.
    assert asyncio.run(run()) == "Richmond: 10:02, 10:10 (+2 min late)"


def test_sched_parses_legs_with_route_and_transfer_times():
    leg = lambda o, d, t1, t2, line, head: {  # noqa: E731
        "@origin": o, "@destination": d, "@origTimeMin": t1, "@origTimeDate": "12/18/2026",
        "@destTimeMin": t2, "@destTimeDate": "12/18/2026", "@line": line, "@trainHeadStation": head}
    payload = {"root": {"schedule": {"request": {"trip": {
        "@origTimeMin": "07:41 PM", "@origTimeDate": "12/18/2026", "@destTimeMin": "08:43 PM",
        "@destTimeDate": "12/18/2026", "leg": [
            leg("CIVC", "BAYF", "07:41 PM", "08:13 PM", "ROUTE 12", "Dublin/Pleasanton"),
            leg("BAYF", "UCTY", "08:29 PM", "08:43 PM", "ROUTE 4", "Berryessa")]}}}}}
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(req.url.params)
        return httpx.Response(200, json=payload)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await Bart("k", TZ, http).depart("CIVC", "UCTY", datetime(2026, 12, 18, 19, 40, tzinfo=TZ), before=2)

    (t,) = asyncio.run(run())
    assert seen["b"] == "2"
    assert [(g.orig, g.dest, g.route, g.depart.strftime("%H:%M"), g.arrive.strftime("%H:%M")) for g in t.legs] == [
        ("CIVC", "BAYF", "12", "19:41", "20:13"), ("BAYF", "UCTY", "4", "20:29", "20:43")]
