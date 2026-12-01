"""Slack release alerts: what one update of a release repo's ``main`` changed
in its ``releases.json``.

The dashboard's Hugging Face webhook asks for them with
``POST /v1/release-alerts`` (``telemetry_collector.release_alert_requests``),
which queues one Cloud Task per country and commit pair. The task runs the
worker job with its arguments overridden to ``uv run --no-sync python -m
telemetry_collector.operations post-release-alerts --country <cc>
[--old-commit <sha>] --new-commit <sha>``, which calls
``post_release_alerts``. It runs in the worker job because only worker jobs
hold the collector's Hugging Face read token.

``post_release_alerts`` reads ``releases.json`` at both commits, works out the
alerts and posts each one to the country's Slack incoming webhook, in order.
It does what the dashboard's webhook did before (calibration-diagnostics,
``frontend/lib/microcosm/release-record-alerts.ts`` and
``frontend/lib/slack.ts``), with the same text and blocks:

- No record at the new commit: no alerts. No record at the old commit (or no
  old commit): one summary, since the update created ``releases.json``.
- Otherwise, in this order: each newly listed build, saying whether it became
  current; each other change of a release's current build; each build newly
  marked withdrawn. Releases and builds are in name order.
- Changes that post nothing are listed in the result: the record's removal, a
  change of default release and a build no longer withdrawn.

Hugging Face's 404 for the file is "no record" unless it names a missing
repo or revision (``is_missing_path``). A read
that may pass (no answer, HTTP 5xx or 429) raises
``ReleaseRecordReadRetryError``, so the execution fails and Cloud Run runs it
again; a lasting failure on either side (any other refused read, or a record
the rules in ``telemetry_collector.releases_record`` refuse) decides instead,
and the result says ``record_unavailable`` with nothing posted. Both reads
come before the first post, and a Slack failure is recorded in the result and
never fails the execution, so a repeated execution never posts an alert
twice. A repeated request for the same commits is answered from the Cloud
Task's name. Each update gets its own execution, and executions run side by
side, so the alerts of two updates a few seconds apart can be posted in either
order.

The webhooks come from ``COLLECTOR_SLACK_RELEASE_WEBHOOKS``, which the deploy
mounts into the worker job from a Secret Manager secret: a JSON object from
country code to that country's incoming-webhook address. A country it leaves
out gets no alerts, and its records are never read. A webhook address lets
anyone who holds it post to its channel, so no message, log or result names
one.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Final, Literal, Protocol, assert_never

import httpx

from telemetry_collector.calibration_trees import RELEASE_REPOS
from telemetry_collector.huggingface_read import HuggingFaceReadError, is_missing_path
from telemetry_collector.releases_record import (
    RELEASES_RECORD_PATH,
    RecordedBuild,
    ReleasesRecord,
    ReleasesRecordRefusedError,
    parse_releases_record,
)
from telemetry_collector.submissions import GIT_COMMIT_PATTERN

#: The operations command the task runs, and the module that runs it.
COMMAND: Final = "post-release-alerts"
OPERATIONS_MODULE: Final = "telemetry_collector.operations"
#: The worker job's setting: each country's Slack incoming-webhook address.
WEBHOOKS_SETTING: Final = "COLLECTOR_SLACK_RELEASE_WEBHOOKS"
#: Every Slack incoming-webhook address starts with this.
SLACK_WEBHOOK_PREFIX: Final = "https://hooks.slack.com/services/"
#: The public dashboard page every alert links to, as the dashboard's did.
DASHBOARD_URL: Final = "https://microcosm.institute/calibration/dashboard/microcosm"
SLACK_TIMEOUT_SECONDS: Final = 15.0
#: Slack's limits on a message: a section's text holds 1 to 3,000
#: characters, and a message holds at most 50 blocks.
SECTION_TEXT_LIMIT: Final = 3000
BLOCK_LIMIT: Final = 50
#: How much of Slack's answer to a refused post the result keeps.
SLACK_ANSWER_CHARACTERS: Final = 200
_COMMIT: Final = re.compile(GIT_COMMIT_PATTERN)

Outcome = Literal["compared", "no_channel", "record_unavailable", "read_failed"]


# The task and its arguments ------------------------------------------------------


def _check_request(country: str, old_commit: str | None, new_commit: str) -> None:
    if country not in RELEASE_REPOS:
        raise ValueError("The country is not one the collector lists.")
    for commit in (old_commit, new_commit):
        if commit is not None and _COMMIT.fullmatch(commit) is None:
            raise ValueError("A commit must be 40 lowercase hexadecimal digits.")


def task_id(country: str, old_commit: str | None, new_commit: str) -> str:
    """The Cloud Task ID of one update's alerts: ``none`` stands for no
    earlier commit."""

    _check_request(country, old_commit, new_commit)
    return f"release-alerts-{country}-{old_commit or 'none'}-{new_commit}"


def command_arguments(
    country: str, old_commit: str | None, new_commit: str
) -> list[str]:
    """The worker job's arguments that post one update's alerts. Raises
    ``ValueError`` for a country or commit the command would refuse."""

    _check_request(country, old_commit, new_commit)
    earlier = [] if old_commit is None else ["--old-commit", old_commit]
    return [
        "run",
        "--no-sync",
        "python",
        "-m",
        OPERATIONS_MODULE,
        COMMAND,
        "--country",
        country,
        *earlier,
        "--new-commit",
        new_commit,
    ]


# The alerts ------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishedAlert:
    """A newly listed build."""

    release: str
    build: str
    published_at: str
    #: The build became its release's current build in this update.
    became_current: bool
    #: The release's current build after the update.
    current_build: str | None

    def describe(self) -> str:
        return f"published {self.release}/{self.build}"


@dataclass(frozen=True)
class CurrentChangedAlert:
    """Another change of a release's current build."""

    release: str
    from_build: str | None
    to_build: str | None

    def describe(self) -> str:
        return (
            f"current {self.release}: {_or_none(self.from_build)} to "
            f"{_or_none(self.to_build)}"
        )


@dataclass(frozen=True)
class WithdrawnAlert:
    """A build newly marked withdrawn."""

    release: str
    build: str

    def describe(self) -> str:
        return f"withdrawn {self.release}/{self.build}"


@dataclass(frozen=True)
class RecordCreatedAlert:
    """The update created ``releases.json``: one summary of what it lists."""

    build_count: int
    #: Each release and its current build, in name order.
    releases: tuple[tuple[str, str | None], ...]

    def describe(self) -> str:
        return f"created {RELEASES_RECORD_PATH}"


type ReleaseRecordAlert = (
    PublishedAlert | CurrentChangedAlert | WithdrawnAlert | RecordCreatedAlert
)


def _or_none(build: str | None) -> str:
    return "none" if build is None else build


def _builds_by_release(record: ReleasesRecord) -> dict[str, dict[str, RecordedBuild]]:
    """Each listed release's builds by name, releases with no builds included."""

    releases: dict[str, dict[str, RecordedBuild]] = {
        release: {} for release in record.current_builds
    }
    for build in record.builds:
        releases[build.release][build.build] = build
    return releases


def release_record_alerts(
    before: ReleasesRecord | None, after: ReleasesRecord | None
) -> list[ReleaseRecordAlert]:
    """The alerts for one update of a release repo's ``main``.

    Safe identifiers are ASCII, so Python's name order is the dashboard's.
    """

    if after is None:
        return []
    after_releases = _builds_by_release(after)
    release_names = sorted(after_releases)
    if before is None:
        return [
            RecordCreatedAlert(
                build_count=len(after.builds),
                releases=tuple(
                    (release, after.current_builds[release])
                    for release in release_names
                ),
            )
        ]

    before_releases = _builds_by_release(before)
    published: list[ReleaseRecordAlert] = []
    current_changes: list[ReleaseRecordAlert] = []
    withdrawals: list[ReleaseRecordAlert] = []
    for release in release_names:
        builds = after_releases[release]
        current = after.current_builds[release]
        earlier = before_releases.get(release)
        earlier_current = None if earlier is None else before.current_builds[release]
        new_builds = sorted(
            build for build in builds if earlier is None or build not in earlier
        )
        for build in new_builds:
            published.append(
                PublishedAlert(
                    release=release,
                    build=build,
                    published_at=builds[build].published_at,
                    became_current=current == build and earlier_current != build,
                    current_build=current,
                )
            )
        # A new build that became current is announced once, as published.
        if current != earlier_current and current not in new_builds:
            current_changes.append(
                CurrentChangedAlert(
                    release=release, from_build=earlier_current, to_build=current
                )
            )
        for build in sorted(builds):
            was_withdrawn = (
                earlier[build].withdrawn
                if earlier is not None and build in earlier
                else None
            )
            if builds[build].withdrawn and was_withdrawn is False:
                withdrawals.append(WithdrawnAlert(release=release, build=build))
    return [*published, *current_changes, *withdrawals]


def unannounced_record_changes(
    before: ReleasesRecord | None, after: ReleasesRecord | None
) -> list[dict[str, str | None]]:
    """Changes that post no alert but should not pass unnoticed: the record's
    removal, a change of default release and a build no longer withdrawn."""

    if before is None:
        return []
    if after is None:
        return [{"kind": "removed"}]
    changes: list[dict[str, str | None]] = []
    if before.default != after.default:
        changes.append(
            {"kind": "default_changed", "from": before.default, "to": after.default}
        )
    before_releases = _builds_by_release(before)
    after_releases = _builds_by_release(after)
    for release in sorted(after_releases):
        earlier = before_releases.get(release)
        if earlier is None:
            continue
        for build, recorded in sorted(after_releases[release].items()):
            if build in earlier and earlier[build].withdrawn and not recorded.withdrawn:
                changes.append(
                    {"kind": "unwithdrawn", "release": release, "build": build}
                )
    return changes


# The messages --------------------------------------------------------------------------


def slack_escape(value: str) -> str:
    """``value`` in Slack's formatted text, with ``&``, ``<`` and ``>``
    escaped, so it can never mention a channel or form a link."""

    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _context(repo: str, published_at: str | None = None) -> dict[str, Any]:
    """The line under every alert: the repo, the publication time when known,
    and the dashboard link."""

    parts = [
        slack_escape(repo),
        f"published {slack_escape(published_at)}" if published_at else "",
        f"<{DASHBOARD_URL}|calibration diagnostics>",
    ]
    return {
        "type": "context",
        "elements": [
            {"type": "mrkdwn", "text": " · ".join(part for part in parts if part)}
        ],
    }


def _line_sections(lines: Sequence[str], max_blocks: int) -> list[dict[str, Any]]:
    """Lines as section blocks within Slack's limits: as many whole lines per
    section as fit in 3,000 characters, no empty section, and at most
    ``max_blocks`` sections, the last one saying how many lines it leaves out."""

    sections: list[str] = []
    current = ""
    for line in lines:
        joined = f"{current}\n{line}" if current else line
        if len(joined) > SECTION_TEXT_LIMIT and current:
            sections.append(current)
            current = line
        else:
            current = joined
    if current:
        sections.append(current)
    if len(sections) > max_blocks:
        kept = sections[: max_blocks - 1]
        shown_lines = sum(len(text.split("\n")) for text in kept)
        kept.append(f"…and {len(lines) - shown_lines} more")
        return [_section(text) for text in kept]
    return [_section(text) for text in sections]


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def alert_payload(country: str, repo: str, alert: ReleaseRecordAlert) -> dict[str, Any]:
    """The Slack message for one alert: its sentence, which is also the
    notification text, and its blocks."""

    microcosm = f"Microcosm {country.upper()}"

    def name(build: str | None) -> str:
        return "none" if build is None else f"`{build}`"

    match alert:
        case PublishedAlert():
            if alert.became_current:
                outcome = "now current"
            elif alert.current_build is None:
                outcome = (
                    f"published, not current (`{alert.release}` has no current build)"
                )
            else:
                outcome = (
                    f"published, not current (current stays `{alert.current_build}`)"
                )
            text = f"New {microcosm} build `{alert.release}/{alert.build}`: {outcome}"
            return {
                "text": text,
                "blocks": [_section(text), _context(repo, alert.published_at)],
            }
        case CurrentChangedAlert():
            text = (
                f"{microcosm} `{alert.release}`: current build changed from "
                f"{name(alert.from_build)} to {name(alert.to_build)}"
            )
            return {"text": text, "blocks": [_section(text), _context(repo)]}
        case WithdrawnAlert():
            text = f"{microcosm} build `{alert.release}/{alert.build}` withdrawn"
            return {"text": text, "blocks": [_section(text), _context(repo)]}
        case RecordCreatedAlert():
            text = (
                f"{microcosm} now records its releases in `{RELEASES_RECORD_PATH}`: "
                f"{_plural(alert.build_count, 'build')} in "
                f"{_plural(len(alert.releases), 'release')}"
            )
            lines = [
                f"• `{release}`: no current build"
                if current_build is None
                else f"• `{release}`: current build `{current_build}`"
                for release, current_build in alert.releases
            ]
            # The sentence and the context take two of the message's blocks.
            return {
                "text": text,
                "blocks": [
                    _section(text),
                    *_line_sections(lines, BLOCK_LIMIT - 2),
                    _context(repo),
                ],
            }
        case _:
            assert_never(alert)


# The webhooks -------------------------------------------------------------------------


class ReleaseAlertSettingsError(RuntimeError):
    """``COLLECTOR_SLACK_RELEASE_WEBHOOKS`` is missing or malformed. Messages
    name the setting, never its value."""


@dataclass(frozen=True)
class SlackReleaseWebhooks:
    """Each country's Slack incoming-webhook address, from the worker job's
    setting. Its representation names no address."""

    by_country: Mapping[str, str] = field(repr=False)

    def webhook(self, country: str) -> str | None:
        """The country's address, or ``None`` when it has no channel."""

        return self.by_country.get(country)

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> SlackReleaseWebhooks:
        value = (os.environ if environment is None else environment).get(
            WEBHOOKS_SETTING, ""
        )
        if not value.strip():
            raise ReleaseAlertSettingsError(
                f"{WEBHOOKS_SETTING} is required when posting release alerts."
            )
        try:
            document = json.loads(value)
        except (ValueError, RecursionError):
            document = None
        if not isinstance(document, dict):
            raise ReleaseAlertSettingsError(
                f"{WEBHOOKS_SETTING} must be a JSON object from country code to "
                "Slack incoming-webhook address."
            )
        for country, address in document.items():
            if country not in RELEASE_REPOS:
                raise ReleaseAlertSettingsError(
                    f"{WEBHOOKS_SETTING} may only name the countries "
                    f"{', '.join(RELEASE_REPOS)}."
                )
            if not isinstance(address, str) or not address.startswith(
                SLACK_WEBHOOK_PREFIX
            ):
                raise ReleaseAlertSettingsError(
                    f"{WEBHOOKS_SETTING}'s entry for {country} is not a Slack "
                    f"incoming-webhook address ({SLACK_WEBHOOK_PREFIX}...)."
                )
        return cls(by_country=dict(document))


class SlackPostError(RuntimeError):
    """Slack did not accept a post. Messages never name the webhook."""


class SlackWebhookPoster:
    """Posts messages to Slack incoming webhooks; never follows a redirect."""

    def __init__(self, *, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=SLACK_TIMEOUT_SECONDS)
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> SlackWebhookPoster:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def post(self, webhook: str, payload: Mapping[str, Any]) -> None:
        """Post ``payload`` as JSON; ``SlackPostError`` unless Slack answers 2xx."""

        try:
            response = self._client.post(webhook, json=payload, follow_redirects=False)
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            # The error's own message may name the address.
            raise SlackPostError(
                f"Slack could not be reached ({type(error).__name__})."
            ) from None
        if not response.is_success:
            answer = response.text[:SLACK_ANSWER_CHARACTERS]
            raise SlackPostError(
                f"Slack answered HTTP {response.status_code}: {answer}"
            )


# The job ---------------------------------------------------------------------------------


class RecordReader(Protocol):
    """The part of ``HuggingFaceReader`` the job uses."""

    def read_file(self, dataset: str, path: str, revision: str) -> bytes: ...


class SlackPoster(Protocol):
    def post(self, webhook: str, payload: Mapping[str, Any]) -> None: ...


class ReleaseRecordReadRetryError(RuntimeError):
    """``releases.json`` could not be read at a commit, for a reason another
    attempt may get past. Nothing has been posted."""


@dataclass(frozen=True)
class ReleaseAlertsResult:
    """What one execution did, as the command prints it."""

    country: str
    old_commit: str | None
    new_commit: str
    outcome: Outcome
    #: Every alert the update gives, described as the dashboard logged them.
    alerts: tuple[str, ...] = ()
    posted: tuple[str, ...] = ()
    #: Each alert Slack did not accept, with Slack's answer.
    failed: tuple[dict[str, str], ...] = ()
    unannounced: tuple[dict[str, str | None], ...] = ()
    #: Why the records could not be compared.
    problem: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "country": self.country,
            "hf_repo": RELEASE_REPOS[self.country],
            "old_commit": self.old_commit,
            "new_commit": self.new_commit,
            "outcome": self.outcome,
            "alerts": list(self.alerts),
            "posted": list(self.posted),
            "failed": list(self.failed),
            "unannounced": list(self.unannounced),
            "problem": self.problem,
        }


def _read_record(
    reader: RecordReader, repo: str, commit: str | None
) -> ReleasesRecord | None:
    if commit is None:
        return None
    try:
        content = reader.read_file(repo, RELEASES_RECORD_PATH, commit)
    except HuggingFaceReadError as error:
        if is_missing_path(error):
            return None
        raise
    return parse_releases_record(content)


def _may_pass(failure: Exception) -> bool:
    """A read that Hugging Face did not answer, or answered 5xx or 429."""

    if not isinstance(failure, HuggingFaceReadError):
        return False
    status_code = failure.status_code
    return status_code is None or status_code >= 500 or status_code == 429


def post_release_alerts(
    *,
    country: str,
    old_commit: str | None,
    new_commit: str,
    reader: RecordReader,
    webhooks: SlackReleaseWebhooks,
    poster: SlackPoster,
) -> ReleaseAlertsResult:
    """Read ``releases.json`` at both commits and post each alert.

    Raises ``ReleaseRecordReadRetryError``, before anything is posted, when a
    read may pass and neither side failed for a lasting reason.
    """

    _check_request(country, old_commit, new_commit)
    webhook = webhooks.webhook(country)
    if webhook is None:
        return ReleaseAlertsResult(country, old_commit, new_commit, "no_channel")
    repo = RELEASE_REPOS[country]
    reads: list[ReleasesRecord | None | Exception] = []
    for commit in (old_commit, new_commit):
        try:
            reads.append(_read_record(reader, repo, commit))
        except (HuggingFaceReadError, ReleasesRecordRefusedError) as failure:
            reads.append(failure)
    failures = [read for read in reads if isinstance(read, Exception)]
    # A lasting failure on either side decides: another attempt cannot make
    # that side readable, so the update gets no alerts either way.
    lasting = next((failure for failure in failures if not _may_pass(failure)), None)
    if lasting is not None:
        return ReleaseAlertsResult(
            country, old_commit, new_commit, "record_unavailable", problem=str(lasting)
        )
    if failures:
        raise ReleaseRecordReadRetryError(
            " ".join(str(failure) for failure in failures)
        )
    before, after = reads
    assert not isinstance(before, Exception) and not isinstance(after, Exception)

    found = release_record_alerts(before, after)
    posted: list[str] = []
    failed: list[dict[str, str]] = []
    for alert in found:
        try:
            poster.post(webhook, alert_payload(country, repo, alert))
        except SlackPostError as error:
            failed.append({"alert": alert.describe(), "error": str(error)})
        else:
            posted.append(alert.describe())
    return ReleaseAlertsResult(
        country,
        old_commit,
        new_commit,
        "compared",
        alerts=tuple(alert.describe() for alert in found),
        posted=tuple(posted),
        failed=tuple(failed),
        unannounced=tuple(unannounced_record_changes(before, after)),
    )
