"""Invented cases for `docket demo`. Their times are worked out from now, so that there is always
one that is late, one that is due soon and one that was answered in time after a long wait."""

from datetime import datetime, timedelta

from .database.base import DatabaseBackend
from .deadlines import promise
from .desks import Desk, find_desk
from .models import GMS, Case, Status

HOUR = timedelta(hours=1)


def worked_ago(desk: Desk, hours: float, now: datetime) -> datetime:
    """The moment since which the office has been open for ``hours``."""
    start = now
    while desk.working_hours(start, now) < hours:
        start -= HOUR / 4
    return start


def longest_wait(desk: Desk, hours: float, now: datetime) -> datetime:
    """The arrival in the last weeks whose deadline was the furthest away by the clock."""
    starts = [now - HOUR * n for n in range(24, 24 * 21)]
    return max(
        (s for s in starts if desk.due(s, hours) < now), key=lambda s: desk.due(s, hours) - s
    )


def load(db: DatabaseBackend, now: datetime) -> None:
    london, tokyo, new_york = (find_desk(n) for n in ("London", "Tokyo", "New York"))

    def add(desk: Desk | None, start: datetime, who: str, product: str, category: str,
            markets: list[str], text: str, moves: tuple[Status, ...] = (),
            finished: datetime | None = None, **sales: float) -> None:
        path = [Status.NEW, *moves]
        ends = finished or now
        times = [start + (ends - start) * i / max(len(moves), 1) for i in range(len(path))]
        db.create_case(Case(
            product_id=product, category=category, marketplace=markets, description=text,
            source="example", assignee=who, created_by=who, status=path[-1], gms=GMS(**sales),
            created_at=start.isoformat(), received_at=start.isoformat(),
            updated_at=times[-1].isoformat(),
            status_history=[
                {"from": path[i - 1] if i else None, "to": to, "timestamp": at.isoformat(),
                 "changed_by": who}
                for i, (to, at) in enumerate(zip(path, times, strict=True))
            ],
            **(promise(desk.name, 8, start) if desk else {}),
        ))

    review = (Status.IN_PROGRESS, Status.UNDER_REVIEW)
    add(london, worked_ago(london, 11, now), "alice", "SKU-90001", "Toys & Games", ["US", "GB"],
        "Building blocks without a warning about small parts", (Status.IN_PROGRESS,),
        shipped_units=150, unit_price=12.99)
    add(london, worked_ago(london, 5.5, now), "bob", "SKU-90002", "Electronics", ["GB"],
        "Charger without a safety mark", shipped_units=500, unit_price=29.99)
    add(tokyo, worked_ago(tokyo, 1, now), "bob", "SKU-90003", "Beauty & Personal Care", ["JP"],
        "The page promises an effect that nobody has shown", shipped_units=20, unit_price=45)
    add(new_york, worked_ago(new_york, 2, now), "alice", "SKU-90004", "Baby Products", ["US"],
        "Crib without a product certificate", (Status.IN_PROGRESS,),
        shipped_units=40, unit_price=189)
    add(None, now - HOUR * 30, "bob", "SKU-90005", "Home & Kitchen", ["DE"],
        "Nobody has said which office answers for this one")
    start = longest_wait(london, 8, now)
    add(london, start, "alice", "SKU-90006", "Toys & Games", ["GB"],
        "Toy recalled by its maker", (*review, Status.RESOLVED),
        london.due(start, 8) - HOUR, shipped_units=10, unit_price=20)
