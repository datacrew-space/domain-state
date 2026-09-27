"""RFC 7396 merge-patch and create-payload models generated per item/aggregate class (R11).

Omitted = unchanged, explicit null = clear (only where the field allows None), unknown key = rejected.
Nested value objects (R2b) are patched by field. Derived, immutable, system and lifecycle fields are
left out of the generated models so tool schemas never offer them; the service turns an attempt to
send one into `field_not_writable` with a hint, before the model sees it.
"""

from __future__ import annotations

import types
import typing
from functools import cache
from typing import Any, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from pydantic.fields import FieldInfo

from domain_state.errors import ValidationFailedError
from domain_state.fields import FieldClass, spec_of
from domain_state.model import Aggregate, Item, collections_of

_PATCH_CONFIG = ConfigDict(extra="forbid")


def allows_none(annotation: Any) -> bool:
    if annotation is None or annotation is type(None) or annotation is Any:
        return True
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return allows_none(typing.get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        return any(allows_none(a) for a in typing.get_args(annotation))
    return False


def value_object_type(annotation: Any) -> type[BaseModel] | None:
    """The embedded value-object class behind `annotation` (possibly Optional), if any."""
    candidates = [annotation]
    if typing.get_origin(annotation) in (Union, types.UnionType):
        candidates = [a for a in typing.get_args(annotation) if a is not type(None)]
    if len(candidates) == 1:
        c = candidates[0]
        if isinstance(c, type) and issubclass(c, BaseModel) and not issubclass(c, (Item, Aggregate)):
            return c
    return None


def writable_field_names(model_cls: type[BaseModel]) -> list[str]:
    """Fields a caller may ever name in a patch: not derived, immutable, lifecycle, or a collection."""
    skip: set[str] = set()
    if issubclass(model_cls, Aggregate):
        skip.update(collections_of(model_cls))
    lifecycle = getattr(model_cls, "lifecycle", None)
    if lifecycle is not None:
        skip.add(lifecycle.field)
    names = []
    for name, info in model_cls.model_fields.items():
        if name in skip:
            continue
        if spec_of(info).field_class in (FieldClass.derived, FieldClass.immutable):
            continue
        names.append(name)
    return names


def creatable_field_names(model_cls: type[BaseModel]) -> list[str]:
    """Fields a caller may set on create: writable ones plus user-declared immutable ones."""
    system = {"id", "scope_id"}
    names = []
    lifecycle = getattr(model_cls, "lifecycle", None)
    skip = set(collections_of(model_cls)) if issubclass(model_cls, Aggregate) else set()
    if lifecycle is not None:
        skip.add(lifecycle.field)
    for name, info in model_cls.model_fields.items():
        if name in system or name in skip:
            continue
        if spec_of(info).field_class is FieldClass.derived:
            continue
        names.append(name)
    return names


def _schema_extra(info: FieldInfo) -> dict[str, Any]:
    """The field's own JSON-schema extensions, with `x-field-class` made explicit (a bare annotation is open)."""
    extra = info.json_schema_extra
    out: dict[str, Any] = dict(extra) if isinstance(extra, dict) else {}
    if "x-field-class" not in out:
        spec = spec_of(info)
        out["x-field-class"] = spec.field_class.value
        if spec.roles is not None:
            out["x-roles"] = sorted(spec.roles)
    return out


@cache
def make_patch_model(model_cls: type[BaseModel]) -> type[BaseModel]:
    """The merge-patch model for `model_cls`: every writable field optional, extra keys forbidden."""
    # A value object's own derived and immutable fields are left out too (finding 4), as on items.
    names = writable_field_names(model_cls)
    fields: dict[str, Any] = {}
    for name in names:
        info = model_cls.model_fields[name]
        vo = value_object_type(info.annotation)
        annotation = make_patch_model(vo) if vo is not None else info.annotation
        # Keep the field's JSON-schema extensions (x-field-class, x-roles, x-ref) and description, so a
        # generated update tool shows who may write each field; drop its default (omitted = unchanged).
        fields[name] = (
            annotation | None,
            Field(default=None, description=info.description, json_schema_extra=_schema_extra(info)),
        )
    patch_cls = create_model(f"{model_cls.__name__}Patch", __config__=_PATCH_CONFIG, **fields)
    patch_cls.__patch_target__ = model_cls  # type: ignore[attr-defined]
    return patch_cls


@cache
def make_create_model(model_cls: type[BaseModel]) -> type[BaseModel]:
    """The create-payload model for an item or aggregate: creatable fields with their own defaults."""
    fields: dict[str, Any] = {}
    for name in creatable_field_names(model_cls):
        info = model_cls.model_fields[name]
        fields[name] = (info.annotation, info)
    return create_model(f"{model_cls.__name__}Create", __config__=_PATCH_CONFIG, **fields)


def parse_patch(model_cls: type[BaseModel], raw: dict[str, Any]) -> BaseModel:
    """Validate a raw merge-patch body; unknown keys and bad types become `validation_failed`."""
    try:
        return make_patch_model(model_cls).model_validate(raw)
    except ValidationError as exc:
        raise validation_error_from(exc) from exc


def apply_patch(current: dict[str, Any], patch: BaseModel) -> dict[str, Any]:
    """Merge `patch` into a JSON dict of the target model; refuses null on a field that cannot be None."""
    return _merge(current, patch, prefix="")


def _merge(current: dict[str, Any], patch: BaseModel, prefix: str) -> dict[str, Any]:
    target: type[BaseModel] = type(patch).__patch_target__  # type: ignore[attr-defined]
    out = dict(current)
    dumped = patch.model_dump(mode="json", include=patch.model_fields_set)
    for name in patch.model_fields_set:
        value = getattr(patch, name)
        path = f"{prefix}{name}"
        if value is None:
            if not allows_none(target.model_fields[name].annotation):
                raise ValidationFailedError(
                    f"{path} is required and cannot be cleared with null",
                    field=path,
                    hint="Omit the field to leave it unchanged, or send a value.",
                )
            out[name] = None
        elif isinstance(value, BaseModel) and hasattr(type(value), "__patch_target__"):
            base = current.get(name)
            out[name] = _merge(base if isinstance(base, dict) else {}, value, prefix=f"{path}.")
        else:
            out[name] = dumped[name]
    return out


def validation_error_from(exc: ValidationError) -> ValidationFailedError:
    first = exc.errors()[0]
    loc = ".".join(str(p) for p in first["loc"]) or None
    return ValidationFailedError(
        f"{loc + ': ' if loc else ''}{first['msg']}",
        field=loc,
        details={"errors": exc.errors(include_url=False, include_context=False, include_input=False)},
    )
