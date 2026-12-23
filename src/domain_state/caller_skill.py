"""An app's skill for the agents that call it: the domain skill with a hand-written guide ahead of the tables.

`skillgen` renders what the domain and the OpenAPI say. An app adds a guide (what to call, in what order) that
names its routes by operation id, so a route that is renamed or removed stops the generation instead of leaving
the committed skill wrong, and a moved one makes it stale:

- `{{op:name}}` is the operation `<domain>_<name>`, a route the router generated;
- `{{app:id}}` is the whole operation id of a route the app wrote by hand.

Both become "`METHOD /path`". An app's `skill.py` is then:

    SKILL = CallerSkill(domain, guide_path=..., skill_path=..., served_openapi=..., leave_out=("/auth",))

    if __name__ == "__main__":
        raise SystemExit(SKILL.main())

`python -m app.skill` writes the file; `python -m app.skill --check` exits 1 when it is missing or stale.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from domain_state.definition import Domain
from domain_state.skillgen import _operations, render_agent_skill

INSERT_BEFORE = "## Aggregate types"
"""Where the guide goes in the generated text: after its introduction, ahead of the tables."""
_REFERENCE = re.compile(r"\{\{(op|app):([^{}]+)\}\}")


class SkillDriftError(RuntimeError):
    """The generated skill no longer has the shape the guide is placed into."""


class UnknownOperationError(LookupError):
    """The guide names an operation the app does not serve."""


@dataclass(frozen=True)
class CallerSkill:
    """One committed skill file, generated from a domain, a guide and the OpenAPI the app serves."""

    domain: Domain
    guide_path: Path
    skill_path: Path
    served_openapi: Callable[[], dict[str, Any]]
    """Returns the OpenAPI of the app as deployed; called on each render, and never changed."""
    leave_out: tuple[str, ...] = ()
    """Path prefixes of routes an agent never calls. A plain prefix: "/auth" also leaves out "/authors".
    The page at "/" is always left out."""
    command: str | None = None
    """The command that regenerates the file, named when `--check` fails. Default: `python -m <module run>`."""

    def __post_init__(self) -> None:
        if not isinstance(self.leave_out, tuple):
            raise TypeError(f"leave_out must be a tuple of path prefixes, not {type(self.leave_out).__name__}")

    def openapi(self, openapi: dict[str, Any] | None = None) -> dict[str, Any]:
        """`openapi` (the served one by default) without the left-out routes, as a new dict."""
        openapi = openapi if openapi is not None else self.served_openapi()
        paths = {
            path: item for path, item in openapi["paths"].items() if path != "/" and not path.startswith(self.leave_out)
        }
        return {**openapi, "paths": paths}

    def render(self, openapi: dict[str, Any] | None = None) -> str:
        """The whole skill file for `openapi` (the served one by default)."""
        openapi = self.openapi(openapi)
        guide = self._guide(openapi)
        head, marker, tail = render_agent_skill(self.domain, openapi).partition(INSERT_BEFORE)
        if not marker:
            raise SkillDriftError(f"the generated skill has no {INSERT_BEFORE!r} heading to put the guide before")
        return head + guide.rstrip("\n") + "\n\n" + marker + tail

    def check(self, openapi: dict[str, Any] | None = None) -> bool:
        """Whether the committed file exists and is what `render` gives now."""
        text = self.render(openapi)
        return self.skill_path.exists() and self.skill_path.read_text(encoding="utf-8") == text

    def write(self, openapi: dict[str, Any] | None = None) -> None:
        text = self.render(openapi)
        self.skill_path.parent.mkdir(parents=True, exist_ok=True)
        self.skill_path.write_text(text, encoding="utf-8", newline="\n")

    def main(self, argv: list[str] | None = None) -> int:
        """Write the file, or with `--check` return 1 when it is missing or stale."""
        parser = argparse.ArgumentParser(description="Generate the caller skill from the app definition.")
        parser.add_argument("--check", action="store_true", help="exit 1 when the committed skill is stale")
        if not parser.parse_args(argv).check:
            self.write()
            return 0
        if self.check():
            return 0
        state = "stale" if self.skill_path.exists() else "missing"
        sys.stderr.write(f"{self.skill_path} is {state}: run `{self.command or _run_command()}`\n")
        return 1

    def _guide(self, openapi: dict[str, Any]) -> str:
        routes = {op["operationId"]: f"`{op['method']} {op['path']}`" for op in _operations(openapi)}

        def route(found: re.Match[str]) -> str:
            kind, name = found.groups()
            operation_id = f"{self.domain.name}_{name}" if kind == "op" else name
            if operation_id not in routes:
                raise UnknownOperationError(f"{self.guide_path} names {operation_id}, which the app does not serve")
            return routes[operation_id]

        return _REFERENCE.sub(route, self.guide_path.read_text(encoding="utf-8"))


def _run_command() -> str:
    """How this process was started, for the message that says how to regenerate."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    if spec is not None:
        return f"python -m {spec.name.removesuffix('.__main__')}"
    return f"python {sys.argv[0]}"
