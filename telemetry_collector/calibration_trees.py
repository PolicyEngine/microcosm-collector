"""Build calibration trees from ``calibration-diagnostics`` submissions, and
move a country's latest tree when ``releases-record`` submissions say its
``releases.json`` changed.

The handler plans a tree from the submission's provenance: a build folder
``releases/<release>/<build>`` gives a release tree whose release ID is
``<release>/<build>``, and a staged bundle ``staged/<run_id>`` gives a staging
tree of that run. It downloads the files into a new directory for each
attempt and runs the tree package's Bun worker on them with the Blob token
left out of its environment, so the token never reaches the builder's
arguments, environment or output. (This is not isolation: the builder runs as
the same user as the worker, which holds the token in its own environment.)
It then runs the package's publication command, which holds the token, inside
one Postgres transaction lock, so collector writers add to the manifest one
at a time. ``build_and_publish`` is that build and publication, shared with
the backfill (``telemetry_collector.calibration_tree_backfill``), which asks
for the latest from production's manifest rather than from ``releases.json``.
The worker also writes a gzip copy of each of the build's original files, the
three the tree is not built from (``parent_build_manifest``,
``reform_validation`` and ``verification_report``) included, and the
publication uploads the copies before the tree's parts and manifest entry. A
verification report is copied only for a release build it names
(``verification_report_left_out``); otherwise the tree is built without it,
and the result says why.

The tree's files and provenance come from the submission. The publication
time recorded in the tree is the submission's ``accepted_at``, so
reprocessing a submission builds the same tree. Only the latest build is
decided from Hugging Face: a release build becomes its country's latest when
the release repo's ``releases.json``, read at the repo's head commit under the
manifest lock just before the publication, names it as its default release's
current build, as the GitHub Actions publisher decides. A repo without
``releases.json`` keeps the rule of ``DEFAULT_RELEASES``: a build of the
country's default release there becomes its latest. A failed read of
``releases.json`` fails the attempt before anything is published, so it runs
again; a ``releases.json`` that breaks the record's rules publishes the tree
without moving the latest, and the result says why (``latest_skipped``).
Staging trees never become the latest. The publication command still moves
the latest only to a build at least as new as the current latest.

A submission whose tree another writer stored first (the reconcile command,
the backfill or another submission) succeeds without a tree of its own
(``TreeAlreadyStoredError``). The publication refuses it, and the store's
manifest then shows a tree for the same build: for a release build, one with
the same build ID, a hash of the schema version, country, kind, source ID and
each source file's SHA-256, whose index records another time or label; for a
staged run, one with any build ID, since the manifest keeps one tree per staged
run and the reconcile command may have built it from other files: a staged
bundle from its diagnostics alone, and any other run from its ``runs/<id>/``
folder. The stored tree is then kept, and the submission's own tree is not
stored. Its result says ``already_stored`` and names both build IDs, and it
moves no latest: the reconcile command ends each release run, after its
builds, by making the latest follow ``releases.json``. Any other refused tree
still rejects the submission.

When a published build is made current later, with
``microcosm-publish-release-build --promote``, no tree is built. Microcosm
then submits the repo's new ``releases.json`` as a ``releases-record``
submission naming the build made current. Its handler checks that the
submitted record makes that build its release's current build, then, under
the same lock, reads ``releases.json`` at the repo's head and runs the
package's latest command, which points the country's latest at the tree
recorded for the default release's current build there, whether that build
is newer or older than the current latest.
Because both handlers read ``releases.json`` and write the manifest under one
lock, a build made current while its tree is being built becomes the latest
either way: its tree's publication reads the change, or the change's
handler finds its tree.

``copy_releases_record`` keeps the country's ``releases.json`` at the release
repo's head in the tree store, as one private object per country, through the
package's copy command. The reconcile command's release run does it first, and
the ``releases-record`` handler after it has tried to move the latest. It takes no
lock: it reads the stored object's ETag, then the head, and the write succeeds
only while the ETag is unchanged, so an older execution cannot replace a newer
copy. A repo without ``releases.json`` gets a copy that says so, and a record
the rules refuse leaves the last accepted copy in place.

The worker registers both handlers only where
``COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN`` is set (``registered_handlers``,
which ``telemetry_collector.handlers`` reads), and they then need
``COLLECTOR_HF_READ_TOKEN`` too; elsewhere submissions stay in intake storage
and can be reprocessed once it is.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import Any, Literal

import sqlalchemy as sa

from telemetry_collector.huggingface_read import (
    HuggingFaceReader,
    HuggingFaceReadError,
    HuggingFaceReadSettings,
    is_missing_path,
)
from telemetry_collector.releases_record import (
    RELEASES_RECORD_PATH,
    SAFE_IDENTIFIER,
    ReleasesRecordRefusedError,
    parse_releases_record,
)
from telemetry_collector.submission_store import SubmissionRecord
from telemetry_collector.submissions import INTAKE_ONLY_HANDLER
from telemetry_collector.worker import (
    WORKER_TASK_TIMEOUT_SECONDS,
    JobContext,
    JobHandler,
    SubmissionRejectedError,
)

PACKAGE_DIRECTORY = (
    Path(__file__).resolve().parents[1] / "packages" / "calibration-tree"
)
WORKER_SCRIPT = PACKAGE_DIRECTORY / "src" / "calibration-tree-worker.ts"
PUBLICATION_SCRIPT = PACKAGE_DIRECTORY / "src" / "calibration-tree-publication.ts"
#: Points a country's latest at a recorded release build; writes only the manifest.
LATEST_SCRIPT = PACKAGE_DIRECTORY / "src" / "calibration-tree-latest.ts"
#: Prints the store's manifest; it only reads, with the publication's token.
MANIFEST_READ_SCRIPT = PACKAGE_DIRECTORY / "src" / "calibration-tree-manifest-read.ts"
#: Reads and replaces the stored copy of a country's releases.json.
RELEASES_RECORD_COPY_SCRIPT = (
    PACKAGE_DIRECTORY / "src" / "calibration-tree-releases-record-copy.ts"
)
#: Writes a release build's promotion record beside the stored releases.json copy.
PROMOTION_RECORD_SCRIPT = (
    PACKAGE_DIRECTORY / "src" / "calibration-tree-promotion-records.ts"
)

#: The worker job's setting: the read-write token of this environment's
#: calibration tree Blob store, a Secret Manager secret.
BLOB_TOKEN_SETTING = "COLLECTOR_CALIBRATION_TREE_BLOB_TOKEN"
#: The name the publication command reads the token from.
PUBLICATION_TOKEN_VARIABLE = "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN"
#: The tree package's part size limits, passed on to its worker when set.
SIZE_LIMIT_SETTINGS = (
    "CALIBRATION_TREE_MAX_RAW_BYTES",
    "CALIBRATION_TREE_MAX_GZIP_BYTES",
)

#: Each country's release repo, and the repos its staged bundles may come from.
RELEASE_REPOS: Mapping[str, str] = {
    "us": "policyengine/populace-us",
    "uk": "policyengine/populace-uk-private",
    "be": "policyengine/populace-be-private",
    "nz": "policyengine/microcosm-nz",
}
STAGING_REPOS: Mapping[str, str] = {
    "us": "policyengine/populace-us-staging",
    "uk": "policyengine/populace-uk-staging",
    "be": "policyengine/populace-be-staging",
}
#: Each country's default (national) release, for a release repo without
#: ``releases.json``: there, a build of it becomes the country's latest. The
#: US's is added once its stable releases are agreed.
DEFAULT_RELEASES: Mapping[str, str] = {"uk": "microcosm-uk-2024-25-national"}

#: The key of the transaction lock every manifest writer takes.
MANIFEST_LOCK_KEY = 4_771_046_117_206_302_722
# Most of the task's hour goes to building; the rest to publishing.
BUILD_TIMEOUT_SECONDS = WORKER_TASK_TIMEOUT_SECONDS * 3 // 4
PUBLICATION_TIMEOUT_SECONDS = WORKER_TASK_TIMEOUT_SECONDS // 6
# The latest command reads and writes only the manifest.
LATEST_TIMEOUT_SECONDS = 5 * 60
MANIFEST_READ_TIMEOUT_SECONDS = 5 * 60
# Each step of the copy command reads or writes one small object.
RELEASES_RECORD_COPY_TIMEOUT_SECONDS = 2 * 60
#: How many attempts a copy makes while other writers keep changing the object.
RELEASES_RECORD_COPY_ATTEMPTS = 3
MAX_MESSAGE_CHARACTERS = 500

EXIT_UNBUILDABLE_INPUT = 2
EXIT_ENTRY_REFUSED = 2
#: The latest command's exit when the manifest records no tree for the build.
EXIT_NOT_RECORDED = 2
#: The copy command's exit when the package's rules refuse the record.
EXIT_COPY_REFUSED = 2
#: The copy command's exit when another writer changed the object first.
EXIT_COPY_CONFLICT = 4

#: Hugging Face's error code for a file its revision does not hold.
_MISSING_FILE_ERROR_CODE = "EntryNotFound"

#: The ``processed_by`` of the ``releases-record`` handler.
LATEST_HANDLER = "calibration-tree-latest"

# A release, build or run name (releases_record.SAFE_IDENTIFIER): one path
# segment that cannot leave its folder.
_SEGMENT = SAFE_IDENTIFIER.pattern
_RELEASE_FOLDER = re.compile(rf"releases/(?P<release>{_SEGMENT})/(?P<build>{_SEGMENT})")
_STAGED_FOLDER = re.compile(rf"staged/(?P<run>{_SEGMENT})")
# The submission's roles, as the worker's request names them.
_ARTIFACTS = {
    "calibration_diagnostics": "calibrationDiagnostics",
    "build_manifest": "buildManifest",
    "release_manifest": "releaseManifest",
    "demographics": "demographics",
}
# Original files the worker only copies; a request names them when present.
_COPIED_ARTIFACTS = {
    "parent_build_manifest": "parentBuildManifest",
    "reform_validation": "reformValidation",
    "verification_report": "verificationReport",
}
#: The ``kind`` and ``schema_version`` of the verification report the
#: collector copies: Microcosm's ``VerificationReportV1``.
VERIFICATION_REPORT_KIND = "microcosm_verification_report"
VERIFICATION_REPORT_SCHEMA_VERSION = 1
#: Why a staged build's report is never copied beside its tree.
STAGED_REPORT_LEFT_OUT = (
    "a staged build's report is kept in the staging index, beside its staged manifest"
)
#: Why the report of a build stored under a release tag alone is not copied.
NO_RELEASE_FOLDER = "the build has no release folder"


@dataclass(frozen=True)
class TreeBuildPlan:
    """The tree a submission, or a backfilled build, builds."""

    kind: Literal["release", "staging"]
    country: str
    folder: str
    hf_repo: str
    hf_commit: str
    #: The publication time the tree records, or ``None`` for an undated build.
    created_at: str | None
    #: The staged run; for a release, the submission's run, if any.
    run_id: str | None
    release_id: str | None
    label: str | None
    make_latest: bool
    #: Each role's file, by its full path in the Hugging Face dataset.
    paths: Mapping[str, str] = field(default_factory=dict)
    #: The ``releases/`` folder a release's files are in; ``release_id`` when
    #: ``None``.
    release_directory: str | None = None


@dataclass(frozen=True)
class KeptInIntakeStorage:
    """A submission no tree is built from yet; reprocessing can build it later."""

    reason: Literal["folder_not_recognised", "country_not_registered"]


def _accepted_at(submission: SubmissionRecord) -> str:
    if submission.accepted_at is None:
        raise RuntimeError("A submission being processed has no accepted_at.")
    return (
        submission.accepted_at.astimezone(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def plan_tree_build(
    submission: SubmissionRecord,
) -> TreeBuildPlan | KeptInIntakeStorage:
    """Plan the tree ``submission`` builds, or say why it builds none yet.

    Raises ``SubmissionRejectedError`` when the provenance contradicts its own
    folder or names a repo the country does not publish from.
    """

    provenance = submission.provenance
    huggingface = provenance["huggingface"]
    folder = huggingface["folder"]
    country = provenance["country_code"].lower()
    release_folder = _RELEASE_FOLDER.fullmatch(folder)
    staged_folder = _STAGED_FOLDER.fullmatch(folder)
    # The tree worker never takes "latest" as a run ID.
    if staged_folder is not None and staged_folder["run"] == "latest":
        staged_folder = None
    if release_folder is None and staged_folder is None:
        return KeptInIntakeStorage("folder_not_recognised")
    if country not in RELEASE_REPOS:
        return KeptInIntakeStorage("country_not_registered")
    allowed_repos = {RELEASE_REPOS[country]}
    if staged_folder is not None and country in STAGING_REPOS:
        allowed_repos.add(STAGING_REPOS[country])
    if huggingface["repo"] not in allowed_repos:
        raise SubmissionRejectedError(
            "repo_not_registered",
            f"{huggingface['repo']} is not a repo {country.upper()} builds are published from.",
        )
    shared = {
        "country": country,
        "folder": folder,
        "hf_repo": huggingface["repo"],
        "hf_commit": huggingface["commit"],
        "created_at": _accepted_at(submission),
        "run_id": provenance["run_id"],
        "paths": {
            file["role"]: f"{folder}/{file['name']}" for file in submission.files
        },
    }
    if release_folder is not None:
        release, build = release_folder["release"], release_folder["build"]
        if provenance["release"] != release or provenance["build_id"] != build:
            raise SubmissionRejectedError(
                "provenance_mismatch",
                f"{folder} is not the folder of release {provenance['release']} "
                f"build {provenance['build_id']}.",
            )
        # DEFAULT_RELEASES's rule; the handler replaces it with releases.json's
        # where the repo has one (release_latest).
        return TreeBuildPlan(
            kind="release",
            release_id=f"{release}/{build}",
            label=None,
            make_latest=DEFAULT_RELEASES.get(country) == release,
            **shared,
        )
    if staged_folder["run"] != provenance["run_id"]:
        raise SubmissionRejectedError(
            "provenance_mismatch",
            f"{folder} is not the staged bundle of run {provenance['run_id']}.",
        )
    return TreeBuildPlan(
        kind="staging",
        release_id=None,
        # The candidate release the run was staged for; the publisher also
        # labels a run that names none with its run ID.
        label=provenance["release"] or provenance["run_id"],
        make_latest=False,
        **shared,
    )


def worker_request(plan: TreeBuildPlan, files: Mapping[str, Path]) -> dict[str, Any]:
    """The Bun worker's request: ``files`` maps each role to its local copy.

    Each file is named by its path in the dataset, from ``plan.paths``. The
    four files a tree is built from are always named, as null when absent; the
    files the worker only copies are named when present.
    """

    artifact_names = {**_ARTIFACTS, **_COPIED_ARTIFACTS}
    artifacts: dict[str, Any] = dict.fromkeys(_ARTIFACTS.values())
    for role, local_path in files.items():
        artifacts[artifact_names[role]] = {
            "path": plan.paths[role],
            "file": str(local_path),
        }
    shared = {
        "country": plan.country,
        "hfRepo": plan.hf_repo,
        "hfCommitSha": plan.hf_commit,
        "createdAt": plan.created_at,
        "artifacts": artifacts,
    }
    if plan.kind == "staging":
        return {"kind": "staging", "runId": plan.run_id, "label": plan.label, **shared}
    return {
        "kind": "release",
        "releaseId": plan.release_id,
        "releaseDirectory": plan.release_directory or plan.release_id,
        **shared,
    }


def verification_report_left_out_by_plan(plan: TreeBuildPlan) -> str | None:
    """Why no verification report of ``plan``'s build is copied, whatever the
    report says: a staged build's is kept in the staging index, and a build
    stored under a release tag alone has no release folder to name."""

    if plan.kind == "staging":
        return STAGED_REPORT_LEFT_OUT
    if "/" not in (plan.release_id or ""):
        return NO_RELEASE_FOLDER
    return None


def verification_report_left_out(plan: TreeBuildPlan, content: bytes) -> str | None:
    """Why ``content``, a build's verification report, is not copied beside
    ``plan``'s tree, or ``None`` when it may be.

    A staged build's report never is: the staging index keeps it, beside its
    staged manifest. A release build's report is copied only when it is a JSON
    object whose ``kind`` and ``schema_version`` are the report's, whose
    ``country`` is the plan's (in either case), and whose ``release`` and
    ``build`` are the two parts of the plan's ``<release>/<build>``. A reason
    names only the build's own values, never text from the report.
    """

    by_plan = verification_report_left_out_by_plan(plan)
    if by_plan is not None:
        return by_plan
    release, _, build = (plan.release_id or "").partition("/")
    try:
        report = json.loads(content)
    except (ValueError, RecursionError):
        return "the report is not a JSON document"
    if not isinstance(report, dict):
        return "the report is not a JSON object"
    if report.get("kind") != VERIFICATION_REPORT_KIND:
        return f"the report's kind is not {VERIFICATION_REPORT_KIND}"
    schema_version = report.get("schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version != VERIFICATION_REPORT_SCHEMA_VERSION
    ):
        return (
            f"the report's schema_version is not {VERIFICATION_REPORT_SCHEMA_VERSION}"
        )
    country = report.get("country")
    if not isinstance(country, str) or country.lower() != plan.country.lower():
        return f"the report does not name country {plan.country.upper()}"
    if report.get("release") != release:
        return f"the report does not name release {release}"
    if report.get("build") != build:
        return f"the report does not name build {build}"
    return None


# releases.json ----------------------------------------------------------------
# The record's one parser is telemetry_collector.releases_record, which the
# reconcile command's release listing uses too.


@dataclass(frozen=True)
class ReleasesRecordCurrents:
    """The current builds a releases.json names."""

    #: The default release's current build, as ``<release>/<build>``, or
    #: ``None`` while there is no default release or it has no current build.
    default_build: str | None
    #: Each listed release's current build name, or ``None``.
    current_builds: Mapping[str, str | None]


def current_default_build(content: bytes) -> str | None:
    """The current build of the record's default release, as ``<release>/<build>``.

    ``None`` while the record names no default release or that release has no
    current build. A record the rules refuse raises
    ``ReleasesRecordRefusedError`` (``releases_record_currents``).
    """

    return releases_record_currents(content).default_build


def releases_record_currents(content: bytes) -> ReleasesRecordCurrents:
    """Each release's current build, and the default release's, in the record.

    A record the tree package's ``parseReleasesRecordBytes`` would refuse
    raises ``ReleasesRecordRefusedError``: one larger than 4 MiB, not a JSON
    document, without exactly its keys or ``schema_version`` 1, with a release
    or build name that is not a safe identifier, a role that is not one, a
    malformed build, a ``current`` that is not a listed build or is withdrawn,
    or a ``default`` that is not a listed release
    (``releases_record.parse_releases_record``).
    """

    record = parse_releases_record(content)
    current = record.current_default_build
    return ReleasesRecordCurrents(
        default_build=None if current is None else current.build_id,
        current_builds=dict(record.current_builds),
    )


@dataclass(frozen=True)
class LatestDecision:
    """Whether a release build's tree becomes its country's latest, and why not."""

    make_latest: bool
    #: Set when releases.json could not decide: ``releases_record_refused``.
    skipped: Literal["releases_record_refused"] | None = None
    skipped_reason: str | None = None


def read_head_releases_record(reader: HuggingFaceReader, repo: str) -> bytes | None:
    """The repo's releases.json at its head commit, or ``None`` without one.

    A 404 without ``RepoNotFound`` or ``RevisionNotFound`` means the repo has
    no record. Any other failed read raises ``HuggingFaceReadError``.
    """

    head_commit = reader.head_commit(repo)
    try:
        return reader.read_file(repo, RELEASES_RECORD_PATH, head_commit)
    except HuggingFaceReadError as error:
        if is_missing_path(error):
            return None
        raise


def release_latest(plan: TreeBuildPlan, reader: HuggingFaceReader) -> LatestDecision:
    """Decide a release build's latest from its repo's releases.json at the head.

    The build becomes the latest when the record names it as its default
    release's current build; names are compared, as the GitHub Actions
    publisher compares them first. A 404 without ``RepoNotFound`` or
    ``RevisionNotFound`` means the repo has no record, and ``plan.make_latest``
    (``DEFAULT_RELEASES``'s rule) stands. Any other failed read raises
    ``HuggingFaceReadError``, so the attempt runs again.
    """

    content = read_head_releases_record(reader, plan.hf_repo)
    if content is None:
        return LatestDecision(make_latest=plan.make_latest)
    try:
        current = current_default_build(content)
    except ReleasesRecordRefusedError as error:
        return LatestDecision(
            make_latest=False,
            skipped="releases_record_refused",
            skipped_reason=shortened_message(str(error)),
        )
    return LatestDecision(make_latest=current == plan.release_id)


# Building and publishing --------------------------------------------------------

CommandRunner = Callable[
    [Sequence[str], Mapping[str, str], float], subprocess.CompletedProcess[str]
]
ManifestLock = Callable[[], AbstractContextManager[None]]


def run_bun(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run one Bun process with exactly ``env``; a timeout fails the attempt."""

    return subprocess.run(
        list(argv),
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        env=dict(env),
        timeout=timeout,
    )


def postgres_manifest_lock(engine: sa.Engine) -> ManifestLock:
    """A lock held by one transaction at a time across every collector writer."""

    @contextmanager
    def lock() -> Iterator[None]:
        with engine.begin() as connection:
            connection.execute(
                sa.text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": MANIFEST_LOCK_KEY},
            )
            yield

    return lock


def shortened_message(text: str) -> str:
    """``text`` stripped and shortened to ``MAX_MESSAGE_CHARACTERS``.

    An empty message becomes "(no message)". Used for the messages a job's
    result and a backfill outcome record.
    """

    text = text.strip() or "(no message)"
    return (
        text
        if len(text) <= MAX_MESSAGE_CHARACTERS
        else text[: MAX_MESSAGE_CHARACTERS - 1] + "…"
    )


class CalibrationTreeCommandError(RuntimeError):
    """A Bun process failed in a way another attempt may get past."""


class TreeUnbuildableError(Exception):
    """The tree worker refused the files (exit 2); another run cannot help."""


class TreeRefusedError(Exception):
    """The publication command refused the build (exit 2) for these files.

    ``source_file_conflicts`` names the copies of original files it found
    stored with other bytes before the refusal.
    """

    def __init__(self, message: str, *, source_file_conflicts: Sequence[str] = ()):
        super().__init__(message)
        self.source_file_conflicts = tuple(source_file_conflicts)


class TreeAlreadyStoredError(TreeRefusedError):
    """The publication refused a build whose tree the store already holds.

    Another writer (the reconcile command, the backfill or another submission)
    published a tree for the same build first, and the publication refused
    this one: its index records another time or label, or, for a staged run,
    the other tree was built from other files. A tree's build ID is a hash of
    the tree schema version, country, kind, source ID and each source file's
    SHA-256. ``build_artifact_id`` is the stored tree's, and
    ``submitted_build_artifact_id`` the one this build's files give.
    """

    def __init__(
        self,
        message: str,
        *,
        build_artifact_id: str,
        submitted_build_artifact_id: str,
        source_file_conflicts: Sequence[str] = (),
        verification_report_left_out: str | None = None,
    ) -> None:
        super().__init__(message, source_file_conflicts=source_file_conflicts)
        self.build_artifact_id = build_artifact_id
        self.submitted_build_artifact_id = submitted_build_artifact_id
        #: Why this build's verification report was left out, if it was.
        self.verification_report_left_out = verification_report_left_out


def stored_tree_of(
    manifest: Mapping[str, Any], plan: TreeBuildPlan, build_artifact_id: str
) -> str | None:
    """The build ID of the tree ``manifest`` holds for ``plan``'s build, if any.

    A release build counts as stored only with ``build_artifact_id``, the
    build ID its files give: an entry of ``plan``'s country, of kind
    ``release``, for its release build (``releaseId``), with that build ID.
    A staged run counts as stored with any build ID: an entry of kind
    ``staging`` for its run (``stagingRunId``). The manifest keeps one tree per
    staged run, so a second could never be stored, and the reconcile command
    may have built the run from other files than its submission's: a staged
    bundle from its diagnostics alone, and any other run from its
    ``runs/<id>/`` folder.
    """

    countries = manifest.get("countries")
    country = countries.get(plan.country) if isinstance(countries, Mapping) else None
    builds = country.get("builds") if isinstance(country, Mapping) else None
    if not isinstance(builds, list):
        return None
    source_field, source_id = (
        ("releaseId", plan.release_id)
        if plan.kind == "release"
        else ("stagingRunId", plan.run_id)
    )
    if source_id is None:
        return None
    for entry in builds:
        if (
            not isinstance(entry, Mapping)
            or entry.get("kind") != plan.kind
            or entry.get(source_field) != source_id
        ):
            continue
        stored_id = entry.get("buildArtifactId")
        if not isinstance(stored_id, str):
            continue
        if plan.kind == "staging" or stored_id == build_artifact_id:
            return stored_id
    return None


def _refusal_source_file_conflicts(
    completed: subprocess.CompletedProcess[str],
) -> tuple[str, ...]:
    """The copies a refused publication found stored with other bytes.

    A refusal prints an answer only when there are some, so anything else
    names none.
    """

    lines = completed.stdout.strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        return ()
    conflicts = answer.get("sourceFileConflicts") if isinstance(answer, dict) else None
    if not isinstance(conflicts, list):
        return ()
    return tuple(file for file in conflicts if isinstance(file, str))


def _answer(completed: subprocess.CompletedProcess[str], step: str) -> dict[str, Any]:
    lines = completed.stdout.strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError as error:
        raise CalibrationTreeCommandError(
            f"The tree {step} printed no JSON answer."
        ) from error
    if not isinstance(answer, dict):
        raise CalibrationTreeCommandError(f"The tree {step} printed no JSON answer.")
    return answer


@dataclass(frozen=True)
class TreeCommands:
    """How the tree package's Bun processes run, and the lock around publication.

    The worker runs with ``build_environment``, which never holds the Blob
    token; the publication command and the manifest read run with
    ``publication_environment``, which does.
    """

    bun: str
    run_command: CommandRunner
    manifest_lock: ManifestLock
    build_environment: Mapping[str, str]
    publication_environment: Mapping[str, str] = field(repr=False)


def tree_commands(
    *,
    blob_token: str,
    manifest_lock: ManifestLock,
    bun: str = "bun",
    size_limits: Mapping[str, str] | None = None,
    run_command: CommandRunner = run_bun,
) -> TreeCommands:
    """The Bun processes' settings: only ``PATH``, ``LANG`` and the size limits."""

    return TreeCommands(
        bun=bun,
        run_command=run_command,
        manifest_lock=manifest_lock,
        build_environment={**_base_environment(), **(size_limits or {})},
        publication_environment=_publication_environment(blob_token),
    )


def size_limits_from(environ: Mapping[str, str]) -> dict[str, str]:
    """The tree package's part size limits that ``environ`` sets."""

    return {
        name: environ[name].strip()
        for name in SIZE_LIMIT_SETTINGS
        if environ.get(name, "").strip()
    }


@dataclass(frozen=True)
class PublishedTree:
    """What the publication command reports for a published tree.

    ``latest_decision`` is what it was asked: whether to make the tree its
    country's latest, and why releases.json could not decide when it could
    not.
    """

    build_artifact_id: str
    kind: str
    uploaded_parts: int
    kept_parts: int
    uploaded_source_files: int
    kept_source_files: int
    #: The copies left as stored because they hold other bytes.
    source_file_conflicts: tuple[str, ...]
    made_latest: bool
    latest_decision: LatestDecision
    #: What a stored tree used instead of this build's records: its
    #: ``hfCommitSha``, ``createdAt`` and ``label``.
    restored_tree: Mapping[str, Any] | None = None
    #: Why the build's verification report was not copied, if it was left out
    #: (``verification_report_left_out``).
    verification_report_left_out: str | None = None


def build_and_publish(
    plan: TreeBuildPlan,
    files: Mapping[str, Path],
    *,
    directory: Path,
    commands: TreeCommands,
    decide_latest: Callable[[], LatestDecision] | None = None,
    replace_staged_run: bool = False,
    reuse_stored_tree: bool = False,
) -> PublishedTree:
    """Build ``plan``'s tree from ``files`` (role to local copy) and publish it.

    The request, the built parts and the publication request are written
    under ``directory``, which must be new for each attempt. The worker runs
    without the Blob token. The manifest lock is then held around two steps
    only: deciding whether the publication asks to make the tree its
    country's latest, and the publication, which runs with the token. That
    decision is ``plan.make_latest``, or, given ``decide_latest``, what it
    returns: the handler passes ``release_latest``, which reads
    releases.json, and the backfill passes nothing. ``replace_staged_run``
    makes the tree take the place of the staged run's earlier tree in the
    manifest, and ``reuse_stored_tree`` uses a tree already stored under the
    build ID, as an earlier attempt may have left it. Worker exit 2 raises
    ``TreeUnbuildableError`` and publication exit 2 ``TreeRefusedError``;
    any other failure raises ``CalibrationTreeCommandError``, and a timeout
    ``subprocess.TimeoutExpired``. Whatever ``decide_latest`` raises is
    raised before anything is published.

    After a publication exit 2, the store's manifest is read, outside the
    lock: if it holds a tree for this build (``stored_tree_of``: a release
    build with the worker's build ID, a staged run with any), the refusal is
    ``TreeAlreadyStoredError``, a ``TreeRefusedError``. A manifest read that
    fails raises as it does (``CalibrationTreeCommandError``, or
    ``subprocess.TimeoutExpired`` or ``OSError``), as it can't tell, so an
    attempt is tried again.

    A ``verification_report`` in ``files`` is read first: one
    ``verification_report_left_out`` gives a reason for is left out of the
    worker's request, and so of the copies, and the reason is carried in
    ``PublishedTree`` and ``TreeAlreadyStoredError``.
    """

    report_left_out = None
    report = files.get("verification_report")
    if report is not None:
        report_left_out = verification_report_left_out_by_plan(
            plan
        ) or verification_report_left_out(plan, report.read_bytes())
        if report_left_out is not None:
            files = {
                role: path
                for role, path in files.items()
                if role != "verification_report"
            }
    request_path = directory / "request.json"
    request_path.write_text(json.dumps(worker_request(plan, files)), encoding="utf-8")
    bundle_directory = directory / "trees"
    built = commands.run_command(
        [
            commands.bun,
            "run",
            str(WORKER_SCRIPT),
            str(request_path),
            str(bundle_directory),
        ],
        commands.build_environment,
        BUILD_TIMEOUT_SECONDS,
    )
    if built.returncode == EXIT_UNBUILDABLE_INPUT:
        raise TreeUnbuildableError(shortened_message(built.stderr))
    if built.returncode != 0:
        raise CalibrationTreeCommandError(
            f"The tree worker exited with {built.returncode}: "
            f"{shortened_message(built.stderr)}"
        )
    worker_answer = _answer(built, "worker")
    publication_path = directory / "publication.json"
    with commands.manifest_lock():
        latest = (
            LatestDecision(make_latest=plan.make_latest)
            if decide_latest is None
            else decide_latest()
        )
        publication_path.write_text(
            json.dumps(
                {
                    "bundleDirectory": str(bundle_directory),
                    "worker": worker_answer,
                    "makeLatest": latest.make_latest,
                    **({"reuseStoredTree": True} if reuse_stored_tree else {}),
                    **({"replaceStagingRun": True} if replace_staged_run else {}),
                }
            ),
            encoding="utf-8",
        )
        published = commands.run_command(
            [commands.bun, "run", str(PUBLICATION_SCRIPT), str(publication_path)],
            commands.publication_environment,
            PUBLICATION_TIMEOUT_SECONDS,
        )
    if published.returncode == EXIT_ENTRY_REFUSED:
        message = shortened_message(published.stderr)
        conflicts = _refusal_source_file_conflicts(published)
        submitted_id = worker_answer.get("buildArtifactId")
        if isinstance(submitted_id, str):
            stored_id = stored_tree_of(
                read_store_manifest(commands), plan, submitted_id
            )
            if stored_id is not None:
                raise TreeAlreadyStoredError(
                    message,
                    build_artifact_id=stored_id,
                    submitted_build_artifact_id=submitted_id,
                    source_file_conflicts=conflicts,
                    verification_report_left_out=report_left_out,
                )
        raise TreeRefusedError(message, source_file_conflicts=conflicts)
    if published.returncode != 0:
        raise CalibrationTreeCommandError(
            f"The tree publication exited with {published.returncode}: "
            f"{shortened_message(published.stderr)}"
        )
    answer = _answer(published, "publication")
    return PublishedTree(
        build_artifact_id=answer["buildArtifactId"],
        kind=answer["kind"],
        uploaded_parts=answer["uploadedParts"],
        kept_parts=answer["keptParts"],
        uploaded_source_files=answer["uploadedSourceFiles"],
        kept_source_files=answer["keptSourceFiles"],
        source_file_conflicts=tuple(answer["sourceFileConflicts"]),
        made_latest=answer["madeLatest"],
        latest_decision=latest,
        restored_tree=answer.get("restoredTree"),
        verification_report_left_out=report_left_out,
    )


def read_store_manifest(commands: TreeCommands) -> dict[str, Any]:
    """The store's calibration tree manifest, as the package's manifest read prints it.

    The read takes no lock: it only reads, and the publication command
    checks the manifest again under the lock before it writes.
    """

    completed = commands.run_command(
        [commands.bun, "run", str(MANIFEST_READ_SCRIPT)],
        commands.publication_environment,
        MANIFEST_READ_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        raise CalibrationTreeCommandError(
            f"The tree manifest read exited with {completed.returncode}: "
            f"{shortened_message(completed.stderr)}"
        )
    return _answer(completed, "manifest read")


# The handler ----------------------------------------------------------------------


def _conflict_fields(conflicts: Sequence[str]) -> dict[str, list[str]]:
    """A job result's record of the copies stored with other bytes, if any."""

    return {"source_file_conflicts": list(conflicts)} if conflicts else {}


def _left_out_fields(reason: str | None) -> dict[str, str]:
    """A job result's record of why the verification report was left out, if it was."""

    return {} if reason is None else {"verification_report_left_out": reason}


def _refusal_message(error: TreeRefusedError) -> str:
    """A rejection's message, naming first any copies stored with other bytes."""

    if not error.source_file_conflicts:
        return str(error)
    names = ", ".join(error.source_file_conflicts)
    return shortened_message(f"The stored copies of {names} hold other bytes. {error}")


def calibration_tree_handler(
    *,
    blob_token: str,
    manifest_lock: ManifestLock,
    reader: HuggingFaceReader,
    bun: str = "bun",
    size_limits: Mapping[str, str] | None = None,
    run_command: CommandRunner = run_bun,
) -> JobHandler:
    """The ``calibration-diagnostics`` handler, writing with ``blob_token``.

    A release build reads its repo's releases.json with ``reader`` to decide
    the latest (``release_latest``), under the manifest lock just before the
    publication (``build_and_publish``).
    """

    commands = tree_commands(
        blob_token=blob_token,
        manifest_lock=manifest_lock,
        bun=bun,
        size_limits=size_limits,
        run_command=run_command,
    )

    def build_tree(context: JobContext) -> dict[str, Any]:
        plan = plan_tree_build(context.submission)
        if isinstance(plan, KeptInIntakeStorage):
            return {
                "processed_by": INTAKE_ONLY_HANDLER,
                "verified_files": len(context.files()),
                "reason": plan.reason,
            }
        with tempfile.TemporaryDirectory(prefix="calibration-tree-") as directory:
            attempt_directory = Path(directory)
            files_directory = attempt_directory / "files"
            files_directory.mkdir()
            files = {
                file["role"]: context.download(
                    file["name"], files_directory / file["name"]
                )
                for file in context.files()
            }
            try:
                published = build_and_publish(
                    plan,
                    files,
                    directory=attempt_directory,
                    commands=commands,
                    # Read under the lock the releases-record handler takes
                    # too, so a build made current while this tree was built
                    # is the latest either way.
                    decide_latest=(
                        partial(release_latest, plan, reader)
                        if plan.kind == "release"
                        else None
                    ),
                )
            except TreeUnbuildableError as error:
                raise SubmissionRejectedError(
                    "calibration_tree_unbuildable", str(error)
                ) from error
            except TreeAlreadyStoredError as error:
                # Another writer stored a tree for this build first, so the
                # store has the build's tree and the submission succeeds. For
                # a staged run that tree may have another build ID; the result
                # names both. It moves no latest; the reconcile command's
                # latest step and the releases-record handler make the latest
                # follow releases.json.
                return {
                    "processed_by": "calibration-tree",
                    "build_artifact_id": error.build_artifact_id,
                    "submitted_build_artifact_id": error.submitted_build_artifact_id,
                    "kind": plan.kind,
                    "already_stored": True,
                    "made_latest": False,
                    **_conflict_fields(error.source_file_conflicts),
                    **_left_out_fields(error.verification_report_left_out),
                }
            except TreeRefusedError as error:
                raise SubmissionRejectedError(
                    "calibration_tree_refused", _refusal_message(error)
                ) from error
        result: dict[str, Any] = {
            "processed_by": "calibration-tree",
            "build_artifact_id": published.build_artifact_id,
            "kind": published.kind,
            "uploaded_parts": published.uploaded_parts,
            "kept_parts": published.kept_parts,
            "uploaded_source_files": published.uploaded_source_files,
            "kept_source_files": published.kept_source_files,
            "made_latest": published.made_latest,
            **_conflict_fields(published.source_file_conflicts),
            **_left_out_fields(published.verification_report_left_out),
        }
        latest = published.latest_decision
        if latest.skipped is not None:
            result["latest_skipped"] = latest.skipped
            result["latest_skipped_reason"] = latest.skipped_reason
        return result

    return build_tree


def _base_environment() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"}


def _publication_environment(blob_token: str) -> dict[str, str]:
    return {**_base_environment(), PUBLICATION_TOKEN_VARIABLE: blob_token}


# Moving the latest when releases.json changes -----------------------------------


@dataclass(frozen=True)
class LatestMovePlan:
    """The country a ``releases-record`` submission is about, and its change."""

    country: str
    hf_repo: str
    #: The release and build the submitted change made current.
    release: str
    build: str
    #: The build the change withdrew, when its ``provenance.promotion`` is a
    #: ``withdraw``.
    withdrawn_build: str | None = None


def plan_latest_move(
    submission: SubmissionRecord,
) -> LatestMovePlan | KeptInIntakeStorage:
    """Plan the latest move ``submission`` asks for, or say why there is none yet.

    Intake has checked that the provenance names a release and the build
    folder ``releases/<release>/<build_id>``. Raises ``SubmissionRejectedError``
    when the repo is not the country's release repo.
    """

    provenance = submission.provenance
    repo = provenance["huggingface"]["repo"]
    country = provenance["country_code"].lower()
    if country not in RELEASE_REPOS:
        return KeptInIntakeStorage("country_not_registered")
    if repo != RELEASE_REPOS[country]:
        raise SubmissionRejectedError(
            "repo_not_registered",
            f"{repo} is not the repo {country.upper()} releases are published to.",
        )
    promotion = provenance.get("promotion")
    return LatestMovePlan(
        country=country,
        hf_repo=repo,
        release=provenance["release"],
        build=provenance["build_id"],
        withdrawn_build=None if promotion is None else promotion["withdrawn_build"],
    )


def check_submitted_record(plan: LatestMovePlan, content: bytes) -> None:
    """Reject a submitted releases.json that doesn't record the plan's change.

    The record must pass the rules and name the build as its release's
    current build; the release need not be the default one. A withdrawal's
    withdrawn build must be listed as withdrawn in that release.
    """

    try:
        record = parse_releases_record(content)
    except ReleasesRecordRefusedError as error:
        raise SubmissionRejectedError(
            "releases_record_refused", shortened_message(str(error))
        ) from error
    if record.current_builds.get(plan.release) != plan.build:
        raise SubmissionRejectedError(
            "provenance_mismatch",
            f"The submitted {RELEASES_RECORD_PATH} does not name {plan.build} as "
            f"the current build of {plan.release}.",
        )
    if plan.withdrawn_build is not None and not any(
        build.release == plan.release
        and build.build == plan.withdrawn_build
        and build.withdrawn
        for build in record.builds
    ):
        raise SubmissionRejectedError(
            "provenance_mismatch",
            f"The submitted {RELEASES_RECORD_PATH} does not list "
            f"{plan.withdrawn_build} of {plan.release} as withdrawn.",
        )


#: Why following releases.json left a country's latest as it was.
LatestUnchangedReason = Literal[
    "no_releases_record",
    "releases_record_refused",
    "no_current_build",
    "no_recorded_tree",
]


@dataclass(frozen=True)
class FollowedLatest:
    """What following a country's ``releases.json`` did to its latest tree."""

    country: str
    #: The default release's current build at the repo's head, as
    #: ``<release>/<build>``, or ``None`` when releases.json named none.
    current_build: str | None
    #: The tree recorded for ``current_build``, when there is one.
    build_artifact_id: str | None
    #: Whether the country's latest is now ``current_build``'s tree.
    made_latest: bool
    #: Whether this changed the latest.
    latest_moved: bool
    #: Why the latest was left as it was: ``no_releases_record``,
    #: ``releases_record_refused``, ``no_current_build`` or ``no_recorded_tree``.
    unchanged: LatestUnchangedReason | None = None
    #: The refusal or the latest command's message, for the last two.
    unchanged_reason: str | None = None

    def result(self) -> dict[str, Any]:
        """The fields a job's result records."""

        result: dict[str, Any] = {
            "current_build": self.current_build,
            "build_artifact_id": self.build_artifact_id,
            "made_latest": self.made_latest,
            "latest_moved": self.latest_moved,
        }
        if self.unchanged is not None:
            result["latest_unchanged"] = self.unchanged
        if self.unchanged_reason is not None:
            result["latest_unchanged_reason"] = self.unchanged_reason
        return result


def follow_releases_record(
    country: str,
    *,
    blob_token: str,
    manifest_lock: ManifestLock,
    reader: HuggingFaceReader,
    bun: str = "bun",
    run_command: CommandRunner = run_bun,
) -> FollowedLatest:
    """Point ``country``'s latest tree at its releases.json's current build.

    Nothing is built. Under the manifest lock, which this takes itself (so its
    caller must not hold it), it reads releases.json at the head of the
    country's release repo and runs the package's latest command for the
    default release's current build there, newer or older than the current
    latest. The ``releases-record`` handler calls it, and so can any other
    collector job, such as one that has just built or backfilled trees.

    Raises ``ValueError`` for a country the collector does not list, before
    reading anything; calling again cannot help. Any other exception is a
    failure calling again may get past: a failed read raises
    ``HuggingFaceReadError``, a latest command that fails, runs out of time or
    cannot start raises ``CalibrationTreeCommandError``, and the manifest lock
    or the temporary request file raise their own errors (such as SQLAlchemy's
    ``OperationalError`` or ``OSError``). Everything else is in the answer:
    what moved, or why the latest stayed.
    """

    if country not in RELEASE_REPOS:
        raise ValueError(f"{country} is not a country the collector lists.")

    def unchanged(
        reason: LatestUnchangedReason,
        *,
        current_build: str | None = None,
        message: str | None = None,
    ) -> FollowedLatest:
        return FollowedLatest(
            country=country,
            current_build=current_build,
            build_artifact_id=None,
            made_latest=False,
            latest_moved=False,
            unchanged=reason,
            unchanged_reason=message,
        )

    with tempfile.TemporaryDirectory(prefix="calibration-tree-latest-") as directory:
        request_path = Path(directory) / "latest.json"
        with manifest_lock():
            head_record = read_head_releases_record(reader, RELEASE_REPOS[country])
            if head_record is None:
                return unchanged("no_releases_record")
            try:
                current_build = current_default_build(head_record)
            except ReleasesRecordRefusedError as error:
                return unchanged(
                    "releases_record_refused", message=shortened_message(str(error))
                )
            if current_build is None:
                return unchanged("no_current_build")
            request_path.write_text(
                json.dumps({"country": country, "releaseId": current_build}),
                encoding="utf-8",
            )
            try:
                moved = run_command(
                    [bun, "run", str(LATEST_SCRIPT), str(request_path)],
                    _publication_environment(blob_token),
                    LATEST_TIMEOUT_SECONDS,
                )
            except (subprocess.TimeoutExpired, OSError) as error:
                raise CalibrationTreeCommandError(
                    f"The tree latest command did not finish: {error}"
                ) from error
        if moved.returncode == EXIT_NOT_RECORDED:
            return unchanged(
                "no_recorded_tree",
                current_build=current_build,
                message=shortened_message(moved.stderr),
            )
        if moved.returncode != 0:
            raise CalibrationTreeCommandError(
                f"The tree latest command exited with {moved.returncode}: "
                f"{shortened_message(moved.stderr)}"
            )
        answer = _answer(moved, "latest command")
    if (
        answer.get("releaseId") != current_build
        or not isinstance(answer.get("buildArtifactId"), str)
        or not isinstance(answer.get("moved"), bool)
    ):
        raise CalibrationTreeCommandError(
            f"The tree latest command's answer does not describe {current_build}."
        )
    return FollowedLatest(
        country=country,
        current_build=current_build,
        build_artifact_id=answer["buildArtifactId"],
        made_latest=True,
        latest_moved=answer["moved"],
    )


# Keeping a copy of releases.json --------------------------------------------------

ReleasesRecordCopyOutcome = Literal["stored", "unchanged", "refused", "would_store"]


@dataclass(frozen=True)
class CopiedReleasesRecord:
    """What copying a country's ``releases.json`` into the tree store did."""

    country: str
    #: ``stored``: the copy now holds the head. ``unchanged``: it already did.
    #: ``refused``: the head's record breaks the rules, so the copy stayed.
    #: ``would_store``: a dry run found a head the copy does not hold yet.
    outcome: ReleasesRecordCopyOutcome
    hf_repo: str
    #: The release repo's head commit that was read.
    hf_commit: str
    #: Whether the copy holds a record (``False``: it says the repo has none);
    #: ``None`` when it is unknown, as after a refusal.
    has_record: bool | None
    #: Why the record was refused.
    reason: str | None = None

    def result(self) -> dict[str, Any]:
        """The fields a job's result and the reconcile command's step record."""

        result: dict[str, Any] = {
            "outcome": self.outcome,
            "hf_repo": self.hf_repo,
            "hf_commit": self.hf_commit,
            "has_record": self.has_record,
        }
        if self.reason is not None:
            result["reason"] = self.reason
        return result


def _stored_copy_version(
    answer: Mapping[str, Any],
) -> tuple[str | None, str | None, bool | None]:
    """The ETag, commit and ``hasRecord`` the copy command's ``read`` printed."""

    etag = answer.get("etag")
    commit = answer.get("hfCommitSha")
    has_record = answer.get("hasRecord")
    if (
        (etag is not None and not isinstance(etag, str))
        or (commit is not None and not isinstance(commit, str))
        or (has_record is not None and not isinstance(has_record, bool))
    ):
        raise CalibrationTreeCommandError(
            "The releases.json copy command's answer does not describe a version."
        )
    return etag, commit, has_record


def copy_releases_record(
    country: str,
    *,
    blob_token: str,
    reader: HuggingFaceReader,
    bun: str = "bun",
    run_command: CommandRunner = run_bun,
    dry_run: bool = False,
) -> CopiedReleasesRecord:
    """Store ``country``'s ``releases.json`` at its release repo's head.

    Each attempt reads the stored object's version, then the head, and writes
    only if that version is still the stored one. A write that succeeds
    therefore saw the previous write's version before it read its head, so an
    older execution cannot replace a newer copy, with no lock held. After
    another writer's change the attempt starts again, and finds the head
    already stored if that writer stored it.

    A copy already at the head is left as it is. A repo without
    ``releases.json`` gets a copy saying so; only Hugging Face's
    ``EntryNotFound`` says that, because such a copy stays until the next
    commit. A record the rules refuse leaves the last accepted copy in place
    (``refused``).

    A dry run reads the stored version, the head and its record as a real run
    does, and writes nothing: a head the copy does not hold yet is
    ``would_store``.

    Raises ``ValueError`` for a country the collector does not list, before
    reading anything. Any other exception is a failure calling again may get
    past: ``HuggingFaceReadError`` for a failed read, with nothing written, and
    ``CalibrationTreeCommandError`` when the copy command fails, runs out of
    time or cannot start, or another writer kept changing the object.
    """

    if country not in RELEASE_REPOS:
        raise ValueError(f"{country} is not a country the collector lists.")
    repo = RELEASE_REPOS[country]

    def run_copy_command(*arguments: str) -> subprocess.CompletedProcess[str]:
        try:
            return run_command(
                [bun, "run", str(RELEASES_RECORD_COPY_SCRIPT), *arguments],
                _publication_environment(blob_token),
                RELEASES_RECORD_COPY_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise CalibrationTreeCommandError(
                f"The releases.json copy command did not finish: {error}"
            ) from error

    def failed(step: str, completed: subprocess.CompletedProcess[str]) -> Exception:
        return CalibrationTreeCommandError(
            f"The releases.json copy {step} exited with {completed.returncode}: "
            f"{shortened_message(completed.stderr)}"
        )

    def copied(
        outcome: ReleasesRecordCopyOutcome,
        head: str,
        has_record: bool | None,
        reason: str | None = None,
    ) -> CopiedReleasesRecord:
        return CopiedReleasesRecord(
            country=country,
            outcome=outcome,
            hf_repo=repo,
            hf_commit=head,
            has_record=has_record,
            reason=reason,
        )

    with tempfile.TemporaryDirectory(
        prefix="calibration-tree-releases-record-"
    ) as directory:
        request_path = Path(directory) / "copy.json"
        record_path = Path(directory) / RELEASES_RECORD_PATH
        for _attempt in range(RELEASES_RECORD_COPY_ATTEMPTS):
            read = run_copy_command("read", country)
            if read.returncode != 0:
                raise failed("read", read)
            etag, stored_commit, stored_has_record = _stored_copy_version(
                _answer(read, "releases.json copy read")
            )
            # After the version, so that the write below can only follow it.
            head = reader.head_commit(repo)
            if stored_commit == head:
                return copied("unchanged", head, stored_has_record)
            try:
                content = reader.read_file(repo, RELEASES_RECORD_PATH, head)
            except HuggingFaceReadError as error:
                if error.error_code != _MISSING_FILE_ERROR_CODE:
                    raise
                content = None
            if content is not None:
                try:
                    parse_releases_record(content)
                except ReleasesRecordRefusedError as error:
                    return copied("refused", head, None, shortened_message(str(error)))
                record_path.write_bytes(content)
            if dry_run:
                return copied("would_store", head, content is not None)
            request_path.write_text(
                json.dumps(
                    {
                        "country": country,
                        "hfRepo": repo,
                        "hfCommitSha": head,
                        "expectedEtag": etag,
                        "recordFile": None if content is None else str(record_path),
                    }
                ),
                encoding="utf-8",
            )
            written = run_copy_command("write", str(request_path))
            if written.returncode == EXIT_COPY_CONFLICT:
                continue
            if written.returncode == EXIT_COPY_REFUSED:
                return copied("refused", head, None, shortened_message(written.stderr))
            if written.returncode != 0:
                raise failed("write", written)
            if _answer(written, "releases.json copy write").get("hfCommitSha") != head:
                raise CalibrationTreeCommandError(
                    f"The releases.json copy command's answer does not describe {head}."
                )
            return copied("stored", head, content is not None)
    raise CalibrationTreeCommandError(
        f"The stored releases.json of {country} was changed by another writer "
        f"on each of {RELEASES_RECORD_COPY_ATTEMPTS} attempts."
    )


@dataclass(frozen=True)
class WrittenPromotionRecord:
    """What the promotion record command did with a submission's promotion."""

    #: ``stored`` (the build's first record), ``replaced`` (an earlier
    #: submission's record) or ``kept`` (a record accepted later stays).
    outcome: Literal["stored", "replaced", "kept"]
    path: str

    def result(self) -> dict[str, str]:
        return {"outcome": self.outcome, "path": self.path}


def store_promotion_record(
    plan: LatestMovePlan,
    submission: SubmissionRecord,
    *,
    blob_token: str,
    bun: str = "bun",
    run_command: CommandRunner = run_bun,
) -> WrittenPromotionRecord:
    """Store ``submission``'s ``provenance.promotion`` in the tree store.

    The record goes to ``calibration-tree-sources/<country>/promotions/
    <release>/<build>.json``, beside the stored releases.json copy, under the
    build the change is about: the withdrawn build for a ``withdraw``, else
    the build made current. The package's command keeps the record of the
    submission accepted last, so reprocessing an older submission never
    replaces a newer change's record. Raises ``CalibrationTreeCommandError``
    when the command fails, runs out of time or cannot start.
    """

    provenance = submission.provenance
    promotion = provenance["promotion"]
    build = plan.withdrawn_build if promotion["change"] == "withdraw" else plan.build
    request = {
        "country": plan.country,
        "release": plan.release,
        "build": build,
        "submissionId": submission.submission_id,
        "acceptedAt": _accepted_at(submission),
        "hfRepo": plan.hf_repo,
        # The commit that wrote the submitted releases.json.
        "hfCommitSha": provenance["huggingface"]["commit"],
        "promotion": promotion,
    }
    with tempfile.TemporaryDirectory(
        prefix="calibration-tree-promotion-record-"
    ) as directory:
        request_path = Path(directory) / "promotion-record.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        try:
            completed = run_command(
                [bun, "run", str(PROMOTION_RECORD_SCRIPT), "write", str(request_path)],
                _publication_environment(blob_token),
                RELEASES_RECORD_COPY_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise CalibrationTreeCommandError(
                f"The promotion record command did not finish: {error}"
            ) from error
    if completed.returncode != 0:
        raise CalibrationTreeCommandError(
            f"The promotion record command exited with {completed.returncode}: "
            f"{shortened_message(completed.stderr)}"
        )
    answer = _answer(completed, "promotion record")
    outcome = answer.get("outcome")
    path = answer.get("path")
    if outcome not in {"stored", "replaced", "kept"} or not isinstance(path, str):
        raise CalibrationTreeCommandError(
            "The promotion record command printed no outcome and path."
        )
    return WrittenPromotionRecord(outcome=outcome, path=path)


def calibration_tree_latest_handler(
    *,
    blob_token: str,
    manifest_lock: ManifestLock,
    reader: HuggingFaceReader,
    bun: str = "bun",
    run_command: CommandRunner = run_bun,
) -> JobHandler:
    """The ``releases-record`` handler, writing the manifest with ``blob_token``.

    After checking the submission (``plan_latest_move``,
    ``check_submitted_record``) it follows releases.json at the repo's head,
    read under the manifest lock, not the submitted copy, so a later change is
    never undone by an earlier one's submission (``follow_releases_record``).
    The latest is left as it is, and the result says why
    (``latest_unchanged``), when the head has no releases.json, one the rules
    refuse, no current build of its default release, or a current build
    without a recorded tree. Such a tree's own publication reads this change
    and makes it the latest, unless the latest is newer, as after a rollback to
    it (reprocessing this submission then moves the latest). It then stores
    the head's ``releases.json`` (``copy_releases_record``), even if moving the
    latest failed, so that a change Microcosm submits reaches the stored copy
    without waiting for the reconcile command. Any failure fails the attempt,
    so it runs again. When both steps fail, the attempt reports the latest's
    failure.

    A submission whose provenance names a ``promotion`` has it stored first,
    once the submitted record is checked (``store_promotion_record``), and
    its result names the stored record (``promotion_record``).
    """

    def move_latest(context: JobContext) -> dict[str, Any]:
        plan = plan_latest_move(context.submission)
        if isinstance(plan, KeptInIntakeStorage):
            return {
                "processed_by": INTAKE_ONLY_HANDLER,
                "verified_files": len(context.files()),
                "reason": plan.reason,
            }
        [record_file] = context.files("releases_record")
        check_submitted_record(plan, b"".join(context.read_chunks(record_file["name"])))
        promotion_record = (
            None
            if context.submission.provenance.get("promotion") is None
            else store_promotion_record(
                plan,
                context.submission,
                blob_token=blob_token,
                bun=bun,
                run_command=run_command,
            )
        )
        copy_record = partial(
            copy_releases_record,
            plan.country,
            blob_token=blob_token,
            reader=reader,
            bun=bun,
            run_command=run_command,
        )
        try:
            followed = follow_releases_record(
                plan.country,
                blob_token=blob_token,
                manifest_lock=manifest_lock,
                reader=reader,
                bun=bun,
                run_command=run_command,
            )
        except Exception:
            # The copy does not depend on the latest, so it is still tried.
            # The attempt fails either way, and reports the latest's failure.
            with suppress(Exception):
                copy_record()
            raise
        copied = copy_record()
        return {
            "processed_by": LATEST_HANDLER,
            **followed.result(),
            "releases_record": copied.result(),
            **(
                {}
                if promotion_record is None
                else {"promotion_record": promotion_record.result()}
            ),
        }

    return move_latest


def registered_handlers(
    *, engine: sa.Engine | None, environ: Mapping[str, str] = os.environ
) -> dict[str, JobHandler]:
    """The tree and ``releases-record`` handlers, only where the worker job
    has its Blob token.

    Both read releases.json, so they need ``COLLECTOR_HF_READ_TOKEN``: with
    the Blob token and without the read token, this raises
    ``HuggingFaceReadConfigurationError`` naming the variable.
    """

    blob_token = environ.get(BLOB_TOKEN_SETTING, "").strip()
    if not blob_token:
        return {}
    reader = HuggingFaceReader(HuggingFaceReadSettings.from_environment(environ))

    def manifest_lock() -> AbstractContextManager[None]:
        if engine is None:
            raise RuntimeError("The manifest lock needs the collector's database.")
        return postgres_manifest_lock(engine)()

    return {
        "calibration-diagnostics": calibration_tree_handler(
            blob_token=blob_token,
            manifest_lock=manifest_lock,
            size_limits=size_limits_from(environ),
            reader=reader,
        ),
        "releases-record": calibration_tree_latest_handler(
            blob_token=blob_token, manifest_lock=manifest_lock, reader=reader
        ),
    }
