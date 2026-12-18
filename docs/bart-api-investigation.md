# BART train-timing investigation

_2026-12-17. Prompted by "train timing seems to be off sometimes; bart.gov shows the correct timings."_

## TL;DR

- **The app plans every leave-by time from BART's *timetable*** (Legacy API `sched.aspx`), never from
  real-time predictions. bart.gov's **Real Time Departures** page shows *predictions*. Any delay,
  hold or cancellation therefore makes the bot's times disagree with bart.gov, and the time-to-leave
  alerts fire on the timetable too.
- The upstream schedule data is **not** stale: legacy `sched.aspx` and the official GTFS static feed
  agreed on all 210 Union City departures for Fri 2026-12-18.
- **bart.gov uses the same real-time source as the Legacy ETD API** (and the GTFS-RT feed is generated
  from the same predictions). A side-by-side fetch matched minute for minute. Confidence: **high**.
- **Recommendation:** keep the timetable for planning further ahead, but overlay **BART's own GTFS-Realtime
  TripUpdates feed** (no key, regenerated on every request, per-trip absolute timestamps, cancellations)
  for trains in the next ~90 min. 511.org adds nothing for BART-only use and has a 60 req/h default limit.
- **Evening CIVC → UCTY (the trip the user reports):** the route choices are right, but eastbound evening
  trains run late and the bot's leave-office time, home ETA and alerts all use the timetable. After 7:33 PM
  every trip has a transfer, and a late first leg can break it unseen. See §3b.
- One clear app-side bug was fixed in this branch: cancelled trains were shown in the "📡 Live" line.

---

## 1. Audit of the current data source

### Endpoints in use

| Use | Endpoint | Where |
|---|---|---|
| Trip planning (all leave-by times, alerts) | `GET https://api.bart.gov/api/sched.aspx?cmd=depart\|arrive&orig=&dest=&date=MM/DD/YYYY&time=h:mmam&b=&a=&key=&json=y` | `catchthetrain/bart.py:61-85` (`Bart._sched`), called from `catchthetrain/planner.py:42,61,78` |
| "📡 Live at …" summary line | `GET https://api.bart.gov/api/etd.aspx?cmd=etd&orig=&key=&json=y` | `catchthetrain/bart.py:87-108` (`Bart.live_summary`), called from `catchthetrain/bot.py:357-366` (`_live`) |

- Key: `BART_KEY` env var, defaulting to BART's public key `MW9S-E7SL-26DU-VV8V` (`catchthetrain/config.py:35`).
- `depart` is called with `b=0, a=4` and `arrive` with `b=4, a=0` (`bart.py:53-59`).

### How times are parsed and shown

- **Time zone:** `ZoneInfo("America/Los_Angeles")` (`config.py:38`). Schedule strings such as
  `"10:00 PM"` plus `"12/17/2026"` are parsed in that zone (`bart.py:49-51`). DST and
  after-midnight trips are handled correctly because each time carries its own `origTimeDate`/`destTimeDate`.
- **Resolution:** the Legacy schedule only has minute resolution. The request time is sent without seconds
  (`_bart_clock`, `bart.py:36-37`). Display uses `fmt_t` (`timeparse.py:49`), also whole minutes, truncated.
- **Leave-by math** (`planner.py`): `leave = scheduled_depart − park_walk − buffer − drive`.
  It never uses a real-time value.
- **Live line** (`bart.py:87-108`, `bot.py:357-366`): shown only under the first option, and only when that
  train is within `LIVE_WINDOW` = 90 min (`bot.py:46`). It shows ETD `minutes` as `"Nm"`, passes `"Leaving"`
  through, and appends `(+N late)` when `delay >= 60` s (`delay // 60`).
- **Polling/caching:** no caching. Alerts run `alert_tick` every 60 s (`bot.py:80`), and each user inside an
  alert window costs one or more `sched.aspx` calls per minute. Commands call the API on demand.

### App-side causes of "wrong-looking" times

| # | Issue | Effect | Status |
|---|---|---|---|
| A1 | **Plans and alerts use only the timetable** (`planner.py`, `alerts.py`). Real-time data is display-only and isn't linked to the planned trip. | A delayed train still produces "leave at X" based on its scheduled time. The user sees a different time on bart.gov. A cancelled train is still offered and alerted on. **This is the main cause.** | Needs the data-source change in §4 |
| A2 | **Systematic +~1 min offset.** BART's predictions sit ~50–75 s after the timetable even for trains it reports as `delay=0` (see §3). The bot shows the timetable minute. | "10:00 PM" in the bot vs "10 min" at 21:50:47 on bart.gov (≈10:01). Harmless for catching the train, but it looks off. | Fixed by A1's fix |
| A3 | **Cancelled trains were shown in the live line.** ETD keeps cancelled estimates with `cancelflag=1` (BART's own doc sample is a `Leaving` + `cancelflag=1` train). bart.gov hides them. | The live line listed a cancelled train as a normal departure. bart.gov marks it as cancelled. | **Fixed in this branch** (`bart.py`, test in `tests/test_bart.py`) |
| A4 | **The live line is a snapshot.** "12m" is relative to when the Telegram message was sent and never refreshes. bart.gov refreshes every 15 s (`rtdUpdate` in bart.gov's JS). | Reading an older message later, the minutes no longer match bart.gov. | Suggest showing an absolute clock time ("≈10:01 PM") instead of relative minutes |
| A5 | **Head matching for the live line is fuzzy and includes every leg's head** (`_matches_head`, `bart.py:111-120`). Legacy `trainHeadStation` is a free-text route name such as `"OAK Airport / Richmond"`, matched against ETD `destination` by substring. | On transfer trips, trains toward the *second* leg's terminus are also listed at the origin, possibly in the wrong direction. | Fixed by A1's fix (match by trip id) |
| A6 | **Alert de-dup key is the scheduled `HH:MM`** (`alerts.py:24-25`). | Fine today. If real-time times are adopted, key by trip id instead, or each prediction change would re-alert. | Note for §4 |
| A7 | `(+N late)` floors seconds to minutes and has no unit (`+2 late`). | Cosmetic. | Optional |

Not a problem: time zone handling, date rollover, and request-time truncation (`to_home` filters out the
same-minute trip with `t.depart >= at_platform`, and `to_office` filters with `leave >= now`).

---

## 2. Available BART data sources

| Source | Data | Freshness | Auth / limits | Format | Status |
|---|---|---|---|---|---|
| **BART Legacy API** – `api.bart.gov/api/etd.aspx` (ETD), `sched.aspx` (schedules), etc. [Docs](https://api.bart.gov/docs/overview/index.aspx), [ETD docs](https://api.bart.gov/docs/etd/etd.aspx), [overview page](https://www.bart.gov/schedules/developers/api) | ETD: real-time minutes-to-departure per destination, platform, car count, `delay` (s), `cancelflag`, `dynamicflag`. `sched`: timetable trip planner. | ETD is live (BART's prediction system). `sched` follows the published timetable. | Key needed. The public key works; registering your own is recommended. No published numeric limit ("don't hog community resources"). | XML, or XML-converted JSON (`json=y`) with object-vs-array quirks | **Supported but legacy.** BART's page: "has been around a long time. For more up-to-date, supported standards, check out our GTFS and GTFS-RT feeds." Some commands are already removed (`cmd=scheds` returns "deprecated as of Dec 2nd 2019"). |
| **BART GTFS static** – `https://www.bart.gov/dev/schedules/google_transit.zip` ([page](https://www.bart.gov/schedules/developers/gtfs)) | Timetable, stops, trips, transfers, fares | Republished on schedule changes. The current feed is v72 with service through 2027-01-08/10. | No key | GTFS CSV zip | Current, recommended |
| **BART GTFS-Realtime** – `https://api.bart.gov/gtfsrt/tripupdate.aspx`, `https://api.bart.gov/gtfsrt/alerts.aspx` ([page](https://www.bart.gov/schedules/developers/gtfs-realtime)) | TripUpdates: per-trip predicted arrival and departure **epoch timestamps** for every upcoming stop, keyed by GTFS `trip_id`, with `schedule_relationship` (ADDED/CANCELED). Alerts: service advisories. | **Regenerated per request.** The header timestamp equalled fetch time on 4 fetches 10 s apart. `uncertainty: 30` s. | **No key**, no registration. License agreement only. | Protobuf (GTFS-RT 1.0, FULL_DATASET) | Current, recommended. Caveats on BART's page: Pittsburg Center/Antioch (eBART) trip_ids don't match GTFS, and the OAK Airport connector has no real-time. |
| **511.org SF Bay Open Data** – `https://api.511.org/transit/...` ([transit docs](https://511.org/open-data/transit), [FAQ](https://511.org/open-data/faqs)) | Regional aggregator: GTFS / GTFS-RT TripUpdates, SIRI StopMonitoring, alerts for all Bay Area operators. BART is operator `BA`. | Re-publishes operators' feeds, so it can only be as fresh as BART's own and may lag slightly. | **API token required.** **Default limit 60 requests/hour per token** (increase by emailing 511). | GTFS-RT protobuf, SIRI JSON/XML | Current. Useful for multi-agency apps, a poor fit here. |

Not tested: 511.org (no token available in this environment). Its BART data is derived from BART's feeds,
so it can't be more accurate than the direct source.

---

## 3. Side-by-side comparison (Union City, Thu 2026-12-17 ~21:50 PT)

All three real-time sources were fetched within the same second.

**bart.gov Real Time Departures** (`/schedules/eta_schedule/UCTY`, the JSON endpoint the page polls every 15 s):
```
Union City  Updated 9:51pm
Platform 1  Berryessa  15 min (6 car), 33 min (5 car), 53 min (5 car)
Platform 2  Richmond   10 min (6 car), 30 min (6 car), 50 min (6 car)
Legend: Cancelled Trip / * Added Trip
```

**Legacy ETD** (`etd.aspx?orig=UCTY`, 09:51:17 PM):
```
Berryessa 15m (delay 125s), 33m, 53m      Richmond 10m, 30m, 50m
```

**GTFS static vs GTFS-RT vs what the bot would plan with (legacy `sched.aspx`)**:

| Train | Timetable (GTFS = legacy sched) | GTFS-RT predicted departure | RT `delay` field | ETD/bart.gov |
|---|---|---|---|---|
| Richmond | 22:00:00 | 22:00:53 | 0 | 10 min |
| Berryessa | 22:03:00 | 22:06:19 | 125 | 15 min |
| Richmond | 22:20:00 | 22:20:53 | 0 | 30 min |
| Berryessa | 22:23:00 | 22:24:15 | 0 | 33 min |

Observations:
1. **bart.gov = Legacy ETD, exactly**: same minutes, same car lengths. The page's legend ("Cancelled Trip",
   "Added Trip") maps to ETD's `cancelflag`/`dynamicflag` fields.
2. **GTFS-RT = the same predictions**: ETD minutes are GTFS-RT departure times minus "now", rounded to the
   nearest minute (e.g. 22:06:19 − 21:51:17 = 15:02 → 15). GTFS-RT just has second precision and absolute times.
3. **The bot's numbers come from the timetable.** For the delayed Berryessa train the bot would plan for 22:03,
   while bart.gov implies ~22:06. That's a 3-minute disagreement, and it grows with bigger delays.
4. Even "on-time" trains (`delay=0`) are predicted ~50–75 s after the timetable. So **do not compute
   `scheduled + delay`. Use the absolute predicted `time`.**
5. Legacy `sched.aspx` (`cmd=stnsched`, UCTY, 2026-12-18) and GTFS static matched on all 210 departures, so
   the timetable itself isn't outdated.

**Which source does bart.gov use?** The bart.gov page renders server-side from the same real-time ETD
predictions that back `etd.aspx`, and GTFS-RT is a different encoding of those predictions. Confidence is
**high** that bart.gov and ETD share a backend, because the numbers were identical. I can't see BART's servers,
so I can't say whether the page calls `etd.aspx` itself or reads an internal source upstream of it.

---

## 3b. The evening commute: Civic Center → Union City

The user mostly sees the problem on this trip, so I checked it separately.

### What the bot plans (legacy `sched.aspx`, Fri 2026-12-18)

| Leave CIVC | Arrive UCTY | Route |
|---|---|---|
| 5:13, 5:33, 5:53 … 7:13, **7:33 PM** | +47 min | Direct green-line train "SF / OAK Airport / Berryessa", every 20 min |
| 7:41, 8:01, 8:21 … PM | +62 min | Blue "Dublin/Pleasanton" train → **transfer at Bay Fair** (16 min wait) → orange "Berryessa" train |

I checked these against the GTFS timetable with a one-transfer search over every CIVC departure from 5:00 to 9:30 PM.
The legacy planner's choices are reasonable. The 7:33 PM direct is the last one, and after it every
itinerary arrives at the earliest possible time. One small difference: a 7:44 PM Richmond train with a
12th St transfer reaches UCTY at the same 8:43 PM as the bot's 7:41 PM plan, so the bot tells you to leave the
office ~3 min earlier than needed. Neither the route choice nor the timetable data is the problem.

### What real time looked like (GTFS-RT, Thu 2026-12-17 ~21:55, against the timetable)

| Station | Train | Timetable | Predicted | Off by |
|---|---|---|---|---|
| CIVC | Antioch | 21:55 | 22:04:06 | **+9.1 min** |
| CIVC | Dublin/Pleasanton | 22:05 | 22:07:31 | +2.5 min |
| CIVC | Antioch / Dublin (later trains) | — | — | +0.8 to +1.9 min |
| 12TH | Antioch | 21:52 | 22:05:13 | **+13.2 min** |
| UCTY | Berryessa (orange) | 22:03 | 22:06:06 | +3.1 min |
| UCTY | others | — | — | +0.9 to +1.2 min |

Even off-peak, eastbound trains leaving SF were running 1–13 minutes behind the timetable. I couldn't sample
the 5–7 PM peak from this session (it was ~10 PM), but evening peak is when transbay trains bunch and run late.

### Why the evening trip is hit hardest

1. **Eastbound evening trains from SF are the ones most often late**, and the bot ignores real time (A1).
   `to_home` (`planner.py:76-85`) still says "leave office at X for the 5:53 train" when the train is predicted
   for 6:00. Two things go wrong for the user:
   - They wait on the platform longer than told.
   - The **home ETA** (`t.arrive + park_walk + drive`) is the timetable arrival at UCTY, so it's off by the same delay.
2. **A train that's "already gone" by the timetable is dropped even if it's late.** `to_home` filters
   `t.depart >= at_platform` on timetable times. A train 9 min late is still catchable, but the bot skips to
   the next one 20 min later. On bart.gov it's still listed.
3. **After 7:33 PM every trip has a transfer, and both legs are timetable-only.** A late first leg can turn
   the 16 min Bay Fair wait into a missed connection and a 20 min later arrival. Nothing in the bot can see
   that. Its "📡 Live" line only covers the *boarding* station (CIVC), not the transfer.
4. **Alerts don't move with the train.** The evening alert fires `lead` minutes before the *timetable*
   leave time, so a late train means an alert that's too early (A1/A6).
5. **The +~1 min baseline offset (A2) applies here too.** Even trains BART calls on time were predicted ~1 min after
   the timetable at CIVC and UCTY. So bart.gov's "N min" is usually a minute later than the bot's time.

### What would fix it for this route

The GTFS-RT approach in §4, with particular attention to:
- predicted departure at CIVC for the leave-office time, and **predicted arrival at UCTY** for the home ETA;
- keeping a timetable-departed train if its prediction is still catchable;
- for transfer itineraries, checking the predicted CIVC→BAYF/12TH arrival against the connecting train's
  predicted departure, and re-planning if the connection breaks.

To confirm the peak-hour size of the gap, a small logger on bravo could snapshot
`tripupdate.aspx` once a minute from 5 to 8 PM on commute days. It would record predicted vs timetable times
for eastbound CIVC departures and UCTY arrivals.

---

## 4. Recommendation

**Use BART's GTFS-Realtime TripUpdates (direct from api.bart.gov) to correct the planned trips, with
GTFS static for trip identity.** Keep a schedule source for plans beyond the real-time horizon.

Why GTFS-RT over ETD, even though ETD's numbers are literally what bart.gov prints:
- It is keyed by `trip_id`, so the bot can update *the exact train it planned* (including the second leg of a
  transfer at the transfer station). ETD only offers "destination + minutes" at one station, which forces fuzzy
  matching (issue A5).
- It has absolute epoch timestamps with second precision, not rounded relative minutes.
- It gives cancellations and added trips explicitly.
- One fetch covers the whole system (~20 KB), so it can be cached for 15–30 s and shared by all users and
  alerts, instead of one call per user per minute.
- No key and no rate limit, and BART says it's the supported standard while the Legacy API is "legacy".
- It produces the same predictions bart.gov shows (§3), so the user's complaint is addressed.

Why not 511.org: it needs a token, has a 60 req/h default limit (too low for a 60 s alert loop shared by
several users), and its BART data is a re-publication of BART's own feed.

### Changes needed to adopt it

1. **Dependencies:** add `gtfs-realtime-bindings` (protobuf) to `pyproject.toml`.
2. **GTFS static loader** (new `catchthetrain/gtfs.py`): download `google_transit.zip` at startup and daily.
   Index `stop_times` by (parent station, service day) → (trip_id, departure, headsign), using
   `calendar`/`calendar_dates` for the active service_ids. Station codes map via `stops.parent_station`
   (e.g. `UCTY` → `A80-1`, `A80-2`). About 4 MB of stop_times, which fits a Pi.
3. **Real-time client** (`catchthetrain/bart.py` or new `realtime.py`): fetch `tripupdate.aspx` and cache it
   for ~20 s. Expose `predicted(trip_id, stop_ids) -> (arrive, depart) | CANCELED | None`. Use `time`, not `delay`.
4. **Planner** (`planner.py`): either
   - *minimal:* keep `sched.aspx` for itineraries, match each leg's scheduled origin departure to a GTFS
     `trip_id` (same station, same minute, compatible headsign), then replace `depart`/`arrive` with predictions
     when present and drop cancelled trips; or
   - *full:* plan from GTFS static directly (direct trips and one transfer cover every BART pair) and retire
     `sched.aspx`.

   `Trip` gains `trip_ids` and a `live: bool` flag so the UI can mark predicted times (e.g. "🚆 10:06 PM
   (live, +3)").
5. **Alerts** (`alerts.py`): key de-dup on `trip_id` instead of `HH:MM`, so a changing prediction doesn't re-alert.
   Recompute `leave` from the predicted departure each tick, which the 60 s loop already does.
6. **Live line** (`bot.py:_live`): derive it from the same feed for the planned trip and show absolute times.
   Optionally keep ETD as a fallback.
7. **Caveats:** eBART (Pittsburg Center/Antioch) trip_ids don't match GTFS, so fall back to the timetable or to
   ETD there. Handle feed outages by falling back to the timetable.
8. **Tests:** fixtures with a small GTFS zip and a serialized TripUpdates message, covering delayed, cancelled,
   and missing-RT cases.

## 5. Change made in this branch

- `catchthetrain/bart.py` `live_summary`: skip ETD estimates with `cancelflag == "1"`. bart.gov flags such
  trains with a "Cancelled Trip" marker. In a one-line "which train do I catch" summary, dropping them is
  clearer than printing an unmarked time. Covered by `tests/test_bart.py::test_live_summary_skips_cancelled_trains`.
- The data source was **not** switched. That's the follow-up in §4.

## 6. Follow-up: implemented

The §4 "minimal" approach is now in place (`gtfs.py`, `realtime.py`, `predict.py`; planner, alerts and bot
updated): predicted departure/arrival for trains in the next 90 min, late trains still offered, cancellations
and broken transfers dropped, eBART matched by platform and nearest time, alerts keyed on the timetable
departure, and the live line in clock times for the first leg only. A1, A2, A3, A4, A5, A6 and A7 are addressed,
and so is the §3b 7:41 vs 7:44 PM case (a one-transfer search over the static timetable replaces a transfer
itinerary when a later departure arrives no later).
