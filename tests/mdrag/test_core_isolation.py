"""The core package imports nothing from the mdrag extra, and installing without it still imports."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
CORE = SRC / "domain_state"


def test_importing_the_core_does_not_load_the_extra_or_its_http_client():
    code = (
        "import sys, domain_state, domain_state.citations, domain_state.service;"
        "bad = [m for m in sys.modules if m == 'domain_state.mdrag' or m.startswith('domain_state.mdrag.')];"
        "assert not bad, bad;"
        "assert 'httpx' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True, env={"PYTHONPATH": str(SRC)})


def _imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.append(module)
            names += [f"{module}.{a.name}" for a in node.names]
    return names


def test_no_core_module_imports_the_extra_at_any_depth():
    offenders = [
        str(p.relative_to(CORE))
        for p in CORE.rglob("*.py")
        if "mdrag" not in p.relative_to(CORE).parts[:1]
        and any(n == "domain_state.mdrag" or n.startswith("domain_state.mdrag.") for n in _imports(p))
    ]
    assert offenders == []
