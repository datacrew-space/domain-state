"""Plugins import only the port (contract section 1): the turn module and the tool layer stay behind it."""

from __future__ import annotations

import ast
from pathlib import Path

PLUGINS = Path(__file__).resolve().parents[2] / "src" / "agent_kit" / "plugins"
ALLOWED = ("agent_kit.port", "agent_kit.plugins")


def agent_kit_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return {m for m in found if m == "agent_kit" or m.startswith("agent_kit.")}


def test_a_plugin_imports_nothing_from_agent_kit_but_the_port_and_the_registry():
    files = sorted(PLUGINS.glob("*.py"))
    assert len(files) >= 3, f"no plugin source found under {PLUGINS}"
    offenders = {f.name: sorted(m for m in agent_kit_imports(f) if not m.startswith(ALLOWED)) for f in files}
    assert {name: mods for name, mods in offenders.items() if mods} == {}
