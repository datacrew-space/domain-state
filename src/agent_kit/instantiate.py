"""Make a new app from the server template: `python -m agent_kit.instantiate <directory> [--name NAME]`.

The template (`agent_kit/templates/server/`) is a complete domain-state server with an agent, identity wiring and its
own tests. This module copies it into an empty directory, filling in the app's name and where `domain-state` comes
from. It refuses any directory that already holds something, so it can never overwrite work, and it checks every
input before it writes the first file.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Sequence
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

logger = logging.getLogger(__name__)

TEMPLATE_PACKAGE = "agent_kit"
TEMPLATE_PATH = ("templates", "server")
DEFAULT_DOMAIN_STATE = "domain-state[fastapi,agent-kit]>=0.0.1"
"""The dependency line written into the new app. It names no package index: the installer you use decides where the
package comes from (`--domain-state` sets a different requirement, such as a path or a wheel)."""

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
RENAMED = {"gitignore": ".gitignore", "env.example": ".env.example"}
"""Template files stored under a plain name (a dotfile would be ignored by git and by packaging) and written under
the real one."""
SKIPPED_DIRECTORIES = frozenset({"__pycache__", ".ruff_cache", ".pytest_cache"})


class InstantiateError(Exception):
    """Base of the errors the command reports: each carries a message fit to show to a person."""


class InvalidNameError(InstantiateError):
    """The app name or the requirement cannot be written into the template."""


class TargetNotEmptyError(InstantiateError):
    """The target holds something already, or is not a directory."""


def _check_name(name: str) -> None:
    if not NAME_PATTERN.fullmatch(name):
        raise InvalidNameError(
            f"{name!r} is not a usable app name: use 2 to 41 characters, starting with a lowercase letter, "
            "then lowercase letters, digits and underscores"
        )


def _check_requirement(requirement: str) -> None:
    if not requirement.strip() or any(char in requirement for char in '"\\\r\n'):
        raise InvalidNameError("the domain-state requirement must be one line of text without quotes or backslashes")


def _check_target(target: Path) -> None:
    if target.exists() and not target.is_dir():
        raise TargetNotEmptyError(f"{target} exists and is not a directory")
    if target.is_dir() and any(target.iterdir()):
        raise TargetNotEmptyError(f"{target} is not empty; instantiate into a new or empty directory")


def _walk(node: Traversable, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Traversable]]:
    found: list[tuple[tuple[str, ...], Traversable]] = []
    for child in sorted(node.iterdir(), key=lambda item: item.name):
        if child.is_dir():
            if child.name not in SKIPPED_DIRECTORIES:
                found.extend(_walk(child, (*prefix, child.name)))
        else:
            found.append(((*prefix, RENAMED.get(child.name, child.name)), child))
    return found


def _make_directories(directory: Path, made: list[Path]) -> None:
    """Create `directory` and any missing parents, recording each one made, so only those can be removed again."""
    missing = [directory, *(parent for parent in directory.parents if not parent.exists())]
    missing = [path for path in missing if not path.exists()]
    for path in reversed(missing):
        path.mkdir()
        made.append(path)


def _roll_back(written: list[Path], made_directories: list[Path]) -> None:
    """Remove what this run created and nothing else: the files it wrote, then the directories it made, deepest
    first. A directory that held anything before the run was never recorded, so it is never touched."""
    for path in reversed(written):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("could not remove %s while undoing a failed write", path)
    for directory in reversed(made_directories):
        try:
            directory.rmdir()
        except OSError:
            logger.warning("could not remove %s while undoing a failed write", directory)


def instantiate(target: Path, *, name: str, domain_state: str = DEFAULT_DOMAIN_STATE) -> list[Path]:
    """Write the template into `target` (created if missing) and return the files written.

    `name` becomes the domain's name (lowercase letters, digits, underscores) and, with underscores as hyphens,
    the project's. `domain_state` is the requirement line for the `domain-state` dependency."""
    _check_name(name)
    _check_requirement(domain_state)
    target = Path(target)
    _check_target(target)

    root = files(TEMPLATE_PACKAGE)
    for part in TEMPLATE_PATH:
        root = root / part
    substitutions = {
        "__APP_NAME__": name,
        "__APP_PROJECT__": name.replace("_", "-"),
        "__DOMAIN_STATE_REQUIREMENT__": domain_state,
    }
    written: list[Path] = []
    made_directories: list[Path] = []
    completed = False
    try:
        for parts, source in _walk(root):
            destination = target.joinpath(*parts)
            _make_directories(destination.parent, made_directories)
            text = source.read_text(encoding="utf-8")
            for token, value in substitutions.items():
                text = text.replace(token, value)
            written.append(destination)
            destination.write_text(text, encoding="utf-8", newline="\n")
        completed = True
    except OSError as err:
        raise InstantiateError(f"could not write {target}: {err.strerror or err}; nothing was left behind") from err
    finally:
        if not completed:
            _roll_back(written, made_directories)
    logger.info("wrote %d files to %s", len(written), target)
    return written


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent_kit.instantiate",
        description="Make a domain-state app with an agent in an empty directory.",
    )
    parser.add_argument("target", type=Path, help="a new or empty directory")
    parser.add_argument("--name", help="the app's name (default: the directory's name, hyphens as underscores)")
    parser.add_argument(
        "--domain-state",
        default=DEFAULT_DOMAIN_STATE,
        metavar="REQUIREMENT",
        help=f"how the new app depends on domain-state (default: {DEFAULT_DOMAIN_STATE})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    name = args.name or args.target.resolve().name.replace("-", "_").lower()
    try:
        written = instantiate(args.target, name=name, domain_state=args.domain_state)
    except InstantiateError as err:
        sys.stderr.write(f"error: {err}\n")
        return 2
    sys.stdout.write(f"Wrote {len(written)} files to {args.target}. Next: cd {args.target}; see README.md.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
