"""The domain-state black-box conformance suite (spec section 12), one pytest test per check, against this app.

The inputs below depend on the domain. If `app/domain.py` changes, change them: the aggregate's path, an item
collection, a guarded field and a valid strict patch."""

from __future__ import annotations

from domain_state.testing.conformance import ConformanceProfile
from domain_state.testing.pytest_plugin import make_conformance_tests

from tests.conftest import OTHER_SCOPE, SCOPE, make_app

AGGREGATE_PATH = "/records"
AGGREGATE_DATA = {"title": "conformance record"}
ITEM_COLLECTION = "entries"
ITEM_DATA = {"title": "conformance entry"}
GUARDED_FIELD = "pinned"
STRICT_PATCH = {"body": "patched by the conformance suite"}


def setup():
    app, issuer = make_app()

    def bearer(subject: str, scope: str, *, agent: bool = False) -> dict[str, str]:
        return {"Authorization": f"Bearer {issuer.mint(subject=subject, tenant=scope, agent=agent)}"}

    profile = ConformanceProfile(
        actors={
            "owner": bearer("owner", SCOPE),
            "agent": bearer("agent", SCOPE, agent=True),
            "other_scope": bearer("other", OTHER_SCOPE),
        },
        aggregate_path=AGGREGATE_PATH,
        aggregate_body={"data": AGGREGATE_DATA, "scope_id": SCOPE},
        item_collection=ITEM_COLLECTION,
        item_body={"data": ITEM_DATA},
        guarded_field=GUARDED_FIELD,
        guarded_value=True,
        strict_patch=STRICT_PATCH,
    )
    return app, profile


test_conformance = make_conformance_tests(setup)
