"""A small estimate domain, built only with the public `domain_state` API. See examples/README.md."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from domain_state.definition import Domain
from domain_state.errors import GuardFailedError
from domain_state.fields import derived, guarded, open_field
from domain_state.model import Aggregate, Item, Lifecycle, Transition

HUMANS = ["owner", "editor"]
domain = Domain("estimating", roles=["owner", "editor", "agent:author", "viewer"])


class Cost(BaseModel):
    """A value object: no id, patched by field through its owner (`{"cost": {"labor": 40}}`)."""

    material: float = 0.0
    labor: float = 0.0


def line_total(item: LineItem) -> float:
    return round(item.quantity * (item.cost.material + item.cost.labor), 2)


class LineItem(Item):
    lifecycle = Lifecycle(
        initial="ordinary",
        transitions=[
            Transition("defer", to="undecided", from_states=["ordinary"]),
            Transition("drop", to="not_needed", from_states=["ordinary", "undecided"]),
            Transition("restore", to="ordinary", from_states=["undecided", "not_needed"]),
            Transition("lock", to="locked", from_states=["ordinary"], roles=HUMANS),
            Transition("unlock", to="ordinary", from_states=["locked"], roles=HUMANS),
        ],
    )

    title: str
    quantity: float = Field(default=1.0, ge=0)
    cost: Cost = open_field(default_factory=Cost)
    notes: str | None = None
    status: Literal["ordinary", "undecided", "not_needed", "locked"] = "ordinary"
    not_needed_reason: str | None = None
    approved_by: str | None = guarded(None, roles=HUMANS)
    total: float = derived(0.0, compute=line_total)

    @model_validator(mode="after")
    def _reason_only_when_not_needed(self) -> LineItem:
        # R6b: the invalid combination cannot be constructed, whatever path wrote it.
        if (self.status == "not_needed") != (self.not_needed_reason is not None):
            raise ValueError("not_needed_reason is set exactly when status is not_needed")
        return self


def estimate_total(estimate: Estimate) -> float:
    counted = [li.total for li in estimate.line_items if li.verdict == "kept" and li.status != "not_needed"]
    return round(sum(counted) * (1 + estimate.tax_rate), 2)


class Estimate(Aggregate):
    title: str
    tax_rate: float = Field(default=0.0, ge=0)
    line_items: list[LineItem] = Field(default_factory=list)
    total: float = derived(0.0, compute=estimate_total)


estimates = domain.aggregate(Estimate, name="estimate", path="estimates")


class NotNeededArgs(BaseModel):
    reason: str = Field(min_length=1)


@estimates.verb(collection="line_items", args=NotNeededArgs)
def mark_not_needed(draft, args: NotNeededArgs) -> None:
    """Mark a line item not needed and record why, in one step."""
    draft.transition("drop", fields={"not_needed_reason": args.reason})


@estimates.verb(collection="line_items")
def restore(draft, args) -> None:
    """Bring a deferred or not-needed line item back, clearing its reason."""
    draft.transition("restore", fields={"not_needed_reason": None})


@estimates.verb(collection="line_items", roles=HUMANS)
def approve(draft, args) -> None:
    """Record the calling human as the approver."""
    draft.update({"approved_by": draft.principal.actor_id})


@estimates.guard("approved_items_have_a_price", applies_to="line_items")
def approved_items_have_a_price(ctx, before: LineItem | None, after: LineItem | None) -> None:
    if after is not None and after.approved_by is not None and after.total == 0:
        raise GuardFailedError("an approved line item must have a non-zero total")


@estimates.view("totals", depends_on=["line_items", "root"])
def totals(estimate: Estimate) -> dict[str, float]:
    by_status: dict[str, float] = {}
    for li in estimate.line_items:
        if li.verdict == "kept":
            by_status[li.status] = round(by_status.get(li.status, 0.0) + li.total, 2)
    return {"total": estimate.total, **{f"status_{k}": v for k, v in sorted(by_status.items())}}
