"""`domain_state` is the core: it must never import `agent_kit` (contract section 1)."""

from __future__ import annotations

import ast
from pathlib import Path

CORE = Path(__file__).resolve().parents[2] / "src" / "domain_state"


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def test_the_state_core_imports_nothing_from_agent_kit():
    files = sorted(CORE.rglob("*.py"))
    assert files, f"no source found under {CORE}"
    offenders = {
        str(f.relative_to(CORE)): sorted(m for m in _imports(f) if m == "agent_kit" or m.startswith("agent_kit."))
        for f in files
    }
    assert {name: mods for name, mods in offenders.items() if mods} == {}


def test_the_boundary_check_sees_an_import(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("from agent_kit.port import Agent\nimport agent_kit\n", encoding="utf-8")
    assert _imports(bad) == {"agent_kit.port", "agent_kit"}
