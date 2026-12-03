"""Write the drift report format's JSON Schema from the code.

Run it after an intended change to ``telemetry_collector.drift_reports`` and
review the changed file:

    uv run python tools/update-drift-report-schema.py

It writes contracts/drift-report/drift-report.schema.json, which producers
such as Microcosm's drift command validate their reports against, and which
tests/test_drift_reports.py compares with the code.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from telemetry_collector.drift_reports import (  # noqa: E402
    DRIFT_REPORT_SCHEMA_PATH,
    drift_report_json_schema,
)


def main() -> None:
    DRIFT_REPORT_SCHEMA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DRIFT_REPORT_SCHEMA_PATH.write_text(
        json.dumps(drift_report_json_schema(), indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
