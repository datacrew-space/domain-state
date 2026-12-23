"""caller_skill: an app's skill for its callers, the domain skill with a hand-written guide ahead of the tables."""

from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from domain_state.caller_skill import CallerSkill, SkillDriftError, UnknownOperationError
from domain_state.skillgen import render_agent_skill
from examples import estimate_domain
from tests.conformance.apps import make_app

GUIDE = (
    "## How to quote a job\n\n"
    "1. Start with {{op:create_estimate}}.\n"
    "2. Add lines with {{op:create_line_items}} – one per call.\n"
    "3. Read the limits from {{app:getBudget-limits}}.\n\n\n"
)
HAND_WRITTEN = {"operationId": "getBudget-limits", "summary": "Read the budget limits."}
COMMAND = "uv run python -m app.skill"


@pytest.fixture(scope="module")
def served() -> dict[str, Any]:
    app, _, _ = make_app(estimate_domain.domain)
    openapi = app.openapi()
    paths = dict(openapi["paths"])
    paths["/settings/budgets"] = {"parameters": [], "summary": "Budgets", "get": HAND_WRITTEN}
    paths["/"] = {"get": {"operationId": "page"}}
    paths["/auth/login"] = {"get": {"operationId": "sign_in"}}
    return {**openapi, "paths": paths}


@pytest.fixture
def skill(tmp_path: Path, served: dict[str, Any]) -> CallerSkill:
    guide = tmp_path / "caller_guide.md"
    guide.write_text(GUIDE, encoding="utf-8")
    return CallerSkill(
        domain=estimate_domain.domain,
        guide_path=guide,
        skill_path=tmp_path / "skills" / "use-estimating-api" / "SKILL.md",
        served_openapi=lambda: copy.deepcopy(served),
        leave_out=("/auth",),
        command=COMMAND,
    )


def with_guide(skill: CallerSkill, text: str) -> CallerSkill:
    skill.guide_path.write_text(text, encoding="utf-8")
    return skill


def moved(openapi: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    changed = copy.deepcopy(openapi)
    changed["paths"][new] = changed["paths"].pop(old)
    return changed


def test_the_guide_goes_after_the_introduction_and_ahead_of_the_tables(skill):
    text = skill.render()
    generated = render_agent_skill(skill.domain, skill.openapi())
    head, marker, tail = generated.partition("## Aggregate types")
    assert marker
    assert text.startswith(head + "## How to quote a job\n")
    assert text.endswith("per call.\n3. Read the limits from `GET /settings/budgets`.\n\n" + marker + tail)


def test_references_are_replaced_by_the_method_and_path_of_the_operation(skill):
    text = skill.render()
    assert "1. Start with `POST /estimates`." in text
    assert "2. Add lines with `POST /estimates/{aggregate_id}/line_items` – one per call." in text
    assert "{{" not in text


@pytest.mark.parametrize("reference", ["{{op:approve_estimate}}", "{{app:GetBudget}}", "{{app:sign_in}}"])
def test_a_guide_naming_an_operation_the_app_does_not_serve_stops_the_generation(skill, reference):
    name = reference.strip("{}").split(":")[1]
    with pytest.raises(UnknownOperationError, match=name):
        with_guide(skill, f"Call {reference}.\n").render()


def test_a_generated_skill_without_the_heading_is_an_error(skill, monkeypatch):
    monkeypatch.setattr("domain_state.caller_skill.render_agent_skill", lambda domain, openapi: "# no tables\n")
    with pytest.raises(SkillDriftError, match="## Aggregate types"):
        skill.render()


def test_the_root_page_and_the_left_out_prefixes_are_not_in_the_skill(skill):
    assert set(skill.openapi()["paths"]).isdisjoint({"/", "/auth/login"})
    text = skill.render()
    assert "/auth/login" not in text and "`page`" not in text
    assert "| `getBudget-limits` | GET | `/settings/budgets` |" in text


def test_the_root_page_is_left_out_with_no_prefixes(skill, served):
    plain = CallerSkill(skill.domain, skill.guide_path, skill.skill_path, lambda: served)
    paths = plain.openapi()["paths"]
    assert "/" not in paths and "/auth/login" in paths and "/estimates" in paths


def test_a_bare_string_of_prefixes_is_refused(skill, served):
    with pytest.raises(TypeError, match="leave_out"):
        CallerSkill(skill.domain, skill.guide_path, skill.skill_path, lambda: served, leave_out="/auth")


def test_the_openapi_it_is_given_is_not_changed(skill, served):
    given = copy.deepcopy(served)
    skill.render(given)
    assert given == served


def test_write_through_main_then_check_passes(skill, capsys):
    assert skill.main([]) == 0
    written = skill.skill_path.read_bytes()
    assert written == skill.render().encode("utf-8")
    assert b"\r\n" not in written and "–".encode() in written
    assert skill.main(["--check"]) == 0
    assert capsys.readouterr().err == ""


def test_a_crlf_checkout_of_the_committed_skill_is_not_stale(skill):
    skill.write()
    skill.skill_path.write_bytes(skill.skill_path.read_bytes().replace(b"\n", b"\r\n"))
    assert skill.check()


def test_check_fails_and_writes_nothing_when_the_file_is_missing(skill, capsys):
    assert skill.main(["--check"]) == 1
    assert not skill.skill_path.exists()
    err = capsys.readouterr().err
    assert str(skill.skill_path) in err and "missing" in err and f"`{COMMAND}`" in err


def test_a_renamed_route_makes_the_committed_file_stale(skill, served, capsys):
    skill.write()
    renamed = moved(served, "/estimates/{aggregate_id}/line_items", "/estimates/{aggregate_id}/lines")
    assert not skill.check(renamed)
    changed = CallerSkill(
        skill.domain, skill.guide_path, skill.skill_path, lambda: renamed, leave_out=("/auth",), command=COMMAND
    )
    assert changed.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert "stale" in err and f"`{COMMAND}`" in err


def test_the_default_command_is_the_module_that_was_run(skill, served, monkeypatch, capsys):
    main_module = type(sys)("__main__")
    main_module.__spec__ = type("Spec", (), {"name": "app.skill"})()
    monkeypatch.setitem(sys.modules, "__main__", main_module)
    plain = CallerSkill(skill.domain, skill.guide_path, skill.skill_path, lambda: served)
    assert plain.main(["--check"]) == 1
    assert "`python -m app.skill`" in capsys.readouterr().err


def test_importing_the_helper_does_not_load_fastapi():
    code = "import sys, domain_state.caller_skill; assert 'fastapi' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)
