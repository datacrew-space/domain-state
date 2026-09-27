"""Render a per-domain agent skill (SKILL.md) from a `Domain` and its generated OpenAPI (R33, R34).

The skill names what is specific to one domain: aggregate types and collections, one tool per operation id
with its concurrency class, field classes that are not plain open content, lifecycles, verbs, guards, views and
the error codes to expect. The loop itself (orient, act, carry the version, rebase on 409) lives in the generic
`use-domain-state-api` skill, which this one points at. Field lists stay in the OpenAPI schemas (R34): the skill
lists only the fields an agent must treat differently.

The OpenAPI is built with the FastAPI adapter when not passed, so the tool names are the router's operation ids.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from domain_state.definition import AggregateType, Domain
from domain_state.errors import DomainError
from domain_state.fields import FieldClass, spec_of
from domain_state.model import AGGREGATE_SYSTEM_FIELDS, ITEM_SYSTEM_FIELDS, Item
from domain_state.types import ErrorCode

GENERIC_SKILL = "use-domain-state-api"
EXTENSION = "x-domain-state"
METHODS = ("get", "post", "put", "patch", "delete")

WHAT_TO_DO: dict[ErrorCode, str] = {
    ErrorCode.validation_failed: "The request shape is wrong; fix the named `field` and resend.",
    ErrorCode.field_not_writable: "Your role may not change that field or call that op; ask a human or open a "
    "decision request.",
    ErrorCode.version_required: "A strict op was sent without `base_version`; resend with the version you hold.",
    ErrorCode.version_conflict: "Someone wrote first; rebase on the embedded `current_items`, or retry at "
    "`current_version` when `touched_items_changed` is false.",
    ErrorCode.not_found: "No such aggregate or item for you (another scope's data is also not found).",
    ErrorCode.transition_not_allowed: "The item is not in a state that transition starts from, or your role may "
    "not run it.",
    ErrorCode.idempotency_mismatch: "That `op_id` was used for a different request; use a new one.",
    ErrorCode.turn_in_progress: "Another turn holds the aggregate; retry after it ends.",
    ErrorCode.dependency_unavailable: "A service the op needs is down; retry later.",
    ErrorCode.guard_failed: "A domain guard refused the change (`guard` names it); change the content, not the call.",
    ErrorCode.ref_broken: "A reference points at a missing item, or removing an item would break one.",
}


def _statuses() -> dict[str, tuple[int, bool]]:
    found: dict[str, tuple[int, bool]] = {}
    stack = list(DomainError.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        code = getattr(cls, "code", None)
        if isinstance(code, ErrorCode) and code.value not in found:
            found[code.value] = (cls.http_status, cls.retryable)
    return found


def _build_openapi(domain: Domain) -> dict[str, Any]:
    try:
        from fastapi import FastAPI
    except ImportError as exc:
        raise ImportError("render_agent_skill needs the OpenAPI: pass it, or install domain-state[fastapi]") from exc
    from domain_state.fastapi import build_router, domain_openapi, install_error_handlers
    from domain_state.ports import AllowAllAuthorizer
    from domain_state.service import DomainService
    from domain_state.stores.memory import InMemoryStore
    from domain_state.types import Principal

    async def no_principal() -> Principal:  # never called: the app is only asked for its schema
        raise RuntimeError("skillgen's app serves no requests")

    app = FastAPI(title=domain.name)
    app.include_router(build_router(domain, DomainService(domain, InMemoryStore(), AllowAllAuthorizer()), no_principal))
    install_error_handlers(app)
    return domain_openapi(app, domain)


def _article(noun: str) -> str:
    return "an" if noun[:1].lower() in "aeiou" else "a"


def _code(value: str) -> str:
    return f"`{value}`"


def _roles(roles: Any) -> str:
    if roles is None or roles == "any":
        return "any writer"
    return ", ".join(sorted(roles))


def _cell(text: str | None) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ").strip()


def _operations(openapi: dict[str, Any]) -> list[dict[str, Any]]:
    ops = []
    for path, methods in openapi.get("paths", {}).items():
        for method, op in methods.items():
            if method in METHODS and isinstance(op, dict) and op.get("operationId"):
                ops.append({"path": path, "method": method.upper(), **op})
    return ops


def _op_row(op: dict[str, Any]) -> str:
    ext = op.get(EXTENSION) or {}
    concurrency = ext.get("concurrency", "read" if op["method"] == "GET" else "undeclared")
    if "transitions" in ext:
        roles = "; ".join(f"{name}: {_roles(r)}" for name, r in ext["transitions"].items())
    elif op["method"] == "GET":
        roles = "readers"
    else:
        roles = _roles(ext.get("roles"))
    return (
        f"| {_code(op['operationId'])} | {op['method']} | {_code(op['path'])} | {concurrency} | {_cell(roles)} "
        f"| {_cell(op.get('summary'))} |"
    )


OP_HEADER = ["| Tool (operation id) | Method | Path | Concurrency | Roles | Does |", "|---|---|---|---|---|---|"]


def _field_rows(model: type[BaseModel], system: dict[str, str], lifecycle_field: str | None) -> list[str]:
    rows = []
    set_by: dict[str, list[str]] = {}
    lifecycle = getattr(model, "lifecycle", None)
    if lifecycle is not None:
        for t in lifecycle.transitions:
            for name in sorted(t.sets):
                set_by.setdefault(name, []).append(t.name)
    for name, info in model.model_fields.items():
        if name in system:
            continue
        spec = spec_of(info)
        notes = []
        if spec.ref is not None:
            notes.append(f"refers to a `{spec.ref}` item (on archive: {spec.on_archive}, on delete: {spec.on_delete})")
        if name in set_by:
            notes.append("set by transition " + ", ".join(_code(t) for t in set_by[name]))
        if name == lifecycle_field:
            rows.append(f"| `{name}` | lifecycle | nobody directly | changes only through a transition or verb |")
        elif spec.field_class is FieldClass.guarded:
            rows.append(f"| `{name}` | guarded | {_roles(spec.roles)} | {'; '.join(notes)} |")
        elif spec.field_class is FieldClass.derived:
            rows.append(f"| `{name}` | derived | nobody | {'; '.join(['computed by the server', *notes])} |")
        elif spec.field_class is FieldClass.immutable:
            rows.append(f"| `{name}` | immutable | set at create | {'; '.join(notes)} |")
        elif spec.roles is not None or notes:
            rows.append(f"| `{name}` | open | {_roles(spec.roles)} | {'; '.join(notes)} |")
    return rows


def _lifecycle_lines(model: type[BaseModel]) -> list[str]:
    lifecycle = getattr(model, "lifecycle", None)
    if lifecycle is None:
        return []
    lines = [f"`{lifecycle.field}` starts as `{lifecycle.initial}`; states: {', '.join(sorted(lifecycle.states))}."]
    for t in lifecycle.transitions:
        line = f"- `{t.name}`: {', '.join(t.from_states) or 'any'} -> {t.to}"
        if t.roles is not None:
            line += f" (roles: {', '.join(sorted(t.roles))})"
        if t.sets:
            line += f"; sets {', '.join(_code(s) for s in sorted(t.sets))} in the same op"
        lines.append(line)
    return lines


def _aggregate_section(at: AggregateType, ops: list[dict[str, Any]]) -> list[str]:
    mine = [op for op in ops if (op.get(EXTENSION) or {}).get("aggregate") == at.name]
    out = [f"## `{at.name}`", ""]
    doc = (at.cls.__dict__.get("__doc__") or "").strip()
    if doc:
        out += [doc.splitlines()[0], ""]
    targets: list[tuple[str, str | None]] = [("Aggregate-level operations", None)]
    targets += [(f"Collection `{c}` operations", c) for c in at.collections]
    for title, collection in targets:
        rows = [op for op in mine if (op.get(EXTENSION) or {}).get("collection") == collection]
        if rows:
            out += [f"### {title}", "", *OP_HEADER, *(_op_row(op) for op in rows), ""]

    models: list[tuple[str, type[BaseModel], dict[str, str]]] = [(f"`{at.name}` root", at.cls, AGGREGATE_SYSTEM_FIELDS)]
    models += [(f"`{c}` item ({cls.__name__})", cls, ITEM_SYSTEM_FIELDS) for c, cls in at.collections.items()]
    out += ["### Fields that are not plain open content", ""]
    out += [
        "Every field not listed here is open to every writer; the create and patch schemas in the OpenAPI list them.",
        "",
    ]
    for label, model, system in models:
        lifecycle = getattr(model, "lifecycle", None)
        rows = _field_rows(model, system, lifecycle.field if lifecycle is not None else None)
        nesting = ""
        if isinstance(model, type) and issubclass(model, Item) and model.parent_collection is not None:
            nesting = f" Nests under a `{model.parent_collection}` item (`parent_id`; change it with reparent)."
        if rows:
            out += [f"{label}.{nesting}", "", "| Field | Class | Writable by | Notes |", "|---|---|---|---|", *rows, ""]
        elif nesting:
            out += [f"{label}.{nesting}", ""]

    lifecycles = [(f"`{at.name}` root", at.cls)] + [(f"`{c}` items", cls) for c, cls in at.collections.items()]
    lifecycle_blocks = [(label, _lifecycle_lines(model)) for label, model in lifecycles]
    if any(lines for _, lines in lifecycle_blocks):
        out += ["### Lifecycles", ""]
        for label, lines in lifecycle_blocks:
            if lines:
                out += [f"{label}: {lines[0]}", "", *lines[1:], ""]

    if at.verbs:
        out += [
            "### Verbs",
            "",
            "A verb sets its fields together in one op; call it instead of patching them one by one.",
            "",
        ]
        for verb in at.verbs.values():
            target = f"on a `{verb.collection}` item" if verb.collection else f"on the `{at.name}`"
            tool = next((op["operationId"] for op in mine if (op.get(EXTENSION) or {}).get("verb") == verb.name), None)
            args = ", ".join(_code(a) for a in verb.args.model_fields) or "none"
            facts = [
                f"tool {_code(tool)}" if tool else "no route",
                verb.concurrency.value,
                f"roles: {_roles(verb.roles)}",
            ]
            if verb.elevated:
                facts.append("elevated: may write guarded fields for its roles")
            out.append(f"- `{verb.name}` {target} ({', '.join(facts)}; args: {args}): {_cell(verb.description)}")
        out.append("")

    if at.guards or at.item_hooks:
        out += ["### Guards", "", "A refusal is `guard_failed` naming the guard; guards check, they never rewrite.", ""]
        out += [f"- `{g.name}` on {_code(g.applies_to)}" for g in at.guards]
        out += [
            f"- `{h.name}` on {_code(h.applies_to)} (checked hook; may set server-owned fields)" for h in at.item_hooks
        ]
        out.append("")

    if at.views:
        stale_note = "Computed on read; never write them. Re-read one when a response lists it in `derived_stale`."
        out += ["### Derived views", "", stale_note, ""]
        for view in at.views.values():
            tool = next((op["operationId"] for op in mine if (op.get(EXTENSION) or {}).get("view") == view.name), None)
            deps = ", ".join(sorted(view.depends_on)) if view.depends_on is not None else "any change"
            out.append(f"- `{view.name}` (tool {_code(tool) if tool else 'none'}): stale after changes to {deps}")
        out.append("")
    return out


def render_agent_skill(domain: Domain, openapi: dict[str, Any] | None = None) -> str:
    """The SKILL.md for an agent using `domain`'s conforming API. Deterministic for a given domain and OpenAPI."""
    if openapi is None:
        openapi = _build_openapi(domain)
    ops = _operations(openapi)
    types = list(domain.types.values())
    type_names = ", ".join(at.name for at in types)
    first = types[0] if types else None
    triggers = [f'"work on {_article(at.name)} {at.name}"' for at in types]
    triggers += [f'"edit {c}"' for at in types for c in at.collections]
    triggers += [f'"{domain.name} API error"', f'"which {domain.name} fields can I write"']
    name = f"use-{domain.name.replace('_', '-')}-api"

    out = [
        "---",
        f"name: {name}",
        "description: >",
        f"  Read and write {domain.name} domain state ({type_names}) through its conforming API, one",
        "  generated tool per operation id. Lists tools, concurrency classes, guarded and derived",
        f"  fields, lifecycles, verbs and views. Use for: {', '.join(triggers)}.",
        "metadata:",
        "  generated_by: domain_state.skillgen",
        "---",
        "",
        f"# {name}",
        "",
        f"Generated from the `{domain.name}` domain definition and its OpenAPI. Regenerate it; do not edit it.",
        "",
        (
            f"For the loop (read the outline, one operation per change, `op_id` on every mutation, carry the "
            f"returned `version` as `base_version`, rebase on 409) follow the generic `{GENERIC_SKILL}` skill. This "
            f"file lists only what is specific to `{domain.name}`."
        ),
        "",
        (
            f"Roles: {', '.join(_code(r) for r in sorted(domain.roles))}. Hard delete: "
            f"{', '.join(_code(r) for r in sorted(domain.owner_roles))} only; otherwise dismiss with a verdict."
        ),
        "",
        "## Aggregate types",
        "",
        "| Type | Path | Collections | Lifecycle |",
        "|---|---|---|---|",
    ]
    for at in types:
        collections = ", ".join(
            _code(c) + (f" (in `{cls.parent_collection}`)" if cls.parent_collection else "")
            for c, cls in at.collections.items()
        )
        lifecycle = "yes" if at.cls.lifecycle is not None else "none"
        out.append(f"| `{at.name}` | `/{at.path}` | {collections or 'none'} | {lifecycle} |")
    out += [
        "",
        "Every mutation takes `op_id`. A `strict` op also needs `base_version` (else 428 `version_required`); a "
        "`commutative` op applies on a stale version and says so in `warnings`. Start from the outline tool"
        + (f" (`{domain.name}_outline_{first.name}`)" if first is not None else "")
        + ".",
        "",
    ]
    for at in types:
        out += _aggregate_section(at, ops)

    known = {op["operationId"] for op in ops if (op.get(EXTENSION) or {}).get("aggregate") in domain.types}
    others = [op for op in ops if op["operationId"] not in known]
    if others:
        out += ["## Other operations", "", *OP_HEADER, *(_op_row(op) for op in others), ""]

    out += ["## System fields", "", "Server-owned on every item; they are not in any patch schema.", ""]
    out += [f"- `{k}`: {v}" for k, v in ITEM_SYSTEM_FIELDS.items()]
    out += [
        "",
        "## Errors to expect",
        "",
        "Every error is `{error: {code, message, hint, retryable, ...}}`. Follow `hint`; retry only when `retryable`.",
        "",
        "| Code | HTTP | Retryable | What to do |",
        "|---|---|---|---|",
    ]
    statuses = _statuses()
    for code in ErrorCode:
        status, retryable = statuses.get(code.value, (0, False))
        out.append(f"| `{code.value}` | {status or '?'} | {'yes' if retryable else 'no'} | {WHAT_TO_DO[code]} |")
    return "\n".join(out) + "\n"
