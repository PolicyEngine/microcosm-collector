from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

from telemetry_collector.submissions import (
    FINAL_STATUSES,
    JOB_STATUSES,
    MAX_FILES_PER_SUBMISSION,
    MAX_JOB_ATTEMPTS,
    MAX_JOB_DISPATCHES,
    MEBIBYTE,
    ROLE_RULES,
    SUBMISSION_STATUSES,
    RoleRule,
    SubmissionRequest,
    canonical_json,
    derive_job_id,
    derive_submission_id,
    files_digest,
    intake_object_name,
    intake_object_prefix,
    receipt_digest,
)

DIAGNOSTICS_SHA256 = "a" * 64
MANIFEST_SHA256 = "b" * 64
RELEASES_RECORD_SHA256 = "f" * 64
UK_NATIONAL_RELEASE = "microcosm-uk-2024-25-national"
PROMOTED_BUILD = "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71"


def calibration_submission(**changes: Any) -> dict[str, Any]:
    submission: dict[str, Any] = {
        "contract_version": 1,
        "kind": "calibration-diagnostics",
        "licensed_data": True,
        "provenance": {
            "run_id": "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71",
            "build_id": "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71",
            "country_code": "UK",
            "release": None,
            "huggingface": {
                "repo": "policyengine/populace-uk-staging",
                "commit": "0123456789abcdef0123456789abcdef01234567",
                "folder": "staged/uk-frs-calibration-attempt-20261019T083323Z-6cba5d71",
            },
        },
        "files": [
            {
                "name": "calibration_diagnostics.json",
                "role": "calibration_diagnostics",
                "size": 2048,
                "sha256": DIAGNOSTICS_SHA256,
            },
            {
                "name": "build_manifest.json",
                "role": "build_manifest",
                "size": 512,
                "sha256": MANIFEST_SHA256,
            },
        ],
    }
    submission.update(changes)
    return submission


def orrery_submission(**changes: Any) -> dict[str, Any]:
    submission: dict[str, Any] = {
        "contract_version": 1,
        "kind": "orrery-inputs",
        "licensed_data": True,
        "provenance": {
            "run_id": "uk-run-1",
            "build_id": "uk-frs-calibration-attempt-1",
            "country_code": "UK",
            "release": None,
            "huggingface": None,
        },
        "files": [
            {
                "name": "graph.schema.json",
                "role": "schema",
                "size": 100,
                "sha256": "c" * 64,
            },
            {
                "name": "graph.execution.json",
                "role": "execution_overlay",
                "size": 200,
                "sha256": "d" * 64,
            },
            {
                "name": "upstream-" + "e" * 64 + ".json",
                "role": "upstream",
                "size": 300,
                "sha256": "e" * 64,
            },
        ],
    }
    submission.update(changes)
    return submission


def test_accepts_calibration_diagnostics_with_optional_manifest() -> None:
    request = SubmissionRequest.model_validate(calibration_submission())

    assert request.kind == "calibration-diagnostics"
    assert [file.role for file in request.files] == [
        "calibration_diagnostics",
        "build_manifest",
    ]


ORIGINAL_FILE_ROLES = [
    ("parent_build_manifest", "parent_build_manifest.json"),
    ("reform_validation", "reform_validation.json"),
]
ORIGINAL_FILE_LIMIT = 64 * 1024 * 1024


def original_file(role: str, name: str, size: int = 512) -> dict[str, Any]:
    return {"name": name, "role": role, "size": size, "sha256": "e" * 64}


@pytest.mark.parametrize(("role", "name"), ORIGINAL_FILE_ROLES)
def test_calibration_diagnostics_may_carry_the_build_s_other_original_files(
    role: str, name: str
) -> None:
    assert role in ROLE_RULES["calibration-diagnostics"]
    submission = calibration_submission()
    submission["files"].append(original_file(role, name, ORIGINAL_FILE_LIMIT))

    request = SubmissionRequest.model_validate(submission)

    assert request.files[-1].role == role


@pytest.mark.parametrize(("role", "name"), ORIGINAL_FILE_ROLES)
def test_an_original_file_over_its_limit_is_refused(role: str, name: str) -> None:
    submission = calibration_submission()
    submission["files"].append(original_file(role, name, ORIGINAL_FILE_LIMIT + 1))

    with pytest.raises(ValidationError, match=f"exceeds the {role} limit"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(("role", "name"), ORIGINAL_FILE_ROLES)
def test_a_submission_holds_at_most_one_of_each_original_file(
    role: str, name: str
) -> None:
    submission = calibration_submission()
    submission["files"] += [
        original_file(role, name),
        original_file(role, f"second-{name}"),
    ]

    with pytest.raises(ValidationError, match=f"at most 1 {role}"):
        SubmissionRequest.model_validate(submission)


def test_accepts_orrery_inputs_without_huggingface_provenance() -> None:
    request = SubmissionRequest.model_validate(orrery_submission())

    assert request.provenance.huggingface is None


def releases_record_submission(**changes: Any) -> dict[str, Any]:
    """The repo's releases.json after a change made ``PROMOTED_BUILD`` current."""

    submission: dict[str, Any] = {
        "contract_version": 1,
        "kind": "releases-record",
        "licensed_data": True,
        "provenance": {
            "run_id": "uk-promotion-20261113T120000Z",
            "build_id": PROMOTED_BUILD,
            "country_code": "UK",
            "release": UK_NATIONAL_RELEASE,
            "huggingface": {
                "repo": "policyengine/populace-uk-private",
                # The commit that wrote this releases.json.
                "commit": "fedcba9876543210fedcba9876543210fedcba98",
                "folder": f"releases/{UK_NATIONAL_RELEASE}/{PROMOTED_BUILD}",
            },
        },
        "files": [
            {
                "name": "releases.json",
                "role": "releases_record",
                "size": 1024,
                "sha256": RELEASES_RECORD_SHA256,
            }
        ],
    }
    submission.update(changes)
    return submission


def test_accepts_a_releases_record_naming_the_build_made_current() -> None:
    assert "releases-record" in ROLE_RULES

    request = SubmissionRequest.model_validate(releases_record_submission())

    assert request.kind == "releases-record"
    assert [file.role for file in request.files] == ["releases_record"]


def test_a_releases_record_submission_holds_exactly_one_record() -> None:
    submission = releases_record_submission()
    submission["files"].append({**submission["files"][0], "name": "releases-copy.json"})

    with pytest.raises(ValidationError, match="exactly 1 releases_record"):
        SubmissionRequest.model_validate(submission)


def test_a_releases_record_is_at_most_4_mib() -> None:
    submission = releases_record_submission()
    submission["files"][0]["size"] = 4 * 1024 * 1024 + 1

    with pytest.raises(ValidationError, match="exceeds the releases_record limit"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("huggingface", "releases-record submissions need Hugging Face provenance"),
        ("release", "releases-record submissions need a release"),
    ],
)
def test_a_releases_record_submission_names_its_repo_and_release(
    field: str, message: str
) -> None:
    submission = releases_record_submission()
    submission["provenance"][field] = None

    with pytest.raises(ValidationError, match=message):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "folder",
    [
        f"staged/{PROMOTED_BUILD}",
        f"releases/microcosm-uk-2024-25-dense/{PROMOTED_BUILD}",
        f"releases/{UK_NATIONAL_RELEASE}/uk-frs-calibration-attempt-other",
        f"releases/{UK_NATIONAL_RELEASE}",
    ],
)
def test_a_releases_record_submission_names_the_folder_of_its_build(
    folder: str,
) -> None:
    submission = releases_record_submission()
    submission["provenance"]["huggingface"]["folder"] = folder

    with pytest.raises(
        ValidationError, match="folder must be releases/<release>/<build_id>"
    ):
        SubmissionRequest.model_validate(submission)


def test_submission_id_ignores_file_order() -> None:
    submission = calibration_submission()
    reordered = deepcopy(submission)
    reordered["files"].reverse()

    first = derive_submission_id(SubmissionRequest.model_validate(submission))
    second = derive_submission_id(SubmissionRequest.model_validate(reordered))

    assert first == second
    assert first.startswith("sub-")
    assert len(first) == len("sub-") + 32


def test_submission_id_differs_between_staging_and_release_of_same_bytes() -> None:
    staging = calibration_submission()
    release = deepcopy(staging)
    release["provenance"]["release"] = "microcosm-uk-2024-25-national"

    assert derive_submission_id(
        SubmissionRequest.model_validate(staging)
    ) != derive_submission_id(SubmissionRequest.model_validate(release))


def test_submission_id_hashes_the_documented_canonical_fields() -> None:
    request = SubmissionRequest.model_validate(calibration_submission())
    expected_document = {
        "contract_version": 1,
        "kind": "calibration-diagnostics",
        "licensed_data": True,
        "provenance": calibration_submission()["provenance"],
        "files": sorted(calibration_submission()["files"], key=lambda f: f["name"]),
    }
    expected_digest = hashlib.sha256(
        json.dumps(
            expected_document,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()

    assert derive_submission_id(request) == "sub-" + expected_digest[:32]


def test_files_digest_hashes_files_sorted_by_name() -> None:
    request = SubmissionRequest.model_validate(calibration_submission())
    sorted_files = sorted(calibration_submission()["files"], key=lambda f: f["name"])

    assert (
        files_digest(request.files)
        == hashlib.sha256(canonical_json(sorted_files)).hexdigest()
    )


def test_canonical_json_sorts_keys_and_escapes_non_ascii() -> None:
    assert canonical_json({"b": 1, "a": "é"}) == b'{"a":"\\u00e9","b":1}'


def test_job_id_is_derived_from_submission_job_type_and_processing_round() -> None:
    first = derive_job_id("sub-1", "calibration-diagnostics", 1)

    assert first == derive_job_id("sub-1", "calibration-diagnostics", 1)
    assert first != derive_job_id("sub-2", "calibration-diagnostics", 1)
    assert first != derive_job_id("sub-1", "calibration-diagnostics", 2)
    assert first.startswith("job-")
    assert len(first) == len("job-") + 32
    documented_form = canonical_json(
        {
            "submission_id": "sub-1",
            "job_type": "calibration-diagnostics",
            "processing_round": 1,
        }
    )
    assert first == "job-" + hashlib.sha256(documented_form).hexdigest()[:32]


def test_each_processing_round_allows_three_attempts_and_three_dispatches() -> None:
    assert MAX_JOB_ATTEMPTS == 3
    assert MAX_JOB_DISPATCHES == 3


def test_intake_object_name_places_files_under_their_submission() -> None:
    assert intake_object_prefix("sub-1") == "submissions/sub-1/"
    assert (
        intake_object_name("sub-1", "calibration_diagnostics.json")
        == "submissions/sub-1/calibration_diagnostics.json"
    )


def test_status_sets_have_one_definition() -> None:
    assert SUBMISSION_STATUSES == (
        "awaiting_upload",
        "queued",
        "processing",
        "succeeded",
        "rejected",
        "failed",
    )
    assert JOB_STATUSES == ("queued", "running", "succeeded", "rejected", "failed")
    assert frozenset({"succeeded", "rejected", "failed"}) == FINAL_STATUSES
    assert set(SUBMISSION_STATUSES) & set(JOB_STATUSES) >= FINAL_STATUSES


def test_receipt_digest_excludes_its_own_field() -> None:
    receipt = {"submission_id": "sub-1", "status": "succeeded"}

    assert receipt_digest({**receipt, "receipt_sha256": "ignored"}) == (
        hashlib.sha256(canonical_json(receipt)).hexdigest()
    )


def test_refuses_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(calibration_submission(destination="x"))


@pytest.mark.parametrize(
    "models",
    [
        None,
        {
            "build": {"package": "policyengine-uk", "version": "2.88.0"},
            "measured": {"package": "policyengine-uk", "version": "2.90.0"},
        },
    ],
    ids=["null", "two-versions"],
)
def test_refuses_model_versions_in_provenance(models: Any) -> None:
    submission = calibration_submission()
    submission["provenance"]["models"] = models

    with pytest.raises(ValidationError) as refusal:
        SubmissionRequest.model_validate(submission)

    assert [(error["type"], error["loc"]) for error in refusal.value.errors()] == [
        ("extra_forbidden", ("provenance", "models"))
    ]


def test_refuses_a_role_from_another_kind() -> None:
    submission = calibration_submission()
    submission["files"][1]["role"] = "schema"

    with pytest.raises(ValidationError, match="not a role of"):
        SubmissionRequest.model_validate(submission)


def test_requires_exactly_one_calibration_diagnostics_file() -> None:
    submission = calibration_submission()
    submission["files"] = submission["files"][1:]

    with pytest.raises(ValidationError, match="calibration_diagnostics"):
        SubmissionRequest.model_validate(submission)


def validation_messages(submission: dict[str, Any]) -> list[str]:
    """What intake's request model says is wrong with a submission; empty
    when it accepts it."""

    try:
        SubmissionRequest.model_validate(submission)
    except ValidationError as error:
        return [detail["msg"] for detail in error.errors()]
    return []


def without_role(submission: dict[str, Any], role: str) -> dict[str, Any]:
    submission["files"] = [file for file in submission["files"] if file["role"] != role]
    return submission


def test_an_orrery_submission_may_leave_out_the_execution_overlay() -> None:
    # Microcosm's reconstruction command rebuilds only a schema for a UK build
    # made before microcosm#1144; the Orrery graph handler decides whether a
    # schema may come without an overlay.
    submission = without_role(orrery_submission(), "execution_overlay")

    assert validation_messages(submission) == []
    assert submission["provenance"]["huggingface"] is None


def test_an_orrery_submission_holds_at_most_one_execution_overlay() -> None:
    submission = orrery_submission()
    submission["files"].append(
        {
            "name": "graph.execution.second.json",
            "role": "execution_overlay",
            "size": 200,
            "sha256": "f" * 64,
        }
    )

    assert validation_messages(submission) == [
        "Value error, orrery-inputs needs at most 1 execution_overlay file(s), not 2"
    ]


def test_an_orrery_submission_needs_exactly_one_schema() -> None:
    submission = without_role(orrery_submission(), "schema")

    assert validation_messages(submission) == [
        "Value error, orrery-inputs needs exactly 1 schema file(s), not 0"
    ]


def test_refuses_duplicate_file_names() -> None:
    submission = calibration_submission()
    submission["files"][1]["name"] = "calibration_diagnostics.json"

    with pytest.raises(ValidationError, match="unique"):
        SubmissionRequest.model_validate(submission)


def test_refuses_a_file_over_its_role_limit() -> None:
    submission = orrery_submission()
    submission["files"][1]["size"] = 32 * 1024 * 1024 + 1

    with pytest.raises(ValidationError, match="limit"):
        SubmissionRequest.model_validate(submission)


def test_refuses_a_submission_over_the_total_limit() -> None:
    submission = orrery_submission()
    submission["files"].extend(
        {
            "name": f"evidence-{index}.json",
            "role": "evidence",
            "size": 2 * 1024 * 1024 * 1024,
            "sha256": "f" * 64,
        }
        for index in range(4)
    )

    with pytest.raises(ValidationError, match="8 GiB"):
        SubmissionRequest.model_validate(submission)


def test_refuses_more_than_the_file_count_limit() -> None:
    submission = orrery_submission()
    submission["files"].extend(
        {
            "name": f"upstream-{index:064x}.json",
            "role": "upstream",
            "size": 1,
            "sha256": "f" * 64,
        }
        for index in range(MAX_FILES_PER_SUBMISSION)
    )

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


def test_requires_huggingface_provenance_for_calibration_diagnostics() -> None:
    submission = calibration_submission()
    submission["provenance"]["huggingface"] = None

    with pytest.raises(ValidationError, match="Hugging Face provenance"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("licensed_data", ["true", 1, None])
def test_licensed_data_must_be_a_boolean(licensed_data: object) -> None:
    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(
            calibration_submission(licensed_data=licensed_data)
        )


def test_licensed_data_has_no_default() -> None:
    submission = calibration_submission()
    del submission["licensed_data"]

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "file_name", ["../calibration.json", "nested/file.json", ".hidden", ""]
)
def test_refuses_file_names_that_are_not_flat(file_name: str) -> None:
    submission = calibration_submission()
    submission["files"][1]["name"] = file_name

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("folder", ["staged/../releases", "/staged/run", "staged//run"])
def test_refuses_huggingface_folders_outside_the_repo(folder: str) -> None:
    submission = calibration_submission()
    submission["provenance"]["huggingface"]["folder"] = folder

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("digest", ["A" * 64, "a" * 63, "g" * 64])
def test_refuses_digests_that_are_not_lowercase_sha256(digest: str) -> None:
    submission = calibration_submission()
    submission["files"][0]["sha256"] = digest

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("size", [0, -1, "12", 1.5, True])
def test_file_size_must_be_a_positive_integer(size: object) -> None:
    submission = calibration_submission()
    submission["files"][0]["size"] = size

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("contract_version", [2, True, 1.0, "1"])
def test_contract_version_must_be_the_integer_one(contract_version: object) -> None:
    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(
            calibration_submission(contract_version=contract_version)
        )


BUILD_IDENTIFIER_LIMIT = 128


@pytest.mark.parametrize("field", ["build_id", "release"])
@pytest.mark.parametrize(
    "value",
    ["attempt:1", "a" * (BUILD_IDENTIFIER_LIMIT + 1), "-attempt", "attempt/1", ""],
)
def test_build_and_release_use_the_emitter_identifier_syntax(
    field: str, value: str
) -> None:
    submission = calibration_submission()
    submission["provenance"][field] = value

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("field", ["build_id", "release"])
def test_build_and_release_accept_128_characters(field: str) -> None:
    submission = calibration_submission()
    submission["provenance"][field] = "a" * BUILD_IDENTIFIER_LIMIT

    SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "folder",
    [
        "staged/.hidden",
        "staged/" + "a" * (BUILD_IDENTIFIER_LIMIT + 1),
        "staged/run:1",
        "staged/run/",
    ],
)
def test_huggingface_folder_segments_use_the_identifier_syntax(folder: str) -> None:
    submission = calibration_submission()
    submission["provenance"]["huggingface"]["folder"] = folder

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


def test_huggingface_folder_is_at_most_512_characters() -> None:
    longest_folder = "/".join(["a" * 127] * 4) + "b"
    assert len(longest_folder) == 512
    submission = calibration_submission()
    submission["provenance"]["huggingface"]["folder"] = longest_folder
    SubmissionRequest.model_validate(submission)

    too_long_folder = "/".join(["a" * 100] * 6)
    assert len(too_long_folder) > 512
    submission["provenance"]["huggingface"]["folder"] = too_long_folder
    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "repo",
    [
        "policyengine/" + "a" * 97,
        "a" * 97 + "/populace-uk-staging",
        "policyengine/populace/uk",
        "policyengine/.hidden",
    ],
)
def test_huggingface_repo_parts_are_at_most_96_characters(repo: str) -> None:
    submission = calibration_submission()
    submission["provenance"]["huggingface"]["repo"] = repo

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


def test_huggingface_repo_parts_accept_96_characters() -> None:
    submission = calibration_submission()
    submission["provenance"]["huggingface"]["repo"] = "a" * 96 + "/" + "b" * 96

    SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize("missing_key", ["release", "huggingface"])
def test_nullable_provenance_keys_are_still_required(missing_key: str) -> None:
    submission = calibration_submission()
    del submission["provenance"][missing_key]

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


def test_null_provenance_fields_are_hashed_as_json_null() -> None:
    submission = orrery_submission()
    expected_document = {
        "contract_version": 1,
        "kind": "orrery-inputs",
        "licensed_data": True,
        "provenance": {
            "run_id": "uk-run-1",
            "build_id": "uk-frs-calibration-attempt-1",
            "country_code": "UK",
            "release": None,
            "huggingface": None,
        },
        "files": sorted(submission["files"], key=lambda file: file["name"]),
    }
    hashed_form = canonical_json(expected_document)

    assert b'"huggingface":null' in hashed_form
    assert b'"release":null' in hashed_form
    assert derive_submission_id(SubmissionRequest.model_validate(submission)) == (
        "sub-" + hashlib.sha256(hashed_form).hexdigest()[:32]
    )


@pytest.mark.parametrize(
    ("make_request", "submission_id"),
    [
        (calibration_submission, "sub-7dd8c1e9b864b9df3ac050a2910dcebf"),
        (orrery_submission, "sub-b9d8f9ceebd05d356237c4c24be3d349"),
        (releases_record_submission, "sub-d9631e2f439416835784bb726c27dacb"),
    ],
    ids=["calibration-diagnostics", "orrery-inputs", "releases-record"],
)
def test_submission_ids_without_reports_or_promotions_are_unchanged(
    make_request: Any, submission_id: str
) -> None:
    # The IDs derive_submission_id gave at ac16b41, before a submission could
    # carry a verification report or provenance.promotion: a request without
    # either keeps the ID it had then, so no stored submission's ID changes.
    request = SubmissionRequest.model_validate(make_request())

    assert derive_submission_id(request) == submission_id
    assert set(request.provenance.model_dump(mode="json")) == {
        "run_id",
        "build_id",
        "country_code",
        "release",
        "huggingface",
    }


def test_a_null_promotion_keeps_the_submission_id() -> None:
    submission = releases_record_submission()
    submission["provenance"]["promotion"] = None

    request = SubmissionRequest.model_validate(submission)

    assert derive_submission_id(request) == "sub-d9631e2f439416835784bb726c27dacb"


# Verification reports ------------------------------------------------------------

VERIFICATION_REPORT_LIMIT = 4 * MEBIBYTE


def verification_report_file(size: int = 2048) -> dict[str, Any]:
    return {
        "name": "verification_report.json",
        "role": "verification_report",
        "size": size,
        "sha256": "9" * 64,
    }


def released_calibration_submission() -> dict[str, Any]:
    """A release build's own submission: its build folder, naming its release."""

    submission = calibration_submission()
    submission["provenance"].update(
        release=UK_NATIONAL_RELEASE,
        huggingface={
            "repo": "policyengine/populace-uk-private",
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "folder": f"releases/{UK_NATIONAL_RELEASE}/{PROMOTED_BUILD}",
        },
    )
    submission["provenance"]["build_id"] = PROMOTED_BUILD
    return submission


def test_calibration_diagnostics_takes_one_verification_report() -> None:
    assert ROLE_RULES["calibration-diagnostics"].get("verification_report") == (
        RoleRule(0, 1, VERIFICATION_REPORT_LIMIT)
    )
    released = released_calibration_submission()
    released["files"].append(verification_report_file(VERIFICATION_REPORT_LIMIT))
    # A staged bundle names no release when its staged manifest's release is
    # not a release role's; its submission is accepted with its report too.
    staged = calibration_submission()
    assert staged["provenance"]["release"] is None
    staged["files"].append(verification_report_file())
    over_the_limit = calibration_submission()
    over_the_limit["files"].append(
        verification_report_file(VERIFICATION_REPORT_LIMIT + 1)
    )
    two_reports = calibration_submission()
    two_reports["files"] += [
        verification_report_file(),
        {**verification_report_file(), "name": "verification_report_2.json"},
    ]

    assert validation_messages(released) == []
    assert validation_messages(staged) == []
    assert validation_messages(calibration_submission()) == []
    assert any(
        "exceeds the verification_report limit" in message
        for message in validation_messages(over_the_limit)
    )
    assert any(
        "at most 1 verification_report" in message
        for message in validation_messages(two_reports)
    )


# Promotions -------------------------------------------------------------------------

#: The build that was current before the change.
EARLIER_BUILD = "uk-frs-calibration-attempt-20261001T000000Z-0a1b2c3d"
REPORT_SHA256 = "9" * 64


def promotion(**changes: Any) -> dict[str, Any]:
    """A promotion of ``PROMOTED_BUILD`` over ``EARLIER_BUILD``, naming its report."""

    return {
        "change": "promote",
        "previous_current": EARLIER_BUILD,
        "withdrawn_build": None,
        "verification_report_sha256": REPORT_SHA256,
        "forced_reason": None,
        **changes,
    }


def withdrawal(**changes: Any) -> dict[str, Any]:
    """The withdrawal of ``EARLIER_BUILD``, after which ``PROMOTED_BUILD`` is current."""

    return promotion(
        **{
            "change": "withdraw",
            "withdrawn_build": EARLIER_BUILD,
            "verification_report_sha256": None,
            **changes,
        }
    )


PROMOTION_CASES = [
    # Accepted: a report, a reason, both or neither.
    ("promote-with-report", releases_record_submission, promotion(), None),
    (
        "promote-with-report-and-reason",
        releases_record_submission,
        promotion(forced_reason="The verification failed on a known target."),
        None,
    ),
    (
        "promote-with-reason-only",
        releases_record_submission,
        promotion(
            verification_report_sha256=None,
            forced_reason="Roll back to a build made before verification reports.",
        ),
        None,
    ),
    (
        "promote-with-neither",
        releases_record_submission,
        promotion(verification_report_sha256=None),
        None,
    ),
    (
        "publish-of-a-first-build",
        releases_record_submission,
        promotion(change="publish", previous_current=None),
        None,
    ),
    ("withdraw", releases_record_submission, withdrawal(), None),
    (
        "reason-of-500-characters",
        releases_record_submission,
        promotion(forced_reason="r" * 500),
        None,
    ),
    # str.strip() leaves U+FEFF, which is not white space to Python; the
    # package's promotion record command must accept the same reasons.
    (
        "reason-of-a-byte-order-mark",
        releases_record_submission,
        promotion(forced_reason="\ufeff"),
        None,
    ),
    (
        "reason-of-unicode-spaces",
        releases_record_submission,
        promotion(forced_reason=" \u00a0\u3000 "),
        "blank",
    ),
    # The rules of each change.
    (
        "promote-naming-a-withdrawn-build",
        releases_record_submission,
        promotion(withdrawn_build=EARLIER_BUILD),
        "names no withdrawn_build",
    ),
    (
        "publish-naming-a-withdrawn-build",
        releases_record_submission,
        promotion(change="publish", withdrawn_build=EARLIER_BUILD),
        "names no withdrawn_build",
    ),
    (
        "withdraw-without-a-withdrawn-build",
        releases_record_submission,
        withdrawal(withdrawn_build=None),
        "names its withdrawn_build",
    ),
    (
        "withdraw-naming-a-report",
        releases_record_submission,
        withdrawal(verification_report_sha256=REPORT_SHA256),
        "names no verification_report_sha256 or forced_reason",
    ),
    (
        "withdraw-naming-a-reason",
        releases_record_submission,
        withdrawal(forced_reason="Withdrawn after a bad promotion."),
        "names no verification_report_sha256 or forced_reason",
    ),
    (
        "withdraw-of-the-build-made-current",
        releases_record_submission,
        withdrawal(withdrawn_build=PROMOTED_BUILD),
        "cannot be the build current after the change",
    ),
    # The fields' own rules.
    (
        "reason-of-501-characters",
        releases_record_submission,
        promotion(forced_reason="r" * 501),
        "at most 500 characters",
    ),
    (
        "empty-reason",
        releases_record_submission,
        promotion(forced_reason=""),
        "blank",
    ),
    (
        "blank-reason",
        releases_record_submission,
        promotion(forced_reason="   "),
        "blank",
    ),
    *[
        (
            f"reason-with-{name}",
            releases_record_submission,
            promotion(forced_reason=reason),
            "control characters",
        )
        for name, reason in [
            ("nul", "a\x00b"),
            ("line-feed", "two\nlines"),
            ("trailing-line-feed", "one line\n"),
            ("delete", "a\x7fb"),
            ("next-line", "a\x85b"),
            ("line-separator", "a\u2028b"),
            ("paragraph-separator", "a\u2029b"),
        ]
    ],
    (
        "uppercase-report-digest",
        releases_record_submission,
        promotion(verification_report_sha256="A" * 64),
        "should match pattern",
    ),
    (
        "short-report-digest",
        releases_record_submission,
        promotion(verification_report_sha256="9" * 63),
        "should match pattern",
    ),
    (
        "previous-current-not-a-build-name",
        releases_record_submission,
        promotion(previous_current="../other"),
        "should match pattern",
    ),
    (
        "withdrawn-build-not-a-build-name",
        releases_record_submission,
        withdrawal(withdrawn_build="other/build"),
        "should match pattern",
    ),
    (
        "unknown-change",
        releases_record_submission,
        promotion(change="rollback"),
        "Input should be",
    ),
    (
        "field-left-out",
        releases_record_submission,
        {key: value for key, value in promotion().items() if key != "forced_reason"},
        "Field required",
    ),
    (
        "unknown-field",
        releases_record_submission,
        promotion(reason="An unknown field."),
        "Extra inputs are not permitted",
    ),
    # Only a releases-record submission names a promotion.
    (
        "calibration-diagnostics",
        calibration_submission,
        promotion(),
        "only releases-record submissions name provenance.promotion",
    ),
    (
        "orrery-inputs",
        orrery_submission,
        promotion(),
        "only releases-record submissions name provenance.promotion",
    ),
]


@pytest.mark.parametrize(
    ("make_request", "promotion_document", "refusal"),
    [case[1:] for case in PROMOTION_CASES],
    ids=[case[0] for case in PROMOTION_CASES],
)
def test_promotion_rules(
    make_request: Any, promotion_document: dict[str, Any], refusal: str | None
) -> None:
    submission = make_request()
    submission["provenance"]["promotion"] = promotion_document

    messages = validation_messages(submission)

    if refusal is None:
        assert messages == []
        request = SubmissionRequest.model_validate(submission)
        assert request.provenance.model_dump(mode="json")["promotion"] == (
            promotion_document
        )
    else:
        assert any(refusal in message for message in messages), messages
