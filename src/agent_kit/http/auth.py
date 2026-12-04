"""The credential dependency: one place a turn credential becomes a `Principal` over HTTP (contract section 6).

It resolves the aggregate from the route (its type from the `x-domain-state` extension, its id from the path), asks
`TurnRunner.authenticate` (signature, expiry, aggregate, and the run still running) and returns the claims'
principal. Every refusal is the same answer: 401, a fixed body, no reason. The reason goes to the server log.
"""

import logging
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agent_kit.inprocess import current_claims
from agent_kit.port import AggregateRef, CredentialRefusedError, DelegationRefusedError, RefusalReason
from agent_kit.turns import TurnRunner
from domain_state.errors import DependencyUnavailableError
from domain_state.fastapi.openapi import EXTENSION
from domain_state.types import Principal

logger = logging.getLogger(__name__)

REFUSED_BODY = {"error": {"code": "credential_refused", "message": "credential refused", "retryable": False}}
_bearer = HTTPBearer(auto_error=False, description="The turn credential the app handed the agent.")


class CredentialRefused(Exception):
    """Raised by the dependency, answered by `install_credential_handler` as the one uniform 401."""


async def _refused(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(REFUSED_BODY, status_code=401, headers={"WWW-Authenticate": "Bearer"})


def install_credential_handler(app: FastAPI) -> None:
    app.add_exception_handler(CredentialRefused, _refused)


async def _delegation_refused(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DelegationRefusedError)
    logger.warning("delegated token refused: %s", exc.reason.value)
    # Unlike a turn credential's refusal, the reason is the answer: it tells the person to sign in again.
    body = {
        "error": {
            "code": "delegation_refused",
            "message": "the session cannot act for you: sign in again",
            "reason": exc.reason.value,
            "retryable": False,
        }
    }
    return JSONResponse(body, status_code=401, headers={"WWW-Authenticate": "Bearer"})


def install_delegation_handler(app: FastAPI) -> None:
    """Answer a `DelegationRefusedError` as a 401 `delegation_refused` carrying its reason."""
    app.add_exception_handler(DelegationRefusedError, _delegation_refused)


def install_unparsable_body_handler(app: FastAPI, runner: TurnRunner) -> None:
    """FastAPI parses a JSON body before it runs the credential dependency, so a body that is not JSON would
    answer 422 to a caller with no credential. Here that answer is the uniform 401 unless the caller proves a
    live credential for the route's aggregate; then it is the ordinary 422. Call after `install_error_handlers`."""
    validation = app.exception_handlers[RequestValidationError]

    async def handler(request: Request, exc: Exception) -> Any:
        assert isinstance(exc, RequestValidationError)
        if any(error.get("type") == "json_invalid" for error in exc.errors()):
            aggregate = _aggregate(request)
            header = request.headers.get("authorization", "")
            scheme, _, token = header.partition(" ")
            try:
                if aggregate is None:
                    raise CredentialRefusedError(RefusalReason.wrong_aggregate)
                await runner.authenticate(token.strip() if scheme.lower() == "bearer" else None, aggregate=aggregate)
            except CredentialRefusedError as err:
                logger.warning("turn credential refused: %s", err.reason.value)
                return await _refused(request, err)
            except TimeoutError as err:
                raise DependencyUnavailableError("the credential could not be checked in time") from err
        return await validation(request, exc)

    app.add_exception_handler(RequestValidationError, handler)


def _aggregate(request: Request) -> AggregateRef | None:
    route: Any = request.scope.get("route")
    extension = (getattr(route, "openapi_extra", None) or {}).get(EXTENSION) or {}
    type_name = extension.get("aggregate")
    aggregate_id = request.path_params.get("aggregate_id")
    if not isinstance(type_name, str) or not isinstance(aggregate_id, str):
        return None
    return AggregateRef(type=type_name, id=aggregate_id)


def credential_principal_dependency(runner: TurnRunner) -> Any:
    """The `principal_dependency` for an app that takes turn credentials and nothing else."""

    async def principal(
        request: Request, bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
    ) -> Principal:
        aggregate = _aggregate(request)
        if aggregate is None:
            logger.warning("turn credential refused: %s", RefusalReason.wrong_aggregate.value)
            raise CredentialRefused
        claims = current_claims()
        try:
            if claims is not None:
                # An in-process tool call: the runner authenticated the turn before it was dispatched.
                claims.require(aggregate.type, aggregate.id)
            else:
                claims = await runner.authenticate(bearer.credentials if bearer else None, aggregate=aggregate)
        except CredentialRefusedError as err:
            raise CredentialRefused from err
        except TimeoutError as err:
            raise DependencyUnavailableError("the credential could not be checked in time") from err
        return claims.principal()

    return principal
