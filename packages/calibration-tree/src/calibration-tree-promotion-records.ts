// The collector's promotion records: one private JSON object per release
// build, beside the stored releases.json copy
// (calibration-tree-releases-record.ts), saying how the build last became
// current or was withdrawn:
//
//   calibration-tree-sources/<country>/promotions/<release>/<build>.json
//
// The collector writes a record when a releases-record submission names a
// promotion (store_promotion_record), under the build the change is about:
// the withdrawn build for a withdrawal, else the build made current. It runs
// this file as its own Bun process, with the store's read-write token in
// CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN:
//
//   bun run src/calibration-tree-promotion-records.ts write REQUEST.json
//
// REQUEST.json holds the record's fields:
//
//   {"country": "uk", "release": "...", "build": "...",
//    "submissionId": "sub-...", "acceptedAt": "2026-11-13T12:05:00Z",
//    "hfRepo": "<owner>/<name>", "hfCommitSha": "...",
//    "promotion": {"change": "promote", "previous_current": "...",
//                  "withdrawn_build": null,
//                  "verification_report_sha256": "...",
//                  "forced_reason": null}}
//
// The stored record is that object with "schemaVersion": 1. The record of the
// submission accepted last stays: a write finds the stored record past the
// cache, keeps it when it was accepted later, or at the same time by a
// submission whose ID sorts after or equals this one, and otherwise replaces
// only the version it read (or creates the record only if there still is
// none). After another writer's change it starts again from the read, up to
// three writes. It prints one JSON line:
//
//   {"outcome": "stored" | "replaced" | "kept", "path": "...", "etag": "\"...\""}
//
// The exit codes other than 0:
//
//   1  the request could not be followed: no token, arguments other than
//      `write REQUEST.json`, or a request file that cannot be read or breaks
//      the rules; nothing was read or written;
//   3  anything else, including any error from the store and another writer
//      changing the record on each of three writes; running again may succeed.
import { BlobPreconditionFailedError, get, put } from "@vercel/blob";
import { readFileSync } from "node:fs";

import type { CalibrationTreeBlobClient } from "./calibration-tree-blob";
import { CALIBRATION_TREE_PUBLICATION_TOKEN_VARIABLE, isWeakEtag } from "./calibration-tree-publication";
import { isHfCommitSha, isHfRepo } from "./calibration-tree-releases-record";
import { isCountry, type MicrocosmCountry } from "./countries";
import { isSafeIdentifier } from "./release-record";

export const STORED_PROMOTION_RECORD_SCHEMA_VERSION = 1;
export const PROMOTION_RECORD_EXIT_REQUEST_ERROR = 1;
export const PROMOTION_RECORD_EXIT_STORE_ERROR = 3;
/** The most writes one command makes before another writer's changes stop it. */
export const PROMOTION_RECORD_WRITE_ATTEMPTS = 3;
/** The emitter's limit on a forced reason, in Unicode code points. */
export const MAX_FORCED_REASON_CHARACTERS = 500;
export const PROMOTION_CHANGES = ["promote", "publish", "withdraw"] as const;

// As the releases.json copy is written: readers see a change within a minute.
const RECORD_CACHE_SECONDS = 60;
const USAGE = "Usage: bun run src/calibration-tree-promotion-records.ts write REQUEST.json";
const REQUEST_KEYS = [
  "acceptedAt",
  "build",
  "country",
  "hfCommitSha",
  "hfRepo",
  "promotion",
  "release",
  "submissionId",
];
const DOCUMENT_KEYS = [...REQUEST_KEYS, "schemaVersion"].sort();
const PROMOTION_KEYS = [
  "change",
  "forced_reason",
  "previous_current",
  "verification_report_sha256",
  "withdrawn_build",
];
const SUBMISSION_ID_RE = /^sub-[0-9a-f]{32}$/;
const SHA256_RE = /^[0-9a-f]{64}$/;
// As the collector writes accepted_at, or any other ISO 8601 time with seconds
// and an offset.
const ACCEPTED_AT_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/;
// The emitter's refused characters in a forced reason.
const REFUSED_REASON_CHARACTERS_RE = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/;
// A blank reason: white space alone, as Python's str.strip() removes it. That is
// JavaScript's white space without U+FEFF, which Python keeps; the other
// characters Python removes and JavaScript keeps are refused characters above.
const BLANK_REASON_RE = /^[^\S\uFEFF]*$/;

export type PromotionChange = (typeof PROMOTION_CHANGES)[number];

/** How a build became current, or which build was withdrawn. */
export interface Promotion {
  change: PromotionChange;
  /** The build current before the change, if any. */
  previous_current: string | null;
  /** The build a `withdraw` withdrew; null for any other change. */
  withdrawn_build: string | null;
  verification_report_sha256: string | null;
  forced_reason: string | null;
}

/** A record's fields, as the collector asks for them to be stored. */
export interface PromotionRecordRequest {
  country: MicrocosmCountry;
  release: string;
  /** The build the change is about: the withdrawn build for a `withdraw`. */
  build: string;
  submissionId: string;
  /** When the collector accepted the submission. */
  acceptedAt: string;
  hfRepo: string;
  /** The commit that wrote the submitted releases.json. */
  hfCommitSha: string;
  promotion: Promotion;
}

/** A stored record: the request's fields with the schema version. */
export interface StoredPromotionRecord extends PromotionRecordRequest {
  schemaVersion: typeof STORED_PROMOTION_RECORD_SCHEMA_VERSION;
}

export interface WrittenPromotionRecord {
  outcome: "stored" | "replaced" | "kept";
  path: string;
  /** The stored record's ETag: the one written, or the one kept. */
  etag: string;
}

/** The request could not be followed; nothing was read or written. */
export class PromotionRecordRequestError extends Error {}

/** A stored record breaks the rules of its form. */
export class StoredPromotionRecordError extends Error {}

/** Another writer changed the record before each of the command's writes. */
export class PromotionRecordConflictError extends Error {}

type ErrorClass = new (message: string) => Error;

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value != null && typeof value === "object" && !Array.isArray(value);
}

function hasExactly(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const present = Object.keys(value).sort();
  const expected = [...keys].sort();
  return present.length === expected.length && present.every((key, index) => key === expected[index]);
}

/** The time `acceptedAt` names, in milliseconds, or NaN for any other text. */
function acceptedTime(value: unknown): number {
  return typeof value === "string" && ACCEPTED_AT_RE.test(value) ? Date.parse(value) : Number.NaN;
}

/** The path of a release build's record. */
export function storedPromotionRecordPath(country: MicrocosmCountry, release: string, build: string): string {
  if (!isCountry(country)) throw new Error(`${String(country)} is not a registered country.`);
  if (!isSafeIdentifier(release)) throw new Error(`release ${String(release)} is not a safe identifier.`);
  if (!isSafeIdentifier(build)) throw new Error(`build ${String(build)} is not a safe identifier.`);
  return `calibration-tree-sources/${country}/promotions/${release}/${build}.json`;
}

function checkedPromotion(value: unknown, failure: ErrorClass): Promotion {
  const refuse = (message: string): never => {
    throw new failure(`promotion ${message}`);
  };
  if (!isPlainObject(value) || !hasExactly(value, PROMOTION_KEYS)) {
    return refuse(`must have exactly ${PROMOTION_KEYS.join(", ")}.`);
  }
  const { change, previous_current, withdrawn_build, verification_report_sha256, forced_reason } = value;
  if (typeof change !== "string" || !(PROMOTION_CHANGES as readonly string[]).includes(change)) {
    return refuse(`change must be one of ${PROMOTION_CHANGES.join(", ")}.`);
  }
  for (const [name, build] of [["previous_current", previous_current], ["withdrawn_build", withdrawn_build]] as const) {
    if (build !== null && !isSafeIdentifier(build)) refuse(`${name} must be a build name or null.`);
  }
  if (verification_report_sha256 !== null &&
      (typeof verification_report_sha256 !== "string" || !SHA256_RE.test(verification_report_sha256))) {
    refuse("verification_report_sha256 must be a SHA-256 or null.");
  }
  if (forced_reason !== null) {
    if (typeof forced_reason !== "string" || BLANK_REASON_RE.test(forced_reason)) {
      refuse("forced_reason must be text that is not blank, or null.");
    }
    const reason = forced_reason as string;
    if ([...reason].length > MAX_FORCED_REASON_CHARACTERS) {
      refuse(`forced_reason may hold at most ${MAX_FORCED_REASON_CHARACTERS} characters.`);
    }
    if (REFUSED_REASON_CHARACTERS_RE.test(reason)) {
      refuse("forced_reason may not hold control characters, U+2028 or U+2029.");
    }
  }
  if (change === "withdraw") {
    if (withdrawn_build === null) refuse("a withdraw names its withdrawn_build.");
    if (verification_report_sha256 !== null || forced_reason !== null) {
      refuse("a withdraw names no verification_report_sha256 or forced_reason.");
    }
  } else if (withdrawn_build !== null) {
    refuse(`a ${change} names no withdrawn_build.`);
  }
  return {
    change: change as PromotionChange,
    previous_current: previous_current as string | null,
    withdrawn_build: withdrawn_build as string | null,
    verification_report_sha256: verification_report_sha256 as string | null,
    forced_reason: forced_reason as string | null,
  };
}

function checkedFields(value: Record<string, unknown>, failure: ErrorClass): PromotionRecordRequest {
  const refuse = (message: string): never => {
    throw new failure(message);
  };
  const { country, release, build, submissionId, acceptedAt, hfRepo, hfCommitSha } = value;
  if (typeof country !== "string" || !isCountry(country)) refuse(`country ${String(country)} is not a registered country.`);
  if (!isSafeIdentifier(release)) refuse("release must be a release name.");
  if (!isSafeIdentifier(build)) refuse("build must be a build name.");
  if (typeof submissionId !== "string" || !SUBMISSION_ID_RE.test(submissionId)) {
    refuse("submissionId must be a submission ID.");
  }
  if (Number.isNaN(acceptedTime(acceptedAt))) refuse("acceptedAt must be an ISO 8601 time with an offset.");
  if (!isHfRepo(hfRepo)) refuse("hfRepo must be <owner>/<name>.");
  if (!isHfCommitSha(hfCommitSha)) refuse("hfCommitSha must be a commit.");
  return {
    country: country as MicrocosmCountry,
    release: release as string,
    build: build as string,
    submissionId: submissionId as string,
    acceptedAt: acceptedAt as string,
    hfRepo: hfRepo as string,
    hfCommitSha: hfCommitSha as string,
    promotion: checkedPromotion(value.promotion, failure),
  };
}

/** Checks a write request read from JSON. */
export function parsePromotionRecordRequest(value: unknown): PromotionRecordRequest {
  if (!isPlainObject(value) || !hasExactly(value, REQUEST_KEYS)) {
    throw new PromotionRecordRequestError(`The request must be an object with exactly ${REQUEST_KEYS.join(", ")}.`);
  }
  return checkedFields(value, PromotionRecordRequestError);
}

/** The stored form of a request, as the text written. */
export function storedPromotionRecordDocument(request: PromotionRecordRequest): string {
  const { promotion } = request;
  const document: StoredPromotionRecord = {
    schemaVersion: STORED_PROMOTION_RECORD_SCHEMA_VERSION,
    country: request.country,
    release: request.release,
    build: request.build,
    submissionId: request.submissionId,
    acceptedAt: request.acceptedAt,
    hfRepo: request.hfRepo,
    hfCommitSha: request.hfCommitSha,
    promotion: {
      change: promotion.change,
      previous_current: promotion.previous_current,
      withdrawn_build: promotion.withdrawn_build,
      verification_report_sha256: promotion.verification_report_sha256,
      forced_reason: promotion.forced_reason,
    },
  };
  return JSON.stringify(document);
}

/** A stored record, checked; StoredPromotionRecordError when it breaks the rules. */
export function parseStoredPromotionRecord(text: string): StoredPromotionRecord {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    throw new StoredPromotionRecordError("The stored promotion record is not JSON.");
  }
  if (!isPlainObject(value) || !hasExactly(value, DOCUMENT_KEYS)) {
    throw new StoredPromotionRecordError(`The stored promotion record must have exactly ${DOCUMENT_KEYS.join(", ")}.`);
  }
  if (value.schemaVersion !== STORED_PROMOTION_RECORD_SCHEMA_VERSION) {
    throw new StoredPromotionRecordError(
      `The stored promotion record's schemaVersion must be ${STORED_PROMOTION_RECORD_SCHEMA_VERSION}.`,
    );
  }
  return { schemaVersion: STORED_PROMOTION_RECORD_SCHEMA_VERSION, ...checkedFields(value, StoredPromotionRecordError) };
}

function isRecordOf(record: StoredPromotionRecord, country: string, release: string, build: string): boolean {
  return record.country === country && record.release === release && record.build === build;
}

const DEFAULT_CLIENT: CalibrationTreeBlobClient = { get, put };

/**
 * A release build's stored record, through the cache, or null when none is
 * stored. Throws StoredPromotionRecordError for a record that breaks the rules
 * or names another build.
 */
export async function readStoredPromotionRecord(options: {
  country: MicrocosmCountry;
  release: string;
  build: string;
  token?: string;
  client?: Pick<CalibrationTreeBlobClient, "get">;
}): Promise<StoredPromotionRecord | null> {
  const { country, release, build, token, client = DEFAULT_CLIENT } = options;
  const path = storedPromotionRecordPath(country, release, build);
  const result = await client.get(path, { access: "private", useCache: true, token });
  if (!result) return null;
  if (result.statusCode !== 200 || !result.stream) {
    throw new Error(`Unexpected status ${result.statusCode} reading ${path}.`);
  }
  const record = parseStoredPromotionRecord(await new Response(result.stream).text());
  if (!isRecordOf(record, country, release, build)) {
    throw new StoredPromotionRecordError(`${path} holds the record of another build.`);
  }
  return record;
}

interface StoredVersion {
  etag: string;
  /** null when the stored object breaks the rules, so it can be replaced. */
  record: StoredPromotionRecord | null;
}

/**
 * The stored version, read past the cache and uncompressed: Vercel Blob gives
 * a compressed response the weak form of the ETag, which no conditional write
 * matches. null when no record is stored.
 */
async function readStoredVersion(
  path: string,
  request: PromotionRecordRequest,
  token: string,
  client: CalibrationTreeBlobClient,
): Promise<StoredVersion | null> {
  const result = await client.get(path, {
    access: "private",
    useCache: false,
    headers: { "accept-encoding": "identity" },
    token,
  });
  if (!result) return null;
  if (result.statusCode !== 200 || !result.stream) {
    throw new Error(`Unexpected status ${result.statusCode} reading ${path}.`);
  }
  const etag = result.blob.etag;
  if (!etag) throw new Error(`${path} was read without an ETag, so it cannot be replaced safely.`);
  if (isWeakEtag(etag)) throw new Error(`${path} was read with a weak ETag, which no conditional write matches.`);
  const text = await new Response(result.stream).text();
  try {
    const record = parseStoredPromotionRecord(text);
    return { etag, record: isRecordOf(record, request.country, request.release, request.build) ? record : null };
  } catch {
    return { etag, record: null };
  }
}

/** Whether `stored` stays: accepted later, or at the same time with an ID that sorts after or equals the request's. */
function storedRecordStays(stored: StoredPromotionRecord, request: PromotionRecordRequest): boolean {
  const storedTime = acceptedTime(stored.acceptedAt);
  const requestTime = acceptedTime(request.acceptedAt);
  if (storedTime !== requestTime) return storedTime > requestTime;
  return stored.submissionId >= request.submissionId;
}

function isPreconditionFailure(error: unknown): boolean {
  return error instanceof BlobPreconditionFailedError ||
    (error instanceof Error && /precondition failed.*etag mismatch/i.test(error.message));
}

/**
 * Stores `request`'s record unless the store holds one accepted later.
 * Throws PromotionRecordConflictError when another writer changed the record
 * before each of three writes.
 */
export async function writeStoredPromotionRecord(options: {
  request: PromotionRecordRequest;
  token: string;
  client?: CalibrationTreeBlobClient;
}): Promise<WrittenPromotionRecord> {
  const { request, token, client = DEFAULT_CLIENT } = options;
  const path = storedPromotionRecordPath(request.country, request.release, request.build);
  const documentText = storedPromotionRecordDocument(request);
  for (let attempt = 0; attempt < PROMOTION_RECORD_WRITE_ATTEMPTS; attempt += 1) {
    const stored = await readStoredVersion(path, request, token, client);
    if (stored?.record && storedRecordStays(stored.record, request)) {
      return { outcome: "kept", path, etag: stored.etag };
    }
    try {
      const { etag } = await client.put(path, documentText, {
        access: "private",
        token,
        addRandomSuffix: false,
        allowOverwrite: stored !== null,
        ...(stored !== null ? { ifMatch: stored.etag } : {}),
        contentType: "application/json; charset=utf-8",
        cacheControlMaxAge: RECORD_CACHE_SECONDS,
      });
      return { outcome: stored === null ? "stored" : "replaced", path, etag };
    } catch (error) {
      if (isPreconditionFailure(error)) continue;
      // A create is refused when the object exists, by an error without a
      // code of its own, so the store is asked.
      if (stored === null && (await readStoredVersion(path, request, token, client)) !== null) continue;
      throw error;
    }
  }
  throw new PromotionRecordConflictError(
    `Another writer changed ${path} before each of ${PROMOTION_RECORD_WRITE_ATTEMPTS} writes.`,
  );
}

/** The exit code for an error that stopped the command. */
export function promotionRecordExitCode(error: unknown): number {
  return error instanceof PromotionRecordRequestError
    ? PROMOTION_RECORD_EXIT_REQUEST_ERROR
    : PROMOTION_RECORD_EXIT_STORE_ERROR;
}

function requestFromFile(file: string): PromotionRecordRequest {
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    throw new PromotionRecordRequestError(
      `The request ${file} could not be read as JSON: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  return parsePromotionRecordRequest(parsed);
}

/** Runs the command with `argv`, and returns the process exit code. */
export async function promotionRecordMain(
  argv: string[],
  environment: Record<string, string | undefined> = process.env,
  client?: CalibrationTreeBlobClient,
): Promise<number> {
  try {
    const [action, file] = argv;
    if (argv.length !== 2 || action !== "write" || !file) throw new PromotionRecordRequestError(USAGE);
    const token = environment[CALIBRATION_TREE_PUBLICATION_TOKEN_VARIABLE]?.trim();
    if (!token) {
      throw new PromotionRecordRequestError(`${CALIBRATION_TREE_PUBLICATION_TOKEN_VARIABLE} is required.`);
    }
    const written = await writeStoredPromotionRecord({ request: requestFromFile(file), token, client });
    console.log(JSON.stringify(written));
    return 0;
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error));
    return promotionRecordExitCode(error);
  }
}

if (import.meta.main) {
  process.exitCode = await promotionRecordMain(Bun.argv.slice(2));
}
