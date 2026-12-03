// Drift reports in the calibration tree store: the report format the
// collector accepts, where each report's document goes, and the drift
// manifest listing every report of each build under each measured model
// version.
import { expect, test } from "bun:test";
import { existsSync } from "node:fs";
import { join } from "node:path";

const DRIFT_MODULE = join(import.meta.dir, "calibration-drift.ts");
const RELEASE = "microcosm-us-2024";
const BUILD = "us-cps-calibration-attempt-20261120T101500Z-3b3de63a";
const OTHER_BUILD = "us-cps-calibration-attempt-20261201T000000Z-0a1b2c3d";
const SUBMISSION = `sub-${"a".repeat(32)}`;
const LATER_SUBMISSION = `sub-${"b".repeat(32)}`;
const HF_COMMIT = "1".repeat(40);
const SHA256 = "9".repeat(64);

// While the module is missing, each test fails on its first assertion.
async function driftModule() {
  expect(existsSync(DRIFT_MODULE)).toBe(true);
  return await import("./calibration-drift");
}

// The collector's example report (contracts/drift-report/example.json).
function report(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    schema_version: 1,
    country_code: "US",
    release: RELEASE,
    build_id: BUILD,
    models: {
      build: { package: "policyengine-us", version: "1.400.0" },
      measured: { package: "policyengine-us", version: "1.459.0" },
    },
    year: 2024,
    computed_at: "2026-12-08T06:00:00Z",
    headline_totals: [
      { name: "household_net_income", build_model_value: 15120000000000.0, measured_model_value: 15134000000000.0 },
      { name: "snap", build_model_value: 99800000000.0, measured_model_value: 101200000000.0 },
    ],
    targets: [
      {
        name: "irs.soi.adjusted_gross_income.all_returns@2024",
        target_value: 15400000000000.0,
        build_model_value: 15381000000000.0,
        measured_model_value: 15381000000000,
      },
    ],
    not_measured: [
      {
        name: "jct.tax_expenditures.salt_deduction@2024",
        reason: "One of the 11 JCT tax-expenditure targets, which drift reports do not measure.",
      },
    ],
    ...overrides,
  };
}

interface ReportRecordOptions {
  buildId?: string;
  measuredModelVersion?: string;
  submissionId?: string;
  computedAt?: string;
  acceptedAt?: string;
  sha256?: string;
}

// What the publication adds to the manifest for one stored report.
async function reportRecord(options: ReportRecordOptions = {}) {
  const drift = await driftModule();
  const buildId = options.buildId ?? BUILD;
  const measuredModelVersion = options.measuredModelVersion ?? "1.459.0";
  const submissionId = options.submissionId ?? SUBMISSION;
  return {
    country: "us" as const,
    release: RELEASE,
    buildId,
    modelPackage: "policyengine-us",
    measuredModelVersion,
    entry: {
      submissionId,
      buildModelVersion: "1.400.0",
      year: 2024,
      computedAt: options.computedAt ?? "2026-12-08T06:00:00Z",
      acceptedAt: options.acceptedAt ?? "2026-12-08T06:05:00Z",
      hfRepo: "policyengine/populace-us",
      hfCommitSha: HF_COMMIT,
      hfFolder: `drift/${RELEASE}/${buildId}/policyengine-us_${measuredModelVersion}`,
      path: drift.calibrationDriftReportPath({
        country: "us",
        release: RELEASE,
        buildId,
        modelPackage: "policyengine-us",
        measuredModelVersion,
        submissionId,
      }),
      sha256: options.sha256 ?? SHA256,
      bytes: 2048,
    },
  };
}

// Where each report goes -----------------------------------------------------------

test("each report's document is named by its country, build, measured model version and submission", async () => {
  const drift = await driftModule();

  expect(drift.CALIBRATION_DRIFT_MANIFEST_PATH).toBe("calibration-drift/manifest.json");
  expect(drift.calibrationDriftReportPath({
    country: "us",
    release: RELEASE,
    buildId: BUILD,
    modelPackage: "policyengine-us",
    measuredModelVersion: "1.459.0",
    submissionId: SUBMISSION,
  })).toBe(`calibration-drift/us/${RELEASE}/${BUILD}/policyengine-us_1.459.0/${SUBMISSION}.json`);
});

test.each([
  ["a country not registered", { country: "fr" }],
  ["a release that leaves its folder", { release: ".." }],
  ["a build with a slash", { buildId: "a/b" }],
  ["a package that is not normalized", { modelPackage: "PolicyEngine_US" }],
  ["a version with a local part", { measuredModelVersion: "1.459.0+local" }],
  ["a submission that is not a submission ID", { submissionId: "sub-1" }],
])("no document path is given for %s", async (_case, override) => {
  const drift = await driftModule();

  expect(() => drift.calibrationDriftReportPath({
    country: "us",
    release: RELEASE,
    buildId: BUILD,
    modelPackage: "policyengine-us",
    measuredModelVersion: "1.459.0",
    submissionId: SUBMISSION,
    ...override,
  } as never)).toThrow();
});

// The report format ------------------------------------------------------------------

test("the format accepts the collector's example report", async () => {
  const drift = await driftModule();

  const parsed = drift.parseCalibrationDriftReport(report());

  expect(parsed.release).toBe(RELEASE);
  expect(parsed.build_id).toBe(BUILD);
  expect(parsed.models.measured).toEqual({ package: "policyengine-us", version: "1.459.0" });
  expect(parsed.targets).toHaveLength(1);
  expect(parsed.not_measured).toHaveLength(1);
});

test("the format reads a report from its UTF-8 bytes", async () => {
  const drift = await driftModule();
  const bytes = new TextEncoder().encode(JSON.stringify(report()));

  expect(drift.parseCalibrationDriftReportBytes(bytes).build_id).toBe(BUILD);
  expect(() => drift.parseCalibrationDriftReportBytes(new Uint8Array([0xff, 0xfe]))).toThrow(
    drift.CalibrationDriftRefusedError,
  );
  expect(() => drift.parseCalibrationDriftReportBytes(new TextEncoder().encode("{"))).toThrow(
    drift.CalibrationDriftRefusedError,
  );
});

const firstTarget = (report().targets as Array<Record<string, unknown>>)[0];

test.each([
  ["an unknown field", { unexpected: true }],
  ["a missing field", { year: undefined }],
  ["another schema version", { schema_version: 2 }],
  ["a lower-case country code", { country_code: "us" }],
  ["a release that is not one folder name", { release: "a/b" }],
  ["models of two packages", {
    models: {
      build: { package: "policyengine-us", version: "1.400.0" },
      measured: { package: "policyengine-uk", version: "1.459.0" },
    },
  }],
  ["one model version twice", {
    models: {
      build: { package: "policyengine-us", version: "1.459.0" },
      measured: { package: "policyengine-us", version: "1.459.0" },
    },
  }],
  ["a year that is not a whole number", { year: 2024.5 }],
  ["a computed time that is not UTC", { computed_at: "2026-12-08T06:00:00+01:00" }],
  ["a computed time that is no date", { computed_at: "2026-13-40T06:00:00Z" }],
  ["a computed time in year 0, which the collector refuses", { computed_at: "0000-01-01T00:00:00Z" }],
  ["no headline totals", { headline_totals: [] }],
  ["a headline total named twice", {
    headline_totals: [
      { name: "snap", build_model_value: 1, measured_model_value: 2 },
      { name: "snap", build_model_value: 1, measured_model_value: 2 },
    ],
  }],
  ["no measured targets", { targets: [] }],
  ["a value that is not a number", { targets: [{ ...firstTarget, target_value: "1" }] }],
  ["a value that is a boolean", { targets: [{ ...firstTarget, target_value: true }] }],
  ["a value too large for a double", { targets: [{ ...firstTarget, target_value: Number.POSITIVE_INFINITY }] }],
  ["a target name with a control character", { targets: [{ ...firstTarget, name: "a\u0007b" }] }],
  ["a target both measured and not", {
    not_measured: [{ name: firstTarget.name, reason: "Listed twice." }],
  }],
  ["a target without a reason for leaving it out", {
    not_measured: [{ name: "jct.tax_expenditures.salt_deduction@2024", reason: "" }],
  }],
])("the format refuses a report with %s", async (_case, overrides) => {
  const drift = await driftModule();
  const document = report(overrides);
  for (const [key, value] of Object.entries(overrides)) {
    if (value === undefined) delete document[key];
  }

  expect(() => drift.parseCalibrationDriftReport(document)).toThrow(drift.CalibrationDriftRefusedError);
});

// The collector's parser reads any year from 1 to 9999.
test.each(["0001-01-01T00:00:00Z", "0099-12-31T23:59:59.999999Z", "9999-12-31T23:59:59Z"])(
  "the format accepts a report computed at %s, as the collector does",
  async (computedAt) => {
    const drift = await driftModule();

    expect(() => drift.parseCalibrationDriftReport(report({ computed_at: computedAt }))).not.toThrow();
  },
);

// The drift manifest -----------------------------------------------------------------

test("an empty manifest has schema version 1 and no countries, and reads back", async () => {
  const drift = await driftModule();
  const empty = drift.emptyCalibrationDriftManifest();

  expect(empty).toEqual({ schemaVersion: 1, countries: {} });
  expect(drift.parseCalibrationDriftManifest(JSON.parse(drift.serializeCalibrationDriftManifest(empty))))
    .toEqual(empty);
});

test("a report is listed under its build and measured model version as the newest", async () => {
  const drift = await driftModule();
  const record = await reportRecord();

  const { manifest, added } = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), record);

  expect(added).toBe(true);
  expect(manifest.countries.us).toEqual({
    builds: [{
      release: RELEASE,
      buildId: BUILD,
      measuredVersions: [{
        modelPackage: "policyengine-us",
        measuredModelVersion: "1.459.0",
        newestSubmissionId: SUBMISSION,
        reports: [record.entry],
      }],
    }],
  });
  expect(drift.parseCalibrationDriftManifest(JSON.parse(drift.serializeCalibrationDriftManifest(manifest))))
    .toEqual(manifest);
});

test("every report of a build and model version is kept, newest computed first", async () => {
  const drift = await driftModule();
  const later = await reportRecord({ submissionId: LATER_SUBMISSION, computedAt: "2026-12-11T06:00:00Z" });
  const earlier = await reportRecord({ submissionId: SUBMISSION, computedAt: "2026-12-08T06:00:00Z" });

  // The earlier report is accepted last, as when an old submission is reprocessed.
  let manifest = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), later).manifest;
  manifest = drift.withCalibrationDriftReport(manifest, earlier).manifest;

  const [group] = manifest.countries.us!.builds[0].measuredVersions;
  expect(group.reports.map((entry) => entry.submissionId)).toEqual([LATER_SUBMISSION, SUBMISSION]);
  expect(group.newestSubmissionId).toBe(LATER_SUBMISSION);
});

test("reports computed at the same time are ordered by when they were accepted", async () => {
  const drift = await driftModule();
  const first = await reportRecord({ submissionId: LATER_SUBMISSION, acceptedAt: "2026-12-08T06:05:00Z" });
  const second = await reportRecord({ submissionId: SUBMISSION, acceptedAt: "2026-12-08T07:00:00Z" });

  let manifest = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), first).manifest;
  manifest = drift.withCalibrationDriftReport(manifest, second).manifest;

  expect(manifest.countries.us!.builds[0].measuredVersions[0].newestSubmissionId).toBe(SUBMISSION);
});

test("times are compared as times, not as text", async () => {
  const drift = await driftModule();
  // As text, "06:00:00Z" sorts after "06:00:00.500000Z".
  const whole = await reportRecord({ submissionId: SUBMISSION, computedAt: "2026-12-08T06:00:00Z" });
  const fraction = await reportRecord({ submissionId: LATER_SUBMISSION, computedAt: "2026-12-08T06:00:00.500000Z" });

  let manifest = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), whole).manifest;
  manifest = drift.withCalibrationDriftReport(manifest, fraction).manifest;

  expect(manifest.countries.us!.builds[0].measuredVersions[0].newestSubmissionId).toBe(LATER_SUBMISSION);
});

test("each measured model version and each build is listed apart", async () => {
  const drift = await driftModule();
  const records = [
    await reportRecord(),
    await reportRecord({ submissionId: LATER_SUBMISSION, measuredModelVersion: "1.460.0" }),
    await reportRecord({ submissionId: `sub-${"c".repeat(32)}`, buildId: OTHER_BUILD }),
  ];

  const manifest = records.reduce(
    (current, record) => drift.withCalibrationDriftReport(current, record).manifest,
    drift.emptyCalibrationDriftManifest(),
  );

  const builds = manifest.countries.us!.builds;
  expect(builds.map((build) => build.buildId).sort()).toEqual([BUILD, OTHER_BUILD].sort());
  const build = builds.find((candidate) => candidate.buildId === BUILD)!;
  expect(build.measuredVersions.map((group) => group.measuredModelVersion).sort()).toEqual(["1.459.0", "1.460.0"]);
});

test("adding a report already listed changes nothing", async () => {
  const drift = await driftModule();
  const record = await reportRecord();
  const once = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), record).manifest;

  const again = drift.withCalibrationDriftReport(once, await reportRecord());

  expect(again.added).toBe(false);
  expect(drift.serializeCalibrationDriftManifest(again.manifest)).toBe(drift.serializeCalibrationDriftManifest(once));
});

// A submission ID names one submission, so a manifest listing it with other
// details disagrees with the store; that is no fault of the report.
test("a submission listed with other details is a listing conflict, not a refusal", async () => {
  const drift = await driftModule();
  const once = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), await reportRecord()).manifest;

  for (const record of [
    await reportRecord({ sha256: "8".repeat(64) }),
    await reportRecord({ measuredModelVersion: "1.460.0" }),
  ]) {
    const error = thrownBy(() => drift.withCalibrationDriftReport(once, record));
    expect(error).not.toBeInstanceOf(drift.CalibrationDriftRefusedError);
    expect((error as Error).constructor).toBe(drift.CalibrationDriftListingConflictError);
  }
});

function thrownBy(run: () => unknown): unknown {
  try {
    run();
  } catch (error) {
    return error;
  }
  return undefined;
}

async function storedManifest(): Promise<Record<string, any>> {
  const drift = await driftModule();
  const manifest = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), await reportRecord()).manifest;
  return JSON.parse(drift.serializeCalibrationDriftManifest(manifest));
}

test.each([
  ["another schema version", (stored: Record<string, any>) => { stored.schemaVersion = 2; }],
  ["an unknown key", (stored: Record<string, any>) => { stored.drift = {}; }],
  ["a country not registered", (stored: Record<string, any>) => {
    stored.countries.fr = stored.countries.us;
  }],
  ["a newest report that is not the newest", (stored: Record<string, any>) => {
    stored.countries.us.builds[0].measuredVersions[0].newestSubmissionId = LATER_SUBMISSION;
  }],
  ["a path that is not the report's", (stored: Record<string, any>) => {
    stored.countries.us.builds[0].measuredVersions[0].reports[0].path = "calibration-drift/us/other.json";
  }],
  ["a digest that is not SHA-256", (stored: Record<string, any>) => {
    stored.countries.us.builds[0].measuredVersions[0].reports[0].sha256 = "abc";
  }],
  ["a measured version without reports", (stored: Record<string, any>) => {
    stored.countries.us.builds[0].measuredVersions[0].reports = [];
  }],
  ["a build listed twice", (stored: Record<string, any>) => {
    stored.countries.us.builds.push(structuredClone(stored.countries.us.builds[0]));
  }],
])("the manifest reader refuses %s", async (_case, change) => {
  const drift = await driftModule();
  const stored = await storedManifest();
  change(stored);

  expect(() => drift.parseCalibrationDriftManifest(stored)).toThrow();
});
