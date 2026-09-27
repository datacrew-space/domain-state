"""Field classes (R9): every field is exactly one of open, guarded, derived or immutable.

Each helper returns a pydantic `FieldInfo` carrying a `FieldSpec` in its metadata (read back with
`field_class_of`) and an `x-field-class` JSON-schema extension, so OpenAPI and generated agent tools
show who may write what without restating the field list anywhere (R8).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined


class FieldClass(StrEnum):
    open = "open"
    guarded = "guarded"
    derived = "derived"
    immutable = "immutable"


class RefPolicy(StrEnum):
    """R4b: what a ref does when its target is archived (dismissed) or hard-deleted."""

    restrict = "restrict"
    """Refuse the archive/delete with `ref_broken` while a kept item still points at the target."""
    keep = "keep"
    """Let the ref dangle deliberately; readers show the target as a tombstone."""
    nullify = "nullify"
    """Set the ref to null in the same commit, logged as an `item_updated` frame per referrer."""


@dataclass(frozen=True)
class FieldSpec:
    """How the write path treats one field.

    `roles=None` on an open field means every writer. `compute` (derived only) is run by the service
    after every change to the owner. `ref` names the collection in the same aggregate this field points
    at (R4b); refs are validated on write. `on_archive` (default keep) and `on_delete` (default restrict)
    say what happens to this ref when its target is dismissed or hard-deleted.
    """

    field_class: FieldClass
    roles: frozenset[str] | None = None
    compute: Callable[[Any], Any] | None = None
    ref: str | None = None
    on_archive: RefPolicy = RefPolicy.keep
    on_delete: RefPolicy = RefPolicy.restrict


def _ref_spec(
    field_class: FieldClass,
    roles: Sequence[str] | None,
    ref: str | None,
    on_archive: RefPolicy | str | None,
    on_delete: RefPolicy | str | None,
) -> FieldSpec:
    if ref is None and (on_archive is not None or on_delete is not None):
        raise ValueError("on_archive/on_delete only apply to a field declared with ref=")
    return FieldSpec(
        field_class,
        frozenset(roles) if roles is not None else None,
        ref=ref,
        on_archive=RefPolicy(on_archive or RefPolicy.keep),
        on_delete=RefPolicy(on_delete or RefPolicy.restrict),
    )


def _field(spec: FieldSpec, default: Any, default_factory: Callable[[], Any] | None, **kwargs: Any) -> Any:
    extra: dict[str, Any] = {"x-field-class": spec.field_class.value}
    if spec.roles is not None:
        extra["x-roles"] = sorted(spec.roles)
    if spec.ref is not None:
        extra["x-ref"] = spec.ref
        extra["x-ref-policy"] = {"on_archive": spec.on_archive.value, "on_delete": spec.on_delete.value}
    if default_factory is not None:
        info = Field(default_factory=default_factory, json_schema_extra=extra, **kwargs)
    else:
        info = Field(default, json_schema_extra=extra, **kwargs)
    info.metadata.append(spec)
    return info


def open_field(
    default: Any = PydanticUndefined,
    *,
    default_factory: Callable[[], Any] | None = None,
    roles: Sequence[str] | None = None,
    ref: str | None = None,
    on_archive: RefPolicy | str | None = None,
    on_delete: RefPolicy | str | None = None,
    **kwargs: Any,
) -> Any:
    """Ordinary content. Undeclared fields are open to every writer too; use this for roles or refs."""
    spec = _ref_spec(FieldClass.open, roles, ref, on_archive, on_delete)
    return _field(spec, default, default_factory, **kwargs)


def guarded(
    default: Any = PydanticUndefined,
    *,
    roles: Sequence[str],
    default_factory: Callable[[], Any] | None = None,
    ref: str | None = None,
    on_archive: RefPolicy | str | None = None,
    on_delete: RefPolicy | str | None = None,
    **kwargs: Any,
) -> Any:
    """Decisions, approvals, locks: only the named roles may change it, on any path including verbs (D11)."""
    if not roles:
        raise ValueError("guarded() needs at least one role")
    spec = _ref_spec(FieldClass.guarded, roles, ref, on_archive, on_delete)
    return _field(spec, default, default_factory, **kwargs)


def derived(
    default: Any = None,
    *,
    compute: Callable[[Any], Any] | None = None,
    default_factory: Callable[[], Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Computed by the server; nobody writes it. `compute(owner_model)` is re-run after each change."""
    return _field(FieldSpec(FieldClass.derived, compute=compute), default, default_factory, **kwargs)


def immutable(
    default: Any = PydanticUndefined,
    *,
    default_factory: Callable[[], Any] | None = None,
    ref: str | None = None,
    on_archive: RefPolicy | str | None = None,
    on_delete: RefPolicy | str | None = None,
    **kwargs: Any,
) -> Any:
    """Set at creation, never changed afterwards (except by a `nullify` ref policy, which is the server's)."""
    spec = _ref_spec(FieldClass.immutable, None, ref, on_archive, on_delete)
    return _field(spec, default, default_factory, **kwargs)


_OPEN = FieldSpec(FieldClass.open)


def spec_of(info: FieldInfo) -> FieldSpec:
    for meta in info.metadata:
        if isinstance(meta, FieldSpec):
            return meta
    return _OPEN


def field_class_of(model: type[BaseModel], name: str) -> FieldSpec:
    """The declared `FieldSpec` of `model.name`; undeclared fields are `open` for all writers."""
    if name not in model.model_fields:
        raise KeyError(f"{model.__name__} has no field {name!r}")
    return spec_of(model.model_fields[name])


def may_write(spec: FieldSpec, role: str, *, elevated: bool = False) -> bool:
    """Whether `role` may change a field of this class. `elevated` verbs skip role lists, never derived/immutable."""
    if spec.field_class in (FieldClass.derived, FieldClass.immutable):
        return False
    if elevated or spec.roles is None:
        return True
    return role in spec.roles
