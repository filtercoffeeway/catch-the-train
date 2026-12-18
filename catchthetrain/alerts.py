"""Decides when a time-to-leave alert is due."""
from __future__ import annotations

from datetime import datetime, timedelta

from .planner import Option
from .profile import Profile
from .timeparse import at


def open_windows(p: Profile, now: datetime) -> list[tuple[str, datetime, datetime]]:
    """(direction, start, end) for each of the user's alert windows open right now: on a commute
    day, from `lead` before the window starts until it ends. Outside these, no BART calls are made."""
    if now.weekday() not in p.days:
        return []
    out = []
    for direction, (ws, we) in (("office", p.morning), ("home", p.evening)):
        start, end = at(now, ws.hour, ws.minute), at(now, we.hour, we.minute)
        if start - p.lead <= now <= end:
            out.append((direction, start, end))
    return out


def key(direction: str, o: Option) -> str:
    """Identifies the train, not its current prediction: keyed on the timetable departure so a train
    whose predicted time moves between ticks is alerted once, not twice (or never)."""
    return f"{direction}|{o.station}|{o.trip.planned_depart:%H:%M}"


def due(direction: str, opts: list[Option], now: datetime, start: datetime, end: datetime,
        lead: timedelta, already: set[str]) -> Option | None:
    """The next catchable option leaving within [start, end], if its leave time is within `lead`
    and it hasn't been alerted yet. Missing a train rolls over to the next one."""
    upcoming = sorted((o for o in opts if o.leave >= now and start <= o.leave <= end), key=lambda o: o.leave)
    if not upcoming:
        return None
    o = upcoming[0]
    if o.leave - now > lead or key(direction, o) in already:
        return None
    return o
