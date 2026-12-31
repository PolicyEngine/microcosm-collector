"""Calibration trees are built from calibration-diagnostics submissions.

The handler plans a release or staging tree from the submission's provenance,
runs the tree package's Bun worker on the downloaded files without the Blob
token, then runs its publication command under one Postgres lock. These tests
replace the two Bun processes with a recording command runner and run the
handler through the worker framework, so each exit code ends as the framework
records it: succeeded, rejected, or returned for another attempt. A release
build becomes its country's latest when the release repo's ``releases.json``,
read from a stand-in for Hugging Face under the same lock, names it as its
default release's current build. A ``releases-record`` submission, which
Microcosm sends after a change made a build current, moves the latest to the
build the head's ``releases.json`` names, through the package's latest
command, which the runner also stands in for. That handler and the reconcile
command keep a copy of the head's ``releases.json`` in the tree store, through
the package's copy command, which ``StoredRecordCopy`` stands in for.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import json
import runpy
import subprocess
import threading
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import yaml

from telemetry_collector.auth import HuggingFacePrincipal
from telemetry_collector.database import create_database_engine
from telemetry_collector.huggingface_read import (
    GENERIC_TOKEN_VARIABLES,
    TOKEN_VARIABLE,
    HuggingFaceReadConfigurationError,
    HuggingFaceReader,
    HuggingFaceReadError,
    HuggingFaceReadSettings,
)
from telemetry_collector.submissions import (
    ROLE_RULES,
    SubmissionRequest,
    intake_object_name,
)
from telemetry_collector.worker import DEFAULT_HANDLERS, JobOutcome, run_job
from tests.fakes import FakeIntakeObjectStore, FakeSubmissionStore
from tests.huggingface_fakes import FakeHuggingFace
from tests.test_submission_store import SteppingClock
from tests.test_submissions import calibration_submission, releases_record_submission

TREES_MODULE = "telemetry_collector.calibration_trees"
RUN_ID = "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71"
UK_DEFAULT_RELEASE = "microcosm-uk-2024-25-national"
UK_RELEASE_REPO = "policyengine/populace-uk-private"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
# SteppingClock's time, when the fake store accepts a submission.
ACCEPTED_AT = "2026-10-20T09:00:00Z"
BLOB_TOKEN = "vercel_blob_rw_test_token"
READ_TOKEN = "hf_collector_read_token"
UK_DENSE_RELEASE = "microcosm-uk-2024-25-dense"
US_RELEASE_REPO = "policyengine/populace-us"
US_DEFAULT_RELEASE = "microcosm-us-2024-national"
US_BUILD = "populace-us-2024-spm-20261101"
BE_RELEASE_REPO = "policyengine/populace-be-private"
BE_STAGING_REPO = "policyengine/populace-be-staging"
BE_RELEASE = "microcosm-be-2024-national"
OTHER_BUILD = "uk-frs-calibration-attempt-20261101T000000Z-0a1b2c3d"
CONTENTS = {
    "calibration_diagnostics.json": b'{"schema_version": 8, "targets": []}',
    "build_manifest.json": b'{"build": "uk-frs-calibration-attempt-1"}',
}


def trees() -> ModuleType:
    assert importlib.util.find_spec(TREES_MODULE) is not None
    return importlib.import_module(TREES_MODULE)


def provenance(
    folder: str,
    *,
    release: str | None = None,
    repo: str = UK_RELEASE_REPO,
    country_code: str = "UK",
) -> dict[str, Any]:
    return {
        "run_id": RUN_ID,
        "build_id": RUN_ID,
        "country_code": country_code,
        "release": release,
        "huggingface": {"repo": repo, "commit": COMMIT, "folder": folder},
    }


STAGED = provenance(f"staged/{RUN_ID}", release=UK_DEFAULT_RELEASE)
RELEASED = provenance(
    f"releases/{UK_DEFAULT_RELEASE}/{RUN_ID}", release=UK_DEFAULT_RELEASE
)


@dataclass
class Accepted:
    submissions: FakeSubmissionStore
    objects: FakeIntakeObjectStore
    submission_id: str
    job_id: str
    kind: str = "calibration-diagnostics"

    def run(self, handler: Any) -> JobOutcome:
        return run_job(
            self.job_id,
            submissions=self.submissions,
            objects=self.objects,
            handlers={**DEFAULT_HANDLERS, self.kind: handler},
            holder="exec-1",
        )

    def record(self) -> Any:
        record = self.submissions.get_submission(self.submission_id)
        assert record is not None
        return record


def accepted(submission_provenance: Mapping[str, Any]) -> Accepted:
    submission = calibration_submission()
    submission["provenance"] = dict(submission_provenance)
    return accepted_submission(submission, CONTENTS)


def accepted_submission(
    submission: dict[str, Any], contents: Mapping[str, bytes]
) -> Accepted:
    """``submission``, accepted with each file's bytes from ``contents``."""

    for file in submission["files"]:
        file["size"] = len(contents[file["name"]])
        file["sha256"] = hashlib.sha256(contents[file["name"]]).hexdigest()
    submissions = FakeSubmissionStore(clock=SteppingClock())
    objects = FakeIntakeObjectStore()
    record, _ = submissions.create_submission(
        SubmissionRequest.model_validate(submission),
        HuggingFacePrincipal("hf-user-1", "builder", ("policyengine",)),
    )
    generations = {
        file["name"]: objects.upload(
            intake_object_name(record.submission_id, file["name"]),
            contents[file["name"]],
            sha256=file["sha256"],
        )
        for file in record.files
    }
    acceptance = submissions.accept_submission(record.submission_id, generations)
    assert acceptance.job_id is not None
    submissions.record_dispatch(acceptance.job_id, 1)
    return Accepted(
        submissions,
        objects,
        record.submission_id,
        acceptance.job_id,
        kind=submission["kind"],
    )


def plan_for(submission_provenance: Mapping[str, Any]) -> Any:
    return trees().plan_tree_build(accepted(submission_provenance).record())


@dataclass
class RecordingRunner:
    """Stands in for the Bun processes, recording what each one is given.

    The worker is ``build``, the publication command ``publication``, the
    latest command ``latest``, the store's manifest read ``manifest read`` and
    the copy command of ``releases.json`` ``record copy read`` and ``record
    copy write``, and the promotion record command ``promotion record``.
    """

    build_exit: int = 0
    build_stderr: str = ""
    publication_exit: int = 0
    publication_stderr: str = ""
    #: The store's manifest as the manifest read prints it; empty by default.
    stored_manifest: dict[str, Any] | None = None
    manifest_read_exit: int = 0
    latest_exit: int = 0
    latest_stderr: str = ""
    #: The latest command's answer; by default it moved the latest.
    latest_answer: dict[str, Any] | None = None
    #: Printed by the latest command in place of its answer, when set.
    latest_stdout: str | None = None
    #: Raised instead of running the latest command, when set.
    latest_raises: BaseException | None = None
    record_copy_write_exit: int = 0
    promotion_record_exit: int = 0
    #: The promotion record command's outcome: ``stored``, ``replaced`` or ``kept``.
    promotion_record_outcome: str = "stored"
    #: The copies of original files the publication finds stored with other bytes.
    source_file_conflicts: list[str] = field(default_factory=list)
    #: Printed by the publication in place of its usual output, when set.
    publication_stdout: str | None = None
    events: list[str] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[2].endswith("calibration-tree-latest.ts"):
            step = "latest"
        elif argv[2].endswith("calibration-tree-releases-record-copy.ts"):
            step = f"record copy {argv[3]}"
        elif argv[2].endswith("publication.ts"):
            step = "publication"
        elif argv[2].endswith("calibration-tree-manifest-read.ts"):
            step = "manifest read"
        elif argv[2].endswith("calibration-tree-promotion-records.ts"):
            step = "promotion record"
        else:
            step = "build"
        self.events.append(step)
        inputs = {
            Path(argument).name: json.loads(Path(argument).read_text())
            for argument in argv[3:]
            if argument.endswith(".json")
        }
        self.calls.append(
            {"step": step, "argv": list(argv), "env": dict(env), "inputs": inputs}
        )
        if step == "record copy read":
            version = {
                "country": argv[4],
                "etag": None,
                "hfCommitSha": None,
                "hasRecord": None,
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(version), "")
        if step == "record copy write":
            request = inputs["copy.json"]
            record_file = request["recordFile"]
            self.calls[-1]["record"] = (
                None if record_file is None else Path(record_file).read_bytes()
            )
            written = {
                "country": request["country"],
                "hfCommitSha": request["hfCommitSha"],
                "hasRecord": record_file is not None,
                "sha256": None,
                "etag": '"etag-1"',
            }
            succeeded = self.record_copy_write_exit == 0
            return subprocess.CompletedProcess(
                argv,
                self.record_copy_write_exit,
                json.dumps(written) if succeeded else "",
                "" if succeeded else "The store could not be written.",
            )
        if step == "promotion record":
            [request] = inputs.values()
            stored_path = (
                f"calibration-tree-sources/{request['country']}/promotions/"
                f"{request['release']}/{request['build']}.json"
            )
            answer = {
                "outcome": self.promotion_record_outcome,
                "path": stored_path,
                "etag": '"etag-promotion"',
            }
            written = self.promotion_record_exit == 0
            return subprocess.CompletedProcess(
                argv,
                self.promotion_record_exit,
                json.dumps(answer) if written else "",
                "" if written else "The store could not be written.",
            )
        if step == "manifest read":
            manifest = self.stored_manifest or {"schemaVersion": 6, "countries": {}}
            read = self.manifest_read_exit == 0
            return subprocess.CompletedProcess(
                argv,
                self.manifest_read_exit,
                json.dumps(manifest) if read else "",
                "" if read else "The store could not be read.",
            )
        if step == "build":
            worker_result = {"buildArtifactId": "a" * 64, "files": []}
            return subprocess.CompletedProcess(
                argv,
                self.build_exit,
                json.dumps(worker_result) if self.build_exit == 0 else "",
                self.build_stderr,
            )
        if step == "latest":
            if self.latest_raises is not None:
                raise self.latest_raises
            request = inputs["latest.json"]
            answer = self.latest_answer or {
                "country": request["country"],
                "releaseId": request["releaseId"],
                "buildArtifactId": "b" * 64,
                "moved": True,
            }
            stdout = json.dumps(answer) if self.latest_exit == 0 else ""
            return subprocess.CompletedProcess(
                argv,
                self.latest_exit,
                stdout if self.latest_stdout is None else self.latest_stdout,
                self.latest_stderr,
            )
        published = {
            "buildArtifactId": "a" * 64,
            "kind": "staging",
            "uploadedParts": 7,
            "keptParts": 0,
            "uploadedSourceFiles": 2,
            "keptSourceFiles": 1,
            "sourceFileConflicts": self.source_file_conflicts,
            "madeLatest": False,
        }
        stdout = ""
        if self.publication_exit == 0:
            stdout = json.dumps(published)
        elif self.publication_exit == 2 and self.source_file_conflicts:
            stdout = json.dumps({"sourceFileConflicts": self.source_file_conflicts})
        if self.publication_stdout is not None:
            stdout = self.publication_stdout
        return subprocess.CompletedProcess(
            argv, self.publication_exit, stdout, self.publication_stderr
        )

    def call(self, step: str) -> dict[str, Any]:
        [call] = [call for call in self.calls if call["step"] == step]
        return call


def handler_with(
    runner: RecordingRunner,
    *,
    hugging_face: FakeHuggingFace | None = None,
    **settings: Any,
) -> Any:
    """The handler, reading Hugging Face from ``hugging_face``.

    A release build's tree reads releases.json to decide the latest; without
    a stand-in given, it reads the UK release repo without one.
    """

    @contextmanager
    def recorded_lock() -> Iterator[None]:
        runner.events.append("lock taken")
        yield
        runner.events.append("lock released")

    make_handler = trees().calibration_tree_handler
    # The handler reads releases.json to decide the latest, so it takes a reader.
    assert "reader" in inspect.signature(make_handler).parameters
    hugging_face = hugging_face or uk_release_repo(record=None)
    return make_handler(
        blob_token=BLOB_TOKEN,
        manifest_lock=recorded_lock,
        bun="/usr/local/bin/bun",
        run_command=runner,
        reader=HuggingFaceReader(
            HuggingFaceReadSettings(token=READ_TOKEN), client=hugging_face.client()
        ),
        **settings,
    )


def releases_record(
    *,
    default: str | None = UK_DEFAULT_RELEASE,
    release: str = UK_DEFAULT_RELEASE,
    current: str | None = RUN_ID,
    builds: Sequence[str] = (RUN_ID,),
    withdrawn: Sequence[str] = (),
) -> bytes:
    """A releases.json with one release, as Microcosm's release writer writes it.

    The builds in ``withdrawn`` are recorded as withdrawn.
    """

    return json.dumps(
        {
            "schema_version": 1,
            "default": default,
            "releases": {
                release: {
                    "role": "national",
                    "current": current,
                    "builds": {
                        build: {
                            "published_at": "2026-10-20T09:00:00Z",
                            "withdrawn": build in withdrawn,
                        }
                        for build in builds
                    },
                }
            },
        }
    ).encode()


def uk_release_repo(record: bytes | None) -> FakeHuggingFace:
    """The UK release repo, with ``record`` as its releases.json when given."""

    return release_repo(UK_RELEASE_REPO, record)


def release_repo(repo: str, record: bytes | None) -> FakeHuggingFace:
    """``repo``, with ``record`` as its releases.json when given."""

    hugging_face = FakeHuggingFace(token=READ_TOKEN)
    hugging_face.add_dataset(
        repo,
        {} if record is None else {"releases.json": record},
        head_commit="c" * 40,
    )
    return hugging_face


def record_reads_in(events: list[str], hugging_face: FakeHuggingFace) -> None:
    """Note each request to ``hugging_face`` in ``events`` as ``read <path>``.

    Beside the lock's and the Bun steps' events, this shows where each read
    happens. Call it before the handler makes its client.
    """

    answer = hugging_face.handle

    def recorded_answer(request: httpx.Request) -> httpx.Response:
        events.append(f"read {request.url.path}")
        return answer(request)

    hugging_face.handle = recorded_answer  # type: ignore[method-assign]


HEAD_READS = [
    f"read /api/datasets/{UK_RELEASE_REPO}",
    f"read /datasets/{UK_RELEASE_REPO}/resolve/{'c' * 40}/releases.json",
]


def test_a_build_folder_submission_plans_a_tree_of_that_build() -> None:
    plan = plan_for(RELEASED)

    assert plan.kind == "release"
    assert plan.release_id == f"{UK_DEFAULT_RELEASE}/{RUN_ID}"
    assert plan.country == "uk"
    assert plan.hf_repo == UK_RELEASE_REPO
    assert plan.hf_commit == COMMIT
    assert plan.created_at == ACCEPTED_AT
    # The UK's default release: its builds become the UK's latest.
    assert plan.make_latest is True


def test_a_build_of_another_release_is_recorded_without_becoming_the_latest() -> None:
    other_release = "microcosm-uk-2024-25-dense"

    plan = plan_for(
        provenance(f"releases/{other_release}/{RUN_ID}", release=other_release)
    )

    assert plan.release_id == f"{other_release}/{RUN_ID}"
    assert plan.make_latest is False


def test_only_the_uk_has_a_default_release_until_the_us_releases_are_agreed() -> None:
    assert trees().DEFAULT_RELEASES == {"uk": UK_DEFAULT_RELEASE}


def test_a_staged_bundle_plans_a_staging_tree_labelled_with_its_release() -> None:
    plan = plan_for(STAGED)

    assert plan.kind == "staging"
    assert plan.run_id == RUN_ID
    assert plan.label == UK_DEFAULT_RELEASE
    assert plan.created_at == ACCEPTED_AT
    assert plan.make_latest is False


def test_a_staged_bundle_without_a_release_is_labelled_with_its_run() -> None:
    plan = plan_for(provenance(f"staged/{RUN_ID}"))

    assert plan.label == RUN_ID


def test_a_staged_bundle_may_come_from_the_country_s_staging_repo() -> None:
    plan = plan_for(
        provenance(f"staged/{RUN_ID}", repo="policyengine/populace-uk-staging")
    )

    assert plan.hf_repo == "policyengine/populace-uk-staging"


@pytest.mark.parametrize(
    "contradicting",
    [
        provenance(f"releases/{UK_DEFAULT_RELEASE}/{RUN_ID}", release="other-release"),
        provenance(
            f"releases/{UK_DEFAULT_RELEASE}/other-build", release=UK_DEFAULT_RELEASE
        ),
        provenance(f"releases/{UK_DEFAULT_RELEASE}/{RUN_ID}"),
        provenance("staged/another-run"),
    ],
    ids=["other-release", "other-build", "no-release", "other-run"],
)
def test_provenance_that_contradicts_its_folder_is_rejected(
    contradicting: dict[str, Any],
) -> None:
    submission = accepted(contradicting)
    runner = RecordingRunner()

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    assert submission.record().rejection["code"] == "provenance_mismatch"
    assert runner.calls == []


@pytest.mark.parametrize(
    "unlisted_repo",
    [
        provenance(
            f"releases/{UK_DEFAULT_RELEASE}/{RUN_ID}",
            release=UK_DEFAULT_RELEASE,
            repo="policyengine/populace-uk-staging",
        ),
        provenance(f"staged/{RUN_ID}", repo="someone/populace-uk-private"),
        provenance(f"staged/{RUN_ID}", repo="policyengine/populace-us"),
    ],
    ids=["release-from-staging-repo", "another-owner", "another-country"],
)
def test_files_from_a_repo_not_registered_for_the_country_are_rejected(
    unlisted_repo: dict[str, Any],
) -> None:
    submission = accepted(unlisted_repo)
    runner = RecordingRunner()

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    assert submission.record().rejection["code"] == "repo_not_registered"
    assert runner.calls == []


@pytest.mark.parametrize(
    ("kept", "reason"),
    [
        (provenance(f"exports/{RUN_ID}"), "folder_not_recognised"),
        # The tree worker never takes "latest" as a run ID.
        ({**provenance("staged/latest"), "run_id": "latest"}, "folder_not_recognised"),
        (
            provenance(
                f"staged/{RUN_ID}", repo="policyengine/populace-fr", country_code="FR"
            ),
            "country_not_registered",
        ),
    ],
    ids=["other-folder", "staged-latest", "other-country"],
)
def test_other_folders_and_countries_stay_in_intake_storage_with_the_reason(
    kept: dict[str, Any], reason: str
) -> None:
    submission = accepted(kept)
    runner = RecordingRunner()

    submission.run(handler_with(runner))

    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "intake-only",
        "verified_files": 2,
        "reason": reason,
    }
    assert runner.calls == []


def test_the_worker_request_names_each_file_by_its_hugging_face_path() -> None:
    runner = RecordingRunner()

    accepted(STAGED).run(handler_with(runner))

    request = runner.call("build")["inputs"]["request.json"]
    folder = f"staged/{RUN_ID}"
    assert {key: value for key, value in request.items() if key != "artifacts"} == {
        "kind": "staging",
        "country": "uk",
        "runId": RUN_ID,
        "label": UK_DEFAULT_RELEASE,
        "hfRepo": UK_RELEASE_REPO,
        "hfCommitSha": COMMIT,
        "createdAt": ACCEPTED_AT,
    }
    artifacts = request["artifacts"]
    assert artifacts["releaseManifest"] is None
    assert artifacts["demographics"] is None
    for role, name in [
        ("calibrationDiagnostics", "calibration_diagnostics.json"),
        ("buildManifest", "build_manifest.json"),
    ]:
        assert artifacts[role]["path"] == f"{folder}/{name}"
        assert Path(artifacts[role]["file"]).name == name


def test_a_release_build_s_request_names_its_build_folder() -> None:
    runner = RecordingRunner()

    # The latest rule reads releases.json; this repo has none, so the UK's
    # default release in DEFAULT_RELEASES decides.
    accepted(RELEASED).run(
        handler_with(runner, hugging_face=uk_release_repo(record=None))
    )

    request = runner.call("build")["inputs"]["request.json"]
    build_folder = f"{UK_DEFAULT_RELEASE}/{RUN_ID}"
    assert request["kind"] == "release"
    assert request["releaseId"] == build_folder
    assert request["releaseDirectory"] == build_folder
    assert request["artifacts"]["calibrationDiagnostics"]["path"] == (
        f"releases/{build_folder}/calibration_diagnostics.json"
    )
    publication = runner.call("publication")["inputs"]["publication.json"]
    assert publication["makeLatest"] is True


#: Each original file only a build's folder held until submissions carried it:
#: its role, its name and the worker request's name for it.
EXTRA_ORIGINAL_FILES = (
    ("parent_build_manifest", "parent_build_manifest.json", "parentBuildManifest"),
    ("reform_validation", "reform_validation.json", "reformValidation"),
)


def released_with_extra_original_files() -> Accepted:
    submission = calibration_submission()
    submission["provenance"] = dict(RELEASED)
    contents = dict(CONTENTS)
    for role, name, _ in EXTRA_ORIGINAL_FILES:
        assert role in ROLE_RULES["calibration-diagnostics"]
        contents[name] = json.dumps({"file": name}).encode()
        submission["files"].append(
            {"name": name, "role": role, "size": 1, "sha256": "0" * 64}
        )
    return accepted_submission(submission, contents)


def test_a_submission_s_extra_original_files_reach_the_tree_worker() -> None:
    runner = RecordingRunner()

    outcome = released_with_extra_original_files().run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    artifacts = runner.call("build")["inputs"]["request.json"]["artifacts"]
    folder = f"releases/{UK_DEFAULT_RELEASE}/{RUN_ID}"
    for _, name, artifact in EXTRA_ORIGINAL_FILES:
        assert artifacts[artifact]["path"] == f"{folder}/{name}"
        assert Path(artifacts[artifact]["file"]).name == name


def test_a_submission_without_them_names_neither_and_lists_no_folder() -> None:
    hugging_face = uk_release_repo(record=None)
    runner = RecordingRunner()

    accepted(RELEASED).run(handler_with(runner, hugging_face=hugging_face))

    artifacts = runner.call("build")["inputs"]["request.json"]["artifacts"]
    assert not {artifact for _, _, artifact in EXTRA_ORIGINAL_FILES} & set(artifacts)
    assert not any("/tree/" in request.url.path for request in hugging_face.requests)


#: Why a staged build's report is never copied beside its tree.
STAGED_REPORT_LEFT_OUT = (
    "a staged build's report is kept in the staging index, beside its staged manifest"
)


def verification_report(**changes: Any) -> bytes:
    """A verification report of ``RUN_ID`` in the UK's default release.

    Only the identity fields the collector reads are written, as the
    report's model (``VerificationReportV1``) names them.
    """

    return json.dumps(
        {
            "schema_version": 1,
            "kind": "microcosm_verification_report",
            "country": "uk",
            "release": UK_DEFAULT_RELEASE,
            "build": RUN_ID,
            "verdict": "passed",
            **changes,
        }
    ).encode()


def accepted_with_report(
    submission_provenance: Mapping[str, Any], report: bytes
) -> Accepted:
    """A submission of ``submission_provenance`` with ``report`` as its report."""

    submission = calibration_submission()
    submission["provenance"] = dict(submission_provenance)
    submission["files"].append(
        {
            "name": "verification_report.json",
            "role": "verification_report",
            "size": 1,
            "sha256": "0" * 64,
        }
    )
    return accepted_submission(
        submission, {**CONTENTS, "verification_report.json": report}
    )


@pytest.mark.parametrize(
    "report",
    [verification_report(), verification_report(country="UK")],
    ids=["lowercase-country", "uppercase-country"],
)
def test_a_release_build_stores_its_verification_report(report: bytes) -> None:
    runner = RecordingRunner()
    submission = accepted_with_report(RELEASED, report)

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    artifacts = runner.call("build")["inputs"]["request.json"]["artifacts"]
    folder = f"releases/{UK_DEFAULT_RELEASE}/{RUN_ID}"
    assert artifacts["verificationReport"]["path"] == (
        f"{folder}/verification_report.json"
    )
    assert Path(artifacts["verificationReport"]["file"]).name == (
        "verification_report.json"
    )
    assert "verification_report_left_out" not in submission.record().result


#: Written into reports that must be left out; no reason may repeat it.
FOREIGN_TEXT = "text-from-the-report"


@pytest.mark.parametrize(
    "report",
    [
        verification_report(build=FOREIGN_TEXT),
        verification_report(build=OTHER_BUILD),
        verification_report(release=FOREIGN_TEXT),
        verification_report(country=FOREIGN_TEXT),
        verification_report(country="us"),
        verification_report(kind=FOREIGN_TEXT),
        verification_report(schema_version=2),
        verification_report(schema_version=True),
        verification_report(schema_version="1"),
        json.dumps(
            {
                key: value
                for key, value in json.loads(verification_report()).items()
                if key != "build"
            }
        ).encode(),
        json.dumps([FOREIGN_TEXT]).encode(),
        f"not json {FOREIGN_TEXT}".encode(),
    ],
    ids=[
        "another-build-name",
        "another-build",
        "another-release",
        "another-country-name",
        "another-country",
        "another-kind",
        "another-schema-version",
        "schema-version-true",
        "schema-version-text",
        "no-build",
        "not-an-object",
        "not-json",
    ],
)
def test_a_report_naming_another_build_is_left_out(report: bytes) -> None:
    runner = RecordingRunner()
    submission = accepted_with_report(RELEASED, report)

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    artifacts = runner.call("build")["inputs"]["request.json"]["artifacts"]
    assert "verificationReport" not in artifacts
    reason = submission.record().result["verification_report_left_out"]
    assert isinstance(reason, str) and reason
    assert FOREIGN_TEXT not in reason


def test_a_report_left_out_is_named_when_the_tree_is_already_stored() -> None:
    submission = accepted_with_report(RELEASED, verification_report(build=OTHER_BUILD))
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Immutable calibration tree part already exists.",
        stored_manifest=stored_tree("release"),
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    result = submission.record().result
    assert result["already_stored"] is True
    assert isinstance(result["verification_report_left_out"], str)


@pytest.mark.parametrize(
    "submission_provenance",
    [STAGED, provenance(f"staged/{RUN_ID}")],
    ids=["names-a-release", "names-no-release"],
)
def test_a_staged_build_s_report_is_left_out_and_the_tree_is_stored(
    submission_provenance: Mapping[str, Any],
) -> None:
    runner = RecordingRunner()
    submission = accepted_with_report(submission_provenance, verification_report())

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    assert runner.events == ["build", "lock taken", "publication", "lock released"]
    artifacts = runner.call("build")["inputs"]["request.json"]["artifacts"]
    assert "verificationReport" not in artifacts
    assert submission.record().result["verification_report_left_out"] == (
        STAGED_REPORT_LEFT_OUT
    )


def test_a_be_staged_bundle_is_accepted() -> None:
    runner = RecordingRunner()
    submission = accepted_with_report(
        provenance(
            f"staged/{RUN_ID}",
            release=BE_RELEASE,
            repo=BE_STAGING_REPO,
            country_code="BE",
        ),
        verification_report(country="be", release=BE_RELEASE),
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    request = runner.call("build")["inputs"]["request.json"]
    assert (request["country"], request["kind"]) == ("be", "staging")
    assert request["hfRepo"] == BE_STAGING_REPO
    assert request["label"] == BE_RELEASE
    # As a UK or US staged build's, the report is kept in the staging index,
    # which the staging catch-up writes, and not beside the tree.
    assert "verificationReport" not in request["artifacts"]
    assert submission.record().result["verification_report_left_out"] == (
        STAGED_REPORT_LEFT_OUT
    )


def test_a_built_tree_is_published_under_the_lock_and_recorded_as_the_result() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner()

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert runner.events == ["build", "lock taken", "publication", "lock released"]
    publication = runner.call("publication")["inputs"]["publication.json"]
    assert publication["worker"] == {"buildArtifactId": "a" * 64, "files": []}
    assert publication["makeLatest"] is False
    assert Path(publication["bundleDirectory"]).name == "trees"
    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "calibration-tree",
        "build_artifact_id": "a" * 64,
        "kind": "staging",
        "uploaded_parts": 7,
        "kept_parts": 0,
        "uploaded_source_files": 2,
        "kept_source_files": 1,
        "made_latest": False,
    }


def test_a_copy_stored_with_other_bytes_is_named_in_the_result() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(source_file_conflicts=["reformValidation"])

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().result.get("source_file_conflicts") == [
        "reformValidation"
    ]


def test_a_tree_already_stored_still_names_a_copy_that_differs() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Immutable calibration tree part already exists.",
        stored_manifest=stored_tree("staging"),
        source_file_conflicts=["parentBuildManifest"],
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    result = submission.record().result
    assert result["already_stored"] is True
    assert result.get("source_file_conflicts") == ["parentBuildManifest"]


def test_files_the_builder_refuses_reject_the_submission() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(build_exit=2, build_stderr="Unsupported schema " * 100)

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    rejection = submission.record().rejection
    assert rejection["code"] == "calibration_tree_unbuildable"
    assert rejection["message"].startswith("Unsupported schema")
    assert len(rejection["message"]) <= 500
    assert "publication" not in runner.events


@pytest.mark.parametrize("build_exit", [1, 3, 137])
def test_other_build_failures_return_the_job_for_another_attempt(
    build_exit: int,
) -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(build_exit=build_exit, build_stderr="Out of memory.")

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert "publication" not in runner.events


def test_an_entry_the_manifest_refuses_rejects_the_submission() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Calibration source already resolves to another build.",
    )

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    assert submission.record().rejection == {
        "code": "calibration_tree_refused",
        "message": "Calibration source already resolves to another build.",
    }


def test_a_rejected_tree_names_the_copies_that_differ() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Calibration source already resolves to another build.",
        source_file_conflicts=["reformValidation"],
    )

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    rejection = submission.record().rejection
    assert rejection["code"] == "calibration_tree_refused"
    assert "reformValidation" in rejection["message"]
    assert "already resolves to another build" in rejection["message"]


@pytest.mark.parametrize(
    "printed",
    ["not json", "[]", '{"sourceFileConflicts": "reformValidation"}', ""],
)
def test_a_refusal_s_other_output_names_no_copies(printed: str) -> None:
    submission = accepted(STAGED)
    message = "Calibration source already resolves to another build."
    runner = RecordingRunner(
        publication_exit=2, publication_stderr=message, publication_stdout=printed
    )

    submission.run(handler_with(runner))

    assert submission.record().rejection == {
        "code": "calibration_tree_refused",
        "message": message,
    }


def stored_tree(
    kind: str,
    *,
    build_artifact_id: str = "a" * 64,
    source_id: str | None = None,
    recorded_kind: str | None = None,
) -> dict[str, Any]:
    """The store's manifest holding one UK tree, as the manifest read prints it.

    By default the tree is the one the stand-in worker builds for ``RELEASED``
    or ``STAGED``: the same build ID, a hash of the source files it was built
    from, and the same release build or staged run. It records another commit
    and publication time, as the reconcile command records a build it reads
    from Hugging Face before the submission arrives. ``recorded_kind``
    replaces only the entry's ``kind``.
    """

    if source_id is None:
        source_id = f"{UK_DEFAULT_RELEASE}/{RUN_ID}" if kind == "release" else RUN_ID
    entry = {
        "buildArtifactId": build_artifact_id,
        "kind": recorded_kind or kind,
        "sourceId": source_id,
        "label": source_id if kind == "release" else UK_DEFAULT_RELEASE,
        "releaseId": source_id if kind == "release" else None,
        "stagingRunId": source_id if kind == "staging" else None,
        "hfRepo": UK_RELEASE_REPO,
        "hfCommitSha": "f" * 40,
        "treeSchemaVersion": 6,
        "indexSha256": "e" * 64,
        "indexBytes": 1000,
        "createdAt": "2026-10-19T08:33:23Z",
        "updatedAt": "2026-10-19T08:33:23Z",
    }
    return {
        "schemaVersion": 6,
        "countries": {"uk": {"latestReleaseBuildArtifactId": None, "builds": [entry]}},
    }


@pytest.mark.parametrize(
    ("submission_provenance", "kind"),
    [(STAGED, "staging"), (RELEASED, "release")],
    ids=["staging", "release"],
)
def test_a_refused_tree_already_stored_from_the_same_diagnostics_succeeds(
    submission_provenance: Mapping[str, Any], kind: str
) -> None:
    # Another writer (the reconcile command, the backfill or another
    # submission) stored this build's tree from the same files first, with
    # another time or label in its index, so the publication refuses this one
    # with exit 2.
    submission = accepted(submission_provenance)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr=(
            "Immutable calibration tree part already exists with different content."
        ),
        stored_manifest=stored_tree(kind),
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    assert submission.record().rejection is None
    assert submission.record().result == {
        "processed_by": "calibration-tree",
        "build_artifact_id": "a" * 64,
        "submitted_build_artifact_id": "a" * 64,
        "kind": kind,
        "already_stored": True,
        "made_latest": False,
    }
    # The store's manifest is read once the publication has refused the
    # build, after the manifest lock is released.
    assert runner.events[-3:] == ["publication", "lock released", "manifest read"]


def test_a_refused_staged_run_already_stored_from_other_files_succeeds() -> None:
    # The reconcile command can build a staged run from other files than its
    # submission's, so the stored tree has another build ID. The store keeps
    # one tree per staged run, so the submission's tree could never be stored;
    # it succeeds and names both IDs.
    submission = accepted(STAGED)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Calibration source already resolves to another build.",
        stored_manifest=stored_tree("staging", build_artifact_id="c" * 64),
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "calibration-tree",
        "build_artifact_id": "c" * 64,
        "submitted_build_artifact_id": "a" * 64,
        "kind": "staging",
        "already_stored": True,
        "made_latest": False,
    }


@pytest.mark.parametrize(
    ("submission_provenance", "stored"),
    [
        pytest.param(
            RELEASED,
            stored_tree("release", build_artifact_id="c" * 64),
            id="release-other-build-id",
        ),
        pytest.param(
            STAGED, stored_tree("staging", source_id=OTHER_BUILD), id="other-run"
        ),
        pytest.param(
            STAGED,
            stored_tree("staging", recorded_kind="release"),
            id="other-kind",
        ),
        pytest.param(STAGED, None, id="nothing-stored"),
        pytest.param(RELEASED, None, id="release-nothing-stored"),
    ],
)
def test_a_refused_tree_is_rejected_unless_the_store_holds_it(
    submission_provenance: Mapping[str, Any], stored: dict[str, Any] | None
) -> None:
    # Guards: these submissions are rejected before and after the change. A
    # release build's tree counts as stored only with the same build ID.
    submission = accepted(submission_provenance)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Calibration source already resolves to another build.",
        stored_manifest=stored,
    )

    submission.run(handler_with(runner))

    assert submission.record().status == "rejected"
    assert submission.record().rejection == {
        "code": "calibration_tree_refused",
        "message": "Calibration source already resolves to another build.",
    }


def test_a_refused_tree_whose_store_cannot_be_read_is_tried_again() -> None:
    # Whether the store holds the tree can't be told, so the attempt fails
    # rather than rejecting a submission whose tree may be stored.
    submission = accepted(STAGED)
    runner = RecordingRunner(
        publication_exit=2,
        publication_stderr="Calibration source already resolves to another build.",
        manifest_read_exit=3,
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert submission.record().rejection is None


@pytest.mark.parametrize("publication_exit", [1, 3])
def test_a_failed_publication_returns_the_job_for_another_attempt(
    publication_exit: int,
) -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(
        publication_exit=publication_exit, publication_stderr="Manifest changed."
    )

    outcome = submission.run(handler_with(runner))

    assert outcome is JobOutcome.RETRY
    assert runner.events[-1] == "lock released"


def test_the_builder_never_sees_the_blob_token_and_the_publication_does() -> None:
    runner = RecordingRunner()

    accepted(STAGED).run(
        handler_with(runner, size_limits={"CALIBRATION_TREE_MAX_GZIP_BYTES": "1000"})
    )

    build_env = runner.call("build")["env"]
    publication_env = runner.call("publication")["env"]
    assert set(build_env) == {"PATH", "LANG", "CALIBRATION_TREE_MAX_GZIP_BYTES"}
    assert build_env["LANG"] == "C.UTF-8"
    assert BLOB_TOKEN not in json.dumps(build_env)
    assert set(publication_env) == {
        "PATH",
        "LANG",
        "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN",
    }
    assert publication_env["CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN"] == BLOB_TOKEN
    assert runner.call("build")["argv"][:2] == ["/usr/local/bin/bun", "run"]


def test_each_attempt_builds_in_a_new_directory_that_is_removed_afterwards() -> None:
    submission = accepted(STAGED)
    runner = RecordingRunner(build_exit=3)

    submission.run(handler_with(runner))
    submission.run(handler_with(runner))

    request_files = [
        Path(next(arg for arg in call["argv"] if arg.endswith("request.json")))
        for call in runner.calls
    ]
    assert len(request_files) == 2
    assert request_files[0].parent != request_files[1].parent
    assert not any(path.parent.exists() for path in request_files)


def test_the_tree_handler_is_registered_only_where_its_blob_token_is_set() -> None:
    # The worker's one registry, which each handler module adds its own to.
    registry = importlib.import_module("telemetry_collector.handlers")

    without_token = registry.handlers_from_environment(engine=None, environ={})
    # The handler also reads releases.json, so it needs the read token too.
    with_token = registry.handlers_from_environment(
        engine=None,
        environ={
            "COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN": BLOB_TOKEN,
            TOKEN_VARIABLE: READ_TOKEN,
        },
    )

    assert trees().registered_handlers(engine=None, environ={}) == {}
    assert without_token == DEFAULT_HANDLERS
    assert with_token["orrery-inputs"] is DEFAULT_HANDLERS["orrery-inputs"]
    assert (
        with_token["calibration-diagnostics"]
        is not DEFAULT_HANDLERS["calibration-diagnostics"]
    )


def test_the_tree_handler_needs_the_read_token_beside_its_blob_token() -> None:
    with pytest.raises(HuggingFaceReadConfigurationError, match=TOKEN_VARIABLE):
        trees().registered_handlers(
            engine=None,
            environ={"COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN": BLOB_TOKEN},
        )


def test_the_tree_handler_cannot_be_made_without_a_hugging_face_reader() -> None:
    # A handler without one could build no release tree, so it is refused when
    # it is made rather than on each release build's attempt.
    @contextmanager
    def unused_lock() -> Iterator[None]:
        yield

    with pytest.raises(TypeError, match="reader"):
        trees().calibration_tree_handler(
            blob_token=BLOB_TOKEN, manifest_lock=unused_lock
        )


# The latest build, from releases.json ------------------------------------------


def published_make_latest(runner: RecordingRunner) -> bool:
    return runner.call("publication")["inputs"]["publication.json"]["makeLatest"]


def releases_record_reads(hugging_face: FakeHuggingFace) -> list[str]:
    return [
        request.url.path
        for request in hugging_face.requests
        if request.url.path.endswith("/releases.json")
    ]


def test_a_build_releases_json_names_current_becomes_the_latest() -> None:
    # Not the UK's default release in DEFAULT_RELEASES: only releases.json
    # can make this build the latest.
    hugging_face = uk_release_repo(
        releases_record(default=UK_DENSE_RELEASE, release=UK_DENSE_RELEASE)
    )
    runner = RecordingRunner()
    submission = accepted(
        provenance(f"releases/{UK_DENSE_RELEASE}/{RUN_ID}", release=UK_DENSE_RELEASE)
    )

    submission.run(handler_with(runner, hugging_face=hugging_face))

    assert submission.record().status == "succeeded"
    assert published_make_latest(runner) is True
    # Read at the head commit when the tree is built.
    assert releases_record_reads(hugging_face) == [
        f"/datasets/{UK_RELEASE_REPO}/resolve/{'c' * 40}/releases.json"
    ]


def test_a_build_releases_json_does_not_name_current_is_not_the_latest() -> None:
    # The UK's default release in DEFAULT_RELEASES, whose current build is
    # another one.
    hugging_face = uk_release_repo(
        releases_record(current=OTHER_BUILD, builds=(RUN_ID, OTHER_BUILD))
    )
    runner = RecordingRunner()
    submission = accepted(RELEASED)

    submission.run(handler_with(runner, hugging_face=hugging_face))

    assert submission.record().status == "succeeded"
    assert published_make_latest(runner) is False
    assert "latest_skipped" not in submission.record().result


def test_without_releases_json_the_default_release_rule_decides() -> None:
    hugging_face = uk_release_repo(record=None)
    default_runner = RecordingRunner()
    other_runner = RecordingRunner()

    accepted(RELEASED).run(handler_with(default_runner, hugging_face=hugging_face))
    accepted(
        provenance(f"releases/{UK_DENSE_RELEASE}/{RUN_ID}", release=UK_DENSE_RELEASE)
    ).run(handler_with(other_runner, hugging_face=hugging_face))

    assert published_make_latest(default_runner) is True
    assert published_make_latest(other_runner) is False
    assert len(releases_record_reads(hugging_face)) == 2


# Each record names RUN_ID as the current build of the UK's default release, so
# only the broken rule keeps it from becoming the latest.
ACCEPTED_RECORD = releases_record()


@pytest.mark.parametrize(
    ("refused_record", "reason"),
    [
        (
            releases_record(current="uk-frs-calibration-attempt-unlisted"),
            "is not listed",
        ),
        (releases_record(default="microcosm-uk-unlisted"), "is not listed"),
        (
            json.dumps({"schema_version": 2, "default": None, "releases": {}}).encode(),
            "schema_version must be 1",
        ),
        (b"not json", "not a readable JSON document"),
        # Whitespace after the record keeps it valid JSON, over 4 MiB.
        (ACCEPTED_RECORD + b" " * (4 * 1024 * 1024), "larger than 4194304 bytes"),
        (releases_record(withdrawn=(RUN_ID,)), "is withdrawn"),
        (
            json.dumps({**json.loads(ACCEPTED_RECORD), "notes": "extra"}).encode(),
            "must have exactly default, releases, schema_version",
        ),
        # Python's True equals 1, which the record's rule does not accept.
        (
            ACCEPTED_RECORD.replace(b'"schema_version": 1', b'"schema_version": true'),
            "schema_version must be 1",
        ),
        (
            ACCEPTED_RECORD.replace(b'"national"', b'"nation\xffal"'),
            "not a readable JSON document",
        ),
        (
            ACCEPTED_RECORD.replace(b'"schema_version": 1', b'"schema_version": NaN'),
            "not a readable JSON document",
        ),
    ],
    ids=[
        "unlisted-current",
        "unlisted-default",
        "schema-2",
        "not-json",
        "over-4-mib",
        "withdrawn-current",
        "extra-key",
        "boolean-schema-version",
        "invalid-utf-8",
        "nan",
    ],
)
def test_a_releases_json_the_rules_refuse_publishes_without_moving_the_latest(
    refused_record: bytes, reason: str
) -> None:
    hugging_face = uk_release_repo(refused_record)
    runner = RecordingRunner()
    submission = accepted(RELEASED)

    submission.run(handler_with(runner, hugging_face=hugging_face))

    assert submission.record().status == "succeeded"
    assert published_make_latest(runner) is False
    result = submission.record().result
    assert result["latest_skipped"] == "releases_record_refused"
    assert reason in result["latest_skipped_reason"]


def test_the_accepted_record_the_refusals_change_makes_the_build_the_latest() -> None:
    runner = RecordingRunner()

    accepted(RELEASED).run(
        handler_with(runner, hugging_face=uk_release_repo(ACCEPTED_RECORD))
    )

    assert published_make_latest(runner) is True


def test_releases_json_is_read_under_the_lock_just_before_the_publication() -> None:
    # Read under the lock the releases-record handler also takes, so a build
    # made current while this tree was being built is never missed.
    hugging_face = uk_release_repo(releases_record())
    runner = RecordingRunner()
    record_reads_in(runner.events, hugging_face)

    accepted(RELEASED).run(handler_with(runner, hugging_face=hugging_face))

    assert runner.events == [
        "build",
        "lock taken",
        *HEAD_READS,
        "publication",
        "lock released",
    ]
    assert published_make_latest(runner) is True


@pytest.mark.parametrize("status_code", [401, 429, 500, 503])
def test_a_failed_head_commit_read_returns_the_job_before_anything_is_published(
    status_code: int,
) -> None:
    hugging_face = uk_release_repo(releases_record())
    hugging_face.datasets[UK_RELEASE_REPO].forced_status = status_code
    runner = RecordingRunner()
    submission = accepted(RELEASED)

    outcome = submission.run(handler_with(runner, hugging_face=hugging_face))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert [call["step"] for call in runner.calls] == ["build"]


@pytest.mark.parametrize(
    "answer",
    [(401, None), (429, None), (500, None), (503, None)]
    # A 404 for the repo or the revision is not a repo without releases.json.
    + [(404, "RepoNotFound"), (404, "RevisionNotFound")],
    ids=["401", "429", "500", "503", "404-repo", "404-revision"],
)
def test_a_failed_read_of_releases_json_itself_returns_the_job_before_anything_is_published(
    answer: tuple[int, str | None],
) -> None:
    hugging_face = uk_release_repo(releases_record())
    hugging_face.datasets[UK_RELEASE_REPO].file_answers["releases.json"] = answer
    runner = RecordingRunner()
    submission = accepted(RELEASED)

    outcome = submission.run(handler_with(runner, hugging_face=hugging_face))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert [call["step"] for call in runner.calls] == ["build"]
    # The head commit was read, and then the record at it.
    assert [request.url.path for request in hugging_face.requests] == [
        f"/api/datasets/{UK_RELEASE_REPO}",
        f"/datasets/{UK_RELEASE_REPO}/resolve/{'c' * 40}/releases.json",
    ]


def test_a_404_without_an_error_code_means_the_repo_has_no_record() -> None:
    hugging_face = uk_release_repo(releases_record())
    hugging_face.datasets[UK_RELEASE_REPO].file_answers["releases.json"] = (404, None)
    runner = RecordingRunner()
    submission = accepted(RELEASED)

    submission.run(handler_with(runner, hugging_face=hugging_face))

    assert submission.record().status == "succeeded"
    # DEFAULT_RELEASES's rule: a build of the UK's default release.
    assert published_make_latest(runner) is True


def test_a_staged_bundle_reads_nothing_from_hugging_face() -> None:
    hugging_face = uk_release_repo(releases_record())
    runner = RecordingRunner()

    accepted(STAGED).run(handler_with(runner, hugging_face=hugging_face))

    assert hugging_face.requests == []
    assert published_make_latest(runner) is False


# The latest after a change of releases.json (releases-record) -------------------

#: The commit that wrote a submitted releases.json.
RECORD_COMMIT = "fedcba9876543210fedcba9876543210fedcba98"
LATEST_RESULT_KEYS = {
    "processed_by",
    "current_build",
    "build_artifact_id",
    "made_latest",
    "latest_moved",
    "releases_record",
}
#: What the handler's copy of the head's releases.json reports.
STORED_UK_RECORD = {
    "outcome": "stored",
    "hf_repo": UK_RELEASE_REPO,
    "hf_commit": "c" * 40,
    "has_record": True,
}


def two_release_record(
    *, national_current: str | None, dense_current: str | None
) -> bytes:
    """A releases.json with the UK's national (default) and dense releases."""

    builds = {
        build: {"published_at": "2026-10-20T09:00:00Z", "withdrawn": False}
        for build in (RUN_ID, OTHER_BUILD)
    }
    return json.dumps(
        {
            "schema_version": 1,
            "default": UK_DEFAULT_RELEASE,
            "releases": {
                UK_DEFAULT_RELEASE: {
                    "role": "national",
                    "current": national_current,
                    "builds": builds,
                },
                UK_DENSE_RELEASE: {
                    "role": "dense",
                    "current": dense_current,
                    "builds": builds,
                },
            },
        }
    ).encode()


def accepted_releases_record(
    record: bytes,
    *,
    release: str = UK_DEFAULT_RELEASE,
    build: str = RUN_ID,
    repo: str = UK_RELEASE_REPO,
    country_code: str = "UK",
    promotion: Mapping[str, Any] | None = None,
) -> Accepted:
    """A releases-record submission of ``record``, after ``build`` was made current.

    With ``promotion``, its provenance names the change as ``promotion``.
    """

    assert "releases-record" in ROLE_RULES
    submission = releases_record_submission()
    submission["provenance"] = {
        "run_id": "uk-promotion-20261113T120000Z",
        "build_id": build,
        "country_code": country_code,
        "release": release,
        "huggingface": {
            "repo": repo,
            "commit": RECORD_COMMIT,
            "folder": f"releases/{release}/{build}",
        },
    }
    if promotion is not None:
        submission["provenance"]["promotion"] = dict(promotion)
    return accepted_submission(submission, {"releases.json": record})


def latest_handler_with(
    runner: RecordingRunner, hugging_face: FakeHuggingFace, **settings: Any
) -> Any:
    """The releases-record handler, reading Hugging Face from ``hugging_face``.

    Every read and the lock are recorded in ``runner.events``.
    """

    module = trees()
    assert hasattr(module, "calibration_tree_latest_handler")

    @contextmanager
    def recorded_lock() -> Iterator[None]:
        runner.events.append("lock taken")
        yield
        runner.events.append("lock released")

    record_reads_in(runner.events, hugging_face)
    return module.calibration_tree_latest_handler(
        blob_token=BLOB_TOKEN,
        manifest_lock=recorded_lock,
        bun="/usr/local/bin/bun",
        run_command=runner,
        reader=HuggingFaceReader(
            HuggingFaceReadSettings(token=READ_TOKEN), client=hugging_face.client()
        ),
        **settings,
    )


def test_a_releases_record_moves_the_latest_to_the_current_build_under_the_lock() -> (
    None
):
    record = releases_record()
    hugging_face = uk_release_repo(record)
    runner = RecordingRunner()
    submission = accepted_releases_record(record)

    submission.run(latest_handler_with(runner, hugging_face))

    assert submission.record().status == "succeeded"
    assert runner.events == [
        "lock taken",
        *HEAD_READS,
        "latest",
        "lock released",
        # The copy of releases.json follows, outside the manifest lock.
        "record copy read",
        *HEAD_READS,
        "record copy write",
    ]
    latest = runner.call("latest")
    assert latest["argv"][:3] == [
        "/usr/local/bin/bun",
        "run",
        str(trees().PACKAGE_DIRECTORY / "src" / "calibration-tree-latest.ts"),
    ]
    assert latest["inputs"]["latest.json"] == {
        "country": "uk",
        "releaseId": f"{UK_DEFAULT_RELEASE}/{RUN_ID}",
    }
    # Only the store's token and the base settings, as for the publication.
    assert latest["env"]["CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN"] == BLOB_TOKEN
    assert set(latest["env"]) == {
        "PATH",
        "LANG",
        "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN",
    }
    assert submission.record().result == {
        "processed_by": "calibration-tree-latest",
        "current_build": f"{UK_DEFAULT_RELEASE}/{RUN_ID}",
        "build_artifact_id": "b" * 64,
        "made_latest": True,
        "latest_moved": True,
        "releases_record": STORED_UK_RECORD,
    }


def test_the_latest_follows_the_head_s_record_over_the_submitted_one() -> None:
    # The submitted record made RUN_ID current; a later change made
    # OTHER_BUILD current, and the head's record decides.
    submitted = releases_record(builds=(RUN_ID, OTHER_BUILD))
    hugging_face = uk_release_repo(
        releases_record(current=OTHER_BUILD, builds=(RUN_ID, OTHER_BUILD))
    )
    runner = RecordingRunner()
    submission = accepted_releases_record(submitted)

    submission.run(latest_handler_with(runner, hugging_face))

    assert runner.call("latest")["inputs"]["latest.json"]["releaseId"] == (
        f"{UK_DEFAULT_RELEASE}/{OTHER_BUILD}"
    )
    assert submission.record().result["current_build"] == (
        f"{UK_DEFAULT_RELEASE}/{OTHER_BUILD}"
    )


def test_a_change_to_another_release_follows_the_default_release() -> None:
    # Making a dense build current leaves the national (default) release's
    # current build as the latest.
    record = two_release_record(national_current=OTHER_BUILD, dense_current=RUN_ID)
    hugging_face = uk_release_repo(record)
    runner = RecordingRunner()
    submission = accepted_releases_record(record, release=UK_DENSE_RELEASE)

    submission.run(latest_handler_with(runner, hugging_face))

    assert submission.record().status == "succeeded"
    assert runner.call("latest")["inputs"]["latest.json"]["releaseId"] == (
        f"{UK_DEFAULT_RELEASE}/{OTHER_BUILD}"
    )


def test_a_build_already_the_latest_is_left_as_it_is() -> None:
    record = releases_record()
    runner = RecordingRunner(
        latest_answer={
            "country": "uk",
            "releaseId": f"{UK_DEFAULT_RELEASE}/{RUN_ID}",
            "buildArtifactId": "b" * 64,
            "moved": False,
        }
    )
    submission = accepted_releases_record(record)

    submission.run(latest_handler_with(runner, uk_release_repo(record)))

    result = submission.record().result
    assert result["made_latest"] is True
    assert result["latest_moved"] is False
    assert "latest_unchanged" not in result


def test_a_current_build_without_a_recorded_tree_leaves_the_latest() -> None:
    # Its tree may still be building; that build then reads releases.json
    # under the same lock and becomes the latest itself.
    record = releases_record()
    runner = RecordingRunner(
        latest_exit=2,
        latest_stderr="The manifest records no uk release build "
        f"{UK_DEFAULT_RELEASE}/{RUN_ID}.",
    )
    submission = accepted_releases_record(record)

    submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "calibration-tree-latest",
        "current_build": f"{UK_DEFAULT_RELEASE}/{RUN_ID}",
        "build_artifact_id": None,
        "made_latest": False,
        "latest_moved": False,
        "latest_unchanged": "no_recorded_tree",
        "latest_unchanged_reason": "The manifest records no uk release build "
        f"{UK_DEFAULT_RELEASE}/{RUN_ID}.",
        "releases_record": STORED_UK_RECORD,
    }


@pytest.mark.parametrize(
    ("head_record", "unchanged", "reason"),
    [
        (None, "no_releases_record", None),
        (releases_record(withdrawn=(RUN_ID,)), "releases_record_refused", "withdrawn"),
        (releases_record(current=None), "no_current_build", None),
        (releases_record(default=None), "no_current_build", None),
    ],
    ids=["no-record", "refused-record", "no-current-build", "no-default-release"],
)
def test_a_head_record_naming_no_usable_current_build_leaves_the_latest(
    head_record: bytes | None, unchanged: str, reason: str | None
) -> None:
    runner = RecordingRunner()
    submission = accepted_releases_record(releases_record())

    submission.run(latest_handler_with(runner, uk_release_repo(head_record)))

    assert submission.record().status == "succeeded"
    assert "latest" not in runner.events
    result = submission.record().result
    assert result["latest_unchanged"] == unchanged
    assert result["current_build"] is None
    assert result["made_latest"] is False
    assert result["latest_moved"] is False
    if reason is None:
        assert set(result) == LATEST_RESULT_KEYS | {"latest_unchanged"}
    else:
        assert reason in result["latest_unchanged_reason"]


@pytest.mark.parametrize(
    "answer",
    [("forced", 500), ("forced", 429), ("forced", 401)]
    + [("file", (500, None)), ("file", (404, "RepoNotFound"))]
    + [("file", (404, "RevisionNotFound"))],
    ids=[
        "head-500",
        "head-429",
        "head-401",
        "file-500",
        "file-404-repo",
        "file-404-revision",
    ],
)
def test_a_failed_read_of_the_head_s_record_returns_the_job(
    answer: tuple[str, Any],
) -> None:
    record = releases_record()
    hugging_face = uk_release_repo(record)
    where, value = answer
    if where == "forced":
        hugging_face.datasets[UK_RELEASE_REPO].forced_status = value
    else:
        hugging_face.datasets[UK_RELEASE_REPO].file_answers["releases.json"] = value
    runner = RecordingRunner()
    submission = accepted_releases_record(record)

    outcome = submission.run(latest_handler_with(runner, hugging_face))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert "latest" not in runner.events


@pytest.mark.parametrize(
    ("exit_code", "stdout"),
    [(3, None), (1, None), (0, "not json"), (0, '["not", "an", "object"]')],
    ids=["store-error", "request-error", "no-json", "not-an-object"],
)
def test_other_failures_of_the_latest_command_return_the_job(
    exit_code: int, stdout: str | None
) -> None:
    record = releases_record()
    runner = RecordingRunner(
        latest_exit=exit_code, latest_stderr="store error", latest_stdout=stdout
    )
    submission = accepted_releases_record(record)

    outcome = submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"


@pytest.mark.parametrize(
    ("submitted", "code"),
    [
        (b"not json", "releases_record_refused"),
        (releases_record(withdrawn=(RUN_ID,)), "releases_record_refused"),
        # Another build is its release's current build.
        (
            releases_record(current=OTHER_BUILD, builds=(RUN_ID, OTHER_BUILD)),
            "provenance_mismatch",
        ),
        # Its release is not in the record.
        (
            releases_record(release=UK_DENSE_RELEASE, default=None),
            "provenance_mismatch",
        ),
    ],
    ids=["not-json", "refused", "another-current-build", "release-not-listed"],
)
def test_a_submitted_record_that_does_not_make_its_build_current_is_rejected(
    submitted: bytes, code: str
) -> None:
    hugging_face = uk_release_repo(releases_record())
    runner = RecordingRunner()
    submission = accepted_releases_record(submitted)

    submission.run(latest_handler_with(runner, hugging_face))

    assert submission.record().status == "rejected"
    assert submission.record().rejection["code"] == code
    assert hugging_face.requests == []
    assert runner.calls == []


def test_a_releases_record_from_a_repo_not_registered_is_rejected() -> None:
    record = releases_record()
    hugging_face = uk_release_repo(record)
    runner = RecordingRunner()
    # The UK's staging repo holds staged bundles, never releases.json.
    submission = accepted_releases_record(
        record, repo="policyengine/populace-uk-staging"
    )

    submission.run(latest_handler_with(runner, hugging_face))

    assert submission.record().status == "rejected"
    assert submission.record().rejection["code"] == "repo_not_registered"
    assert hugging_face.requests == []


def test_a_releases_record_of_a_country_not_registered_stays_in_intake_storage() -> (
    None
):
    record = releases_record()
    hugging_face = uk_release_repo(record)
    runner = RecordingRunner()
    submission = accepted_releases_record(
        record, repo="policyengine/populace-fr", country_code="FR"
    )

    submission.run(latest_handler_with(runner, hugging_face))

    assert submission.record().status == "succeeded"
    assert submission.record().result == {
        "processed_by": "intake-only",
        "verified_files": 1,
        "reason": "country_not_registered",
    }
    assert hugging_face.requests == []


def test_the_releases_record_handler_is_registered_beside_the_tree_handler() -> None:
    registry = importlib.import_module("telemetry_collector.handlers")
    environ = {
        "COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN": BLOB_TOKEN,
        TOKEN_VARIABLE: READ_TOKEN,
    }

    without_token = registry.handlers_from_environment(engine=None, environ={})
    with_token = registry.handlers_from_environment(engine=None, environ=environ)

    assert "releases-record" in DEFAULT_HANDLERS
    assert without_token.get("releases-record") is DEFAULT_HANDLERS.get(
        "releases-record"
    )
    assert set(trees().registered_handlers(engine=None, environ=environ)) == {
        "calibration-diagnostics",
        "releases-record",
    }
    assert with_token["releases-record"] is not DEFAULT_HANDLERS["releases-record"]


# Every country the collector lists ----------------------------------------------

US_RECORD = releases_record(
    default=US_DEFAULT_RELEASE,
    release=US_DEFAULT_RELEASE,
    current=US_BUILD,
    builds=(US_BUILD,),
)


def test_a_us_build_releases_json_names_current_becomes_the_us_latest() -> None:
    # DEFAULT_RELEASES names no US release: only releases.json decides.
    runner = RecordingRunner()
    submission = accepted(
        provenance(
            f"releases/{US_DEFAULT_RELEASE}/{US_BUILD}",
            release=US_DEFAULT_RELEASE,
            repo=US_RELEASE_REPO,
            country_code="US",
        )
        | {"build_id": US_BUILD}
    )

    submission.run(
        handler_with(runner, hugging_face=release_repo(US_RELEASE_REPO, US_RECORD))
    )

    assert submission.record().status == "succeeded"
    assert published_make_latest(runner) is True


def test_a_be_build_without_releases_json_does_not_become_the_latest() -> None:
    # Without releases.json, DEFAULT_RELEASES decides, and it names no BE
    # release yet.
    runner = RecordingRunner()
    submission = accepted(
        provenance(
            f"releases/{BE_RELEASE}/{RUN_ID}",
            release=BE_RELEASE,
            repo=BE_RELEASE_REPO,
            country_code="BE",
        )
    )

    submission.run(
        handler_with(runner, hugging_face=release_repo(BE_RELEASE_REPO, None))
    )

    assert submission.record().status == "succeeded"
    assert published_make_latest(runner) is False


def test_a_us_releases_record_moves_the_us_latest() -> None:
    runner = RecordingRunner()
    submission = accepted_releases_record(
        US_RECORD,
        release=US_DEFAULT_RELEASE,
        build=US_BUILD,
        repo=US_RELEASE_REPO,
        country_code="US",
    )

    submission.run(
        latest_handler_with(runner, release_repo(US_RELEASE_REPO, US_RECORD))
    )

    assert submission.record().status == "succeeded"
    assert runner.call("latest")["inputs"]["latest.json"] == {
        "country": "us",
        "releaseId": f"{US_DEFAULT_RELEASE}/{US_BUILD}",
    }
    assert submission.record().result["made_latest"] is True


def test_a_be_releases_record_without_releases_json_at_the_head_leaves_the_latest() -> (
    None
):
    record = releases_record(
        default=BE_RELEASE, release=BE_RELEASE, current=RUN_ID, builds=(RUN_ID,)
    )
    runner = RecordingRunner()
    submission = accepted_releases_record(
        record, release=BE_RELEASE, repo=BE_RELEASE_REPO, country_code="BE"
    )

    submission.run(latest_handler_with(runner, release_repo(BE_RELEASE_REPO, None)))

    assert submission.record().status == "succeeded"
    assert submission.record().result["latest_unchanged"] == "no_releases_record"
    assert "latest" not in runner.events
    # The stored copy now says the repo has no record at its head.
    assert submission.record().result["releases_record"]["has_record"] is False
    assert runner.call("record copy write")["record"] is None


# The stored copy of releases.json -----------------------------------------------

# Promotion records -------------------------------------------------------------

REPORT_SHA256 = "9" * 64


def promotion(**changes: Any) -> dict[str, Any]:
    """A promotion of ``RUN_ID`` over ``OTHER_BUILD``, naming its report."""

    return {
        "change": "promote",
        "previous_current": OTHER_BUILD,
        "withdrawn_build": None,
        "verification_report_sha256": REPORT_SHA256,
        "forced_reason": None,
        **changes,
    }


def test_a_promotion_is_stored_beside_the_releases_json_copy() -> None:
    record = releases_record(builds=(RUN_ID, OTHER_BUILD))
    hugging_face = uk_release_repo(record)
    runner = RecordingRunner()
    promoted = promotion(forced_reason="The verification failed on a known target.")
    submission = accepted_releases_record(record, promotion=promoted)

    outcome = submission.run(latest_handler_with(runner, hugging_face))

    assert outcome is JobOutcome.FINISHED
    assert submission.record().status == "succeeded"
    # Stored once the submitted record is checked, before releases.json is
    # followed and copied.
    assert runner.events == [
        "promotion record",
        "lock taken",
        *HEAD_READS,
        "latest",
        "lock released",
        "record copy read",
        *HEAD_READS,
        "record copy write",
    ]
    stored = runner.call("promotion record")
    script = trees().PACKAGE_DIRECTORY / "src" / "calibration-tree-promotion-records.ts"
    assert stored["argv"][:4] == ["/usr/local/bin/bun", "run", str(script), "write"]
    assert stored["env"] == {
        "PATH": stored["env"]["PATH"],
        "LANG": stored["env"]["LANG"],
        "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN": BLOB_TOKEN,
    }
    [request] = stored["inputs"].values()
    assert request == {
        "country": "uk",
        "release": UK_DEFAULT_RELEASE,
        "build": RUN_ID,
        "submissionId": submission.submission_id,
        "acceptedAt": ACCEPTED_AT,
        "hfRepo": UK_RELEASE_REPO,
        "hfCommitSha": RECORD_COMMIT,
        "promotion": promoted,
    }
    result = submission.record().result
    assert set(result) == LATEST_RESULT_KEYS | {"promotion_record"}
    assert result["promotion_record"] == {
        "outcome": "stored",
        "path": f"calibration-tree-sources/uk/promotions/{UK_DEFAULT_RELEASE}/"
        f"{RUN_ID}.json",
    }


def test_a_withdrawal_is_stored_under_the_withdrawn_build() -> None:
    # Withdrawing OTHER_BUILD, the current build, made RUN_ID current again.
    record = releases_record(builds=(RUN_ID, OTHER_BUILD), withdrawn=(OTHER_BUILD,))
    runner = RecordingRunner(promotion_record_outcome="replaced")
    withdrawn = promotion(
        change="withdraw",
        withdrawn_build=OTHER_BUILD,
        verification_report_sha256=None,
    )
    submission = accepted_releases_record(record, promotion=withdrawn)

    outcome = submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert outcome is JobOutcome.FINISHED
    [request] = runner.call("promotion record")["inputs"].values()
    assert request["build"] == OTHER_BUILD
    assert request["promotion"] == withdrawn
    assert submission.record().result["promotion_record"] == {
        "outcome": "replaced",
        "path": f"calibration-tree-sources/uk/promotions/{UK_DEFAULT_RELEASE}/"
        f"{OTHER_BUILD}.json",
    }


@pytest.mark.parametrize(
    "submitted",
    [
        releases_record(builds=(RUN_ID, OTHER_BUILD)),
        releases_record(builds=(RUN_ID,)),
    ],
    ids=["listed-but-not-withdrawn", "not-listed"],
)
def test_a_withdrawn_build_the_record_does_not_mark_withdrawn_is_rejected(
    submitted: bytes,
) -> None:
    hugging_face = uk_release_repo(submitted)
    runner = RecordingRunner()
    withdrawn = promotion(
        change="withdraw",
        withdrawn_build=OTHER_BUILD,
        verification_report_sha256=None,
    )
    submission = accepted_releases_record(submitted, promotion=withdrawn)

    submission.run(latest_handler_with(runner, hugging_face))

    assert submission.record().status == "rejected"
    assert submission.record().rejection["code"] == "provenance_mismatch"
    assert submission.record().rejection["message"] == (
        f"The submitted releases.json does not list {OTHER_BUILD} of "
        f"{UK_DEFAULT_RELEASE} as withdrawn."
    )
    assert hugging_face.requests == []
    assert runner.calls == []


def test_a_failed_promotion_record_returns_the_job_before_the_latest_moves() -> None:
    record = releases_record(builds=(RUN_ID, OTHER_BUILD))
    runner = RecordingRunner(promotion_record_exit=3)
    submission = accepted_releases_record(record, promotion=promotion())

    outcome = submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    assert runner.events == ["promotion record"]


COPY_COMMAND = "calibration-tree-releases-record-copy.ts"
HEAD = "c" * 40
NEWER_HEAD = "d" * 40
STORED_ETAG = '"etag-stored"'


@dataclass
class StoredRecordCopy:
    """Stands in for the package's copy command and the one object it keeps.

    A write succeeds only when its ``expectedEtag`` is the object's ETag, as
    the store's conditional write does; otherwise it exits 4.
    """

    commit: str | None = None
    etag: str | None = None
    has_record: bool | None = None
    record: bytes | None = None
    read_exit: int = 0
    read_stdout: str | None = None
    #: Exit codes for the next writes, before the store is consulted.
    write_exits: list[int] = field(default_factory=list)
    write_stdout: str | None = None
    #: Runs once, during the next write, as another execution would.
    before_write: Callable[[], None] | None = None
    raises: BaseException | None = None
    events: list[str] = field(default_factory=list)
    writes: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    versions: int = 0

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        assert Path(argv[2]).name == COPY_COMMAND
        self.calls.append({"argv": list(argv), "env": dict(env), "timeout": timeout})
        if self.raises is not None:
            raise self.raises
        if argv[3] == "read":
            return self._read(argv)
        assert argv[3] == "write"
        return self._write(argv)

    def _read(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.events.append("store read")
        version = {
            "country": argv[4],
            "etag": self.etag,
            "hfCommitSha": self.commit,
            "hasRecord": self.has_record,
        }
        stdout = json.dumps(version) if self.read_stdout is None else self.read_stdout
        return subprocess.CompletedProcess(argv, self.read_exit, stdout, "read failed")

    def _write(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.events.append("store write")
        request = json.loads(Path(argv[4]).read_text())
        record_file = request["recordFile"]
        record = None if record_file is None else Path(record_file).read_bytes()
        self.writes.append({**request, "record": record})
        hook, self.before_write = self.before_write, None
        if hook is not None:
            hook()
        if self.write_exits:
            exit_code = self.write_exits.pop(0)
            if exit_code != 0:
                return subprocess.CompletedProcess(argv, exit_code, "", "write failed")
        if request["expectedEtag"] != self.etag:
            return subprocess.CompletedProcess(argv, 4, "", "The copy changed.")
        self.versions += 1
        self.etag = f'"etag-{self.versions}"'
        self.commit = request["hfCommitSha"]
        self.has_record = record is not None
        self.record = record
        written = {
            "country": request["country"],
            "hfCommitSha": self.commit,
            "hasRecord": self.has_record,
            "sha256": None,
            "etag": self.etag,
        }
        stdout = json.dumps(written) if self.write_stdout is None else self.write_stdout
        return subprocess.CompletedProcess(argv, 0, stdout, "")


def copy_with(
    store: StoredRecordCopy,
    hugging_face: FakeHuggingFace,
    country: str = "uk",
    **options: Any,
) -> Any:
    """``copy_releases_record`` for ``country``, against the stand-ins."""

    module = trees()
    assert hasattr(module, "copy_releases_record")
    assert set(options) <= set(
        inspect.signature(module.copy_releases_record).parameters
    )
    return module.copy_releases_record(
        country,
        blob_token=BLOB_TOKEN,
        reader=HuggingFaceReader(
            HuggingFaceReadSettings(token=READ_TOKEN), client=hugging_face.client()
        ),
        bun="/usr/local/bin/bun",
        run_command=store,
        **options,
    )


def test_the_first_copy_holds_the_head_s_exact_bytes() -> None:
    record = releases_record() + b"\n\n"
    store = StoredRecordCopy()

    copied = copy_with(store, uk_release_repo(record))

    assert copied.result() == STORED_UK_RECORD
    [write] = store.writes
    assert write["country"] == "uk"
    assert write["hfRepo"] == UK_RELEASE_REPO
    assert write["hfCommitSha"] == HEAD
    assert write["expectedEtag"] is None
    assert write["record"] == record
    assert (store.commit, store.record) == (HEAD, record)


def test_the_copy_command_gets_only_the_store_s_token() -> None:
    store = StoredRecordCopy()

    copy_with(store, uk_release_repo(releases_record()))

    script = str(trees().PACKAGE_DIRECTORY / "src" / COPY_COMMAND)
    assert store.calls[0]["argv"] == ["/usr/local/bin/bun", "run", script, "read", "uk"]
    assert store.calls[1]["argv"][:4] == ["/usr/local/bin/bun", "run", script, "write"]
    for call in store.calls:
        assert call["env"]["CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN"] == BLOB_TOKEN
        assert set(call["env"]) == {
            "PATH",
            "LANG",
            "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN",
        }


def test_the_stored_version_is_read_before_the_head() -> None:
    # The order that stops an older execution: a write that succeeds saw the
    # previous write's version before it read the head.
    store = StoredRecordCopy()
    hugging_face = uk_release_repo(releases_record())
    record_reads_in(store.events, hugging_face)

    copy_with(store, hugging_face)

    assert store.events == ["store read", *HEAD_READS, "store write"]


def test_a_copy_already_at_the_head_is_left_as_it_is() -> None:
    store = StoredRecordCopy(commit=HEAD, etag=STORED_ETAG, has_record=True)
    hugging_face = uk_release_repo(releases_record())
    record_reads_in(store.events, hugging_face)

    copied = copy_with(store, hugging_face)

    assert copied.result() == {**STORED_UK_RECORD, "outcome": "unchanged"}
    assert store.events == ["store read", f"read /api/datasets/{UK_RELEASE_REPO}"]
    assert store.writes == []


def test_a_newer_head_replaces_only_the_version_read_even_with_the_same_file() -> None:
    record = releases_record()
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, has_record=True)

    copied = copy_with(store, uk_release_repo(record))

    assert copied.outcome == "stored"
    assert [write["expectedEtag"] for write in store.writes] == [STORED_ETAG]
    assert store.commit == HEAD


def test_a_repo_without_releases_json_gets_a_copy_saying_so() -> None:
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, has_record=True)

    copied = copy_with(store, release_repo(BE_RELEASE_REPO, None), "be")

    assert copied.result() == {
        "outcome": "stored",
        "hf_repo": BE_RELEASE_REPO,
        "hf_commit": HEAD,
        "has_record": False,
    }
    assert store.writes[0]["recordFile"] is None
    assert store.has_record is False


def test_a_record_the_rules_refuse_leaves_the_last_accepted_copy() -> None:
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, has_record=True)
    refused = releases_record(withdrawn=(RUN_ID,))

    copied = copy_with(store, uk_release_repo(refused))

    result = copied.result()
    assert "withdrawn" in result.pop("reason")
    assert result == {
        "outcome": "refused",
        "hf_repo": UK_RELEASE_REPO,
        "hf_commit": HEAD,
        "has_record": None,
    }
    assert store.writes == []
    assert (store.commit, store.etag) == (NEWER_HEAD, STORED_ETAG)


def test_a_record_the_package_refuses_leaves_the_last_accepted_copy() -> None:
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, write_exits=[2])

    copied = copy_with(store, uk_release_repo(releases_record()))

    assert copied.outcome == "refused"
    assert copied.reason == "write failed"
    assert store.commit == NEWER_HEAD


def test_a_dry_run_says_a_newer_head_would_be_stored_and_writes_nothing() -> None:
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, has_record=True)

    copied = copy_with(store, uk_release_repo(releases_record()), dry_run=True)

    assert copied.result() == {**STORED_UK_RECORD, "outcome": "would_store"}
    assert store.writes == []
    assert [call["argv"][3] for call in store.calls] == ["read"]
    assert (store.commit, store.etag) == (NEWER_HEAD, STORED_ETAG)


def test_a_dry_run_finds_a_copy_already_at_the_head_unchanged() -> None:
    store = StoredRecordCopy(commit=HEAD, etag=STORED_ETAG, has_record=True)

    copied = copy_with(store, uk_release_repo(releases_record()), dry_run=True)

    assert copied.result() == {**STORED_UK_RECORD, "outcome": "unchanged"}
    assert store.writes == []


def test_a_dry_run_reports_a_record_the_rules_refuse_and_writes_nothing() -> None:
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, has_record=True)
    refused = releases_record(withdrawn=(RUN_ID,))

    copied = copy_with(store, uk_release_repo(refused), dry_run=True)

    assert copied.outcome == "refused"
    assert "withdrawn" in copied.reason
    assert store.writes == []


def test_a_dry_run_of_a_repo_without_releases_json_would_store_a_copy_saying_so() -> (
    None
):
    store = StoredRecordCopy()

    copied = copy_with(store, release_repo(BE_RELEASE_REPO, None), "be", dry_run=True)

    assert copied.result() == {
        "outcome": "would_store",
        "hf_repo": BE_RELEASE_REPO,
        "hf_commit": HEAD,
        "has_record": False,
    }
    assert store.writes == []
    assert [call["argv"][3] for call in store.calls] == ["read"]


def test_an_older_execution_cannot_replace_a_newer_copy() -> None:
    older = releases_record()
    newer = releases_record(withdrawn=(), builds=(RUN_ID, OTHER_BUILD))
    hugging_face = uk_release_repo(older)
    dataset = hugging_face.datasets[UK_RELEASE_REPO]
    store = StoredRecordCopy()

    def newer_execution_finishes_first() -> None:
        dataset.head_commit = NEWER_HEAD
        dataset.files["releases.json"] = newer
        assert copy_with(store, hugging_face).outcome == "stored"

    store.before_write = newer_execution_finishes_first

    copied = copy_with(store, hugging_face)

    # The older execution's write was refused, and it then found the newer
    # copy already at the head.
    assert copied.outcome == "unchanged"
    assert copied.hf_commit == NEWER_HEAD
    assert (store.commit, store.record) == (NEWER_HEAD, newer)


def test_after_a_conflict_the_copy_starts_again_from_the_new_version() -> None:
    newer = releases_record(builds=(RUN_ID, OTHER_BUILD))
    hugging_face = uk_release_repo(releases_record())
    dataset = hugging_face.datasets[UK_RELEASE_REPO]
    store = StoredRecordCopy()

    def another_writer_stores_the_old_head() -> None:
        store.commit, store.etag, store.has_record = HEAD, STORED_ETAG, True
        dataset.head_commit = NEWER_HEAD
        dataset.files["releases.json"] = newer

    store.before_write = another_writer_stores_the_old_head

    copied = copy_with(store, hugging_face)

    assert copied.outcome == "stored"
    assert copied.hf_commit == NEWER_HEAD
    assert [write["expectedEtag"] for write in store.writes] == [None, STORED_ETAG]
    assert (store.commit, store.record) == (NEWER_HEAD, newer)


def test_a_copy_that_keeps_conflicting_raises_for_another_attempt() -> None:
    store = StoredRecordCopy(write_exits=[4, 4, 4, 4])

    with pytest.raises(trees().CalibrationTreeCommandError, match="another writer"):
        copy_with(store, uk_release_repo(releases_record()))

    assert len(store.writes) == 3
    assert store.commit is None


@pytest.mark.parametrize(
    "settings",
    [
        {"read_exit": 3},
        {"read_exit": 1},
        {"read_stdout": "not json"},
        {"read_stdout": '{"etag": 1, "hfCommitSha": null, "hasRecord": null}'},
        {"read_stdout": '{"etag": null, "hfCommitSha": 1, "hasRecord": null}'},
        {"read_stdout": '{"etag": null, "hfCommitSha": null, "hasRecord": 1}'},
        {"write_exits": [3]},
        {"write_exits": [1]},
        {"write_stdout": "not json"},
        {"write_stdout": '{"hfCommitSha": "another commit"}'},
        {"raises": subprocess.TimeoutExpired(["bun"], 120)},
        {"raises": FileNotFoundError("bun")},
    ],
    ids=[
        "read-store-error",
        "read-request-error",
        "read-no-json",
        "read-bad-etag",
        "read-bad-commit",
        "read-bad-has-record",
        "write-store-error",
        "write-request-error",
        "write-no-json",
        "write-another-commit",
        "timeout",
        "bun-missing",
    ],
)
def test_a_copy_command_that_fails_raises_for_another_attempt(
    settings: dict[str, Any],
) -> None:
    store = StoredRecordCopy(**settings)

    with pytest.raises(trees().CalibrationTreeCommandError):
        copy_with(store, uk_release_repo(releases_record()))


@pytest.mark.parametrize(
    "answer",
    [
        ("forced", 503),
        ("file", (500, None)),
        ("file", (404, "RevisionNotFound")),
        # Only EntryNotFound says the file is missing. A copy saying the repo
        # has no record would stay until the next commit.
        ("file", (404, None)),
    ],
    ids=["head-503", "file-500", "file-404-revision", "file-404-without-a-code"],
)
def test_a_failed_hugging_face_read_writes_nothing(answer: tuple[str, Any]) -> None:
    hugging_face = uk_release_repo(releases_record())
    where, value = answer
    if where == "forced":
        hugging_face.datasets[UK_RELEASE_REPO].forced_status = value
    else:
        hugging_face.datasets[UK_RELEASE_REPO].file_answers["releases.json"] = value
    store = StoredRecordCopy(commit=NEWER_HEAD, etag=STORED_ETAG, has_record=True)

    with pytest.raises(HuggingFaceReadError):
        copy_with(store, hugging_face)

    assert store.writes == []
    assert store.commit == NEWER_HEAD


def test_copying_for_a_country_the_collector_does_not_list_is_refused() -> None:
    store = StoredRecordCopy()
    hugging_face = uk_release_repo(releases_record())

    with pytest.raises(ValueError, match="fr is not a country the collector lists"):
        copy_with(store, hugging_face, "fr")

    assert store.calls == []
    assert hugging_face.requests == []


def test_a_releases_record_submission_copies_the_head_not_what_it_carried() -> None:
    submitted = releases_record(builds=(RUN_ID, OTHER_BUILD))
    head_record = releases_record(current=OTHER_BUILD, builds=(RUN_ID, OTHER_BUILD))
    runner = RecordingRunner()
    submission = accepted_releases_record(submitted)

    submission.run(latest_handler_with(runner, uk_release_repo(head_record)))

    assert submission.record().status == "succeeded"
    assert runner.call("record copy write")["record"] == head_record


def test_a_failed_latest_step_still_updates_the_stored_copy() -> None:
    record = releases_record()
    runner = RecordingRunner(latest_exit=3, latest_stderr="store error")
    submission = accepted_releases_record(record)

    outcome = submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert outcome is JobOutcome.RETRY
    assert runner.call("record copy write")["record"] == record


def test_when_the_latest_and_the_copy_both_fail_the_job_reports_the_latest() -> None:
    record = releases_record()
    runner = RecordingRunner(
        latest_exit=3,
        latest_stderr="the latest could not be moved",
        record_copy_write_exit=3,
    )
    submission = accepted_releases_record(record)

    outcome = submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert outcome is JobOutcome.RETRY
    assert "record copy write" in runner.events
    error = submission.submissions._jobs[submission.job_id]["last_error"]
    assert "the latest could not be moved" in error["message"]


def test_a_failed_copy_returns_the_releases_record_job_for_another_attempt() -> None:
    record = releases_record()
    runner = RecordingRunner(record_copy_write_exit=3)
    submission = accepted_releases_record(record)

    outcome = submission.run(latest_handler_with(runner, uk_release_repo(record)))

    assert outcome is JobOutcome.RETRY
    assert submission.record().status == "queued"
    # The latest had already moved, and moving it again changes nothing.
    assert "latest" in runner.events


# Following releases.json without a submission -----------------------------------


def follow_with(
    runner: RecordingRunner, hugging_face: FakeHuggingFace, country: str
) -> Any:
    """``follow_releases_record`` for ``country``, as another collector job calls it.

    Every read and the lock are recorded in ``runner.events``.
    """

    module = trees()
    assert hasattr(module, "follow_releases_record")

    @contextmanager
    def recorded_lock() -> Iterator[None]:
        runner.events.append("lock taken")
        yield
        runner.events.append("lock released")

    record_reads_in(runner.events, hugging_face)
    return module.follow_releases_record(
        country,
        blob_token=BLOB_TOKEN,
        manifest_lock=recorded_lock,
        bun="/usr/local/bin/bun",
        run_command=runner,
        reader=HuggingFaceReader(
            HuggingFaceReadSettings(token=READ_TOKEN), client=hugging_face.client()
        ),
    )


def test_a_country_s_latest_can_follow_releases_json_without_a_submission() -> None:
    # As a backfill or switch-over job does at its end: nothing is built.
    runner = RecordingRunner()

    followed = follow_with(runner, release_repo(US_RELEASE_REPO, US_RECORD), "us")

    assert runner.events == [
        "lock taken",
        f"read /api/datasets/{US_RELEASE_REPO}",
        f"read /datasets/{US_RELEASE_REPO}/resolve/{'c' * 40}/releases.json",
        "latest",
        "lock released",
    ]
    assert runner.call("latest")["inputs"]["latest.json"] == {
        "country": "us",
        "releaseId": f"{US_DEFAULT_RELEASE}/{US_BUILD}",
    }
    assert followed == trees().FollowedLatest(
        country="us",
        current_build=f"{US_DEFAULT_RELEASE}/{US_BUILD}",
        build_artifact_id="b" * 64,
        made_latest=True,
        latest_moved=True,
    )


def test_following_releases_json_says_why_the_latest_stayed() -> None:
    runner = RecordingRunner()

    followed = follow_with(runner, release_repo(BE_RELEASE_REPO, None), "be")

    assert followed == trees().FollowedLatest(
        country="be",
        current_build=None,
        build_artifact_id=None,
        made_latest=False,
        latest_moved=False,
        unchanged="no_releases_record",
    )
    assert "latest" not in runner.events


def test_following_releases_json_of_a_country_the_collector_does_not_list_is_refused() -> (
    None
):
    runner = RecordingRunner()
    hugging_face = uk_release_repo(releases_record())

    with pytest.raises(ValueError, match="fr is not a country the collector lists"):
        follow_with(runner, hugging_face, "fr")

    assert hugging_face.requests == []
    assert runner.events == []


@pytest.mark.parametrize("failure", ["read", "command"])
def test_a_failed_follow_raises_for_the_caller_to_try_again(failure: str) -> None:
    hugging_face = uk_release_repo(releases_record())
    runner = RecordingRunner()
    if failure == "read":
        hugging_face.datasets[UK_RELEASE_REPO].forced_status = 503
        expected: type[Exception] = HuggingFaceReadError
    else:
        runner.latest_exit = 3
        expected = trees().CalibrationTreeCommandError

    with pytest.raises(expected):
        follow_with(runner, hugging_face, "uk")


@pytest.mark.parametrize(
    "raised",
    [subprocess.TimeoutExpired(["bun"], 300), FileNotFoundError("bun")],
    ids=["timeout", "bun-missing"],
)
def test_a_latest_command_that_cannot_finish_raises_the_documented_error(
    raised: BaseException,
) -> None:
    # A caller retries on the two documented errors, so a command that runs
    # out of time or cannot start raises one of them too.
    runner = RecordingRunner(latest_raises=raised)

    with pytest.raises(Exception) as caught:
        follow_with(runner, uk_release_repo(releases_record()), "uk")

    assert isinstance(caught.value, trees().CalibrationTreeCommandError)
    assert caught.value.__cause__ is raised


# Deeper than Python's JSON decoder goes; the package's parser refuses it too.
DEEPLY_NESTED_RECORD = b"[" * 100_000 + b"]" * 100_000


def test_a_head_record_nested_too_deeply_publishes_without_moving_the_latest() -> None:
    runner = RecordingRunner()
    submission = accepted(RELEASED)

    submission.run(
        handler_with(runner, hugging_face=uk_release_repo(DEEPLY_NESTED_RECORD))
    )

    assert submission.record().status == "succeeded"
    assert published_make_latest(runner) is False
    assert submission.record().result["latest_skipped"] == "releases_record_refused"


def test_a_submitted_record_nested_too_deeply_is_rejected() -> None:
    runner = RecordingRunner()
    submission = accepted_releases_record(DEEPLY_NESTED_RECORD)

    submission.run(latest_handler_with(runner, uk_release_repo(releases_record())))

    assert submission.record().status == "rejected"
    assert submission.record().rejection["code"] == "releases_record_refused"


def test_the_manifest_lock_lets_one_writer_in_at_a_time(postgres_url: str) -> None:
    trees_module = trees()
    engine = create_database_engine(postgres_url)
    lock = trees_module.postgres_manifest_lock(engine)
    holding = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with lock():
            holding.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert holding.wait(timeout=10)
        with engine.connect() as connection:
            taken_while_held = connection.execute(
                sa.text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": trees_module.MANIFEST_LOCK_KEY},
            ).scalar_one()
        release.set()
        holder.join(timeout=10)
        with engine.connect() as connection:
            taken_after = connection.execute(
                sa.text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": trees_module.MANIFEST_LOCK_KEY},
            ).scalar_one()
    finally:
        release.set()
        holder.join(timeout=10)
        engine.dispose()

    assert taken_while_held is False
    assert taken_after is True


def test_the_worker_job_builds_trees_where_its_blob_token_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telemetry_collector import worker

    given: dict[str, Any] = {}

    class StandInReader:
        def __init__(self, **settings: Any) -> None:
            pass

    def recorded_run_job(job_id: str, **arguments: Any) -> JobOutcome:
        # run_job uses DEFAULT_HANDLERS when it is given none.
        given["handlers"] = arguments.get("handlers", DEFAULT_HANDLERS)
        return JobOutcome.FINISHED

    monkeypatch.setattr(worker, "GoogleCloudStorageIntake", StandInReader)
    monkeypatch.setattr(worker, "run_job", recorded_run_job)
    monkeypatch.setenv("COLLECTOR_WORKER_JOB_ID", "job-0123")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:password@127.0.0.1:1/none")
    monkeypatch.setenv("COLLECTOR_INTAKE_BUCKET", "collector-intake")
    monkeypatch.setenv("COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN", BLOB_TOKEN)
    # The handler reads releases.json with the worker job's read token.
    monkeypatch.setenv(TOKEN_VARIABLE, READ_TOKEN)
    for name in GENERIC_TOKEN_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("COLLECTOR_ORRERY_BUCKET", raising=False)

    assert worker.main() == 0
    assert (
        given["handlers"]["calibration-diagnostics"]
        is not DEFAULT_HANDLERS["calibration-diagnostics"]
    )


ROOT = Path(__file__).resolve().parents[1]
BUN_VERSION = "1.4.2"
TREE_IMAGE_CHECK = ROOT / "tools" / "check-calibration-tree-image.sh"
IMAGE = "microcosm-collector:validation"


def test_the_image_holds_pinned_bun_and_the_tree_package_s_production_install() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    trees_module = trees()

    # The Bun release the package's CI job uses, from the official image by
    # digest, on the same Debian release as the image.
    assert f"FROM oven/bun:{BUN_VERSION}-slim@sha256:" in dockerfile
    assert (
        "RUN bun install --frozen-lockfile --production --ignore-scripts" in dockerfile
    )
    assert "COPY --from=calibration-tree /usr/local/bin/bun /usr/local/bin/bun" in (
        dockerfile
    )
    assert (
        "COPY --from=calibration-tree /calibration-tree ./packages/calibration-tree"
        in dockerfile
    )
    # The image's package is where the handler runs it from.
    assert trees_module.WORKER_SCRIPT.relative_to(ROOT) == Path(
        "packages/calibration-tree/src/calibration-tree-worker.ts"
    )
    assert trees_module.PUBLICATION_SCRIPT.relative_to(ROOT) == Path(
        "packages/calibration-tree/src/calibration-tree-publication.ts"
    )
    # Its tests, fixtures and test support stay out of the image.
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert {
        "packages/calibration-tree/src/**/*.test.ts",
        "packages/calibration-tree/src/fixtures",
        "packages/calibration-tree/src/test-support",
    } <= set(dockerignore)


def test_the_image_build_context_lets_in_only_the_tree_package() -> None:
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    # The last matching rule wins: every package under packages/ stays out of
    # the build context (the read API client's), the tree package is let back
    # in, and then its local install, tests, fixtures and test support are
    # left out again.
    exception = "!packages/calibration-tree"
    assert "packages" in dockerignore
    assert exception in dockerignore
    assert dockerignore.index("packages") < dockerignore.index(exception)
    for left_out in (
        "packages/calibration-tree/node_modules",
        "packages/calibration-tree/src/**/*.test.ts",
        "packages/calibration-tree/src/fixtures",
        "packages/calibration-tree/src/test-support",
    ):
        assert left_out in dockerignore
        assert dockerignore.index(left_out) > dockerignore.index(exception), left_out


def test_ci_checks_the_tree_package_in_the_built_image() -> None:
    workflow = yaml.load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    runs = [step.get("run") for step in workflow["jobs"]["validate"]["steps"]]
    tree_check = f"bash tools/check-calibration-tree-image.sh {IMAGE}"

    assert tree_check in runs
    assert runs.index(f"docker build --tag {IMAGE} .") < runs.index(tree_check)


TOKEN_REFUSAL = "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN is required."


def run_tree_image_check(
    tmp_path: Path,
    *,
    build_exit: int,
    build_answer: str,
    publication_exit: int,
    latest_exit: int = 1,
    latest_stderr: str = TOKEN_REFUSAL,
    record_copy_exit: int = 1,
    record_copy_stderr: str = TOKEN_REFUSAL,
) -> subprocess.CompletedProcess[str]:
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    calls = tmp_path / "docker-calls"
    fake_docker = bin_directory / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> {calls}\n'
        'if [[ "$*" == *calibration-tree-worker.ts* ]]; then\n'
        f"  printf '%s\\n' '{build_answer}'\n"
        f"  exit {build_exit}\n"
        "fi\n"
        'if [[ "$*" == *calibration-tree-latest.ts* ]]; then\n'
        f"  printf '%s\\n' '{latest_stderr}' >&2\n"
        f"  exit {latest_exit}\n"
        "fi\n"
        'if [[ "$*" == *calibration-tree-releases-record-copy.ts* ]]; then\n'
        f"  printf '%s\\n' '{record_copy_stderr}' >&2\n"
        f"  exit {record_copy_exit}\n"
        "fi\n"
        f"exit {publication_exit}\n"
    )
    fake_docker.chmod(0o755)
    return subprocess.run(
        ["bash", str(TREE_IMAGE_CHECK), IMAGE],
        cwd=ROOT,
        env={"PATH": f"{bin_directory}:/usr/bin:/bin"},
        capture_output=True,
        check=False,
        text=True,
    )


BUILT_STAGING_TREE = json.dumps(
    {
        "buildArtifactId": "a" * 64,
        "files": [{"part": "filter-index"}, {"part": "index"}],
        "manifestEntry": {"kind": "staging"},
    }
)


def test_the_tree_image_check_passes_when_the_image_builds_a_tree(
    tmp_path: Path,
) -> None:
    assert TREE_IMAGE_CHECK.is_file()

    result = run_tree_image_check(
        tmp_path, build_exit=0, build_answer=BUILT_STAGING_TREE, publication_exit=1
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "docker-calls").read_text().splitlines()
    assert len(calls) == 4
    assert all(call.startswith("run --rm ") and IMAGE in call for call in calls)
    assert (
        "bun run /app/packages/calibration-tree/src/calibration-tree-worker.ts"
        in calls[0]
    )
    assert (
        "bun run /app/packages/calibration-tree/src/calibration-tree-publication.ts"
        in calls[1]
    )
    # The publication command runs without a token, so it can write nothing.
    assert "BLOB" not in calls[1]
    # So does the latest command, which must ship in the image and refuse.
    assert (
        "bun run /app/packages/calibration-tree/src/calibration-tree-latest.ts"
        in calls[2]
    )
    assert "BLOB" not in calls[2]
    # And the command that replaces the stored releases.json.
    assert (
        "bun run /app/packages/calibration-tree/src/"
        "calibration-tree-releases-record-copy.ts read us" in calls[3]
    )
    assert "BLOB" not in calls[3]


@pytest.mark.parametrize(
    ("latest_exit", "latest_stderr"),
    [(0, ""), (1, "error: Module not found"), (3, TOKEN_REFUSAL)],
    ids=["latest-ran", "latest-missing", "latest-other-exit"],
)
def test_the_tree_image_check_fails_unless_the_latest_command_refuses(
    latest_exit: int, latest_stderr: str, tmp_path: Path
) -> None:
    result = run_tree_image_check(
        tmp_path,
        build_exit=0,
        build_answer=BUILT_STAGING_TREE,
        publication_exit=1,
        latest_exit=latest_exit,
        latest_stderr=latest_stderr,
    )

    assert result.returncode != 0
    assert "latest command" in result.stderr


@pytest.mark.parametrize(
    ("record_copy_exit", "record_copy_stderr"),
    [(0, ""), (1, "error: Module not found"), (3, TOKEN_REFUSAL)],
    ids=["copy-ran", "copy-missing", "copy-other-exit"],
)
def test_the_tree_image_check_fails_unless_the_copy_command_refuses(
    record_copy_exit: int, record_copy_stderr: str, tmp_path: Path
) -> None:
    result = run_tree_image_check(
        tmp_path,
        build_exit=0,
        build_answer=BUILT_STAGING_TREE,
        publication_exit=1,
        record_copy_exit=record_copy_exit,
        record_copy_stderr=record_copy_stderr,
    )

    assert result.returncode != 0
    assert "releases.json copy command" in result.stderr


@pytest.mark.parametrize(
    ("build_exit", "build_answer", "publication_exit"),
    [
        (3, "", 1),
        (0, "not json", 1),
        (0, json.dumps({"files": [], "manifestEntry": {"kind": "release"}}), 1),
        (0, BUILT_STAGING_TREE, 127),
        (0, BUILT_STAGING_TREE, 0),
    ],
    ids=["build-fails", "no-answer", "wrong-tree", "no-bun", "publication-ran"],
)
def test_the_tree_image_check_fails_otherwise(
    build_exit: int, build_answer: str, publication_exit: int, tmp_path: Path
) -> None:
    assert TREE_IMAGE_CHECK.is_file()

    result = run_tree_image_check(
        tmp_path,
        build_exit=build_exit,
        build_answer=build_answer,
        publication_exit=publication_exit,
    )

    assert result.returncode != 0


def test_run_as_a_module_the_worker_uses_the_module_its_handlers_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worker job runs `python -m telemetry_collector.worker`, which runs the
    # file as `__main__`: a second copy of the module, with its own
    # SubmissionRejectedError. The tree handler raises the class of
    # telemetry_collector.worker, so the job must run through that module, or
    # every rejection would be retried as an error.
    from telemetry_collector import worker

    ran: list[str] = []

    def imported_main() -> int:
        ran.append("telemetry_collector.worker")
        return 0

    monkeypatch.setattr(worker, "main", imported_main)
    monkeypatch.delenv("COLLECTOR_WORKER_JOB_ID", raising=False)
    exit_code: object = "did not exit"
    with warnings.catch_warnings():
        # runpy warns that the module is already imported, as it is here.
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            runpy.run_module(
                "telemetry_collector.worker", run_name="__main__", alter_sys=True
            )
        except SystemExit as exit_request:
            exit_code = exit_request.code
        except RuntimeError as error:
            exit_code = f"{type(error).__name__}: {error}"

    assert ran == ["telemetry_collector.worker"]
    assert exit_code == 0
