"""Copies of the staging run files the dashboard reads.

The ``reconcile-calibration-trees`` command keeps a private copy of these files
for each staging run it covers, and of the staged manifest and verification
report of each staged bundle (``staged/<run ID>/``) in the staging repo. The
tree package's ``staging-run-files-command.ts``, run as its own Bun process
with the Blob token, stores them at ``staging-run-files/<country>/`` beside one
index per country, which records each run's and each bundle's files, what they
say and the state of its folder they came from: ``runs`` for run folders and
``stagedBundles`` for bundles, which may share a run's ID.

A folder is compared by a fingerprint of every file in it, by path and git blob
ID, both taken from the file listing the command already reads, so an unchanged
run or bundle costs no Hugging Face request.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from telemetry_collector.calibration_trees import (
    MANIFEST_READ_TIMEOUT_SECONDS,
    PACKAGE_DIRECTORY,
    PUBLICATION_TIMEOUT_SECONDS,
    CalibrationTreeCommandError,
    TreeCommands,
    shortened_message,
)
from telemetry_collector.huggingface_read import DatasetFile

COMMAND_SCRIPT: Final = PACKAGE_DIRECTORY / "src" / "staging-run-files-command.ts"
#: The files of a run folder the dashboard reads and no tree build stores:
#: the package's STAGING_RUN_FILE_NAMES. A version 1 run's reform validation is
#: at the folder's top level; Microcosm's version 2 writer puts it under
#: ``artifacts/`` (microcosm#1135).
COPIED_RUN_FILES: Final = (
    "run_manifest.json",
    "progress.json",
    "events.ndjson",
    "calibration_progress.json",
    "reform_validation.json",
    "artifacts/staged_dataset.json",
    "artifacts/reform_validation.json",
)
#: The files of a staged bundle's folder that are copied: the package's
#: STAGED_BUNDLE_FILE_NAMES. The index records the bundle's verdict and expiry
#: from them, and they are its only stored copies: a staged build's tree keeps
#: no copy of its report.
COPIED_STAGED_BUNDLE_FILES: Final = (
    "staged_manifest.json",
    "verification_report.json",
)
#: How many runs and bundles are stored between writes of the index, so that an
#: execution that stops keeps what it copied. A bundle counts as one.
RUN_FILE_BATCH_SIZE: Final = 10
_RUN_FILE: Final = re.compile(r"(runs|staged)/([A-Za-z0-9][A-Za-z0-9._-]*)/(.+)")
_RUNS_PREFIX: Final = "runs"
_STAGED_PREFIX: Final = "staged"


@dataclass(frozen=True)
class RunFolder:
    """The files listed under one ``runs/<id>/`` or ``staged/<id>/`` folder,
    by their path inside it, with the names that are copied from it."""

    run_id: str
    files: Mapping[str, DatasetFile]
    copied_names: tuple[str, ...] = COPIED_RUN_FILES

    @property
    def copied_files(self) -> dict[str, DatasetFile]:
        return {
            name: self.files[name] for name in self.copied_names if name in self.files
        }

    @property
    def fingerprint(self) -> str:
        """A digest that changes whenever any file in the folder changes."""

        digest = hashlib.sha256()
        for name in sorted(self.files):
            digest.update(f"{name}\0{self.files[name].blob_id}\n".encode())
        return digest.hexdigest()


def _folders(
    listed: Iterable[DatasetFile], prefix: str, copied_names: tuple[str, ...]
) -> dict[str, RunFolder]:
    files: defaultdict[str, dict[str, DatasetFile]] = defaultdict(dict)
    for dataset_file in listed:
        match = _RUN_FILE.fullmatch(dataset_file.path)
        if match and match[1] == prefix:
            files[match[2]][match[3]] = dataset_file
    return {
        run_id: RunFolder(run_id, folder_files, copied_names)
        for run_id, folder_files in files.items()
    }


def run_folders(listed: Iterable[DatasetFile]) -> dict[str, RunFolder]:
    """Each run folder (``runs/<id>/``) in a staging repo's file listing, by run ID."""

    return _folders(listed, _RUNS_PREFIX, COPIED_RUN_FILES)


def staged_bundle_folders(listed: Iterable[DatasetFile]) -> dict[str, RunFolder]:
    """Each staged bundle's folder (``staged/<id>/``) in a staging repo's file
    listing, by run ID."""

    return _folders(listed, _STAGED_PREFIX, COPIED_STAGED_BUNDLE_FILES)


def has_unusable_folder_name(listed: Iterable[DatasetFile]) -> bool:
    """Whether a folder under ``runs/`` or ``staged/`` in a staging repo's file
    listing has a name no run ID has. ``run_folders`` and
    ``staged_bundle_folders`` leave such a folder out."""

    return any(
        dataset_file.path.startswith((f"{_RUNS_PREFIX}/", f"{_STAGED_PREFIX}/"))
        and dataset_file.path.count("/") > 1
        and _RUN_FILE.fullmatch(dataset_file.path) is None
        for dataset_file in listed
    )


#: The command's exit when the store holds no index for the tree asked about.
EXIT_NO_TREE: Final = 2


class StoredTreeMissingError(CalibrationTreeCommandError):
    """The store's manifest lists a tree whose index the store does not hold."""


def _answer(commands: TreeCommands, arguments: list[str], timeout: float) -> Any:
    completed = commands.run_command(
        [commands.bun, "run", str(COMMAND_SCRIPT), *arguments],
        commands.publication_environment,
        timeout,
    )
    if completed.returncode == EXIT_NO_TREE and arguments[0] == "tree-sources":
        raise StoredTreeMissingError(shortened_message(completed.stderr))
    if completed.returncode != 0:
        raise CalibrationTreeCommandError(
            f"The staging run files {arguments[0]} exited with "
            f"{completed.returncode}: {shortened_message(completed.stderr)}"
        )
    lines = completed.stdout.strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError as error:
        raise CalibrationTreeCommandError(
            f"The staging run files {arguments[0]} printed no JSON answer."
        ) from error
    if not isinstance(answer, dict):
        raise CalibrationTreeCommandError(
            f"The staging run files {arguments[0]} printed no JSON answer."
        )
    return answer


@dataclass(frozen=True)
class CopiedFiles:
    """The records of a country's index, read once: its runs and its staged
    bundles, each by run ID."""

    runs: dict[str, dict[str, Any]]
    staged_bundles: dict[str, dict[str, Any]]
    #: Whether the store holds the country's index. Without one, the command
    #: answers an index with no records.
    stored: bool


def read_copied_files(commands: TreeCommands, country: str) -> CopiedFiles:
    """The records of the country's copied runs and staged bundles.

    An index written before staged bundles were copied has none. Every stored
    index has its ``updatedAt``, which is null only in the answer for a store
    without one.
    """

    answer = _answer(commands, ["read", country], MANIFEST_READ_TIMEOUT_SECONDS)
    runs = answer.get("runs")
    if not isinstance(runs, dict):
        raise CalibrationTreeCommandError("The staging run files index has no runs.")
    staged_bundles = answer.get("stagedBundles", {})
    if not isinstance(staged_bundles, dict):
        raise CalibrationTreeCommandError(
            "The staging run files index's stagedBundles is not an object."
        )
    return CopiedFiles(
        runs=runs,
        staged_bundles=staged_bundles,
        stored=answer.get("updatedAt") is not None,
    )


def read_tree_sources(
    commands: TreeCommands, country: str, build_artifact_id: str
) -> dict[str, Any]:
    """The source files a stored tree records, by the tree's role names.

    Raises ``StoredTreeMissingError`` when the store holds no index for it.
    """

    answer: dict[str, Any] = _answer(
        commands,
        ["tree-sources", country, build_artifact_id],
        MANIFEST_READ_TIMEOUT_SECONDS,
    )
    return answer


@dataclass(frozen=True)
class PublishedFiles:
    """What a publication stored: each run's and each staged bundle's file
    counts, ``{"uploaded": n, "kept": n}``, by run ID."""

    runs: dict[str, dict[str, int]]
    staged_bundles: dict[str, dict[str, int]]


def publish(
    commands: TreeCommands, request: Mapping[str, Any], directory: Path
) -> PublishedFiles:
    """Store ``request``'s files and update the index.

    The request is written under ``directory``, which holds its downloaded
    files. Besides ``runs``, ``treeChecks`` and ``removedRunIds``, it holds
    ``stagedBundles`` (each with its ``hfCommitSha`` and ``stagedAt``),
    ``stagedBundleTreeChecks`` and ``removedStagedBundleIds``, the same for
    staged bundles, whose records are apart from the runs'.
    """

    request_path = directory / "publication.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    answer = _answer(
        commands, ["publish", str(request_path)], PUBLICATION_TIMEOUT_SECONDS
    )
    runs = answer.get("runs")
    if not isinstance(runs, dict):
        raise CalibrationTreeCommandError(
            "The staging run files publish reported no runs."
        )
    staged_bundles = answer.get("stagedBundles", {})
    if not isinstance(staged_bundles, dict):
        raise CalibrationTreeCommandError(
            "The staging run files publish reported no staged bundles."
        )
    return PublishedFiles(runs=runs, staged_bundles=staged_bundles)
