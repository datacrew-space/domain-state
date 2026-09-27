"""Black-box audit of OpenAPI documents against the conformance levels (spec section 10)."""

from __future__ import annotations

import copy
import json

import pytest

from domain_state.audit import audit_openapi, main

ENVELOPE = {
    "type": "object",
    "required": ["error"],
    "properties": {
        "error": {
            "type": "object",
            "required": ["code", "message", "retryable"],
            "properties": {"code": {"type": "string"}, "message": {"type": "string"}, "retryable": {"type": "boolean"}},
        }
    },
}


def _json(schema: dict) -> dict:
    return {"content": {"application/json": {"schema": schema}}}


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def _errors(*codes: str) -> dict:
    return {c: {"description": "error", **_json(_ref("ErrorEnvelope"))} for c in codes}


def whole_object_api() -> dict:
    """What bid-buddy looked like: whole-Estimate PUT, index addressing, string errors, no version."""
    estimate = {
        "type": "object",
        "required": ["id", "title", "rooms", "tax", "status", "owner", "total"],
        "properties": {k: {"type": "string"} for k in ("id", "title", "rooms", "tax", "status", "owner", "total")},
    }
    return {
        "openapi": "3.0.3",
        "info": {"title": "estimates", "version": "1"},
        "paths": {
            "/estimates/{estimate_id}": {
                "get": {"responses": {"200": {"description": "ok", **_json(_ref("Estimate"))}}},
                "put": {
                    "requestBody": {"content": {"application/json": {"schema": _ref("Estimate")}}},
                    "responses": {
                        "200": {"description": "ok"},
                        "404": {"description": "nope", **_json({"type": "string"})},
                        "409": {
                            "description": "conflict",
                            **_json({"type": "object", "properties": {"detail": {"type": "string"}}}),
                        },
                    },
                },
                "delete": {"responses": {"204": {"description": "gone"}}},
            },
            "/estimates/{estimate_id}/lines/{index}": {
                "delete": {"responses": {"204": {"description": "gone"}}},
                "patch": {
                    "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
                    "responses": {"200": {"description": "ok"}},
                },
            },
        },
        "components": {"schemas": {"Estimate": estimate}},
    }


def conforming_api() -> dict:
    version = {"name": "If-Match", "in": "header", "required": True, "schema": {"type": "string"}}
    key = {"name": "Idempotency-Key", "in": "header", "required": True, "schema": {"type": "string"}}
    result = {"description": "ok", **_json(_ref("MutationResult"))}
    return {
        "openapi": "3.1.0",
        "info": {"title": "estimates", "version": "1"},
        "security": [{"bearer": []}],
        "paths": {
            "/estimates/{estimate_id}": {
                "get": {"responses": {"200": {"description": "ok", **_json(_ref("Estimate"))}}}
            },
            "/estimates/{estimate_id}/outline": {
                "get": {"responses": {"200": {"description": "ok", **_json(_ref("Outline"))}}}
            },
            "/estimates/{estimate_id}/changes": {
                "get": {"responses": {"200": {"description": "ok", **_json(_ref("Outline"))}}}
            },
            "/estimates/{estimate_id}/history": {
                "get": {"responses": {"200": {"description": "ok", **_json(_ref("Outline"))}}}
            },
            "/estimates/{estimate_id}/ops": {
                "post": {
                    "parameters": [key, version],
                    "requestBody": {"content": {"application/json": {"schema": _ref("OpRequest")}}},
                    "responses": {"200": result, **_errors("404", "409")},
                }
            },
            "/estimates/{estimate_id}/items/{collection}/{item_id}": {
                "patch": {
                    "parameters": [key, version],
                    "requestBody": {"content": {"application/json": {"schema": _ref("ItemPatch")}}},
                    "responses": {"200": result, **_errors("404", "409")},
                },
                "delete": {"parameters": [key, version], "responses": {"200": result, **_errors("404")}},
            },
            "/estimates/{estimate_id}/items/{collection}/{item_id}/archive": {
                "post": {"parameters": [key, version], "responses": {"200": result, **_errors("404")}}
            },
        },
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "schemas": {
                "ErrorEnvelope": ENVELOPE,
                "MutationResult": {"type": "object", "properties": {"version": {"type": "integer"}}},
                "Estimate": {"type": "object", "properties": {"id": {"type": "string"}}},
                "Outline": {"type": "object", "properties": {"version": {"type": "integer"}}},
                "OpRequest": {"type": "object", "properties": {"ops": {"type": "array", "items": {}}}},
                "ItemPatch": {"type": "object", "properties": {"title": {"type": "string"}}},
            },
        },
    }


def rules(report, rule: str) -> list:
    return [f for f in report.findings if f.rule == rule]


def test_a_conforming_api_reaches_the_top_level_with_no_findings():
    report = audit_openapi(conforming_api())
    assert [f for f in report.findings if f.severity != "info"] == []
    assert report.level == "L3"


def test_a_whole_object_put_api_falls_below_l0():
    report = audit_openapi(whole_object_api())
    assert report.level == "below L0"
    assert {f.rule for f in report.by_level["L0"]} >= {"R12", "R15", "R25", "R2", "api-contracts"}


def test_whole_aggregate_put_is_flagged_with_path_and_method_evidence():
    (finding,) = rules(audit_openapi(whole_object_api()), "R12")
    assert finding.evidence == "PUT /estimates/{estimate_id}"
    assert finding.level == "L0"


def test_a_partial_patch_body_is_not_a_whole_object_replace():
    api = conforming_api()
    assert rules(audit_openapi(api), "R12") == []


def test_mutations_without_op_id_are_flagged_and_body_field_counts():
    report = audit_openapi(whole_object_api())
    flagged = {f.evidence for f in rules(report, "R13/R17")}
    assert flagged == {
        "PUT /estimates/{estimate_id}",
        "DELETE /estimates/{estimate_id}",
        "DELETE /estimates/{estimate_id}/lines/{index}",
        "PATCH /estimates/{estimate_id}/lines/{index}",
    }
    api = whole_object_api()
    op = api["paths"]["/estimates/{estimate_id}/lines/{index}"]["patch"]
    op["requestBody"]["content"]["application/json"]["schema"] = {
        "type": "object",
        "properties": {"op_id": {"type": "string"}},
    }
    flagged = {f.evidence for f in rules(audit_openapi(api), "R13/R17")}
    assert "PATCH /estimates/{estimate_id}/lines/{index}" not in flagged


def test_updates_without_a_version_precondition_are_flagged():
    flagged = {f.evidence for f in rules(audit_openapi(whole_object_api()), "R15")}
    assert flagged == {"PUT /estimates/{estimate_id}", "PATCH /estimates/{estimate_id}/lines/{index}"}


def test_missing_success_schema_is_flagged_but_204_delete_is_not():
    flagged = {f.evidence for f in rules(audit_openapi(whole_object_api()), "api-contracts")}
    assert "PUT /estimates/{estimate_id}" in flagged
    assert "PATCH /estimates/{estimate_id}/lines/{index}" in flagged
    assert "DELETE /estimates/{estimate_id}" not in flagged


def test_bare_string_and_detail_errors_are_flagged_and_no_envelope_is_reported():
    findings = rules(audit_openapi(whole_object_api()), "R25")
    text = " ".join(f.message for f in findings)
    assert "bare string" in text and "detail" in text
    assert any("envelope" in f.message for f in findings)


def test_a_fastapi_validation_error_alone_is_not_the_envelope():
    api = conforming_api()
    validation = {"type": "object", "properties": {"detail": {"type": "array", "items": {}}}}
    api["components"]["schemas"]["HTTPValidationError"] = validation
    api["paths"]["/estimates/{estimate_id}/ops"]["post"]["responses"]["422"] = {
        "description": "v",
        **_json(_ref("HTTPValidationError")),
    }
    assert rules(audit_openapi(api), "R25") == []


def test_index_addressed_item_routes_are_flagged():
    (finding,) = [f for f in rules(audit_openapi(whole_object_api()), "R2") if f.evidence.startswith("DELETE")]
    assert finding.evidence == "DELETE /estimates/{estimate_id}/lines/{index}"


def test_item_delete_without_archive_or_dismiss_is_flagged():
    flagged = {f.evidence for f in rules(audit_openapi(whole_object_api()), "R11")}
    assert "DELETE /estimates/{estimate_id}/lines/{index}" in flagged
    assert rules(audit_openapi(conforming_api()), "R11") == []


def test_missing_reads_are_flagged_at_their_levels():
    api = conforming_api()
    for suffix in ("outline", "changes", "history"):
        del api["paths"][f"/estimates/{{estimate_id}}/{suffix}"]
    report = audit_openapi(api)
    assert {f.rule for f in report.findings} >= {"R26", "R20"}
    assert {f.rule for f in report.by_level["L1"]} >= {"R20"}
    assert {f.rule for f in report.by_level["L3"]} >= {"R26"}
    assert report.level == "L0"


def test_no_security_scheme_is_an_l2_finding():
    api = conforming_api()
    del api["components"]["securitySchemes"]
    del api["security"]
    report = audit_openapi(api)
    assert [f.rule for f in report.by_level["L2"]] == ["R22-R24"]
    assert report.level == "L1"


def test_x_domain_state_extension_reports_generated_surface_conformance():
    api = whole_object_api()
    api["x-domain-state"] = {"version": "0.3", "level": "L2"}
    report = audit_openapi(api)
    assert report.generated == {"version": "0.3", "level": "L2"}
    assert any(f.severity == "info" and f.rule == "R33" for f in report.findings)


def test_markdown_report_is_a_table_with_rule_level_and_evidence():
    md = audit_openapi(whole_object_api()).to_markdown()
    assert "| Rule | Level | Severity | Evidence | Fix |" in md
    assert "PUT /estimates/{estimate_id}" in md
    assert "Level reached: below L0" in md


def test_the_audit_does_not_mutate_its_input():
    api = whole_object_api()
    before = copy.deepcopy(api)
    audit_openapi(api)
    assert api == before


def test_cli_reads_a_json_file_and_exits_nonzero_below_the_top(tmp_path, capsys):
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(whole_object_api()))
    assert main([str(path)]) == 1
    assert "Level reached: below L0" in capsys.readouterr().out


@pytest.mark.parametrize("turn_routes", [False, True])
@pytest.mark.parametrize("domain_module", ["examples.estimate_domain", "tests.research_domain"])
def test_the_generated_fastapi_surface_audits_clean(domain_module, turn_routes):
    """The generated app is the reference: the audit must find nothing to fix in it (no false findings)."""
    pytest.importorskip("fastapi")
    import importlib

    from domain_state.fastapi import create_app
    from domain_state.ports import AllowAllAuthorizer
    from domain_state.service import DomainService
    from domain_state.stores.memory import InMemoryStore
    from tests.fastapi.conftest import principal_from_bearer

    domain = importlib.import_module(domain_module).domain

    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    app = create_app(domain, service, principal_from_bearer, turn_routes=turn_routes)
    report = audit_openapi(app.openapi())
    assert [f for f in report.findings if f.severity != "info"] == []
    assert report.level == "L3"
    assert report.generated is not None and report.generated["domain"] == domain.name
