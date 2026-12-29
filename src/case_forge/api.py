import csv
import io
import logging
import random
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from datetime import time as clock
from typing import Annotated, Literal

from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from .auth import can_delete, can_modify, is_admin, known_users, resolve_user
from .config import settings
from .database import VersionConflictError, get_database
from .database.base import parse_cursor
from .events import ChangeFeed, event_stream
from .models import (
    GMS,
    VALID_TRANSITIONS,
    Case,
    CaseCreate,
    CaseFilters,
    CaseUpdate,
    EditRecord,
    NoteAdd,
    Status,
    StatusTransition,
    categories,
)

logging.basicConfig(
    level=settings.log_level,
    format='{"time":"%(asctime)s","level":"%(levelname)s","module":"%(module)s","msg":"%(message)s"}',
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("case_forge")

app = FastAPI(title="Docket API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "If-Match", "Last-Event-ID"],
    expose_headers=["ETag"],
)


@app.exception_handler(RequestValidationError)
def invalid_request(_: Request, e: RequestValidationError) -> JSONResponse:
    """What is wrong and where, without repeating the value: an infinite price cannot be written
    as JSON, so repeating it turned the caller's mistake into a 500."""
    detail = [
        {"type": d["type"], "loc": d["loc"], "msg": d["msg"].removeprefix("Value error, ")}
        for d in e.errors()
    ]
    return JSONResponse({"detail": detail}, 422)


def require_user(authorization: Annotated[str | None, Header()] = None) -> str:
    user = resolve_user(authorization)
    if user is None:
        raise HTTPException(
            401, "Missing or invalid bearer token", headers={"WWW-Authenticate": "Bearer"}
        )
    return user


User = Annotated[str, Depends(require_user)]

db = get_database(
    settings.database_backend,
    table_name=settings.dynamodb_table,
    region=settings.aws_region,
    project_id=settings.gcp_project,
    collection_name=settings.firestore_collection,
)
feed = ChangeFeed()

START_TIME = time.time()

# A write that loses a version race is retried against the fresh case this many times when
# the client did not pin a version. Every retry re-runs permission and transition checks.
MAX_WRITE_ATTEMPTS = 3
# Notes are pure appends that cannot be invalidated by a concurrent change, so they retry
# harder: giving up on one would only push the retry onto the user.
NOTE_WRITE_ATTEMPTS = 10


def backoff(attempt: int) -> None:
    """Randomised, growing pause before retry ``attempt`` (1-based), so writers that just
    collided do not collide again in lockstep. Endpoints are sync, so this blocks only the
    worker thread handling this request."""
    time.sleep(random.uniform(0, 0.004 * attempt))


# -- concurrency helpers -------------------------------------------------------------


def etag(case: Case) -> str:
    return f'"v{case.version}"'


def parse_if_match(value: str | None) -> int | None:
    """Accept ``"v3"``, ``W/"v3"``, ``v3`` or ``3``. None means the client pinned nothing."""
    if value is None or value.strip() in ("", "*"):
        return None
    raw = value.strip().removeprefix("W/").strip('"').removeprefix("v")
    if not raw.isdigit():
        raise HTTPException(400, f"If-Match must name a case version, got {value!r}")
    return int(raw)


def conflict(current: Case | None, expected: int) -> HTTPException:
    if current is None:
        return HTTPException(404, "Case not found")
    return HTTPException(
        409,
        {
            "message": (
                f"Case changed since you loaded it (you had version {expected}, "
                f"it is now version {current.version})."
            ),
            "current": current.model_dump(mode="json"),
        },
    )


def apply_write(
    case_id: str,
    if_match: int | None,
    build: Callable[[Case], dict | None],
    attempts: int = MAX_WRITE_ATTEMPTS,
) -> tuple[Case, Case]:
    """Read, decide, and conditionally write one case. Returns (before, after).

    ``build`` sees the freshly read case and returns the updates to apply, or None for a
    no-op. It raises HTTPException to refuse (403, 400). If another writer gets in between
    the read and the write, the storage layer raises VersionConflictError:

    * if the client pinned a version with If-Match, that is a 409 -- the user decided based
      on a state that no longer exists, so they must see the new state first;
    * otherwise the whole decision is re-made against the new state and retried, so an
      append (a note, a history entry) is never lost to a concurrent append.
    """
    for attempt in range(attempts):
        if attempt:
            backoff(attempt)
        case = db.get_case(case_id)
        if case is None:
            raise HTTPException(404, "Case not found")
        if if_match is not None and case.version != if_match:
            raise conflict(case, if_match)
        updates = build(case)
        if not updates:
            return case, case
        try:
            updated = db.update_case(case_id, updates, expected_version=case.version)
        except VersionConflictError as e:
            if if_match is not None:
                raise conflict(e.current, if_match) from None
            continue
        if updated is None:
            raise HTTPException(404, "Case not found")
        return case, updated
    raise HTTPException(409, "Case is being changed by others too fast; try again")


def publish_case(type_: str, user: str, case: Case, **change) -> None:
    feed.publish(
        type_,
        user,
        case_id=case.case_id,
        version=case.version,
        case=case.model_dump(mode="json"),
        change=change,
    )


# -- routes ----------------------------------------------------------------------------


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "uptime_seconds": round(time.time() - START_TIME, 1),
        "backend": settings.database_backend,
        "live_clients": len(feed.online_users()),
    }


@app.get("/api/me")
def me(user: User):
    return {"user": user, "role": "admin" if is_admin(user) else "user"}


@app.get("/api/events")
async def events(
    request: Request,
    user: User,
    last_event_id: Annotated[str | None, Header()] = None,
):
    """Server-Sent Events stream of every change, for live views.

    Send ``Last-Event-ID`` on reconnect to be replayed what you missed. A ``resync`` event
    means the gap could not be filled and the client should reload.
    """
    return StreamingResponse(
        event_stream(feed, user, last_event_id, request.is_disconnected),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/presence")
def presence(user: User):
    return {"online": feed.online_users()}


def new_case(req: CaseCreate, user: str) -> Case:
    return Case(
        **req.model_dump(exclude={"gms"}),
        gms=GMS(**req.gms.model_dump()),
        assignee=user,
        created_by=user,
        status_history=[
            {
                "from": None,
                "to": "NEW",
                "timestamp": datetime.now(UTC).isoformat(),
                "changed_by": user,
            }
        ],
    )


@app.post("/api/cases", status_code=201)
def create_case(req: CaseCreate, user: User, response: Response):
    case = new_case(req, user)
    db.create_case(case)
    publish_case("case.created", user, case)
    response.headers["ETag"] = etag(case)
    return case.model_dump()


def moment(value: str | None, name: str, day_ends: bool = False) -> str | None:
    """A date or a time as stored (UTC, ISO). A bare date means the whole day."""
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        raise HTTPException(400, f"{name} must look like 2026-01-31, got {value!r}") from None
    if len(value.strip()) <= 10 and day_ends:
        when = datetime.combine(when, clock.max)
    return (when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)).isoformat()


def case_filters(
    product_id: str | None = None,
    assignee: str | None = None,
    category: str | None = None,
    marketplace: str | None = None,
    status: str | None = None,
    is_high_value: bool | None = None,
    description_contains: str | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
) -> CaseFilters:
    """The filters of the list and of the export, so that a file holds what the screen showed."""
    try:
        statuses = [Status(s.strip().upper()) for s in (status or "").split(",") if s.strip()]
    except ValueError as e:
        raise HTTPException(400, f"{e}. Known: {', '.join(Status)}") from None
    return CaseFilters(
        product_id=product_id,
        assignee=assignee,
        category=category,
        marketplace=marketplace.strip().upper() if marketplace else None,
        status=statuses or None,
        is_high_value=is_high_value,
        description_contains=description_contains,
        created_after=moment(created_after, "created_after"),
        created_before=moment(created_before, "created_before", day_ends=True),
    )


Filters = Annotated[CaseFilters, Depends(case_filters)]
PageSize = Annotated[int, Query(ge=1, le=200)]


def one_page(filters: CaseFilters, page_size: int, cursor: str | None) -> dict:
    if cursor:
        try:
            parse_cursor(cursor)
        except ValueError as e:
            raise HTTPException(400, f"cursor is {e}") from None
    # Read BEFORE the cases. Read after them, it also covered a change made in between that
    # the list does not show, and the browser then ignored that change's event as old news.
    as_of = feed.last_seq
    page = db.list_cases(filters.model_copy(update={"page_size": page_size, "cursor": cursor}))
    return {
        "cases": [c.model_dump() for c in page.items],
        "cursor": page.cursor,
        "count": len(page.items),
        "total": page.total,
        # A live client applies only events after this position, so nothing between the fetch
        # and the subscription is lost.
        "as_of_event": as_of,
    }


@app.get("/api/cases")
def list_cases(user: User, filters: Filters, page_size: PageSize = 50, cursor: str | None = None):
    return one_page(filters, page_size, cursor)


@app.get("/api/deleted")
def list_deleted(
    user: User, filters: Filters, page_size: PageSize = 50, cursor: str | None = None
):
    """Deleted cases with who deleted them and when. Admins only."""
    if not is_admin(user):
        raise HTTPException(403, "Only an admin can see deleted cases")
    return one_page(filters.model_copy(update={"deleted": True}), page_size, cursor)


@app.get("/api/users")
def users(user: User):
    return {"users": known_users()}


@app.get("/api/cases/{case_id}")
def get_case(case_id: str, user: User, response: Response):
    case = db.get_case(case_id)
    if not case:
        raise HTTPException(404, "Case not found")
    response.headers["ETag"] = etag(case)
    return case.model_dump()


@app.patch("/api/cases/{case_id}")
def update_case(
    case_id: str,
    req: CaseUpdate,
    user: User,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
):
    # Only what was sent: filling in defaults would turn "the price is 20" into "the price is 20
    # and nothing was shipped", and quietly take away the high-value flag.
    requested = req.model_dump(exclude_none=True, exclude_unset=True)
    if "assignee" in requested and requested["assignee"] not in known_users():
        raise HTTPException(400, f"Nobody called {requested['assignee']!r} can sign in")

    def build(case: Case) -> dict | None:
        if not can_modify(user, case.assignee):
            raise HTTPException(403, "You can only modify your own cases")
        updates: dict = {}
        edits = list(case.edit_history)
        for field, new_value in requested.items():
            if field == "gms":
                old_value = case.gms.model_dump()
                new_value = GMS(**{**old_value, **new_value}).model_dump()
            else:
                old_value = getattr(case, field, None)
            if old_value == new_value:
                continue  # not a change, so not an edit and not an event
            updates[field] = new_value
            edits.append(
                EditRecord(
                    field=field,
                    old_value=str(old_value),
                    new_value=str(new_value),
                    changed_by=user,
                ).model_dump()
            )
        if not updates:
            return None
        updates["edit_history"] = edits
        return updates

    before, after = apply_write(case_id, parse_if_match(if_match), build)
    if after.version != before.version:  # a no-op PATCH writes nothing and announces nothing
        changed = [e["field"] for e in after.edit_history[len(before.edit_history) :]]
        publish_case("case.updated", user, after, fields=changed)
    response.headers["ETag"] = etag(after)
    return after.model_dump()


@app.post("/api/cases/{case_id}/status")
def transition_status(
    case_id: str,
    req: StatusTransition,
    user: User,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
):
    def build(case: Case) -> dict:
        if not can_modify(user, case.assignee):
            raise HTTPException(403, "You can only modify your own cases")
        if req.new_status not in VALID_TRANSITIONS.get(case.status, set()):
            allowed = [s.value for s in VALID_TRANSITIONS.get(case.status, set())]
            raise HTTPException(
                400,
                f"Invalid transition: {case.status.value} → {req.new_status.value}. "
                f"Allowed: {allowed}",
            )
        now = datetime.now(UTC).isoformat()
        history = list(case.status_history)
        history.append(
            {
                "from": case.status.value,
                "to": req.new_status.value,
                "timestamp": now,
                "changed_by": user,
            }
        )
        updates = {"status": req.new_status.value, "status_history": history}
        if req.resolution:
            updates["resolution"] = req.resolution
        if req.resolution_notes:
            updates["resolution_notes"] = req.resolution_notes
        return updates

    before, after = apply_write(case_id, parse_if_match(if_match), build)
    publish_case(
        "case.updated", user, after, status=[before.status.value, after.status.value]
    )
    response.headers["ETag"] = etag(after)
    return after.model_dump()


@app.post("/api/cases/{case_id}/notes")
def add_note(case_id: str, req: NoteAdd, user: User, response: Response):
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "A note cannot be empty")

    # Notes are append-only and independent of case state, so they never take If-Match:
    # a concurrent write is simply retried, and both notes survive.
    def build(case: Case) -> dict:
        notes = list(case.notes)
        notes.append({"text": text, "author": user, "timestamp": datetime.now(UTC).isoformat()})
        return {"notes": notes}

    _, after = apply_write(case_id, None, build, attempts=NOTE_WRITE_ATTEMPTS)
    publish_case("case.updated", user, after, note=True)
    response.headers["ETag"] = etag(after)
    return {"status": "added", "note_count": len(after.notes), "case": after.model_dump()}


@app.delete("/api/cases/{case_id}")
def delete_case(case_id: str, user: User, if_match: Annotated[str | None, Header()] = None):
    pinned = parse_if_match(if_match)
    for attempt in range(MAX_WRITE_ATTEMPTS):
        if attempt:
            backoff(attempt)
        case = db.get_case(case_id)
        if not case:
            raise HTTPException(404, "Case not found")
        if pinned is not None and case.version != pinned:
            raise conflict(case, pinned)
        if not can_delete(user, case.assignee):
            raise HTTPException(403, "You can only delete your own cases")
        try:
            deleted = db.soft_delete(case_id, user, expected_version=case.version)
        except VersionConflictError as e:
            if pinned is not None:
                raise conflict(e.current, pinned) from None
            continue
        if not deleted:
            raise HTTPException(404, "Case not found")
        feed.publish("case.deleted", user, case_id=case_id, product_id=case.product_id)
        return {"status": "deleted"}
    raise HTTPException(409, "Case is being changed by others too fast; try again")


GMS_COLUMNS = tuple(f for f in GMS.model_fields)
CASE_COLUMNS = ("product_id", "category", "marketplace", "description")


def why(e: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, d['loc']))}: {d['msg'].removeprefix('Value error, ')}"
        for d in e.errors()
    )


@app.post("/api/import")
def import_csv(user: User, file: UploadFile = File(...)):
    # Not async: reading and saving would block the event loop, and every live stream with it.
    try:
        content = file.file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(400, "Not a UTF-8 text file. Save it as 'CSV UTF-8'.") from None
    reader = csv.DictReader(io.StringIO(content, newline=""))
    missing = [c for c in CASE_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise HTTPException(400, f"The first line has no column called {', '.join(missing)}")
    cases: dict[str, Case] = {}
    rows: dict[str, int] = {}
    errors = []
    try:
        for row in reader:
            if None in row or None in row.values():
                errors.append({"row": reader.line_num, "error": "does not fit the first line"})
                continue
            try:
                req = CaseCreate(
                    product_id=row["product_id"],
                    category=row["category"],
                    marketplace=row["marketplace"].split(","),
                    description=row["description"],
                    source=(row.get("source") or "").strip() or "import",
                    gms={c: row[c].strip() for c in GMS_COLUMNS if (row.get(c) or "").strip()},
                )
            except ValidationError as e:
                errors.append({"row": reader.line_num, "error": why(e)})
                continue
            case = new_case(req, user)
            cases[case.case_id], rows[case.case_id] = case, reader.line_num
    except csv.Error as e:
        raise HTTPException(400, f"Cannot be read as CSV near line {reader.line_num}: {e}") from e
    result = db.batch_import(list(cases.values()))
    if result.created:
        # One event for the batch: clients reload rather than receive N case payloads.
        feed.publish("cases.imported", user, count=result.created)
    errors += [{"row": rows[e["case_id"]], "error": e["error"]} for e in result.errors]
    return {"imported": result.created, "errors": sorted(errors, key=lambda e: e["row"])}


def plain_cell(text: str) -> str:
    """A spreadsheet runs a cell that starts like a formula; a quote in front keeps it text."""
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


@app.get("/api/export")
def export_cases(user: User, filters: Filters, format: Literal["csv", "json"] = "csv"):
    page = db.list_cases(filters.model_copy(update={"page_size": sys.maxsize}))
    if format == "json":
        return [c.model_dump() for c in page.items]

    output = io.StringIO()
    fieldnames = [
        "case_id", "product_id", "category", "marketplace", "status", "assignee",
        "description", "t4w_gms", "is_high_value", "created_at",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for c in page.items:
        writer.writerow({
            "case_id": c.case_id,
            "product_id": plain_cell(c.product_id),
            "category": c.category,
            "marketplace": plain_cell(",".join(c.marketplace)),
            "status": c.status.value,
            "assignee": plain_cell(c.assignee),
            "description": plain_cell(c.description),
            "t4w_gms": c.gms.t4w_gms,
            "is_high_value": c.gms.is_high_value,
            "created_at": c.created_at,
        })

    return StreamingResponse(
        io.BytesIO(output.getvalue().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=cases_export.csv"},
    )


@app.get("/api/stats")
def dashboard_stats(user: User):
    stats = db.get_stats()
    return {
        "total_open": stats.total_open,
        "resolved_today": stats.resolved_today,
        "created_today": stats.created_today,
        "high_value_open": stats.high_value_open,
        "by_status": stats.by_status,
        "by_category": stats.by_category,
    }


@app.get("/api/categories")
def list_categories(user: User):
    return categories()
