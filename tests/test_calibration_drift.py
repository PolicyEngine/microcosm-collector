"""Drift reports are written to the calibration tree Blob store.

The ``drift-report`` handler checks the submitted report against the drift
report format and against its submission's provenance, then runs the tree
package's drift publication command under the manifest lock every calibration
tree writer takes. The command stores the report as one document for its
submission and adds it to the store's drift manifest. These tests replace the
command with a recording command runner and run the handler through the worker
framework, so each outcome ends as the framework records it: succeeded,
rejected, or returned for another attempt.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from telemetry_collector.drift_reports import DRIFT_REPORT_EXAMPLE_PATH
from telemetry_collector.huggingface_read import TOKEN_VARIABLE
from telemetry_collector.worker import DEFAULT_HANDLERS, JobOutcome
from tests.test_calibration_trees import Accepted, accepted_submission
from tests.test_submissions import DRIFT_FOLDER, drift_report_submission

DRIFT_MODULE = "telemetry_collector.calibration_drift"
BLOB_TOKEN = "vercel_blob_rw_test_token"
TOKEN_SETTING = "COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN"
PUBLICATION_TOKEN_VARIABLE = "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN"
ACCEPTED_AT = "2026-10-20T09:00:00Z"
DRIFT_COMMIT = "1111111111111111111111111111111111111111"
#: The example report: the US build and model versions the submission names.
EXAMPLE_REPORT = DRIFT_REPORT_EXAMPLE_PATH.read_bytes()


def drift() -> ModuleType:
    assert importlib.util.find_spec(DRIFT_MODULE) is not None
    return importlib.import_module(DRIFT_MODULE)


def report_bytes(**changes: Any) -> bytes:
    """The example report with ``changes`` made to its top-level fields."""

    report = json.loads(EXAMPLE_REPORT)
    report.update(changes)
    return json.dumps(report).encode()


def accepted_report(
    content: bytes = EXAMPLE_REPORT, **provenance_changes: Any
) -> Accepted:
    submission = drift_report_submission()
    submission["provenance"].update(provenance_changes)
    return accepted_submission(submission, {"drift_report.json": content})


@dataclass
class RecordingRunner:
    """Stands in for the drift publication command, recording each run."""

    exit_code: int = 0
    stderr: str = ""
    #: The command's answer; by default it stored the report.
    answer: dict[str, Any] | None = None
    #: Raised instead of running the command, when set.
    raises: BaseException | None = None
    events: list[str] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        self.events.append("publication")
        request = json.loads(Path(argv[3]).read_text())
        self.calls.append(
            {
                "argv": list(argv),
                "env": dict(env),
                "timeout": timeout,
                "request": request,
                "report": Path(request["reportFile"]).read_bytes(),
            }
        )
        if self.raises is not None:
            raise self.raises
        answer = self.answer or {
            "outcome": "stored",
            "country": "us",
            "release": "microcosm-us-2024",
            "buildId": "us-cps-calibration-attempt-20261120T101500Z-3b3de63a",
            "modelPackage": "policyengine-us",
            "measuredModelVersion": "1.459.0",
            "path": "calibration-drift/us/report.json",
            "sha256": request["sha256"],
            "bytes": 1234,
            "documentCreated": True,
            "newestSubmissionId": request["submissionId"],
        }
        stdout = json.dumps(answer) if self.exit_code == 0 else ""
        return subprocess.CompletedProcess(argv, self.exit_code, stdout, self.stderr)

    def call(self) -> dict[str, Any]:
        [call] = self.calls
        return call


def handler_with(runner: RecordingRunner) -> Any:
    @contextmanager
    def recorded_lock() -> Iterator[None]:
        # As the transaction lock is released when an error leaves it.
        runner.events.append("lock taken")
        try:
            yield
        finally:
            runner.events.append("lock released")

    return drift().calibration_drift_handler(
        blob_token=BLOB_TOKEN,
        manifest_lock=recorded_lock,
        bun="/usr/local/bin/bun",
        run_command=runner,
    )


def test_a_report_is_published_under_the_lock_and_recorded_as_the_result() -> None:
    submission = accepted_report()
    runner = RecordingRunner()

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert runner.events == ["lock taken", "publication", "lock released"]
    call = runner.call()
    assert call["argv"][:3] == [
        "/usr/local/bin/bun",
        "run",
        str(drift().PUBLICATION_SCRIPT),
    ]
    assert call["argv"][2].endswith("calibration-drift-publication.ts")
    assert call["report"] == EXAMPLE_REPORT
    request = call["request"]
    assert set(request) == {
        "submissionId",
        "acceptedAt",
        "hfRepo",
        "hfCommitSha",
        "hfFolder",
        "sha256",
        "reportFile",
    }
    assert request["submissionId"] == submission.submission_id
    assert request["acceptedAt"] == ACCEPTED_AT
    assert request["hfRepo"] == "policyengine/populace-us"
    assert request["hfCommitSha"] == DRIFT_COMMIT
    assert request["hfFolder"] == DRIFT_FOLDER
    assert request["sha256"] == hashlib.sha256(EXAMPLE_REPORT).hexdigest()
    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "calibration-drift",
        "outcome": "stored",
        "visibility": "public",
        "path": "calibration-drift/us/report.json",
        "sha256": hashlib.sha256(EXAMPLE_REPORT).hexdigest(),
        "bytes": 1234,
        "document_created": True,
        "newest_submission_id": submission.submission_id,
    }


def test_a_report_already_stored_succeeds_and_says_so() -> None:
    submission = accepted_report()
    sha256 = hashlib.sha256(EXAMPLE_REPORT).hexdigest()
    runner = RecordingRunner(
        answer={
            "outcome": "already_stored",
            "path": "calibration-drift/us/report.json",
            "sha256": sha256,
            "bytes": 1234,
            "documentCreated": False,
            "newestSubmissionId": "sub-" + "f" * 32,
        }
    )

    submission.run(handler_with(runner))

    assert submission.record().status == "succeeded"
    result = submission.record().result
    assert result["outcome"] == "already_stored"
    assert result["document_created"] is False
    assert result["newest_submission_id"] == "sub-" + "f" * 32


def test_only_the_publication_command_is_given_the_blob_token() -> None:
    runner = RecordingRunner()

    accepted_report().run(handler_with(runner))

    env = runner.call()["env"]
    assert set(env) == {"PATH", "LANG", PUBLICATION_TOKEN_VARIABLE}
    assert env[PUBLICATION_TOKEN_VARIABLE] == BLOB_TOKEN
    assert BLOB_TOKEN not in json.dumps(runner.call()["request"])


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        report_bytes(schema_version=2),
        report_bytes(targets=[]),
        report_bytes(unexpected="field"),
    ],
    ids=["not JSON", "another schema version", "no targets", "an unknown field"],
)
def test_a_report_the_format_refuses_rejects_the_submission(content: bytes) -> None:
    submission = accepted_report(content)
    runner = RecordingRunner()

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "rejected"
    rejection = submission.record().rejection
    assert rejection["code"] == "drift_report_refused"
    assert rejection["message"].startswith("drift report:")
    assert runner.calls == []


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"country_code": "UK"}, "country_code"),
        ({"release": "microcosm-us-2025"}, "release"),
        (
            {"build_id": "us-cps-calibration-attempt-20261201T000000Z-0a1b2c3d"},
            "build_id",
        ),
        (
            {
                "models": {
                    "build": {"package": "policyengine-us", "version": "1.400.0"},
                    "measured": {"package": "policyengine-us", "version": "1.460.0"},
                }
            },
            "models",
        ),
    ],
)
def test_a_report_of_another_build_or_model_version_rejects_the_submission(
    changes: dict[str, Any], named: str
) -> None:
    submission = accepted_report(report_bytes(**changes))
    runner = RecordingRunner()

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    rejection = submission.record().rejection
    assert rejection["code"] == "provenance_mismatch"
    assert named in rejection["message"]
    assert runner.calls == []


def test_a_report_from_a_repo_not_registered_for_its_country_is_rejected() -> None:
    submission = drift_report_submission()
    submission["provenance"]["huggingface"]["repo"] = "policyengine/populace-us-staging"
    accepted = accepted_submission(submission, {"drift_report.json": EXAMPLE_REPORT})
    runner = RecordingRunner()

    accepted.run(handler_with(runner))

    assert accepted.record().status == "rejected"
    assert accepted.record().rejection["code"] == "repo_not_registered"
    assert runner.calls == []


def test_a_report_from_a_country_without_a_release_repo_stays_in_intake_storage() -> (
    None
):
    submission = accepted_report(country_code="FR")
    runner = RecordingRunner()

    submission.run(handler_with(runner))

    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "intake-only",
        "verified_files": 1,
        "reason": "country_not_registered",
    }
    assert runner.calls == []


def test_a_report_recorded_as_private_is_not_written_to_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The store's documents are shown by a dashboard without sign-in, so only
    # an output the disclosure rules make public may go there.
    monkeypatch.setattr(
        "telemetry_collector.worker.output_visibility",
        lambda output, *, licensed_data: "private",
    )
    submission = accepted_report()
    runner = RecordingRunner()

    submission.run(handler_with(runner))

    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "intake-only",
        "verified_files": 1,
        "reason": "not_public",
    }
    assert runner.calls == []


def test_a_report_the_publication_refuses_rejects_the_submission() -> None:
    submission = accepted_report()
    runner = RecordingRunner(
        exit_code=2, stderr="Stored with other bytes. " * 40, answer=None
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "rejected"
    rejection = submission.record().rejection
    assert rejection["code"] == "drift_report_refused"
    assert rejection["message"].startswith("Stored with other bytes.")
    assert len(rejection["message"]) <= 500
    assert runner.events[-1] == "lock released"


@pytest.mark.parametrize("exit_code", [1, 3, 137])
def test_a_failed_publication_returns_the_job_for_another_attempt(
    exit_code: int,
) -> None:
    submission = accepted_report()
    runner = RecordingRunner(exit_code=exit_code, stderr="The store could not be read.")

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert runner.events[-1] == "lock released"


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired(["bun"], 600),
        FileNotFoundError("bun"),
    ],
)
def test_a_publication_that_does_not_finish_returns_the_job_for_another_attempt(
    error: BaseException,
) -> None:
    submission = accepted_report()
    runner = RecordingRunner(raises=error)

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.RETRY
    assert runner.events[-1] == "lock released"


def test_an_answer_about_other_bytes_returns_the_job_for_another_attempt() -> None:
    submission = accepted_report()
    runner = RecordingRunner(
        answer={
            "outcome": "stored",
            "path": "calibration-drift/us/report.json",
            "sha256": "0" * 64,
            "bytes": 1,
            "documentCreated": True,
            "newestSubmissionId": "sub-" + "0" * 32,
        }
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.RETRY


def test_each_attempt_writes_its_files_in_a_new_directory_removed_afterwards() -> None:
    submission = accepted_report()
    runner = RecordingRunner(exit_code=3)

    submission.run(handler_with(runner))
    submission.run(handler_with(runner))

    request_files = [Path(call["argv"][3]) for call in runner.calls]
    assert len(request_files) == 2
    assert request_files[0].parent != request_files[1].parent
    assert not any(path.parent.exists() for path in request_files)


def test_the_drift_handler_is_registered_only_where_its_blob_token_is_set() -> None:
    assert drift().registered_handlers(engine=None, environ={}) == {}
    # Drift reports come from intake storage, so the handler needs no
    # Hugging Face read token.
    handlers = drift().registered_handlers(
        engine=None, environ={TOKEN_SETTING: BLOB_TOKEN}
    )

    assert set(handlers) == {"drift-report"}
    assert handlers["drift-report"] is not DEFAULT_HANDLERS["drift-report"]


def test_the_worker_registry_holds_the_drift_handler_where_its_token_is_set() -> None:
    registry = importlib.import_module("telemetry_collector.handlers")

    without_token = registry.handlers_from_environment(engine=None, environ={})
    with_token = registry.handlers_from_environment(
        engine=None,
        environ={TOKEN_SETTING: BLOB_TOKEN, TOKEN_VARIABLE: "hf_collector_read_token"},
    )

    assert without_token["drift-report"] is DEFAULT_HANDLERS["drift-report"]
    assert with_token["drift-report"] is not DEFAULT_HANDLERS["drift-report"]
