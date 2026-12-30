"""When each office is open, and what that does to a promise made in working hours.

A promise of eight working hours can end the same afternoon or after a long Easter weekend. Which
one depends on the office: its time zone, its working days and its holidays. Nothing here guesses:
an office that is not in the list, or a year the holiday data does not cover, is an error and never
an ordinary Monday-to-Friday week.
"""

import json
from datetime import UTC, date, datetime, time, timedelta
from functools import cache, lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import holidays
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .config import settings

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
LONGEST_WALK = 3700  # days. Further than ten years is a wrong date, not a long case.


class NoCalendarError(ValueError):
    """There is no honest answer, and the message says why."""


def spent(start: datetime, end: datetime) -> timedelta:
    """The time that really passed. Python subtracts two times in the same zone by what the clock
    on the wall shows, which is an hour out when the clocks changed in between."""
    return end.astimezone(UTC) - start.astimezone(UTC)


@lru_cache(maxsize=512)
def public_holidays(country: str, region: str | None, year: int) -> dict[date, str]:
    found = holidays.country_holidays(country, subdiv=region or None, language="en_US")
    if not found.start_year <= year <= found.end_year:
        # The library answers "not a holiday" for every day of a year it knows nothing about.
        raise NoCalendarError(f"The holiday data for {country} does not cover {year}")
    found = holidays.country_holidays(
        country, subdiv=region or None, years=year, language="en_US"
    )
    return dict(found.items())


class Desk(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    country: str
    region: str | None = None
    zone: str
    opens: time = time(9)
    closes: time = time(17)
    days: tuple[int, ...] = (0, 1, 2, 3, 4)
    closed_on: dict[date, str] = Field(default_factory=dict, repr=False)

    def __hash__(self) -> int:
        return hash(self.name)

    @field_validator("days", mode="before")
    @classmethod
    def _day_names(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        unknown = [d for d in value.split() if d.title()[:3] not in DAY_NAMES]
        if unknown or not value.split():
            raise ValueError("days must look like 'Mon Tue Wed Thu Fri'")
        return tuple(sorted({DAY_NAMES.index(d.title()[:3]) for d in value.split()}))

    @model_validator(mode="after")
    def _makes_sense(self) -> "Desk":
        if self.closes <= self.opens:
            raise ValueError("it closes before it opens. Night shifts over midnight can't be used")
        try:
            ZoneInfo(self.zone)
        except (KeyError, ValueError, OSError):
            raise ValueError(f"no time zone is called {self.zone!r}") from None
        try:
            known = holidays.country_holidays(self.country, subdiv=self.region or None)
        except (NotImplementedError, KeyError) as e:
            raise ValueError(f"no holiday data: {e}") from None
        # Great Britain has 7 holidays in 2026, England 9 and Scotland 11. Without a region the
        # missing ones would silently be working days. An empty region says: national ones only.
        if known.subdivisions and self.region is None:
            raise ValueError(
                f"{self.country} has regions with their own holidays. Name one of "
                f"{', '.join(known.subdivisions)}, or set region to '' for national holidays only"
            )
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.zone)

    @property
    def hours(self) -> str:
        days = " ".join(DAY_NAMES[d] for d in self.days)
        for name, short in (("Mon Tue Wed Thu Fri", "Mon-Fri"), ("Mon Tue Wed Thu Sun", "Sun-Thu")):
            days = short if days == name else days
        return f"{days} {self.opens:%H:%M}-{self.closes:%H:%M}, {self.zone}"

    def why_closed(self, day: date) -> str | None:
        """None on a working day."""
        if day.weekday() not in self.days:
            return "weekend"
        return self.closed_on.get(day) or public_holidays(
            self.country, self.region, day.year
        ).get(day)

    def _open_days(self, start: datetime, last: date | None = None):
        """Every open stretch from the day of ``start``, as (opens, closes)."""
        day = start.astimezone(self.tz).date()
        for _ in range(LONGEST_WALK):
            if last and day > last:
                return
            if self.why_closed(day) is None:
                yield (
                    datetime.combine(day, self.opens, self.tz),
                    datetime.combine(day, self.closes, self.tz),
                )
            day += timedelta(days=1)
        raise NoCalendarError(f"More than {LONGEST_WALK // 365} years: check the date")

    def working_hours(self, start: datetime, end: datetime) -> float:
        """Hours the office was open between two moments."""
        total = timedelta()
        if end > start:
            for opens, closes in self._open_days(start, end.astimezone(self.tz).date()):
                first, last = max(opens, start), min(closes, end)
                if last > first:
                    total += spent(first, last)
        return total.total_seconds() / 3600

    def due(self, start: datetime, hours: float) -> datetime:
        """The moment the office has been open for ``hours`` since ``start``."""
        left = timedelta(hours=hours)
        for opens, closes in self._open_days(start):
            if closes <= start:
                continue
            first = max(opens, start)
            if left <= spent(first, closes):
                return first.astimezone(UTC) + left
            left -= spent(first, closes)
        raise AssertionError("unreachable: _open_days raises first")

    def days_off(self, start: datetime, end: datetime) -> list[str]:
        """The closed days between two moments, in words."""
        day, last = start.astimezone(self.tz).date(), end.astimezone(self.tz).date()
        found = []
        while day <= last and len(found) < 40:
            if why := self.why_closed(day):
                found.append(f"{day:%a} {day.day} {day:%b}: {why}")
            day += timedelta(days=1)
        return found

    def is_open(self, now: datetime) -> bool:
        local = now.astimezone(self.tz)
        return self.why_closed(local.date()) is None and self.opens <= local.time() < self.closes

    def in_words(self, moment: datetime) -> str:
        local = moment.astimezone(self.tz)
        return f"{local:%a} {local.day} {local:%b %Y, %H:%M}"


def read_desks(path: Path) -> dict[str, Desk]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
        rows = {name: dict(row) for name, row in rows.items()}
    except OSError as e:
        raise SystemExit(f"Cannot read the offices in {path}: {e.strerror}") from None
    except (ValueError, TypeError, AttributeError) as e:
        raise SystemExit(f"{path} is not a list of offices: {e}") from None
    found = {}
    for name, row in rows.items():
        try:
            found[name] = Desk(**{**row, "name": name})
        except ValidationError as e:
            what = "; ".join(
                " ".join([*map(str, d["loc"]), d["msg"].removeprefix("Value error, ")])
                for d in e.errors()
            )
            raise SystemExit(f"{path}, {name}: {what}") from None
    return found


@cache
def desks() -> dict[str, Desk]:
    return read_desks(Path(settings.desks or Path(__file__).with_name("desks.json")))


def find_desk(name: str) -> Desk:
    for desk in desks().values():
        if desk.name.lower() == name.strip().lower():
            return desk
    raise NoCalendarError(f"No office is called {name!r}. Known: {', '.join(desks())}")
