"""The state core names neither the knowledge platform nor our hosts; only the optional extra may."""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "domain_state"
EXTRA = SRC / "mdrag"
FORBIDDEN = re.compile(r"mdrag|datacrew\.space|cubby|bonker", re.IGNORECASE)

# (relative path, substring) pairs that may keep a forbidden term. Keep this empty unless a public
# name (class, function, field, error code, wire value) contains the term: renaming one is a breaking change.
ALLOWLIST: set[tuple[str, str]] = {
    # Names the published extra (`domain-state[mdrag]`) and its import path (`domain_state.mdrag`), both public
    # names that cannot be renamed without a breaking change.
    ("citations.py", "`domain-state[mdrag]` extra (`domain_state.mdrag`)"),
}


def test_core_source_names_no_knowledge_platform_or_host():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if EXTRA in path.parents:
            continue
        rel = path.relative_to(SRC).as_posix()
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FORBIDDEN.search(line) and not any(rel == r and sub in line for r, sub in ALLOWLIST):
                offenders.append(f"{rel}:{no}: {line.strip()}")
    assert not offenders, "core must stay neutral:\n" + "\n".join(offenders)
