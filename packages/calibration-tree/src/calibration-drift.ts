// Drift reports in the calibration tree store.
//
// A drift report measures one published build under one newer version of its
// country model package: headline totals and every calibration target, each
// computed with the build's weights under both versions. The collector accepts
// it as a `drift-report` submission and stores the submitted bytes unchanged,
// one document per submission, written with the store's private access, at
//
//   calibration-drift/<country>/<release>/<build>/<package>_<version>/<submission ID>.json
//
// where `<package>_<version>` is the measured model version, as in the
// report's Hugging Face folder. A build measured under one version more than
// once (a re-run, or the build's side recomputed after the drift command
// changed) keeps every report. calibration-drift/manifest.json lists them:
//
//   {
//     "schemaVersion": 1,
//     "countries": {
//       "us": {
//         "builds": [{
//           "release": "...", "buildId": "...",
//           "measuredVersions": [{
//             "modelPackage": "policyengine-us", "measuredModelVersion": "1.459.0",
//             "newestSubmissionId": "sub-...",
//             "reports": [<CalibrationDriftReportEntry>, ...]
//           }]
//         }]
//       }
//     }
//   }
//
// Each measured version's reports are listed newest first: the latest
// computed, then the latest accepted, then by submission ID. The newest is
// the one to show. The tree manifest (calibration-trees/manifest.json) is a
// separate file and does not list drift reports.
//
// This module holds the report format, the paths and the manifest's rules;
// calibration-drift-blob.ts reads and writes the store.
import { isHfCommitSha, isSha256 } from "./calibration-tree-artifact";
import { isCountry, type MicrocosmCountry } from "./countries";

export const CALIBRATION_DRIFT_REPORT_SCHEMA_VERSION = 1 as const;
export const CALIBRATION_DRIFT_MANIFEST_SCHEMA_VERSION = 1 as const;
export const CALIBRATION_DRIFT_MANIFEST_PATH = "calibration-drift/manifest.json";
const DOCUMENT_PREFIX = "calibration-drift";

// The collector's rules (telemetry_collector/submissions.py and
// drift_reports.py), so a document it stored always reads back.
const IDENTIFIER_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const MODEL_PACKAGE_RE = /^[a-z0-9]+(-[a-z0-9]+)*$/;
const MAX_MODEL_PACKAGE_CHARACTERS = 128;
const VERSION_NUMBER = "(0|[1-9][0-9]*)";
const MODEL_VERSION_RE = new RegExp(
  `^${VERSION_NUMBER}(\\.${VERSION_NUMBER})*((a|b|rc)${VERSION_NUMBER})?` +
    `(\\.post${VERSION_NUMBER})?(\\.dev${VERSION_NUMBER})?$`,
);
const MAX_MODEL_VERSION_CHARACTERS = 64;
const SUBMISSION_ID_RE = /^sub-[0-9a-f]{32}$/;
const UTC_TIMESTAMP_RE = /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,6}))?Z$/;
const HEADLINE_NAME_RE = /^[a-z][a-z0-9_]{0,127}$/;
// No control characters and no line or paragraph separator.
const TEXT_RE = /^[^\u0000-\u001F\u007F-\u009F\u2028\u2029]+$/u;
const MAX_TARGET_NAME_CHARACTERS = 1024;
const MAX_REASON_CHARACTERS = 500;
const MIN_YEAR = 1900;
const MAX_YEAR = 2200;
const HF_REPO_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9][A-Za-z0-9._-]*$/;
const HF_FOLDER_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}(\/[A-Za-z0-9][A-Za-z0-9._-]{0,127})*$/;
const MAX_HF_FOLDER_CHARACTERS = 512;

const REPORT_KEYS = [
  "build_id",
  "computed_at",
  "country_code",
  "headline_totals",
  "models",
  "not_measured",
  "release",
  "schema_version",
  "targets",
  "year",
];
const ENTRY_KEYS = [
  "acceptedAt",
  "buildModelVersion",
  "bytes",
  "computedAt",
  "hfCommitSha",
  "hfFolder",
  "hfRepo",
  "path",
  "sha256",
  "submissionId",
  "year",
];

/** A report, manifest or path the drift rules refuse. */
export class CalibrationDriftRefusedError extends Error {}

/**
 * The manifest already lists the submission with other details, or under
 * another build or version. A submission ID names one submission, so the
 * manifest disagrees with the store; that is no fault of the report.
 */
export class CalibrationDriftListingConflictError extends Error {}

export interface CalibrationDriftModelVersion {
  package: string;
  version: string;
}

/** The version the build was made with, and the newer one it is measured under. */
export interface CalibrationDriftModels {
  build: CalibrationDriftModelVersion;
  measured: CalibrationDriftModelVersion;
}

export interface CalibrationDriftHeadlineTotal {
  name: string;
  build_model_value: number;
  measured_model_value: number;
}

export interface CalibrationDriftMeasuredTarget {
  name: string;
  target_value: number;
  build_model_value: number;
  measured_model_value: number;
}

export interface CalibrationDriftNotMeasuredTarget {
  name: string;
  reason: string;
}

/** A drift report, format version 1, as the collector stores it. */
export interface CalibrationDriftReport {
  schema_version: typeof CALIBRATION_DRIFT_REPORT_SCHEMA_VERSION;
  country_code: string;
  release: string;
  build_id: string;
  models: CalibrationDriftModels;
  year: number;
  computed_at: string;
  headline_totals: CalibrationDriftHeadlineTotal[];
  targets: CalibrationDriftMeasuredTarget[];
  not_measured: CalibrationDriftNotMeasuredTarget[];
}

/** One stored report, as the drift manifest lists it. */
export interface CalibrationDriftReportEntry {
  submissionId: string;
  buildModelVersion: string;
  year: number;
  /** When the drift command computed the report (its `computed_at`). */
  computedAt: string;
  /** When the collector accepted the submission. */
  acceptedAt: string;
  /** Where the report is on Hugging Face: the repo, the commit that added it, its folder. */
  hfRepo: string;
  hfCommitSha: string;
  hfFolder: string;
  /** The stored document, and the SHA-256 and byte count of its bytes. */
  path: string;
  sha256: string;
  bytes: number;
}

/** Every report of one build under one measured model version, newest first. */
export interface CalibrationDriftMeasuredVersion {
  modelPackage: string;
  measuredModelVersion: string;
  newestSubmissionId: string;
  reports: CalibrationDriftReportEntry[];
}

export interface CalibrationDriftBuild {
  release: string;
  buildId: string;
  measuredVersions: CalibrationDriftMeasuredVersion[];
}

export interface CalibrationDriftCountryManifest {
  builds: CalibrationDriftBuild[];
}

export interface CalibrationDriftManifest {
  schemaVersion: typeof CALIBRATION_DRIFT_MANIFEST_SCHEMA_VERSION;
  countries: Partial<Record<MicrocosmCountry, CalibrationDriftCountryManifest>>;
}

/** Where one report goes: its build, its measured model version and its entry. */
export interface CalibrationDriftReportRecord {
  country: MicrocosmCountry;
  release: string;
  buildId: string;
  modelPackage: string;
  measuredModelVersion: string;
  entry: CalibrationDriftReportEntry;
}

export interface CalibrationDriftReportLocation {
  country: MicrocosmCountry;
  release: string;
  buildId: string;
  modelPackage: string;
  measuredModelVersion: string;
  submissionId: string;
}

function refuse(message: string): never {
  throw new CalibrationDriftRefusedError(message);
}

function exactObject(value: unknown, keys: readonly string[], label: string): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) refuse(`${label} must be an object.`);
  const present = Object.keys(value).sort();
  const expected = [...keys].sort();
  if (present.length !== expected.length || present.some((key, index) => key !== expected[index])) {
    refuse(`${label} must have exactly ${expected.join(", ")}.`);
  }
  return value as Record<string, unknown>;
}

function list(value: unknown, label: string, minimum: number): unknown[] {
  if (!Array.isArray(value)) refuse(`${label} must be a list.`);
  if (value.length < minimum) refuse(`${label} must list at least ${minimum}.`);
  return value;
}

function matching(value: unknown, pattern: RegExp, label: string, maximum = Infinity): string {
  if (typeof value !== "string" || !pattern.test(value) || [...value].length > maximum) {
    refuse(`${label} is not valid.`);
  }
  return value;
}

function text(value: unknown, label: string, maximum: number): string {
  if (typeof value !== "string" || !TEXT_RE.test(value) || [...value].length > maximum) {
    refuse(`${label} must be 1 to ${maximum} characters without control characters.`);
  }
  return value;
}

function finite(value: unknown, label: string): number {
  if (typeof value !== "number" || !Number.isFinite(value)) refuse(`${label} must be a finite number.`);
  return value;
}

function wholeNumber(value: unknown, label: string, minimum: number, maximum: number): number {
  if (!Number.isSafeInteger(value) || (value as number) < minimum || (value as number) > maximum) {
    refuse(`${label} must be a whole number from ${minimum} to ${maximum}.`);
  }
  return value as number;
}

/**
 * A UTC time's milliseconds and the microseconds beyond them, or null. Years
 * run from 1 to 9999, as Python's datetime reads them.
 */
function utcTime(value: string): [number, number] | null {
  const match = UTC_TIMESTAMP_RE.exec(value);
  if (!match) return null;
  const [year, month, day, hour, minute, second] = match.slice(1, 7).map(Number);
  if (year < 1) return null;
  const fraction = (match[7] ?? "").padEnd(6, "0");
  // Date.UTC would read years 0 to 99 as 1900 to 1999; setUTCFullYear doesn't.
  const date = new Date(0);
  date.setUTCFullYear(year, month - 1, day);
  date.setUTCHours(hour, minute, second, Number(fraction.slice(0, 3)));
  const milliseconds = date.getTime();
  if (
    date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day ||
    date.getUTCHours() !== hour || date.getUTCMinutes() !== minute || date.getUTCSeconds() !== second
  ) {
    return null;
  }
  return [milliseconds, Number(fraction.slice(3))];
}

function utcTimestamp(value: unknown, label: string): string {
  if (typeof value !== "string" || utcTime(value) === null) refuse(`${label} must be a UTC time ending in Z.`);
  return value;
}

function compareTimes(left: string, right: string): number {
  const [leftMilliseconds, leftMicroseconds] = utcTime(left)!;
  const [rightMilliseconds, rightMicroseconds] = utcTime(right)!;
  return leftMilliseconds - rightMilliseconds || leftMicroseconds - rightMicroseconds;
}

function uniqueNames(names: string[], label: string): void {
  const seen = new Set<string>();
  for (const name of names) {
    if (seen.has(name)) refuse(`${label} names ${name} more than once.`);
    seen.add(name);
  }
}

function parseModelVersion(value: unknown, label: string): CalibrationDriftModelVersion {
  const model = exactObject(value, ["package", "version"], label);
  return {
    package: matching(model.package, MODEL_PACKAGE_RE, `${label}.package`, MAX_MODEL_PACKAGE_CHARACTERS),
    version: matching(model.version, MODEL_VERSION_RE, `${label}.version`, MAX_MODEL_VERSION_CHARACTERS),
  };
}

/** Checks a drift report read from JSON, by the collector's rules. */
export function parseCalibrationDriftReport(value: unknown): CalibrationDriftReport {
  const report = exactObject(value, REPORT_KEYS, "A drift report");
  if (report.schema_version !== CALIBRATION_DRIFT_REPORT_SCHEMA_VERSION) {
    refuse(`Drift report schema ${String(report.schema_version)} is not supported.`);
  }
  matching(report.country_code, /^[A-Z]{2}$/, "country_code");
  matching(report.release, IDENTIFIER_RE, "release");
  matching(report.build_id, IDENTIFIER_RE, "build_id");
  const models = exactObject(report.models, ["build", "measured"], "models");
  const build = parseModelVersion(models.build, "models.build");
  const measured = parseModelVersion(models.measured, "models.measured");
  if (build.package !== measured.package) refuse("The build and measured models must be the same package.");
  if (build.version === measured.version) refuse("The measured model version must differ from the build's.");
  wholeNumber(report.year, "year", MIN_YEAR, MAX_YEAR);
  utcTimestamp(report.computed_at, "computed_at");
  const headlineNames = list(report.headline_totals, "headline_totals", 1).map((value, index) => {
    const label = `headline_totals[${index}]`;
    const total = exactObject(value, ["build_model_value", "measured_model_value", "name"], label);
    finite(total.build_model_value, `${label}.build_model_value`);
    finite(total.measured_model_value, `${label}.measured_model_value`);
    return matching(total.name, HEADLINE_NAME_RE, `${label}.name`);
  });
  uniqueNames(headlineNames, "headline_totals");
  const measuredNames = list(report.targets, "targets", 1).map((value, index) => {
    const label = `targets[${index}]`;
    const target = exactObject(value, ["build_model_value", "measured_model_value", "name", "target_value"], label);
    finite(target.target_value, `${label}.target_value`);
    finite(target.build_model_value, `${label}.build_model_value`);
    finite(target.measured_model_value, `${label}.measured_model_value`);
    return text(target.name, `${label}.name`, MAX_TARGET_NAME_CHARACTERS);
  });
  const notMeasuredNames = list(report.not_measured, "not_measured", 0).map((value, index) => {
    const label = `not_measured[${index}]`;
    const target = exactObject(value, ["name", "reason"], label);
    text(target.reason, `${label}.reason`, MAX_REASON_CHARACTERS);
    return text(target.name, `${label}.name`, MAX_TARGET_NAME_CHARACTERS);
  });
  uniqueNames([...measuredNames, ...notMeasuredNames], "targets and not_measured");
  return report as unknown as CalibrationDriftReport;
}

/**
 * Reads a drift report from its bytes: strict UTF-8 JSON without a byte order
 * mark. JSON.parse keeps the last of a repeated key, which the collector
 * refuses before it stores a report.
 */
export function parseCalibrationDriftReportBytes(bytes: Uint8Array): CalibrationDriftReport {
  let document: unknown;
  try {
    document = JSON.parse(new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes));
  } catch (error) {
    refuse(`A drift report must be UTF-8 JSON: ${error instanceof Error ? error.message : String(error)}`);
  }
  return parseCalibrationDriftReport(document);
}

/** The path of one report's document. */
export function calibrationDriftReportPath(location: CalibrationDriftReportLocation): string {
  if (!isCountry(location.country)) refuse(`${String(location.country)} is not a registered country.`);
  matching(location.release, IDENTIFIER_RE, "release");
  matching(location.buildId, IDENTIFIER_RE, "buildId");
  matching(location.modelPackage, MODEL_PACKAGE_RE, "modelPackage", MAX_MODEL_PACKAGE_CHARACTERS);
  matching(location.measuredModelVersion, MODEL_VERSION_RE, "measuredModelVersion", MAX_MODEL_VERSION_CHARACTERS);
  matching(location.submissionId, SUBMISSION_ID_RE, "submissionId");
  return [
    DOCUMENT_PREFIX,
    location.country,
    location.release,
    location.buildId,
    `${location.modelPackage}_${location.measuredModelVersion}`,
    `${location.submissionId}.json`,
  ].join("/");
}

export function emptyCalibrationDriftManifest(): CalibrationDriftManifest {
  return { schemaVersion: CALIBRATION_DRIFT_MANIFEST_SCHEMA_VERSION, countries: {} };
}

/** Orders reports newest first: latest computed, then latest accepted, then by submission ID. */
export function compareCalibrationDriftReportsNewestFirst(
  left: CalibrationDriftReportEntry,
  right: CalibrationDriftReportEntry,
): number {
  return compareTimes(right.computedAt, left.computedAt) ||
    compareTimes(right.acceptedAt, left.acceptedAt) ||
    (left.submissionId < right.submissionId ? -1 : left.submissionId > right.submissionId ? 1 : 0);
}

function parseEntry(value: unknown, location: Omit<CalibrationDriftReportLocation, "submissionId">, label: string) {
  const entry = exactObject(value, ENTRY_KEYS, label);
  const submissionId = matching(entry.submissionId, SUBMISSION_ID_RE, `${label}.submissionId`);
  matching(entry.buildModelVersion, MODEL_VERSION_RE, `${label}.buildModelVersion`, MAX_MODEL_VERSION_CHARACTERS);
  if (entry.buildModelVersion === location.measuredModelVersion) {
    refuse(`${label} is measured under the version its build was made with.`);
  }
  wholeNumber(entry.year, `${label}.year`, MIN_YEAR, MAX_YEAR);
  utcTimestamp(entry.computedAt, `${label}.computedAt`);
  utcTimestamp(entry.acceptedAt, `${label}.acceptedAt`);
  matching(entry.hfRepo, HF_REPO_RE, `${label}.hfRepo`);
  if (typeof entry.hfCommitSha !== "string" || !isHfCommitSha(entry.hfCommitSha)) {
    refuse(`${label}.hfCommitSha is not a commit.`);
  }
  matching(entry.hfFolder, HF_FOLDER_RE, `${label}.hfFolder`, MAX_HF_FOLDER_CHARACTERS);
  if (entry.path !== calibrationDriftReportPath({ ...location, submissionId })) {
    refuse(`${label}.path is not the path of its report.`);
  }
  if (typeof entry.sha256 !== "string" || !isSha256(entry.sha256)) refuse(`${label}.sha256 is not a SHA-256.`);
  wholeNumber(entry.bytes, `${label}.bytes`, 1, Number.MAX_SAFE_INTEGER);
  return entry as unknown as CalibrationDriftReportEntry;
}

function parseMeasuredVersion(
  value: unknown,
  build: { country: MicrocosmCountry; release: string; buildId: string },
  label: string,
): CalibrationDriftMeasuredVersion {
  const group = exactObject(value, ["measuredModelVersion", "modelPackage", "newestSubmissionId", "reports"], label);
  const modelPackage = matching(group.modelPackage, MODEL_PACKAGE_RE, `${label}.modelPackage`, MAX_MODEL_PACKAGE_CHARACTERS);
  const measuredModelVersion = matching(
    group.measuredModelVersion,
    MODEL_VERSION_RE,
    `${label}.measuredModelVersion`,
    MAX_MODEL_VERSION_CHARACTERS,
  );
  const reports = list(group.reports, `${label}.reports`, 1).map((entry, index) =>
    parseEntry(entry, { ...build, modelPackage, measuredModelVersion }, `${label}.reports[${index}]`)
  );
  const [newest] = [...reports].sort(compareCalibrationDriftReportsNewestFirst);
  if (group.newestSubmissionId !== newest.submissionId) {
    refuse(`${label}.newestSubmissionId does not name its newest report.`);
  }
  return group as unknown as CalibrationDriftMeasuredVersion;
}

/** Checks a drift manifest read from JSON. */
export function parseCalibrationDriftManifest(value: unknown): CalibrationDriftManifest {
  const manifest = exactObject(value, ["countries", "schemaVersion"], "The drift manifest");
  if (manifest.schemaVersion !== CALIBRATION_DRIFT_MANIFEST_SCHEMA_VERSION) {
    refuse(`Drift manifest schema ${String(manifest.schemaVersion)} is not supported.`);
  }
  const countries = manifest.countries;
  if (!countries || typeof countries !== "object" || Array.isArray(countries)) {
    refuse("The drift manifest's countries must be an object.");
  }
  for (const [country, countryValue] of Object.entries(countries)) {
    if (!isCountry(country)) refuse(`The drift manifest lists ${country}, which is not a registered country.`);
    const countryManifest = exactObject(countryValue, ["builds"], `Drift manifest country ${country}`);
    const buildKeys = new Set<string>();
    const submissionIds = new Set<string>();
    list(countryManifest.builds, `${country}.builds`, 0).forEach((buildValue, buildIndex) => {
      const label = `${country}.builds[${buildIndex}]`;
      const build = exactObject(buildValue, ["buildId", "measuredVersions", "release"], label);
      const release = matching(build.release, IDENTIFIER_RE, `${label}.release`);
      const buildId = matching(build.buildId, IDENTIFIER_RE, `${label}.buildId`);
      if (buildKeys.has(`${release}/${buildId}`)) refuse(`${country} lists build ${release}/${buildId} twice.`);
      buildKeys.add(`${release}/${buildId}`);
      const versionKeys = new Set<string>();
      list(build.measuredVersions, `${label}.measuredVersions`, 1).forEach((groupValue, groupIndex) => {
        const group = parseMeasuredVersion(
          groupValue,
          { country, release, buildId },
          `${label}.measuredVersions[${groupIndex}]`,
        );
        const versionKey = `${group.modelPackage}_${group.measuredModelVersion}`;
        if (versionKeys.has(versionKey)) refuse(`${label} lists ${versionKey} twice.`);
        versionKeys.add(versionKey);
        for (const entry of group.reports) {
          if (submissionIds.has(entry.submissionId)) refuse(`${country} lists ${entry.submissionId} twice.`);
          submissionIds.add(entry.submissionId);
        }
      });
    });
  }
  return manifest as unknown as CalibrationDriftManifest;
}

function compareText(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0;
}

// Each object is rebuilt with its keys in one order, so equal manifests
// serialize to equal bytes.
function orderedEntry(entry: CalibrationDriftReportEntry): CalibrationDriftReportEntry {
  return {
    submissionId: entry.submissionId,
    buildModelVersion: entry.buildModelVersion,
    year: entry.year,
    computedAt: entry.computedAt,
    acceptedAt: entry.acceptedAt,
    hfRepo: entry.hfRepo,
    hfCommitSha: entry.hfCommitSha,
    hfFolder: entry.hfFolder,
    path: entry.path,
    sha256: entry.sha256,
    bytes: entry.bytes,
  };
}

function sortedGroup(group: CalibrationDriftMeasuredVersion): CalibrationDriftMeasuredVersion {
  const reports = group.reports.map(orderedEntry).sort(compareCalibrationDriftReportsNewestFirst);
  return {
    modelPackage: group.modelPackage,
    measuredModelVersion: group.measuredModelVersion,
    newestSubmissionId: reports[0].submissionId,
    reports,
  };
}

function sortedBuild(build: CalibrationDriftBuild): CalibrationDriftBuild {
  const measuredVersions = build.measuredVersions.map(sortedGroup).sort((left, right) =>
    compareCalibrationDriftReportsNewestFirst(left.reports[0], right.reports[0]) ||
    compareText(left.modelPackage, right.modelPackage) ||
    compareText(left.measuredModelVersion, right.measuredModelVersion)
  );
  return { release: build.release, buildId: build.buildId, measuredVersions };
}

function sortedManifest(manifest: CalibrationDriftManifest): CalibrationDriftManifest {
  const countries: CalibrationDriftManifest["countries"] = {};
  for (const country of Object.keys(manifest.countries).sort() as MicrocosmCountry[]) {
    const builds = manifest.countries[country]!.builds.map(sortedBuild).sort((left, right) =>
      compareText(left.release, right.release) || compareText(left.buildId, right.buildId)
    );
    countries[country] = { builds };
  }
  return { schemaVersion: manifest.schemaVersion, countries };
}

/** The manifest as stored: builds by release and build, versions and reports newest first. */
export function serializeCalibrationDriftManifest(manifest: CalibrationDriftManifest): string {
  return `${JSON.stringify(sortedManifest(manifest), null, 2)}\n`;
}

function sameEntry(left: CalibrationDriftReportEntry, right: CalibrationDriftReportEntry): boolean {
  return ENTRY_KEYS.every((key) =>
    left[key as keyof CalibrationDriftReportEntry] === right[key as keyof CalibrationDriftReportEntry]
  );
}

/**
 * The manifest with `record` listed, and whether it was added. A report
 * already listed with the same details leaves the manifest as it is; one
 * listed with other details, or under another build or version, throws
 * CalibrationDriftListingConflictError.
 */
export function withCalibrationDriftReport(
  manifest: CalibrationDriftManifest,
  record: CalibrationDriftReportRecord,
): { manifest: CalibrationDriftManifest; added: boolean } {
  const { country, release, buildId, modelPackage, measuredModelVersion } = record;
  const entry = parseEntry(
    record.entry,
    { country, release, buildId, modelPackage, measuredModelVersion },
    `Report ${String(record.entry?.submissionId)}`,
  );
  const builds = manifest.countries[country]?.builds ?? [];
  for (const build of builds) {
    for (const group of build.measuredVersions) {
      const listed = group.reports.find((candidate) => candidate.submissionId === entry.submissionId);
      if (!listed) continue;
      const samePlace = build.release === release && build.buildId === buildId &&
        group.modelPackage === modelPackage && group.measuredModelVersion === measuredModelVersion;
      if (samePlace && sameEntry(listed, entry)) return { manifest, added: false };
      throw new CalibrationDriftListingConflictError(`${entry.submissionId} is already listed with other details.`);
    }
  }
  const updated: CalibrationDriftManifest = structuredClone(manifest);
  const countryManifest = (updated.countries[country] ??= { builds: [] });
  let build = countryManifest.builds.find((candidate) => candidate.release === release && candidate.buildId === buildId);
  if (!build) {
    build = { release, buildId, measuredVersions: [] };
    countryManifest.builds.push(build);
  }
  let group = build.measuredVersions.find((candidate) =>
    candidate.modelPackage === modelPackage && candidate.measuredModelVersion === measuredModelVersion
  );
  if (!group) {
    group = { modelPackage, measuredModelVersion, newestSubmissionId: entry.submissionId, reports: [] };
    build.measuredVersions.push(group);
  }
  group.reports.push({ ...entry });
  return { manifest: sortedManifest(updated), added: true };
}

/** The newest report of each measured model version of a build, newest first. */
export function newestCalibrationDriftReports(build: CalibrationDriftBuild): Array<{
  modelPackage: string;
  measuredModelVersion: string;
  report: CalibrationDriftReportEntry;
}> {
  return sortedBuild(build).measuredVersions.map((group) => ({
    modelPackage: group.modelPackage,
    measuredModelVersion: group.measuredModelVersion,
    report: group.reports[0],
  }));
}

/** The release ID the tree manifest gives the same build: `<release>/<build>`. */
export function calibrationDriftReleaseId(build: Pick<CalibrationDriftBuild, "release" | "buildId">): string {
  return `${build.release}/${build.buildId}`;
}
