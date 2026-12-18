import io
import zipfile
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from catchthetrain import feedanalyze as fa

TZ = ZoneInfo("America/Los_Angeles")


def gtfs_zip() -> bytes:
    files = {
        "stops.txt": "stop_id,stop_name,parent_station\n"
                     "CIVC,Civic Center,\nM40-2,Civic Center,CIVC\nK10-2,West Oakland,WOAK\n"
                     "L30-2,Bay Fair,BAYF\nA80-2,Union City,UCTY\nM40-1,Civic Center,CIVC\nM50-1,16th St,16TH\n",
        "trips.txt": "route_id,service_id,trip_id,trip_headsign\n6,wk,T1,Berryessa\n6,wk,T2,Daly City\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                          "T1,17:53:00,17:53:00,M40-2,1\nT1,18:05:00,18:05:00,K10-2,2\n"
                          "T1,18:30:00,18:30:00,L30-2,3\nT1,18:40:00,18:40:00,A80-2,4\n"
                          # westbound: serves CIVC but not WOAK afterwards -> excluded
                          "T2,17:50:00,17:50:00,M40-1,1\nT2,17:53:00,17:53:00,M50-1,2\n",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def test_scheduled_handles_after_midnight():
    assert fa.scheduled(date(2026, 12, 18), 25 * 3600 + 60) == datetime(2026, 12, 19, 1, 1, tzinfo=TZ)


def test_analyse_reports_deltas_per_train():
    rt = pytest.importorskip("google.transit.gtfs_realtime_pb2")
    static = fa.load_static(gtfs_zip())

    def snap(civc_dep: datetime | None, ucty_arr: datetime) -> bytes:
        m = rt.FeedMessage()
        m.header.gtfs_realtime_version = "1.0"
        for tid in ("T1", "T2"):
            tu = m.entity.add(id=tid).trip_update
            tu.trip.trip_id = tid
            if tid == "T2":
                s = tu.stop_time_update.add(stop_id="M40-1")
                s.departure.time = int(datetime(2026, 12, 18, 17, 55, tzinfo=TZ).timestamp())
                continue
            if civc_dep:
                s = tu.stop_time_update.add(stop_id="M40-2")
                s.departure.time = int(civc_dep.timestamp())
            s = tu.stop_time_update.add(stop_id="A80-2")
            s.arrival.time = int(ucty_arr.timestamp())
        return m.SerializeToString()

    d = lambda h, m, s=0: datetime(2026, 12, 18, h, m, s, tzinfo=TZ)  # noqa: E731
    snaps = [snap(d(17, 59), d(18, 46)), snap(d(17, 56, 30), d(18, 43)), snap(None, d(18, 42, 30)), b"garbage"]
    day = date(2026, 12, 18)

    civc = fa.analyse(snaps, static, day, fa.LEGS[0])
    assert [r.trip_id for r in civc] == ["T1"]
    assert civc[0].deltas == [6.0, 3.5]
    assert civc[0].max_delta == 6.0

    ucty = fa.analyse(snaps, static, day, fa.LEGS[1])
    assert ucty[0].deltas[-1] == 2.5
    assert "+2.5" in fa.format_rows(fa.LEGS[1], ucty)
