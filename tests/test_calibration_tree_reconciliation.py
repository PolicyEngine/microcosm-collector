"""Reconciling a country's calibration trees with its Hugging Face repos.

The ``reconcile-calibration-trees`` command lists a country's builds at each
repo's head commit, with the GitHub Actions publisher's listing rules ported
to Python: every build ``releases.json`` lists, and every staging run, whose
run files it also copies. It skips what the store already holds and what a
submission is still processing, and builds the rest with the backfill's steps.
A release run
then makes the country's latest follow ``releases.json``
(``calibration_trees.follow_releases_record``). These tests stand in for
Hugging Face, for the tree package's Bun processes and for the database, so
nothing reaches the network, runs Bun or needs Postgres, except the tests
marked as Postgres tests.
"""

from __future__ import annotations

import functools
import importlib
import importlib.util
import inspect
import json
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from telemetry_collector.auth import HuggingFacePrincipal
from telemetry_collector.calibration_trees import (
    MANIFEST_LOCK_KEY,
    FollowedLatest,
    follow_releases_record,
    tree_commands,
)
from telemetry_collector.database import create_database_engine
from telemetry_collector.huggingface_read import (
    HuggingFaceReader,
    HuggingFaceReadSettings,
)
from telemetry_collector.migrate import upgrade_database
from telemetry_collector.submission_store import PostgresSubmissionStore
from telemetry_collector.submissions import SubmissionRequest
from tests.huggingface_fakes import DEFAULT_COMMIT_DATE, FakeHuggingFace
from tests.test_calibration_tree_backfill import (
    BLOB_TOKEN,
    BUILD_MANIFEST,
    DIAGNOSTICS,
    MINUTE,
    READ_TOKEN,
    RECORD_REPO_KEY,
    REFORM_VALIDATION,
    ManualClock,
    StandInBun,
    build_id,
    hugging_face_with,
    release_entry,
    schema_1_run,
    sha256,
    store_manifest,
    structured_run,
    us_version_2_run,
)
from tests.test_calibration_tree_source_copies import SourceCopyBun
from tests.test_submissions import calibration_submission

RECONCILIATION_MODULE = "telemetry_collector.calibration_tree_reconciliation"
BACKFILL_MODULE = "telemetry_collector.calibration_tree_backfill"
RUN_FILES_MODULE = "telemetry_collector.staging_run_files"
US_RELEASES = "policyengine/populace-us"
US_STAGING = "policyengine/populace-us-staging"
UK_RELEASES = "policyengine/populace-uk-private"
UK_STAGING = "policyengine/populace-uk-staging"
BE_RELEASES = "policyengine/populace-be-private"
BE_STAGING = "policyengine/populace-be-staging"
US_RELEASE = "microcosm-us-2025"
OLDER_BUILD = "us-calibration-attempt-20261019T083323Z-6cba5d71"
CURRENT_BUILD = "us-calibration-attempt-20261101T120000Z-0a1b2c3d"
OLDER_ID = f"{US_RELEASE}/{OLDER_BUILD}"
CURRENT_ID = f"{US_RELEASE}/{CURRENT_BUILD}"
RUN_ID = "us-calibration-attempt-20261102T080000Z-1a2b3c4d"
OTHER_RUN_ID = "us-calibration-attempt-20261103T080000Z-5e6f7a8b"
#: Run folders change at this time unless a test says otherwise: after the
#: time from which the webhook-queued job covers runs.
RECENT_COMMIT_DATE = "2026-11-20T00:00:00.000Z"
JOB_START_DATE = "2026-11-19T00:00:00.000Z"
BEFORE_JOB_START_DATE = "2026-11-18T23:59:59.000Z"
FOLDER_COMMIT = "4" * 40
NEWER_FOLDER_COMMIT = "6" * 40


def reconciliation_module() -> ModuleType:
    if importlib.util.find_spec(RECONCILIATION_MODULE) is None:
        pytest.fail(f"{RECONCILIATION_MODULE} does not exist yet.")
    return importlib.import_module(RECONCILIATION_MODULE)


def reconciliation_attribute(name: str) -> Any:
    attribute = getattr(reconciliation_module(), name, None)
    if attribute is None:
        pytest.fail(f"{RECONCILIATION_MODULE} has no {name} yet.")
    return attribute


# Hugging Face -------------------------------------------------------------------


def releases_json(
    builds: Mapping[str, tuple[str, bool]],
    *,
    current: str | None = CURRENT_BUILD,
    release: str = US_RELEASE,
    default: str | None = US_RELEASE,
) -> bytes:
    """A record of one release whose builds map to (published_at, withdrawn)."""

    return json.dumps(
        {
            "schema_version": 1,
            "default": default,
            "releases": {
                release: {
                    "role": "national",
                    "current": current,
                    "builds": {
                        build: {"published_at": published_at, "withdrawn": withdrawn}
                        for build, (published_at, withdrawn) in builds.items()
                    },
                }
            },
        }
    ).encode()


TWO_BUILDS = {
    OLDER_BUILD: ("2026-10-19T08:33:23Z", True),
    CURRENT_BUILD: ("2026-11-01T12:00:00+00:00", False),
}


def build_folder(
    release: str,
    build: str,
    *,
    names: tuple[str, str] | None = None,
    manifest: bytes | None = None,
    diagnostics: bool = True,
) -> dict[str, bytes]:
    """A build folder whose release manifest names ``names`` (its own by default)."""

    folder = f"releases/{release}/{build}"
    named_release, named_build = names or (release, build)
    files = {
        f"{folder}/build_manifest.json": BUILD_MANIFEST,
        f"{folder}/release_manifest.json": (
            manifest
            if manifest is not None
            else json.dumps({"release": named_release, "build": named_build}).encode()
        ),
    }
    if diagnostics:
        files[f"{folder}/calibration_diagnostics.json"] = DIAGNOSTICS
    return files


def structured_staging_run(
    run_id: str,
    *,
    status: str = "completed",
    candidate: str | None = US_RELEASE,
    progress_updated_at: str | None = "2026-11-02T09:15:00Z",
    manifest_updated_at: str | None = "2026-11-02T09:00:00Z",
    manifest_run_id: str | None = None,
    artifacts: Mapping[str, bytes] | None = None,
    declared: Mapping[str, bytes] | None = None,
) -> dict[str, bytes]:
    """A schema-2 run with its status, candidate release and times, whose
    manifest declares ``declared`` (``artifacts`` unless given) and whose
    folder holds ``artifacts`` (its calibration diagnostics unless given)."""

    folder = f"runs/{run_id}"
    files = structured_run(
        run_id,
        {"calibration_diagnostics": DIAGNOSTICS} if artifacts is None else artifacts,
        declared=declared,
    )
    manifest = json.loads(files[f"{folder}/run_manifest.json"])
    progress = json.loads(files[f"{folder}/progress.json"])
    for document, updated_at in (
        (manifest, manifest_updated_at),
        (progress, progress_updated_at),
    ):
        document["status"] = status
        if candidate is not None:
            document["candidate_id"] = candidate
        if updated_at is not None:
            document["updated_at"] = updated_at
    if manifest_run_id is not None:
        manifest["run_id"] = manifest_run_id
    files[f"{folder}/run_manifest.json"] = json.dumps(manifest).encode()
    files[f"{folder}/progress.json"] = json.dumps(progress).encode()
    return files


def at_head(hugging_face: FakeHuggingFace, dataset: str, files: Mapping[str, bytes]):
    hugging_face.datasets[dataset].files.update(files)


def head_commit(hugging_face: FakeHuggingFace, dataset: str) -> str:
    return hugging_face.datasets[dataset].head_commit


def requested_paths(hugging_face: FakeHuggingFace) -> list[str]:
    return [request.url.path for request in hugging_face.requests]


# The run ------------------------------------------------------------------------


@dataclass
class InProgress:
    """Stands in for the submissions table: (country, folder) pairs a
    ``queued`` or ``processing`` calibration-diagnostics submission holds."""

    folders: set[tuple[str, str]] = field(default_factory=set)
    asked: list[tuple[str, str]] = field(default_factory=list)

    def in_progress(self, country: str, folder: str) -> bool:
        self.asked.append((country, folder))
        return (country, folder) in self.folders


def recorded_release_build(
    bun: StandInBun, country: str, release_id: str
) -> str | None:
    """The tree recorded for a release ID: one this run published, or one the
    store's manifest held."""

    for call in bun.steps("publication"):
        if call["source"] == release_id and not bun.publication_exits.get(release_id):
            return call["publication"]["worker"]["buildArtifactId"]
    stored = bun.store["countries"].get(country, {}).get("builds", [])
    return next(
        (
            build["buildArtifactId"]
            for build in stored
            if build.get("kind") == "release" and build.get("releaseId") == release_id
        ),
        None,
    )


@dataclass
class StandInLatestCommand:
    """Stands in for the tree package's latest command, which points a
    country's latest at the tree recorded for a release ID, as
    ``follow_releases_record`` runs it.

    It answers exit 2 when no tree is recorded for the build, and ``moved``
    otherwise; ``exit_code`` forces another exit.
    """

    exit_code: int | None = None
    moved: bool = True

    def run(
        self,
        bun: StandInBun,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        assert Path(argv[2]).name == "calibration-tree-latest.ts"
        request = json.loads(Path(argv[3]).read_text())
        bun.events.append(f"latest {request['releaseId']}")
        bun.calls.append(
            {"step": "latest", "argv": list(argv), "env": dict(env), "request": request}
        )
        if self.exit_code is not None:
            return subprocess.CompletedProcess(
                argv, self.exit_code, "", "The latest command stopped."
            )
        recorded = recorded_release_build(bun, request["country"], request["releaseId"])
        if recorded is None:
            return subprocess.CompletedProcess(
                argv,
                2,
                "",
                f"The manifest records no {request['country']} release build "
                f"{request['releaseId']}.",
            )
        answer = {
            "country": request["country"],
            "releaseId": request["releaseId"],
            "buildArtifactId": recorded,
            "moved": self.moved,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")


@dataclass
class Reconciliation:
    hugging_face: FakeHuggingFace = field(default_factory=lambda: hugging_face_with({}))
    bun: StandInBun = field(default_factory=StandInBun)
    submissions: InProgress = field(default_factory=InProgress)
    clock: ManualClock = field(default_factory=ManualClock)
    #: (country, kind) pairs whose lock another execution holds past the wait.
    held_locks: set[tuple[str, str]] = field(default_factory=set)
    latest: StandInLatestCommand = field(default_factory=StandInLatestCommand)
    #: What the last run's release kind reported of its latest step.
    latest_steps: list[Any] = field(default_factory=list)
    #: What the last run's release kind reported of copying releases.json.
    record_steps: list[Any] = field(default_factory=list)
    #: Everything the last run yielded, in order.
    produced: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        for dataset in (US_STAGING, UK_STAGING):
            self.hugging_face.datasets[dataset].default_commit_date = RECENT_COMMIT_DATE

    def lock(self, country: str, kind: str) -> Any:
        @contextmanager
        def held() -> Iterator[None]:
            if (country, kind) in self.held_locks:
                raise reconciliation_attribute("ReconciliationLockTimeoutError")(
                    f"{country} {kind} is locked."
                )
            self.bun.events.append(f"{kind} lock taken")
            yield
            self.bun.events.append(f"{kind} lock released")

        return held()

    def run(
        self, country: str = "us", kinds: Sequence[str] = ("release",), **options: Any
    ) -> list[Any]:
        module = reconciliation_module()

        @contextmanager
        def manifest_lock() -> Iterator[None]:
            self.bun.events.append("manifest lock taken")
            yield
            self.bun.events.append("manifest lock released")

        commands = tree_commands(
            blob_token=BLOB_TOKEN,
            manifest_lock=manifest_lock,
            bun="/usr/local/bin/bun",
            run_command=self.bun,
        )
        reader = HuggingFaceReader(
            HuggingFaceReadSettings(token=READ_TOKEN),
            client=self.hugging_face.client(),
        )
        if "follow_latest" not in options:

            def run_latest_command(
                argv: Sequence[str], env: Mapping[str, str], timeout: float
            ) -> subprocess.CompletedProcess[str]:
                return self.latest.run(self.bun, argv, env, timeout)

            # main's own function, with the run's reader and manifest lock.
            options["follow_latest"] = functools.partial(
                follow_releases_record,
                blob_token=BLOB_TOKEN,
                manifest_lock=manifest_lock,
                reader=reader,
                bun="/usr/local/bin/bun",
                run_command=run_latest_command,
            )
        # A test of the copy step passes its own; the others don't watch it.
        options.setdefault("copy_record", lambda _country: copied_record())
        produced = list(
            module.reconcile_calibration_trees(
                country=country,
                kinds=kinds,
                reader=reader,
                commands=commands,
                submissions=self.submissions,
                lock=self.lock,
                clock=self.clock,
                **options,
            )
        )
        self.produced = produced
        self.latest_steps = [
            item for item in produced if isinstance(item, module.LatestStep)
        ]
        self.record_steps = [
            item for item in produced if type(item).__name__ == "ReleasesRecordStep"
        ]
        return [item for item in produced if isinstance(item, module.ReconcileOutcome)]


def outcomes_by_source(outcomes: Sequence[Any]) -> list[tuple[str | None, str]]:
    return [(outcome.source_id, outcome.outcome) for outcome in outcomes]


def outcome_of(outcomes: Sequence[Any], source_id: str) -> Any:
    [outcome] = [outcome for outcome in outcomes if outcome.source_id == source_id]
    return outcome


def us_release_reconciliation(
    record: bytes | None = None, folders: Mapping[str, bytes] | None = None
) -> Reconciliation:
    reconciliation = Reconciliation()
    files = dict(
        folders
        if folders is not None
        else {
            **build_folder(US_RELEASE, OLDER_BUILD),
            **build_folder(US_RELEASE, CURRENT_BUILD),
        }
    )
    files["releases.json"] = record if record is not None else releases_json(TWO_BUILDS)
    at_head(reconciliation.hugging_face, US_RELEASES, files)
    return reconciliation


# Release runs ------------------------------------------------------------------


def test_every_build_releases_json_lists_is_built_the_current_default_first() -> None:
    reconciliation = us_release_reconciliation()

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "built"),
    ]
    assert outcome_of(outcomes, CURRENT_ID).current_default is True
    # A withdrawn build is built too, as the publisher builds it.
    assert outcome_of(outcomes, OLDER_ID).withdrawn is True
    assert outcome_of(outcomes, OLDER_ID).current_default is False
    assert [call["source"] for call in reconciliation.bun.steps("build")] == [
        CURRENT_ID,
        OLDER_ID,
    ]
    head = head_commit(reconciliation.hugging_face, US_RELEASES)
    request = reconciliation.bun.build_of(CURRENT_ID)["request"]
    assert request["kind"] == "release"
    assert request["releaseId"] == CURRENT_ID
    assert request["releaseDirectory"] == CURRENT_ID
    assert request["hfRepo"] == US_RELEASES
    assert request["hfCommitSha"] == head
    assert request["createdAt"] == "2026-11-01T12:00:00.000Z"
    assert reconciliation.bun.build_of(OLDER_ID)["request"]["createdAt"] == (
        "2026-10-19T08:33:23.000Z"
    )
    assert set(request["artifacts"]) >= {"calibrationDiagnostics", "releaseManifest"}


def test_a_build_folder_s_extra_original_files_reach_the_worker() -> None:
    parent_manifest = b'{"build_id": "the-parent-build"}'
    reform_validation = b'{"schema_version": 1, "reforms": []}'
    folder = f"releases/{US_RELEASE}/{CURRENT_BUILD}"
    reconciliation = us_release_reconciliation(
        folders={
            **build_folder(US_RELEASE, OLDER_BUILD),
            **build_folder(US_RELEASE, CURRENT_BUILD),
            f"{folder}/parent_build_manifest.json": parent_manifest,
            f"{folder}/reform_validation.json": reform_validation,
        }
    )

    reconciliation.run()

    inputs = reconciliation.bun.build_of(CURRENT_ID)["inputs"]
    assert inputs.get("parentBuildManifest") == parent_manifest
    assert inputs.get("reformValidation") == reform_validation
    older_inputs = reconciliation.bun.build_of(OLDER_ID)["inputs"]
    assert "parentBuildManifest" not in older_inputs


def test_nothing_this_command_publishes_moves_the_latest() -> None:
    reconciliation = us_release_reconciliation()

    reconciliation.run()

    assert [
        call["publication"]["makeLatest"]
        for call in reconciliation.bun.steps("publication")
    ] == [False, False]


def test_a_build_the_store_holds_is_already_stored_and_none_of_its_files_is_read() -> (
    None
):
    reconciliation = us_release_reconciliation()
    # The stand-in for the source-copy command, so the catch-up's copy step runs.
    reconciliation.bun = SourceCopyBun()
    stored = {
        **release_entry(
            OLDER_ID,
            commit=head_commit(reconciliation.hugging_face, US_RELEASES),
            repo=US_RELEASES,
        ),
        "buildArtifactId": "a" * 64,
    }
    reconciliation.bun.store = store_manifest("us", [stored])

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "already_stored"),
    ]
    assert outcome_of(outcomes, OLDER_ID).build_artifact_id == "a" * 64
    # Its folder is listed for a missing report copy, and holds none; no file of
    # it is read.
    assert [
        (outcome.build_artifact_id, outcome.outcome)
        for outcome in source_file_outcomes(reconciliation)
    ] == [("a" * 64, "complete")]
    assert not any(
        OLDER_BUILD in path for path in reconciliation.hugging_face.downloaded_paths()
    )
    assert [call["source"] for call in reconciliation.bun.steps("build")] == [
        CURRENT_ID
    ]


# Verification reports ----------------------------------------------------------


def us_report(build: str, **changes: Any) -> bytes:
    """A verification report of ``build`` in ``US_RELEASE``."""

    return json.dumps(
        {
            "schema_version": 1,
            "kind": "microcosm_verification_report",
            "country": "us",
            "release": US_RELEASE,
            "build": build,
            **changes,
        }
    ).encode()


def reported_build_folder(build: str, report: bytes) -> dict[str, bytes]:
    return build_folder(US_RELEASE, build) | {
        f"releases/{US_RELEASE}/{build}/verification_report.json": report
    }


def source_file_outcomes(reconciliation: Reconciliation) -> list[Any]:
    """The source-copy step's outcomes in what the last run yielded."""

    return [
        item
        for item in reconciliation.produced
        if type(item).__name__ == "SourceFilesOutcome"
    ]


@pytest.mark.parametrize(
    ("report", "left_out"),
    [(us_report(CURRENT_BUILD), False), (us_report(OLDER_BUILD), True)],
    ids=["its-own", "another-build-s"],
)
def test_a_release_folder_report_is_stored_with_its_tree(
    report: bytes, left_out: bool
) -> None:
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}),
        reported_build_folder(CURRENT_BUILD, report),
    )

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [(CURRENT_ID, "built")]
    built = reconciliation.bun.build_of(CURRENT_ID)
    reason = outcome_of(outcomes, CURRENT_ID).to_json()["verification_report_left_out"]
    if left_out:
        assert "verificationReport" not in built["request"]["artifacts"]
        assert isinstance(reason, str) and reason
    else:
        assert built["inputs"].get("verificationReport") == report
        assert reason is None
    # No build was already stored, so the copy step looks for nothing.
    assert source_file_outcomes(reconciliation) == []


def already_stored_older_build(
    *, report: bytes | None = None
) -> tuple[Reconciliation, dict[str, Any]]:
    """A US release run whose store holds the older build's tree, built before
    its folder held ``report``; its folder also holds a reform validation."""

    reconciliation = Reconciliation(bun=SourceCopyBun())
    folder = f"releases/{OLDER_ID}"
    files = {
        **reported_build_folder(OLDER_BUILD, report or us_report(OLDER_BUILD)),
        f"{folder}/reform_validation.json": REFORM_VALIDATION,
        **build_folder(US_RELEASE, CURRENT_BUILD),
        "releases.json": releases_json(TWO_BUILDS),
    }
    at_head(reconciliation.hugging_face, US_RELEASES, files)
    stored = release_entry(
        OLDER_ID,
        commit=head_commit(reconciliation.hugging_face, US_RELEASES),
        repo=US_RELEASES,
    )
    reconciliation.bun.store = store_manifest("us", [stored])
    return reconciliation, stored


def test_an_already_stored_release_build_gets_its_missing_report_copy() -> None:
    reconciliation, stored = already_stored_older_build()

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "already_stored"),
    ]
    [copied] = source_file_outcomes(reconciliation)
    assert (copied.kind, copied.source_id) == ("release", OLDER_ID)
    assert copied.build_artifact_id == stored["buildArtifactId"]
    assert copied.outcome == "copied"
    # Only the report: the build's other missing copies stay with the backfill.
    assert copied.files == {"verification_report.json": "copied"}
    [store] = reconciliation.bun.steps("copies store")
    assert store["contents"] == {"verificationReport": us_report(OLDER_BUILD)}
    events = reconciliation.bun.events
    assert (
        events.index("release lock taken")
        < events.index("copies store")
        < events.index(f"latest {CURRENT_ID}")
        < events.index("release lock released")
    )
    summary = reconciliation_attribute("summarize")(
        reconciliation.produced,
        country="us",
        kinds=["release"],
        request_id=None,
        dry_run=False,
    )
    assert summary["source_files"] == {
        "outcomes": {"copied": 1},
        "files": {"copied": 1},
        "incomplete": False,
        "incomplete_builds": [],
    }
    assert summary["incomplete"] is False


def test_an_already_stored_release_build_with_every_copy_downloads_nothing() -> None:
    reconciliation, stored = already_stored_older_build()
    reconciliation.bun.copies[("us", stored["buildArtifactId"])] = {
        "verification_report.json": us_report(OLDER_BUILD)
    }

    reconciliation.run()

    [complete] = source_file_outcomes(reconciliation)
    assert complete.outcome == "complete"
    assert complete.files == {"verification_report.json": "stored"}
    assert not any(
        OLDER_BUILD in path for path in reconciliation.hugging_face.downloaded_paths()
    )
    assert len(reconciliation.bun.steps("copies list")) == 1
    assert reconciliation.bun.steps("copies sources") == []
    assert reconciliation.bun.steps("copies store") == []


def test_an_already_stored_build_s_report_naming_another_build_is_not_copied() -> None:
    reconciliation, _ = already_stored_older_build(report=us_report(CURRENT_BUILD))

    reconciliation.run()

    [outcome] = source_file_outcomes(reconciliation)
    assert outcome.outcome == "not_copied"
    assert outcome.files == {"verification_report.json": "left_out"}
    assert reconciliation.bun.steps("copies store") == []


def test_a_dry_run_says_which_report_copies_a_real_run_would_store() -> None:
    reconciliation, _ = already_stored_older_build()

    reconciliation.run(dry_run=True)

    [outcome] = source_file_outcomes(reconciliation)
    assert outcome.outcome == "would_copy"
    assert outcome.files == {"verification_report.json": "would_copy"}
    assert reconciliation.bun.steps("copies store") == []


def test_a_report_copy_step_that_fails_leaves_the_run_incomplete() -> None:
    reconciliation, _ = already_stored_older_build()
    reconciliation.bun.copy_exits["list"] = 3

    reconciliation.run()

    [failed] = source_file_outcomes(reconciliation)
    assert failed.outcome == "error"
    assert failed.incomplete is True
    summary = reconciliation_attribute("summarize")(
        reconciliation.produced,
        country="us",
        kinds=["release"],
        request_id=None,
        dry_run=False,
    )
    assert summary["incomplete"] is True
    # The latest still follows releases.json.
    assert f"latest {CURRENT_ID}" in reconciliation.bun.events


def test_a_build_s_commit_is_the_newest_last_commit_of_its_folder_s_files() -> None:
    folder = f"releases/{US_RELEASE}/{CURRENT_BUILD}"
    files = build_folder(US_RELEASE, CURRENT_BUILD)
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}), files
    )
    dataset = reconciliation.hugging_face.datasets[US_RELEASES]
    dataset.last_commits.update(
        {
            f"{folder}/calibration_diagnostics.json": (
                FOLDER_COMMIT,
                "2026-11-01T11:00:00.000Z",
            ),
            f"{folder}/release_manifest.json": (
                NEWER_FOLDER_COMMIT,
                "2026-11-01T11:30:00.000Z",
            ),
            f"{folder}/build_manifest.json": (
                FOLDER_COMMIT,
                "2026-11-01T10:00:00.000Z",
            ),
        }
    )
    dataset.revisions[NEWER_FOLDER_COMMIT] = dict(files)

    [outcome] = reconciliation.run()

    assert outcome.outcome == "built"
    assert outcome.hf_commit == NEWER_FOLDER_COMMIT
    assert reconciliation.bun.build_of(CURRENT_ID)["request"]["hfCommitSha"] == (
        NEWER_FOLDER_COMMIT
    )
    assert (
        f"/datasets/{US_RELEASES}/resolve/{NEWER_FOLDER_COMMIT}/"
        f"{folder}/release_manifest.json"
    ) in requested_paths(reconciliation.hugging_face)


def test_a_build_folder_without_calibration_diagnostics_is_ineligible() -> None:
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}),
        build_folder(US_RELEASE, CURRENT_BUILD, diagnostics=False),
    )

    [outcome] = reconciliation.run()

    assert outcome.outcome == "ineligible"
    assert "calibration diagnostics" in outcome.reason
    assert outcome.incomplete is False
    assert reconciliation.bun.steps("build") == []


def test_a_build_releases_json_lists_without_a_folder_is_ineligible() -> None:
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}), {}
    )

    [outcome] = reconciliation.run()

    assert outcome.outcome == "ineligible"
    assert outcome.incomplete is False


@pytest.mark.parametrize(
    "folder",
    [
        build_folder(US_RELEASE, CURRENT_BUILD, names=(US_RELEASE, OLDER_BUILD)),
        build_folder(
            US_RELEASE, CURRENT_BUILD, names=("microcosm-us-2024", CURRENT_BUILD)
        ),
        build_folder(
            US_RELEASE, CURRENT_BUILD, manifest=b'{"build": {"build_id": "x"}}'
        ),
        build_folder(US_RELEASE, CURRENT_BUILD, manifest=b"not json"),
        {
            path: content
            for path, content in build_folder(US_RELEASE, CURRENT_BUILD).items()
            if not path.endswith("release_manifest.json")
        },
    ],
    ids=["another build", "another release", "old form", "not json", "missing"],
)
def test_a_release_manifest_that_does_not_name_the_build_makes_it_ineligible(
    folder: dict[str, bytes],
) -> None:
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}), folder
    )

    [outcome] = reconciliation.run()

    assert outcome.outcome == "ineligible"
    assert "release_manifest.json" in outcome.reason
    assert reconciliation.bun.steps("build") == []


@pytest.mark.parametrize(
    ("published_at", "recorded"),
    [
        ("2026-11-01T12:00:00Z", "2026-11-01T12:00:00.000Z"),
        ("2026-11-01T13:00:00+01:00", "2026-11-01T12:00:00.000Z"),
        ("2026-11-01T12:00:00.123456Z", "2026-11-01T12:00:00.123Z"),
        ("2026-11-01T12:00:00", "2026-11-01T12:00:00.000Z"),
        ("not a time", None),
    ],
)
def test_published_at_becomes_the_tree_s_time_as_the_publisher_records_it(
    published_at: str, recorded: str | None
) -> None:
    assert reconciliation_attribute("publication_time")(published_at) == recorded


def test_a_repo_without_releases_json_builds_nothing() -> None:
    reconciliation = Reconciliation()
    at_head(
        reconciliation.hugging_face,
        BE_RELEASES,
        {"releases/microcosm-be-2025/calibration_diagnostics.json": DIAGNOSTICS},
    )
    reconciliation.bun.store = store_manifest("be")

    outcomes = reconciliation.run(country="be")

    assert [(outcome.kind, outcome.outcome) for outcome in outcomes] == [
        ("release", "no_releases_record")
    ]
    assert outcomes[0].incomplete is False
    assert reconciliation.bun.steps("build") == []
    assert not any(
        "/tree/" in path for path in requested_paths(reconciliation.hugging_face)
    )


def test_a_releases_json_the_rules_refuse_builds_nothing() -> None:
    reconciliation = us_release_reconciliation(
        releases_json(TWO_BUILDS, current="us-calibration-attempt-unlisted")
    )

    [outcome] = reconciliation.run()

    assert outcome.outcome == "releases_record_refused"
    assert "is not listed" in outcome.reason
    assert outcome.incomplete is False
    assert reconciliation.bun.steps("build") == []


def test_a_failed_read_of_the_release_repo_is_an_error_and_the_run_incomplete() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.hugging_face.datasets[US_RELEASES].forced_status = 500

    outcomes = reconciliation.run()

    assert [(outcome.kind, outcome.outcome) for outcome in outcomes] == [
        ("release", "error")
    ]
    assert outcomes[0].incomplete is True
    assert (
        reconciliation_attribute("summarize")(
            outcomes, country="us", kinds=["release"], request_id=None, dry_run=False
        )["incomplete"]
        is True
    )


def test_one_build_s_failed_read_does_not_stop_the_others() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.hugging_face.datasets[US_RELEASES].file_answers[
        f"releases/{OLDER_ID}/release_manifest.json"
    ] = (500, None)

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [(CURRENT_ID, "built"), (OLDER_ID, "error")]
    assert outcome_of(outcomes, OLDER_ID).incomplete is True


def test_a_build_a_submission_is_still_processing_is_skipped() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.submissions.folders.add(("us", f"releases/{CURRENT_ID}"))

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "submission_in_progress"),
        (OLDER_ID, "built"),
    ]
    assert outcome_of(outcomes, CURRENT_ID).incomplete is False
    assert ("us", f"releases/{OLDER_ID}") in reconciliation.submissions.asked


def test_a_release_run_s_summary_reports_its_latest_step() -> None:
    reconciliation = us_release_reconciliation()
    outcomes = reconciliation.run()
    [step] = reconciliation.latest_steps

    summary = reconciliation_attribute("summarize")(
        [*outcomes, step],
        country="us",
        kinds=["release"],
        request_id="calibration-trees-us-release-2960000",
        dry_run=False,
    )

    assert summary == {
        "country": "us",
        "kinds": ["release"],
        "request_id": "calibration-trees-us-release-2960000",
        "dry_run": False,
        # Not the latest step, which is reported on its own.
        "outcomes": {"built": 2},
        "incomplete": False,
        "incomplete_sources": [],
        "latest": step.to_json()["latest"],
        "releases_record": None,
        # No build was already stored, so no report copy was looked for.
        "source_files": {
            "outcomes": {},
            "files": {},
            "incomplete": False,
            "incomplete_builds": [],
        },
    }


# The copy of releases.json --------------------------------------------------------


@dataclass
class RecordCopies:
    """Stands in for ``copy_releases_record``, noting each call in the run's events."""

    events: list[str]
    copied: Any = None
    raises: BaseException | None = None
    asked: list[str] = field(default_factory=list)

    def __call__(self, country: str) -> Any:
        self.asked.append(country)
        self.events.append(f"record copy {country}")
        if self.raises is not None:
            raise self.raises
        return self.copied


def copied_record(outcome: str = "stored", **fields: Any) -> Any:
    trees = importlib.import_module("telemetry_collector.calibration_trees")
    assert hasattr(trees, "CopiedReleasesRecord")
    settings = {
        "country": "us",
        "outcome": outcome,
        "hf_repo": US_RELEASES,
        "hf_commit": "c" * 40,
        "has_record": True,
        **fields,
    }
    return trees.CopiedReleasesRecord(**settings)


def record_copies(reconciliation: Reconciliation, **settings: Any) -> RecordCopies:
    parameters = inspect.signature(
        reconciliation_module().reconcile_calibration_trees
    ).parameters
    assert "copy_record" in parameters
    settings.setdefault("copied", copied_record())
    return RecordCopies(reconciliation.bun.events, **settings)


def test_a_release_run_copies_releases_json_before_it_waits_for_its_lock() -> None:
    reconciliation = us_release_reconciliation()
    copies = record_copies(reconciliation)

    reconciliation.run(copy_record=copies)

    assert copies.asked == ["us"]
    assert reconciliation.bun.events[:2] == ["record copy us", "release lock taken"]
    assert reconciliation.produced[0] is reconciliation.record_steps[0]
    [step] = reconciliation.record_steps
    assert step.to_json() == {
        "releases_record": {
            "country": "us",
            "outcome": "stored",
            "hf_repo": US_RELEASES,
            "hf_commit": "c" * 40,
            "has_record": True,
            "incomplete": False,
        }
    }
    assert step.incomplete is False


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (None, "no_releases_record"),
        (
            releases_json(TWO_BUILDS, current="us-calibration-attempt-unlisted"),
            "releases_record_refused",
        ),
    ],
    ids=["no-releases-json", "refused-releases-json"],
)
def test_a_release_run_that_builds_nothing_still_copies(
    record: bytes | None, expected: str
) -> None:
    reconciliation = Reconciliation()
    if record is not None:
        at_head(reconciliation.hugging_face, US_RELEASES, {"releases.json": record})
    copies = record_copies(reconciliation)

    outcomes = reconciliation.run(copy_record=copies)

    assert reconciliation.bun.steps("build") == []
    assert [outcome.outcome for outcome in outcomes] == [expected]
    assert copies.asked == ["us"]
    assert len(reconciliation.record_steps) == 1


def test_a_release_run_whose_builds_are_all_stored_still_copies() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.bun.store = store_manifest(
        "us",
        [
            {
                "buildArtifactId": build_id("us", "release", release_id),
                "kind": "release",
                "releaseId": release_id,
                "stagingRunId": None,
                "hfRepo": US_RELEASES,
                "hfCommitSha": "9" * 40,
                "createdAt": "2026-10-19T08:33:23.000Z",
            }
            for release_id in (CURRENT_ID, OLDER_ID)
        ],
    )
    copies = record_copies(reconciliation)

    outcomes = reconciliation.run(copy_record=copies)

    assert {outcome.outcome for outcome in outcomes} == {"already_stored"}
    assert copies.asked == ["us"]


def test_a_run_that_cannot_get_its_lock_still_copies() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.held_locks.add(("us", "release"))
    copies = record_copies(reconciliation)

    outcomes = reconciliation.run(copy_record=copies)

    assert [outcome.outcome for outcome in outcomes] == ["lock_wait_expired"]
    assert copies.asked == ["us"]
    assert reconciliation.record_steps[0].outcome == "stored"


def test_a_dry_run_copies_nothing() -> None:
    reconciliation = us_release_reconciliation()
    copies = record_copies(reconciliation)

    reconciliation.run(copy_record=copies, dry_run=True)

    assert copies.asked == []
    [step] = reconciliation.record_steps
    fields = step.to_json()["releases_record"]
    assert "dry run" in fields.pop("reason")
    assert fields == {
        "country": "us",
        "outcome": "skipped",
        "skipped": "dry_run",
        "incomplete": False,
    }


def test_a_staging_run_does_not_copy_releases_json() -> None:
    reconciliation = both_kinds()
    copies = record_copies(reconciliation)

    reconciliation.run(kinds=["staging"], copy_record=copies)

    assert copies.asked == []
    assert reconciliation.record_steps == []


def test_a_run_of_both_kinds_copies_once() -> None:
    reconciliation = both_kinds()
    copies = record_copies(reconciliation)

    reconciliation.run(kinds=["release", "staging"], copy_record=copies)

    assert copies.asked == ["us"]


def test_a_refused_record_does_not_leave_the_run_incomplete() -> None:
    reconciliation = us_release_reconciliation()
    copies = record_copies(
        reconciliation,
        copied=copied_record("refused", has_record=None, reason="not listed"),
    )

    reconciliation.run(copy_record=copies)

    [step] = reconciliation.record_steps
    fields = step.to_json()["releases_record"]
    assert fields["outcome"] == "refused"
    assert fields["reason"] == "not listed"
    assert fields["incomplete"] is False


def test_a_failed_copy_leaves_the_run_incomplete_and_its_builds_go_on() -> None:
    reconciliation = us_release_reconciliation()
    copies = record_copies(reconciliation, raises=RuntimeError("the store is down"))

    outcomes = reconciliation.run(copy_record=copies)

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "built"),
    ]
    [step] = reconciliation.record_steps
    fields = step.to_json()["releases_record"]
    assert fields["outcome"] == "error"
    assert "the store is down" in fields["reason"]
    assert fields["incomplete"] is True
    summary = reconciliation_attribute("summarize")(
        reconciliation.produced,
        country="us",
        kinds=["release"],
        request_id=None,
        dry_run=False,
    )
    assert summary["incomplete"] is True
    assert summary["incomplete_sources"] == []
    assert summary["releases_record"] == fields
    assert summary["outcomes"] == {"built": 2}


# The latest step ------------------------------------------------------------------


def test_a_release_run_ends_by_following_releases_json_inside_its_lock() -> None:
    reconciliation = us_release_reconciliation()

    reconciliation.run()

    # After the run's builds, under the manifest lock that
    # follow_releases_record takes itself, and inside the run's own lock.
    assert reconciliation.bun.events == [
        "release lock taken",
        "manifest read",
        f"build {CURRENT_ID}",
        "manifest lock taken",
        f"publication {CURRENT_ID}",
        "manifest lock released",
        f"build {OLDER_ID}",
        "manifest lock taken",
        f"publication {OLDER_ID}",
        "manifest lock released",
        "manifest lock taken",
        f"latest {CURRENT_ID}",
        "manifest lock released",
        "release lock released",
    ]
    [latest_call] = reconciliation.bun.steps("latest")
    assert latest_call["request"] == {"country": "us", "releaseId": CURRENT_ID}


@pytest.mark.parametrize("moved", [True, False])
def test_the_latest_step_reports_what_moved(moved: bool) -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.latest.moved = moved

    reconciliation.run()

    [step] = reconciliation.latest_steps
    assert step.to_json() == {
        "latest": {
            "country": "us",
            "outcome": "followed",
            "current_build": CURRENT_ID,
            "build_artifact_id": build_id("us", "release", CURRENT_ID),
            "made_latest": True,
            "latest_moved": moved,
            "incomplete": False,
        }
    }
    assert step.incomplete is False


def test_the_latest_step_says_why_the_latest_stayed() -> None:
    reconciliation = us_release_reconciliation()
    # The current default build can't be built, so no tree is recorded for it.
    reconciliation.bun.worker_exits[CURRENT_ID] = 2

    reconciliation.run()

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert latest["outcome"] == "followed"
    assert latest["current_build"] == CURRENT_ID
    assert latest["made_latest"] is False
    assert latest["latest_moved"] is False
    assert latest["latest_unchanged"] == "no_recorded_tree"
    assert CURRENT_ID in latest["latest_unchanged_reason"]
    assert latest["incomplete"] is False


def test_a_releases_json_the_rules_refuse_leaves_the_latest_with_its_reason() -> None:
    reconciliation = us_release_reconciliation(
        releases_json(TWO_BUILDS, current="us-calibration-attempt-unlisted")
    )

    reconciliation.run()

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert latest["outcome"] == "followed"
    assert latest["latest_unchanged"] == "releases_record_refused"
    assert "is not listed" in latest["latest_unchanged_reason"]
    assert latest["incomplete"] is False
    assert reconciliation.bun.steps("latest") == []


def test_a_country_without_releases_json_skips_the_latest_step() -> None:
    reconciliation = Reconciliation()
    reconciliation.bun.store = store_manifest("be")

    reconciliation.run(country="be")

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert "releases.json" in latest.pop("reason")
    assert latest == {
        "country": "be",
        "outcome": "skipped",
        "skipped": "no_releases_record",
        "incomplete": False,
    }
    assert reconciliation.bun.steps("latest") == []
    assert "manifest lock taken" not in reconciliation.bun.events


def test_a_dry_run_skips_the_latest_step() -> None:
    reconciliation = both_kinds()

    reconciliation.run(kinds=["release", "staging"], dry_run=True)

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert (latest["outcome"], latest["skipped"], latest["incomplete"]) == (
        "skipped",
        "dry_run",
        False,
    )
    assert reconciliation.bun.events == ["manifest read", "manifest read"]


def test_a_lock_wait_that_expires_skips_the_latest_step() -> None:
    reconciliation = both_kinds()
    reconciliation.held_locks.add(("us", "release"))

    outcomes = reconciliation.run(kinds=["release", "staging"])

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert (latest["outcome"], latest["skipped"]) == ("skipped", "lock_wait_expired")
    assert reconciliation.bun.steps("latest") == []
    # The lock's own outcome leaves the run incomplete, so Cloud Run retries.
    assert outcomes[0].incomplete is True


def test_the_latest_step_runs_after_the_time_limit() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.bun.clock = reconciliation.clock
    reconciliation.bun.seconds_per_build = 45 * MINUTE

    outcomes = reconciliation.run(time_limit_seconds=40 * MINUTE)

    assert outcome_of(outcomes, OLDER_ID).outcome == "deferred"
    [step] = reconciliation.latest_steps
    assert step.to_json()["latest"]["outcome"] == "followed"
    assert step.to_json()["latest"]["made_latest"] is True


@pytest.mark.parametrize("exit_code", [1, 3])
def test_a_latest_command_that_fails_leaves_the_run_incomplete(exit_code: int) -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.latest.exit_code = exit_code

    outcomes = reconciliation.run()

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert latest["outcome"] == "error"
    assert "CalibrationTreeCommandError" in latest["reason"]
    assert latest["incomplete"] is True
    summary = reconciliation_attribute("summarize")(
        [*outcomes, step],
        country="us",
        kinds=["release"],
        request_id=None,
        dry_run=False,
    )
    assert summary["incomplete"] is True
    assert summary["latest"]["outcome"] == "error"


def test_any_other_failure_of_the_latest_step_leaves_the_run_incomplete() -> None:
    reconciliation = us_release_reconciliation()

    def unavailable(country: str) -> FollowedLatest:
        raise RuntimeError("The database is unavailable.")

    reconciliation.run(follow_latest=unavailable)

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert latest["outcome"] == "error"
    assert "The database is unavailable." in latest["reason"]
    assert latest["incomplete"] is True


def test_a_country_the_collector_does_not_list_is_an_error_no_retry_gets_past() -> None:
    reconciliation = us_release_reconciliation()

    def not_listed(country: str) -> FollowedLatest:
        raise ValueError(f"{country} is not a country the collector lists.")

    outcomes = reconciliation.run(follow_latest=not_listed)

    [step] = reconciliation.latest_steps
    latest = step.to_json()["latest"]
    assert latest["outcome"] == "error"
    assert latest["incomplete"] is False
    summary = reconciliation_attribute("summarize")(
        [*outcomes, step],
        country="us",
        kinds=["release"],
        request_id=None,
        dry_run=False,
    )
    assert summary["incomplete"] is False


def test_a_staging_run_has_no_latest_step() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))

    outcomes = reconciliation.run(kinds=["staging"])

    assert reconciliation.latest_steps == []
    assert reconciliation.bun.steps("latest") == []
    summary = reconciliation_attribute("summarize")(
        outcomes, country="us", kinds=["staging"], request_id=None, dry_run=False
    )
    assert summary["latest"] is None
    assert summary["source_files"] is None


# Staging runs ------------------------------------------------------------------


def us_staging_reconciliation(files: Mapping[str, bytes]) -> Reconciliation:
    reconciliation = Reconciliation()
    at_head(reconciliation.hugging_face, US_STAGING, files)
    return reconciliation


def test_a_finalized_run_is_built_with_the_publisher_s_label_and_time() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.kind, outcome.source_id, outcome.outcome) == (
        "staging",
        RUN_ID,
        "built",
    )
    request = reconciliation.bun.build_of(RUN_ID)["request"]
    assert request["kind"] == "staging"
    assert request["runId"] == RUN_ID
    assert request["label"] == US_RELEASE
    # The run's progress time, before its manifest's.
    assert request["createdAt"] == "2026-11-02T09:15:00.000Z"
    assert request["hfRepo"] == US_STAGING
    assert request["hfCommitSha"] == head_commit(
        reconciliation.hugging_face, US_STAGING
    )
    assert reconciliation.bun.publication_of(RUN_ID)["publication"]["makeLatest"] is (
        False
    )


def test_a_run_without_a_candidate_or_a_progress_time_uses_its_id_and_manifest() -> (
    None
):
    reconciliation = us_staging_reconciliation(
        structured_staging_run(RUN_ID, candidate=None, progress_updated_at=None)
    )

    reconciliation.run(kinds=["staging"])

    request = reconciliation.bun.build_of(RUN_ID)["request"]
    assert request["label"] == RUN_ID
    assert request["createdAt"] == "2026-11-02T09:00:00.000Z"


@pytest.mark.parametrize("status", ["running", "failed", "blocked", "completed"])
def test_a_run_with_diagnostics_is_built_whatever_its_status(status: str) -> None:
    reconciliation = us_staging_reconciliation(
        structured_staging_run(RUN_ID, status=status)
    )

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"
    assert reconciliation.bun.build_of(RUN_ID)["request"]["runId"] == RUN_ID


def test_an_unfinished_schema_1_run_is_built() -> None:
    running = schema_1_run(OTHER_RUN_ID)
    running[f"runs/{OTHER_RUN_ID}/progress.json"] = json.dumps(
        {"schema_version": 1, "run_id": OTHER_RUN_ID, "status": "running"}
    ).encode()
    reconciliation = us_staging_reconciliation({**schema_1_run(RUN_ID), **running})

    outcomes = reconciliation.run(kinds=["staging"])

    assert outcome_of(outcomes, RUN_ID).outcome == "built"
    assert outcome_of(outcomes, OTHER_RUN_ID).outcome == "built"
    assert reconciliation.bun.build_of(RUN_ID)["request"]["label"] == RUN_ID


def test_a_schema_1_run_listed_in_runs_json_is_built() -> None:
    run = schema_1_run(RUN_ID)
    run[f"runs/{RUN_ID}/progress.json"] = json.dumps(
        {"schema_version": 1, "run_id": RUN_ID, "status": "running"}
    ).encode()
    run["runs.json"] = json.dumps(
        {"schema_version": 1, "runs": [{"run_id": RUN_ID, "status": "published"}]}
    ).encode()
    reconciliation = us_staging_reconciliation(run)

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"


def schema_1_folder_without_manifest(
    run_id: str, *, status: str | None = "completed"
) -> dict[str, bytes]:
    """A schema-1 run folder with no run manifest of its own. Its status is in
    its ``progress.json``, or, when ``status`` is None, only in ``runs.json``."""

    folder = f"runs/{run_id}"
    files = {
        f"{folder}/calibration_diagnostics.json": DIAGNOSTICS,
        f"{folder}/build_manifest.json": BUILD_MANIFEST,
    }
    if status is not None:
        files[f"{folder}/progress.json"] = json.dumps(
            {"schema_version": 1, "run_id": run_id, "status": status}
        ).encode()
    return files


def schema_1_index(statuses: Mapping[str, str]) -> dict[str, bytes]:
    """A schema-1 ``runs.json`` recording each run's status."""

    rows = [{"run_id": run_id, "status": status} for run_id, status in statuses.items()]
    return {"runs.json": json.dumps({"schema_version": 1, "runs": rows}).encode()}


def stored_staging_build(run_id: str) -> dict[str, Any]:
    return {
        "buildArtifactId": "b" * 64,
        "kind": "staging",
        "releaseId": None,
        "stagingRunId": run_id,
        "hfRepo": US_STAGING,
        "hfCommitSha": "9" * 40,
        "createdAt": "2026-11-02T09:15:00.000Z",
    }


@pytest.mark.parametrize("status_in", ["progress.json", "runs.json"])
def test_a_folder_without_a_manifest_is_listed_once_every_schema_1_run_is_stored(
    status_in: str,
) -> None:
    # Review round 1, bug 1: runs.json was read only beside a schema-1 run
    # manifest of a run the store lacks, so this folder was dropped.
    in_index = status_in == "runs.json"
    reconciliation = us_staging_reconciliation(
        {
            **schema_1_run(RUN_ID),
            **schema_1_folder_without_manifest(
                OTHER_RUN_ID, status=None if in_index else "completed"
            ),
            **schema_1_index(
                {RUN_ID: "passed", **({OTHER_RUN_ID: "published"} if in_index else {})}
            ),
        }
    )
    reconciliation.bun.store = store_manifest("us", [stored_staging_build(RUN_ID)])

    outcomes = reconciliation.run(kinds=["staging"])

    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [(RUN_ID, "already_stored"), (OTHER_RUN_ID, "built")]
    )
    request = reconciliation.bun.build_of(OTHER_RUN_ID)["request"]
    assert request["label"] == OTHER_RUN_ID
    assert request["artifacts"]["calibrationDiagnostics"]["path"] == (
        f"runs/{OTHER_RUN_ID}/calibration_diagnostics.json"
    )


def test_a_folder_without_a_manifest_beside_a_schema_1_run_is_a_schema_1_run() -> None:
    reconciliation = us_staging_reconciliation(
        {
            **schema_1_run(RUN_ID),
            **schema_1_folder_without_manifest(OTHER_RUN_ID),
            **schema_1_index({RUN_ID: "passed"}),
        }
    )

    outcomes = reconciliation.run(kinds=["staging"])

    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [(RUN_ID, "built"), (OTHER_RUN_ID, "built")]
    )


@pytest.mark.parametrize(
    "index",
    [None, {"schema_version": 2, "runs": []}],
    ids=["no-runs-json", "structured-runs-json"],
)
def test_without_a_schema_1_runs_json_a_folder_without_a_manifest_is_not_a_run(
    index: dict[str, Any] | None,
) -> None:
    files = {
        **structured_staging_run(RUN_ID),
        **schema_1_folder_without_manifest(OTHER_RUN_ID),
    }
    if index is not None:
        files["runs.json"] = json.dumps(index).encode()
    reconciliation = us_staging_reconciliation(files)

    outcomes = reconciliation.run(kinds=["staging"])

    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [(RUN_ID, "built"), (OTHER_RUN_ID, "not_a_run")]
    )
    assert OTHER_RUN_ID not in reconciliation.bun.copied_runs


#: A run folder without a run manifest of its own, beside a structured run
#: and a schema-1 run.
FOLDER_RUN_ID = "us-calibration-attempt-20261104T080000Z-9c0d1e2f"


def runs_of_every_schema() -> dict[str, bytes]:
    """A structured run, a schema-1 run and a folder without a run manifest,
    all final and none stored."""

    return {
        **structured_staging_run(RUN_ID),
        **schema_1_run(OTHER_RUN_ID),
        **schema_1_folder_without_manifest(FOLDER_RUN_ID),
    }


@pytest.mark.parametrize(
    "content",
    [b"not json", b"[]", b'"runs"'],
    ids=["not-json", "a-list", "a-string"],
)
def test_a_runs_json_that_is_not_a_json_object_is_no_index(content: bytes) -> None:
    # Review round 2, bug 1: such a runs.json stopped the whole staging kind.
    # The publisher's stagingJsonOrNull takes a body that isn't JSON as no
    # index, and asObject one that isn't an object.
    reconciliation = us_staging_reconciliation(
        {**runs_of_every_schema(), "runs.json": content}
    )

    outcomes = reconciliation.run(kinds=["staging"])

    # The schema-1 run's status is its progress's, and without an index the
    # folder without a manifest is not a run.
    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [
            (RUN_ID, "built"),
            (OTHER_RUN_ID, "built"),
            (FOLDER_RUN_ID, "not_a_run"),
        ]
    )
    assert not any(outcome.incomplete for outcome in outcomes)


def test_a_runs_json_that_can_t_be_read_leaves_only_the_runs_that_need_it() -> None:
    # Review round 2, bug 1: a failed read of runs.json stopped the whole
    # staging kind. Only a folder without a run manifest needs it, to tell
    # whether it is a run.
    reconciliation = us_staging_reconciliation(
        {**runs_of_every_schema(), **schema_1_index({FOLDER_RUN_ID: "passed"})}
    )
    reconciliation.hugging_face.datasets[US_STAGING].file_answers["runs.json"] = (
        500,
        None,
    )

    outcomes = reconciliation.run(kinds=["staging"])

    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [
            (RUN_ID, "built"),
            (OTHER_RUN_ID, "built"),
            (FOLDER_RUN_ID, "error"),
        ]
    )
    assert outcome_of(outcomes, RUN_ID).incomplete is False
    assert outcome_of(outcomes, OTHER_RUN_ID).incomplete is False
    failed = outcome_of(outcomes, FOLDER_RUN_ID)
    assert failed.incomplete is True
    assert failed.reason.startswith("runs.json could not be read")
    assert sorted(call["source"] for call in reconciliation.bun.steps("build")) == (
        sorted([RUN_ID, OTHER_RUN_ID])
    )
    summary = reconciliation_attribute("summarize")(
        outcomes, country="us", kinds=["staging"], request_id=None, dry_run=False
    )
    assert summary["incomplete"] is True
    assert [
        incomplete["source_id"] for incomplete in summary["incomplete_sources"]
    ] == [FOLDER_RUN_ID]


def test_a_stored_run_whose_folder_has_not_changed_is_not_read_again() -> None:
    reconciliation = us_staging_reconciliation(
        {**structured_staging_run(RUN_ID), **structured_staging_run(OTHER_RUN_ID)}
    )
    reconciliation.run(kinds=["staging"])
    remember_built_trees(reconciliation)
    first_reads = len(reconciliation.hugging_face.requests)

    outcomes = reconciliation.run(kinds=["staging"])

    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [(RUN_ID, "already_stored"), (OTHER_RUN_ID, "already_stored")]
    )
    assert {field_of(outcome, "run_files") for outcome in outcomes} == {"unchanged"}
    assert len(reconciliation.bun.steps("build")) == 2
    assert not [
        request
        for request in reconciliation.hugging_face.requests[first_reads:]
        if "/runs/" in request.url.path
    ]


@pytest.mark.parametrize(
    "incompatible",
    [
        structured_staging_run(RUN_ID, manifest_run_id=OTHER_RUN_ID),
        {f"runs/{RUN_ID}/run_manifest.json": b"not json"},
        {
            f"runs/{RUN_ID}/run_manifest.json": json.dumps(
                {"schema_version": 4, "run_id": RUN_ID, "status": "completed"}
            ).encode()
        },
        {
            f"runs/{RUN_ID}/run_manifest.json": json.dumps(
                {"schema_version": 2, "run_id": RUN_ID, "status": "completed"}
            ).encode()
        },
    ],
    ids=["names another run", "not json", "unknown version", "no schema name"],
)
def test_an_incompatible_run_is_reported_on_its_own_and_the_others_continue(
    incompatible: dict[str, bytes],
) -> None:
    reconciliation = us_staging_reconciliation(
        {**incompatible, **structured_staging_run(OTHER_RUN_ID)}
    )

    outcomes = reconciliation.run(kinds=["staging"])

    assert outcome_of(outcomes, RUN_ID).outcome == "unbuildable"
    assert outcome_of(outcomes, RUN_ID).incomplete is False
    assert outcome_of(outcomes, OTHER_RUN_ID).outcome == "built"


BUNDLE_COMMIT = "5" * 40


def staged_dataset_receipt(**changes: Any) -> bytes:
    """A run's staged_dataset receipt for a bundle in the US release repo."""

    return json.dumps(
        {
            "status": "uploaded",
            "run_id": RUN_ID,
            RECORD_REPO_KEY: US_RELEASES,
            "prefix": f"staged/{RUN_ID}",
            "revision": BUNDLE_COMMIT,
            "files": {"calibration_diagnostics.json": {"sha256": sha256(DIAGNOSTICS)}},
            **changes,
        }
    ).encode()


def without_diagnostics(files: Mapping[str, bytes]) -> dict[str, bytes]:
    return {
        path: content
        for path, content in files.items()
        if not path.endswith("calibration_diagnostics.json")
    }


# Review round 1, bug 2: the staging readers' resolveStagingCalibrationSource
# finds no calibration source for these runs, so they have no tree.
RUNS_WITHOUT_DIAGNOSTICS = {
    "schema-1-run-without-diagnostics": without_diagnostics(schema_1_run(RUN_ID)),
    "structured-run-declaring-neither": structured_staging_run(RUN_ID, artifacts={}),
    "receipt-of-a-skipped-staging": structured_staging_run(
        RUN_ID,
        artifacts={"staged_dataset": staged_dataset_receipt(status="skipped")},
    ),
    "receipt-recording-no-diagnostics": structured_staging_run(
        RUN_ID,
        artifacts={
            "staged_dataset": staged_dataset_receipt(
                files={"microcosm_us_2025.h5": {"sha256": sha256(b"rows")}}
            )
        },
    ),
}


@pytest.mark.parametrize("case", sorted(RUNS_WITHOUT_DIAGNOSTICS))
def test_a_run_without_calibration_diagnostics_is_copied_without_a_tree(
    case: str,
) -> None:
    reconciliation = us_staging_reconciliation(RUNS_WITHOUT_DIAGNOSTICS[case])

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (RUN_ID, "ineligible")
    assert outcome.reason.startswith("Staging run has no calibration diagnostics")
    assert field_of(outcome, "run_files") == "copied"
    assert outcome.incomplete is False
    assert reconciliation.bun.steps("build") == []
    assert RUN_ID in reconciliation.bun.copied_runs


def test_a_dry_run_reports_a_run_without_diagnostics_as_ineligible() -> None:
    reconciliation = us_staging_reconciliation(
        RUNS_WITHOUT_DIAGNOSTICS["structured-run-declaring-neither"]
    )

    [outcome] = reconciliation.run(kinds=["staging"], dry_run=True)

    assert outcome.outcome == "ineligible"


DAMAGED_RUNS = {
    "declared-diagnostics-absent": structured_staging_run(
        RUN_ID, artifacts={}, declared={"calibration_diagnostics": DIAGNOSTICS}
    ),
    "recorded-bundle-file-absent": structured_staging_run(
        RUN_ID, artifacts={"staged_dataset": staged_dataset_receipt()}
    ),
}


@pytest.mark.parametrize("case", sorted(DAMAGED_RUNS))
def test_a_final_run_whose_declared_diagnostics_are_absent_stays_unbuildable(
    case: str,
) -> None:
    reconciliation = us_staging_reconciliation(DAMAGED_RUNS[case])
    # The bundle's commit exists, without the diagnostics its receipt records.
    reconciliation.hugging_face.datasets[US_RELEASES].revisions[BUNDLE_COMMIT] = {
        f"staged/{RUN_ID}/microcosm_us_2025.h5": b"rows"
    }

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (RUN_ID, "unbuildable")
    assert outcome.incomplete is False


def test_a_staged_run_a_submission_is_still_processing_is_skipped() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.submissions.folders.add(("us", f"staged/{RUN_ID}"))

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "submission_in_progress"
    assert reconciliation.bun.steps("build") == []


def test_the_newest_finalized_runs_are_built_first() -> None:
    reconciliation = us_staging_reconciliation(
        {
            **structured_staging_run(
                RUN_ID, progress_updated_at="2026-11-02T09:15:00Z"
            ),
            **structured_staging_run(
                OTHER_RUN_ID, progress_updated_at="2026-11-03T09:15:00Z"
            ),
        }
    )

    reconciliation.run(kinds=["staging"])

    assert [call["source"] for call in reconciliation.bun.steps("build")] == [
        OTHER_RUN_ID,
        RUN_ID,
    ]


# Copies of run files --------------------------------------------------------------


def remember_built_trees(reconciliation: Reconciliation) -> None:
    """The store's manifest after this run's publications, as the real one has it."""

    reconciliation.bun.store = store_manifest(
        "us",
        [
            stored_entry(
                "staging",
                call["source"],
                call["publication"]["worker"]["buildArtifactId"],
            )
            for call in reconciliation.bun.steps("publication")
        ],
    )


def copied_contents(
    reconciliation: Reconciliation,
) -> list[dict[str, dict[str, bytes]]]:
    """What each publication of run files gave the command, by run and file."""

    return [
        call["contents"]
        for call in reconciliation.bun.steps("run files publish")
        if call["contents"]
    ]


def field_of(outcome: Any, name: str) -> Any:
    """A field of an outcome's document, ``None`` while it has no such field."""

    return outcome.to_json().get(name)


def stored_tree(
    reconciliation: Reconciliation, run_id: str, sources: Mapping[str, bytes]
) -> None:
    """A stored tree of ``run_id`` built from ``sources``, by the tree's role names."""

    build = "b" * 64
    reconciliation.bun.store = store_manifest(
        "us", [stored_entry("staging", run_id, build)]
    )
    reconciliation.bun.tree_sources[build] = {
        role: {"sha256": sha256(content)} for role, content in sources.items()
    }


def test_the_files_the_dashboard_reads_are_copied_for_every_status() -> None:
    folder = f"runs/{RUN_ID}"
    run = structured_staging_run(RUN_ID, status="running", artifacts={})
    run |= {
        f"{folder}/events.ndjson": b'{"sequence": 1}\n',
        f"{folder}/calibration_progress.json": b'{"epoch": 1}',
        f"{folder}/reform_validation.json": b'{"reforms": []}',
        f"{folder}/artifacts/staged_dataset.json": b'{"status": "skipped"}',
        f"{folder}/artifacts/fit_summary.json": b'{"not": "read"}',
        f"{folder}/stored_inputs.json": b'{"not": "read"}',
    }
    reconciliation = us_staging_reconciliation(run)

    [outcome] = reconciliation.run(kinds=["staging"])

    assert field_of(outcome, "run_files") == "copied"
    assert field_of(outcome, "copied_run_files") == 6
    [published] = copied_contents(reconciliation)
    assert sorted(published[RUN_ID]) == [
        "artifacts/staged_dataset.json",
        "calibration_progress.json",
        "events.ndjson",
        "progress.json",
        "reform_validation.json",
        "run_manifest.json",
    ]
    assert published[RUN_ID]["events.ndjson"] == b'{"sequence": 1}\n'
    assert not any(
        path.endswith(("fit_summary.json", "stored_inputs.json"))
        for path in reconciliation.hugging_face.downloaded_paths()
    )


def test_a_us_version_2_run_s_reform_validation_is_copied_from_its_artifacts_folder() -> (
    None
):
    reconciliation = us_staging_reconciliation(us_version_2_run(RUN_ID))

    [outcome] = reconciliation.run(kinds=["staging"])

    assert field_of(outcome, "run_files") == "copied"
    [published] = copied_contents(reconciliation)
    assert sorted(published[RUN_ID]) == [
        "artifacts/reform_validation.json",
        "progress.json",
        "run_manifest.json",
    ]
    assert published[RUN_ID]["artifacts/reform_validation.json"] == REFORM_VALIDATION


def test_the_copied_run_files_are_the_package_s_staging_run_file_names() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "packages/calibration-tree/src/staging-run-files.ts"
    ).read_text(encoding="utf-8")
    listed = source.split("export const STAGING_RUN_FILE_NAMES = [", 1)[1]
    names = re.findall(r'"([^"]+)"', listed.split("] as const;", 1)[0])

    module = importlib.import_module(RUN_FILES_MODULE)

    assert names == list(module.COPIED_RUN_FILES)


def test_a_copy_records_the_head_commit_and_is_read_at_it() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    head = head_commit(reconciliation.hugging_face, US_STAGING)

    reconciliation.run(kinds=["staging"])

    publishes = reconciliation.bun.steps("run files publish")
    assert publishes, "The run's files were not copied."
    publish = publishes[0]
    assert publish["request"]["hfRepo"] == US_STAGING
    assert publish["request"]["hfCommitSha"] == head
    resolved = [
        str(request.url)
        for request in reconciliation.hugging_face.requests
        if "/resolve/" in request.url.path and "/progress.json" in request.url.path
    ]
    assert resolved
    assert all(f"/resolve/{head}/" in address for address in resolved)


def test_a_folder_without_run_documents_is_not_a_run() -> None:
    other_folder = "runs/lwi-county-poc-20261117"
    reconciliation = us_staging_reconciliation(
        {
            **schema_1_run(RUN_ID),
            **schema_1_index({RUN_ID: "passed"}),
            f"{other_folder}/county-poc/calibration_diagnostics.json": DIAGNOSTICS,
            f"{other_folder}/agi.log": b"log",
        }
    )

    outcomes = reconciliation.run(kinds=["staging"])

    assert outcome_of(outcomes, "lwi-county-poc-20261117").outcome == "not_a_run"
    assert outcome_of(outcomes, "lwi-county-poc-20261117").incomplete is False
    assert sorted(reconciliation.bun.copied_runs) == [RUN_ID]
    assert not any(
        other_folder in path for path in reconciliation.hugging_face.downloaded_paths()
    )


def test_a_changed_file_is_copied_again_without_rebuilding_the_tree() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.run(kinds=["staging"])
    remember_built_trees(reconciliation)
    at_head(
        reconciliation.hugging_face,
        US_STAGING,
        structured_staging_run(RUN_ID, status="failed"),
    )
    reconciliation.bun.tree_sources[build_id("us", "staging", RUN_ID)] = {
        "calibrationDiagnostics": {"sha256": sha256(DIAGNOSTICS)}
    }

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "already_stored"
    assert field_of(outcome, "run_files") == "copied"
    assert len(copied_contents(reconciliation)) == 2
    assert b'"failed"' in (copied_contents(reconciliation)[1][RUN_ID]["progress.json"])
    assert len(reconciliation.bun.steps("build")) == 1


def test_a_stored_tree_of_the_same_files_is_kept_and_remembered() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": DIAGNOSTICS})

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "already_stored"
    assert outcome.build_artifact_id == "b" * 64
    assert reconciliation.bun.steps("build") == []
    record = reconciliation.bun.copied_runs[RUN_ID]
    assert record["treeCheck"] == {
        "folderFingerprint": record["folderFingerprint"],
        "buildArtifactId": "b" * 64,
    }


def test_changed_diagnostics_replace_the_run_s_tree() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": b"older"})

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"
    assert field_of(outcome, "replaced_build_artifact_id") == "b" * 64
    publication = reconciliation.bun.publication_of(RUN_ID)["publication"]
    assert publication["replaceStagingRun"] is True
    assert reconciliation.bun.copied_runs[RUN_ID]["treeCheck"]["buildArtifactId"] == (
        build_id("us", "staging", RUN_ID)
    )


def test_a_manifest_that_arrives_later_replaces_the_run_s_tree() -> None:
    reconciliation = us_staging_reconciliation(schema_1_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": DIAGNOSTICS})

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"
    assert reconciliation.bun.publication_of(RUN_ID)["publication"]["replaceStagingRun"]


def test_a_file_only_the_stored_tree_has_does_not_replace_it() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(
        reconciliation,
        RUN_ID,
        {"calibrationDiagnostics": DIAGNOSTICS, "buildManifest": BUILD_MANIFEST},
    )

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "already_stored"
    assert reconciliation.bun.steps("build") == []


def test_a_staging_build_may_use_a_tree_stored_under_its_build_id() -> None:
    reconciliation = both_kinds()

    reconciliation.run(kinds=["release", "staging"])

    assert reconciliation.bun.publication_of(RUN_ID)["publication"].get(
        "reuseStoredTree"
    )
    assert (
        "reuseStoredTree"
        not in (reconciliation.bun.publication_of(CURRENT_ID)["publication"])
    )


def test_a_restored_tree_is_reported_as_it_is_stored() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.restored_trees[RUN_ID] = {
        "hfCommitSha": "a" * 40,
        "createdAt": "2026-10-01T00:00:00.000Z",
        "label": "the-stored-label",
    }

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"
    assert outcome.hf_commit == "a" * 40
    assert outcome.created_at == "2026-10-01T00:00:00.000Z"
    assert outcome.label == "the-stored-label"


def test_a_repeated_refusal_still_names_the_copies_that_differ() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.publication_exits[RUN_ID] = 2
    reconciliation.bun.source_file_conflicts[RUN_ID] = ["reformValidation"]
    [first] = reconciliation.run(kinds=["staging"])
    assert first.source_file_conflicts == ["reformValidation"]

    [second] = reconciliation.run(kinds=["staging"])

    assert second.outcome == "refused"
    assert second.source_file_conflicts == ["reformValidation"]
    assert len(reconciliation.bun.steps("build")) == 1


def test_a_changed_stored_build_reopens_a_recorded_refusal() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.worker_exits[RUN_ID] = 2
    reconciliation.run(kinds=["staging"])
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": DIAGNOSTICS})

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "already_stored"


def test_tree_results_are_saved_after_each_build() -> None:
    reconciliation = us_staging_reconciliation(
        {**structured_staging_run(RUN_ID), **structured_staging_run(OTHER_RUN_ID)}
    )

    reconciliation.run(kinds=["staging"])

    steps = [
        call["step"]
        for call in reconciliation.bun.calls
        if call["step"] == "build"
        or (call["step"] == "run files publish" and call["request"]["treeChecks"])
    ]
    assert steps == ["build", "run files publish", "build", "run files publish"]


def test_tree_results_and_removals_are_saved_together() -> None:
    gone = structured_staging_run(OTHER_RUN_ID)
    reconciliation = us_staging_reconciliation(
        {**structured_staging_run(RUN_ID), **gone}
    )
    reconciliation.run(kinds=["staging"])
    remember_built_trees(reconciliation)
    dataset = reconciliation.hugging_face.datasets[US_STAGING]
    for run_file in gone:
        del dataset.files[run_file]
    at_head(
        reconciliation.hugging_face,
        US_STAGING,
        structured_staging_run(RUN_ID, status="failed"),
    )

    reconciliation.run(kinds=["staging"])

    assert reconciliation.bun.copied_runs[OTHER_RUN_ID].get("removedAt")
    record = reconciliation.bun.copied_runs[RUN_ID]
    assert record["treeCheck"]["folderFingerprint"] == record["folderFingerprint"]


def test_a_new_tree_does_not_ask_to_replace_anything() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))

    reconciliation.run(kinds=["staging"])

    assert (
        "replaceStagingRun"
        not in (reconciliation.bun.publication_of(RUN_ID)["publication"])
    )


def test_a_tree_stored_by_another_writer_is_compared_again() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.run(kinds=["staging"])
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": b"older"})

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"
    assert field_of(outcome, "run_files") == "unchanged"
    assert len(reconciliation.bun.steps("build")) == 2


def test_a_stored_tree_that_can_t_be_read_leaves_the_run_incomplete() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": DIAGNOSTICS})
    reconciliation.bun.run_file_exits["tree-sources"] = 3

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "error"
    assert outcome.incomplete is True
    assert reconciliation.bun.steps("build") == []


def test_a_stored_tree_whose_index_is_missing_is_refused_until_it_changes() -> None:
    # The tree-sources action exits 2 when the store holds no index for the
    # build: running again can't help, so the backfill's executions must not
    # stay incomplete over it.
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": DIAGNOSTICS})
    reconciliation.bun.run_file_exits["tree-sources"] = 2

    [first] = reconciliation.run(kinds=["staging"])

    assert first.outcome == "refused"
    assert first.incomplete is False
    assert "index" in first.reason
    assert reconciliation.bun.steps("build") == []

    [second] = reconciliation.run(kinds=["staging"])

    assert (second.outcome, second.reason) == ("refused", first.reason)
    assert len(reconciliation.bun.steps("run files tree-sources")) == 1


@pytest.mark.parametrize(
    ("exits", "expected"),
    [("worker_exits", "unbuildable"), ("publication_exits", "refused")],
)
def test_a_final_refusal_is_not_tried_again_until_the_folder_changes(
    exits: str, expected: str
) -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    getattr(reconciliation.bun, exits)[RUN_ID] = 2
    [first] = reconciliation.run(kinds=["staging"])
    assert first.outcome == expected
    reconciliation.hugging_face.requests.clear()

    [second] = reconciliation.run(kinds=["staging"])

    assert second.outcome == expected
    assert second.reason == first.reason
    assert second.incomplete is False
    assert len(reconciliation.bun.steps("build")) == 1
    assert not [
        request
        for request in reconciliation.hugging_face.requests
        if "/resolve/" in request.url.path
    ]

    at_head(
        reconciliation.hugging_face,
        US_STAGING,
        structured_staging_run(RUN_ID, status="failed"),
    )
    reconciliation.run(kinds=["staging"])
    assert len(reconciliation.bun.steps("build")) == 2


def test_a_run_with_unreadable_documents_is_not_read_again_while_unchanged() -> None:
    reconciliation = us_staging_reconciliation(
        {f"runs/{RUN_ID}/run_manifest.json": b"not json"}
    )
    [first] = reconciliation.run(kinds=["staging"])
    assert first.outcome == "unbuildable"
    reconciliation.hugging_face.requests.clear()

    [second] = reconciliation.run(kinds=["staging"])

    assert (second.outcome, second.reason) == ("unbuildable", first.reason)
    assert not [
        request
        for request in reconciliation.hugging_face.requests
        if "/resolve/" in request.url.path
    ]


def test_the_backfill_option_tries_a_final_refusal_again() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.worker_exits[RUN_ID] = 2
    reconciliation.run(kinds=["staging"])
    reconciliation.bun.worker_exits.clear()

    [outcome] = run_including_older_runs(reconciliation)

    assert outcome.outcome == "built"
    assert len(reconciliation.bun.steps("build")) == 2


def test_older_runs_can_be_covered_while_a_final_refusal_is_repeated() -> None:
    # The backfill's staging step: every execution and retry covers the older
    # runs, but a refusal recorded for an unchanged folder is not built again.
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.worker_exits[RUN_ID] = 2
    [first] = reconciliation.run(kinds=["staging"])
    assert first.outcome == "unbuildable"
    parameters = inspect.signature(
        reconciliation_module().reconcile_calibration_trees
    ).parameters
    assert "retry_refusals" in parameters

    [second] = reconciliation.run(
        kinds=["staging"], include_older_runs=True, retry_refusals=False
    )

    assert (second.outcome, second.reason) == ("unbuildable", first.reason)
    assert second.incomplete is False
    assert len(reconciliation.bun.steps("build")) == 1


def test_a_refused_replacement_is_not_reported_as_stored() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": b"older"})
    reconciliation.bun.publication_exits[RUN_ID] = 2

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "refused"
    assert "b" * 64 in outcome.reason
    assert build_id("us", "staging", RUN_ID) in outcome.reason


def test_a_run_removed_from_hugging_face_is_marked_and_returns_with_its_folder() -> (
    None
):
    run = structured_staging_run(RUN_ID)
    reconciliation = us_staging_reconciliation(
        {**run, **structured_staging_run(OTHER_RUN_ID)}
    )
    reconciliation.run(kinds=["staging"])
    remember_built_trees(reconciliation)
    dataset = reconciliation.hugging_face.datasets[US_STAGING]
    for run_file in run:
        del dataset.files[run_file]

    outcomes = reconciliation.run(kinds=["staging"])

    assert outcomes_by_source(outcomes) == [(OTHER_RUN_ID, "already_stored")]
    assert reconciliation.bun.copied_runs[RUN_ID].get("removedAt")

    dataset.files.update(run)
    outcomes = reconciliation.run(kinds=["staging"])

    assert field_of(outcome_of(outcomes, RUN_ID), "run_files") == "copied"
    assert "removedAt" not in reconciliation.bun.copied_runs[RUN_ID]


def test_a_file_too_large_to_copy_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconciliation_module(), "MAX_COPIED_FILE_BYTES", 4000)
    run = structured_staging_run(RUN_ID)
    run[f"runs/{RUN_ID}/events.ndjson"] = b"x" * 5000
    reconciliation = us_staging_reconciliation(run)

    [outcome] = reconciliation.run(kinds=["staging"])

    assert field_of(outcome, "run_files") == "copied"
    assert "events.ndjson" in (field_of(outcome, "run_files_reason") or "")
    assert reconciliation.bun.copied_runs[RUN_ID]["omittedFiles"] == ["events.ndjson"]


def test_a_dry_run_reports_copies_and_replacements_and_writes_nothing() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    stored_tree(reconciliation, RUN_ID, {"calibrationDiagnostics": b"older"})

    [outcome] = reconciliation.run(kinds=["staging"], dry_run=True)

    assert outcome.outcome == "would_build"
    assert field_of(outcome, "run_files") == "would_copy"
    assert field_of(outcome, "replaced_build_artifact_id") == "b" * 64
    assert reconciliation.bun.steps("run files publish") == []
    assert reconciliation.bun.copied_runs == {}
    assert not any(
        path.endswith("events.ndjson")
        for path in reconciliation.hugging_face.downloaded_paths()
    )


def test_a_file_that_can_t_be_read_leaves_only_its_run_incomplete() -> None:
    reconciliation = us_staging_reconciliation(
        {**structured_staging_run(RUN_ID), **structured_staging_run(OTHER_RUN_ID)}
    )
    reconciliation.hugging_face.datasets[US_STAGING].file_answers[
        f"runs/{RUN_ID}/progress.json"
    ] = (500, None)

    outcomes = reconciliation.run(kinds=["staging"])

    failed = outcome_of(outcomes, RUN_ID)
    assert field_of(failed, "run_files") == "error"
    assert failed.incomplete is True
    assert field_of(failed, "run_files_reason")
    assert field_of(outcome_of(outcomes, OTHER_RUN_ID), "run_files") == "copied"
    assert outcome_of(outcomes, OTHER_RUN_ID).incomplete is False
    assert sorted(reconciliation.bun.copied_runs) == [OTHER_RUN_ID]


def test_a_failed_publication_of_run_files_leaves_the_run_incomplete() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.run_file_exits["publish"] = 3

    outcomes = reconciliation.run(kinds=["staging"])

    outcome = outcome_of(outcomes, RUN_ID)
    assert field_of(outcome, "run_files") == "error"
    assert outcome.incomplete is True


def test_an_index_that_can_t_be_read_is_an_error_for_the_kind() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun.run_file_exits["read"] = 3

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (None, "error")
    assert outcome.incomplete is True
    assert reconciliation.bun.steps("build") == []


def test_run_files_are_saved_in_batches_so_a_stopped_job_keeps_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if importlib.util.find_spec(RUN_FILES_MODULE) is None:
        pytest.fail(f"{RUN_FILES_MODULE} does not exist yet.")
    monkeypatch.setattr(
        importlib.import_module(RUN_FILES_MODULE), "RUN_FILE_BATCH_SIZE", 1
    )
    reconciliation = us_staging_reconciliation(
        {**structured_staging_run(RUN_ID), **structured_staging_run(OTHER_RUN_ID)}
    )

    reconciliation.run(kinds=["staging"])

    published = copied_contents(reconciliation)
    assert sorted(run_id for batch in published for run_id in batch) == sorted(
        [RUN_ID, OTHER_RUN_ID]
    )
    assert all(len(batch) <= 1 for batch in published)


def test_no_copy_starts_after_the_time_limit() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))

    [outcome] = reconciliation.run(kinds=["staging"], time_limit_seconds=0)

    assert field_of(outcome, "run_files") == "deferred"
    assert outcome.incomplete is True
    assert reconciliation.bun.steps("run files publish") == []


def test_the_summary_counts_what_became_of_the_run_files() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))

    outcomes = reconciliation.run(kinds=["staging"])

    summary = reconciliation_attribute("summarize")(
        outcomes, country="us", kinds=["staging"], request_id=None, dry_run=False
    )
    assert summary.get("run_files") == {"copied": 1}


# Staged bundles in the staging repo ------------------------------------------------

#: A bundle that 1.2 · 3's ``microcosm-stage-release-build`` stages from a
#: finished build folder: its run ID is the build's name, with no run folder.
BUNDLE_ID = "us-national-2026-12-20"
#: The commit that last changed the bundle's folder, and when.
BUNDLE_FOLDER_COMMIT = "7" * 40
#: Before the job's start: no bundle is left to the backfill.
BUNDLE_STAGED_AT = "2026-10-01T10:00:00.000Z"
VERIFICATION_REPORT = json.dumps(
    {
        "kind": "microcosm_verification_report",
        "schema_version": 1,
        "verdict": "passed",
        "release_candidate": True,
        "release": US_RELEASE,
        "build": BUNDLE_ID,
        "groups": {
            "build": {
                "mode": "enforce",
                "verdict": "passed",
                "entries": [],
                "blocking": [],
            },
            "promotion": {
                "mode": "report",
                "verdict": "passed",
                "entries": [],
                "blocking": [],
            },
        },
    }
).encode()


def staged_bundle(
    bundle_id: str, *, report: bytes | None = VERIFICATION_REPORT
) -> dict[str, bytes]:
    """A bundle folder as Microcosm's ``staged_manifest`` writes it, with its report."""

    folder = f"staged/{bundle_id}"
    files = {
        f"{folder}/calibration_diagnostics.json": DIAGNOSTICS,
        f"{folder}/microcosm_us_2025.h5": b"rows",
    }
    if report is not None:
        files[f"{folder}/verification_report.json"] = report
    manifest = {
        "schema_name": "microcosm.staged-dataset.manifest",
        "schema_version": 1,
        "run_id": bundle_id,
        "files": {
            path.rpartition("/")[2]: {"sha256": sha256(content), "bytes": len(content)}
            for path, content in files.items()
        },
        "telemetry": None,
        "expires_at": "2027-01-20T00:00:00Z",
    }
    files[f"{folder}/staged_manifest.json"] = json.dumps(manifest).encode()
    return files


def us_bundle_reconciliation(files: Mapping[str, bytes]) -> Reconciliation:
    reconciliation = us_staging_reconciliation(files)
    dataset = reconciliation.hugging_face.datasets[US_STAGING]
    dataset.last_commits[f"staged/{BUNDLE_ID}"] = (
        BUNDLE_FOLDER_COMMIT,
        BUNDLE_STAGED_AT,
    )
    return reconciliation


def staged_listings(reconciliation: Reconciliation) -> list[httpx.Request]:
    """The listings of the staging repo's ``staged`` folder with last commits."""

    head = head_commit(reconciliation.hugging_face, US_STAGING)
    return [
        request
        for request in reconciliation.hugging_face.requests
        if request.url.path == f"/api/datasets/{US_STAGING}/tree/{head}/staged"
        and request.url.params.get("expand") == "true"
    ]


def copied_staged_bundles(
    reconciliation: Reconciliation,
) -> list[dict[str, dict[str, bytes]]]:
    """What each publication gave the command of staged bundles, by bundle and file."""

    return [
        call["staged_bundle_contents"]
        for call in reconciliation.bun.steps("run files publish")
        if call.get("staged_bundle_contents")
    ]


def test_a_staged_bundle_without_a_run_folder_gets_a_tree() -> None:
    reconciliation = us_bundle_reconciliation(
        {**staged_bundle(BUNDLE_ID), **structured_staging_run(RUN_ID)}
    )

    outcomes = reconciliation.run(kinds=["staging"])

    assert sorted(outcomes_by_source(outcomes)) == sorted(
        [(BUNDLE_ID, "built"), (RUN_ID, "built")]
    )
    request = reconciliation.bun.build_of(BUNDLE_ID)["request"]
    assert request["kind"] == "staging"
    assert request["runId"] == BUNDLE_ID
    assert request["label"] == BUNDLE_ID
    assert request["hfRepo"] == US_STAGING
    assert request["hfCommitSha"] == head_commit(
        reconciliation.hugging_face, US_STAGING
    )
    # The folder's last commit, even one before the job's start.
    assert request["createdAt"] == BUNDLE_STAGED_AT
    assert request["artifacts"]["calibrationDiagnostics"]["path"] == (
        f"staged/{BUNDLE_ID}/calibration_diagnostics.json"
    )
    assert reconciliation.bun.publication_of(BUNDLE_ID)["publication"][
        "makeLatest"
    ] is (False)
    assert len(staged_listings(reconciliation)) == 1


def test_a_staging_repo_without_staged_bundles_reads_no_staged_listing() -> None:
    reconciliation = us_bundle_reconciliation(structured_staging_run(RUN_ID))

    reconciliation.run(kinds=["staging"])

    assert staged_listings(reconciliation) == []


def test_a_staged_bundle_and_a_run_folder_of_the_same_id_have_one_tree() -> None:
    reconciliation = us_staging_reconciliation(
        {**staged_bundle(RUN_ID), **structured_staging_run(RUN_ID)}
    )

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (RUN_ID, "built")
    [build] = reconciliation.bun.steps("build")
    assert build["request"]["artifacts"]["calibrationDiagnostics"]["path"] == (
        f"runs/{RUN_ID}/artifacts/calibration_diagnostics.json"
    )
    # The bundle's verdict and expiry are recorded either way.
    assert RUN_ID in reconciliation.bun.copied_staged_bundles
    assert field_of(outcome, "staged_bundle_files") == "copied"


def test_a_staged_bundle_listed_without_a_last_commit_is_an_incomplete_error() -> None:
    reconciliation = us_staging_reconciliation(staged_bundle(BUNDLE_ID))
    dataset = reconciliation.hugging_face.datasets[US_STAGING]
    dataset.last_commits[f"staged/{BUNDLE_ID}"] = None

    outcomes = reconciliation.run(kinds=["staging"])

    outcome = outcome_of(outcomes, BUNDLE_ID)
    assert (outcome.outcome, outcome.incomplete) == ("error", True)
    assert f"no last commit for staged/{BUNDLE_ID}" in outcome.reason
    assert copied_staged_bundles(reconciliation) == []
    assert reconciliation.bun.steps("build") == []


def test_a_staged_bundle_a_submission_is_still_processing_is_skipped() -> None:
    reconciliation = us_bundle_reconciliation(staged_bundle(BUNDLE_ID))
    reconciliation.submissions.folders.add(("us", f"staged/{BUNDLE_ID}"))

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (BUNDLE_ID, "submission_in_progress")
    assert reconciliation.bun.steps("build") == []


def test_a_staged_bundle_s_settled_tree_is_not_looked_at_again() -> None:
    reconciliation = us_bundle_reconciliation(staged_bundle(BUNDLE_ID))
    reconciliation.run(kinds=["staging"])
    remember_built_trees(reconciliation)
    built = reconciliation.bun.copied_staged_bundles[BUNDLE_ID]["treeCheck"]
    assert built["buildArtifactId"] == build_id("us", "staging", BUNDLE_ID)
    reconciliation.bun.calls.clear()

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (BUNDLE_ID, "already_stored")
    assert field_of(outcome, "staged_bundle_files") == "unchanged"
    assert reconciliation.bun.steps("build") == []
    assert reconciliation.bun.steps("run files tree-sources") == []


def test_a_staged_bundle_without_diagnostics_is_ineligible_and_still_copied() -> None:
    files = {
        path: content
        for path, content in staged_bundle(BUNDLE_ID).items()
        if not path.endswith("calibration_diagnostics.json")
    }
    reconciliation = us_bundle_reconciliation(files)

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (BUNDLE_ID, "ineligible")
    assert field_of(outcome, "staged_bundle_files") == "copied"
    check = reconciliation.bun.copied_staged_bundles[BUNDLE_ID]["treeCheck"]
    assert check["outcome"] == "ineligible"


def test_staged_bundle_files_are_copied() -> None:
    reconciliation = us_bundle_reconciliation(
        {**staged_bundle(BUNDLE_ID), **structured_staging_run(RUN_ID)}
    )

    outcomes = reconciliation.run(kinds=["staging"])

    bundle = outcome_of(outcomes, BUNDLE_ID)
    assert field_of(bundle, "staged_bundle_files") == "copied"
    assert field_of(bundle, "copied_staged_bundle_files") == 2
    # In one batch with the runs' files.
    [publish] = [
        call
        for call in reconciliation.bun.steps("run files publish")
        if call["request"]["runs"]
    ]
    request = publish["request"]
    assert [run["runId"] for run in request["runs"]] == [RUN_ID]
    [bundle_request] = request["stagedBundles"]
    assert bundle_request["runId"] == BUNDLE_ID
    assert bundle_request["hfCommitSha"] == BUNDLE_FOLDER_COMMIT
    assert bundle_request["stagedAt"] == BUNDLE_STAGED_AT
    assert re.fullmatch(r"[0-9a-f]{64}", bundle_request["folderFingerprint"])
    folder = f"staged/{BUNDLE_ID}"
    assert publish["staged_bundle_contents"][BUNDLE_ID] == {
        "staged_manifest.json": staged_bundle(BUNDLE_ID)[
            f"{folder}/staged_manifest.json"
        ],
        "verification_report.json": VERIFICATION_REPORT,
    }
    assert not any(
        path.endswith("microcosm_us_2025.h5")
        for path in reconciliation.hugging_face.downloaded_paths()
    )

    outcomes = reconciliation.run(kinds=["staging"])

    assert field_of(outcome_of(outcomes, BUNDLE_ID), "staged_bundle_files") == (
        "unchanged"
    )

    dataset = reconciliation.hugging_face.datasets[US_STAGING]
    for path in staged_bundle(BUNDLE_ID):
        del dataset.files[path]
    outcomes = reconciliation.run(kinds=["staging"])

    assert BUNDLE_ID not in {outcome.source_id for outcome in outcomes}
    assert reconciliation.bun.copied_staged_bundles[BUNDLE_ID].get("removedAt")
    assert "removedAt" not in reconciliation.bun.copied_runs[RUN_ID]


def test_a_staged_bundle_counts_as_one_toward_a_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if importlib.util.find_spec(RUN_FILES_MODULE) is None:
        pytest.fail(f"{RUN_FILES_MODULE} does not exist yet.")
    monkeypatch.setattr(
        importlib.import_module(RUN_FILES_MODULE), "RUN_FILE_BATCH_SIZE", 1
    )
    reconciliation = us_bundle_reconciliation(
        {**staged_bundle(BUNDLE_ID), **structured_staging_run(RUN_ID)}
    )

    reconciliation.run(kinds=["staging"])

    publishes = [
        call["request"]
        for call in reconciliation.bun.steps("run files publish")
        if call["request"]["runs"] or call["request"].get("stagedBundles")
    ]
    assert [
        len(request["runs"]) + len(request.get("stagedBundles", []))
        for request in publishes
    ] == [1, 1]


def test_a_dry_run_copies_no_staged_bundle() -> None:
    reconciliation = us_bundle_reconciliation(staged_bundle(BUNDLE_ID))

    [outcome] = reconciliation.run(kinds=["staging"], dry_run=True)

    assert (outcome.source_id, outcome.outcome) == (BUNDLE_ID, "would_build")
    assert field_of(outcome, "staged_bundle_files") == "would_copy"
    assert reconciliation.bun.steps("run files publish") == []


def test_the_copied_staged_bundle_files_are_the_package_s_names() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "packages/calibration-tree/src/staging-run-files.ts"
    ).read_text(encoding="utf-8")
    assert "export const STAGED_BUNDLE_FILE_NAMES = [" in source
    listed = source.split("export const STAGED_BUNDLE_FILE_NAMES = [", 1)[1]
    names = re.findall(r'"([^"]+)"', listed.split("] as const;", 1)[0])

    module = importlib.import_module(RUN_FILES_MODULE)

    assert names == list(getattr(module, "COPIED_STAGED_BUNDLE_FILES", ()))


# Runs older than the job's start ----------------------------------------------------


def run_changed_at(date: str) -> Reconciliation:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.hugging_face.datasets[US_STAGING].last_commits[f"runs/{RUN_ID}"] = (
        FOLDER_COMMIT,
        date,
    )
    return reconciliation


def run_including_older_runs(
    reconciliation: Reconciliation, **options: Any
) -> list[Any]:
    parameters = inspect.signature(
        reconciliation_module().reconcile_calibration_trees
    ).parameters
    if "include_older_runs" not in parameters:
        pytest.fail("reconcile_calibration_trees has no include_older_runs yet.")
    return reconciliation.run(kinds=["staging"], include_older_runs=True, **options)


def test_the_job_leaves_a_run_older_than_its_start_to_the_backfill() -> None:
    reconciliation = run_changed_at(BEFORE_JOB_START_DATE)

    outcomes = reconciliation.run(kinds=["staging"])

    assert outcomes_by_source(outcomes) == [(RUN_ID, "older_run")]
    assert outcomes[0].incomplete is False
    assert field_of(outcomes[0], "run_files") is None
    assert reconciliation.bun.steps("build") == []
    assert reconciliation.bun.copied_runs == {}
    assert not any(
        path.startswith("runs/")
        for path in reconciliation.hugging_face.downloaded_paths()
    )
    summary = reconciliation_attribute("summarize")(
        outcomes, country="us", kinds=["staging"], request_id=None, dry_run=False
    )
    assert summary["incomplete"] is False


@pytest.mark.parametrize("date", [JOB_START_DATE, RECENT_COMMIT_DATE])
def test_the_job_covers_a_run_changed_from_its_start_on(date: str) -> None:
    reconciliation = run_changed_at(date)

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"
    assert field_of(outcome, "run_files") == "copied"


def test_the_backfill_option_covers_an_older_run() -> None:
    reconciliation = run_changed_at(BEFORE_JOB_START_DATE)

    [outcome] = run_including_older_runs(reconciliation)

    assert outcome.outcome == "built"
    assert field_of(outcome, "run_files") == "copied"
    assert RUN_ID in reconciliation.bun.copied_runs
    assert not [
        request
        for request in reconciliation.hugging_face.requests
        if request.url.params.get("expand") == "true"
    ]


def test_a_copied_older_run_stays_covered_by_the_job() -> None:
    reconciliation = run_changed_at(BEFORE_JOB_START_DATE)
    run_including_older_runs(reconciliation)
    remember_built_trees(reconciliation)
    reconciliation.hugging_face.requests.clear()

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "already_stored"
    assert field_of(outcome, "run_files") == "unchanged"
    assert not [
        request
        for request in reconciliation.hugging_face.requests
        if request.url.params.get("expand") == "true"
    ]


def test_a_run_folder_without_a_last_commit_is_covered() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.hugging_face.datasets[US_STAGING].last_commits[f"runs/{RUN_ID}"] = (
        None
    )

    [outcome] = reconciliation.run(kinds=["staging"])

    assert outcome.outcome == "built"


def test_last_commits_that_can_t_be_read_are_an_error_for_the_kind() -> None:
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    answer = reconciliation.hugging_face.handle

    def failing_expanded_listings(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("expand") == "true":
            return httpx.Response(500, json={"error": "unavailable"})
        return answer(request)

    reconciliation.hugging_face.handle = failing_expanded_listings  # type: ignore[method-assign]

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (None, "error")
    assert outcome.incomplete is True
    assert reconciliation.bun.copied_runs == {}
    assert reconciliation.bun.steps("build") == []


def test_new_zealand_has_no_staging_repo_to_reconcile() -> None:
    with pytest.raises(ValueError):
        Reconciliation().run(country="nz", kinds=["staging"])


# A staging repo whose index the store does not hold yet -----------------------------


def be_staging_reconciliation(files: Mapping[str, bytes]) -> Reconciliation:
    """BE's staging repo with ``files``, and a store without its staging index."""

    if "be" not in reconciliation_module().STAGING_REPOS:
        pytest.fail("The collector has no BE staging repo yet.")
    reconciliation = Reconciliation()
    reconciliation.hugging_face.add_dataset(
        BE_STAGING, dict(files)
    ).default_commit_date = RECENT_COMMIT_DATE
    reconciliation.bun.store = store_manifest("be")
    return reconciliation


def published_requests(reconciliation: Reconciliation) -> list[dict[str, Any]]:
    """The request of each publication of run files, in order."""

    return [call["request"] for call in reconciliation.bun.steps("run files publish")]


def empty_index_request(reconciliation: Reconciliation) -> dict[str, Any]:
    """The request that stores an index with no records for BE's staging repo."""

    return {
        "country": "be",
        "hfRepo": BE_STAGING,
        "hfCommitSha": head_commit(reconciliation.hugging_face, BE_STAGING),
        "runs": [],
        "treeChecks": [],
        "removedRunIds": [],
        "stagedBundles": [],
        "stagedBundleTreeChecks": [],
        "removedStagedBundleIds": [],
    }


def test_a_staging_repo_with_nothing_to_copy_gets_an_empty_index() -> None:
    # None of these files is in a folder under runs/ or staged/.
    reconciliation = be_staging_reconciliation(
        {
            ".gitattributes": b"*.h5 lfs",
            "runs/.gitkeep": b"",
            "staged/.gitkeep": b"",
            "verification/_check/read.txt": b"read",
        }
    )

    outcomes = reconciliation.run(country="be", kinds=["staging"])

    assert outcomes == []
    assert published_requests(reconciliation) == [empty_index_request(reconciliation)]


def test_a_staging_repo_with_only_other_folders_gets_an_empty_index() -> None:
    # The folder under runs/ holds no run documents, so there is no run to copy.
    reconciliation = be_staging_reconciliation({"runs/notes/readme.txt": b"notes"})

    [outcome] = reconciliation.run(country="be", kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == ("notes", "not_a_run")
    assert published_requests(reconciliation) == [empty_index_request(reconciliation)]


def test_an_unread_run_list_leaves_the_empty_index_unstored() -> None:
    # While runs.json can't be read, a folder without a run manifest may be a run.
    reconciliation = be_staging_reconciliation(
        {"runs/notes/readme.txt": b"notes", **schema_1_index({"notes": "passed"})}
    )
    dataset = reconciliation.hugging_face.datasets[BE_STAGING]
    dataset.file_answers["runs.json"] = (503, None)

    [outcome] = reconciliation.run(country="be", kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == ("notes", "error")
    assert outcome.incomplete is True
    assert published_requests(reconciliation) == []


@pytest.mark.parametrize(
    ("folder", "results"),
    [
        ("runs/latest", ["unbuildable"]),
        ("staged/latest", ["unbuildable"]),
        ("runs/be test", []),
        ("staged/_be-test", []),
    ],
)
def test_a_folder_with_an_unusable_name_leaves_the_empty_index_unstored(
    folder: str, results: list[str]
) -> None:
    # It may hold a run or a bundle, so the staging repo is not known to be empty.
    reconciliation = be_staging_reconciliation({f"{folder}/run_manifest.json": b"{}"})

    outcomes = reconciliation.run(country="be", kinds=["staging"])

    assert [outcome.outcome for outcome in outcomes] == results
    assert published_requests(reconciliation) == []


def test_a_stored_index_is_not_written_again_when_nothing_changed() -> None:
    reconciliation = be_staging_reconciliation({})
    reconciliation.run(country="be", kinds=["staging"])
    assert reconciliation.bun.index_updated_at is not None

    outcomes = reconciliation.run(country="be", kinds=["staging"])

    assert outcomes == []
    assert len(reconciliation.bun.steps("run files read")) == 2
    assert len(published_requests(reconciliation)) == 1


def test_a_dry_run_stores_no_empty_index() -> None:
    reconciliation = be_staging_reconciliation({})

    outcomes = reconciliation.run(country="be", kinds=["staging"], dry_run=True)

    assert outcomes == []
    assert published_requests(reconciliation) == []


def test_an_empty_index_that_can_t_be_stored_leaves_the_run_incomplete() -> None:
    reconciliation = be_staging_reconciliation({})
    reconciliation.bun.run_file_exits["publish"] = 3

    [outcome] = reconciliation.run(country="be", kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (None, "error")
    assert outcome.hf_repo == BE_STAGING
    assert outcome.incomplete is True
    assert outcome.reason.startswith("An index with no records could not be stored: ")


@pytest.mark.parametrize("folder", ["runs", "staged"])
def test_an_uncopied_run_or_bundle_is_never_hidden_by_an_empty_index(
    folder: str,
) -> None:
    # An index with no records tells the dashboard that the staging repo holds
    # nothing, so none is stored while a run or bundle there has no copy.
    files = (
        structured_staging_run(RUN_ID) if folder == "runs" else staged_bundle(BUNDLE_ID)
    )
    reconciliation = be_staging_reconciliation(files)
    dataset = reconciliation.hugging_face.datasets[BE_STAGING]
    # The bundle has no last commit, and the run is left to the backfill.
    dataset.last_commits[f"staged/{BUNDLE_ID}"] = None
    dataset.last_commits[f"runs/{RUN_ID}"] = (FOLDER_COMMIT, BEFORE_JOB_START_DATE)

    outcomes = reconciliation.run(country="be", kinds=["staging"])

    assert [outcome.outcome for outcome in outcomes] == [
        "older_run" if folder == "runs" else "error"
    ]
    assert published_requests(reconciliation) == []


def test_a_be_staged_bundle_s_report_is_copied_into_be_s_index() -> None:
    reconciliation = be_staging_reconciliation(staged_bundle(BUNDLE_ID))

    [outcome] = reconciliation.run(country="be", kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (BUNDLE_ID, "built")
    assert field_of(outcome, "staged_bundle_files") == "copied"
    [copied] = copied_staged_bundles(reconciliation)
    assert copied[BUNDLE_ID]["verification_report.json"] == VERIFICATION_REPORT
    first_request = published_requests(reconciliation)[0]
    assert (first_request["country"], first_request["hfRepo"]) == ("be", BE_STAGING)


# Both kinds, the lock and the store's manifest ------------------------------------


def both_kinds() -> Reconciliation:
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}),
        build_folder(US_RELEASE, CURRENT_BUILD),
    )
    at_head(reconciliation.hugging_face, US_STAGING, structured_staging_run(RUN_ID))
    return reconciliation


def test_each_kind_reads_the_store_s_manifest_once_inside_its_own_lock() -> None:
    reconciliation = both_kinds()

    outcomes = reconciliation.run(kinds=["release", "staging"])

    assert outcomes_by_source(outcomes) == [(CURRENT_ID, "built"), (RUN_ID, "built")]
    assert reconciliation.bun.events == [
        "release lock taken",
        "manifest read",
        f"build {CURRENT_ID}",
        "manifest lock taken",
        f"publication {CURRENT_ID}",
        "manifest lock released",
        # The release run's latest step, inside the release lock.
        "manifest lock taken",
        f"latest {CURRENT_ID}",
        "manifest lock released",
        "release lock released",
        "staging lock taken",
        "manifest read",
        f"build {RUN_ID}",
        "manifest lock taken",
        f"publication {RUN_ID}",
        "manifest lock released",
        "staging lock released",
    ]


def test_a_lock_another_execution_holds_past_the_wait_leaves_the_run_incomplete() -> (
    None
):
    reconciliation = both_kinds()
    reconciliation.held_locks.add(("us", "release"))

    outcomes = reconciliation.run(kinds=["release", "staging"])

    assert [(outcome.kind, outcome.outcome) for outcome in outcomes] == [
        ("release", "lock_wait_expired"),
        ("staging", "built"),
    ]
    assert outcomes[0].incomplete is True


def test_a_dry_run_downloads_no_diagnostics_builds_nothing_and_takes_no_lock() -> None:
    reconciliation = both_kinds()

    outcomes = reconciliation.run(kinds=["release", "staging"], dry_run=True)

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "would_build"),
        (RUN_ID, "would_build"),
    ]
    assert reconciliation.bun.events == ["manifest read", "manifest read"]
    assert not any(
        path.endswith("diagnostics.json")
        for path in reconciliation.hugging_face.downloaded_paths()
    )


@dataclass
class UnreadableStore(StandInBun):
    """The tree package's processes, with a manifest read that fails."""

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if Path(argv[2]).name == "calibration-tree-manifest-read.ts":
            self.events.append("manifest read")
            return subprocess.CompletedProcess(argv, 1, "", "The store is unavailable.")
        return super().__call__(argv, env, timeout)


def test_an_unreadable_store_manifest_is_an_error_for_the_kind() -> None:
    reconciliation = both_kinds()
    reconciliation.bun = UnreadableStore()

    outcomes = reconciliation.run(kinds=["release", "staging"])

    assert [(outcome.kind, outcome.outcome) for outcome in outcomes] == [
        ("release", "error"),
        ("staging", "error"),
    ]
    assert all(outcome.incomplete for outcome in outcomes)
    assert reconciliation.bun.steps("build") == []


def test_no_build_starts_after_the_time_limit() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.bun.clock = reconciliation.clock
    reconciliation.bun.seconds_per_build = 45 * MINUTE

    outcomes = reconciliation.run(time_limit_seconds=40 * MINUTE)

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "deferred"),
    ]
    assert outcome_of(outcomes, OLDER_ID).incomplete is True


def test_a_file_over_the_size_limit_is_too_large_and_never_downloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backfill = importlib.import_module(BACKFILL_MODULE)
    monkeypatch.setattr(backfill, "MAX_SOURCE_FILE_BYTES", len(DIAGNOSTICS) - 1)
    reconciliation = us_release_reconciliation(
        releases_json({CURRENT_BUILD: ("2026-11-01T12:00:00Z", False)}),
        build_folder(US_RELEASE, CURRENT_BUILD),
    )

    [outcome] = reconciliation.run()

    assert outcome.outcome == "too_large"
    assert outcome.incomplete is False
    assert not any(
        path.endswith("diagnostics.json")
        for path in reconciliation.hugging_face.downloaded_paths()
    )


def test_worker_and_publication_refusals_are_final() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.bun.worker_exits[CURRENT_ID] = 2
    reconciliation.bun.publication_exits[OLDER_ID] = 2

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "unbuildable"),
        (OLDER_ID, "refused"),
    ]
    assert not any(outcome.incomplete for outcome in outcomes)


@dataclass
class StoredMeanwhile(StandInBun):
    """The tree package's processes, where another writer stores a build's tree.

    The entry ``stored_meanwhile`` gives for a source joins the store's
    manifest just before that source's publication runs, as a submission's
    tree does when it is published while this run builds the same build.
    """

    stored_meanwhile: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if Path(argv[2]).name == "calibration-tree-publication.ts":
            worker = json.loads(Path(argv[3]).read_text())["worker"]
            source = worker["manifestEntry"]["sourceId"]
            if source in self.stored_meanwhile:
                builds = self.store["countries"][worker["country"]]["builds"]
                builds.append(self.stored_meanwhile[source])
        return super().__call__(argv, env, timeout)


def stored_release(source_id: str, build_artifact_id: str) -> dict[str, Any]:
    """A US release build's entry in the store's manifest, from another writer."""

    return stored_entry("release", source_id, build_artifact_id)


def stored_entry(kind: str, source_id: str, build_artifact_id: str) -> dict[str, Any]:
    """A US build's entry in the store's manifest, from another writer."""

    return {
        "buildArtifactId": build_artifact_id,
        "kind": kind,
        "sourceId": source_id,
        "label": source_id if kind == "release" else US_RELEASE,
        "releaseId": source_id if kind == "release" else None,
        "stagingRunId": source_id if kind == "staging" else None,
        "hfRepo": US_RELEASES if kind == "release" else US_STAGING,
        "hfCommitSha": "f" * 40,
        "treeSchemaVersion": 6,
        "indexSha256": "e" * 64,
        "indexBytes": 1000,
        "createdAt": "2026-10-20T09:00:00Z",
        "updatedAt": "2026-10-20T09:00:00Z",
    }


def test_a_tree_stored_meanwhile_from_the_same_file_is_already_stored() -> None:
    # A submission of the older build publishes its tree from the same files
    # (the same build ID) while this run builds it, so this run's publication
    # is refused with exit 2.
    reconciliation = us_release_reconciliation()
    same_build = build_id("us", "release", OLDER_ID)
    reconciliation.bun = StoredMeanwhile(
        stored_meanwhile={OLDER_ID: stored_release(OLDER_ID, same_build)}
    )
    reconciliation.bun.publication_exits[OLDER_ID] = 2

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "already_stored"),
    ]
    older = outcome_of(outcomes, OLDER_ID)
    assert older.build_artifact_id == same_build
    assert older.incomplete is False


def test_a_built_outcome_says_what_became_of_the_build_s_copies() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.bun.source_file_conflicts[CURRENT_ID] = ["reformValidation"]

    outcomes = reconciliation.run()

    document = outcome_of(outcomes, CURRENT_ID).to_json()
    assert document.get("uploaded_source_files") == 1
    assert document.get("kept_source_files") == 0
    assert document.get("source_file_conflicts") == ["reformValidation"]


def test_a_refused_outcome_names_the_copies_that_differ() -> None:
    reconciliation = us_release_reconciliation()
    reconciliation.bun.publication_exits[OLDER_ID] = 2
    reconciliation.bun.source_file_conflicts[OLDER_ID] = ["reformValidation"]

    outcomes = reconciliation.run()

    older = outcome_of(outcomes, OLDER_ID)
    assert older.outcome == "refused"
    assert older.to_json().get("source_file_conflicts") == ["reformValidation"]


def test_a_tree_stored_meanwhile_still_names_a_copy_that_differs() -> None:
    reconciliation = us_release_reconciliation()
    same_build = build_id("us", "release", OLDER_ID)
    reconciliation.bun = StoredMeanwhile(
        stored_meanwhile={OLDER_ID: stored_release(OLDER_ID, same_build)}
    )
    reconciliation.bun.publication_exits[OLDER_ID] = 2
    reconciliation.bun.source_file_conflicts[OLDER_ID] = ["parentBuildManifest"]

    outcomes = reconciliation.run()

    older = outcome_of(outcomes, OLDER_ID)
    assert older.outcome == "already_stored"
    assert older.to_json().get("source_file_conflicts") == ["parentBuildManifest"]


def test_a_tree_stored_meanwhile_from_another_file_stays_refused() -> None:
    # Guard: refused before and after the change.
    reconciliation = us_release_reconciliation()
    reconciliation.bun = StoredMeanwhile(
        stored_meanwhile={OLDER_ID: stored_release(OLDER_ID, "c" * 64)}
    )
    reconciliation.bun.publication_exits[OLDER_ID] = 2

    outcomes = reconciliation.run()

    assert outcome_of(outcomes, OLDER_ID).outcome == "refused"
    assert outcome_of(outcomes, OLDER_ID).incomplete is False


def test_a_staged_run_stored_meanwhile_from_other_files_is_already_stored() -> None:
    # The run's submission stores its tree, built from other files (another
    # build ID), while this run builds it from the run's folder. The store
    # keeps one tree per staged run.
    reconciliation = us_staging_reconciliation(structured_staging_run(RUN_ID))
    reconciliation.bun = StoredMeanwhile(
        stored_meanwhile={RUN_ID: stored_entry("staging", RUN_ID, "c" * 64)}
    )
    reconciliation.bun.publication_exits[RUN_ID] = 2

    [outcome] = reconciliation.run(kinds=["staging"])

    assert (outcome.source_id, outcome.outcome) == (RUN_ID, "already_stored")
    assert outcome.build_artifact_id == "c" * 64
    assert outcome.incomplete is False


@pytest.mark.parametrize("publication_exit", [1, 3])
def test_a_failed_publication_is_an_incomplete_error(publication_exit: int) -> None:
    # Guard: exit 3 is what the publication answers for a manifest read with a
    # weak ETag (collector#72), as for any store error; running again may
    # succeed, so the execution exits 1 and Cloud Run tries again.
    reconciliation = us_release_reconciliation()
    reconciliation.bun.publication_exits[OLDER_ID] = publication_exit

    outcomes = reconciliation.run()

    assert outcomes_by_source(outcomes) == [
        (CURRENT_ID, "built"),
        (OLDER_ID, "error"),
    ]
    assert outcome_of(outcomes, OLDER_ID).incomplete is True


def test_each_outcome_is_one_json_document() -> None:
    reconciliation = us_release_reconciliation()

    outcomes = reconciliation.run()

    document = json.loads(json.dumps(outcomes[0].to_json()))
    assert document["country"] == "us"
    assert document["kind"] == "release"
    assert document["source_id"] == CURRENT_ID
    assert document["outcome"] == "built"
    assert document["build_artifact_id"]
    assert document["incomplete"] is False


def test_the_last_commit_date_the_fake_lists_is_parsed() -> None:
    # Hugging Face writes its last commit dates with milliseconds and Z.
    assert reconciliation_attribute("publication_time")(DEFAULT_COMMIT_DATE) == (
        DEFAULT_COMMIT_DATE
    )


# Postgres: the lock and the submissions in progress ------------------------------


def test_each_country_and_kind_has_its_own_lock_key() -> None:
    lock_key = reconciliation_attribute("reconciliation_lock_key")

    keys = {
        (country, kind): lock_key(country, kind)
        for country in ("us", "uk", "be")
        for kind in ("release", "staging")
    }

    assert len(set(keys.values())) == len(keys)
    assert MANIFEST_LOCK_KEY not in keys.values()
    assert all(-(2**63) <= key < 2**63 for key in keys.values())
    assert reconciliation_attribute("LOCK_WAIT_SECONDS") == 15 * MINUTE


class SteppedTime:
    """A clock that moves only when the lock sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_a_second_execution_waits_for_the_lock_and_gives_up_after_the_wait(
    postgres_url: str,
) -> None:
    postgres_lock = reconciliation_attribute("postgres_reconciliation_lock")
    timeout_error = reconciliation_attribute("ReconciliationLockTimeoutError")
    engine = create_database_engine(postgres_url)
    time = SteppedTime()
    try:
        first = postgres_lock(engine)
        second = postgres_lock(
            engine, wait_seconds=30, poll_seconds=5, clock=time, sleep=time.sleep
        )
        with first("uk", "staging"):
            with pytest.raises(timeout_error), second("uk", "staging"):
                pass
            # Another country or kind is not held.
            with second("uk", "release"), second("us", "staging"):
                pass
        assert time.sleeps == [5, 5, 5, 5, 5, 5]
        # Released when the first execution's run ends.
        with second("uk", "staging"):
            pass
    finally:
        engine.dispose()


def submission_in_folder(
    store: PostgresSubmissionStore, folder: str, repo: str = UK_STAGING
) -> str:
    submission = calibration_submission()
    submission["provenance"]["huggingface"] = {
        "repo": repo,
        "commit": "0123456789abcdef0123456789abcdef01234567",
        "folder": folder,
    }
    record, _ = store.create_submission(
        SubmissionRequest.model_validate(submission),
        HuggingFacePrincipal("hf-user-1", "builder", ("policyengine",)),
    )
    return record.submission_id


def test_only_queued_or_processing_submissions_of_the_folder_count(
    postgres_url: str,
) -> None:
    in_progress_class = reconciliation_attribute("PostgresSubmissionsInProgress")
    upgrade_database(postgres_url)
    engine = create_database_engine(postgres_url)
    try:
        store = PostgresSubmissionStore(engine)
        in_progress: Callable[[str, str], bool] = in_progress_class(engine).in_progress
        run_folder = "staged/uk-frs-calibration-attempt-20261019T083323Z-6cba5d71"
        submission_id = submission_in_folder(store, run_folder)

        awaiting_upload = in_progress("uk", run_folder)
        accepted = store.accept_submission(
            submission_id,
            {
                "calibration_diagnostics.json": "1001",
                "build_manifest.json": "1002",
            },
        )
        queued = in_progress("uk", run_folder)
        assert accepted.job_id is not None
        store.claim_job(accepted.job_id, holder="execution-1", lease_seconds=60)
        processing = in_progress("uk", run_folder)
        other_folder = in_progress("uk", "staged/another-run")
        other_country = in_progress("us", run_folder)
        store.finish_job(
            accepted.job_id,
            holder="execution-1",
            status="succeeded",
            result={"processed_by": "calibration-tree"},
            rejection=None,
        )
        finished = in_progress("uk", run_folder)

        assert (awaiting_upload, queued, processing, finished) == (
            False,
            True,
            True,
            False,
        )
        assert other_folder is False
        assert other_country is False
    finally:
        engine.dispose()
