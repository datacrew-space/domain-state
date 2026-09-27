"""Conformance tooling for domain-state APIs (needs the `fastapi` extra for httpx; pytest only for
`pytest_plugin`). The suite is black-box HTTP, so it also runs against non-Python implementations."""

from domain_state.testing.conformance import (
    CHECKS,
    CheckResult,
    CitationProfile,
    ConformanceProfile,
    ConformanceReport,
    OpSpec,
    run_check,
    run_conformance,
)

__all__ = [
    "CHECKS",
    "CheckResult",
    "CitationProfile",
    "ConformanceProfile",
    "ConformanceReport",
    "OpSpec",
    "run_check",
    "run_conformance",
]
