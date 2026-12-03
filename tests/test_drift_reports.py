"""The drift report file format (docs/artifact-submissions.md, "Drift reports")."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import jsonschema
import pytest

from telemetry_collector.drift_reports import (
    DRIFT_REPORT_EXAMPLE_PATH,
    DRIFT_REPORT_SCHEMA_PATH,
    MAX_DRIFT_REPORT_BYTES,
    DriftReportRefusedError,
    drift_report_json_schema,
    parse_drift_report,
)
from telemetry_collector.submissions import MEBIBYTE, ROLE_RULES


def example() -> dict[str, Any]:
    return json.loads(DRIFT_REPORT_EXAMPLE_PATH.read_text(encoding="utf-8"))


def encoded(document: Any) -> bytes:
    return json.dumps(document).encode()


def test_the_example_report_is_a_valid_drift_report() -> None:
    report = parse_drift_report(DRIFT_REPORT_EXAMPLE_PATH.read_bytes())

    assert report.schema_version == 1
    assert (report.country_code, report.release) == ("US", "microcosm-us-2024")
    assert report.models.build.version == "1.400.0"
    assert report.models.measured.version == "1.459.0"
    assert report.headline_totals and report.targets
    assert all(entry.reason for entry in report.not_measured)


def test_the_role_limit_is_the_parser_s_limit() -> None:
    assert MAX_DRIFT_REPORT_BYTES == 64 * MEBIBYTE
    assert ROLE_RULES["drift-report"]["drift_report"].maximum_file_bytes == (
        MAX_DRIFT_REPORT_BYTES
    )


def test_the_checked_in_json_schema_is_the_models_schema() -> None:
    # tools/update-drift-report-schema.py writes it from the code.
    checked_in = json.loads(DRIFT_REPORT_SCHEMA_PATH.read_text(encoding="utf-8"))

    assert checked_in == drift_report_json_schema()
    assert checked_in["$schema"] == "https://json-schema.org/draft/2020-12/schema"


def test_the_checked_in_json_schema_accepts_the_example_and_refuses_gaps() -> None:
    schema = json.loads(DRIFT_REPORT_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    without_targets = example()
    del without_targets["targets"]
    with_unknown_field = {**example(), "comment": "x"}

    assert list(validator.iter_errors(example())) == []
    assert list(validator.iter_errors(without_targets)) != []
    assert list(validator.iter_errors(with_unknown_field)) != []


def change(edit: Callable[[dict[str, Any]], None]) -> bytes:
    document = deepcopy(example())
    edit(document)
    return encoded(document)


def set_path(*keys: Any, value: Any) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        target: Any = document
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return edit


def delete(key: str) -> Callable[[dict[str, Any]], None]:
    def edit(document: dict[str, Any]) -> None:
        del document[key]

    return edit


def repeat_first_target(document: dict[str, Any]) -> None:
    document["targets"].append(deepcopy(document["targets"][0]))


def measure_a_target_listed_as_not_measured(document: dict[str, Any]) -> None:
    measured = deepcopy(document["targets"][0])
    measured["name"] = document["not_measured"][0]["name"]
    document["targets"].append(measured)


def repeat_first_headline_total(document: dict[str, Any]) -> None:
    document["headline_totals"].append(deepcopy(document["headline_totals"][0]))


def repeat_first_not_measured(document: dict[str, Any]) -> None:
    document["not_measured"].append(deepcopy(document["not_measured"][0]))


PLACEHOLDER_VALUE = 987654321


def with_raw_target_value(raw: bytes) -> bytes:
    """The example with its first target value written as ``raw``."""

    content = change(set_path("targets", 0, "target_value", value=PLACEHOLDER_VALUE))
    assert content.count(str(PLACEHOLDER_VALUE).encode()) == 1
    return content.replace(str(PLACEHOLDER_VALUE).encode(), raw)


REFUSED_DOCUMENTS = {
    "an unknown field": lambda: change(set_path("comment", value="x")),
    "schema version 2": lambda: change(set_path("schema_version", value=2)),
    "schema version true": lambda: change(set_path("schema_version", value=True)),
    "schema version 1.0": lambda: change(set_path("schema_version", value=1.0)),
    "no not_measured list": lambda: change(delete("not_measured")),
    "no targets": lambda: change(set_path("targets", value=[])),
    "no headline totals": lambda: change(set_path("headline_totals", value=[])),
    "a null value": lambda: change(
        set_path("targets", 0, "measured_model_value", value=None)
    ),
    "a value as text": lambda: change(
        set_path("targets", 0, "measured_model_value", value="1.0")
    ),
    "a value as a boolean": lambda: change(
        set_path("targets", 0, "target_value", value=True)
    ),
    "a target measured twice": lambda: change(repeat_first_target),
    "a target also listed as not measured": lambda: change(
        measure_a_target_listed_as_not_measured
    ),
    "a target listed twice as not measured": lambda: change(repeat_first_not_measured),
    "a headline total given twice": lambda: change(repeat_first_headline_total),
    "an empty target name": lambda: change(set_path("targets", 0, "name", value="")),
    "an empty reason": lambda: change(set_path("not_measured", 0, "reason", value="")),
    "a NUL in a target name": lambda: change(
        set_path("targets", 0, "name", value="usda.snap\u0000@2024")
    ),
    "a newline in a not-measured name": lambda: change(
        set_path("not_measured", 0, "name", value="jct\n@2024")
    ),
    "a control character in a reason": lambda: change(
        set_path("not_measured", 0, "reason", value="left out\u007f")
    ),
    "a next-line character in a target name": lambda: change(
        set_path("targets", 0, "name", value="usda.snap\u0085@2024")
    ),
    "a line separator in a reason": lambda: change(
        set_path("not_measured", 0, "reason", value="left\u2028out")
    ),
    "a paragraph separator in a not-measured name": lambda: change(
        set_path("not_measured", 0, "name", value="jct\u2029@2024")
    ),
    "a release ending in a line feed": lambda: change(
        set_path("release", value="microcosm-us-2024\n")
    ),
    "an unpaired surrogate in a target name": lambda: change(
        set_path("targets", 0, "name", value="usda.snap\ud800@2024")
    ),
    "a headline name with capitals": lambda: change(
        set_path("headline_totals", 0, "name", value="Household_Net_Income")
    ),
    "the same model version twice": lambda: change(
        set_path("models", "measured", "version", value="1.400.0")
    ),
    "two model packages": lambda: change(
        set_path("models", "build", "package", value="policyengine-uk")
    ),
    "a lower-case country": lambda: change(set_path("country_code", value="us")),
    "a release with a slash": lambda: change(set_path("release", value="a/b")),
    "a time with an offset": lambda: change(
        set_path("computed_at", value="2026-12-08T07:00:00+01:00")
    ),
    "a time that is not a date": lambda: change(
        set_path("computed_at", value="2026-13-08T06:00:00Z")
    ),
    "a year before 1900": lambda: change(set_path("year", value=1899)),
    "NaN": lambda: with_raw_target_value(b"NaN"),
    "Infinity": lambda: with_raw_target_value(b"Infinity"),
    "a number too large for a double": lambda: with_raw_target_value(b"1e400"),
    "a repeated key": lambda: b'{"schema_version": 1, ' + encoded(example())[1:],
    "a byte order mark": lambda: b"\xef\xbb\xbf" + encoded(example()),
    "invalid UTF-8": lambda: b'{"schema_version": 1, "release": "\xff"}',
    "a JSON array": lambda: b"[]",
    "a file over 64 MiB": lambda: (
        encoded(example())
        + b" " * (MAX_DRIFT_REPORT_BYTES - len(encoded(example())) + 1)
    ),
}


@pytest.mark.parametrize(
    "make_content", REFUSED_DOCUMENTS.values(), ids=REFUSED_DOCUMENTS
)
def test_a_report_breaking_the_format_is_refused(
    make_content: Callable[[], bytes],
) -> None:
    with pytest.raises(DriftReportRefusedError, match="^drift report: "):
        parse_drift_report(make_content())


def test_a_report_may_list_no_target_as_not_measured() -> None:
    report = parse_drift_report(change(set_path("not_measured", value=[])))

    assert report.not_measured == []


def test_values_may_be_integers_or_negative() -> None:
    report = parse_drift_report(
        change(set_path("targets", 0, "measured_model_value", value=-12))
    )

    assert report.targets[0].measured_model_value == -12
