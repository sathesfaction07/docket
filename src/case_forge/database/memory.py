"""In-process backend: no cloud account needed to run, demo, or test Docket.

It implements the same contract as the DynamoDB and Firestore backends, including the
optimistic-concurrency rule (every write is conditional on the version the caller read), so
the API's conflict handling and the live event stream behave identically on it. Data lives
only as long as the process.
"""

import logging
import threading
from datetime import UTC, datetime

from ..models import Case, CaseFilters
from .base import (
    BatchResult,
    CasePage,
    DashboardStats,
    DatabaseBackend,
    VersionConflictError,
    make_page,
    make_stats,
)

logger = logging.getLogger("case_forge")



class MemoryBackend(DatabaseBackend):
    def __init__(self, **kwargs):
        self._lock = threading.Lock()
        self._cases: dict[str, Case] = {}

    # Cases are copied on the way in and out so no caller can mutate stored state in place.
    def create_case(self, case: Case) -> Case:
        with self._lock:
            if case.case_id in self._cases:
                raise ValueError(f"case {case.case_id} already exists")
            self._cases[case.case_id] = case.model_copy(deep=True)
        logger.info(f"Created case {case.case_id}")
        return case

    def get_case(self, case_id: str) -> Case | None:
        with self._lock:
            case = self._cases.get(case_id)
            return case.model_copy(deep=True) if case and not case.is_deleted else None

    def list_cases(self, filters: CaseFilters) -> CasePage:
        with self._lock:
            items = [c.model_copy(deep=True) for c in self._cases.values()]
        return make_page(items, filters)

    def _conditional_update(self, case_id: str, fields: dict, expected_version: int) -> Case | None:
        with self._lock:
            stored = self._cases.get(case_id)
            if stored is None or stored.is_deleted:
                return None
            if stored.version != expected_version:
                raise VersionConflictError(case_id, expected_version, stored.model_copy(deep=True))
            data = stored.model_dump()
            data.update(fields)
            data["version"] = expected_version + 1
            updated = Case(**data)
            self._cases[case_id] = updated
            return updated.model_copy(deep=True)

    def update_case(self, case_id: str, updates: dict, expected_version: int) -> Case | None:
        fields = {k: v for k, v in updates.items() if k not in ("case_id", "version")}
        fields["updated_at"] = datetime.now(UTC).isoformat()
        return self._conditional_update(case_id, fields, expected_version)

    def soft_delete(self, case_id: str, deleted_by: str, expected_version: int) -> bool:
        now = datetime.now(UTC).isoformat()
        fields = {
            "is_deleted": True, "deleted_by": deleted_by, "deleted_at": now, "updated_at": now,
        }
        if self._conditional_update(case_id, fields, expected_version) is None:
            return False
        logger.info(f"Soft-deleted case {case_id} by {deleted_by}")
        return True

    def batch_import(self, cases: list[Case]) -> BatchResult:
        errors, created = [], 0
        for case in cases:
            try:
                self.create_case(case)
                created += 1
            except ValueError as e:
                errors.append({"case_id": case.case_id, "error": str(e)})
        return BatchResult(created=created, errors=errors)

    def get_stats(self) -> DashboardStats:
        with self._lock:
            return make_stats(self._cases.values())
