"""Write accepted drift reports to the calibration tree Blob store.

A ``drift-report`` submission carries one drift report: a published build
measured under one newer version of its country model package
(``telemetry_collector.drift_reports``). The handler checks it and has the
tree package store it, so the dashboard can show each build's drift under
each measured version:

- A country without a release repo (``calibration_trees.RELEASE_REPOS``)
  keeps its reports in intake storage, as its calibration trees do; they can
  be reprocessed once it has one. A report whose repo is not its country's
  release repo is rejected.
- A report the disclosure rules make private stays in intake storage: the
  store's documents are shown by a dashboard without sign-in. The rules make
  every drift report public (``telemetry_collector.disclosure``), so this
  does not happen today.
- The report is read with ``parse_drift_report``. A report the format
  refuses, or one naming another country, release, build or model versions
  than its submission's provenance, is rejected.
- The package's drift publication command
  (``packages/calibration-tree/src/calibration-drift-publication.ts``) then
  stores the submitted bytes as the submission's document and lists it in
  ``calibration-drift/manifest.json``, which holds every report of each build
  under each measured version and names the newest. It runs with the Blob
  token, inside the Postgres transaction lock every calibration tree writer
  takes, so writers add to the store's manifests one at a time. A report
  already stored for the submission succeeds as ``already_stored``, so
  reprocessing writes nothing new; a document already stored with other
  bytes rejects the submission. Any other failure, including a stored
  manifest that already lists the submission with other details, returns
  the job for another attempt.

The worker registers the handler only where
``COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN`` is set (``registered_handlers``,
which ``telemetry_collector.handlers`` reads). The handler itself reads
nothing from Hugging Face, but the calibration tree handlers registered
under the same token need ``COLLECTOR_HF_READ_TOKEN``, so a worker with the
Blob token still needs the read token to start.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from telemetry_collector.calibration_trees import (
    BLOB_TOKEN_SETTING,
    PACKAGE_DIRECTORY,
    PUBLICATION_TIMEOUT_SECONDS,
    RELEASE_REPOS,
    CalibrationTreeCommandError,
    CommandRunner,
    ManifestLock,
    TreeCommands,
    accepted_at_text,
    postgres_manifest_lock,
    run_bun,
    shortened_message,
    tree_commands,
)
from telemetry_collector.drift_reports import (
    DriftReport,
    DriftReportRefusedError,
    parse_drift_report,
)
from telemetry_collector.submissions import DRIFT_REPORT_KIND, INTAKE_ONLY_HANDLER
from telemetry_collector.worker import (
    JobContext,
    JobHandler,
    SubmissionRejectedError,
)

#: Stores one report and lists it in the drift manifest.
PUBLICATION_SCRIPT = PACKAGE_DIRECTORY / "src" / "calibration-drift-publication.ts"
#: The ``processed_by`` of the drift handler's results.
PROCESSED_BY = "calibration-drift"
#: The command's exit when the drift rules refuse the report.
EXIT_REFUSED = 2
#: The fields of the command's answer that a job's result records.
_ANSWER_FIELDS = (
    "outcome",
    "path",
    "sha256",
    "bytes",
    "documentCreated",
    "newestSubmissionId",
)


def check_report_provenance(report: DriftReport, provenance: Mapping[str, Any]) -> None:
    """Reject a report naming another build or model versions than its
    submission's provenance."""

    reported = {
        "country_code": report.country_code,
        "release": report.release,
        "build_id": report.build_id,
        "models": report.models.model_dump(mode="json"),
    }
    differing = [
        name for name, value in reported.items() if provenance.get(name) != value
    ]
    if differing:
        raise SubmissionRejectedError(
            "provenance_mismatch",
            "The drift report names another "
            f"{', '.join(differing)} than its submission's provenance.",
        )


def _kept_in_intake_storage(context: JobContext, reason: str) -> dict[str, Any]:
    return {
        "processed_by": INTAKE_ONLY_HANDLER,
        "verified_files": len(context.files()),
        "reason": reason,
    }


def _publish(
    commands: TreeCommands, request_path: Path
) -> subprocess.CompletedProcess[str]:
    try:
        return commands.run_command(
            [commands.bun, "run", str(PUBLICATION_SCRIPT), str(request_path)],
            commands.publication_environment,
            PUBLICATION_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        raise CalibrationTreeCommandError(
            f"The drift publication did not finish: {error}"
        ) from error


def _answer(completed: subprocess.CompletedProcess[str], sha256: str) -> dict[str, Any]:
    lines = completed.stdout.strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        answer = None
    if (
        not isinstance(answer, dict)
        or not set(_ANSWER_FIELDS) <= set(answer)
        or answer["sha256"] != sha256
    ):
        raise CalibrationTreeCommandError(
            "The drift publication printed no answer describing the submitted report."
        )
    return answer


def calibration_drift_handler(
    *,
    blob_token: str,
    manifest_lock: ManifestLock,
    bun: str = "bun",
    run_command: CommandRunner = run_bun,
) -> JobHandler:
    """The ``drift-report`` handler, writing the store with ``blob_token``."""

    commands = tree_commands(
        blob_token=blob_token,
        manifest_lock=manifest_lock,
        bun=bun,
        run_command=run_command,
    )

    def publish_drift_report(context: JobContext) -> dict[str, Any]:
        submission = context.submission
        provenance = submission.provenance
        country = provenance["country_code"].lower()
        if country not in RELEASE_REPOS:
            return _kept_in_intake_storage(context, "country_not_registered")
        huggingface = provenance["huggingface"]
        if huggingface["repo"] != RELEASE_REPOS[country]:
            raise SubmissionRejectedError(
                "repo_not_registered",
                f"{huggingface['repo']} is not the repo {country.upper()} "
                "drift reports are published to.",
            )
        visibility = context.output_visibility("drift_report")
        if visibility != "public":
            return _kept_in_intake_storage(context, "not_public")
        # Intake allows exactly one.
        [report_file] = context.files("drift_report")
        with tempfile.TemporaryDirectory(prefix="calibration-drift-") as directory:
            attempt_directory = Path(directory)
            report_path = context.download(
                report_file["name"], attempt_directory / "drift_report.json"
            )
            try:
                report = parse_drift_report(report_path.read_bytes())
            except DriftReportRefusedError as error:
                raise SubmissionRejectedError(
                    "drift_report_refused", shortened_message(str(error))
                ) from None
            check_report_provenance(report, provenance)
            request_path = attempt_directory / "publication.json"
            request_path.write_text(
                json.dumps(
                    {
                        "submissionId": submission.submission_id,
                        "acceptedAt": accepted_at_text(submission),
                        "hfRepo": huggingface["repo"],
                        "hfCommitSha": huggingface["commit"],
                        "hfFolder": huggingface["folder"],
                        "sha256": report_file["sha256"],
                        "reportFile": str(report_path),
                    }
                ),
                encoding="utf-8",
            )
            with commands.manifest_lock():
                completed = _publish(commands, request_path)
        if completed.returncode == EXIT_REFUSED:
            raise SubmissionRejectedError(
                "drift_report_refused", shortened_message(completed.stderr)
            )
        if completed.returncode != 0:
            raise CalibrationTreeCommandError(
                f"The drift publication exited with {completed.returncode}: "
                f"{shortened_message(completed.stderr)}"
            )
        answer = _answer(completed, report_file["sha256"])
        return {
            "processed_by": PROCESSED_BY,
            "outcome": answer["outcome"],
            "visibility": visibility,
            "path": answer["path"],
            "sha256": answer["sha256"],
            "bytes": answer["bytes"],
            "document_created": answer["documentCreated"],
            "newest_submission_id": answer["newestSubmissionId"],
        }

    return publish_drift_report


def registered_handlers(
    *, engine: sa.Engine | None, environ: Mapping[str, str] = os.environ
) -> dict[str, JobHandler]:
    """The ``drift-report`` handler, only where the worker job has its Blob token."""

    blob_token = environ.get(BLOB_TOKEN_SETTING, "").strip()
    if not blob_token:
        return {}

    def manifest_lock() -> AbstractContextManager[None]:
        if engine is None:
            raise RuntimeError("The manifest lock needs the collector's database.")
        return postgres_manifest_lock(engine)()

    return {
        DRIFT_REPORT_KIND: calibration_drift_handler(
            blob_token=blob_token, manifest_lock=manifest_lock
        )
    }
