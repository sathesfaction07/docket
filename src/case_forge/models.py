import json
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
)


class Status(StrEnum):
    NEW = "NEW"
    IN_PROGRESS = "IN_PROGRESS"
    UNDER_REVIEW = "UNDER_REVIEW"
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"
    REOPENED = "REOPENED"


FINISHED = (Status.RESOLVED, Status.CLOSED)


class Due(StrEnum):
    """How a case stands with its deadline."""

    LATE = "late"  # still open, and the moment has passed
    SOON = "soon"  # still open, with few WORKING hours left
    ON_TIME = "on_time"
    NONE = "none"  # no office, so no promise
    KEPT = "kept"  # finished in time
    MISSED = "missed"  # finished too late


VALID_TRANSITIONS = {
    Status.NEW: {Status.IN_PROGRESS},
    Status.IN_PROGRESS: {Status.UNDER_REVIEW, Status.ESCALATED},
    Status.UNDER_REVIEW: {Status.RESOLVED, Status.ESCALATED, Status.CLOSED},
    Status.RESOLVED: {Status.REOPENED},
    Status.ESCALATED: {Status.CLOSED},
    Status.REOPENED: {Status.IN_PROGRESS},
    Status.CLOSED: set(),
}


class GMS(BaseModel):
    shipped_units: float = 0
    unit_price: float = 0
    shipping_charge: float = 0
    gift_wrap_charge: float = 0
    price_discount: float = 0
    shipping_discount: float = 0
    gift_wrap_discount: float = 0

    @computed_field
    @property
    def t4w_gms(self) -> float:
        return round(
            (self.shipped_units * self.unit_price)
            + self.shipping_charge
            + self.gift_wrap_charge
            # A discount always lowers the total, whether it was entered as 50 or as -50.
            - abs(self.price_discount)
            - abs(self.shipping_discount)
            - abs(self.gift_wrap_discount),
            2,
        )

    @computed_field
    @property
    def is_high_value(self) -> bool:
        return self.t4w_gms >= 1000.0


class GMSInput(GMS):
    """GMS as a person or a file sends it. Kept apart from ``GMS`` so that a case stored before
    these rules existed still loads."""

    model_config = ConfigDict(allow_inf_nan=False)

    shipped_units: float = Field(default=0, ge=0)
    unit_price: float = Field(default=0, ge=0)
    shipping_charge: float = Field(default=0, ge=0)
    gift_wrap_charge: float = Field(default=0, ge=0)


@cache
def categories() -> tuple[str, ...]:
    path = Path(__file__).with_name("categories.json")
    return tuple(json.loads(path.read_text(encoding="utf-8")))


def _known_category(value: str) -> str:
    """The list's own spelling, so that filtering by category finds every case in it."""
    for name in categories():
        if name.lower() == value.lower():
            return name
    raise ValueError(f"{value!r} is not one of the {len(categories())} categories")


def _marketplaces(values: list[str]) -> list[str]:
    cleaned = list(dict.fromkeys(v.strip().upper() for v in values if v.strip()))
    if not cleaned:
        raise ValueError("name at least one marketplace, such as US")
    return cleaned


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Category = Annotated[Text, AfterValidator(_known_category)]
DueHours = Annotated[float, Field(gt=0, le=2000)]
Marketplaces = Annotated[list[str], AfterValidator(_marketplaces)]


class CaseCreate(BaseModel):
    product_id: Text
    category: Category
    marketplace: Marketplaces
    description: Text
    source: Text = "manual"
    gms: GMSInput = Field(default_factory=GMSInput)
    # The office that answers for the case. Without one there is no deadline: none is guessed.
    desk: Text | None = None
    due_hours: DueHours | None = None
    # When the case really came in, if not now. The clock starts then. Without a time zone it is
    # the office's own time.
    received_at: datetime | None = None


class CaseUpdate(BaseModel):
    # An unknown field is an error, not something to ignore: a request to change the product
    # ID used to answer 200 and change nothing.
    model_config = ConfigDict(extra="forbid")

    category: Category | None = None
    marketplace: Marketplaces | None = None
    description: Text | None = None
    source: Text | None = None
    gms: GMSInput | None = None
    assignee: Text | None = None
    desk: Text | None = None
    due_hours: DueHours | None = None


class StatusTransition(BaseModel):
    new_status: Status
    resolution: str | None = None
    resolution_notes: str | None = None


class NoteAdd(BaseModel):
    text: str


class CaseFilters(BaseModel):
    product_id: str | None = None
    assignee: str | None = None
    category: str | None = None
    marketplace: str | None = None
    status: list[Status] | None = None
    is_high_value: bool | None = None
    description_contains: str | None = None
    created_after: str | None = None
    created_before: str | None = None
    desk: str | None = None
    due: list[Due] | None = None
    sort: Literal["newest", "due"] = "newest"
    deleted: bool = False  # list the deleted cases instead of the live ones
    page_size: int = 50
    cursor: str | None = None


class EditRecord(BaseModel):
    field: str
    old_value: str | None
    new_value: str | None
    changed_by: str
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class Case(BaseModel):
    case_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    product_id: str
    category: str
    marketplace: list[str]
    description: str
    source: str = "manual"
    assignee: str
    status: Status = Status.NEW
    gms: GMS = Field(default_factory=GMS)
    resolution: str | None = None
    resolution_notes: str | None = None
    notes: list[dict] = Field(default_factory=list)
    status_history: list[dict] = Field(default_factory=list)
    edit_history: list[dict] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    created_by: str = ""
    is_deleted: bool = False
    deleted_by: str | None = None
    deleted_at: str | None = None
    # The promise. `due_at` is stored, not worked out again each time, so that a promise once made
    # does not move when an office changes its hours. Every change to it is in edit_history.
    desk: str | None = None
    due_hours: float | None = None
    due_at: str | None = None
    received_at: str | None = None
    # Optimistic-concurrency counter. Every successful write increments it, and every write
    # is conditional on the version it read, so two people editing one case cannot silently
    # overwrite each other. Records written before this field existed load as version 1.
    version: int = 1
