// Stores one drift report in the calibration tree store (calibration-drift.ts).
// The collector runs it as its own Bun process, with the store's read-write
// token in CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN, while it holds the lock
// every calibration tree writer takes:
//
//   bun run src/calibration-drift-publication.ts PUBLICATION.json
//
// PUBLICATION.json holds the submission and the report file:
//
//   {"submissionId": "sub-...", "acceptedAt": "2026-12-08T06:05:00Z",
//    "hfRepo": "<owner>/<name>", "hfCommitSha": "...", "hfFolder": "drift/...",
//    "sha256": "<the report file's SHA-256>", "reportFile": "<its path>"}
//
// It stores the file's bytes as the submission's document, lists the report
// in the drift manifest, and prints one JSON line:
//
//   {"outcome": "stored", "country": "us", "release": "...", "buildId": "...",
//    "modelPackage": "policyengine-us", "measuredModelVersion": "1.459.0",
//    "path": "calibration-drift/...", "sha256": "...", "bytes": 1234,
//    "documentCreated": true, "newestSubmissionId": "sub-..."}
//
// `outcome` is `already_stored` when the document and its manifest entry
// were both there, as when a submission is processed again.
//
// The exit codes other than 0:
//
//   1  the request could not be followed: no token, a malformed request, or a
//      report file that cannot be read or does not have the request's SHA-256;
//      nothing was read from the store;
//   2  the drift rules refuse the report, or its document is already stored
//      with other bytes; nothing was listed;
//   3  anything else, including any error from the store, a stored manifest
//      this package cannot read or that already lists the submission with
//      other details, and another writer changing the manifest on each
//      attempt; running again may succeed.
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import { CalibrationDriftRefusedError } from "./calibration-drift";
import { storeCalibrationDriftReport, type StoredCalibrationDriftReport } from "./calibration-drift-blob";
import { isSha256 } from "./calibration-tree-artifact";
import type { CalibrationTreeBlobClient } from "./calibration-tree-blob";

export const CALIBRATION_DRIFT_PUBLICATION_EXIT_REQUEST_ERROR = 1;
export const CALIBRATION_DRIFT_PUBLICATION_EXIT_REFUSED = 2;
export const CALIBRATION_DRIFT_PUBLICATION_EXIT_STORE_ERROR = 3;
export const CALIBRATION_DRIFT_PUBLICATION_TOKEN_VARIABLE = "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN";

const USAGE = "Usage: bun run src/calibration-drift-publication.ts PUBLICATION.json";
const REQUEST_KEYS = ["acceptedAt", "hfCommitSha", "hfFolder", "hfRepo", "reportFile", "sha256", "submissionId"];

/** The request could not be followed; nothing was read or written. */
export class CalibrationDriftPublicationRequestError extends Error {}

export interface CalibrationDriftPublicationRequest {
  submissionId: string;
  acceptedAt: string;
  hfRepo: string;
  hfCommitSha: string;
  hfFolder: string;
  sha256: string;
  reportFile: string;
}

/** Checks a publication request read from JSON. */
export function parseCalibrationDriftPublicationRequest(value: unknown): CalibrationDriftPublicationRequest {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new CalibrationDriftPublicationRequestError("The request must be a JSON object.");
  }
  const request = value as Record<string, unknown>;
  const present = Object.keys(request).sort();
  if (present.length !== REQUEST_KEYS.length || present.some((key, index) => key !== REQUEST_KEYS[index])) {
    throw new CalibrationDriftPublicationRequestError(`The request must have exactly ${REQUEST_KEYS.join(", ")}.`);
  }
  for (const key of REQUEST_KEYS) {
    if (typeof request[key] !== "string" || !request[key]) {
      throw new CalibrationDriftPublicationRequestError(`${key} must be a non-empty string.`);
    }
  }
  if (!isSha256(request.sha256 as string)) {
    throw new CalibrationDriftPublicationRequestError("sha256 must be a SHA-256.");
  }
  return request as unknown as CalibrationDriftPublicationRequest;
}

function requestFromFile(file: string): CalibrationDriftPublicationRequest {
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    throw new CalibrationDriftPublicationRequestError(
      `The request ${file} could not be read as JSON: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  return parseCalibrationDriftPublicationRequest(parsed);
}

function reportBytes(request: CalibrationDriftPublicationRequest): Uint8Array {
  let bytes: Uint8Array;
  try {
    bytes = new Uint8Array(readFileSync(request.reportFile));
  } catch (error) {
    throw new CalibrationDriftPublicationRequestError(
      `The report ${request.reportFile} could not be read: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  if (createHash("sha256").update(bytes).digest("hex") !== request.sha256) {
    throw new CalibrationDriftPublicationRequestError(`The report ${request.reportFile} does not have the request's SHA-256.`);
  }
  return bytes;
}

/** The exit code for an error that stopped the command. */
export function calibrationDriftPublicationExitCode(error: unknown): number {
  if (error instanceof CalibrationDriftPublicationRequestError) return CALIBRATION_DRIFT_PUBLICATION_EXIT_REQUEST_ERROR;
  if (error instanceof CalibrationDriftRefusedError) return CALIBRATION_DRIFT_PUBLICATION_EXIT_REFUSED;
  return CALIBRATION_DRIFT_PUBLICATION_EXIT_STORE_ERROR;
}

/** The command line: returns the process exit code. */
export async function calibrationDriftPublicationMain(
  argv: string[],
  environment: Record<string, string | undefined> = process.env,
  client?: CalibrationTreeBlobClient,
): Promise<number> {
  try {
    if (argv.length !== 1 || !argv[0]) throw new CalibrationDriftPublicationRequestError(USAGE);
    const token = environment[CALIBRATION_DRIFT_PUBLICATION_TOKEN_VARIABLE]?.trim();
    if (!token) {
      throw new CalibrationDriftPublicationRequestError(`${CALIBRATION_DRIFT_PUBLICATION_TOKEN_VARIABLE} is required.`);
    }
    const request = requestFromFile(argv[0]);
    const { submissionId, acceptedAt, hfRepo, hfCommitSha, hfFolder } = request;
    const stored: StoredCalibrationDriftReport = await storeCalibrationDriftReport({
      submission: { submissionId, acceptedAt, hfRepo, hfCommitSha, hfFolder },
      reportBytes: reportBytes(request),
      token,
      client,
    });
    console.log(JSON.stringify(stored));
    return 0;
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error));
    return calibrationDriftPublicationExitCode(error);
  }
}

if (import.meta.main) {
  process.exitCode = await calibrationDriftPublicationMain(Bun.argv.slice(2));
}
