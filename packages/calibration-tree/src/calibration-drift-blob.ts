// Reads and writes drift reports in the calibration tree store
// (calibration-drift.ts describes the paths and the manifest).
//
// The collector stores a report with storeCalibrationDriftReport, through
// calibration-drift-publication.ts, while it holds the lock every calibration
// tree writer takes. The report's document is written first and never
// replaced; the manifest is then replaced only if it is still the version
// read, and read back. A dashboard reads with readCalibrationDriftManifest
// and readCalibrationDriftReport.
import { BlobPreconditionFailedError, get, put } from "@vercel/blob";
import { createHash } from "node:crypto";

import type { CalibrationTreeBlobClient } from "./calibration-tree-blob";
import {
  CALIBRATION_DRIFT_MANIFEST_PATH,
  CalibrationDriftRefusedError,
  calibrationDriftReportPath,
  emptyCalibrationDriftManifest,
  parseCalibrationDriftManifest,
  parseCalibrationDriftReportBytes,
  serializeCalibrationDriftManifest,
  withCalibrationDriftReport,
  type CalibrationDriftManifest,
  type CalibrationDriftReport,
  type CalibrationDriftReportEntry,
  type CalibrationDriftReportRecord,
} from "./calibration-drift";
import { isHfCommitSha } from "./calibration-tree-artifact";
import { isCountry } from "./countries";

// A document is never replaced; the manifest is, so readers see a change
// within a minute.
const DOCUMENT_CACHE_SECONDS = 31_536_000;
const MANIFEST_CACHE_SECONDS = 60;
const JSON_CONTENT_TYPE = "application/json; charset=utf-8";
// Vercel Blob uploads a body this large in parts.
const MULTIPART_BYTES = 8 * 1024 * 1024;
const MANIFEST_WRITE_ATTEMPTS = 2;
const SUBMISSION_ID_RE = /^sub-[0-9a-f]{32}$/;
const UTC_SECONDS_RE = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$/;
const HF_REPO_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9][A-Za-z0-9._-]*$/;

const DEFAULT_CLIENT: CalibrationTreeBlobClient = { get, put };

/** Another writer kept changing the drift manifest; nothing of this report was listed. */
export class CalibrationDriftManifestConflictError extends Error {}

/**
 * The stored drift manifest is not one this package reads, as when a newer
 * package wrote it. No fault of a report being stored, so it is never a
 * CalibrationDriftRefusedError.
 */
export class CalibrationDriftManifestUnreadableError extends Error {}

/** The submission a report came from, as the collector recorded it. */
export interface CalibrationDriftSubmission {
  submissionId: string;
  /** When the collector accepted the submission, in UTC ending in Z. */
  acceptedAt: string;
  hfRepo: string;
  /** The commit that added the report's folder. */
  hfCommitSha: string;
  hfFolder: string;
}

export interface StoredCalibrationDriftReport {
  /** `stored` when the document or the manifest entry was written, `already_stored` when both were there. */
  outcome: "stored" | "already_stored";
  country: string;
  release: string;
  buildId: string;
  modelPackage: string;
  measuredModelVersion: string;
  path: string;
  sha256: string;
  bytes: number;
  documentCreated: boolean;
  /** The newest report of this build and measured model version after the write. */
  newestSubmissionId: string;
}

function tokenOption(token?: string): { token: string } | Record<string, never> {
  return token ? { token } : {};
}

function sha256(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

function sameBytes(left: Uint8Array, right: Uint8Array): boolean {
  return left.byteLength === right.byteLength && left.every((byte, index) => byte === right[index]);
}

function isPreconditionFailure(error: unknown): boolean {
  return error instanceof BlobPreconditionFailedError ||
    (error instanceof Error && /precondition failed.*etag mismatch/i.test(error.message));
}

function retryDelay(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 100));
}

async function streamBytes(stream: ReadableStream<Uint8Array> | null, path: string): Promise<Uint8Array> {
  if (!stream) throw new Error(`${path} was read without a body.`);
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

export interface StoredCalibrationDriftManifest {
  manifest: CalibrationDriftManifest;
  /** Null when no report has been stored yet. */
  etag: string | null;
}

/**
 * The drift manifest, or an empty one before any report is stored. A
 * consistent read skips the cache and asks for the stored bytes, whose ETag is
 * the strong one a conditional write compares.
 */
export async function readCalibrationDriftManifest(options: {
  token?: string;
  consistent?: boolean;
  client?: CalibrationTreeBlobClient;
} = {}): Promise<StoredCalibrationDriftManifest> {
  const consistent = options.consistent === true;
  const result = await (options.client ?? DEFAULT_CLIENT).get(CALIBRATION_DRIFT_MANIFEST_PATH, {
    access: "private",
    useCache: !consistent,
    ...(consistent ? { headers: { "accept-encoding": "identity" } } : {}),
    ...tokenOption(options.token),
  });
  if (!result) return { manifest: emptyCalibrationDriftManifest(), etag: null };
  if (result.statusCode !== 200) {
    throw new Error(`Unexpected status ${result.statusCode} reading ${CALIBRATION_DRIFT_MANIFEST_PATH}.`);
  }
  const bytes = await streamBytes(result.stream, CALIBRATION_DRIFT_MANIFEST_PATH);
  const etag = result.blob.etag;
  if (consistent && (!etag || etag.startsWith("W/"))) {
    throw new Error(`${CALIBRATION_DRIFT_MANIFEST_PATH} was read without a strong ETag.`);
  }
  let manifest: CalibrationDriftManifest;
  try {
    manifest = parseCalibrationDriftManifest(JSON.parse(new TextDecoder().decode(bytes)));
  } catch (error) {
    throw new CalibrationDriftManifestUnreadableError(
      `${CALIBRATION_DRIFT_MANIFEST_PATH} cannot be read: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  return { manifest, etag: etag ?? null };
}

/** A listed report, read and checked against its entry's SHA-256 and byte count. */
export async function readCalibrationDriftReport(options: {
  entry: Pick<CalibrationDriftReportEntry, "path" | "sha256" | "bytes">;
  token?: string;
  client?: CalibrationTreeBlobClient;
}): Promise<CalibrationDriftReport> {
  const { entry } = options;
  const result = await (options.client ?? DEFAULT_CLIENT).get(entry.path, {
    access: "private",
    ...tokenOption(options.token),
  });
  if (!result) throw new Error(`${entry.path} is listed but not stored.`);
  if (result.statusCode !== 200) throw new Error(`Unexpected status ${result.statusCode} reading ${entry.path}.`);
  const bytes = await streamBytes(result.stream, entry.path);
  if (bytes.byteLength !== entry.bytes || sha256(bytes) !== entry.sha256) {
    throw new Error(`${entry.path} does not hold the report its entry describes.`);
  }
  return parseCalibrationDriftReportBytes(bytes);
}

function checkSubmission(submission: CalibrationDriftSubmission): void {
  const problems = [
    !SUBMISSION_ID_RE.test(submission.submissionId) && "submissionId is not a submission ID",
    (!UTC_SECONDS_RE.test(submission.acceptedAt) || !Number.isFinite(Date.parse(submission.acceptedAt))) &&
      "acceptedAt is not a UTC time ending in Z",
    !HF_REPO_RE.test(submission.hfRepo) && "hfRepo is not <owner>/<name>",
    !isHfCommitSha(submission.hfCommitSha) && "hfCommitSha is not a commit",
    !submission.hfFolder && "hfFolder is empty",
  ].filter(Boolean);
  if (problems.length > 0) throw new CalibrationDriftRefusedError(`The submission's ${problems.join("; ")}.`);
}

/** Whether the document was written; refuses one already stored with other bytes. */
async function storeDocument(options: {
  path: string;
  bytes: Uint8Array;
  token: string;
  client: CalibrationTreeBlobClient;
}): Promise<boolean> {
  const { path, bytes, token, client } = options;
  const storedBytes = async (): Promise<Uint8Array | null> => {
    const result = await client.get(path, {
      access: "private",
      useCache: false,
      headers: { "accept-encoding": "identity" },
      token,
    });
    if (!result) return null;
    if (result.statusCode !== 200) throw new Error(`Unexpected status ${result.statusCode} reading ${path}.`);
    return streamBytes(result.stream, path);
  };
  const existing = await storedBytes();
  if (existing) {
    if (!sameBytes(existing, bytes)) {
      throw new CalibrationDriftRefusedError(`${path} is already stored with other bytes.`);
    }
    return false;
  }
  await client.put(path, Buffer.from(bytes), {
    access: "private",
    token,
    addRandomSuffix: false,
    allowOverwrite: false,
    contentType: JSON_CONTENT_TYPE,
    cacheControlMaxAge: DOCUMENT_CACHE_SECONDS,
    multipart: bytes.byteLength > MULTIPART_BYTES,
  });
  const written = await storedBytes();
  if (!written || !sameBytes(written, bytes)) throw new Error(`${path} failed verification after it was written.`);
  return true;
}

function newestOf(manifest: CalibrationDriftManifest, record: CalibrationDriftReportRecord): string {
  const group = manifest.countries[record.country]?.builds
    .find((build) => build.release === record.release && build.buildId === record.buildId)
    ?.measuredVersions.find((candidate) =>
      candidate.modelPackage === record.modelPackage &&
      candidate.measuredModelVersion === record.measuredModelVersion
    );
  if (!group?.reports.some((entry) => entry.submissionId === record.entry.submissionId)) {
    throw new Error(`${CALIBRATION_DRIFT_MANIFEST_PATH} does not list ${record.entry.submissionId}.`);
  }
  return group.newestSubmissionId;
}

/**
 * Lists `record` in the manifest unless it is listed already, and gives the
 * manifest that lists it. Each write replaces only the version read, or
 * creates the manifest only if there still is none; after another writer's
 * change it reads again once.
 */
async function listReport(options: {
  record: CalibrationDriftReportRecord;
  token: string;
  client: CalibrationTreeBlobClient;
}): Promise<{ manifest: CalibrationDriftManifest; added: boolean }> {
  const { record, token, client } = options;
  for (let attempt = 1; attempt <= MANIFEST_WRITE_ATTEMPTS; attempt += 1) {
    const current = await readCalibrationDriftManifest({ token, consistent: true, client });
    const { manifest, added } = withCalibrationDriftReport(current.manifest, record);
    if (!added) return { manifest, added };
    try {
      await client.put(CALIBRATION_DRIFT_MANIFEST_PATH, serializeCalibrationDriftManifest(manifest), {
        access: "private",
        token,
        addRandomSuffix: false,
        allowOverwrite: current.etag !== null,
        ...(current.etag !== null ? { ifMatch: current.etag } : {}),
        contentType: JSON_CONTENT_TYPE,
        cacheControlMaxAge: MANIFEST_CACHE_SECONDS,
      });
    } catch (error) {
      // A create is refused when the manifest exists, by an error without a
      // code of its own, so the store is asked.
      const changed = isPreconditionFailure(error) ||
        (current.etag === null && (await readCalibrationDriftManifest({ token, consistent: true, client })).etag !== null);
      if (!changed) throw error;
      if (attempt < MANIFEST_WRITE_ATTEMPTS) await retryDelay();
      continue;
    }
    const verified = await readCalibrationDriftManifest({ token, consistent: true, client });
    newestOf(verified.manifest, record);
    return { manifest: verified.manifest, added };
  }
  throw new CalibrationDriftManifestConflictError(
    `Another writer changed ${CALIBRATION_DRIFT_MANIFEST_PATH} on each of ${MANIFEST_WRITE_ATTEMPTS} attempts.`,
  );
}

/**
 * Stores a report's bytes as its submission's document and lists it in the
 * drift manifest. Throws CalibrationDriftRefusedError, before anything is
 * written to the manifest, for a report the format refuses, a country that
 * is not registered, a submission that breaks the rules, or a document
 * already stored for the submission with other bytes. Any other error is no
 * fault of the report, and running again may get past it; the document may
 * then already be stored, which the next run finds. That includes
 * CalibrationDriftListingConflictError, for a stored manifest that already
 * lists the submission with other details, which needs the manifest repaired.
 */
export async function storeCalibrationDriftReport(options: {
  submission: CalibrationDriftSubmission;
  reportBytes: Uint8Array;
  token: string;
  client?: CalibrationTreeBlobClient;
}): Promise<StoredCalibrationDriftReport> {
  const { submission, reportBytes, token, client = DEFAULT_CLIENT } = options;
  checkSubmission(submission);
  const report = parseCalibrationDriftReportBytes(reportBytes);
  const country = report.country_code.toLowerCase();
  if (!isCountry(country)) throw new CalibrationDriftRefusedError(`${report.country_code} is not a registered country.`);
  const location = {
    country,
    release: report.release,
    buildId: report.build_id,
    modelPackage: report.models.measured.package,
    measuredModelVersion: report.models.measured.version,
  };
  const path = calibrationDriftReportPath({ ...location, submissionId: submission.submissionId });
  const record: CalibrationDriftReportRecord = {
    ...location,
    entry: {
      submissionId: submission.submissionId,
      buildModelVersion: report.models.build.version,
      year: report.year,
      computedAt: report.computed_at,
      acceptedAt: submission.acceptedAt,
      hfRepo: submission.hfRepo,
      hfCommitSha: submission.hfCommitSha,
      hfFolder: submission.hfFolder,
      path,
      sha256: sha256(reportBytes),
      bytes: reportBytes.byteLength,
    },
  };
  // The entry's rules are checked before the document is written.
  withCalibrationDriftReport(emptyCalibrationDriftManifest(), record);
  const documentCreated = await storeDocument({ path, bytes: reportBytes, token, client });
  const { manifest, added } = await listReport({ record, token, client });
  return {
    outcome: documentCreated || added ? "stored" : "already_stored",
    ...location,
    path,
    sha256: record.entry.sha256,
    bytes: record.entry.bytes,
    documentCreated,
    newestSubmissionId: newestOf(manifest, record),
  };
}
