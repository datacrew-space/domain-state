"""The in-memory op engine behind DomainService: one `_Working` pass per request, and `Draft` for verbs.

Private: hosts and other modules go through `DomainService`. `Draft` is re-exported from
`domain_state.service` because verb handlers receive it.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from domain_state._ordering import key_between
from domain_state.definition import AggregateType, Verb
from domain_state.errors import (
    FieldNotWritableError,
    GuardFailedError,
    NotFoundError,
    RefBrokenError,
    TransitionNotAllowedError,
    ValidationFailedError,
)
from domain_state.fields import FieldClass, RefPolicy, may_write, spec_of
from domain_state.frames import (
    AggregateCreated,
    AggregateImported,
    ItemCreated,
    ItemDeleted,
    ItemMoved,
    ItemReparented,
    ItemTransitioned,
    ItemUpdated,
    RootTransitioned,
    RootUpdated,
    VerdictSet,
    _FrameBase,
)
from domain_state.model import AGGREGATE_SYSTEM_FIELDS, ITEM_SYSTEM_FIELDS, Aggregate, Item, Lifecycle, Verdict
from domain_state.ops import (
    CallVerb,
    ChangedItem,
    CreateItem,
    DeleteItem,
    Move,
    MutationResult,
    OpContext,
    Reparent,
    SetVerdict,
    TransitionOp,
    UpdateItem,
    UpdateRoot,
)
from domain_state.patch import (
    apply_patch,
    make_create_model,
    parse_patch,
    validation_error_from,
    value_object_type,
)
from domain_state.ports import (
    CreationPolicyError,
    IdFactory,
)
from domain_state.refs import ItemRef, cross_ref_fields, refs_in
from domain_state.types import Principal


def _jsonable(value: Any) -> Any:
    return to_jsonable_python(value)


class Draft:
    """What a verb handler gets (D11): read access to the in-progress aggregate, and methods that record
    primitive ops. Each recorded op is applied immediately through the same checks as a direct call, so
    later reads in the handler see it. Defaults target the item (or root) the verb was called on."""

    def __init__(self, work: _Working, verb: Verb, collection: str | None, item_id: str | None) -> None:
        self._work = work
        self.verb = verb
        self.collection = collection
        self.item_id = item_id

    @property
    def principal(self) -> Principal:
        return self._work.ctx.principal

    @property
    def reason(self) -> str | None:
        return self._work.ctx.reason

    @property
    def now(self) -> datetime:
        """The request's clock reading (the service's Clock), for verbs that stamp times."""
        return self._work.now

    @property
    def aggregate(self) -> Aggregate:
        return self._work.aggregate_model()

    @property
    def target(self) -> Item | None:
        if self.item_id is None:
            return None
        return self.item(self.collection, self.item_id)

    def item(self, collection: str, item_id: str) -> Item:
        item_cls = self._work.at.item_class(collection)
        return item_cls.model_validate(self._work.find(collection, item_id))

    def _where(self, collection: str | None, item_id: str | None) -> tuple[str, str]:
        collection = collection or self.collection
        item_id = item_id or self.item_id
        if collection is None or item_id is None:
            raise ValidationFailedError(f"verb {self.verb.name} must name the item it changes")
        return collection, item_id

    def create(self, collection: str, data: dict[str, Any], *, parent_id: str | None = None) -> str:
        return self._work.apply_primitive(CreateItem(collection=collection, data=data, parent_id=parent_id))

    def update(self, fields: dict[str, Any], *, collection: str | None = None, item_id: str | None = None) -> None:
        c, i = self._where(collection, item_id)
        self._work.apply_primitive(UpdateItem(collection=c, item_id=i, patch=fields))

    def update_root(self, fields: dict[str, Any]) -> None:
        self._work.apply_primitive(UpdateRoot(patch=fields))

    def transition(
        self,
        name: str,
        *,
        fields: dict[str, Any] | None = None,
        collection: str | None = None,
        item_id: str | None = None,
        root: bool = False,
    ) -> None:
        """Transition the target item, or the root when the verb is a root verb or `root=True`."""
        if root or (collection is None and item_id is None and self.item_id is None):
            op = TransitionOp(name=name, fields=fields or {})
        else:
            c, i = self._where(collection, item_id)
            op = TransitionOp(name=name, collection=c, item_id=i, fields=fields or {})
        self._work.apply_primitive(op)

    def set_verdict(
        self, verdict: Verdict, *, reason: str | None = None, collection: str | None = None, item_id: str | None = None
    ) -> None:
        c, i = self._where(collection, item_id)
        self._work.apply_primitive(SetVerdict(collection=c, item_id=i, verdict=verdict, reason=reason))

    def move(
        self,
        *,
        after_id: str | None = None,
        before_id: str | None = None,
        collection: str | None = None,
        item_id: str | None = None,
    ) -> None:
        c, i = self._where(collection, item_id)
        self._work.apply_primitive(Move(collection=c, item_id=i, after_id=after_id, before_id=before_id))

    def reparent(self, parent_id: str | None, *, collection: str | None = None, item_id: str | None = None) -> None:
        c, i = self._where(collection, item_id)
        self._work.apply_primitive(Reparent(collection=c, item_id=i, parent_id=parent_id))


class _Working:
    """One request's in-memory application of ops onto a copy of the aggregate state."""

    def __init__(
        self,
        at: AggregateType,
        *,
        aggregate_id: str,
        state: dict[str, Any],
        version: int,
        ctx: OpContext,
        now: datetime,
        ids: IdFactory,
    ) -> None:
        self.at = at
        self.aggregate_id = aggregate_id
        self.initial = copy.deepcopy(state)
        self.state = copy.deepcopy(state)
        self.version = version
        self.new_version = version + 1
        self.ctx = ctx
        self.now = now
        self.ids = ids
        self.frames: list[_FrameBase] = []
        self.changed: dict[tuple[str | None, str], None] = {}
        self.changed_collections: set[str] = set()
        self.aliases: dict[str, str] = {}
        self.cross_refs: list[tuple[str, ItemRef, str | None]] = []
        """Cross-aggregate refs written by this request: (field, ref, item_id or None for the root). The service
        checks them against its RefResolver before commit."""
        self.verb: Verb | None = None
        self.owner_id: str | None = None
        """The owner a `CreationPolicy` named for the aggregate this request creates; None leaves the default."""
        self.warnings: list[str] = []
        """Warnings raised while applying (hooks); returned in the MutationResult."""
        self.completing = False
        """True for a `complete_pending` pass: every write in it is the hooks' own."""
        self.root_names = [n for n in at.cls.model_fields if n not in at.collections]
        self.root_computes = [
            (n, spec_of(i).compute) for n, i in at.cls.model_fields.items() if spec_of(i).compute is not None
        ]

    # --- helpers --------------------------------------------------------------------------------

    @property
    def role(self) -> str:
        return self.ctx.principal.role

    @property
    def elevated(self) -> bool:
        return self.verb is not None and self.verb.elevated

    def aggregate_model(self) -> Aggregate:
        try:
            return self.at.cls.model_validate(self.state)
        except ValidationError as exc:
            raise validation_error_from(exc) from exc

    def root_fields(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        source = self.state if state is None else state
        return {n: copy.deepcopy(source[n]) for n in self.root_names if n in source}

    def find(self, collection: str, item_id: str) -> dict[str, Any]:
        self.at.item_class(collection)
        for item in self.state.get(collection, []):
            if item["id"] == item_id:
                return item
        raise NotFoundError(f"no {collection} item {item_id}", item_id=item_id)

    def _exists(self, collection: str, item_id: str) -> bool:
        return any(i["id"] == item_id for i in self.state.get(collection, []))

    def _exists_anywhere(self, item_id: str) -> bool:
        return any(self._exists(c, item_id) for c in self.at.collections)

    def resolve(self, value: str | None, field: str) -> str | None:
        if value is None or not value.startswith("$"):
            return value
        if value not in self.aliases:
            raise ValidationFailedError(
                f"unknown alias {value}", field=field, hint="Aliases only name items created earlier in the same batch."
            )
        return self.aliases[value]

    def resolve_deep(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.aliases.get(value, value)
        if isinstance(value, list):
            return [self.resolve_deep(v) for v in value]
        if isinstance(value, dict):
            return {k: self.resolve_deep(v) for k, v in value.items()}
        return value

    def _emit(
        self,
        frame_cls: type[_FrameBase],
        *,
        collection: str | None,
        item_id: str | None,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        **extra: Any,
    ) -> None:
        principal = self.ctx.principal
        self.frames.append(
            frame_cls(
                aggregate_id=self.aggregate_id,
                version=self.new_version,
                seq=len(self.frames),
                op_id=self.ctx.op_id,
                actor=principal.ref(),
                ai_assisted=principal.ai_assisted,
                reason=self.ctx.reason,
                verb=self.verb.name if self.verb is not None else None,
                collection=collection,
                item_id=item_id,
                before=copy.deepcopy(before),
                after=copy.deepcopy(after),
                at=self.now,
                **extra,
            )
        )
        key_id = item_id if item_id is not None else self.aggregate_id
        self.changed[(collection, key_id)] = None
        self.changed_collections.add(collection if collection is not None else "root")

    def _check_keys(
        self, model_cls: type[BaseModel], data: Mapping[str, Any], *, creating: bool, prefix: str = ""
    ) -> None:
        """Turn an attempt to send a non-writable field into field_not_writable with a hint (R9). Recurses into
        value objects (R2b), whose own derived and immutable fields are as closed as top-level ones (finding 4)."""
        is_item = issubclass(model_cls, Item)
        is_root = issubclass(model_cls, Aggregate)
        system = ITEM_SYSTEM_FIELDS if is_item else AGGREGATE_SYSTEM_FIELDS if is_root else {}
        lifecycle: Lifecycle | None = getattr(model_cls, "lifecycle", None)
        for key, value in data.items():
            if key not in model_cls.model_fields:
                continue  # unknown keys are left to the model: validation_failed
            info = model_cls.model_fields[key]
            spec = spec_of(info)
            path = f"{prefix}{key}"
            hint = None
            if key in system:
                hint = system[key]
            elif is_root and key in self.at.collections:
                hint = f"{key} is an item collection; use create, update and the other item operations."
            elif lifecycle is not None and key == lifecycle.field:
                hint = f"{key} changes only through a transition ({', '.join(t.name for t in lifecycle.transitions)})."
            elif spec.field_class is FieldClass.derived:
                hint = f"{path} is derived and computed by the server."
            elif spec.field_class is FieldClass.immutable and not creating:
                hint = f"{path} is immutable after creation."
            if hint is not None:
                raise FieldNotWritableError(f"{path} is not writable here", field=path, hint=hint)
            vo = value_object_type(info.annotation)
            if vo is not None and isinstance(value, Mapping):
                self._check_keys(vo, value, creating=creating, prefix=f"{path}.")

    def _check_changes(
        self,
        model_cls: type[BaseModel],
        before: dict[str, Any],
        after: dict[str, Any],
        names: Sequence[str] | None = None,
        *,
        creating: bool = False,
        prefix: str = "",
    ) -> None:
        """D11: diff proposed against current and refuse any changed field the caller's role may not write.
        Recurses into value objects (finding 4): a guarded or immutable field inside one is checked by its own
        class, not waved through because the value object's field is open."""
        for name in names if names is not None else after.keys():
            if name not in model_cls.model_fields or before.get(name) == after.get(name):
                continue
            info = model_cls.model_fields[name]
            spec = spec_of(info)
            path = f"{prefix}{name}"
            if not (creating and spec.field_class is FieldClass.immutable) and not may_write(
                spec, self.role, elevated=self.elevated
            ):
                roles = ", ".join(sorted(spec.roles or ()))
                raise FieldNotWritableError(
                    f"role {self.role} may not change {path}",
                    field=path,
                    hint=f"{path} is {spec.field_class.value}"
                    + (f"; only {roles} may change it. Ask one of them, or leave it out." if roles else "."),
                )
            vo = value_object_type(info.annotation)
            new = after.get(name)
            if vo is not None and isinstance(new, dict):
                old = before.get(name)
                self._check_changes(
                    vo,
                    old if isinstance(old, dict) else self._defaults(vo),
                    new,
                    creating=creating,
                    prefix=f"{path}.",
                )

    def _defaults(self, model_cls: type[BaseModel]) -> dict[str, Any]:
        out = {}
        for name, info in model_cls.model_fields.items():
            if not info.is_required():
                out[name] = _jsonable(info.get_default(call_default_factory=True))
        return out

    def _normalize_item(self, item_cls: type[Item], raw: dict[str, Any]) -> dict[str, Any]:
        try:
            model = item_cls.model_validate(raw)
        except ValidationError as exc:
            err = validation_error_from(exc)
            err.item_id = raw.get("id")
            raise err from exc
        updates = {
            n: spec_of(i).compute(model) for n, i in item_cls.model_fields.items() if spec_of(i).compute is not None
        }
        if updates:
            model = model.model_copy(update=updates)
        return model.model_dump(mode="json")

    def _compute_root(self, state: dict[str, Any]) -> dict[str, Any]:
        try:
            model = self.at.cls.model_validate(state)
        except ValidationError as exc:
            raise validation_error_from(exc) from exc
        if self.root_computes:
            model = model.model_copy(update={n: fn(model) for n, fn in self.root_computes})
        return model.model_dump(mode="json", include=set(self.root_names))

    def _refresh_root(self) -> None:
        """Recompute derived root fields after a change; log a root frame when they moved."""
        if not self.root_computes:
            return
        before = self.root_fields()
        after = self._compute_root(self.state)
        if after != before:
            self.state.update(after)
            self._emit(RootUpdated, collection=None, item_id=None, before=before, after=after)

    def _sort(self, collection: str) -> None:
        self.state[collection].sort(key=lambda i: (i["position"], i["id"]))

    def _replace(self, collection: str, item: dict[str, Any]) -> None:
        items = self.state[collection]
        for n, existing in enumerate(items):
            if existing["id"] == item["id"]:
                items[n] = item
        self._sort(collection)

    def _last_position(self, collection: str) -> str:
        items = self.state.get(collection, [])
        return max((i["position"] for i in items), default="")

    def _check_refs(self, item_cls: type[Item], collection: str, item: dict[str, Any], fields: set[str]) -> None:
        if "parent_id" in fields and item.get("parent_id") is not None:
            parent_collection = item_cls.parent_collection
            if parent_collection is None:
                raise ValidationFailedError(f"{collection} items do not nest", field="parent_id")
            if not self._exists(parent_collection, item["parent_id"]):
                raise RefBrokenError(f"parent {item['parent_id']} not found in {parent_collection}", field="parent_id")
            if parent_collection == collection:
                cursor: str | None = item["parent_id"]
                while cursor is not None:
                    if cursor == item["id"]:
                        raise ValidationFailedError("an item cannot be its own ancestor", field="parent_id")
                    cursor = self.find(collection, cursor).get("parent_id")
        for name, info in item_cls.model_fields.items():
            spec = spec_of(info)
            ref_value = item.get(name) if name in fields else None
            if spec.ref is not None and ref_value is not None and not self._exists(spec.ref, ref_value):
                raise RefBrokenError(f"{name} points at missing {spec.ref} item {ref_value}", field=name)
        self._check_restrict_targets(item_cls, item, fields)
        for name in cross_ref_fields(item_cls):
            if name in fields:
                self.cross_refs.extend((name, ref, item["id"]) for ref in refs_in(item.get(name)))
        if "derived_from" in fields:
            for source in item.get("derived_from", []):
                if source == item["id"] or not self._exists_anywhere(source):
                    raise RefBrokenError(f"derived_from names missing item {source}", field="derived_from")

    def _check_restrict_targets(self, item_cls: type[Item], item: dict[str, Any], fields: set[str]) -> None:
        """R4b `restrict` on archive, from the referrer's side (finding 6): a kept item may not point at a
        dismissed target through a restrict ref, so neither a new or repointed ref nor restoring the referrer can
        reach the state that dismissing the target is refused for."""
        if item.get("verdict", Verdict.kept.value) != Verdict.kept.value:
            return
        for name, info in item_cls.model_fields.items():
            spec = spec_of(info)
            target_id = item.get(name)
            if name not in fields or spec.ref is None or spec.on_archive is not RefPolicy.restrict or target_id is None:
                continue
            target = next((t for t in self.state.get(spec.ref, []) if t["id"] == target_id), None)
            if target is not None and target["verdict"] == Verdict.dismissed.value:
                raise RefBrokenError(
                    f"{name} points at dismissed {spec.ref} item {target_id}, and its archive policy is restrict",
                    field=name,
                    item_id=item["id"],
                    hint=f"Restore {target_id} first, or point {name} at a kept item.",
                )

    def _note_root_refs(self, before: dict[str, Any] | None, after: dict[str, Any]) -> None:
        for name in cross_ref_fields(self.at.cls):
            if before is None or before.get(name) != after.get(name):
                self.cross_refs.extend((name, ref, None) for ref in refs_in(after.get(name)))

    def _apply_ref_policies(self, target_id: str, event: str) -> None:
        """R4b: the target is being archived ("archive") or hard-deleted ("delete"). Each same-aggregate ref to
        it follows its declared policy: restrict refuses (for archive, only while the referrer is kept), nullify
        clears it in this commit with an `item_updated` frame, keep leaves it dangling. Children (`parent_id`)
        always block a delete."""
        blocking: list[str] = []
        clear: list[tuple[str, str, str]] = []
        for collection, item_cls in self.at.collections.items():
            refs = [(n, spec_of(i)) for n, i in item_cls.model_fields.items() if spec_of(i).ref is not None]
            for other in self.state.get(collection, []):
                if other["id"] == target_id:
                    continue
                if event == "delete" and other.get("parent_id") == target_id:
                    blocking.append(f"{collection}:{other['id']}.parent_id")
                for name, spec in refs:
                    if other.get(name) != target_id:
                        continue
                    policy = spec.on_archive if event == "archive" else spec.on_delete
                    if policy is RefPolicy.restrict and (event == "delete" or other["verdict"] == Verdict.kept.value):
                        blocking.append(f"{collection}:{other['id']}.{name}")
                    elif policy is RefPolicy.nullify:
                        clear.append((collection, other["id"], name))
        if blocking:
            what = "dismissed" if event == "archive" else "deleted"
            raise RefBrokenError(
                f"{target_id} cannot be {what}: it is referenced by {', '.join(blocking)}",
                item_id=target_id,
                hint="Remove or repoint those references first"
                + (", or dismiss the item with set_verdict instead of deleting it." if event == "delete" else "."),
            )
        for collection, other_id, name in clear:
            item_cls = self.at.collections[collection]
            before = self.find(collection, other_id)
            after = self._normalize_item(item_cls, {**before, name: None})
            self._replace(collection, after)
            self._item_guards(collection, before, after)
            self._emit(ItemUpdated, collection=collection, item_id=other_id, before=before, after=after)

    def _flag_dependents(self, source_id: str, cause: str) -> None:
        """D12: materialised derivations of a changed source are flagged regenerable, never deleted."""
        reason = f"source {source_id} {cause}"
        for collection, item_cls in self.at.collections.items():
            for item in list(self.state.get(collection, [])):
                if source_id in item.get("derived_from", []) and item["id"] != source_id:
                    if item.get("regenerable") and item.get("regenerable_reason") == reason:
                        continue
                    after = self._normalize_item(item_cls, {**item, "regenerable": True, "regenerable_reason": reason})
                    self._replace(collection, after)
                    self._emit(ItemUpdated, collection=collection, item_id=item["id"], before=item, after=after)

    def _run_guards(self, target: str, before: Any, after: Any) -> None:
        for guard in self.at.guards:
            if guard.applies_to != target:
                continue
            try:
                guard.check(self.ctx, before, after)
            except GuardFailedError as exc:
                raise exc.with_guard(guard.name) from None

    def _item_guards(self, collection: str, before: dict[str, Any] | None, after: dict[str, Any] | None) -> None:
        if not any(g.applies_to == collection for g in self.at.guards):
            return
        item_cls = self.at.collections[collection]
        self._run_guards(
            collection,
            item_cls.model_validate(before) if before is not None else None,
            item_cls.model_validate(after) if after is not None else None,
        )

    def _root_guards(self, before_state: dict[str, Any] | None) -> None:
        if not any(g.applies_to == "root" for g in self.at.guards):
            return
        before = self.at.cls.model_validate(before_state) if before_state else None
        self._run_guards("root", before, self.aggregate_model())

    # --- ops ------------------------------------------------------------------------------------

    def create_root(self, data: dict[str, Any], scope_id: str | None) -> None:
        cls = self.at.cls
        self._check_keys(cls, data, creating=True)
        try:
            created = make_create_model(cls).model_validate(data)
        except ValidationError as exc:
            raise validation_error_from(exc) from exc
        dumped = created.model_dump(mode="json")
        self._check_changes(cls, self._defaults(cls), dumped, names=sorted(created.model_fields_set), creating=True)
        raw: dict[str, Any] = {**dumped, "id": self.aggregate_id, "scope_id": scope_id}
        if cls.lifecycle is not None:
            raw[cls.lifecycle.field] = cls.lifecycle.initial
        for collection in self.at.collections:
            raw[collection] = []
        self.state = {**self._compute_root(raw), **{c: [] for c in self.at.collections}}
        self._note_root_refs(None, self.state)
        self._root_guards(None)
        self._emit(AggregateCreated, collection=None, item_id=None, before=None, after=self.state)

    def import_root(self, data: dict[str, Any], scope_id: str | None) -> None:
        """R12: build the whole aggregate from an imported document. Field classes are not checked (this is the
        owner's migration path, so guarded values and item states come across as they are), but the model,
        refs, derived fields and guards all are. Item ids are kept (minted when missing); order follows the
        imported lists."""
        cls = self.at.cls
        if "scope_id" in data and data["scope_id"] != scope_id:
            raise ValidationFailedError("scope_id is set by the import call, not the document", field="scope_id")
        raw = cls.upcast({**data, "id": self.aggregate_id, "scope_id": scope_id})
        seen: set[str] = set()
        for collection, item_cls in self.at.collections.items():
            items = []
            position = ""
            for n, item in enumerate(raw.get(collection) or []):
                if not isinstance(item, dict):
                    raise ValidationFailedError(f"{collection}[{n}] is not an object", field=collection)
                item_id = item.get("id") or self.ids.new_id()
                if item_id in seen:
                    raise ValidationFailedError(f"item id {item_id} appears twice", item_id=item_id)
                seen.add(item_id)
                position = key_between(position, None)
                items.append(self._normalize_item(item_cls, {**item, "id": item_id, "position": position}))
            raw[collection] = items
        self.state = raw
        self.state = {**self._compute_root(raw), **{c: raw[c] for c in self.at.collections}}
        for collection, item_cls in self.at.collections.items():
            for item in self.state[collection]:
                self._check_refs(item_cls, collection, item, set(item))
                self._item_guards(collection, None, item)
        self._note_root_refs(None, self.state)
        self._root_guards(None)
        self._emit(AggregateImported, collection=None, item_id=None, before=None, after=self.state)

    async def apply(self, op: Any) -> None:
        if isinstance(op, CallVerb):
            await self._call_verb(op)
        else:
            self.apply_primitive(op)

    def apply_primitive(self, op: Any) -> str | None:
        handler = {
            "create": self._create,
            "update": self._update,
            "set_verdict": self._set_verdict,
            "move": self._move,
            "reparent": self._reparent,
            "update_root": self._update_root,
            "transition": self._transition,
            "delete": self._delete,
        }[op.op]
        return handler(op)

    def _create(self, op: CreateItem) -> str:
        item_cls = self.at.item_class(op.collection)
        data = self.resolve_deep(op.data)
        self._check_keys(item_cls, data, creating=True)
        try:
            created = make_create_model(item_cls).model_validate(data)
        except ValidationError as exc:
            raise validation_error_from(exc) from exc
        dumped = created.model_dump(mode="json")
        self._check_changes(
            item_cls, self._defaults(item_cls), dumped, names=sorted(created.model_fields_set), creating=True
        )
        return self._insert_item(
            op.collection, self.ids.new_id(), dumped, parent_id=self.resolve(op.parent_id, "parent_id"), alias=op.alias
        )

    def create_server_items(self, items: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        """Write a `CreationPolicy`'s items into the aggregate being created. Field classes are not checked (this is
        the server's write, as a hook's updates are); the model, refs and guards are. Frames name the request's
        principal. Guards and hooks tell these items from a caller's by `OpContext.server_item_ids`."""
        for collection, batch in items.items():
            if collection not in self.at.collections:
                raise CreationPolicyError(f"{self.at.name} has no collection {collection!r}")
            lifecycle = self.at.collections[collection].lifecycle
            engine_set = {"id", "position", "parent_id"} | ({lifecycle.field} if lifecycle is not None else set())
            for data in batch:
                if claimed := sorted(engine_set & data.keys()):
                    raise CreationPolicyError(f"a server item in {collection} may not set {claimed}: the engine does")
                item_id = self.ids.new_id()
                ctx = self.ctx.model_copy()
                ctx._server_item_ids = self.ctx.server_item_ids | {item_id}
                self.ctx = ctx
                self._insert_item(collection, item_id, data)

    def _insert_item(
        self,
        collection: str,
        item_id: str,
        data: Mapping[str, Any],
        *,
        parent_id: str | None = None,
        alias: str | None = None,
    ) -> str:
        """Add one new item: model, refs and guards are checked and one `item_created` frame is logged."""
        item_cls = self.at.collections[collection]
        raw = {
            **data,
            "id": item_id,
            "position": key_between(self._last_position(collection), None),
            "parent_id": parent_id,
        }
        if item_cls.lifecycle is not None:
            raw[item_cls.lifecycle.field] = item_cls.lifecycle.initial
        item = self._normalize_item(item_cls, raw)
        self._check_refs(item_cls, collection, item, set(item))
        if alias is not None:
            if alias in self.aliases:
                raise ValidationFailedError(f"alias {alias} used twice", field="alias")
            self.aliases[alias] = item_id
        self.state[collection].append(item)
        self._sort(collection)
        self._item_guards(collection, None, item)
        self._emit(ItemCreated, collection=collection, item_id=item_id, before=None, after=item)
        self._refresh_root()
        return item_id

    def _patched_item(self, item_cls: type[Item], before: dict[str, Any], raw_patch: dict[str, Any]) -> tuple:
        patch_raw = self.resolve_deep(raw_patch)
        self._check_keys(item_cls, patch_raw, creating=False)
        patch = parse_patch(item_cls, patch_raw)
        merged = apply_patch(before, patch)
        self._check_changes(item_cls, before, merged)
        return merged, patch

    def _update(self, op: UpdateItem) -> None:
        item_cls = self.at.item_class(op.collection)
        item_id = self.resolve(op.item_id, "item_id")
        before = self.find(op.collection, item_id)
        merged, patch = self._patched_item(item_cls, before, op.patch)
        if "derived_from" in patch.model_fields_set:
            merged.update(regenerable=False, regenerable_reason=None)
        after = self._normalize_item(item_cls, merged)
        self._check_refs(item_cls, op.collection, after, {k for k in after if after[k] != before.get(k)})
        self._replace(op.collection, after)
        self._item_guards(op.collection, before, after)
        self._emit(ItemUpdated, collection=op.collection, item_id=item_id, before=before, after=after)
        self._flag_dependents(item_id, "updated")
        self._refresh_root()

    def _set_verdict(self, op: SetVerdict) -> None:
        item_cls = self.at.item_class(op.collection)
        item_id = self.resolve(op.item_id, "item_id")
        before = self.find(op.collection, item_id)
        if op.verdict is Verdict.dismissed and before["verdict"] != Verdict.dismissed.value:
            self._apply_ref_policies(item_id, "archive")
        after = self._normalize_item(item_cls, {**before, "verdict": op.verdict.value, "verdict_reason": op.reason})
        if op.verdict is Verdict.kept and before["verdict"] != Verdict.kept.value:
            self._check_restrict_targets(item_cls, after, set(after))
        self._replace(op.collection, after)
        self._item_guards(op.collection, before, after)
        self._emit(VerdictSet, collection=op.collection, item_id=item_id, before=before, after=after)
        if before["verdict"] != after["verdict"]:
            self._flag_dependents(item_id, "dismissed" if op.verdict is Verdict.dismissed else "restored")
        self._refresh_root()

    def _move(self, op: Move) -> None:
        item_cls = self.at.item_class(op.collection)
        item_id = self.resolve(op.item_id, "item_id")
        before = self.find(op.collection, item_id)
        if op.after_id is not None and op.before_id is not None:
            raise ValidationFailedError("send after_id or before_id, not both")
        siblings = [
            i for i in self.state[op.collection] if i["parent_id"] == before["parent_id"] and i["id"] != item_id
        ]

        def index_of(anchor: str | None, field: str) -> int:
            anchor = self.resolve(anchor, field)
            for n, sibling in enumerate(siblings):
                if sibling["id"] == anchor:
                    return n
            raise ValidationFailedError(f"{anchor} is not a sibling of {item_id}", field=field, item_id=item_id)

        if op.before_id is not None:
            n = index_of(op.before_id, "before_id")
            low, high = (siblings[n - 1]["position"] if n > 0 else ""), siblings[n]["position"]
        elif op.after_id is not None:
            n = index_of(op.after_id, "after_id")
            low = siblings[n]["position"]
            high = siblings[n + 1]["position"] if n + 1 < len(siblings) else None
        else:
            low, high = "", (siblings[0]["position"] if siblings else None)
        after = self._normalize_item(item_cls, {**before, "position": key_between(low, high)})
        self._replace(op.collection, after)
        self._item_guards(op.collection, before, after)
        self._emit(ItemMoved, collection=op.collection, item_id=item_id, before=before, after=after)
        self._refresh_root()

    def _reparent(self, op: Reparent) -> None:
        item_cls = self.at.item_class(op.collection)
        item_id = self.resolve(op.item_id, "item_id")
        before = self.find(op.collection, item_id)
        parent_id = self.resolve(op.parent_id, "parent_id")
        raw = {**before, "parent_id": parent_id, "position": key_between(self._last_position(op.collection), None)}
        after = self._normalize_item(item_cls, raw)
        self._check_refs(item_cls, op.collection, after, {"parent_id"})
        self._replace(op.collection, after)
        self._item_guards(op.collection, before, after)
        self._emit(ItemReparented, collection=op.collection, item_id=item_id, before=before, after=after)
        self._refresh_root()

    def _update_root(self, op: UpdateRoot) -> None:
        cls = self.at.cls
        patch_raw = self.resolve_deep(op.patch)
        self._check_keys(cls, patch_raw, creating=False)
        before_state = copy.deepcopy(self.state)
        before = self.root_fields()
        merged = apply_patch(before, parse_patch(cls, patch_raw))
        self._check_changes(cls, before, merged)
        after = self._compute_root({**self.state, **merged})
        self.state.update(after)
        self._note_root_refs(before, after)
        self._root_guards(before_state)
        self._emit(RootUpdated, collection=None, item_id=None, before=before, after=after)

    def _transition(self, op: TransitionOp) -> None:
        on_root = op.collection is None and op.item_id is None
        if not on_root and (op.collection is None or op.item_id is None):
            raise ValidationFailedError("a transition names both collection and item_id, or neither (the root)")
        model_cls: type[BaseModel] = self.at.cls if on_root else self.at.item_class(op.collection)
        lifecycle: Lifecycle | None = model_cls.lifecycle  # type: ignore[attr-defined]
        item_id = None if on_root else self.resolve(op.item_id, "item_id")
        before = self.root_fields() if on_root else self.find(op.collection, item_id)
        if lifecycle is None:
            raise TransitionNotAllowedError(f"{model_cls.__name__} has no lifecycle", item_id=item_id)
        current = before[lifecycle.field]
        available = [t.name for t in lifecycle.transitions if not t.from_states or current in t.from_states]
        hint = f"From {current} the available transitions are: {', '.join(available) or 'none'}."
        transition = lifecycle.get(op.name)
        if transition is None or (transition.from_states and current not in transition.from_states):
            raise TransitionNotAllowedError(
                f"transition {op.name} is not allowed from {current}", item_id=item_id, hint=hint
            )
        if transition.roles is not None and self.role not in transition.roles and not self.elevated:
            raise TransitionNotAllowedError(
                f"role {self.role} may not run transition {op.name}",
                item_id=item_id,
                hint=f"{op.name} needs one of: {', '.join(sorted(transition.roles))}.",
            )
        fields_raw = self.resolve_deep(op.fields)
        ordinary = {k: v for k, v in fields_raw.items() if k not in transition.sets}
        self._check_keys(model_cls, ordinary, creating=False)
        merged = apply_patch(before, parse_patch(model_cls, ordinary))
        self._check_changes(model_cls, before, merged)
        # Fields the transition declares in `sets` travel with the state; the model validates them below.
        merged.update(_jsonable({k: v for k, v in fields_raw.items() if k in transition.sets}))
        merged[lifecycle.field] = transition.to
        if on_root:
            before_state = copy.deepcopy(self.state)
            after = self._compute_root({**self.state, **merged})
            self.state.update(after)
            self._note_root_refs(before, after)
            self._root_guards(before_state)
            self._emit(RootTransitioned, collection=None, item_id=None, before=before, after=after, transition=op.name)
            return
        after = self._normalize_item(model_cls, merged)  # type: ignore[arg-type]
        self._check_refs(model_cls, op.collection, after, {k for k in after if after[k] != before.get(k)})  # type: ignore[arg-type]
        self._replace(op.collection, after)
        self._item_guards(op.collection, before, after)
        self._emit(
            ItemTransitioned, collection=op.collection, item_id=item_id, before=before, after=after, transition=op.name
        )
        self._flag_dependents(item_id, "updated")
        self._refresh_root()

    def _delete(self, op: DeleteItem) -> None:
        if self.role not in self.at.domain.owner_roles:
            raise FieldNotWritableError(
                f"role {self.role} may not hard-delete",
                item_id=op.item_id,
                hint="Hard delete is for an owner; use set_verdict with verdict=dismissed to archive instead.",
            )
        item_id = self.resolve(op.item_id, "item_id")
        before = self.find(op.collection, item_id)
        self._apply_ref_policies(item_id, "delete")
        self.state[op.collection] = [i for i in self.state[op.collection] if i["id"] != item_id]
        self._item_guards(op.collection, before, None)
        self._emit(ItemDeleted, collection=op.collection, item_id=item_id, before=before, after=None)
        self._flag_dependents(item_id, "deleted")
        self._refresh_root()

    async def _call_verb(self, op: CallVerb) -> None:
        verb = self.at.verbs.get(op.name)
        if verb is None:
            raise NotFoundError(f"{self.at.name} has no verb {op.name!r}")
        if self.verb is not None:
            raise ValidationFailedError("verbs cannot call verbs")
        item_id = self.resolve(op.item_id, "item_id")
        if verb.collection is None:
            if op.collection is not None or item_id is not None:
                raise ValidationFailedError(f"{op.name} acts on the aggregate itself; send no collection or item_id")
        else:
            if op.collection not in (None, verb.collection) or item_id is None:
                raise ValidationFailedError(f"{op.name} acts on a {verb.collection} item; send its item_id")
            self.find(verb.collection, item_id)
        if verb.roles is not None and self.role not in verb.roles:
            raise FieldNotWritableError(
                f"role {self.role} may not call {op.name}",
                hint=f"{op.name} needs one of: {', '.join(sorted(verb.roles))}.",
            )
        try:
            args = verb.args.model_validate(self.resolve_deep(op.args))
        except ValidationError as exc:
            raise validation_error_from(exc) from exc
        self.verb = verb
        try:
            outcome = verb.handler(Draft(self, verb, verb.collection, item_id), args)
            if inspect.isawaitable(outcome):
                await outcome
        finally:
            self.verb = None

    # --- hooks (R6d, R30b) ----------------------------------------------------------------------

    def _server_set(self, collection: str, item_id: str, updates: dict[str, Any], *, amend: bool) -> None:
        """Apply server-owned updates from a hook. `amend` rewrites the `after` of this request's last frame for
        the item (so a create or update logs one frame that folds to the read); otherwise a new frame is logged."""
        item_cls = self.at.collections[collection]
        before = self.find(collection, item_id)
        after = self._normalize_item(item_cls, {**before, **updates})
        if after == before:
            return
        self._replace(collection, after)
        self._item_guards(collection, before, after)
        if amend:
            for n in range(len(self.frames) - 1, -1, -1):
                frame = self.frames[n]
                if frame.collection == collection and frame.item_id == item_id:
                    self.frames[n] = frame.model_copy(update={"after": copy.deepcopy(after)})
                    return
                if isinstance(frame, AggregateImported):
                    self.frames[n] = frame.model_copy(update={"after": copy.deepcopy(self.state)})
                    return
        self._emit(ItemUpdated, collection=collection, item_id=item_id, before=before, after=after)

    def _initial_item(self, collection: str, item_id: str) -> dict[str, Any] | None:
        return next((i for i in self.initial.get(collection, []) if i["id"] == item_id), None)

    async def run_item_hooks(self) -> None:
        """Run each ItemHook on the items of its collection that this request changed and that still exist."""
        imported = any(isinstance(f, AggregateImported) for f in self.frames)
        # A completion pass wrote only what the hooks' `complete` decided; there is no caller write to check, and
        # re-running on_write would treat the server's own hashes as a caller's edit (finding 5).
        for hook in [] if self.completing else self.at.item_hooks:
            item_cls = self.at.collections[hook.applies_to]
            targets = list(self.changed)
            if imported:
                targets = [(hook.applies_to, i["id"]) for i in self.state.get(hook.applies_to, [])]
            for collection, item_id in targets:
                if collection != hook.applies_to or not self._exists(collection, item_id):
                    continue
                initial = self._initial_item(collection, item_id)
                before = item_cls.model_validate(initial) if initial is not None else None
                after = item_cls.model_validate(self.find(collection, item_id))
                try:
                    updates = await hook.on_write(self.ctx, before, after)
                except GuardFailedError as exc:
                    raise exc.with_guard(hook.name) from None
                if updates:
                    self._server_set(collection, item_id, updates, amend=True)
        self._refresh_root()

    async def complete_pending(self, item_id: str, result: Any) -> None:
        """D13: hand a dependency's outcome to the hooks of the item's collection."""
        self.completing = True
        collection = next((c for c in self.at.collections if self._exists(c, item_id)), None)
        if collection is None:
            raise NotFoundError(f"no item {item_id}", item_id=item_id)
        hooks = [h for h in self.at.item_hooks if h.applies_to == collection]
        if not hooks:
            raise ValidationFailedError(
                f"{collection} items have no completion hook", item_id=item_id, hint="Nothing is pending there."
            )
        item_cls = self.at.collections[collection]
        for hook in hooks:
            try:
                outcome = await hook.complete(self.ctx, item_cls.model_validate(self.find(collection, item_id)), result)
            except GuardFailedError as exc:
                raise exc.with_guard(hook.name) from None
            if outcome.warning:
                self.warnings.append(outcome.warning)
            if outcome.updates:
                self._server_set(collection, item_id, outcome.updates, amend=False)
        self._refresh_root()

    # --- finishing ------------------------------------------------------------------------------

    def finish(self) -> None:
        after = self.aggregate_model()
        if any(g.applies_to == "aggregate" for g in self.at.guards):
            before = self.at.cls.model_validate(self.initial) if self.initial else None
            self._run_guards("aggregate", before, after)

    def result(self, warnings: list[str]) -> MutationResult:
        changed = []
        for collection, key_id in self.changed:
            if collection is None:
                changed.append(ChangedItem(collection=None, id=key_id, item=self.root_fields()))
            else:
                current = next((i for i in self.state[collection] if i["id"] == key_id), None)
                changed.append(ChangedItem(collection=collection, id=key_id, item=copy.deepcopy(current)))
        stale = sorted(
            v.name for v in self.at.views.values() if v.depends_on is None or v.depends_on & self.changed_collections
        )
        return MutationResult(
            aggregate_id=self.aggregate_id,
            version=self.new_version,
            op_id=self.ctx.op_id,
            changed=changed,
            warnings=[*warnings, *self.warnings],
            derived_stale=stale,
            aliases=dict(self.aliases),
        )


def _fingerprint(ctx: OpContext, body: Any) -> str:
    payload = json.dumps({"actor": ctx.principal.actor_id, "body": body}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _touched(at: AggregateType, ops: list[Any], aggregate_id: str) -> list[tuple[str | None, str]]:
    """Items an op list reads-then-writes, for the 409 body. Creates touch nothing; aliases are skipped. An item
    verb may omit `collection` (the verb declares it), so it is resolved here: recording `(None, item_id)` would
    read as the root and make the 409's `current_items` and `touched_items_changed` wrong (finding 7)."""
    touched: dict[tuple[str | None, str], None] = {}
    for op in ops:
        if isinstance(op, CreateItem):
            continue
        if isinstance(op, UpdateRoot) or (isinstance(op, (TransitionOp, CallVerb)) and op.item_id is None):
            touched[(None, aggregate_id)] = None
        elif not op.item_id.startswith("$"):
            collection = op.collection
            if collection is None and isinstance(op, CallVerb) and op.name in at.verbs:
                collection = at.verbs[op.name].collection
            if collection is not None:
                touched[(collection, op.item_id)] = None
    return list(touched)
