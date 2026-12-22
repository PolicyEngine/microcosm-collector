// The stored copies of staging run files. The collector's webhook-queued job
// and backfill copy the files the dashboard reads for the runs in a country's
// Hugging Face staging repo, and the staged manifest and verification
// report of each staged bundle there, to private blobs:
//
//   staging-run-files/<country>/index.json
//   staging-run-files/<country>/runs/<run ID>/<SHA-256 of the file>.gz
//   staging-run-files/<country>/staged/<run ID>/<SHA-256 of the file>.gz
//
// The index is the one document that says which copies are current, so a
// reader never sees part of an update. A file is stored under its own digest
// and never overwritten with other bytes. The folder is apart from
// calibration-trees/, so nothing that lists or reads the trees sees it. The
// copies hold what the run's files say. A run's current status for an
// unfinished run comes from telemetry when a page is requested.
import { get } from "@vercel/blob";
import { createHash } from "node:crypto";
import { gunzipSync } from "node:zlib";

import { isSha256 } from "./calibration-tree-artifact";
import type { CalibrationTreeBlobClient } from "./calibration-tree-blob";
import type { MicrocosmCountry } from "./countries";
import {
  sortRuns,
  type IncompatibleStagingRun,
  type StagingRunSummary,
} from "./staging-artifact";
import {
  isStructuredStagingDocument,
  parseStagingCalibrationProgress,
  parseStagingEvents,
  parseStagingManifest,
  parseStagingProgress,
  validateStagingRunConsistency,
  type JsonObject,
} from "./staging-contract";

export const STAGING_RUN_FILES_SCHEMA_VERSION = 1;

/**
 * The files of a run folder that are copied, by their path inside it. A
 * version 1 run's reform validation is at the folder's top level; Microcosm's
 * version 2 writer puts it under artifacts/ (microcosm#1135). A reader that
 * knows fewer names reads an index that lists more, without those files.
 */
export const STAGING_RUN_FILE_NAMES = [
  "run_manifest.json",
  "progress.json",
  "events.ndjson",
  "calibration_progress.json",
  "reform_validation.json",
  "artifacts/staged_dataset.json",
  "artifacts/reform_validation.json",
] as const;

export type StagingRunFileName = (typeof STAGING_RUN_FILE_NAMES)[number];

export const STAGING_RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;

export function isStagingRunFileName(value: unknown): value is StagingRunFileName {
  return typeof value === "string" && (STAGING_RUN_FILE_NAMES as readonly string[]).includes(value);
}

// The reform validation a structured run manifest declares, if it declares one.
function declaredReformValidation(runManifest: JsonObject | null): JsonObject | null {
  const artifacts = isStructuredStagingDocument(runManifest) ? runManifest?.artifacts : null;
  const declared =
    artifacts && typeof artifacts === "object" && !Array.isArray(artifacts)
      ? (artifacts as JsonObject).reform_validation
      : null;
  return declared && typeof declared === "object" && !Array.isArray(declared) ? (declared as JsonObject) : null;
}

// Whether a run is structured: its run manifest, or its progress when it has
// no run manifest, is version 2 or later, as the Hugging Face reader takes it.
function isStructuredRun(runManifest: JsonObject | null, progress: JsonObject | null): boolean {
  return isStructuredStagingDocument(runManifest) || (runManifest == null && isStructuredStagingDocument(progress));
}

/**
 * The copy that holds a run's reform validation, as the Hugging Face reader
 * reads it: the one a structured run manifest declares under artifacts/, none
 * for a structured run that declares none (or has no run manifest), and the
 * folder's top-level file for a version 1 run. `runManifest` and `progress`
 * are the parsed documents. A declared copy counts only when its digest is the
 * declared SHA-256, as `loadCopiedStagingRun` reads it.
 */
export function stagingReformValidationFileName(
  runManifest: JsonObject | null,
  progress: JsonObject | null = null,
): StagingRunFileName | null {
  if (!isStructuredRun(runManifest, progress)) return "reform_validation.json";
  return declaredReformValidation(runManifest) ? "artifacts/reform_validation.json" : null;
}

// The copied bytes of the run's reform validation: a structured run's declared
// copy only when it has the declared SHA-256, a version 1 run's top-level copy.
function copiedReformValidation(
  record: StagingRunRecord,
  runManifest: JsonObject | null,
  progress: JsonObject | null,
  topLevel: Uint8Array | null,
  declaredCopy: Uint8Array | null,
): Uint8Array | null {
  if (!isStructuredRun(runManifest, progress)) return topLevel;
  const declared = declaredReformValidation(runManifest);
  return declared && record.files["artifacts/reform_validation.json"]?.sha256 === declared.sha256
    ? declaredCopy
    : null;
}

export interface StagingRunFileRecord {
  path: string;
  /** The SHA-256 of the original file's bytes. */
  sha256: string;
  rawBytes: number;
  gzipBytes: number;
  /** The git blob ID Hugging Face lists for the file. */
  hfBlobId: string;
}

export const STAGING_RUN_TREE_OUTCOMES = ["ineligible", "unbuildable", "too_large", "refused"] as const;

export type StagingRunTreeOutcome = (typeof STAGING_RUN_TREE_OUTCOMES)[number];

/** The last time the job found a run's tree settled for a state of its folder. */
export interface StagingRunTreeCheck {
  folderFingerprint: string;
  /** The tree that state has; null for a run without one. */
  buildArtifactId: string | null;
  /** Why that state has no new tree, when it was final. */
  outcome?: StagingRunTreeOutcome;
  reason?: string | null;
  /** The build's source-file copies found stored with other bytes. */
  sourceFileConflicts?: string[];
}

export interface StagingRunRecord {
  runId: string;
  hfCommitSha: string;
  copiedAt: string;
  /** A digest of every file in the run's folder, by path and git blob ID. */
  folderFingerprint: string;
  summary: StagingRunSummary;
  /** Why the run's documents break the staging contract, if they do. */
  problem: string | null;
  files: Partial<Record<StagingRunFileName, StagingRunFileRecord>>;
  /** Files the run has that were too large to copy. */
  omittedFiles?: StagingRunFileName[];
  treeCheck: StagingRunTreeCheck | null;
  /** When the job found the run's folder gone from Hugging Face. */
  removedAt?: string;
}

/**
 * The files of a staged bundle's folder (staged/<run ID>/) that are copied.
 * The bundle's data files are not: the dashboard reads only these two.
 */
export const STAGED_BUNDLE_FILE_NAMES = ["staged_manifest.json", "verification_report.json"] as const;

export type StagedBundleFileName = (typeof STAGED_BUNDLE_FILE_NAMES)[number];

export function isStagedBundleFileName(value: unknown): value is StagedBundleFileName {
  return typeof value === "string" && (STAGED_BUNDLE_FILE_NAMES as readonly string[]).includes(value);
}

/** How a verification report's group of checks acts on its verdict. */
export const VERIFICATION_GROUP_MODES = ["enforce", "report", "skip"] as const;

export type VerificationGroupMode = (typeof VERIFICATION_GROUP_MODES)[number];

/**
 * What a staged bundle's two copied files say. The report fields are null
 * when the bundle has no usable report that its staged manifest lists;
 * bundles staged before verification reports existed have none.
 */
export interface StagedBundleSummary {
  verdict: "passed" | "failed" | null;
  releaseCandidate: boolean | null;
  release: string | null;
  build: string | null;
  /** Each group's mode: a skipped group's verdict is failed even when it names no failed check. */
  modes: { build: VerificationGroupMode; promotion: VerificationGroupMode } | null;
  blocking: { build: string[]; promotion: string[] } | null;
  /** When the staged bundle may be deleted, as its staged manifest records it. */
  expiresAt: string | null;
}

export interface StagedBundleRecord {
  runId: string;
  /** The bundle folder's last commit, in the index's hfRepo. */
  hfCommitSha: string;
  /** The date of the bundle folder's last commit. */
  stagedAt: string;
  copiedAt: string;
  /** A digest of every file in the bundle's folder, by path and git blob ID. */
  folderFingerprint: string;
  summary: StagedBundleSummary;
  /** Why the copied files can't be read as the summary needs, if they can't. */
  problem: string | null;
  files: Partial<Record<StagedBundleFileName, StagingRunFileRecord>>;
  /** Files the bundle has that were too large to copy. */
  omittedFiles?: StagedBundleFileName[];
  treeCheck: StagingRunTreeCheck | null;
  /** When the job found the bundle's folder gone from Hugging Face. */
  removedAt?: string;
}

export interface StagingRunFilesIndex {
  schemaVersion: typeof STAGING_RUN_FILES_SCHEMA_VERSION;
  country: MicrocosmCountry;
  hfRepo: string | null;
  updatedAt: string | null;
  runs: Record<string, StagingRunRecord>;
  /**
   * The staged bundles, by run ID. A bundle and a run of the same ID have a
   * record each. An index a collector before 0.1.11 wrote has none, and
   * reads with an empty object.
   */
  stagedBundles?: Record<string, StagedBundleRecord>;
}

export interface StoredStagingRunFilesIndex {
  index: StagingRunFilesIndex;
  etag: string | null;
}

type BlobReader = Pick<CalibrationTreeBlobClient, "get">;

export function stagingRunFilesIndexPath(country: MicrocosmCountry): string {
  return `staging-run-files/${country}/index.json`;
}

export function stagingRunFilePath(country: MicrocosmCountry, runId: string, sha256: string): string {
  if (!STAGING_RUN_ID.test(runId)) throw new Error("Invalid staging run ID.");
  if (!isSha256(sha256)) throw new Error("Invalid staging run file digest.");
  return `staging-run-files/${country}/runs/${runId}/${sha256}.gz`;
}

export function stagedBundleFilePath(country: MicrocosmCountry, runId: string, sha256: string): string {
  if (!STAGING_RUN_ID.test(runId)) throw new Error("Invalid staged bundle run ID.");
  if (!isSha256(sha256)) throw new Error("Invalid staged bundle file digest.");
  return `staging-run-files/${country}/staged/${runId}/${sha256}.gz`;
}

export function emptyStagingRunFilesIndex(country: MicrocosmCountry): StagingRunFilesIndex {
  return {
    schemaVersion: STAGING_RUN_FILES_SCHEMA_VERSION,
    country,
    hfRepo: null,
    updatedAt: null,
    runs: {},
    stagedBundles: {},
  };
}

export function parseStagingRunFilesIndex(value: unknown, country: MicrocosmCountry): StagingRunFilesIndex {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("The staging run files index must be a JSON object.");
  }
  const index = value as Partial<StagingRunFilesIndex>;
  if (index.schemaVersion !== STAGING_RUN_FILES_SCHEMA_VERSION) {
    throw new Error(`The staging run files index has schema version ${String(index.schemaVersion)}.`);
  }
  if (index.country !== country) {
    throw new Error(`The staging run files index is for country ${String(index.country)}.`);
  }
  if (!index.runs || typeof index.runs !== "object" || Array.isArray(index.runs)) {
    throw new Error("The staging run files index has no runs.");
  }
  const stagedBundles = index.stagedBundles ?? {};
  if (typeof stagedBundles !== "object" || Array.isArray(stagedBundles)) {
    throw new Error("The staging run files index's stagedBundles is not an object.");
  }
  return { ...index, stagedBundles } as StagingRunFilesIndex;
}

/** The country's index and its ETag; an empty index while the store has none. */
export async function readStagingRunFilesIndex(options: {
  country: MicrocosmCountry;
  token?: string;
  /** Read past the cache, as a writer must. */
  consistent?: boolean;
  client?: BlobReader;
}): Promise<StoredStagingRunFilesIndex> {
  const result = await (options.client ?? { get }).get(stagingRunFilesIndexPath(options.country), {
    access: "private",
    useCache: options.consistent !== true,
    // A compressed response carries a weak ETag, which no conditional write
    // matches, so a writer asks for the index as stored.
    ...(options.consistent === true ? { headers: { "accept-encoding": "identity" } } : {}),
    ...(options.token ? { token: options.token } : {}),
  });
  if (!result) return { index: emptyStagingRunFilesIndex(options.country), etag: null };
  if (result.statusCode !== 200 || !result.stream) {
    throw new Error(`Unexpected status ${result.statusCode} reading the staging run files index.`);
  }
  return {
    index: parseStagingRunFilesIndex(await new Response(result.stream).json(), options.country),
    etag: result.blob.etag,
  };
}

/** A copied file's original bytes, checked against the digest the index records. */
export async function readStagingRunFile(options: {
  record: Pick<StagingRunFileRecord, "path" | "sha256">;
  token?: string;
  consistent?: boolean;
  client?: BlobReader;
}): Promise<Uint8Array> {
  const { path, sha256 } = options.record;
  const result = await (options.client ?? { get }).get(path, {
    access: "private",
    useCache: options.consistent !== true,
    ...(options.token ? { token: options.token } : {}),
  });
  if (!result || result.statusCode !== 200 || !result.stream) {
    throw new Error(`The staging run file ${path} could not be read.`);
  }
  const bytes = new Uint8Array(gunzipSync(await new Response(result.stream).arrayBuffer()));
  if (createHash("sha256").update(bytes).digest("hex") !== sha256) {
    throw new Error(`The staging run file ${path} does not match its digest.`);
  }
  return bytes;
}

export interface CopiedStagingRuns {
  available: true;
  source_repo: string | null;
  revision: null;
  truncated: false;
  runs: StagingRunSummary[];
  incompatible_runs: IncompatibleStagingRun[];
}

/** The country's copied runs, in the order the Hugging Face reader lists them. */
export async function loadCopiedStagingRuns(options: {
  country: MicrocosmCountry;
  token?: string;
  client?: BlobReader;
}): Promise<CopiedStagingRuns> {
  const { index } = await readStagingRunFilesIndex(options);
  const records = Object.values(index.runs).filter((record) => !record.removedAt);
  return {
    available: true,
    source_repo: index.hfRepo,
    revision: null,
    truncated: false,
    runs: records.filter((record) => record.problem === null).map((record) => record.summary).sort(sortRuns),
    incompatible_runs: records.flatMap((record) =>
      record.problem === null
        ? []
        : [{
          run_id: record.runId,
          run_manifest_path: `runs/${record.runId}/run_manifest.json`,
          detail: record.problem,
        }]
    ),
  };
}

export interface CopiedStagingRun {
  run_id: string;
  hf_repo: string | null;
  hf_commit_sha: string;
  copied_at: string;
  summary: StagingRunSummary;
  progress: JsonObject | null;
  run_manifest: JsonObject | null;
  calibration_progress: JsonObject | null;
  events: JsonObject[];
  reform_validation: JsonObject | null;
  /** The staged bundle receipt, with the digest of the stored file. */
  staged_dataset: { payload: JsonObject; sha256: string } | null;
  /** Files the run has that were too large to copy. */
  omitted_files: StagingRunFileName[];
}

// As the Hugging Face reader's stagingJsonOrNull: a file that isn't a JSON
// object reads as absent.
export function stagingJsonObjectOrNull(bytes: Uint8Array | null): JsonObject | null {
  if (!bytes) return null;
  try {
    const parsed: unknown = JSON.parse(new TextDecoder().decode(bytes));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? (parsed as JsonObject) : null;
  } catch {
    return null;
  }
}

/** One run's copied documents, parsed as the Hugging Face reader parses them; null without a copy. */
export async function loadCopiedStagingRun(options: {
  country: MicrocosmCountry;
  runId: string;
  token?: string;
  client?: BlobReader;
}): Promise<CopiedStagingRun | null> {
  const { index } = await readStagingRunFilesIndex(options);
  const record = Object.hasOwn(index.runs, options.runId) ? index.runs[options.runId] : null;
  if (!record || record.removedAt) return null;
  const read = async (name: StagingRunFileName): Promise<Uint8Array | null> => {
    const file = record.files[name];
    return file ? readStagingRunFile({ record: file, token: options.token, client: options.client }) : null;
  };
  const [manifest, progress, events, calibration, topLevelReformValidation, stagedDataset, declaredReformValidationCopy] =
    await Promise.all(STAGING_RUN_FILE_NAMES.map(read));
  const manifestDocument = stagingJsonObjectOrNull(manifest);
  const progressDocument = stagingJsonObjectOrNull(progress);
  const calibrationDocument = stagingJsonObjectOrNull(calibration);
  const receipt = stagingJsonObjectOrNull(stagedDataset);
  const runManifest = manifestDocument && parseStagingManifest(manifestDocument);
  const parsedProgress = progressDocument && parseStagingProgress(progressDocument);
  const calibrationProgress = calibrationDocument && parseStagingCalibrationProgress(calibrationDocument);
  const parsedEvents = parseStagingEvents(events && new TextDecoder().decode(events));
  validateStagingRunConsistency(record.runId, {
    progress: parsedProgress,
    runManifest,
    calibrationProgress,
    events: parsedEvents,
  });
  return {
    run_id: record.runId,
    hf_repo: index.hfRepo,
    hf_commit_sha: record.hfCommitSha,
    copied_at: record.copiedAt,
    summary: record.summary,
    progress: parsedProgress,
    run_manifest: runManifest,
    calibration_progress: calibrationProgress,
    events: parsedEvents,
    reform_validation: stagingJsonObjectOrNull(
      copiedReformValidation(record, runManifest, parsedProgress, topLevelReformValidation, declaredReformValidationCopy),
    ),
    staged_dataset: receipt && {
      payload: receipt,
      sha256: record.files["artifacts/staged_dataset.json"]!.sha256,
    },
    omitted_files: record.omittedFiles ?? [],
  };
}

const STAGED_MANIFEST_SCHEMA_NAME = "microcosm.staged-dataset.manifest";
const VERIFICATION_REPORT_KIND = "microcosm_verification_report";
// The form Microcosm writes expires_at in: a UTC time to the second.
const UTC_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;

type StagedBundleReportFields = Omit<StagedBundleSummary, "expiresAt">;

const NO_REPORT: StagedBundleReportFields = {
  verdict: null,
  releaseCandidate: null,
  release: null,
  build: null,
  modes: null,
  blocking: null,
};

function isJsonObject(value: unknown): value is JsonObject {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

// Why the staged manifest can't be read as this bundle's, if it can't.
function stagedManifestProblem(runId: string, manifest: JsonObject | null): string | null {
  if (!manifest) return "staged_manifest.json is not a JSON object";
  if (manifest.schema_name !== STAGED_MANIFEST_SCHEMA_NAME) {
    return `staged_manifest.json's schema_name is not ${STAGED_MANIFEST_SCHEMA_NAME}`;
  }
  if (manifest.schema_version !== 1) return "staged_manifest.json's schema_version is not 1";
  if (manifest.run_id !== runId) return `staged_manifest.json names run ${String(manifest.run_id)}, not ${runId}`;
  return null;
}

// A time of the form YYYY-MM-DDTHH:MM:SSZ that names a real moment, so that
// 2027-02-30T00:00:00Z, which Date.parse moves to March, is refused.
function isUtcTime(value: unknown): value is string {
  if (typeof value !== "string" || !UTC_TIME.test(value)) return false;
  const time = Date.parse(value);
  return !Number.isNaN(time) && new Date(time).toISOString() === value.replace("Z", ".000Z");
}

// One group of a verification report, or why it can't be read.
function reportGroup(
  groups: JsonObject,
  name: "build" | "promotion",
): { mode: VerificationGroupMode; blocking: string[] } | string {
  const group = groups[name];
  if (!isJsonObject(group)) return `verification_report.json's groups.${name} is not an object`;
  if (!(VERIFICATION_GROUP_MODES as readonly unknown[]).includes(group.mode)) {
    return `verification_report.json's groups.${name}.mode is not enforce, report or skip`;
  }
  const blocking = group.blocking;
  if (!Array.isArray(blocking) || !blocking.every((check) => typeof check === "string")) {
    return `verification_report.json's groups.${name}.blocking is not a list of strings`;
  }
  return { mode: group.mode as VerificationGroupMode, blocking: blocking as string[] };
}

// A verification report's summary fields, or why the report isn't usable.
function reportFields(report: JsonObject | null): StagedBundleReportFields | string {
  if (!report) return "verification_report.json is not a JSON object";
  if (report.kind !== VERIFICATION_REPORT_KIND) {
    return `verification_report.json's kind is not ${VERIFICATION_REPORT_KIND}`;
  }
  if (report.schema_version !== 1) return "verification_report.json's schema_version is not 1";
  if (report.verdict !== "passed" && report.verdict !== "failed") {
    return "verification_report.json's verdict is neither passed nor failed";
  }
  if (typeof report.release_candidate !== "boolean") {
    return "verification_report.json's release_candidate is not a boolean";
  }
  if (typeof report.release !== "string") return "verification_report.json's release is not a string";
  if (typeof report.build !== "string") return "verification_report.json's build is not a string";
  const groups = isJsonObject(report.groups) ? report.groups : {};
  const build = reportGroup(groups, "build");
  if (typeof build === "string") return build;
  const promotion = reportGroup(groups, "promotion");
  if (typeof promotion === "string") return promotion;
  return {
    verdict: report.verdict,
    releaseCandidate: report.release_candidate,
    release: report.release,
    build: report.build,
    modes: { build: build.mode, promotion: promotion.mode },
    blocking: { build: build.blocking, promotion: promotion.blocking },
  };
}

// The bundle's report fields, null without a report, or why its report can't
// be used: it must be the one the staged manifest lists, by SHA-256.
function stagedReportFields(
  manifest: JsonObject,
  report: Uint8Array | null,
  omittedFiles: readonly string[],
): StagedBundleReportFields | string | null {
  if (!report) {
    return omittedFiles.includes("verification_report.json") ? "verification_report.json is too large to copy" : null;
  }
  const listed = isJsonObject(manifest.files) ? manifest.files["verification_report.json"] : null;
  const declaredSha256 = isJsonObject(listed) ? listed.sha256 : null;
  if (declaredSha256 !== createHash("sha256").update(report).digest("hex")) {
    return "the report isn't the one the staged manifest records";
  }
  return reportFields(stagingJsonObjectOrNull(report));
}

/**
 * The summary of a staged bundle from its copied files, by name, and why its
 * files can't be read as the summary needs, if they can't. `omittedFiles`
 * names the bundle's files that were too large to copy. Without a usable
 * staged manifest for this run, every field is null. Without a usable report
 * that the staged manifest lists, the report fields are null, which is no
 * problem when the bundle has no report: bundles staged before verification
 * reports existed have none. Several problems are joined with "; ".
 */
export function stagedBundleSummary(
  runId: string,
  files: ReadonlyMap<string, Uint8Array>,
  omittedFiles: readonly string[] = [],
): { summary: StagedBundleSummary; problem: string | null } {
  const manifestBytes = files.get("staged_manifest.json");
  const manifest = manifestBytes ? stagingJsonObjectOrNull(manifestBytes) : null;
  const manifestProblem = !manifestBytes
    ? omittedFiles.includes("staged_manifest.json")
      ? "staged_manifest.json is too large to copy"
      : "no staged_manifest.json"
    : stagedManifestProblem(runId, manifest);
  if (manifestProblem || !manifest) {
    return { summary: { ...NO_REPORT, expiresAt: null }, problem: manifestProblem };
  }
  const problems: string[] = [];
  const declaredExpiry = manifest.expires_at ?? null;
  const expiresAt = declaredExpiry === null || isUtcTime(declaredExpiry) ? declaredExpiry : null;
  if (declaredExpiry !== null && expiresAt === null) problems.push("expires_at is not a UTC time");
  const report = stagedReportFields(manifest, files.get("verification_report.json") ?? null, omittedFiles);
  if (typeof report === "string") problems.push(report);
  return {
    summary: { ...(report === null || typeof report === "string" ? NO_REPORT : report), expiresAt },
    problem: problems.length ? problems.join("; ") : null,
  };
}
