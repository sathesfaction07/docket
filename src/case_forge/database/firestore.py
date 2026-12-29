import logging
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

BATCH = 400  # Firestore takes at most 500 writes in one commit

logger = logging.getLogger("case_forge")


class FirestoreBackend(DatabaseBackend):
    def __init__(self, project_id: str = "", collection_name: str = "cases", **kwargs):
        from google.cloud import firestore
        self._firestore = firestore
        self.db = firestore.Client(project=project_id) if project_id else firestore.Client()
        self.collection = self.db.collection(collection_name)

    def create_case(self, case: Case) -> Case:
        # create() fails if the document exists, unlike set(), which would overwrite it.
        self.collection.document(case.case_id).create(case.model_dump())
        logger.info(f"Created case {case.case_id}")
        return case

    def get_case(self, case_id: str) -> Case | None:
        doc = self.collection.document(case_id).get()
        if not doc.exists:
            return None
        data = doc.to_dict()
        if data.get("is_deleted"):
            return None
        return Case(**data)

    def list_cases(self, filters: CaseFilters) -> CasePage:
        # Only equality / `in` filters go to Firestore: it serves any combination of those from
        # its automatic single-field indexes. Adding order_by(created_at) to a filtered query
        # needs a composite index per filter combination -- none ship, so on a fresh database
        # every list failed, even the unfiltered one (is_deleted == False + order_by). Sorting
        # and paging happen here instead, which reads every matching case per page: fine at
        # this tool's scale (thousands of cases); beyond that, deploy composite indexes and
        # push order_by/limit back into the query.
        query = self.collection.where("is_deleted", "==", filters.deleted)
        if filters.assignee:
            query = query.where("assignee", "==", filters.assignee)
        if filters.category:
            query = query.where("category", "==", filters.category)
        if filters.status:
            query = query.where("status", "in", [s.value for s in filters.status])
        return make_page((Case(**doc.to_dict()) for doc in query.stream()), filters)

    def _conditional_update(self, case_id: str, fields: dict, expected_version: int) -> dict:
        """Read-check-write inside a Firestore transaction. Firestore retries the transaction
        if the document changes between the read and the commit, so the version check and the
        write are atomic. Returns the new document, or {} if it is missing or deleted.
        """
        doc_ref = self.collection.document(case_id)

        @self._firestore.transactional
        def run(transaction):
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                return {}
            data = snapshot.to_dict()
            if data.get("is_deleted"):
                return {}
            if data.get("version", 1) != expected_version:
                raise VersionConflictError(case_id, expected_version, Case(**data))
            new_fields = {**fields, "version": expected_version + 1}
            transaction.update(doc_ref, new_fields)
            return {**data, **new_fields}

        return run(self.db.transaction())

    def update_case(self, case_id: str, updates: dict, expected_version: int) -> Case | None:
        fields = {k: v for k, v in updates.items() if k not in ("case_id", "version")}
        fields["updated_at"] = datetime.now(UTC).isoformat()
        data = self._conditional_update(case_id, fields, expected_version)
        return Case(**data) if data else None

    def soft_delete(self, case_id: str, deleted_by: str, expected_version: int) -> bool:
        now = datetime.now(UTC).isoformat()
        fields = {
            "is_deleted": True, "deleted_by": deleted_by, "deleted_at": now, "updated_at": now,
        }
        if not self._conditional_update(case_id, fields, expected_version):
            return False
        logger.info(f"Soft-deleted case {case_id} by {deleted_by}")
        return True

    def batch_import(self, cases: list[Case]) -> BatchResult:
        errors: list[dict] = []
        created = 0
        for start in range(0, len(cases), BATCH):
            chunk = cases[start : start + BATCH]
            batch = self.db.batch()
            for case in chunk:
                batch.set(self.collection.document(case.case_id), case.model_dump())
            try:
                batch.commit()
            except Exception as e:
                logger.exception("Batch import: one batch failed")
                errors += [{"case_id": c.case_id, "error": f"not saved: {e}"} for c in chunk]
            else:
                created += len(chunk)  # a commit is all or nothing
        logger.info(f"Batch import: {created} created, {len(errors)} errors")
        return BatchResult(created=created, errors=errors)

    def get_stats(self) -> DashboardStats:
        docs = self.collection.where("is_deleted", "==", False).stream()
        return make_stats(Case(**doc.to_dict()) for doc in docs)
