"""Cross-aggregate refs (R4, R4b): `{type, aggregate_id, item_id}` values and the port that validates them.

A field typed `ItemRef`, `ItemRef | None` or `list[ItemRef]` on an item or aggregate is a cross-aggregate ref.
Nothing is joined inside a transaction (R1): when the field changes, the service asks the optional
`RefResolver` whether the target exists and is visible to the caller, before the commit. With no resolver
configured, cross-aggregate refs are stored unchecked. Archive/delete policies apply only to same-aggregate
refs; a target in another aggregate can change without this aggregate's transaction knowing, so readers treat
a missing cross-aggregate target as a tombstone.
"""

from __future__ import annotations

import typing
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from domain_state.errors import NotFoundError
from domain_state.types import Principal

if TYPE_CHECKING:
    from domain_state.service import DomainService


class ItemRef(BaseModel):
    """A weak ref to another aggregate (`item_id` None) or to an item inside it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str
    aggregate_id: str
    item_id: str | None = None


@runtime_checkable
class RefResolver(Protocol):
    """Answers whether a cross-aggregate ref's target exists and is visible to `principal`."""

    async def exists(self, ref: ItemRef, principal: Principal) -> bool: ...


def _is_ref_annotation(annotation: Any) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, ItemRef):
        return True
    return any(_is_ref_annotation(arg) for arg in typing.get_args(annotation))


def cross_ref_fields(model_cls: type[BaseModel]) -> list[str]:
    """Names of the fields on `model_cls` that hold `ItemRef` values (directly, optionally, or in a list)."""
    return [name for name, info in model_cls.model_fields.items() if _is_ref_annotation(info.annotation)]


def refs_in(value: Any) -> list[ItemRef]:
    """The `ItemRef`s in a stored (JSON) field value."""
    if value is None:
        return []
    if isinstance(value, list):
        return [ItemRef.model_validate(v) for v in value if v is not None]
    return [ItemRef.model_validate(value)]


class ServiceRefResolver:
    """Resolves refs against one or more `DomainService`s in this process, through their normal read path, so
    authorization applies (a target the caller cannot see does not exist, R23)."""

    def __init__(self, services: Iterable[DomainService]) -> None:
        self.services = list(services)

    async def exists(self, ref: ItemRef, principal: Principal) -> bool:
        service = next((s for s in self.services if ref.type in s.domain.types), None)
        if service is None:
            return False
        try:
            read = await service.get(ref.type, ref.aggregate_id, principal)
        except NotFoundError:
            return False
        if ref.item_id is None:
            return True
        at = service.domain.type(ref.type)
        return any(item["id"] == ref.item_id for c in at.collections for item in read.aggregate.get(c, []))
