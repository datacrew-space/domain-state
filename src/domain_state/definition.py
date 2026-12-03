"""The one authored node (R8): a `Domain` of aggregate types, each with verbs, guards and views.

Everything else (HTTP routes, tool schemas, conformance tests, skills) is generated from this, so a
registration mistake is raised here, at import time, rather than at the first request.
"""

from __future__ import annotations

import re
import typing
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from domain_state.errors import NotFoundError
from domain_state.fields import FieldClass, RefPolicy, spec_of
from domain_state.model import AGGREGATE_SYSTEM_FIELDS, ITEM_SYSTEM_FIELDS, Aggregate, Item, collections_of
from domain_state.ops import Outline
from domain_state.patch import value_object_type
from domain_state.types import Concurrency

if TYPE_CHECKING:
    from domain_state.ops import OpContext
    from domain_state.ports import OutboxMessage
    from domain_state.service import Draft


class OutlineExtrasError(ValueError):
    """An `outline_extras` registration or result is unusable: the model is not an `Outline` subclass, redeclares a
    library field, or the type already has extras; or the hook returned a non-dict, a field the library's own outline
    already owns, or a field the model does not declare."""


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


DEFAULT_CONCURRENCY: dict[str, Concurrency] = {
    "create": Concurrency.commutative,
    "set_verdict": Concurrency.commutative,
    "update": Concurrency.strict,
    "update_root": Concurrency.strict,
    "transition": Concurrency.strict,
    "move": Concurrency.strict,
    "reparent": Concurrency.strict,
    "delete": Concurrency.strict,
}
"""Built-in op classes (design D3). A domain overrides them per aggregate type."""


@dataclass(frozen=True)
class Verb:
    """A domain verb (R11). The handler receives a `Draft` and records primitive ops on it; every one of
    those ops passes the caller's field-class checks unless the verb is `elevated` (D11), in which case
    only `roles` may call it and guarded fields become writable for the verb's own ops."""

    name: str
    handler: Callable[[Draft, Any], Awaitable[None] | None]
    args: type[BaseModel]
    collection: str | None
    concurrency: Concurrency
    roles: frozenset[str] | None
    elevated: bool
    description: str | None


GuardCheck = Callable[["OpContext", Any, Any], None]
OutboxProducer = Callable[[str, list[Any], dict[str, Any]], "list[OutboxMessage]"]


@dataclass(frozen=True)
class Guard:
    """D10. `applies_to` is a collection name (runs per changed item), "root" (per root change), or
    "aggregate" (once per request on the whole proposed aggregate). `check(ctx, before, after)` gets
    model instances (None for a create's before or a delete's after) and raises `GuardFailedError`."""

    name: str
    applies_to: str
    check: GuardCheck


@dataclass(frozen=True)
class HookOutcome:
    """What `ItemHook.complete` decided: server-set field `updates` (None = nothing to write) and a `warning`
    for the caller (and the log, when there are updates)."""

    updates: dict[str, Any] | None = None
    warning: str | None = None


@runtime_checkable
class ItemHook(Protocol):
    """A pre-commit hook on one collection that may need I/O (an async check) and may set server-owned fields
    (R6d, R30b). Unlike a `Guard`, which only checks, a hook's returned updates are applied as the server's
    write: field classes are not checked, the model and the collection's guards are.

    `on_write(ctx, before, after)` runs once per request for every item of `applies_to` the request changed
    (before is None for a create), after all ops. Return updates or None; raise a DomainError to refuse.
    `complete(ctx, item, result)` is D13's completion hook, called by `DomainService.complete_pending`.
    """

    name: str
    applies_to: str

    async def on_write(self, ctx: OpContext, before: Item | None, after: Item) -> dict[str, Any] | None: ...

    async def complete(self, ctx: OpContext, item: Item, result: Any) -> HookOutcome: ...


FORBIDDEN_FIELD_NAMES: dict[str, str] = {
    "document_uid": "R30c: a pointer at a knowledge-base Document is named document_id (the Mongo _id), never document_uid.",
}


def _forbidden_names(model: type[BaseModel], seen: set[type]) -> list[str]:
    if model in seen:
        return []
    seen.add(model)
    found = []
    for fname, info in model.model_fields.items():
        if fname in FORBIDDEN_FIELD_NAMES:
            found.append(f"{model.__name__}.{fname}: {FORBIDDEN_FIELD_NAMES[fname]}")
        stack = [info.annotation]
        while stack:
            annotation = stack.pop()
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                found.extend(_forbidden_names(annotation, seen))
            stack.extend(typing.get_args(annotation))
    return found


def _value_object_problems(model: type[BaseModel], where: str, *, in_container: bool, seen: set[type]) -> list[str]:
    """Registration checks for the value objects under `model`'s fields (findings 3 and 4). A `ref=` inside a value
    object is never validated, so it is refused. A value object held directly is patched by field, and its field
    classes are enforced; one inside a list, dict or tuple is replaced whole, so its fields must all be plain open
    ones (make it an item collection if its parts need classes)."""
    problems: list[str] = []
    for fname, info in model.model_fields.items():
        spec = spec_of(info)
        path = f"{where}.{fname}"
        if not issubclass(model, (Item, Aggregate)):
            if spec.ref is not None:
                problems.append(f"{path}: a value object field cannot declare ref=; put the pointer on an item")
            if in_container and (spec.field_class is not FieldClass.open or spec.roles is not None):
                problems.append(
                    f"{path}: a value object inside a list or dict is replaced whole, so its fields cannot carry "
                    f"field classes or roles ({spec.field_class.value}); make it an item collection instead"
                )
        direct = value_object_type(info.annotation)
        stack = [] if direct is not None else list(typing.get_args(info.annotation))
        if direct is not None and direct not in seen:
            problems.extend(_value_object_problems(direct, path, in_container=in_container, seen={*seen, direct}))
        while stack:
            annotation = stack.pop()
            if (
                isinstance(annotation, type)
                and issubclass(annotation, BaseModel)
                and not issubclass(annotation, (Item, Aggregate))
                and annotation not in seen
            ):
                problems.extend(
                    _value_object_problems(annotation, f"{path}[]", in_container=True, seen={*seen, annotation})
                )
            else:
                stack.extend(typing.get_args(annotation))
    return problems


@dataclass(frozen=True)
class View:
    """A derived view (R27), computed on read. `depends_on` lists collections (or "root") whose change
    makes it stale; None means any change."""

    name: str
    compute: Callable[[Any], Any]
    depends_on: frozenset[str] | None


_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class AggregateType:
    def __init__(
        self,
        domain: Domain,
        cls: type[Aggregate],
        *,
        name: str,
        path: str,
        concurrency: dict[str, Concurrency] | None = None,
    ) -> None:
        self.domain = domain
        self.cls = cls
        self.name = name
        self.path = path
        self.collections: dict[str, type[Item]] = collections_of(cls)
        self.concurrency: dict[str, Concurrency] = {**DEFAULT_CONCURRENCY, **(concurrency or {})}
        self.verbs: dict[str, Verb] = {}
        self.guards: list[Guard] = []
        self.views: dict[str, View] = {}
        self.outbox_producers: list[OutboxProducer] = []
        self.item_hooks: list[ItemHook] = []
        self.outline_model: type[Outline] = Outline
        self.outline_extras_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self.is_listable = False
        self.list_summary: Callable[[dict[str, Any]], Any] | None = None
        self.list_summary_model: type[BaseModel] | None = None
        self._validate()

    def _validate(self) -> None:
        forbidden = _forbidden_names(self.cls, set())
        if forbidden:
            raise ValueError("; ".join(forbidden))
        for model in (self.cls, *self.collections.values()):
            problems = _value_object_problems(model, model.__name__, in_container=False, seen=set())
            if problems:
                raise ValueError("; ".join(problems))
        for model in (self.cls, *self.collections.values()):
            lifecycle = getattr(model, "lifecycle", None)
            if lifecycle is not None:
                if lifecycle.field not in model.model_fields:
                    raise ValueError(f"{model.__name__}.lifecycle names missing field {lifecycle.field!r}")
                system = ITEM_SYSTEM_FIELDS if issubclass(model, Item) else AGGREGATE_SYSTEM_FIELDS
                for t in lifecycle.transitions:
                    self._check_roles(t.roles, f"transition {t.name}")
                    for fname in t.sets:
                        if fname not in model.model_fields or fname in system or fname == lifecycle.field:
                            raise ValueError(f"transition {t.name} on {model.__name__} cannot set {fname!r}")
                        field_spec = spec_of(model.model_fields[fname])
                        # Finding 9: `sets` bypasses field-class checks, so a transition that sets a guarded field
                        # must itself be closed to every role the field would refuse.
                        if field_spec.field_class is FieldClass.guarded and (
                            t.roles is None or not t.roles <= (field_spec.roles or frozenset())
                        ):
                            raise ValueError(
                                f"transition {t.name} on {model.__name__} sets guarded field {fname!r}, so its roles "
                                f"must be a subset of {sorted(field_spec.roles or ())} (got "
                                f"{'any role' if t.roles is None else sorted(t.roles)})"
                            )
            for fname, info in model.model_fields.items():
                spec = spec_of(info)
                self._check_roles(spec.roles, f"{model.__name__}.{fname}")
                if spec.ref is not None and model is self.cls:
                    # Finding 3: root updates and archive/delete policies only track item-to-item refs, so a root
                    # ref would go unchecked and dangle. Refused here rather than half-enforced.
                    raise ValueError(
                        f"{model.__name__}.{fname}: a root field cannot declare ref=; same-aggregate refs live on "
                        "items (put the pointer on an item, or use an ItemRef for a cross-aggregate link)"
                    )
                if spec.ref is not None and spec.ref not in self.collections:
                    raise ValueError(f"{model.__name__}.{fname} refs unknown collection {spec.ref!r}")
                if spec.ref is not None and RefPolicy.nullify in (spec.on_archive, spec.on_delete):
                    try:
                        TypeAdapter(info.annotation).validate_python(None)
                    except ValidationError:
                        raise ValueError(
                            f"{model.__name__}.{fname} uses a nullify ref policy but does not accept None"
                        ) from None
        for cname, item_cls in self.collections.items():
            if item_cls.parent_collection is not None and item_cls.parent_collection not in self.collections:
                raise ValueError(f"{cname}: parent_collection {item_cls.parent_collection!r} is not a collection")

    def _check_roles(self, roles: frozenset[str] | None, where: str) -> None:
        if roles is not None and not roles <= self.domain.roles:
            raise ValueError(f"{where} uses undeclared roles {sorted(roles - self.domain.roles)}")

    def concurrency_of(self, op: str) -> Concurrency:
        return self.concurrency[op]

    def item_class(self, collection: str) -> type[Item]:
        try:
            return self.collections[collection]
        except KeyError:
            raise NotFoundError(f"{self.name} has no collection {collection!r}", field="collection") from None

    def verb(
        self,
        name: str | None = None,
        *,
        collection: str | None = None,
        args: type[BaseModel] = NoArgs,
        concurrency: Concurrency = Concurrency.strict,
        roles: Sequence[str] | None = None,
        elevated: bool = False,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register `handler(draft, args)` as a verb on items of `collection` (or on the root if None)."""

        def register(handler: Callable[..., Any]) -> Callable[..., Any]:
            verb_name = name or handler.__name__
            if not _NAME.match(verb_name):
                raise ValueError(f"verb name {verb_name!r} must be snake_case")
            if verb_name in self.verbs:
                raise ValueError(f"verb {verb_name!r} already registered on {self.name}")
            if collection is not None and collection not in self.collections:
                raise ValueError(f"verb {verb_name!r} targets unknown collection {collection!r}")
            if elevated and not roles:
                raise ValueError(f"elevated verb {verb_name!r} must list the roles allowed to call it")
            role_set = frozenset(roles) if roles is not None else None
            self._check_roles(role_set, f"verb {verb_name}")
            doc = (handler.__doc__ or "").strip() or None
            self.verbs[verb_name] = Verb(
                verb_name, handler, args, collection, Concurrency(concurrency), role_set, elevated, doc
            )
            return handler

        return register

    def guard(self, name: str, *, applies_to: str) -> Callable[[GuardCheck], GuardCheck]:
        if applies_to not in ("root", "aggregate") and applies_to not in self.collections:
            raise ValueError(f"guard {name!r} applies to unknown target {applies_to!r}")

        def register(check: GuardCheck) -> GuardCheck:
            self.guards.append(Guard(name, applies_to, check))
            return check

        return register

    def item_hook(self, hook: ItemHook) -> ItemHook:
        """Register an `ItemHook` (for example `citations.quotation_in_source(...)`) on its collection."""
        if hook.applies_to not in self.collections:
            raise ValueError(f"hook {hook.name!r} applies to unknown collection {hook.applies_to!r}")
        self.item_hooks.append(hook)
        return hook

    def outbox_producer(self, producer: OutboxProducer) -> OutboxProducer:
        """Register `producer(aggregate_id, frames, state) -> list[OutboxMessage]`, run on every commit of this
        type; its messages are written to the outbox in the same transaction (R32). Usable as a decorator."""
        self.outbox_producers.append(producer)
        return producer

    def listable(
        self,
        *,
        summary: Callable[[dict[str, Any]], Any] | None = None,
        summary_model: type[BaseModel] | None = None,
    ) -> None:
        """Let a caller list the aggregates of this type they own (`DomainService.list_own`, `GET /{path}`).
        Listing is opt-in per type: a private kind such as a per-user draft never declares it, so it can never be
        listed. `summary(state)` takes the loaded aggregate state and returns the few labels a list row shows, as
        a dict or a `summary_model` instance (the model also types the OpenAPI row); without it a row has an empty
        summary. Rows never carry the state itself."""
        if self.is_listable:
            raise ValueError(f"{self.name} is already listable")
        if summary_model is not None and not (isinstance(summary_model, type) and issubclass(summary_model, BaseModel)):
            raise ValueError(f"{self.name}: summary_model {summary_model!r} must be a pydantic model class")
        if summary_model is not None and summary is None:
            raise ValueError(f"{self.name}: summary_model needs a summary function")
        self.is_listable = True
        self.list_summary = summary
        self.list_summary_model = summary_model

    def outline_extras(
        self, model: type[Outline]
    ) -> Callable[[Callable[[dict[str, Any]], dict[str, Any]]], Callable[[dict[str, Any]], dict[str, Any]]]:
        """Extend this type's outline (R26). `model` is a subclass of `Outline` declaring the extra fields; the
        decorated function takes the loaded aggregate state and returns those fields as a dict. It runs on the same
        load as the library's own fold, so one `version` covers the whole outline."""
        if not (isinstance(model, type) and issubclass(model, Outline)):
            raise OutlineExtrasError(f"{self.name}: outline model {model!r} must be a subclass of Outline")
        if self.outline_extras_fn is not None:
            raise OutlineExtrasError(f"outline extras already registered on {self.name}")
        retyped = sorted(
            name
            for name, base in Outline.model_fields.items()
            if (field := model.model_fields[name]).annotation != base.annotation
            or field.is_required() != base.is_required()
        )
        if retyped:
            raise OutlineExtrasError(f"{self.name}: outline model {model.__name__} redeclares library fields {retyped}")

        def register(extras: Callable[[dict[str, Any]], dict[str, Any]]) -> Callable[[dict[str, Any]], dict[str, Any]]:
            self.outline_model = model
            self.outline_extras_fn = extras
            return extras

        return register

    def view(
        self, name: str, *, depends_on: Sequence[str] | None = None
    ) -> Callable[[Callable[[Any], Any]], Callable[[Any], Any]]:
        def register(compute: Callable[[Any], Any]) -> Callable[[Any], Any]:
            if name in self.views:
                raise ValueError(f"view {name!r} already registered on {self.name}")
            self.views[name] = View(name, compute, frozenset(depends_on) if depends_on is not None else None)
            return compute

        return register


class Domain:
    """A named set of aggregate types and the roles that act on them (R8, R10)."""

    def __init__(self, name: str, *, roles: Sequence[str], owner_roles: Sequence[str] = ("owner",)) -> None:
        if not _NAME.match(name):
            raise ValueError(f"domain name {name!r} must be snake_case (it prefixes operation ids)")
        self.name = name
        self.roles = frozenset(roles)
        self.owner_roles = frozenset(owner_roles)
        if not self.owner_roles <= self.roles:
            raise ValueError("owner_roles must be declared roles")
        self.types: dict[str, AggregateType] = {}

    def aggregate(
        self,
        cls: type[Aggregate],
        *,
        name: str,
        path: str | None = None,
        concurrency: dict[str, Concurrency] | None = None,
    ) -> AggregateType:
        if name in self.types:
            raise ValueError(f"aggregate type {name!r} already registered")
        at = AggregateType(self, cls, name=name, path=path or f"{name}s", concurrency=concurrency)
        self.types[name] = at
        return at

    def type(self, name: str) -> AggregateType:
        try:
            return self.types[name]
        except KeyError:
            raise NotFoundError(f"unknown aggregate type {name!r}") from None
