"""FastAPI adapter for domain_state (optional extra: `domain-state[fastapi]`).

Nothing outside this package imports FastAPI, so the core stays usable without it.
"""

from domain_state.fastapi.app import create_app
from domain_state.fastapi.errors import ErrorBody, ErrorEnvelope, install_error_handlers
from domain_state.fastapi.openapi import domain_openapi, operation_id
from domain_state.fastapi.router import MutationEnvelope, build_router, op_context

__all__ = [
    "ErrorBody",
    "ErrorEnvelope",
    "MutationEnvelope",
    "build_router",
    "create_app",
    "domain_openapi",
    "install_error_handlers",
    "op_context",
    "operation_id",
]
