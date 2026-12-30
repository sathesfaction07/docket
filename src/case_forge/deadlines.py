"""The deadline of a case: when it is due, how much working time is left, whether it was kept."""

from contextlib import suppress
from datetime import UTC, datetime, timedelta

from .config import settings
from .desks import Desk, NoCalendarError, find_desk, spent
from .models import FINISHED, Case, Due, Status

CLOCKS_DIFFER = timedelta(minutes=5)


def moment(text: str) -> datetime:
    when = datetime.fromisoformat(text)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def received(value: datetime | None, desk: Desk | None, now: datetime) -> datetime:
    """When the case came in. A time without a zone is the office's own time."""
    if value is None:
        return now
    if value.tzinfo is None:
        if desk is None:
            raise NoCalendarError("received_at needs a time zone, or an office whose time it is")
        value = value.replace(tzinfo=desk.tz)
    if value > now + CLOCKS_DIFFER:
        raise NoCalendarError("received_at is in the future: a case can't have come in yet")
    return value.astimezone(UTC)


def clock_start(case: Case) -> datetime:
    """When the clock last started: when the case came in, or when it was opened again."""
    again = [h["timestamp"] for h in case.status_history if h.get("to") == Status.REOPENED]
    return moment(again[-1] if again else case.received_at or case.created_at)


def finished_at(case: Case) -> datetime | None:
    if case.status not in FINISHED:
        return None
    moves = [h["timestamp"] for h in case.status_history if h.get("to") in FINISHED]
    return moment(moves[-1] if moves else case.updated_at)


def promise(desk_name: str, hours: float | None, start: datetime) -> dict:
    """What to store on a case."""
    desk = find_desk(desk_name)
    hours = hours or settings.due_hours
    return {
        "desk": desk.name, "due_hours": hours, "due_at": desk.due(start, hours).isoformat(),
    }


def state(case: Case, now: datetime | None = None) -> Due:
    if not case.due_at:
        return Due.NONE
    due = moment(case.due_at)
    if done := finished_at(case):
        return Due.KEPT if done <= due else Due.MISSED
    now = now or datetime.now(UTC)
    if now > due:
        return Due.LATE
    left = hours_left(case, now)
    return Due.SOON if left is not None and left <= settings.due_soon_hours else Due.ON_TIME


def hours_left(case: Case, now: datetime) -> float | None:
    """Working hours until an open case is due, by the calendar of the office that has it now."""
    try:
        return find_desk(case.desk or "").working_hours(now, moment(case.due_at))
    except NoCalendarError:
        return None  # the office was taken off the list. The deadline itself still stands.


def view(case: Case, now: datetime | None = None) -> dict:
    """A case as the page gets it: what is stored, and how it stands right now."""
    now = now or datetime.now(UTC)
    shown = state(case, now)
    data = case.model_dump()
    start = clock_start(case)
    data["deadline"] = {
        "state": shown.value,
        "hours_left": None,
        "local": None,
        # What the sender lives through. A deadline in working hours cannot show it.
        "waited_hours": round(spent(start, finished_at(case) or now).total_seconds() / 3600, 1),
    }
    if case.due_at:
        if shown in (Due.LATE, Due.SOON, Due.ON_TIME):
            left = hours_left(case, now)
            data["deadline"]["hours_left"] = None if left is None else round(left, 2)
        with suppress(NoCalendarError):
            data["deadline"]["local"] = find_desk(case.desk or "").in_words(moment(case.due_at))
    return data


def explain(desk: Desk, hours: float, start: datetime) -> dict:
    """Why it is due then, in words."""
    due = desk.due(start, hours)
    return {
        "desk": desk.name,
        "open": desk.hours,
        "due_at": due.isoformat(),
        "local": desk.in_words(due),
        "working_hours": hours,
        "wait_hours": round(spent(start, due).total_seconds() / 3600, 2),
        "closed": desk.days_off(start, due),
    }


def waiting_order(case: Case) -> tuple[int, float, float, str]:
    """What to work on first: what is due first. Everything that comes in while the office is
    closed is due at the same moment, so of those the one that has waited longest goes first."""
    start = clock_start(case).timestamp()
    if done := finished_at(case):
        return 2, -done.timestamp(), start, case.case_id
    if not case.due_at:
        return 1, start, start, case.case_id
    return 0, moment(case.due_at).timestamp(), start, case.case_id
