import base64
import binascii
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import UTC, datetime

from ..models import Case, CaseFilters, Status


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
    )


def _position(case: Case) -> tuple[str, str]:
    return case.created_at, case.case_id


def parse_cursor(cursor: str) -> tuple[str, str]:
    """Raises ValueError for anything that is not a cursor this module made."""
    try:
        created_at, sep, case_id = base64.urlsafe_b64decode(cursor).decode().partition("|")
    except (binascii.Error, UnicodeDecodeError) as e:
        raise ValueError("not a cursor from an earlier page") from e
    if not sep:
        raise ValueError("not a cursor from an earlier page")
    return created_at, case_id


def make_page(cases: Iterable[Case], filters: CaseFilters) -> CasePage:
    """Newest first. The cursor names the last case shown, not a row number: with a number,
    a case created between two pages pushed one case onto both of them."""
    found = sorted((c for c in cases if matches(c, filters)), key=_position, reverse=True)
    rest = found
    if filters.cursor:
        after = parse_cursor(filters.cursor)
        rest = [c for c in found if _position(c) < after]
    items = rest[: filters.page_size]
    cursor = None
    if len(items) < len(rest):
        cursor = base64.urlsafe_b64encode("|".join(_position(items[-1])).encode()).decode()
    return CasePage(items=items, cursor=cursor, total=len(found))


def make_stats(cases: Iterable[Case]) -> DashboardStats:
    """The dashboard numbers. "Today" is the UTC day."""
    cases = [c for c in cases if not c.is_deleted]
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    # An escalated case still has to be closed by somebody, so it is open.
    open_cases = [c for c in cases if c.status not in (Status.RESOLVED, Status.CLOSED)]
    by_status: dict[str, int] = {}
    by_category: dict[str, int] = {}
    for c in cases:
        by_status[c.status.value] = by_status.get(c.status.value, 0) + 1
        by_category[c.category] = by_category.get(c.category, 0) + 1

    def resolved_at(c: Case) -> str:
        # Not updated_at: a note added today does not make last week's case resolved today.
        moves = [h["timestamp"] for h in c.status_history if h.get("to") == Status.RESOLVED]
        return moves[-1] if moves else c.updated_at

    return DashboardStats(
        total_open=len(open_cases),
        high_value_open=sum(c.gms.is_high_value for c in open_cases),
        resolved_today=sum(
            c.status is Status.RESOLVED and resolved_at(c).startswith(today) for c in cases
        ),
        created_today=sum(c.created_at.startswith(today) for c in cases),
        by_status=by_status,
        by_category=by_category,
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
