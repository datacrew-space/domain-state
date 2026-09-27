"""skillgen: a per-domain agent skill rendered from the Domain and its generated OpenAPI (R33, R34).

Regenerate the golden file after an intended change with `UPDATE_GOLDEN=1 uv run pytest tests/test_skillgen.py`.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from domain_state.skillgen import render_agent_skill
from examples import estimate_domain
from tests import research_domain
from tests.conformance.apps import make_app

GOLDEN = Path(__file__).parent / "golden" / "use-estimating-api.SKILL.md"


def operation_ids(openapi: dict) -> list[str]:
    return [op["operationId"] for ops in openapi["paths"].values() for op in ops.values() if "operationId" in op]


def test_the_estimate_skill_matches_the_checked_in_golden_file():
    rendered = render_agent_skill(estimate_domain.domain)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(rendered)
    assert rendered == GOLDEN.read_text()


@pytest.mark.parametrize("domain", [estimate_domain.domain, research_domain.domain], ids=["estimate", "research"])
def test_every_operation_id_in_the_openapi_is_listed_as_a_tool(domain):
    app, _, _ = make_app(domain)
    openapi = app.openapi()
    skill = render_agent_skill(domain, openapi)
    ids = operation_ids(openapi)
    assert ids
    missing = [op_id for op_id in ids if f"`{op_id}`" not in skill]
    assert not missing


def test_the_skill_is_the_same_whether_the_openapi_is_passed_or_built():
    app, _, _ = make_app(estimate_domain.domain)
    assert render_agent_skill(estimate_domain.domain, app.openapi()) == render_agent_skill(estimate_domain.domain)


def test_frontmatter_names_the_skill_after_the_domain_and_lists_triggers():
    skill = render_agent_skill(research_domain.domain)
    front = skill.split("---")[1]
    assert "name: use-research-api" in front
    assert "Use for:" in front


def test_the_skill_points_at_the_generic_loop_and_carries_no_code_blocks():
    skill = render_agent_skill(research_domain.domain)
    assert "use-domain-state-api" in skill
    assert "```" not in skill


def test_field_classes_lifecycles_verbs_views_and_errors_come_from_the_domain():
    skill = render_agent_skill(research_domain.domain)
    assert "| `locked_by` | guarded | owner |" in skill
    assert "| `origin` | immutable |" in skill
    assert "`submit`: draft -> in_review" in skill
    assert "`publish`: in_review -> published (roles: owner)" in skill
    assert "`lock_section`" in skill and "elevated" in skill
    assert "`progress`" in skill
    for code in ("version_conflict", "version_required", "field_not_writable", "guard_failed"):
        assert f"`{code}`" in skill
    assert "`no_secrets`" in skill and "`at_most_three_sections`" in skill
