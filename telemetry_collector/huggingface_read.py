"""Read access to Hugging Face for the collector's worker jobs.

Only the collector's worker jobs read Hugging Face, for backfills, old
releases, back-building, the calibration tree handler's latest rule and Slack
release alerts; the API service never holds a Hugging Face credential. They read with one
purpose-specific, fine-grained read token, which Google Secret Manager holds
and Cloud Run mounts into each job that needs it as
``COLLECTOR_HF_READ_TOKEN``. The token is scoped to the datasets
in ``HUGGINGFACE_DATASETS`` that are not public (``token_scope()``).

Code that reads Hugging Face builds its reader with
``HuggingFaceReader.from_environment()`` when it starts, so a job without the
mount fails at once with a message naming the variable. The generic variables
that Hugging Face's own tools read are refused, so a job can never fall back
to a credential with a different scope.

The reader sends the token only to Hugging Face: it never follows an API
redirect or a file-list page to another host, and httpx drops the
``Authorization`` header when a download is redirected to another host.
``download_file`` follows a download's redirects itself and sends the token
only to Hugging Face's own host, never to the content host an LFS file is
served from. It streams the file to disk, so a file larger than
``read_file``'s limit is never held in memory.

A read Hugging Face answers with anything but HTTP 200 raises
``HuggingFaceReadError`` with the status and, for a 404, Hugging Face's
``X-Error-Code`` (``RepoNotFound``, ``RevisionNotFound``, ``EntryNotFound``),
so a reader can tell a missing file or folder from a missing repo or revision
(``is_missing_path``).
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Final
from urllib.parse import quote

import httpx

TOKEN_VARIABLE: Final = "COLLECTOR_HF_READ_TOKEN"
#: Read without being asked by huggingface_hub and other Hugging Face tools.
GENERIC_TOKEN_VARIABLES: Final = (
    "HF_TOKEN",
    "HUGGINGFACE_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
)
TOKEN_PREFIX: Final = "hf_"
HUGGINGFACE_ENDPOINT: Final = "https://huggingface.co"
REQUEST_TIMEOUT_SECONDS: Final = 30.0
#: Files read whole are records and manifests; anything larger is refused.
MAX_FILE_BYTES: Final = 64 * 1024 * 1024
#: How many redirects a download follows before it is refused.
MAX_DOWNLOAD_REDIRECTS: Final = 5
_DOWNLOAD_CHUNK_BYTES: Final = 1024 * 1024
_DATASET_NAME: Final = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")
_COMMIT: Final = re.compile(r"^[0-9a-f]{40}$")


class HuggingFaceReadConfigurationError(RuntimeError):
    """The collector's Hugging Face read token is missing or unusable.

    Messages name variables only, never a credential's value.
    """


@dataclass(frozen=True)
class HuggingFaceReadSettings:
    """The collector's Hugging Face read token, read once when a job starts."""

    token: str = field(repr=False)

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> HuggingFaceReadSettings:
        """Read the token, refusing a missing, malformed or generic one."""

        values = os.environ if environment is None else environment
        generic_variables = [
            name for name in GENERIC_TOKEN_VARIABLES if values.get(name, "").strip()
        ]
        if generic_variables:
            raise HuggingFaceReadConfigurationError(
                f"{', '.join(generic_variables)} must not be set: the collector "
                f"reads Hugging Face only with {TOKEN_VARIABLE}."
            )
        token = values.get(TOKEN_VARIABLE, "").strip()
        if not token:
            raise HuggingFaceReadConfigurationError(
                f"{TOKEN_VARIABLE} is required to read Hugging Face. Mount the "
                "collector's read token from Secret Manager into this job."
            )
        if (
            not token.startswith(TOKEN_PREFIX)
            or len(token) == len(TOKEN_PREFIX)
            or any(character.isspace() for character in token)
        ):
            raise HuggingFaceReadConfigurationError(
                f"{TOKEN_VARIABLE} is not a Hugging Face access token."
            )
        return cls(token=token)


# The datasets the collector reads ---------------------------------------------


class DatasetPurpose(StrEnum):
    """What a Hugging Face dataset holds for the collector."""

    #: Published release builds of one country's datasets.
    RELEASES = "releases"
    #: Builds staged before release, and their run files.
    STAGING = "staging"


@dataclass(frozen=True)
class HuggingFaceDataset:
    """One Hugging Face dataset the collector's worker jobs read."""

    name: str
    purpose: DatasetPurpose
    #: Public datasets are readable without the token, so it is not scoped to them.
    public: bool = False
    #: The daily check applies the releases.json rules to this dataset. It is
    #: set on each release repo that publishes builds side by side with
    #: releases.json and whose release manifests list their build's files in
    #: an ``artifacts`` map.
    checks_releases_record: bool = False


#: The calibration dashboard's registered countries, without its fixtures.
#: Adding a dataset here also means adding it to the token's scope.
HUGGINGFACE_DATASETS: Final[tuple[HuggingFaceDataset, ...]] = (
    HuggingFaceDataset(
        "policyengine/populace-us",
        DatasetPurpose.RELEASES,
        public=True,
        checks_releases_record=True,
    ),
    HuggingFaceDataset(
        "policyengine/populace-uk-private",
        DatasetPurpose.RELEASES,
        checks_releases_record=True,
    ),
    HuggingFaceDataset(
        "policyengine/populace-be-private",
        DatasetPurpose.RELEASES,
        checks_releases_record=True,
    ),
    # Its release manifests have no artifacts map, so the releases.json check
    # could not compare its builds' files, and stays off.
    HuggingFaceDataset(
        "policyengine/microcosm-nz", DatasetPurpose.RELEASES, public=True
    ),
    HuggingFaceDataset("policyengine/populace-us-staging", DatasetPurpose.STAGING),
    HuggingFaceDataset("policyengine/populace-uk-staging", DatasetPurpose.STAGING),
    HuggingFaceDataset("policyengine/populace-be-staging", DatasetPurpose.STAGING),
)


def token_scope() -> list[str]:
    """The datasets the read token must be allowed to read."""

    return [dataset.name for dataset in HUGGINGFACE_DATASETS if not dataset.public]


# Reading ----------------------------------------------------------------------


class HuggingFaceReadError(RuntimeError):
    """A read that Hugging Face did not answer with HTTP 200.

    ``status_code`` is ``None`` when Hugging Face could not be reached, and 200
    when it answered with something the reader could not use, or when the
    listing of a file to download already shows it is too large.
    ``error_code`` is Hugging Face's ``X-Error-Code`` header, when it sent one.
    """

    def __init__(
        self,
        dataset: str,
        status_code: int | None,
        message: str,
        *,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.dataset = dataset
        self.status_code = status_code
        self.error_code = error_code


#: Hugging Face's ``X-Error-Code`` values for a 404 about the repo or the
#: revision, rather than the file or folder asked for.
MISSING_REPO_OR_REVISION: Final = frozenset({"RepoNotFound", "RevisionNotFound"})


def is_missing_path(error: HuggingFaceReadError) -> bool:
    """Whether ``error`` says the file or folder asked for is not at its revision.

    That is a 404 without ``RepoNotFound`` or ``RevisionNotFound``. A 404 with
    either says the repo or the revision could not be found, and, like any
    other failed read, is not a missing path.
    """

    return error.status_code == 404 and error.error_code not in MISSING_REPO_OR_REVISION


@dataclass(frozen=True)
class DatasetFile:
    """One file in a dataset's file list."""

    path: str
    size: int
    #: The git blob ID Hugging Face reports as the file's ``oid``.
    blob_id: str
    #: For a file stored with LFS, the SHA-256 of its content.
    lfs_sha256: str | None


@dataclass(frozen=True)
class DownloadedFile:
    """A file ``download_file`` wrote to disk and checked against its listing."""

    path: Path
    size: int
    sha256: str


@dataclass(frozen=True)
class LastCommit:
    """The newest commit that changed a file or folder, as a listing gives it."""

    commit: str
    #: Hugging Face's ISO 8601 time of the commit, such as
    #: ``2026-10-23T00:42:24.000Z``.
    date: str


def _check_dataset_name(dataset: str) -> None:
    if not _DATASET_NAME.fullmatch(dataset):
        raise ValueError("A Hugging Face dataset name is owner/name.")


class HuggingFaceReader:
    """Reads datasets from Hugging Face with the collector's read token."""

    def __init__(
        self,
        settings: HuggingFaceReadSettings,
        *,
        client: httpx.Client | None = None,
        endpoint: str = HUGGINGFACE_ENDPOINT,
    ) -> None:
        self._settings = settings
        self._endpoint = httpx.URL(endpoint.rstrip("/"))
        self._client = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)
        self._owns_client = client is None

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str] | None = None,
        *,
        client: httpx.Client | None = None,
    ) -> HuggingFaceReader:
        """A reader with the token from ``COLLECTOR_HF_READ_TOKEN``."""

        return cls(HuggingFaceReadSettings.from_environment(environment), client=client)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> HuggingFaceReader:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def dataset_info(self, dataset: str) -> dict[str, Any]:
        """The dataset's information at ``main``."""

        _check_dataset_name(dataset)
        response = self._get(
            dataset, self._url(f"/api/datasets/{dataset}"), "dataset information"
        )
        information = _json(dataset, response, "dataset information")
        if not isinstance(information, dict):
            raise _unusable(dataset, "dataset information")
        return information

    def head_commit(self, dataset: str) -> str:
        """The commit ``main`` points at, to pin later reads to one state."""

        commit = self.dataset_info(dataset).get("sha")
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise _unusable(dataset, "dataset information")
        return commit

    def list_files(self, dataset: str, revision: str) -> list[DatasetFile]:
        """Every file in the dataset at ``revision``, read page by page."""

        _check_dataset_name(dataset)
        url = self._url(f"/api/datasets/{dataset}/tree/{quote(revision, safe='')}")
        return [
            _dataset_file(dataset, entry)
            for entry in self._list_entries(
                dataset, url, "file list", {"recursive": "true"}
            )
            if entry.get("type") != "directory"
        ]

    def list_folder(
        self, dataset: str, folder: str, revision: str
    ) -> list[DatasetFile]:
        """The files directly inside ``folder`` at ``revision``, without subfolders."""

        _check_dataset_name(dataset)
        url = self._url(
            f"/api/datasets/{dataset}/tree/{quote(revision, safe='')}/"
            f"{quote(folder, safe='/')}"
        )
        return [
            _dataset_file(dataset, entry)
            for entry in self._list_entries(dataset, url, "folder list", {})
            if entry.get("type") != "directory"
        ]

    def last_commits(
        self, dataset: str, folder: str, revision: str
    ) -> dict[str, LastCommit]:
        """The last commit of each file and folder directly inside ``folder``.

        Hugging Face's listing with ``expand=true`` gives each entry's
        ``lastCommit`` at ``revision``: the newest commit that changed it. An
        entry listed without one is left out, and one with an unusable one is
        an error.
        """

        _check_dataset_name(dataset)
        url = self._url(
            f"/api/datasets/{dataset}/tree/{quote(revision, safe='')}/"
            f"{quote(folder, safe='/')}"
        )
        commits: dict[str, LastCommit] = {}
        for entry in self._list_entries(
            dataset, url, "folder list", {"expand": "true"}
        ):
            last_commit = entry.get("lastCommit")
            if last_commit is None:
                continue
            path = entry.get("path")
            commit = last_commit.get("id") if isinstance(last_commit, dict) else None
            date = last_commit.get("date") if isinstance(last_commit, dict) else None
            if (
                not isinstance(path, str)
                or not isinstance(commit, str)
                or not _COMMIT.fullmatch(commit)
                or not isinstance(date, str)
            ):
                raise _unusable(dataset, "folder list")
            commits[path] = LastCommit(commit=commit, date=date)
        return commits

    def _list_entries(
        self,
        dataset: str,
        url: httpx.URL,
        description: str,
        parameters: dict[str, str],
    ) -> Iterator[dict[str, Any]]:
        """Each entry of a listing, read page by page on Hugging Face's host."""

        page_url: httpx.URL | None = url
        page_parameters: dict[str, str] | None = parameters or None
        while page_url is not None:
            response = self._get(dataset, page_url, description, page_parameters)
            entries = _json(dataset, response, description)
            if not isinstance(entries, list):
                raise _unusable(dataset, description)
            yield from (entry for entry in entries if isinstance(entry, dict))
            next_page = response.links.get("next", {}).get("url")
            page_url = None
            if next_page:
                page_url = httpx.URL(next_page)
                if not self._is_hugging_face(page_url):
                    raise HuggingFaceReadError(
                        dataset,
                        response.status_code,
                        f"The {description} of {dataset} continues outside Hugging "
                        "Face; the reader does not follow it.",
                    )
            # The next page's address carries its own query.
            page_parameters = None

    def read_file(self, dataset: str, path: str, revision: str) -> bytes:
        """One file's bytes at ``revision``, up to ``MAX_FILE_BYTES``."""

        _check_dataset_name(dataset)
        url = self._url(
            f"/datasets/{dataset}/resolve/{quote(revision, safe='')}/"
            f"{quote(path, safe='/')}"
        )
        try:
            with self._client.stream(
                "GET", url, headers=self._authorization(), follow_redirects=True
            ) as response:
                if response.status_code != 200:
                    raise _status_error(dataset, response, f"file {path}")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_FILE_BYTES:
                        raise HuggingFaceReadError(
                            dataset,
                            response.status_code,
                            f"{path} in {dataset} is larger than "
                            f"{MAX_FILE_BYTES} bytes.",
                        )
        except httpx.HTTPError as error:
            raise _unreachable(dataset, f"file {path}") from error
        return bytes(content)

    def download_file(
        self,
        dataset: str,
        listed: DatasetFile,
        revision: str,
        destination: Path,
        *,
        max_bytes: int,
    ) -> DownloadedFile:
        """Stream ``listed`` at ``revision`` to ``destination`` and check it.

        A file listed as larger than ``max_bytes`` is refused before it is
        requested. The download must have the listed size, and the listed
        SHA-256 for a file stored with LFS or the listed git blob ID
        otherwise; one that differs, or that runs past its listed size, is
        refused, and ``destination`` is removed. Redirects are followed here,
        and the token goes only to Hugging Face's own host.
        """

        _check_dataset_name(dataset)
        description = f"file {listed.path}"
        if listed.size > max_bytes:
            raise HuggingFaceReadError(
                dataset,
                200,
                f"{listed.path} in {dataset} is larger than {max_bytes} bytes.",
            )
        url = self._url(
            f"/datasets/{dataset}/resolve/{quote(revision, safe='')}/"
            f"{quote(listed.path, safe='/')}"
        )
        try:
            downloaded = self._download(dataset, url, listed, destination, description)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        return downloaded

    def _download(
        self,
        dataset: str,
        url: httpx.URL,
        listed: DatasetFile,
        destination: Path,
        description: str,
    ) -> DownloadedFile:
        for _ in range(MAX_DOWNLOAD_REDIRECTS + 1):
            # The token goes only to Hugging Face's own host.
            headers = self._authorization() if self._is_hugging_face(url) else {}
            try:
                with self._client.stream(
                    "GET", url, headers=headers, follow_redirects=False
                ) as response:
                    if response.is_redirect:
                        url = response.url.join(response.headers["Location"])
                        continue
                    if response.status_code != 200:
                        raise _status_error(dataset, response, description)
                    return _write_checked(dataset, response, listed, destination)
            except httpx.HTTPError as error:
                raise _unreachable(dataset, description) from error
        raise HuggingFaceReadError(
            dataset,
            None,
            f"The download of {listed.path} from {dataset} was redirected more "
            f"than {MAX_DOWNLOAD_REDIRECTS} times.",
        )

    # Requests -------------------------------------------------------------

    def _url(self, path: str) -> httpx.URL:
        return self._endpoint.copy_with(raw_path=path.encode())

    def _is_hugging_face(self, url: httpx.URL) -> bool:
        return (url.scheme, url.host, url.port) == (
            self._endpoint.scheme,
            self._endpoint.host,
            self._endpoint.port,
        )

    def _authorization(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._settings.token}"}

    def _get(
        self,
        dataset: str,
        url: httpx.URL,
        description: str,
        parameters: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            response = self._client.get(
                url,
                params=parameters,
                headers=self._authorization(),
                follow_redirects=False,
            )
        except httpx.HTTPError as error:
            raise _unreachable(dataset, description) from error
        if response.status_code != 200:
            raise _status_error(dataset, response, description)
        return response


def _write_checked(
    dataset: str,
    response: httpx.Response,
    listed: DatasetFile,
    destination: Path,
) -> DownloadedFile:
    """Write the answer's bytes to ``destination``, checking them against ``listed``."""

    content_sha256 = hashlib.sha256()
    # Git hashes a blob's header, which holds its size, and then its bytes.
    blob_sha1 = hashlib.sha1(f"blob {listed.size}\0".encode(), usedforsecurity=False)
    written = 0
    differs = HuggingFaceReadError(
        dataset,
        200,
        f"{listed.path} in {dataset} as downloaded differs from its listing.",
    )
    with destination.open("wb") as output:
        for chunk in response.iter_bytes(_DOWNLOAD_CHUNK_BYTES):
            written += len(chunk)
            if written > listed.size:
                raise differs
            content_sha256.update(chunk)
            blob_sha1.update(chunk)
            output.write(chunk)
    if written != listed.size:
        raise differs
    if listed.lfs_sha256 is not None:
        matches = content_sha256.hexdigest() == listed.lfs_sha256
    else:
        matches = blob_sha1.hexdigest() == listed.blob_id
    if not matches:
        raise differs
    return DownloadedFile(
        path=destination, size=written, sha256=content_sha256.hexdigest()
    )


def _status_error(
    dataset: str, response: httpx.Response, description: str
) -> HuggingFaceReadError:
    status_code = response.status_code
    return HuggingFaceReadError(
        dataset,
        status_code,
        f"Hugging Face answered HTTP {status_code} for the {description} of {dataset}.",
        error_code=response.headers.get("X-Error-Code"),
    )


def _unreachable(dataset: str, description: str) -> HuggingFaceReadError:
    return HuggingFaceReadError(
        dataset,
        None,
        f"Hugging Face could not be reached for the {description} of {dataset}.",
    )


def _unusable(dataset: str, description: str) -> HuggingFaceReadError:
    return HuggingFaceReadError(
        dataset,
        200,
        f"Hugging Face returned an unusable {description} for {dataset}.",
    )


def _json(dataset: str, response: httpx.Response, description: str) -> Any:
    try:
        return response.json()
    except ValueError:
        raise _unusable(dataset, description) from None


def _dataset_file(dataset: str, entry: dict[str, Any]) -> DatasetFile:
    path = entry.get("path")
    size = entry.get("size")
    blob_id = entry.get("oid")
    lfs = entry.get("lfs")
    lfs_sha256 = lfs.get("oid") if isinstance(lfs, dict) else None
    if (
        not isinstance(path, str)
        or not path
        or isinstance(size, bool)
        or not isinstance(size, int)
        or not isinstance(blob_id, str)
        or (
            lfs is not None
            and not (isinstance(lfs_sha256, str) and _SHA256.fullmatch(lfs_sha256))
        )
    ):
        raise _unusable(dataset, "file list")
    return DatasetFile(path=path, size=size, blob_id=blob_id, lfs_sha256=lfs_sha256)
