"""MCP is optional: an app that does not enable it never imports the SDK (contract section 6, "MCP endpoint")."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
KIT = SRC / "agent_kit"
SDK = ("mcp", "mcp_types")
EVERYTHING_BUT_MCP = (
    "agent_kit, agent_kit.port, agent_kit.turns, agent_kit.testing, agent_kit.http, agent_kit.tools,"
    " agent_kit.inprocess, agent_kit.instantiate, agent_kit.plugins, agent_kit.plugins.openai_compatible"
)


def _run(code: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    subprocess.run([sys.executable, "-c", code], check=True, env=env, timeout=60)


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def _sdk_imports(path: Path) -> set[str]:
    return {m for m in _imports(path) if m.split(".")[0] in SDK}


def test_the_rest_of_agent_kit_loads_without_the_sdk_being_imported():
    _run(
        f"import sys, importlib;[importlib.import_module(m.strip()) for m in {EVERYTHING_BUT_MCP!r}.split(',')];"
        f"loaded = sorted(m for m in sys.modules if m.split('.')[0] in {SDK!r});assert not loaded, loaded"
    )


def test_the_rest_of_agent_kit_loads_when_the_sdk_is_not_installed():
    _run(
        f"import sys, importlib;sys.modules['mcp'] = None;sys.modules['mcp_types'] = None;"
        f"[importlib.import_module(m.strip()) for m in {EVERYTHING_BUT_MCP!r}.split(',')]"
    )


def test_only_the_mcp_package_imports_the_sdk():
    files = sorted(KIT.rglob("*.py"))
    assert len(files) > 20, f"no source found under {KIT}"
    offenders = {
        str(f.relative_to(KIT)): sorted(_sdk_imports(f))
        for f in files
        if f.relative_to(KIT).parts[0] != "mcp" and _sdk_imports(f)
    }
    assert offenders == {}


def test_nothing_in_agent_kit_imports_the_mcp_package_but_its_own_users():
    importers = [
        str(f.relative_to(KIT))
        for f in sorted(KIT.rglob("*.py"))
        if f.relative_to(KIT).parts[0] != "mcp"
        and any(m == "agent_kit.mcp" or m.startswith("agent_kit.mcp.") for m in _imports(f))
    ]
    assert importers == [], "an app turns MCP on by importing agent_kit.mcp itself"


def test_importing_the_mcp_package_is_what_loads_the_sdk():
    _run("import sys, agent_kit.mcp;assert 'mcp' in sys.modules")
