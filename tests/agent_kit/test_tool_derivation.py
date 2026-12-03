"""Tool definitions derived from the served OpenAPI description, per role (issue #44, contract section 6)."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from fastapi import Header

from agent_kit.port import ToolDefinition
from agent_kit.tools import ToolSurfaceError, derive_tools
from domain_state.fastapi import create_app
from domain_state.fields import FieldClass, may_write, spec_of
from domain_state.patch import creatable_field_names, writable_field_names
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind, Principal
from tests.agent_kit.turn_domain import Note, domain

AGENT_ROLE = "agent:author"
FUNCTION_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


async def _anyone(authorization: str | None = Header(None)) -> Principal:
    return Principal(actor_id="u", actor_kind=ActorKind.human, role="owner")


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    return create_app(domain, service, _anyone).openapi()


def names(tools: list[Any]) -> set[str]:
    return {t.definition.name for t in tools}


def tool(tools: list[Any], name: str) -> ToolDefinition:
    return next(t.definition for t in tools if t.definition.name == name)


def defs_of(definition: ToolDefinition) -> dict[str, Any]:
    return definition.parameters.get("$defs", {})


def properties_of(definition: ToolDefinition, field: str) -> dict[str, Any]:
    """The properties of the object schema a tool's `field` argument points at."""
    schema = definition.parameters["properties"][field]
    ref = schema.get("$ref")
    if ref is not None:
        schema = defs_of(definition)[ref.rsplit("/", 1)[-1]]
    return schema["properties"]


def test_names_are_the_operation_ids_and_are_valid_function_names(spec):
    ids = {op["operationId"] for item in spec["paths"].values() for op in item.values()}
    for role in ("owner", "editor", AGENT_ROLE):
        tools = derive_tools(spec, role, domain)
        assert tools, role
        assert names(tools) <= ids
        assert all(FUNCTION_NAME.match(n) for n in names(tools))
        assert len(names(tools)) == len(tools), "two tools share a name"


def test_the_agent_role_is_offered_reads_and_the_writes_it_may_make(spec):
    assert names(derive_tools(spec, AGENT_ROLE, domain)) == {
        "chat_get_room",
        "chat_outline_room",
        "chat_history_room",
        "chat_changes_room",
        "chat_update_room",
        "chat_get_notes",
        "chat_create_notes",
        "chat_update_notes",
        "chat_set_verdict_notes",
        "chat_move_notes",
        "chat_transition_notes",
        "chat_get_runs",
        "chat_get_transcript",
    }


def test_an_owner_is_also_offered_the_owner_only_operations(spec):
    owner = names(derive_tools(spec, "owner", domain))
    agent = names(derive_tools(spec, AGENT_ROLE, domain))
    assert owner - agent == {"chat_delete_notes", "chat_clear_notes_room"}


@pytest.mark.parametrize("role", ["owner", "editor", AGENT_ROLE])
def test_nothing_is_offered_that_writes_a_system_collection_or_runs_outside_the_one_aggregate(spec, role):
    offered = names(derive_tools(spec, role, domain))
    forbidden = {
        "chat_create_room",  # no aggregate id in the path: a credential is bound to one aggregate
        "chat_batch_room",  # its ops are not typed per field, so the field filter could not hold
        "chat_start_turn_run_room",
        "chat_append_transcript_room",
        "chat_create_runs",
        "chat_update_runs",
        "chat_transition_runs",
        "chat_finish_turn_run_runs",
        "chat_set_verdict_runs",
        "chat_move_runs",
        "chat_delete_runs",
        "chat_create_transcript",
        "chat_update_transcript",
        "chat_delete_transcript",
    }
    assert offered & forbidden == set()


def test_the_aggregate_id_and_the_op_id_are_never_parameters(spec):
    for role in ("owner", AGENT_ROLE):
        for t in derive_tools(spec, role, domain):
            props = t.definition.parameters["properties"]
            assert "aggregate_id" not in props, t.definition.name
            assert "op_id" not in props, t.definition.name
            assert "Idempotency-Key" not in props, t.definition.name
            assert "authorization" not in props, t.definition.name


def test_path_and_query_parameters_become_arguments(spec):
    tools = derive_tools(spec, AGENT_ROLE, domain)
    update = tool(tools, "chat_update_notes").parameters
    assert {"item_id", "patch", "base_version"} <= set(update["properties"])
    assert "item_id" in update["required"]
    assert "patch" in update["required"]
    changes = tool(tools, "chat_changes_room").parameters
    assert changes["required"] == ["since_version"]


def test_a_field_the_role_may_not_write_is_never_offered(spec):
    agent = derive_tools(spec, AGENT_ROLE, domain)
    owner = derive_tools(spec, "owner", domain)
    for tools, may_pin in ((agent, False), (owner, True)):
        create = properties_of(tool(tools, "chat_create_notes"), "data")
        patch = properties_of(tool(tools, "chat_update_notes"), "patch")
        assert ("pinned" in create) is may_pin
        assert ("pinned" in patch) is may_pin
    # and not smuggled in through the shared definitions either
    blob = json.dumps([t.definition.parameters for t in agent])
    assert '"pinned"' not in blob


def test_server_set_fields_are_never_offered(spec):
    for role in ("owner", AGENT_ROLE):
        tools = derive_tools(spec, role, domain)
        create = properties_of(tool(tools, "chat_create_notes"), "data")
        patch = properties_of(tool(tools, "chat_update_notes"), "patch")
        for server_set in ("word_count", "id", "verdict", "position", "schema_version", "status"):
            assert server_set not in create, server_set
            assert server_set not in patch, server_set
        assert "kind" in create, "an immutable field the caller declares at create stays offered there"
        assert "kind" not in patch


def test_a_transition_lists_only_the_names_the_role_may_run(spec):
    def transitions(role: str) -> list[str]:
        return tool(derive_tools(spec, role, domain), "chat_transition_notes").parameters["properties"]["name"]["enum"]

    assert transitions("owner") == ["publish", "retract"]
    assert transitions(AGENT_ROLE) == ["retract"]


def test_definitions_are_deterministic(spec):
    first = [t.definition.model_dump_json() for t in derive_tools(spec, AGENT_ROLE, domain)]
    second = [t.definition.model_dump_json() for t in derive_tools(spec, AGENT_ROLE, domain)]
    assert first == second


def test_every_parameter_schema_is_self_contained(spec):
    """No `#/components/...` reference survives: a model gets the definition alone."""
    for t in derive_tools(spec, "owner", domain):
        text = json.dumps(t.definition.parameters)
        assert "#/components" not in text, t.definition.name
        for ref in re.findall(r'"\$ref": "#/\$defs/([^"]+)"', text):
            assert ref in defs_of(t.definition), (t.definition.name, ref)


def test_a_name_that_is_not_a_function_name_fails_when_the_tools_are_derived(spec):
    broken = json.loads(json.dumps(spec))
    broken["paths"]["/rooms/{aggregate_id}"]["get"]["operationId"] = "x" * 80
    with pytest.raises(ToolSurfaceError, match="function name"):
        derive_tools(broken, AGENT_ROLE, domain)


def test_an_argument_that_collides_with_a_path_parameter_fails_when_the_tools_are_derived(spec):
    broken = json.loads(json.dumps(spec))
    request = broken["components"]["schemas"]["ChatUpdateNotesRequest"]
    request["properties"]["item_id"] = {"type": "string"}
    with pytest.raises(ToolSurfaceError, match="item_id"):
        derive_tools(broken, AGENT_ROLE, domain)


# --- the drift test: the generated definitions against the description filtered separately ---------------------


def _expected_arguments(spec: dict[str, Any], operation: dict[str, Any]) -> set[str]:
    """Every argument the filtered description allows for one operation, read straight from the description."""
    out: set[str] = set()
    for parameter in operation.get("parameters", []):
        if parameter["in"] in ("path", "query") and parameter["name"] != "aggregate_id":
            out.add(parameter["name"])
    body = operation.get("requestBody")
    if body is not None:
        schema = body["content"]["application/json"]["schema"]
        ref = schema.get("$ref") or next(a["$ref"] for a in schema["anyOf"] if "$ref" in a)
        out |= set(spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]["properties"]) - {"op_id"}
    return out


@pytest.mark.parametrize("role", ["owner", "editor", AGENT_ROLE])
def test_drift_every_generated_tool_matches_the_description_it_came_from(spec, role):
    operations = {op["operationId"]: op for item in spec["paths"].values() for op in item.values()}
    for t in derive_tools(spec, role, domain):
        operation = operations[t.definition.name]
        assert set(t.definition.parameters["properties"]) == _expected_arguments(spec, operation), t.definition.name
        assert t.definition.description, t.definition.name


@pytest.mark.parametrize("role", ["owner", "editor", AGENT_ROLE])
def test_drift_offered_fields_are_exactly_the_ones_the_model_lets_the_role_write(spec, role):
    tools = derive_tools(spec, role, domain)

    def permitted(names_: list[str]) -> set[str]:
        return {n for n in names_ if may_write(spec_of(Note.model_fields[n]), role)}

    create = set(properties_of(tool(tools, "chat_create_notes"), "data"))
    patch = set(properties_of(tool(tools, "chat_update_notes"), "patch"))
    creatable = creatable_field_names(Note)
    immutable = {n for n in creatable if spec_of(Note.model_fields[n]).field_class is FieldClass.immutable}
    assert create == permitted(creatable) | immutable
    assert patch == permitted(writable_field_names(Note))


def _own_type(target: dict[str, Any]) -> str | None:
    if "type" in target:
        return target["type"]
    return "object" if "properties" in target else None


@pytest.mark.parametrize("role", ["owner", "editor", AGENT_ROLE])
def test_a_top_level_ref_argument_states_the_type_of_what_it_points_at(spec, role):
    """Without a type beside the `$ref`, some models send an object argument as a JSON string (issue #76)."""
    seen_object = False
    for derived in derive_tools(spec, role, domain):
        definition = derived.definition
        for argument, schema in definition.parameters["properties"].items():
            ref = schema.get("$ref")
            if ref is None:
                continue
            expected = _own_type(defs_of(definition)[ref.rsplit("/", 1)[-1]])
            assert schema.get("type") == expected, f"{definition.name}.{argument}"
            seen_object = seen_object or expected == "object"
    assert seen_object
