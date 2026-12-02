"""The instantiate command (issue #48): one command makes an app in an empty directory and refuses anything else."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agent_kit.instantiate import (
    InstantiateError,
    InvalidNameError,
    TargetNotEmptyError,
    instantiate,
    main,
)


def tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_it_writes_the_app_into_a_directory_that_does_not_exist_yet(tmp_path):
    target = tmp_path / "notes-app"
    written = instantiate(target, name="notes")
    files = tree(target)
    assert {"pyproject.toml", "README.md", "app/domain.py", "app/main.py", "tests/test_conformance.py"} <= files
    assert {p.relative_to(target).as_posix() for p in written} == files


def test_it_writes_into_an_existing_empty_directory(tmp_path):
    target = tmp_path / "empty"
    target.mkdir()
    instantiate(target, name="notes")
    assert "app/domain.py" in tree(target)


def test_the_name_replaces_every_placeholder(tmp_path):
    instantiate(tmp_path / "a", name="field_notes")
    for path in (tmp_path / "a").rglob("*"):
        if path.is_file():
            assert "__APP_" not in path.read_text(encoding="utf-8"), path
    domain = (tmp_path / "a" / "app" / "domain.py").read_text(encoding="utf-8")
    assert 'DOMAIN_NAME = "field_notes"' in domain
    assert 'name = "field-notes"' in (tmp_path / "a" / "pyproject.toml").read_text(encoding="utf-8")


def test_a_directory_with_a_file_in_it_is_refused_and_left_as_it_was(tmp_path):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "keep.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(TargetNotEmptyError):
        instantiate(target, name="notes")
    assert tree(target) == {"keep.txt"}
    assert (target / "keep.txt").read_text(encoding="utf-8") == "mine"


def test_a_directory_holding_only_a_hidden_entry_is_still_not_empty(tmp_path):
    target = tmp_path / "git-only"
    (target / ".git").mkdir(parents=True)
    with pytest.raises(TargetNotEmptyError):
        instantiate(target, name="notes")
    assert not (target / "app").exists()


def test_a_path_that_is_a_file_is_refused(tmp_path):
    target = tmp_path / "a-file"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(TargetNotEmptyError):
        instantiate(target, name="notes")


@pytest.mark.parametrize("name", ["", "Notes", "1notes", "my-notes", "a b", "notes/..", "x" * 60, "a"])
def test_a_bad_name_is_refused_before_anything_is_written(tmp_path, name):
    target = tmp_path / "t"
    with pytest.raises(InvalidNameError):
        instantiate(target, name=name)
    assert not target.exists()


def test_the_domain_state_requirement_is_set_by_the_caller(tmp_path):
    instantiate(tmp_path / "a", name="notes", domain_state="domain-state[fastapi,agent-kit] @ file:///wheels/x.whl")
    assert "file:///wheels/x.whl" in (tmp_path / "a" / "pyproject.toml").read_text(encoding="utf-8")


def test_a_requirement_that_would_break_the_toml_is_refused(tmp_path):
    with pytest.raises(InvalidNameError):
        instantiate(tmp_path / "a", name="notes", domain_state='x"\n[evil]')
    assert not (tmp_path / "a").exists()


def test_the_command_line_instantiates_and_exits_zero(tmp_path):
    target = tmp_path / "cli"
    assert main([str(target), "--name", "notes"]) == 0
    assert "app/domain.py" in tree(target)


def test_the_command_line_exits_nonzero_for_a_busy_directory_and_says_why(tmp_path, capsys):
    target = tmp_path / "busy"
    target.mkdir()
    (target / "x").write_text("x", encoding="utf-8")
    assert main([str(target), "--name", "notes"]) == 2
    assert "not empty" in capsys.readouterr().err


def test_the_command_line_defaults_the_name_to_the_directory_name(tmp_path):
    target = tmp_path / "field-notes"
    assert main([str(target)]) == 0
    assert 'DOMAIN_NAME = "field_notes"' in (target / "app" / "domain.py").read_text(encoding="utf-8")


def test_python_dash_m_runs_it(tmp_path):
    target = tmp_path / "m"
    done = subprocess.run(
        [sys.executable, "-m", "agent_kit.instantiate", str(target), "--name", "notes"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "app/domain.py" in tree(target)


class DiskFailure(OSError):
    """Raised by the patched writer, standing in for a full disk or a revoked permission."""


def fail_on_write(monkeypatch, number: int) -> None:
    real = Path.write_text
    calls = {"count": 0}

    def write_text(self, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == number:
            raise DiskFailure("no space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)


def test_a_write_that_fails_midway_leaves_no_directory_it_created(tmp_path, monkeypatch):
    sibling = tmp_path / "other.txt"
    sibling.write_text("mine", encoding="utf-8")
    fail_on_write(monkeypatch, 7)
    with pytest.raises(InstantiateError):
        instantiate(tmp_path / "new" / "app", name="notes")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other.txt"]
    assert sibling.read_text(encoding="utf-8") == "mine"


def test_a_write_that_fails_midway_leaves_a_directory_that_was_empty_still_empty(tmp_path, monkeypatch):
    target = tmp_path / "empty"
    target.mkdir()
    fail_on_write(monkeypatch, 12)
    with pytest.raises(InstantiateError):
        instantiate(target, name="notes")
    assert target.is_dir()
    assert list(target.iterdir()) == []


def test_a_write_that_fails_at_once_is_reported_as_a_command_error(tmp_path, monkeypatch, capsys):
    fail_on_write(monkeypatch, 1)
    assert main([str(tmp_path / "app"), "--name", "notes"]) == 2
    assert "no space left on device" in capsys.readouterr().err
    assert not (tmp_path / "app").exists()
