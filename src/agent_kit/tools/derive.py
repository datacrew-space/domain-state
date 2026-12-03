"""Tool definitions derived from the app's served OpenAPI description, for one role (contract section 6).

The description is the single source: a tool is one operation, named by its operation id
(`{domain}_{verb}_{target}`), and its parameters are that operation's path and query parameters and body
properties, flattened into one JSON Schema object. Nothing here restates a field list or a route.

What is left out, so a model is never offered a call or a field it could not use:

- operations the surface does not run: the lock routes, batch (its ops are not typed per field, so the field
  filter could not hold), anything without an aggregate in its path (a credential is bound to one aggregate),
  writes to the collections only the runner writes, and the runner's own verbs;
- operations the role may not call: a verb or a delete whose role list excludes it, and the transitions of a
  transition route that the role may not run;
- the aggregate id (the credential fixes it) and `op_id` (the surface derives it from the run and call id);
- fields the role may not write: a field whose `x-roles` excludes the role, and derived fields.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agent_kit.port import ToolDefinition
from agent_kit.turns.records import SYSTEM_VERBS, TranscriptItem, TurnRun
from domain_state.definition import Domain
from domain_state.fastapi.openapi import EXTENSION

AGGREGATE_ID = "aggregate_id"
SERVER_SET_ARGUMENTS = frozenset({"op_id"})
"""Body fields the surface sets itself."""
OFFERED_OPS = frozenset(
    {
        "get",
        "outline",
        "history",
        "changes",
        "view",
        "get_item",
        "create",
        "update_root",
        "update",
        "set_verdict",
        "move",
        "reparent",
        "transition",
        "verb",
        "delete",
    }
)
FUNCTION_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_COMPONENTS = "#/components/schemas/"
_DEFS = "#/$defs/"


class ToolSurfaceError(Exception):
    """The OpenAPI description cannot be turned into tools: a name no model API accepts, or two arguments that
    share a name. Raised when the tools are derived, so it fails at startup rather than in a turn."""


@dataclass(frozen=True)
class DerivedTool:
    """One tool: what the model is shown, and how a call to it becomes a request to the app's own route."""

    definition: ToolDefinition
    method: str
    path: str
    """The route template, with `{aggregate_id}` and any item id as placeholders."""
    path_arguments: tuple[str, ...]
    query_arguments: tuple[str, ...]
    body_arguments: tuple[str, ...]
    write: bool

    @property
    def arguments(self) -> frozenset[str]:
        return frozenset(self.path_arguments + self.query_arguments + self.body_arguments)


def system_written(domain: Domain) -> dict[str, frozenset[str]]:
    """Per aggregate type name, the collections only the turn runner writes (run records and transcripts)."""
    return {
        at.name: frozenset(name for name, cls in at.collections.items() if issubclass(cls, (TurnRun, TranscriptItem)))
        for at in domain.types.values()
    }


def derive_tools(spec: Mapping[str, Any], role: str, domain: Domain) -> list[DerivedTool]:
    """The tools `role` may be offered, in the order of the description."""
    hidden = system_written(domain)
    components: Mapping[str, Any] = spec.get("components", {}).get("schemas", {})
    tools: list[DerivedTool] = []
    for path, item in spec.get("paths", {}).items():
        for method, operation in item.items():
            tool = _tool(path, method, operation, role, hidden, components)
            if tool is not None:
                tools.append(tool)
    return tools


def _tool(
    path: str,
    method: str,
    operation: Mapping[str, Any],
    role: str,
    hidden: Mapping[str, frozenset[str]],
    components: Mapping[str, Any],
) -> DerivedTool | None:
    ext = operation.get(EXTENSION)
    if ext is None or ext.get("op") not in OFFERED_OPS or f"{{{AGGREGATE_ID}}}" not in path:
        return None
    write = method.lower() != "get"
    if write and ext.get("collection") in hidden.get(ext.get("aggregate", ""), frozenset()):
        return None
    if ext.get("op") == "verb" and ext.get("verb") in SYSTEM_VERBS:
        return None
    roles = ext.get("roles")
    if roles is not None and role not in roles:
        return None

    name: str = operation["operationId"]
    if not FUNCTION_NAME.match(name):
        raise ToolSurfaceError(
            f"operation id {name!r} is not usable as a function name (letters, digits, _ and -, 1-64)"
        )

    properties: dict[str, Any] = {}
    required: list[str] = []
    path_arguments: list[str] = []
    query_arguments: list[str] = []
    body_arguments: list[str] = []

    def add(argument: str, schema: Any, source: str, *, is_required: bool) -> None:
        if argument in properties:
            raise ToolSurfaceError(f"{name}: argument {argument!r} is both a {source} argument and another argument")
        properties[argument] = schema
        if is_required:
            required.append(argument)

    for parameter in operation.get("parameters", []):
        where, argument = parameter["in"], parameter["name"]
        if where not in ("path", "query") or argument == AGGREGATE_ID:
            continue
        schema = dict(parameter.get("schema", {}))
        if parameter.get("description") and "description" not in schema:
            schema["description"] = parameter["description"]
        add(argument, schema, where, is_required=bool(parameter.get("required")))
        (path_arguments if where == "path" else query_arguments).append(argument)

    request = _request_schema(operation, components)
    if request is not None:
        body_required = set(request.get("required", []))
        for argument, schema in request.get("properties", {}).items():
            if argument in SERVER_SET_ARGUMENTS:
                continue
            add(argument, copy.deepcopy(schema), "body", is_required=argument in body_required)
            body_arguments.append(argument)

    if ext.get("op") == "transition":
        allowed = [t for t, who in ext.get("transitions", {}).items() if who == "any" or role in who]
        if not allowed:
            return None
        properties["name"] = {**properties["name"], "enum": allowed}

    parameters: dict[str, Any] = {"type": "object", "properties": properties}
    definitions = _definitions(properties, components)
    _filter_fields(parameters, role)
    if definitions:
        for def_schema in definitions.values():
            _filter_fields(def_schema, role)
        parameters["$defs"] = definitions
    parameters["required"] = [a for a in required if a in properties]
    parameters["additionalProperties"] = False
    _strip_titles(parameters)
    description = operation.get("description") or operation.get("summary") or name
    return DerivedTool(
        definition=ToolDefinition(name=name, description=description, parameters=parameters),
        method=method.upper(),
        path=path,
        path_arguments=tuple(path_arguments),
        query_arguments=tuple(query_arguments),
        body_arguments=tuple(body_arguments),
        write=write,
    )


def _request_schema(operation: Mapping[str, Any], components: Mapping[str, Any]) -> Mapping[str, Any] | None:
    body = operation.get("requestBody")
    if body is None:
        return None
    schema = body.get("content", {}).get("application/json", {}).get("schema", {})
    # An optional body (hard delete) is `anyOf: [<request>, null]`.
    ref = schema.get("$ref") or next((a["$ref"] for a in schema.get("anyOf", []) if "$ref" in a), None)
    if ref is not None:
        schema = components[ref.removeprefix(_COMPONENTS)]
    return schema


def _definitions(properties: Mapping[str, Any], components: Mapping[str, Any]) -> dict[str, Any]:
    """Every component the properties reach, copied under `$defs` with its references rewritten to match."""
    found: dict[str, Any] = {}
    pending = list(_refs(properties))
    while pending:
        ref = pending.pop()
        if ref in found:
            continue
        found[ref] = copy.deepcopy(components[ref])
        pending.extend(_refs(found[ref]))
    for schema in found.values():
        _rewrite_refs(schema)
    for schema in properties.values():
        _rewrite_refs(schema)
        _state_type_beside_ref(schema, found)
    return {name: found[name] for name in sorted(found)}


def _state_type_beside_ref(schema: dict[str, Any], found: Mapping[str, Any]) -> None:
    """Put the referenced schema's own type beside a bare top-level `$ref`: some models send an object argument
    as a JSON string when only the `$ref` describes it. A target with no stated type and no properties gets none."""
    ref = schema.get("$ref")
    if not isinstance(ref, str) or "type" in schema:
        return
    target = found[ref.removeprefix(_DEFS)]
    if "type" in target:
        schema["type"] = target["type"]
    elif "properties" in target:
        schema["type"] = "object"


def _refs(node: Any) -> list[str]:
    out: list[str] = []
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_COMPONENTS):
            out.append(ref.removeprefix(_COMPONENTS))
        for value in node.values():
            out.extend(_refs(value))
    elif isinstance(node, list):
        for value in node:
            out.extend(_refs(value))
    return out


def _rewrite_refs(node: Any) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_COMPONENTS):
            node["$ref"] = _DEFS + ref.removeprefix(_COMPONENTS)
        for value in node.values():
            _rewrite_refs(value)
    elif isinstance(node, list):
        for value in node:
            _rewrite_refs(value)


def _offered(schema: Any, role: str) -> bool:
    """Whether a field with this schema may be shown to `role`: not derived, and its role list names the role."""
    if not isinstance(schema, dict):
        return True
    if schema.get("x-field-class") == "derived":
        return False
    roles = schema.get("x-roles")
    return roles is None or role in roles


def _filter_fields(node: Any, role: str) -> None:
    """Drop, in every object schema under `node`, the properties `role` may not write."""
    if isinstance(node, dict):
        properties = node.get("properties")
        if isinstance(properties, dict):
            for name in [n for n, schema in properties.items() if not _offered(schema, role)]:
                del properties[name]
            if isinstance(node.get("required"), list):
                node["required"] = [n for n in node["required"] if n in properties]
        for key, value in node.items():
            if key != "properties":
                _filter_fields(value, role)
        if isinstance(properties, dict):
            for schema in properties.values():
                _filter_fields(schema, role)
    elif isinstance(node, list):
        for value in node:
            _filter_fields(value, role)


def _strip_titles(node: Any) -> None:
    """Drop the generator's `title` noise from schema nodes (a property *named* title is kept)."""
    if isinstance(node, dict):
        node.pop("title", None)
        for key, value in node.items():
            if key in ("properties", "$defs"):
                for child in value.values():
                    _strip_titles(child)
            else:
                _strip_titles(value)
    elif isinstance(node, list):
        for value in node:
            _strip_titles(value)
