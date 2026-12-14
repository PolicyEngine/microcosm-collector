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
    ROLE_RULES,
    SUBMISSION_STATUSES,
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


US_RELEASE = "microcosm-us-2024"
US_BUILD = "us-cps-calibration-attempt-20261120T101500Z-3b3de63a"
BUILD_MODEL_VERSION = "1.400.0"
MEASURED_MODEL_VERSION = "1.459.0"
DRIFT_REPORT_SHA256 = "9" * 64
# The emitter's drift_folder: package and version joined by "_" in one segment.
DRIFT_FOLDER = f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us_{MEASURED_MODEL_VERSION}"


def drift_report_submission(**changes: Any) -> dict[str, Any]:
    """A drift report of ``US_BUILD`` under policyengine-us 1.459.0."""

    submission: dict[str, Any] = {
        "contract_version": 1,
        "kind": "drift-report",
        "licensed_data": False,
        "provenance": {
            "run_id": "us-drift-20261208T060000Z",
            "build_id": US_BUILD,
            "country_code": "US",
            "release": US_RELEASE,
            "huggingface": {
                "repo": "policyengine/populace-us",
                # The commit that added the drift folder.
                "commit": "1111111111111111111111111111111111111111",
                "folder": DRIFT_FOLDER,
            },
            "models": {
                "build": {"package": "policyengine-us", "version": BUILD_MODEL_VERSION},
                "measured": {
                    "package": "policyengine-us",
                    "version": MEASURED_MODEL_VERSION,
                },
            },
        },
        "files": [
            {
                "name": "drift_report.json",
                "role": "drift_report",
                "size": 4096,
                "sha256": DRIFT_REPORT_SHA256,
            }
        ],
    }
    submission.update(changes)
    return submission


def test_accepts_a_drift_report_naming_its_build_and_both_model_versions() -> None:
    assert "drift-report" in ROLE_RULES

    request = SubmissionRequest.model_validate(drift_report_submission())

    assert request.kind == "drift-report"
    assert [file.role for file in request.files] == ["drift_report"]
    models = request.provenance.models
    assert models is not None
    assert (models.build.package, models.build.version) == (
        "policyengine-us",
        BUILD_MODEL_VERSION,
    )
    assert (models.measured.package, models.measured.version) == (
        "policyengine-us",
        MEASURED_MODEL_VERSION,
    )


def test_a_drift_report_submission_holds_exactly_one_report() -> None:
    submission = drift_report_submission()
    submission["files"].append({**submission["files"][0], "name": "drift-copy.json"})

    with pytest.raises(ValidationError, match="exactly 1 drift_report"):
        SubmissionRequest.model_validate(submission)


def test_a_drift_report_is_at_most_64_mib() -> None:
    submission = drift_report_submission()
    submission["files"][0]["size"] = 64 * 1024 * 1024

    SubmissionRequest.model_validate(submission)

    submission["files"][0]["size"] += 1
    with pytest.raises(ValidationError, match="exceeds the drift_report limit"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("huggingface", "drift-report submissions need Hugging Face provenance"),
        ("release", "drift-report submissions need a release"),
        ("models", "drift-report submissions need provenance.models"),
    ],
)
def test_a_drift_report_submission_names_its_repo_release_and_models(
    field: str, message: str
) -> None:
    submission = drift_report_submission()
    submission["provenance"][field] = None

    with pytest.raises(ValidationError, match=message):
        SubmissionRequest.model_validate(submission)


def test_a_drift_report_submission_may_not_leave_out_its_models() -> None:
    submission = drift_report_submission()
    del submission["provenance"]["models"]

    with pytest.raises(ValidationError, match="need provenance.models"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "submission",
    [calibration_submission(), orrery_submission(), releases_record_submission()],
    ids=["calibration-diagnostics", "orrery-inputs", "releases-record"],
)
@pytest.mark.parametrize(
    "models",
    [None, drift_report_submission()["provenance"]["models"]],
    ids=["null", "object"],
)
def test_only_drift_report_submissions_name_models(
    submission: dict[str, Any], models: Any
) -> None:
    submission = deepcopy(submission)
    submission["provenance"]["models"] = models

    with pytest.raises(
        ValidationError, match="only drift-report submissions name provenance.models"
    ):
        SubmissionRequest.model_validate(submission)


def test_a_drift_report_measures_the_build_s_own_model_package() -> None:
    submission = drift_report_submission()
    submission["provenance"]["models"]["build"]["package"] = "policyengine-uk"

    with pytest.raises(ValidationError, match="must be the same package"):
        SubmissionRequest.model_validate(submission)


def test_a_drift_report_measures_another_model_version() -> None:
    submission = drift_report_submission()
    submission["provenance"]["models"]["build"]["version"] = MEASURED_MODEL_VERSION

    with pytest.raises(ValidationError, match="must differ from the build's"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "folder",
    [
        f"releases/{US_RELEASE}/{US_BUILD}",
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us_{BUILD_MODEL_VERSION}",
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-uk_{MEASURED_MODEL_VERSION}",
        f"drift/microcosm-us-2025/{US_BUILD}/policyengine-us_{MEASURED_MODEL_VERSION}",
        f"drift/{US_RELEASE}/us-cps-calibration-attempt-other/policyengine-us_"
        f"{MEASURED_MODEL_VERSION}",
        # Package and version as two folders, not the emitter's one.
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us/{MEASURED_MODEL_VERSION}",
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us-{MEASURED_MODEL_VERSION}",
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us",
        f"drift/{US_RELEASE}/{US_BUILD}/{MEASURED_MODEL_VERSION}",
        f"{DRIFT_FOLDER}/extra",
        f"Drift/{US_RELEASE}/{US_BUILD}/policyengine-us_{MEASURED_MODEL_VERSION}",
    ],
)
def test_a_drift_report_submission_names_its_drift_folder(folder: str) -> None:
    submission = drift_report_submission()
    submission["provenance"]["huggingface"]["folder"] = folder

    with pytest.raises(
        ValidationError,
        match=r"folder must be drift/<release>/<build_id>/<package>_<version>",
    ):
        SubmissionRequest.model_validate(submission)


def with_measured_model(package: str, version: str) -> dict[str, Any]:
    """A drift report submission measured under ``package`` ``version``, in
    the folder the emitter writes for them."""

    submission = drift_report_submission()
    submission["provenance"]["models"]["build"]["package"] = package
    submission["provenance"]["models"]["measured"] = {
        "package": package,
        "version": version,
    }
    submission["provenance"]["huggingface"]["folder"] = (
        f"drift/{US_RELEASE}/{US_BUILD}/{package}_{version}"
    )
    return submission


# A 63-character normalized version: "1" then 31 ".0" groups.
LONG_MODEL_VERSION = "1" + ".0" * 31


def test_a_drift_folder_s_model_segment_may_be_128_characters() -> None:
    package = "p" * (128 - len("_") - len(LONG_MODEL_VERSION))

    request = SubmissionRequest.model_validate(
        with_measured_model(package, LONG_MODEL_VERSION)
    )

    assert request.provenance.huggingface is not None
    assert request.provenance.huggingface.folder.endswith(
        f"/{package}_{LONG_MODEL_VERSION}"
    )


def test_a_drift_folder_s_model_segment_is_at_most_128_characters() -> None:
    # Each folder segment, as the emitter's identifier rule, is at most 128
    # characters, so a package and version this long can't name a folder.
    package = "p" * (129 - len("_") - len(LONG_MODEL_VERSION))

    with pytest.raises(ValidationError, match="String should match pattern"):
        SubmissionRequest.model_validate(
            with_measured_model(package, LONG_MODEL_VERSION)
        )


def test_a_drift_folder_never_holds_an_equals_sign() -> None:
    submission = drift_report_submission()
    submission["provenance"]["huggingface"]["folder"] = (
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us=={MEASURED_MODEL_VERSION}"
    )

    with pytest.raises(ValidationError, match="String should match pattern"):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "package",
    [
        "PolicyEngine-US",
        "policyengine_us",
        "policyengine.us",
        "-policyengine-us",
        "policyengine-us-",
        "policyengine--us",
        "",
        "a" * 129,
    ],
)
def test_model_packages_are_normalized_distribution_names(package: str) -> None:
    submission = drift_report_submission()
    for side in ("build", "measured"):
        submission["provenance"]["models"][side]["package"] = package

    with pytest.raises(
        ValidationError, match="String should (match pattern|have at most)"
    ):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "version",
    [
        "v1.459.0",
        "1.459.0+local",
        "1!1.459.0",
        "1.459.0-rc1",
        "1.459.0.RC1",
        "1..459",
        "1.459.",
        "",
        "1." + "0" * 64,
        # Leading zeros: PEP 440 reads 1.459.00 as 1.459.0, so neither is
        # normalized and one version could be spelled two ways.
        "01.459.0",
        "1.0459.0",
        "1.459.00",
        "1.459.0rc01",
        "1.459.0.post01",
        "1.459.0.dev01",
    ],
)
def test_model_versions_are_normalized_public_versions(version: str) -> None:
    submission = drift_report_submission()
    submission["provenance"]["models"]["measured"]["version"] = version

    with pytest.raises(
        ValidationError, match="String should (match pattern|have at most)"
    ):
        SubmissionRequest.model_validate(submission)


@pytest.mark.parametrize(
    "version",
    [
        "2",
        "0.1.0",
        "1.459.0rc1",
        "1.459.0a2",
        "1.459.0b3",
        "1.459.0.post1",
        "2.0.dev4",
        "10.460.100",
    ],
)
def test_model_versions_may_be_pre_post_or_development_releases(version: str) -> None:
    submission = drift_report_submission()
    submission["provenance"]["models"]["measured"]["version"] = version
    submission["provenance"]["huggingface"]["folder"] = (
        f"drift/{US_RELEASE}/{US_BUILD}/policyengine-us_{version}"
    )

    request = SubmissionRequest.model_validate(submission)

    assert request.provenance.models is not None
    assert request.provenance.models.measured.version == version


def test_refuses_unknown_fields_in_drift_models() -> None:
    submission = drift_report_submission()
    submission["provenance"]["models"]["measured"]["wheel"] = "x"

    with pytest.raises(ValidationError):
        SubmissionRequest.model_validate(submission)


def test_a_drift_report_s_models_are_hashed_into_its_submission_id() -> None:
    submission = drift_report_submission()
    expected_document = {
        "contract_version": 1,
        "kind": "drift-report",
        "licensed_data": False,
        "provenance": submission["provenance"],
        "files": submission["files"],
    }

    request = SubmissionRequest.model_validate(submission)

    assert derive_submission_id(request) == (
        "sub-" + hashlib.sha256(canonical_json(expected_document)).hexdigest()[:32]
    )
    assert request.provenance.to_document() == submission["provenance"]


def test_other_kinds_record_exactly_their_five_provenance_keys() -> None:
    for submission in (
        calibration_submission(),
        orrery_submission(),
        releases_record_submission(),
    ):
        request = SubmissionRequest.model_validate(submission)

        assert request.provenance.to_document() == submission["provenance"]
        assert "models" not in request.provenance.to_document()
        # Any caller that dumps the model gets the same five keys.
        assert request.provenance.model_dump(mode="json") == submission["provenance"]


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
