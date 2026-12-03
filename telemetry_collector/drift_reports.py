"""The drift report file format: what a ``drift-report`` submission's one file holds.

A drift report measures one published build under one newer version of its
country model package: headline totals and every calibration target, each
computed with the build's weights under both versions. Microcosm's drift
command is to write it and the emitter to submit it. The drift handler
(``telemetry_collector.calibration_drift``) reads it with
``parse_drift_report`` and writes it to the calibration tree Blob store. ``docs/artifact-submissions.md`` ("Drift reports")
describes it, and ``contracts/drift-report/drift-report.schema.json`` is its
JSON Schema, written from these models by
``tools/update-drift-report-schema.py``.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from telemetry_collector.submissions import (
    BUILD_IDENTIFIER_PATTERN,
    DRIFT_REPORT_KIND,
    ROLE_RULES,
    DriftModels,
)

#: The drift_report role's limit, which intake checks against the declared size.
MAX_DRIFT_REPORT_BYTES = ROLE_RULES[DRIFT_REPORT_KIND][
    "drift_report"
].maximum_file_bytes
CONTRACT_DIR = Path(__file__).resolve().parents[1] / "contracts" / "drift-report"
DRIFT_REPORT_SCHEMA_PATH = CONTRACT_DIR / "drift-report.schema.json"
DRIFT_REPORT_EXAMPLE_PATH = CONTRACT_DIR / "example.json"
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
#: UTC with a ``Z``, to the second or with up to six fractional digits.
UTC_TIMESTAMP_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"
)
HEADLINE_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,127}$"
#: Names and reasons hold no control characters (U+0000 to U+001F, U+007F to
#: U+009F) and no line or paragraph separator (U+2028, U+2029).
TEXT_PATTERN = r"^[^\x00-\x1F\x7F-\x9F\u2028\u2029]+$"
MAX_TARGET_NAME_CHARACTERS = 1024
MAX_REASON_CHARACTERS = 500

#: A finite JSON number: an integer or a float, never a boolean, NaN or
#: infinity.
Value = Annotated[float, Field(allow_inf_nan=False)]


class DriftReportRefusedError(ValueError):
    """The bytes are not a drift report this format accepts."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class HeadlineTotal(_Strict):
    """One headline total, such as household net income, under both versions."""

    name: str = Field(pattern=HEADLINE_NAME_PATTERN)
    build_model_value: Value
    measured_model_value: Value


class MeasuredTarget(_Strict):
    """One calibration target: its value, and the build's estimate of it
    under each model version."""

    name: str = Field(
        min_length=1, max_length=MAX_TARGET_NAME_CHARACTERS, pattern=TEXT_PATTERN
    )
    target_value: Value
    build_model_value: Value
    measured_model_value: Value


class NotMeasuredTarget(_Strict):
    """A calibration target the report leaves out, and why."""

    name: str = Field(
        min_length=1, max_length=MAX_TARGET_NAME_CHARACTERS, pattern=TEXT_PATTERN
    )
    reason: str = Field(
        min_length=1, max_length=MAX_REASON_CHARACTERS, pattern=TEXT_PATTERN
    )


class DriftReport(_Strict):
    """A drift report, format version 1."""

    model_config = ConfigDict(
        title="Microcosm drift report",
        json_schema_extra={"$schema": JSON_SCHEMA_DIALECT},
    )

    schema_version: StrictInt = Field(ge=1, le=1)
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    release: str = Field(pattern=BUILD_IDENTIFIER_PATTERN)
    build_id: str = Field(pattern=BUILD_IDENTIFIER_PATTERN)
    models: DriftModels
    year: StrictInt = Field(ge=1900, le=2200)
    computed_at: str = Field(pattern=UTC_TIMESTAMP_PATTERN)
    headline_totals: list[HeadlineTotal] = Field(min_length=1)
    targets: list[MeasuredTarget] = Field(min_length=1)
    not_measured: list[NotMeasuredTarget]

    @field_validator("computed_at")
    @classmethod
    def computed_at_is_a_real_time(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def names_each_total_and_target_once(self) -> DriftReport:
        headline_names = Counter(total.name for total in self.headline_totals)
        repeated = sorted(name for name, count in headline_names.items() if count > 1)
        if repeated:
            raise ValueError(f"headline totals named more than once: {repeated[:5]}")
        target_names = Counter(
            [target.name for target in self.targets]
            + [target.name for target in self.not_measured]
        )
        repeated = sorted(name for name, count in target_names.items() if count > 1)
        if repeated:
            raise ValueError(
                f"targets listed more than once, measured or not: {repeated[:5]}"
            )
        return self


def drift_report_json_schema() -> dict[str, Any]:
    """The format's JSON Schema, as ``DRIFT_REPORT_SCHEMA_PATH`` holds it."""

    return DriftReport.model_json_schema()


def _refuse(message: str) -> DriftReportRefusedError:
    return DriftReportRefusedError(f"drift report: {message}")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("a key is repeated within an object")
    return document


def _no_constant(constant: str) -> None:
    # Python's json reads NaN and Infinity; JSON has neither.
    raise ValueError(f"{constant} is not JSON")


def _document(content: bytes) -> Any:
    if len(content) > MAX_DRIFT_REPORT_BYTES:
        raise _refuse(f"larger than {MAX_DRIFT_REPORT_BYTES} bytes")
    try:
        text = content.decode("utf-8")
        return json.loads(
            text, object_pairs_hook=_unique_keys, parse_constant=_no_constant
        )
    except (ValueError, RecursionError) as error:
        # UnicodeDecodeError and JSONDecodeError are ValueErrors; a
        # RecursionError means nested more deeply than the decoder goes.
        raise _refuse(f"not strict UTF-8 JSON ({error})") from None


def parse_drift_report(content: bytes) -> DriftReport:
    """The drift report ``content`` holds; ``DriftReportRefusedError`` for
    anything the format refuses."""

    document = _document(content)
    try:
        return DriftReport.model_validate(document)
    except ValidationError as error:
        first = error.errors()[0]
        location = ".".join(str(part) for part in first["loc"]) or "document"
        raise _refuse(
            f"{error.error_count()} problem(s); first at {location}: {first['msg']}"
        ) from None
