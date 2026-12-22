"""The collector's daily Hugging Face check, run as a Cloud Run job.

The workflow ``.github/workflows/huggingface-check.yaml`` starts the job once
a day. It runs two checks:

1. **The token check** requests every dataset in ``HUGGINGFACE_DATASETS``
   with the collector's read token and reports each one that answers with
   anything but HTTP 200, including a redirect or no answer at all.
2. **The releases.json check**, for each dataset whose entry sets
   ``checks_releases_record`` (the US, UK and BE release repos), confirms at
   the dataset's head commit that:

   - there is exactly one ``releases.json``, at the root, and no
     ``latest*.json`` pointer file anywhere;
   - the record passes the rules in the microcosm-emitter-interface package's
     ``microcosm_emitter_interface.releases`` module, the same code the
     emitter's release writer runs before every write: the record's own rules,
     and every listed build has its folder and a manifest naming it;
   - every file in each listed build's folder, other than its manifests and
     its checksum list, is in that build's ``artifacts`` map and still has the
     SHA-256 the map records. A file the map doesn't list is accepted when
     the build's checksum list, ``sha256sums.txt``, records it with the
     file's SHA-256: some builds were published before their manifest listed
     every file. Files stored with LFS are compared by the SHA-256 Hugging
     Face records for their content, without a download; other files are
     downloaded and hashed.

   The rules that compare one write with the state before it (existing build
   entries change only ``withdrawn``; no file inside an existing build folder
   is added, changed or removed) need the earlier state, so only the release
   writer can apply them. Checking every file against its manifest or its
   checksum list finds a later change to any file except the two manifests
   and the checksum list, or the deletion of a file that only the checksum
   list records.

Each problem is printed as one JSON log entry with severity ``ERROR``, which
Cloud Logging reads from a job's standard output, followed by one summary
entry. The job then exits 1, so its execution fails; the workflow then keeps
one GitHub issue per problem (``telemetry_collector.huggingface_issues``). A
missing or unusable token setting exits 2 before any request. No entry
includes the token.

Run it with ``python -m telemetry_collector.huggingface_check``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import IO, Any, Final

import httpx
from microcosm_emitter_interface import releases as release_rules

from telemetry_collector.huggingface_read import (
    HUGGINGFACE_DATASETS,
    DatasetFile,
    HuggingFaceDataset,
    HuggingFaceReadConfigurationError,
    HuggingFaceReader,
    HuggingFaceReadError,
)

TOKEN_CHECK: Final = "token_access"
RELEASES_RECORD_CHECK: Final = "releases_record"
CONFIGURATION_CHECK: Final = "configuration"
PROBLEMS_FOUND_EXIT_CODE: Final = 1
CONFIGURATION_EXIT_CODE: Final = 2
_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")
#: The checksum list Microcosm's publisher writes into some build folders:
#: one row per file, its SHA-256 and its bare name.
CHECKSUM_LIST_NAME: Final = "sha256sums.txt"
#: One row of a checksum list, as ``sha256sum`` writes it: a lowercase
#: hexadecimal SHA-256, two spaces (or a space and ``*``, its binary mode) and
#: a bare file name, which neither starts with whitespace nor holds a slash or
#: a backslash.
_CHECKSUM_LIST_ROW: Final = re.compile(
    r"^(?P<sha256>[0-9a-f]{64})(?:  | \*)(?P<name>[^/\\\s][^/\\]*)$"
)
#: Files Microcosm's publisher writes into every build folder beside the
#: release manifest without listing them in its ``artifacts`` map: the build
#: manifest, and for some releases the checksum list. They need no entry. The
#: checksum list also vouches for any other file the map doesn't list, when
#: it records the file with the file's own SHA-256.
BUILD_FOLDER_FILES_OUTSIDE_ARTIFACTS: Final = frozenset(
    {"build_manifest.json", CHECKSUM_LIST_NAME}
)


@dataclass(frozen=True)
class Finding:
    """One problem the check found, with a fixed ``code`` and no secrets."""

    dataset: str
    check: str
    code: str
    message: str

    def log_entry(self) -> dict[str, Any]:
        return {
            "severity": "ERROR",
            "message": self.message,
            "check": self.check,
            "dataset": self.dataset,
            "code": self.code,
        }


def _read_error_code(error: HuggingFaceReadError) -> str:
    if error.status_code is None:
        return "UNREACHABLE"
    if error.status_code == 200:
        return "UNUSABLE_RESPONSE"
    return f"HTTP_{error.status_code}"


# The token check --------------------------------------------------------------


def check_token_access(
    reader: HuggingFaceReader, datasets: Sequence[HuggingFaceDataset]
) -> tuple[list[Finding], dict[str, str]]:
    """Request each dataset once; return the problems and the head commits."""

    findings: list[Finding] = []
    head_commits: dict[str, str] = {}
    for dataset in datasets:
        try:
            head_commits[dataset.name] = reader.head_commit(dataset.name)
        except HuggingFaceReadError as error:
            findings.append(
                Finding(dataset.name, TOKEN_CHECK, _read_error_code(error), str(error))
            )
    return findings, head_commits


# The releases.json check ----------------------------------------------------------


def manifest_file_digests(manifest: object) -> dict[str, str]:
    """Each file a build's ``release_manifest.json`` lists, with its SHA-256.

    The manifest lists its build's files in its ``artifacts`` map, one entry
    per artifact with its ``kind``, ``role``, ``repo_id``, ``sha256`` and
    ``path``, the file's bare name in the build folder (decided on
    2026-10-29). The map's keys name the artifacts, not the files, so the
    result is keyed by each entry's ``path``.
    """

    artifacts = manifest.get("artifacts") if isinstance(manifest, dict) else None
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("The manifest has no artifacts map.")
    digests: dict[str, str] = {}
    for key, entry in artifacts.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Artifact {key} is not an object.")
        name = entry.get("path")
        sha256 = entry.get("sha256")
        if (
            not isinstance(name, str)
            or not name
            or "/" in name
            or "\\" in name
            or name in {".", ".."}
        ):
            raise ValueError(f"Artifact {key} has no bare file name as its path.")
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise ValueError(f"{name} has no lowercase hexadecimal SHA-256.")
        if name in digests:
            raise ValueError(f"{name} is listed twice.")
        digests[name] = sha256
    return digests


def checksum_list_digests(content: bytes) -> dict[str, str]:
    """Each file a build's ``sha256sums.txt`` records, with its SHA-256.

    Each row that isn't blank must be a lowercase hexadecimal SHA-256, two
    spaces (or a space and ``*``) and a bare file name, each name listed once,
    as Microcosm's publisher writes it. Anything else raises ``ValueError``.
    """

    digests: dict[str, str] = {}
    # A list that isn't UTF-8 raises UnicodeDecodeError, a ValueError.
    for number, row in enumerate(content.decode("utf-8").splitlines(), start=1):
        if not row.strip():
            continue
        match = _CHECKSUM_LIST_ROW.fullmatch(row)
        if match is None:
            raise ValueError(
                f"Row {number} is not a lowercase hexadecimal SHA-256, two "
                "spaces and a bare file name."
            )
        name = match["name"]
        if name in {".", ".."}:
            raise ValueError(f"Row {number} names no file.")
        if name in digests:
            raise ValueError(f"{name} is listed twice.")
        digests[name] = match["sha256"]
    return digests


def check_releases_record(
    reader: HuggingFaceReader,
    dataset: str,
    revision: str,
    release_rules: ModuleType,
) -> list[Finding]:
    """Every releases.json rule for one dataset, read at ``revision``."""

    findings, _ = _releases_record_outcome(reader, dataset, revision, release_rules)
    return findings


def _releases_record_outcome(
    reader: HuggingFaceReader,
    dataset: str,
    revision: str,
    release_rules: ModuleType,
) -> tuple[list[Finding], bool]:
    """The check's findings, and whether it ran to its end without stopping."""

    findings: list[Finding] = []

    def report(code: str, message: str) -> None:
        findings.append(Finding(dataset, RELEASES_RECORD_CHECK, code, message))

    try:
        finished = _check_releases_record(
            reader, dataset, revision, release_rules, report
        )
    except HuggingFaceReadError as error:
        report(_read_error_code(error), str(error))
        finished = False
    return findings, finished


def _check_releases_record(
    reader: HuggingFaceReader,
    dataset: str,
    revision: str,
    release_rules: ModuleType,
    report: Callable[[str, str], None],
) -> bool:
    """Report every violation; True only when the check ran to its end."""

    files = {listed.path: listed for listed in reader.list_files(dataset, revision)}
    record_path = release_rules.RELEASES_RECORD_PATH
    for path in sorted(files):
        if path != record_path and path.rsplit("/", 1)[-1] == record_path:
            report(
                "EXTRA_RECORD",
                f"{path} is a second {record_path}; only the one at the root "
                "may exist.",
            )
        if release_rules.is_pointer_file(path):
            report(
                "POINTER_FILE_PRESENT",
                f"{path} is a latest*.json pointer file; only {record_path} "
                "may say which build is current.",
            )
    if record_path not in files:
        report("RECORD_MISSING", f"{dataset} has no {record_path} at its root.")
        return False

    manifests: dict[str, bytes] = {}

    def read_record_or_manifest(path: str) -> bytes:
        if path not in manifests:
            manifests[path] = reader.read_file(dataset, path, revision)
        return manifests[path]

    try:
        record = release_rules.ReleasesRecord.parse(
            read_record_or_manifest(record_path)
        )
    except release_rules.ReleaseRecordError as error:
        for violation in error.violations:
            report(violation.code, violation.message)
        return False
    for violation in release_rules.check_repository(
        record, list(files), read_record_or_manifest
    ):
        report(violation.code, violation.message)
    # Every listed build is checked, but the check finishes only if each
    # build's files could be compared with its manifest.
    every_build_compared = True
    for release, entry in sorted(record.releases.items()):
        for build in sorted(entry.builds):
            every_build_compared &= _check_build_files(
                reader,
                dataset,
                revision,
                files,
                release_rules.build_folder(release, build),
                release_rules.RELEASE_MANIFEST_NAME,
                read_record_or_manifest,
                report,
            )
    return every_build_compared


def _check_build_files(
    reader: HuggingFaceReader,
    dataset: str,
    revision: str,
    files: Mapping[str, DatasetFile],
    folder: str,
    manifest_name: str,
    read_manifest: Callable[[str], bytes],
    report: Callable[[str, str], None],
) -> bool:
    """Report every file problem; True only when the build's files were compared."""

    manifest_path = f"{folder}/{manifest_name}"
    if manifest_path not in files:
        # The interface's folder and manifest rule already reported this.
        return False
    try:
        digests = manifest_file_digests(json.loads(read_manifest(manifest_path)))
    # json.loads raises RecursionError for nesting too deep to decode.
    except (ValueError, RecursionError) as error:
        report(
            "MANIFEST_FILES_UNREADABLE",
            f"{manifest_path} does not list its build's files with their "
            f"SHA-256 in its artifacts map: {error}",
        )
        return False
    checksum_list_path = f"{folder}/{CHECKSUM_LIST_NAME}"
    # The files the build's checksum list records, or None when the build has
    # no readable checksum list.
    recorded_digests: dict[str, str] | None = None
    if checksum_list_path in files:
        try:
            recorded_digests = checksum_list_digests(read_manifest(checksum_list_path))
        except ValueError as error:
            report(
                "CHECKSUM_LIST_UNREADABLE",
                f"{checksum_list_path} does not record its build's files as "
                f"rows of a SHA-256 and a bare file name: {error}",
            )

    def published_sha256(listed: DatasetFile) -> str:
        return (
            listed.lfs_sha256
            or hashlib.sha256(
                reader.read_file(dataset, listed.path, revision)
            ).hexdigest()
        )

    for name, expected_sha256 in sorted(digests.items()):
        if name == manifest_name:
            continue
        path = f"{folder}/{name}"
        listed = files.get(path)
        if listed is None:
            report("FILE_MISSING", f"{path} is in {manifest_path} but not published.")
            continue
        published = published_sha256(listed)
        if published != expected_sha256:
            report(
                "SHA256_MISMATCH",
                f"{path} has SHA-256 {published}, but {manifest_path} "
                f"records {expected_sha256}.",
            )
    for path in sorted(files):
        name = path.removeprefix(f"{folder}/")
        if (
            not path.startswith(f"{folder}/")
            or name == manifest_name
            or name in BUILD_FOLDER_FILES_OUTSIDE_ARTIFACTS
            or name in digests
        ):
            continue
        if recorded_digests is None:
            report("FILE_NOT_IN_MANIFEST", f"{path} is not listed in {manifest_path}.")
            continue
        recorded_sha256 = recorded_digests.get(name)
        if recorded_sha256 is None:
            report(
                "FILE_NOT_IN_MANIFEST",
                f"{path} is not listed in {manifest_path} or recorded in "
                f"{checksum_list_path}.",
            )
            continue
        published = published_sha256(files[path])
        if published != recorded_sha256:
            report(
                "SHA256_MISMATCH",
                f"{path} has SHA-256 {published}, but {checksum_list_path} "
                f"records {recorded_sha256}.",
            )
    return True


# Running the checks ---------------------------------------------------------------


def run_checks(
    reader: HuggingFaceReader,
    datasets: Sequence[HuggingFaceDataset] = HUGGINGFACE_DATASETS,
    *,
    release_rules: ModuleType = release_rules,
) -> list[Finding]:
    """Every check, for every dataset; an empty list means all passed."""

    return run_all_checks(reader, datasets, release_rules=release_rules).findings


@dataclass(frozen=True)
class CheckOutcome:
    """Every finding, and the datasets whose releases.json check finished."""

    findings: list[Finding]
    releases_record_completed: tuple[str, ...]


def run_all_checks(
    reader: HuggingFaceReader,
    datasets: Sequence[HuggingFaceDataset] = HUGGINGFACE_DATASETS,
    *,
    release_rules: ModuleType = release_rules,
) -> CheckOutcome:
    """Every check for every dataset, and which releases.json checks finished.

    A dataset's releases.json check finishes when it runs to its end. It
    doesn't when the dataset's token check failed, a read failed, the record
    is missing or unreadable, or a listed build's files could not be compared
    with its manifest: then the problems it found before are neither
    confirmed nor ruled out. ``release_rules`` is the interface package's
    ``microcosm_emitter_interface.releases``; tests pass a stand-in.
    """

    findings, head_commits = check_token_access(reader, datasets)
    record_datasets = [
        dataset for dataset in datasets if dataset.checks_releases_record
    ]
    completed: list[str] = []
    for dataset in record_datasets:
        # The token check has already reported a dataset that did not answer.
        if dataset.name not in head_commits:
            continue
        record_findings, finished = _releases_record_outcome(
            reader, dataset.name, head_commits[dataset.name], release_rules
        )
        findings.extend(record_findings)
        if finished:
            completed.append(dataset.name)
    return CheckOutcome(findings, tuple(completed))


def _write(output: IO[str], entry: Mapping[str, Any]) -> None:
    output.write(json.dumps(entry) + "\n")
    output.flush()


def main(
    environment: Mapping[str, str] | None = None,
    *,
    client: httpx.Client | None = None,
    output: IO[str] | None = None,
) -> int:
    """Run every check and log the result; non-zero when anything failed."""

    log = output or sys.stdout
    datasets = HUGGINGFACE_DATASETS
    try:
        reader = HuggingFaceReader.from_environment(environment, client=client)
    except HuggingFaceReadConfigurationError as error:
        _write(
            log,
            {"severity": "ERROR", "message": str(error), "check": CONFIGURATION_CHECK},
        )
        return CONFIGURATION_EXIT_CODE
    with reader:
        outcome = run_all_checks(reader, datasets)
    findings = outcome.findings
    for finding in findings:
        _write(log, finding.log_entry())
    record_datasets = [
        dataset.name for dataset in datasets if dataset.checks_releases_record
    ]
    message = (
        f"Hugging Face check found {len(findings)} problems."
        if findings
        else "Hugging Face check passed."
    )
    if not record_datasets:
        message += " The releases.json check is switched off for every dataset."
    _write(
        log,
        {
            "severity": "ERROR" if findings else "INFO",
            "message": message,
            "checked_datasets": [dataset.name for dataset in datasets],
            "releases_record_checked": record_datasets,
            # The datasets whose releases.json check ran to its end, so that
            # a problem it no longer reports is known to be gone.
            "releases_record_completed": list(outcome.releases_record_completed),
            "problems": len(findings),
        },
    )
    return PROBLEMS_FOUND_EXIT_CODE if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
