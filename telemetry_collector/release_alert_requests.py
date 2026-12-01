"""Queue Slack release alerts for the dashboard's Hugging Face webhook.

``POST /v1/release-alerts`` asks the collector to post what one update of a
country's release repo ``main`` changed in its ``releases.json``
(``telemetry_collector.release_alerts``). The body names the country, its
release repo and the commits ``main`` moved between:

    {"country": "uk", "hf_repo": "<the country's release repo>",
     "old_commit": "<40 hex digits, or null when main had no earlier commit>",
     "new_commit": "<40 hex digits>"}

The caller presents its Vercel OIDC token, and its project and environment
must be in ``TELEMETRY_VERCEL_OIDC_TREE_BUILD_CALLERS``, the list that may
queue calibration tree builds; the token is checked before the body is read.
The route is mounted with the tree build route, while intake is on and that
list is set; otherwise the path answers 404 ``release_alerts_not_enabled``
(``intake_api.release_alerts_not_enabled_router``).

Each request creates one Cloud Task on the worker queue, named
``release-alerts-<country>-<old commit or none>-<new commit>``, scheduled for
now, with the invoker account every dispatch uses. It runs the worker job
with its arguments overridden to ``uv run --no-sync python -m
telemetry_collector.operations post-release-alerts --country <cc>
[--old-commit <sha>] --new-commit <sha>``, built only from constants and
checked values. A repeated request for the same commits, such as Hugging
Face's retry of a delivery, gets Cloud Tasks' 409 and is answered
``already_queued``, so it posts nothing twice. Cloud Tasks keeps a task's name
reserved only for a while after the task has run, so a much later repeat
queues the alerts again.

The answer is 202 with ``{"status": "queued" | "already_queued", "task_id",
"country"}``, and 503 ``worker_queue_unavailable`` with ``Retry-After`` when
the queue cannot be reached, so that the caller retries. Each request also
writes one JSON document to standard output, ``{"release_alert_request":
{...}}``; no answer or log document holds the token.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from telemetry_collector import release_alerts
from telemetry_collector.calibration_tree_builds import (
    CALLER_BEARER,
    KEYS_UNAVAILABLE,
    QUEUE_UNAVAILABLE,
    TOKEN_INVALID,
    TOKEN_REQUIRED,
    UNKNOWN_FIELD,
    CalibrationTreeBuildQueue,
)
from telemetry_collector.calibration_trees import RELEASE_REPOS
from telemetry_collector.intake import WorkerQueueUnavailableError
from telemetry_collector.intake_api import (
    QUEUE_RETRY_AFTER_SECONDS,
    RELEASE_ALERTS_PATH,
    IntakeProblemError,
)
from telemetry_collector.submissions import (
    GIT_COMMIT_PATTERN,
    HUGGINGFACE_REPO_PATTERN,
)
from telemetry_collector.vercel_oidc import (
    InvalidVercelOidcTokenError,
    VercelOidcKeysUnavailableError,
    VercelOidcReader,
    VercelOidcTeamNotAllowedError,
    VercelOidcVerifier,
)

CALLER_NOT_ALLOWED: Final = (
    "This Vercel project and environment may not request release alerts."
)


class ReleaseAlertRequestBody(BaseModel):
    """One update of a country's release repo ``main``."""

    model_config = ConfigDict(extra="forbid")

    country: str
    hf_repo: str = Field(pattern=HUGGINGFACE_REPO_PATTERN)
    #: ``None`` when ``main`` had no earlier commit.
    old_commit: str | None = Field(default=None, pattern=GIT_COMMIT_PATTERN)
    new_commit: str = Field(pattern=GIT_COMMIT_PATTERN)

    @field_validator("country")
    @classmethod
    def _listed_country(cls, country: str) -> str:
        if country not in RELEASE_REPOS:
            raise ValueError(f"country must be one of {', '.join(RELEASE_REPOS)}.")
        return country


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ReleaseAlertServices:
    """What the endpoint needs: the worker queue and a clock."""

    queue: CalibrationTreeBuildQueue
    clock: Callable[[], datetime] = _utc_now


def _log_request(
    outcome: str,
    status: int,
    *,
    code: str | None = None,
    caller: VercelOidcReader | None = None,
    body: ReleaseAlertRequestBody | None = None,
    task_id: str | None = None,
) -> None:
    """One JSON document on standard output per request. It holds only checked
    values: never the token, and nothing from a body that failed its checks."""

    entry = {
        "caller_project_id": None if caller is None else caller.project_id,
        "caller_environment": None if caller is None else caller.environment,
        "country": None if body is None else body.country,
        "hf_repo": None if body is None else body.hf_repo,
        "old_commit": None if body is None else body.old_commit,
        "new_commit": None if body is None else body.new_commit,
        "task_id": task_id,
        "outcome": outcome,
        "status": status,
        "code": code,
    }
    print(json.dumps({"release_alert_request": entry}, sort_keys=True), flush=True)


def _location_part(part: int | str) -> int | str:
    """A part of an error's ``loc``: a request field's name or a position,
    and ``UNKNOWN_FIELD`` in place of any other key, which the caller chose."""

    if isinstance(part, int) or part in ReleaseAlertRequestBody.model_fields:
        return part
    return UNKNOWN_FIELD


def _invalid_body(errors: Sequence[Mapping[str, Any]]) -> RequestValidationError:
    """FastAPI's refusal of a body, repeating none of it: each error keeps its
    ``type``, ``msg`` and checked ``loc``, and drops its ``input`` and ``ctx``."""

    return RequestValidationError(
        [
            {
                "type": error["type"],
                "loc": ("body", *(_location_part(part) for part in error["loc"])),
                "msg": error["msg"],
            }
            for error in errors
        ]
    )


def release_alert_router(
    *,
    services: ReleaseAlertServices,
    verifier: VercelOidcVerifier,
    callers: frozenset[VercelOidcReader],
) -> APIRouter:
    """``POST /v1/release-alerts`` for the projects in ``callers``."""

    router = APIRouter()

    def refusal(
        status: int,
        detail: str,
        code: str,
        caller: VercelOidcReader | None = None,
    ) -> HTTPException:
        _log_request("refused", status, code=code, caller=caller)
        return HTTPException(status_code=status, detail=detail)

    def allowed_caller(
        bearer: HTTPAuthorizationCredentials | None = Security(CALLER_BEARER),
    ) -> VercelOidcReader:
        if bearer is None:
            raise refusal(401, TOKEN_REQUIRED, "vercel_oidc_token_required")
        # Each refusal is a fixed sentence, raised without the verifier's error.
        try:
            caller = verifier.caller(bearer.credentials)
        except InvalidVercelOidcTokenError:
            raise refusal(401, TOKEN_INVALID, "vercel_oidc_token_invalid") from None
        except VercelOidcTeamNotAllowedError:
            raise refusal(403, CALLER_NOT_ALLOWED, "caller_not_allowed") from None
        except VercelOidcKeysUnavailableError:
            raise refusal(
                503, KEYS_UNAVAILABLE, "vercel_oidc_keys_unavailable"
            ) from None
        if caller not in callers:
            raise refusal(403, CALLER_NOT_ALLOWED, "caller_not_allowed", caller)
        return caller

    async def checked_request(
        request: Request,
        caller: VercelOidcReader = Depends(allowed_caller),
    ) -> tuple[VercelOidcReader, ReleaseAlertRequestBody]:
        # Read only once the caller is allowed.
        content = await request.body()
        try:
            document = json.loads(content)
        except (ValueError, RecursionError):
            _log_request("refused", 422, code="invalid_request", caller=caller)
            raise _invalid_body(
                [{"type": "json_invalid", "loc": (0,), "msg": "JSON decode error"}]
            ) from None
        try:
            body = ReleaseAlertRequestBody.model_validate(document)
        except ValidationError as error:
            _log_request("refused", 422, code="invalid_request", caller=caller)
            raise _invalid_body(error.errors(include_url=False)) from None
        return caller, body

    @router.post(RELEASE_ALERTS_PATH, status_code=202, include_in_schema=False)
    def queue_alerts(
        checked: tuple[VercelOidcReader, ReleaseAlertRequestBody] = Depends(
            checked_request
        ),
    ) -> dict[str, Any]:
        caller, body = checked
        if body.hf_repo != RELEASE_REPOS[body.country]:
            _log_request(
                "refused", 422, code="repo_not_registered", caller=caller, body=body
            )
            raise IntakeProblemError(
                422,
                "repo_not_registered",
                f"{body.hf_repo} is not the collector's release repo for "
                f"{body.country.upper()}.",
            )
        task_id = release_alerts.task_id(body.country, body.old_commit, body.new_commit)
        try:
            created = services.queue.schedule_run(
                task_id,
                run_at=services.clock(),
                arguments=release_alerts.command_arguments(
                    body.country, body.old_commit, body.new_commit
                ),
            )
        except WorkerQueueUnavailableError:
            _log_request(
                "refused",
                503,
                code="worker_queue_unavailable",
                caller=caller,
                body=body,
                task_id=task_id,
            )
            raise IntakeProblemError(
                503,
                "worker_queue_unavailable",
                QUEUE_UNAVAILABLE,
                headers={"Retry-After": str(QUEUE_RETRY_AFTER_SECONDS)},
            ) from None
        outcome = "queued" if created else "already_queued"
        _log_request(outcome, 202, caller=caller, body=body, task_id=task_id)
        return {"status": outcome, "task_id": task_id, "country": body.country}

    return router
