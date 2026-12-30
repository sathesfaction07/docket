import base64
import json
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import UTC, datetime

from .. import deadlines
from ..models import FINISHED, Case, CaseFilters, Due, Status


class VersionConflictError(Exception):
    """A conditional write lost: the stored case is no longer at the version the caller read.

    ``current`` is the case as it is now (None if it was deleted meanwhile), so the caller can
    retry against it or show the user what changed.
    """

    def __init__(self, case_id: str, expected: int, current: Case | None):
        self.case_id = case_id
        self.expected = expected
        self.current = current
        actual = current.version if current else "deleted"
        super().__init__(f"case {case_id}: expected version {expected}, found {actual}")


class BatchResult:
    def __init__(self, created: int = 0, errors: list[dict] | None = None):
        self.created = created
        self.errors = errors or []


class CasePage:
    def __init__(self, items: list[Case], cursor: str | None = None, total: int = 0):
        self.items = items
        self.cursor = cursor
        self.total = total


class DashboardStats:
    def __init__(self, **kwargs):
        self.total_open = kwargs.get("total_open", 0)
        self.resolved_today = kwargs.get("resolved_today", 0)
        self.created_today = kwargs.get("created_today", 0)
        self.high_value_open = kwargs.get("high_value_open", 0)
        self.by_status = kwargs.get("by_status", {})
        self.by_category = kwargs.get("by_category", {})
        self.late = kwargs.get("late", 0)
        self.due_soon = kwargs.get("due_soon", 0)
        self.no_deadline = kwargs.get("no_deadline", 0)  # open cases without an office
        self.kept = kwargs.get("kept", 0)
        self.missed = kwargs.get("missed", 0)
        # The longest real wait among the deadlines that were KEPT. "100% on time" hides it.
        self.longest_kept_wait_hours = kwargs.get("longest_kept_wait_hours", 0)


def matches(case: Case, filters: CaseFilters) -> bool:
    """Every list filter, in one place, so that all backends give the same answer. A backend
    may ask its database for less, but this has the last word."""

    def contains(needle: str | None, text: str) -> bool:
        return not needle or needle.lower() in text.lower()

    return (
        case.is_deleted == filters.deleted
        and (not filters.status or case.status in filters.status)
        and (not filters.assignee or case.assignee == filters.assignee)
        and (not filters.category or case.category == filters.category)
        and (not filters.marketplace or filters.marketplace in case.marketplace)
        and filters.is_high_value in (None, case.gms.is_high_value)
        and contains(filters.product_id, case.product_id)
        and contains(filters.description_contains, case.description)
        and (not filters.created_after or case.created_at >= filters.created_after)
        and (not filters.created_before or case.created_at <= filters.created_before)
        and (not filters.desk or (case.desk or "").lower() == filters.desk.lower())
        and (not filters.due or deadlines.state(case) in filters.due)
    )


def _position(case: Case, sort: str) -> list:
    if sort == "due":
        return list(deadlines.waiting_order(case))
    return [case.created_at, case.case_id]


def parse_cursor(cursor: str, sort: str = "newest") -> list:
    """Raises ValueError for anything that is not a cursor this module made."""
    try:
        found = json.loads(base64.urlsafe_b64decode(cursor))
    except ValueError as e:
        raise ValueError("not a cursor from an earlier page") from e
    kinds = {"due": [(int,), (int, float), (int, float), (str,)], "newest": [(str,), (str,)]}[sort]
    if (
        not isinstance(found, list)
        or len(found) != len(kinds)
        or not all(isinstance(v, k) for v, k in zip(found, kinds, strict=True))
    ):
        raise ValueError("not a cursor from an earlier page")
    return found


def make_page(cases: Iterable[Case], filters: CaseFilters) -> CasePage:
    """Newest first, or due first. The cursor names the last case shown, not a row number: with a
    number, a case created between two pages pushed one case onto both of them."""

    def position(case: Case) -> list:
        return _position(case, filters.sort)

    newest = filters.sort == "newest"
    found = sorted((c for c in cases if matches(c, filters)), key=position, reverse=newest)
    rest = found
    if filters.cursor:
        after = parse_cursor(filters.cursor, filters.sort)
        rest = [c for c in found if (position(c) < after if newest else position(c) > after)]
    items = rest[: filters.page_size]
    cursor = None
    if len(items) < len(rest):
        cursor = base64.urlsafe_b64encode(json.dumps(position(items[-1])).encode()).decode()
    return CasePage(items=items, cursor=cursor, total=len(found))


def make_stats(cases: Iterable[Case]) -> DashboardStats:
    """The dashboard numbers. "Today" is the UTC day."""
    cases = [c for c in cases if not c.is_deleted]
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    # An escalated case still has to be closed by somebody, so it is open.
    open_cases = [c for c in cases if c.status not in FINISHED]
    by_status: dict[str, int] = {}
    by_category: dict[str, int] = {}
    for c in cases:
        by_status[c.status.value] = by_status.get(c.status.value, 0) + 1
        by_category[c.category] = by_category.get(c.category, 0) + 1

    def resolved_at(c: Case) -> str:
        # Not updated_at: a note added today does not make last week's case resolved today.
        moves = [h["timestamp"] for h in c.status_history if h.get("to") == Status.RESOLVED]
        return moves[-1] if moves else c.updated_at

    now = datetime.now(UTC)
    by_deadline: dict[Due, list[Case]] = {state: [] for state in Due}
    for c in cases:
        by_deadline[deadlines.state(c, now)].append(c)

    return DashboardStats(
        total_open=len(open_cases),
        high_value_open=sum(c.gms.is_high_value for c in open_cases),
        resolved_today=sum(
            c.status is Status.RESOLVED and resolved_at(c).startswith(today) for c in cases
        ),
        created_today=sum(c.created_at.startswith(today) for c in cases),
        by_status=by_status,
        by_category=by_category,
        late=len(by_deadline[Due.LATE]),
        due_soon=len(by_deadline[Due.SOON]),
        no_deadline=sum(c.status not in FINISHED for c in by_deadline[Due.NONE]),
        kept=len(by_deadline[Due.KEPT]),
        missed=len(by_deadline[Due.MISSED]),
        longest_kept_wait_hours=max(
            (deadlines.view(c, now)["deadline"]["waited_hours"] for c in by_deadline[Due.KEPT]),
            default=0,
        ),
    )


class DatabaseBackend(ABC):
    @abstractmethod
    def create_case(self, case: Case) -> Case: ...

    @abstractmethod
    def get_case(self, case_id: str) -> Case | None: ...

    @abstractmethod
    def list_cases(self, filters: CaseFilters) -> CasePage: ...

    @abstractmethod
    def update_case(self, case_id: str, updates: dict, expected_version: int) -> Case | None:
        """Apply ``updates`` only if the stored case is at ``expected_version``.

        Returns the updated case (version incremented), None if the case does not exist or is
        deleted, and raises VersionConflictError if someone else wrote first.
        """

    @abstractmethod
    def soft_delete(self, case_id: str, deleted_by: str, expected_version: int) -> bool:
        """Soft-delete only if the stored case is at ``expected_version``.

        Returns False if the case does not exist or is already deleted; raises
        VersionConflictError if it changed since the caller read it.
        """

    @abstractmethod
    def batch_import(self, cases: list[Case]) -> BatchResult: ...

    @abstractmethod
    def get_stats(self) -> DashboardStats: ...
