"""Slack release alerts: the collector posts what changed in a release repo's
``releases.json``.

The dashboard's Hugging Face webhook asks for them with
``POST /v1/release-alerts``, naming the country, its release repo and the
commits ``main`` moved between. The collector checks the caller as it does
for calibration tree builds and queues one Cloud Task per commit pair, which
runs the worker job's ``post-release-alerts`` command at once. The command
reads ``releases.json`` at both commits, works out the alerts as the
dashboard did (``frontend/lib/microcosm/release-record-alerts.ts``), and posts
each to the country's Slack incoming webhook with the dashboard's text and
blocks (``frontend/lib/slack.ts``). The alert tests below are the dashboard's
own, with the same synthetic values.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

import httpx
import pytest

from telemetry_collector.huggingface_read import (
    HuggingFaceReader,
    HuggingFaceReadError,
    HuggingFaceReadSettings,
)
from telemetry_collector.releases_record import ReleasesRecord, parse_releases_record
from tests.huggingface_fakes import FakeHuggingFace
from tests.test_calibration_tree_build_api import (
    REQUESTED_AT,
    BuildCollector,
    build_collector,
    caller_token,
)
from tests.vercel_oidc_fakes import DASHBOARD_PROJECT_ID, OTHER_PROJECT_ID

ALERTS_MODULE = "telemetry_collector.release_alerts"
ALERTS_PATH = "/v1/release-alerts"
WEBHOOKS_SETTING = "COLLECTOR_SLACK_RELEASE_WEBHOOKS"
READ_TOKEN = "hf_release_alert_read_token"
DASHBOARD_LINK = (
    "<https://microcosm.institute/calibration/dashboard/microcosm"
    "|calibration diagnostics>"
)

# The dashboard's synthetic releases and builds.
NATIONAL = "microcosm-uk-2024-25-national"
DENSE = "microcosm-uk-2024-25-dense"
OLDER = "uk-frs-calibration-attempt-20261014T214443Z-d12ff9b3"
CURRENT = "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71"
NEWEST = "uk-frs-calibration-attempt-20261104T101500Z-0e0e0e0e"
DENSE_BUILD = "uk-local-candidate-f100-s42-20261104T000432Z-ee5c2dbe"
PUBLISHED_AT = "2026-11-04T10:15:00+00:00"
REPO = "example/uk-release"

UK_REPO = "policyengine/populace-uk-private"
US_REPO = "policyengine/populace-us"
OLD_COMMIT = "1" * 40
NEW_COMMIT = "2" * 40
UK_WEBHOOK = "https://hooks.slack.com/services/T0000/B0000/uk-placeholder"
US_WEBHOOK = "https://hooks.slack.com/services/T0000/B0000/us-placeholder"
OPERATIONS_PREFIX = [
    "run",
    "--no-sync",
    "python",
    "-m",
    "telemetry_collector.operations",
]


def alerts() -> ModuleType:
    if importlib.util.find_spec(ALERTS_MODULE) is None:
        pytest.fail(f"{ALERTS_MODULE} does not exist yet.")
    return importlib.import_module(ALERTS_MODULE)


# Records ----------------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseShape:
    role: str
    current: str | None
    #: Each build's name and whether it is withdrawn.
    builds: Mapping[str, bool]


def record_document(
    releases: Mapping[str, ReleaseShape], default_release: str | None = NATIONAL
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "default": default_release,
        "releases": {
            release: {
                "role": shape.role,
                "current": shape.current,
                "builds": {
                    build: {"published_at": PUBLISHED_AT, "withdrawn": withdrawn}
                    for build, withdrawn in shape.builds.items()
                },
            }
            for release, shape in releases.items()
        },
    }


def record_bytes(
    releases: Mapping[str, ReleaseShape], default_release: str | None = NATIONAL
) -> bytes:
    return json.dumps(record_document(releases, default_release)).encode()


def record(
    releases: Mapping[str, ReleaseShape], default_release: str | None = NATIONAL
) -> ReleasesRecord:
    return parse_releases_record(record_bytes(releases, default_release))


def national(
    current: str | None, builds: Mapping[str, bool]
) -> dict[str, ReleaseShape]:
    return {NATIONAL: ReleaseShape("national", current, builds)}


def dense(current: str | None) -> dict[str, ReleaseShape]:
    return {DENSE: ReleaseShape("local_area", current, {DENSE_BUILD: False})}


def texts(found: list[Any]) -> list[str]:
    return [alerts().alert_payload("uk", REPO, alert)["text"] for alert in found]


def section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def section_texts(blocks: list[dict[str, Any]]) -> list[str]:
    return [block["text"]["text"] for block in blocks if block["type"] == "section"]


# Which changes are announced, and how -----------------------------------------


def test_several_changes_in_one_update_are_announced_in_order() -> None:
    before = record(national(OLDER, {OLDER: False, CURRENT: False}))
    after = record(
        {
            **national(CURRENT, {OLDER: True, CURRENT: False, NEWEST: False}),
            **dense(DENSE_BUILD),
        }
    )

    # New builds, then current changes, then withdrawals; releases and builds
    # in name order.
    assert texts(alerts().release_record_alerts(before, after)) == [
        f"New Microcosm UK build `{DENSE}/{DENSE_BUILD}`: now current",
        f"New Microcosm UK build `{NATIONAL}/{NEWEST}`: published, not current "
        f"(current stays `{CURRENT}`)",
        f"Microcosm UK `{NATIONAL}`: current build changed from `{OLDER}` to "
        f"`{CURRENT}`",
        f"Microcosm UK build `{NATIONAL}/{OLDER}` withdrawn",
    ]


def test_a_new_release_s_first_build_is_announced_as_a_newly_published_build() -> None:
    before = record(national(CURRENT, {CURRENT: False}))
    after = record({**national(CURRENT, {CURRENT: False}), **dense(None)})

    assert texts(alerts().release_record_alerts(before, after)) == [
        f"New Microcosm UK build `{DENSE}/{DENSE_BUILD}`: published, not current "
        f"(`{DENSE}` has no current build)",
    ]


def test_a_release_s_first_current_build_is_announced_as_a_change_from_none() -> None:
    before = record(dense(None), default_release=None)
    after = record(dense(DENSE_BUILD), default_release=None)

    assert texts(alerts().release_record_alerts(before, after)) == [
        f"Microcosm UK `{DENSE}`: current build changed from none to `{DENSE_BUILD}`",
    ]


def test_an_unchanged_record_and_an_absent_one_give_no_alerts() -> None:
    unchanged = record(national(CURRENT, {CURRENT: False}))

    assert alerts().release_record_alerts(unchanged, unchanged) == []
    assert alerts().release_record_alerts(None, None) == []
    assert alerts().release_record_alerts(unchanged, None) == []


def test_a_created_record_is_announced_once_with_each_release_s_current_build() -> None:
    after = record({**national(CURRENT, {OLDER: False, CURRENT: False}), **dense(None)})

    found = alerts().release_record_alerts(None, after)

    assert len(found) == 1
    assert alerts().alert_payload("uk", REPO, found[0]) == {
        "text": (
            "Microcosm UK now records its releases in `releases.json`: "
            "3 builds in 2 releases"
        ),
        "blocks": [
            section(
                "Microcosm UK now records its releases in `releases.json`: "
                "3 builds in 2 releases"
            ),
            section(
                f"• `{DENSE}`: no current build\n"
                f"• `{NATIONAL}`: current build `{CURRENT}`"
            ),
            context(f"{REPO} · {DASHBOARD_LINK}"),
        ],
    }


def test_each_alert_has_the_dashboard_s_blocks() -> None:
    before = record(national(OLDER, {OLDER: False, CURRENT: False}))
    after = record(national(NEWEST, {OLDER: False, CURRENT: True, NEWEST: False}))

    found = alerts().release_record_alerts(before, after)

    published = f"New Microcosm UK build `{NATIONAL}/{NEWEST}`: now current"
    withdrawn = f"Microcosm UK build `{NATIONAL}/{CURRENT}` withdrawn"
    assert [alerts().alert_payload("uk", REPO, alert) for alert in found] == [
        {
            "text": published,
            "blocks": [
                section(published),
                context(f"{REPO} · published {PUBLISHED_AT} · {DASHBOARD_LINK}"),
            ],
        },
        {
            "text": withdrawn,
            "blocks": [section(withdrawn), context(f"{REPO} · {DASHBOARD_LINK}")],
        },
    ]
    changed = alerts().release_record_alerts(
        record(national(OLDER, {OLDER: False, CURRENT: False})),
        record(national(CURRENT, {OLDER: False, CURRENT: False})),
    )
    sentence = (
        f"Microcosm UK `{NATIONAL}`: current build changed from `{OLDER}` to "
        f"`{CURRENT}`"
    )
    assert [alerts().alert_payload("uk", REPO, alert) for alert in changed] == [
        {
            "text": sentence,
            "blocks": [section(sentence), context(f"{REPO} · {DASHBOARD_LINK}")],
        }
    ]


def test_a_current_build_removed_from_its_release_is_a_change_to_none() -> None:
    before = record(national(CURRENT, {CURRENT: False}))
    after = record(national(None, {CURRENT: False}))

    assert texts(alerts().release_record_alerts(before, after)) == [
        f"Microcosm UK `{NATIONAL}`: current build changed from `{CURRENT}` to none",
    ]


def test_the_summary_of_a_record_created_with_no_releases_has_no_empty_section() -> (
    None
):
    payload = alerts().alert_payload(
        "uk", REPO, alerts().RecordCreatedAlert(build_count=0, releases=())
    )

    assert payload["text"] == (
        "Microcosm UK now records its releases in `releases.json`: 0 builds in 0 releases"
    )
    for text in section_texts(payload["blocks"]):
        assert text


def test_a_long_summary_stays_within_slack_s_limits_and_names_every_release() -> None:
    releases = tuple(
        (
            f"microcosm-uk-2024-25-local-k{index + 1:03d}",
            f"uk-local-candidate-f100-s42-20261104T{index:06d}Z-ee5c2dbe",
        )
        for index in range(60)
    )

    payload = alerts().alert_payload(
        "uk", REPO, alerts().RecordCreatedAlert(build_count=60, releases=releases)
    )

    sections = section_texts(payload["blocks"])
    assert len(payload["blocks"]) <= 50
    for text in sections:
        assert 0 < len(text) <= 3000
    listed = "\n".join(sections)
    for release, current_build in releases:
        assert f"`{release}`: current build `{current_build}`" in listed


def test_a_summary_too_long_for_50_blocks_says_how_many_releases_it_leaves_out() -> (
    None
):
    releases = tuple(
        (
            f"microcosm-uk-2024-25-local-k{index + 1:04d}",
            f"uk-local-candidate-f100-s42-20261104T{index:06d}Z-ee5c2dbe",
        )
        for index in range(2000)
    )

    payload = alerts().alert_payload(
        "uk", REPO, alerts().RecordCreatedAlert(build_count=2000, releases=releases)
    )

    sections = section_texts(payload["blocks"])
    assert len(payload["blocks"]) <= 50
    for text in sections:
        assert len(text) <= 3000
    last = sections[-1]
    assert last.startswith("…and ") and last.endswith(" more")
    left_out = int(last.removeprefix("…and ").removesuffix(" more"))
    listed = len("\n".join(sections[1:-1]).split("\n"))
    assert listed + left_out == 2000


def test_a_publication_time_and_the_repo_are_escaped_for_slack() -> None:
    payload = alerts().alert_payload(
        "uk",
        "example/<!here>&repo",
        alerts().PublishedAlert(
            release=NATIONAL,
            build=NEWEST,
            published_at="<!channel> & <https://example.org|label>",
            became_current=True,
            current_build=NEWEST,
        ),
    )

    shown = json.dumps(payload["blocks"], ensure_ascii=False)
    assert (
        "example/&lt;!here&gt;&amp;repo · published &lt;!channel&gt; &amp; "
        "&lt;https://example.org|label&gt;"
    ) in shown
    assert "<!channel>" not in shown
    assert "<!here>" not in shown


def test_changes_that_post_no_alert_are_listed_for_the_log() -> None:
    before = record(
        {**national(CURRENT, {OLDER: True, CURRENT: False}), **dense(DENSE_BUILD)}
    )
    after = record(
        {**national(CURRENT, {OLDER: False, CURRENT: False}), **dense(DENSE_BUILD)},
        default_release=DENSE,
    )

    assert alerts().release_record_alerts(before, after) == []
    assert alerts().unannounced_record_changes(before, after) == [
        {"kind": "default_changed", "from": NATIONAL, "to": DENSE},
        {"kind": "unwithdrawn", "release": NATIONAL, "build": OLDER},
    ]
    assert alerts().unannounced_record_changes(before, None) == [{"kind": "removed"}]
    assert alerts().unannounced_record_changes(None, after) == []


# The webhook setting ------------------------------------------------------------


def test_the_setting_gives_each_listed_country_its_webhook() -> None:
    webhooks = alerts().SlackReleaseWebhooks.from_environment(
        {WEBHOOKS_SETTING: json.dumps({"us": US_WEBHOOK, "uk": UK_WEBHOOK})}
    )

    assert webhooks.webhook("us") == US_WEBHOOK
    assert webhooks.webhook("uk") == UK_WEBHOOK
    assert webhooks.webhook("be") is None
    assert US_WEBHOOK not in repr(webhooks)


def test_an_empty_object_gives_no_country_a_channel() -> None:
    webhooks = alerts().SlackReleaseWebhooks.from_environment({WEBHOOKS_SETTING: "{}"})

    assert [webhooks.webhook(country) for country in ("us", "uk", "be")] == [
        None,
        None,
        None,
    ]


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "not json",
        json.dumps([UK_WEBHOOK]),
        json.dumps({"fr": UK_WEBHOOK}),
        json.dumps({"uk": 7}),
        json.dumps({"uk": UK_WEBHOOK.replace("https://", "http://")}),
        json.dumps({"uk": "https://example.org/services/T0000/B0000/uk-placeholder"}),
    ],
    ids=[
        "unset",
        "blank",
        "not JSON",
        "not an object",
        "unknown country",
        "not a string",
        "not HTTPS",
        "not a Slack incoming webhook",
    ],
)
def test_a_missing_or_malformed_setting_is_refused_without_its_value(
    value: str | None,
) -> None:
    environment = {} if value is None else {WEBHOOKS_SETTING: value}

    with pytest.raises(RuntimeError) as refused:
        alerts().SlackReleaseWebhooks.from_environment(environment)

    message = str(refused.value)
    assert WEBHOOKS_SETTING in message
    assert "placeholder" not in message


# The job --------------------------------------------------------------------------


@dataclass
class SlackWebhooks:
    """Slack's incoming webhooks: records each post and answers it."""

    answers: dict[str, list[httpx.Response]] = field(default_factory=dict)
    posts: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.posts.append((str(request.url), json.loads(request.content)))
        queued = self.answers.get(str(request.url), [])
        return queued.pop(0) if queued else httpx.Response(200, text="ok")

    def poster(self) -> Any:
        return alerts().SlackWebhookPoster(
            client=httpx.Client(transport=httpx.MockTransport(self.handle))
        )


def uk_hugging_face(
    before: bytes | None, after: bytes | None, *, head_files: bytes | None = None
) -> FakeHuggingFace:
    hugging_face = FakeHuggingFace(token=READ_TOKEN)
    dataset = hugging_face.add_dataset(
        UK_REPO,
        {} if head_files is None else {"releases.json": head_files},
        head_commit="f" * 40,
    )
    dataset.revisions[OLD_COMMIT] = {} if before is None else {"releases.json": before}
    dataset.revisions[NEW_COMMIT] = {} if after is None else {"releases.json": after}
    return hugging_face


def reader_for(hugging_face: FakeHuggingFace) -> HuggingFaceReader:
    return HuggingFaceReader(
        HuggingFaceReadSettings(token=READ_TOKEN), client=hugging_face.client()
    )


def uk_webhooks() -> Any:
    return alerts().SlackReleaseWebhooks.from_environment(
        {WEBHOOKS_SETTING: json.dumps({"uk": UK_WEBHOOK})}
    )


def post_uk_alerts(
    reader: Any, slack: SlackWebhooks, *, old_commit: str | None = OLD_COMMIT
) -> Any:
    return alerts().post_release_alerts(
        country="uk",
        old_commit=old_commit,
        new_commit=NEW_COMMIT,
        reader=reader,
        webhooks=uk_webhooks(),
        poster=slack.poster(),
    )


def test_the_job_posts_each_change_between_the_two_commits_in_order() -> None:
    before = record_bytes(national(OLDER, {OLDER: False, CURRENT: False}))
    after = record_bytes(
        national(CURRENT, {OLDER: True, CURRENT: False, NEWEST: False})
    )
    hugging_face = uk_hugging_face(before, after)
    slack = SlackWebhooks()

    result = post_uk_alerts(reader_for(hugging_face), slack)

    expected = alerts().release_record_alerts(
        parse_releases_record(before), parse_releases_record(after)
    )
    assert slack.posts == [
        (UK_WEBHOOK, alerts().alert_payload("uk", UK_REPO, alert)) for alert in expected
    ]
    assert [request.headers["Content-Type"] for request in slack.requests] == [
        "application/json"
    ] * 3
    # The record is read at the two commits the request names, not at the head.
    assert sorted(hugging_face.downloaded_paths()) == ["releases.json", "releases.json"]
    resolved = {request.url.path.split("/")[5] for request in hugging_face.requests}
    assert resolved == {OLD_COMMIT, NEW_COMMIT}
    assert result.to_json() == {
        "country": "uk",
        "hf_repo": UK_REPO,
        "old_commit": OLD_COMMIT,
        "new_commit": NEW_COMMIT,
        "outcome": "compared",
        "alerts": [
            f"published {NATIONAL}/{NEWEST}",
            f"current {NATIONAL}: {OLDER} to {CURRENT}",
            f"withdrawn {NATIONAL}/{OLDER}",
        ],
        "posted": [
            f"published {NATIONAL}/{NEWEST}",
            f"current {NATIONAL}: {OLDER} to {CURRENT}",
            f"withdrawn {NATIONAL}/{OLDER}",
        ],
        "failed": [],
        "unannounced": [],
        "problem": None,
    }


def test_a_country_without_a_channel_reads_and_posts_nothing() -> None:
    hugging_face = uk_hugging_face(
        None, record_bytes(national(CURRENT, {CURRENT: False}))
    )
    slack = SlackWebhooks()

    result = alerts().post_release_alerts(
        country="uk",
        old_commit=OLD_COMMIT,
        new_commit=NEW_COMMIT,
        reader=reader_for(hugging_face),
        webhooks=alerts().SlackReleaseWebhooks.from_environment(
            {WEBHOOKS_SETTING: json.dumps({"us": US_WEBHOOK})}
        ),
        poster=slack.poster(),
    )

    assert result.to_json()["outcome"] == "no_channel"
    assert result.to_json()["alerts"] == []
    assert hugging_face.requests == []
    assert slack.posts == []


def test_main_created_without_an_earlier_commit_posts_the_record_s_summary() -> None:
    after = record_bytes(national(CURRENT, {CURRENT: False}))
    hugging_face = uk_hugging_face(None, after)
    slack = SlackWebhooks()

    result = post_uk_alerts(reader_for(hugging_face), slack, old_commit=None)

    assert [payload["text"] for _, payload in slack.posts] == [
        "Microcosm UK now records its releases in `releases.json`: 1 build in 1 release"
    ]
    assert result.to_json()["old_commit"] is None
    assert result.to_json()["alerts"] == ["created releases.json"]
    # Only the new commit is read.
    assert len(hugging_face.requests) == 1


def test_a_record_removed_by_the_update_posts_nothing_and_is_listed() -> None:
    before = record_bytes(national(CURRENT, {CURRENT: False}))
    hugging_face = uk_hugging_face(before, None)
    slack = SlackWebhooks()

    result = post_uk_alerts(reader_for(hugging_face), slack)

    assert slack.posts == []
    assert result.to_json()["outcome"] == "compared"
    assert result.to_json()["unannounced"] == [{"kind": "removed"}]


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_a_read_that_may_pass_fails_the_attempt_before_anything_is_posted(
    status_code: int,
) -> None:
    hugging_face = uk_hugging_face(
        record_bytes(national(OLDER, {OLDER: False})),
        record_bytes(national(OLDER, {OLDER: False, NEWEST: False})),
    )
    hugging_face.datasets[UK_REPO].forced_status = status_code
    slack = SlackWebhooks()

    with pytest.raises(alerts().ReleaseRecordReadRetryError) as failed:
        post_uk_alerts(reader_for(hugging_face), slack)

    assert READ_TOKEN not in str(failed.value)
    assert slack.posts == []


@dataclass
class RecordReads:
    """Answers each commit's read of releases.json as a test says."""

    answers: dict[str, bytes | HuggingFaceReadError]
    reads: list[tuple[str, str, str]] = field(default_factory=list)

    def read_file(self, dataset: str, path: str, revision: str) -> bytes:
        self.reads.append((dataset, path, revision))
        answer = self.answers[revision]
        if isinstance(answer, HuggingFaceReadError):
            raise answer
        return answer


def test_a_lasting_failure_on_either_side_decides_even_beside_one_that_may_pass() -> (
    None
):
    reads = RecordReads(
        {
            OLD_COMMIT: b'{"schema_version": 2}',
            NEW_COMMIT: HuggingFaceReadError(
                UK_REPO, 503, "Hugging Face answered 503."
            ),
        }
    )
    slack = SlackWebhooks()

    result = post_uk_alerts(reads, slack)

    assert slack.posts == []
    document = result.to_json()
    assert document["outcome"] == "record_unavailable"
    assert document["alerts"] == []
    assert "schema_version" in document["problem"]


@pytest.mark.parametrize(
    ("status_code", "error_code"),
    [(401, None), (403, None), (404, "RevisionNotFound"), (404, "RepoNotFound")],
)
def test_a_read_refused_for_a_lasting_reason_posts_nothing(
    status_code: int, error_code: str | None
) -> None:
    reads = RecordReads(
        {
            OLD_COMMIT: record_bytes(national(OLDER, {OLDER: False})),
            NEW_COMMIT: HuggingFaceReadError(
                UK_REPO, status_code, "Hugging Face refused.", error_code=error_code
            ),
        }
    )
    slack = SlackWebhooks()

    result = post_uk_alerts(reads, slack)

    assert slack.posts == []
    assert result.to_json()["outcome"] == "record_unavailable"


def test_a_slack_failure_is_recorded_and_the_other_alerts_are_still_posted() -> None:
    before = record_bytes(national(OLDER, {OLDER: False, CURRENT: False}))
    after = record_bytes(national(CURRENT, {OLDER: True, CURRENT: False}))
    slack = SlackWebhooks(
        answers={UK_WEBHOOK: [httpx.Response(404, text="no_service")]}
    )

    result = post_uk_alerts(reader_for(uk_hugging_face(before, after)), slack)

    assert len(slack.posts) == 2
    document = result.to_json()
    assert document["outcome"] == "compared"
    assert document["posted"] == [f"withdrawn {NATIONAL}/{OLDER}"]
    assert document["failed"] == [
        {
            "alert": f"current {NATIONAL}: {OLDER} to {CURRENT}",
            "error": "Slack answered HTTP 404: no_service",
        }
    ]
    assert "placeholder" not in json.dumps(document)


def test_a_slack_post_that_cannot_be_sent_never_names_the_webhook() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not connect to {request.url}", request=request)

    poster = alerts().SlackWebhookPoster(
        client=httpx.Client(transport=httpx.MockTransport(unreachable))
    )

    with pytest.raises(alerts().SlackPostError) as failed:
        poster.post(UK_WEBHOOK, {"text": "x", "blocks": []})

    assert "placeholder" not in str(failed.value)
    assert "ConnectError" in str(failed.value)


def test_a_slack_redirect_is_not_followed() -> None:
    slack = SlackWebhooks(
        answers={
            UK_WEBHOOK: [
                httpx.Response(
                    302, headers={"Location": "https://example.org/elsewhere"}
                )
            ]
        }
    )

    with pytest.raises(alerts().SlackPostError):
        slack.poster().post(UK_WEBHOOK, {"text": "x", "blocks": []})

    assert [str(request.url) for request in slack.requests] == [UK_WEBHOOK]


# The request -------------------------------------------------------------------------


def alert_request(
    *, country: str = "uk", hf_repo: str = UK_REPO, old_commit: str | None = OLD_COMMIT
) -> dict[str, Any]:
    return {
        "country": country,
        "hf_repo": hf_repo,
        "old_commit": old_commit,
        "new_commit": NEW_COMMIT,
    }


def post_alert_request(
    collector: BuildCollector, body: Any, *, token: str | None = None
) -> httpx.Response:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return collector.client.post(ALERTS_PATH, json=body, headers=headers)


def alert_arguments(country: str, old_commit: str | None, new_commit: str) -> list[str]:
    earlier = [] if old_commit is None else ["--old-commit", old_commit]
    return [
        *OPERATIONS_PREFIX,
        "post-release-alerts",
        "--country",
        country,
        *earlier,
        "--new-commit",
        new_commit,
    ]


def logged_alert_requests(output: str) -> list[dict[str, Any]]:
    documents = [json.loads(text) for text in output.splitlines() if text.strip()]
    return [
        document["release_alert_request"]
        for document in documents
        if "release_alert_request" in document
    ]


def test_a_caller_s_request_queues_one_task_for_the_commit_pair_at_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    collector = build_collector()
    task_id = f"release-alerts-uk-{OLD_COMMIT}-{NEW_COMMIT}"
    capsys.readouterr()

    response = post_alert_request(collector, alert_request(), token=caller_token())

    assert response.status_code == 202, response.text
    assert response.json() == {"status": "queued", "task_id": task_id, "country": "uk"}
    assert collector.queue.calls == [
        {
            "task_id": task_id,
            "run_at": REQUESTED_AT,
            "arguments": alert_arguments("uk", OLD_COMMIT, NEW_COMMIT),
        }
    ]
    # Tree build requests' table is not involved.
    assert collector.requests.rows == {}
    assert logged_alert_requests(capsys.readouterr().out) == [
        {
            "caller_project_id": DASHBOARD_PROJECT_ID,
            "caller_environment": "production",
            "country": "uk",
            "hf_repo": UK_REPO,
            "old_commit": OLD_COMMIT,
            "new_commit": NEW_COMMIT,
            "task_id": task_id,
            "outcome": "queued",
            "status": 202,
            "code": None,
        }
    ]


def test_a_repeated_request_for_the_same_commits_is_already_queued() -> None:
    collector = build_collector()
    first = post_alert_request(collector, alert_request(), token=caller_token())

    second = post_alert_request(collector, alert_request(), token=caller_token())

    assert first.status_code == 202
    assert second.status_code == 202, second.text
    assert second.json() == {**first.json(), "status": "already_queued"}
    assert len(collector.queue.task_ids) == 1


def test_a_main_without_an_earlier_commit_is_named_none_in_the_task() -> None:
    collector = build_collector()

    response = post_alert_request(
        collector,
        alert_request(country="us", hf_repo=US_REPO, old_commit=None),
        token=caller_token(),
    )

    assert response.status_code == 202, response.text
    assert response.json()["task_id"] == f"release-alerts-us-none-{NEW_COMMIT}"
    assert collector.queue.calls[0]["arguments"] == alert_arguments(
        "us", None, NEW_COMMIT
    )


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (alert_request(hf_repo=US_REPO), "repo_not_registered"),
        (
            alert_request(hf_repo="policyengine/populace-uk-staging"),
            "repo_not_registered",
        ),
    ],
    ids=["another country's repo", "a staging repo"],
)
def test_a_repo_that_is_not_the_country_s_release_repo_is_refused(
    body: dict[str, Any], code: str
) -> None:
    collector = build_collector()

    response = post_alert_request(collector, body, token=caller_token())

    assert response.status_code == 422, response.text
    assert response.json()["code"] == code
    assert collector.queue.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {**alert_request(), "new_commit": "main"},
        {**alert_request(), "old_commit": "A" * 40},
        {key: value for key, value in alert_request().items() if key != "new_commit"},
        {**alert_request(), "country": "fr"},
        {**alert_request(), "tags": ["secret-looking-value"]},
    ],
    ids=[
        "a branch name",
        "an uppercase commit",
        "no new commit",
        "unknown country",
        "an unknown field",
    ],
)
def test_a_malformed_request_is_refused_without_repeating_it(
    body: dict[str, Any],
) -> None:
    collector = build_collector()

    response = post_alert_request(collector, body, token=caller_token())

    assert response.status_code == 422, response.text
    assert "secret-looking-value" not in response.text
    assert collector.queue.calls == []


def test_a_request_without_a_token_or_from_another_project_is_refused() -> None:
    collector = build_collector()

    missing = post_alert_request(collector, alert_request())
    other = post_alert_request(
        collector, alert_request(), token=caller_token(project_id=OTHER_PROJECT_ID)
    )
    preview = post_alert_request(
        collector, alert_request(), token=caller_token(environment="preview")
    )

    assert missing.status_code == 401
    assert missing.json() == {"detail": "A Vercel OIDC token is required."}
    for refused in (other, preview):
        assert refused.status_code == 403, refused.text
        assert refused.json() == {
            "detail": "This Vercel project and environment may not request release alerts."
        }
    assert collector.queue.calls == []


def test_the_token_is_checked_before_the_body_is_read() -> None:
    collector = build_collector()

    response = collector.client.post(
        ALERTS_PATH,
        content=b"not json",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "A Vercel OIDC token is required."}
    assert collector.queue.calls == []


def test_the_request_answers_503_while_vercel_s_keys_cannot_be_read() -> None:
    collector = build_collector(key_set=httpx.ConnectError("Vercel cannot be reached."))

    response = post_alert_request(collector, alert_request(), token=caller_token())

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Vercel's token signing keys could not be read."
    }
    assert collector.queue.calls == []


def test_no_log_document_holds_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    collector = build_collector()
    token = caller_token()
    other_token = caller_token(project_id=OTHER_PROJECT_ID)
    capsys.readouterr()

    post_alert_request(collector, alert_request(), token=token)
    post_alert_request(
        collector, {**alert_request(), "new_commit": "main"}, token=token
    )
    post_alert_request(collector, alert_request(), token=other_token)

    output = capsys.readouterr().out
    assert [entry["outcome"] for entry in logged_alert_requests(output)] == [
        "queued",
        "refused",
        "refused",
    ]
    assert token not in output
    assert other_token not in output


def test_an_unavailable_queue_answers_503_so_the_caller_retries() -> None:
    collector = build_collector()
    collector.queue.available = False

    response = post_alert_request(collector, alert_request(), token=caller_token())

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "worker_queue_unavailable"
    assert response.headers["Retry-After"] == "30"


@pytest.mark.parametrize(
    ("callers_set", "intake"),
    [(False, True), (True, False)],
    ids=["without callers", "without intake"],
)
def test_without_callers_or_intake_the_path_answers_not_enabled(
    callers_set: bool, intake: bool
) -> None:
    collector = (
        build_collector(intake=intake)
        if callers_set
        else build_collector(callers=None, intake=intake)
    )

    response = post_alert_request(collector, alert_request(), token=caller_token())

    assert response.status_code == 404
    assert response.json().get("code") == "release_alerts_not_enabled"
    assert collector.key_set_address.requests == []


# The operations command -------------------------------------------------------------


def operations() -> ModuleType:
    return importlib.import_module("telemetry_collector.operations")


@pytest.mark.parametrize(
    ("arguments", "refused_argument"),
    [
        (["post-release-alerts", "--country", "uk"], "--new-commit"),
        (
            ["post-release-alerts", "--country", "fr", "--new-commit", NEW_COMMIT],
            "--country",
        ),
        (
            ["post-release-alerts", "--country", "uk", "--new-commit", "main"],
            "--new-commit",
        ),
        (
            [
                "post-release-alerts",
                "--country",
                "uk",
                "--old-commit",
                "none",
                "--new-commit",
                NEW_COMMIT,
            ],
            "--old-commit",
        ),
    ],
    ids=["no new commit", "unknown country", "a branch name", "a literal none"],
)
def test_the_command_refuses_arguments_the_request_never_builds(
    arguments: list[str], refused_argument: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        operations().main(arguments)

    assert exited.value.code == 2
    assert refused_argument in capsys.readouterr().err


def test_the_command_needs_the_webhook_setting_before_it_reads_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts()
    monkeypatch.delenv(WEBHOOKS_SETTING, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(RuntimeError) as refused:
        operations().main(alert_arguments("uk", OLD_COMMIT, NEW_COMMIT)[5:])

    assert WEBHOOKS_SETTING in str(refused.value)


def test_the_command_runs_without_a_database_and_reports_a_missing_channel(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alerts()
    monkeypatch.setenv(WEBHOOKS_SETTING, "{}")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("COLLECTOR_HF_READ_TOKEN", raising=False)

    exit_code = operations().main(alert_arguments("uk", OLD_COMMIT, NEW_COMMIT)[5:])

    assert exit_code == 0
    documents = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert documents[-1]["release_alerts"]["outcome"] == "no_channel"
    assert documents[-1]["release_alerts"]["new_commit"] == NEW_COMMIT


@dataclass
class EnvironmentReaders:
    """Stands in for ``HuggingFaceReader.from_environment`` in the command."""

    hugging_face: FakeHuggingFace
    opened: int = 0

    def from_environment(self) -> HuggingFaceReader:
        self.opened += 1
        return reader_for(self.hugging_face)


def run_command_with_channel(
    monkeypatch: pytest.MonkeyPatch,
    hugging_face: FakeHuggingFace,
    slack: SlackWebhooks,
) -> int:
    readers = EnvironmentReaders(hugging_face)
    monkeypatch.setenv(WEBHOOKS_SETTING, json.dumps({"uk": UK_WEBHOOK}))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(
        operations().HuggingFaceReader, "from_environment", readers.from_environment
    )
    poster = slack.poster()
    monkeypatch.setattr(alerts(), "SlackWebhookPoster", lambda: poster)
    exit_code = operations().main(alert_arguments("uk", OLD_COMMIT, NEW_COMMIT)[5:])
    assert readers.opened == 1
    return exit_code


def last_document(output: str) -> dict[str, Any]:
    return json.loads(output.splitlines()[-1])["release_alerts"]


def test_the_command_posts_through_the_reader_and_poster_it_builds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = record_bytes(national(OLDER, {OLDER: False}))
    after = record_bytes(national(NEWEST, {OLDER: False, NEWEST: False}))
    slack = SlackWebhooks()

    exit_code = run_command_with_channel(
        monkeypatch, uk_hugging_face(before, after), slack
    )

    assert exit_code == 0
    assert [payload["text"] for _, payload in slack.posts] == [
        f"New Microcosm UK build `{NATIONAL}/{NEWEST}`: now current"
    ]
    document = last_document(capsys.readouterr().out)
    assert document["outcome"] == "compared"
    assert document["posted"] == [f"published {NATIONAL}/{NEWEST}"]


def test_the_command_exits_1_when_a_read_may_pass_and_posts_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hugging_face = uk_hugging_face(
        record_bytes(national(OLDER, {OLDER: False})),
        record_bytes(national(NEWEST, {OLDER: False, NEWEST: False})),
    )
    hugging_face.datasets[UK_REPO].forced_status = 503
    slack = SlackWebhooks()

    exit_code = run_command_with_channel(monkeypatch, hugging_face, slack)

    assert exit_code == 1
    assert slack.posts == []
    document = last_document(capsys.readouterr().out)
    assert document["outcome"] == "read_failed"
    assert "503" in document["problem"]
