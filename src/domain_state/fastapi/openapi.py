"""Stable operation ids and the `x-domain-state` OpenAPI extensions (R33).

Operation ids are `{domain}_{verb}_{target}`, where target is the aggregate type name for aggregate-level
operations and the collection name for item operations. Tool names generated from OpenAPI are these
ids, so they must never churn and never collide; a collision is raised when the router is built.
"""

import warnings
from collections import Counter
from collections.abc import Iterable
from typing import Any

from fastapi import FastAPI

from domain_state.definition import Domain

EXTENSION = "x-domain-state"


def operation_id(domain: Domain, verb: str, target: str) -> str:
    return f"{domain.name}_{verb}_{target}"


def check_unique(operation_ids: Iterable[str]) -> None:
    """Raise if any operation id appears twice: two tools with one name is a silent wrong-call bug."""
    dupes = sorted(op for op, n in Counter(operation_ids).items() if n > 1)
    if dupes:
        raise ValueError(
            f"duplicate operation ids {dupes}: rename a verb, view or collection so every operation id is unique"
        )


def domain_summary(domain: Domain) -> dict[str, Any]:
    """The `info.x-domain-state` block: what an agent needs to orient before reading any schema."""
    aggregates: dict[str, Any] = {}
    for at in domain.types.values():
        lifecycle = at.cls.lifecycle
        aggregates[at.name] = {
            "path": at.path,
            "collections": {
                name: {
                    "nests_in": cls.parent_collection,
                    "transitions": [t.name for t in cls.lifecycle.transitions] if cls.lifecycle else [],
                }
                for name, cls in at.collections.items()
            },
            "transitions": [t.name for t in lifecycle.transitions] if lifecycle else [],
            "verbs": sorted(at.verbs),
            "views": sorted(at.views),
            "concurrency": {op: c.value for op, c in sorted(at.concurrency.items())},
        }
    return {
        "domain": domain.name,
        "roles": sorted(domain.roles),
        "owner_roles": sorted(domain.owner_roles),
        "aggregates": aggregates,
    }


def domain_openapi(app: FastAPI, domain: Domain) -> dict[str, Any]:
    """Make `app.openapi()` carry `info.x-domain-state` and refuse duplicate operation ids, and build it now.

    Call it after the domain's router is included: the schema is generated immediately, so a duplicate id
    fails at startup rather than in a generated client. FastAPI regenerates the schema when routes change;
    every regeneration is checked and annotated again.
    """
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        # FastAPI's generator only warns on a duplicate id (once per clash); this refuses it instead, so the
        # warning is noise. The emitted paths still list every operation, so the check below sees them all.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Duplicate Operation ID", category=UserWarning)
            schema = generate()
        if EXTENSION not in schema["info"]:
            check_unique(
                operation["operationId"]
                for path in schema.get("paths", {}).values()
                for operation in path.values()
                if isinstance(operation, dict) and "operationId" in operation
            )
            schema["info"][EXTENSION] = domain_summary(domain)
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
    return openapi()
