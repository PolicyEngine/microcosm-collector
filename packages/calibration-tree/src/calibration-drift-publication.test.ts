// Storing a drift report in the calibration tree store, reading it back, and
// the command the collector runs to store one: the report's document first,
// then its entry in the drift manifest, replaced only if nobody else changed
// it first.
import { afterEach, expect, spyOn, test } from "bun:test";
import { BlobError, BlobPreconditionFailedError } from "@vercel/blob";
import { createHash } from "node:crypto";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type { CalibrationTreeBlobClient } from "./calibration-tree-blob";

const BLOB_MODULE = join(import.meta.dir, "calibration-drift-blob.ts");
const COMMAND_MODULE = join(import.meta.dir, "calibration-drift-publication.ts");
const TOKEN = "vercel_blob_rw_test_token";
const TOKEN_VARIABLE = "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN";
const WITH_TOKEN = { [TOKEN_VARIABLE]: TOKEN };
const MANIFEST_PATH = "calibration-drift/manifest.json";
const RELEASE = "microcosm-us-2024";
const BUILD = "us-cps-calibration-attempt-20261120T101500Z-3b3de63a";
const SUBMISSION = `sub-${"a".repeat(32)}`;
const OTHER_SUBMISSION = `sub-${"b".repeat(32)}`;
const HF_COMMIT = "1".repeat(40);
const HF_FOLDER = `drift/${RELEASE}/${BUILD}/policyengine-us_1.459.0`;
const DOCUMENT_PATH = `calibration-drift/us/${RELEASE}/${BUILD}/policyengine-us_1.459.0/${SUBMISSION}.json`;

// While a module is missing, each test fails on its first assertion.
async function blobModule() {
  expect(existsSync(BLOB_MODULE)).toBe(true);
  return await import("./calibration-drift-blob");
}

async function commandModule() {
  expect(existsSync(COMMAND_MODULE)).toBe(true);
  return await import("./calibration-drift-publication");
}

async function driftModule() {
  expect(existsSync(join(import.meta.dir, "calibration-drift.ts"))).toBe(true);
  return await import("./calibration-drift");
}

function reportDocument(overrides: Record<string, unknown> = {}): Record<string, unknown> {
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
    headline_totals: [{ name: "snap", build_model_value: 99800000000.0, measured_model_value: 101200000000.0 }],
    targets: [{
      name: "usda.snap.benefits.total@2024",
      target_value: 100300000000.0,
      build_model_value: 99800000000.0,
      measured_model_value: 101200000000.0,
    }],
    not_measured: [],
    ...overrides,
  };
}

// Spacing the parser ignores, so a test can tell the exact bytes were kept.
function reportBytes(overrides: Record<string, unknown> = {}): Uint8Array {
  return new TextEncoder().encode(`${JSON.stringify(reportDocument(overrides), null, 3)}\n`);
}

function sha256(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

function submission(overrides: Record<string, unknown> = {}) {
  return {
    submissionId: SUBMISSION,
    acceptedAt: "2026-12-08T06:05:00Z",
    hfRepo: "policyengine/populace-us",
    hfCommitSha: HF_COMMIT,
    hfFolder: HF_FOLDER,
    ...overrides,
  };
}

function asBytes(body: unknown): Uint8Array {
  if (typeof body === "string") return new TextEncoder().encode(body);
  if (body instanceof Uint8Array) return new Uint8Array(body);
  throw new Error(`The fake store cannot hold a ${typeof body} body.`);
}

interface RecordedPut {
  pathname: string;
  options: Record<string, any>;
}

interface RecordedGet {
  pathname: string;
  options: Record<string, any>;
}

// Vercel Blob's rules: without allowOverwrite an existing blob is not
// replaced, and a blob whose ETag differs from ifMatch is not replaced.
class InMemoryBlobStore {
  readonly blobs = new Map<string, { bytes: Uint8Array; etag: string }>();
  readonly gets: RecordedGet[] = [];
  readonly puts: RecordedPut[] = [];
  // Called before each write, with the path being written.
  beforeWrite: ((pathname: string) => void) | null = null;
  writeError: Error | null = null;
  private written = 0;

  store(pathname: string, bytes: Uint8Array): string {
    this.written += 1;
    const etag = `"etag-${this.written}"`;
    this.blobs.set(pathname, { bytes, etag });
    return etag;
  }

  text(pathname: string): string {
    return new TextDecoder().decode(this.blobs.get(pathname)!.bytes);
  }

  manifest(): Record<string, any> {
    return JSON.parse(this.text(MANIFEST_PATH));
  }

  client(): CalibrationTreeBlobClient {
    const get = async (pathname: string, options: Record<string, any> = {}) => {
      this.gets.push({ pathname, options });
      const stored = this.blobs.get(pathname);
      if (!stored) return null;
      return {
        statusCode: 200,
        stream: new Response(Buffer.from(stored.bytes)).body,
        headers: new Headers(),
        blob: { pathname, etag: stored.etag, contentType: "application/json", size: stored.bytes.byteLength },
      };
    };
    const put = async (pathname: string, body: unknown, options: Record<string, any>) => {
      this.puts.push({ pathname, options });
      this.beforeWrite?.(pathname);
      if (this.writeError) throw this.writeError;
      const existing = this.blobs.get(pathname);
      if (existing && !options.allowOverwrite) {
        throw new BlobError("This blob already exists, use `allowOverwrite: true` if you want to overwrite it.");
      }
      if (options.ifMatch && existing?.etag !== options.ifMatch) throw new BlobPreconditionFailedError();
      return { pathname, etag: this.store(pathname, asBytes(body)) };
    };
    return { get, put } as unknown as CalibrationTreeBlobClient;
  }
}

const temporaryDirectories: string[] = [];

afterEach(() => {
  for (const directory of temporaryDirectories.splice(0)) {
    rmSync(directory, { recursive: true, force: true });
  }
});

function temporaryFile(name: string, contents: string | Uint8Array): string {
  const directory = mkdtempSync(join(tmpdir(), "calibration-drift-"));
  temporaryDirectories.push(directory);
  const filePath = join(directory, name);
  writeFileSync(filePath, contents);
  return filePath;
}

async function store(
  blobs: InMemoryBlobStore,
  bytes: Uint8Array = reportBytes(),
  overrides: Record<string, unknown> = {},
) {
  const module = await blobModule();
  return module.storeCalibrationDriftReport({
    submission: submission(overrides),
    reportBytes: bytes,
    token: TOKEN,
    client: blobs.client(),
  });
}

// A manifest already holding another submission's report of the same build.
async function manifestWithOtherReport(): Promise<string> {
  return await manifestListing(OTHER_SUBMISSION);
}

// A manifest listing `submissionId` with a report of the same build whose
// SHA-256 is not that of reportBytes().
async function manifestListing(submissionId: string): Promise<string> {
  const drift = await driftModule();
  const { manifest } = drift.withCalibrationDriftReport(drift.emptyCalibrationDriftManifest(), {
    country: "us",
    release: RELEASE,
    buildId: BUILD,
    modelPackage: "policyengine-us",
    measuredModelVersion: "1.459.0",
    entry: {
      submissionId,
      buildModelVersion: "1.400.0",
      year: 2024,
      computedAt: "2026-12-04T06:00:00Z",
      acceptedAt: "2026-12-04T06:05:00Z",
      hfRepo: "policyengine/populace-us",
      hfCommitSha: HF_COMMIT,
      hfFolder: HF_FOLDER,
      path: `calibration-drift/us/${RELEASE}/${BUILD}/policyengine-us_1.459.0/${submissionId}.json`,
      sha256: "8".repeat(64),
      bytes: 100,
    },
  });
  return drift.serializeCalibrationDriftManifest(manifest);
}

// Storing a report ----------------------------------------------------------------------

test("a report is stored as its own document, then listed in the drift manifest", async () => {
  const blobs = new InMemoryBlobStore();
  const bytes = reportBytes();

  const stored = await store(blobs, bytes);

  expect(blobs.puts.map((put) => put.pathname)).toEqual([DOCUMENT_PATH, MANIFEST_PATH]);
  expect(blobs.blobs.get(DOCUMENT_PATH)!.bytes).toEqual(bytes);
  expect(blobs.puts[0].options).toMatchObject({
    access: "private",
    token: TOKEN,
    addRandomSuffix: false,
    allowOverwrite: false,
    contentType: "application/json; charset=utf-8",
  });
  expect(blobs.puts[1].options).toMatchObject({
    access: "private",
    token: TOKEN,
    addRandomSuffix: false,
    allowOverwrite: false,
    contentType: "application/json; charset=utf-8",
    cacheControlMaxAge: 60,
  });
  const [entry] = blobs.manifest().countries.us.builds[0].measuredVersions[0].reports;
  expect(entry).toEqual({
    submissionId: SUBMISSION,
    buildModelVersion: "1.400.0",
    year: 2024,
    computedAt: "2026-12-08T06:00:00Z",
    acceptedAt: "2026-12-08T06:05:00Z",
    hfRepo: "policyengine/populace-us",
    hfCommitSha: HF_COMMIT,
    hfFolder: HF_FOLDER,
    path: DOCUMENT_PATH,
    sha256: sha256(bytes),
    bytes: bytes.byteLength,
  });
  expect(stored).toEqual({
    outcome: "stored",
    country: "us",
    release: RELEASE,
    buildId: BUILD,
    modelPackage: "policyengine-us",
    measuredModelVersion: "1.459.0",
    path: DOCUMENT_PATH,
    sha256: sha256(bytes),
    bytes: bytes.byteLength,
    documentCreated: true,
    newestSubmissionId: SUBMISSION,
  });
});

test("storing the same submission again writes nothing", async () => {
  const blobs = new InMemoryBlobStore();
  await store(blobs);
  const manifestBefore = blobs.text(MANIFEST_PATH);
  blobs.puts.length = 0;

  const again = await store(blobs);

  expect(blobs.puts).toEqual([]);
  expect(blobs.text(MANIFEST_PATH)).toBe(manifestBefore);
  expect(again.outcome).toBe("already_stored");
  expect(again.documentCreated).toBe(false);
});

test("a document an earlier attempt left is kept, and the report is listed", async () => {
  const blobs = new InMemoryBlobStore();
  const bytes = reportBytes();
  blobs.store(DOCUMENT_PATH, bytes);

  const stored = await store(blobs, bytes);

  expect(blobs.puts.map((put) => put.pathname)).toEqual([MANIFEST_PATH]);
  expect(stored.outcome).toBe("stored");
  expect(stored.documentCreated).toBe(false);
});

test("a document stored for the submission with other bytes is refused and nothing is listed", async () => {
  const drift = await driftModule();
  const blobs = new InMemoryBlobStore();
  blobs.store(DOCUMENT_PATH, reportBytes({ year: 2025 }));

  await expect(store(blobs)).rejects.toThrow(drift.CalibrationDriftRefusedError);
  expect(blobs.puts).toEqual([]);
  expect(blobs.blobs.has(MANIFEST_PATH)).toBe(false);
});

test.each([
  ["bytes that are not JSON", new TextEncoder().encode("{")],
  ["a report the format refuses", reportBytes({ targets: [] })],
  ["a report from a country not registered", reportBytes({ country_code: "FR" })],
])("%s is refused before the store is read", async (_case, bytes) => {
  const drift = await driftModule();
  const blobs = new InMemoryBlobStore();

  await expect(store(blobs, bytes)).rejects.toThrow(drift.CalibrationDriftRefusedError);
  expect(blobs.gets).toEqual([]);
  expect(blobs.puts).toEqual([]);
});

test.each([
  ["a submission ID that is not one", { submissionId: "sub-1" }],
  ["an accepted time that is not UTC", { acceptedAt: "2026-12-08T06:05:00+01:00" }],
  ["a commit that is not one", { hfCommitSha: "main" }],
])("a submission with %s is refused before the store is read", async (_case, overrides) => {
  const drift = await driftModule();
  const blobs = new InMemoryBlobStore();

  await expect(store(blobs, reportBytes(), overrides)).rejects.toThrow(drift.CalibrationDriftRefusedError);
  expect(blobs.gets).toEqual([]);
});

test("the manifest keeps the reports it already lists", async () => {
  const blobs = new InMemoryBlobStore();
  blobs.store(MANIFEST_PATH, new TextEncoder().encode(await manifestWithOtherReport()));

  const stored = await store(blobs);

  const [group] = blobs.manifest().countries.us.builds[0].measuredVersions;
  expect(group.reports.map((entry: { submissionId: string }) => entry.submissionId)).toEqual([
    SUBMISSION,
    OTHER_SUBMISSION,
  ]);
  expect(group.newestSubmissionId).toBe(SUBMISSION);
  expect(stored.newestSubmissionId).toBe(SUBMISSION);
  expect(blobs.puts[1].options).toMatchObject({ allowOverwrite: true, ifMatch: '"etag-1"' });
});

test("a manifest another writer changed after it was read is read again and written once more", async () => {
  const blobs = new InMemoryBlobStore();
  const otherManifest = new TextEncoder().encode(await manifestWithOtherReport());
  let changed = false;
  blobs.beforeWrite = (pathname) => {
    if (pathname === MANIFEST_PATH && !changed) {
      changed = true;
      blobs.store(MANIFEST_PATH, otherManifest);
    }
  };

  await store(blobs);

  expect(blobs.puts.map((put) => put.pathname)).toEqual([DOCUMENT_PATH, MANIFEST_PATH, MANIFEST_PATH]);
  const [group] = blobs.manifest().countries.us.builds[0].measuredVersions;
  expect(group.reports).toHaveLength(2);
});

test("a manifest another writer changes on every attempt fails the store without a refusal", async () => {
  const drift = await driftModule();
  const blobs = new InMemoryBlobStore();
  const otherManifest = new TextEncoder().encode(await manifestWithOtherReport());
  blobs.beforeWrite = (pathname) => {
    if (pathname === MANIFEST_PATH) blobs.store(MANIFEST_PATH, otherManifest);
  };

  const error = await store(blobs).catch((caught: unknown) => caught);

  expect(error).toBeInstanceOf(Error);
  expect(error).not.toBeInstanceOf(drift.CalibrationDriftRefusedError);
  expect(blobs.puts.filter((put) => put.pathname === MANIFEST_PATH)).toHaveLength(2);
});

// Reading the store -----------------------------------------------------------------------

test("the manifest reader gives an empty manifest before any report is stored", async () => {
  const module = await blobModule();
  const blobs = new InMemoryBlobStore();

  const read = await module.readCalibrationDriftManifest({ token: TOKEN, client: blobs.client() });

  expect(read).toEqual({ manifest: { schemaVersion: 1, countries: {} }, etag: null });
});

test("a consistent manifest read skips the cache and asks for the stored bytes", async () => {
  const module = await blobModule();
  const blobs = new InMemoryBlobStore();
  await store(blobs);
  blobs.gets.length = 0;

  const read = await module.readCalibrationDriftManifest({ token: TOKEN, consistent: true, client: blobs.client() });

  expect(read.etag).toBe(blobs.blobs.get(MANIFEST_PATH)!.etag);
  expect(read.manifest.countries.us!.builds[0].buildId).toBe(BUILD);
  expect(blobs.gets[0].options).toMatchObject({
    access: "private",
    useCache: false,
    headers: { "accept-encoding": "identity" },
  });
});

test("a listed report reads back as the report, checked against its entry", async () => {
  const module = await blobModule();
  const blobs = new InMemoryBlobStore();
  await store(blobs);
  const { manifest } = await module.readCalibrationDriftManifest({ client: blobs.client() });
  const [entry] = manifest.countries.us!.builds[0].measuredVersions[0].reports;

  const report = await module.readCalibrationDriftReport({ entry, client: blobs.client() });

  expect(report.build_id).toBe(BUILD);
  expect(report.models.measured.version).toBe("1.459.0");
});

test("a listed report whose document is missing or differs is not read", async () => {
  const module = await blobModule();
  const blobs = new InMemoryBlobStore();
  await store(blobs);
  const { manifest } = await module.readCalibrationDriftManifest({ client: blobs.client() });
  const [entry] = manifest.countries.us!.builds[0].measuredVersions[0].reports;

  blobs.store(DOCUMENT_PATH, reportBytes({ year: 2025 }));
  await expect(module.readCalibrationDriftReport({ entry, client: blobs.client() })).rejects.toThrow();
  blobs.blobs.delete(DOCUMENT_PATH);
  await expect(module.readCalibrationDriftReport({ entry, client: blobs.client() })).rejects.toThrow();
});

// The command line ------------------------------------------------------------------------

async function printedBy(run: () => Promise<number>): Promise<{ exitCode: number; printed: unknown[] }> {
  const log = spyOn(console, "log").mockImplementation(() => {});
  const failure = spyOn(console, "error").mockImplementation(() => {});
  try {
    const exitCode = await run();
    return { exitCode, printed: log.mock.calls.map((call) => JSON.parse(String(call[0]))) };
  } finally {
    log.mockRestore();
    failure.mockRestore();
  }
}

function requestFile(bytes: Uint8Array = reportBytes(), overrides: Record<string, unknown> = {}): string {
  return temporaryFile("publication.json", JSON.stringify({
    ...submission(),
    sha256: sha256(bytes),
    reportFile: temporaryFile("drift_report.json", bytes),
    ...overrides,
  }));
}

test("the command stores the report and prints what it stored as one JSON line", async () => {
  const command = await commandModule();
  const blobs = new InMemoryBlobStore();
  const bytes = reportBytes();

  const { exitCode, printed } = await printedBy(() =>
    command.calibrationDriftPublicationMain([requestFile(bytes)], WITH_TOKEN, blobs.client()));

  expect(exitCode).toBe(0);
  expect(printed).toEqual([expect.objectContaining({
    outcome: "stored",
    path: DOCUMENT_PATH,
    sha256: sha256(bytes),
    newestSubmissionId: SUBMISSION,
  })]);
  expect(blobs.blobs.get(DOCUMENT_PATH)!.bytes).toEqual(bytes);
});

test("the command exits 2 for a report it refuses", async () => {
  const command = await commandModule();
  const blobs = new InMemoryBlobStore();

  const { exitCode, printed } = await printedBy(() =>
    command.calibrationDriftPublicationMain([requestFile(reportBytes({ targets: [] }))], WITH_TOKEN, blobs.client()));

  expect(exitCode).toBe(2);
  expect(printed).toEqual([]);
});

// A manifest the reader refuses, such as one a newer package wrote, is no
// fault of the report: the store is retried, never the submission rejected.
test("a stored manifest the reader refuses fails the store without a refusal", async () => {
  const drift = await driftModule();
  const blobs = new InMemoryBlobStore();
  blobs.store(MANIFEST_PATH, new TextEncoder().encode(JSON.stringify({ schemaVersion: 2, countries: {} })));

  const error = await store(blobs).catch((caught: unknown) => caught);

  expect(error).toBeInstanceOf(Error);
  expect(error).not.toBeInstanceOf(drift.CalibrationDriftRefusedError);
  expect(blobs.puts.filter((put) => put.pathname === MANIFEST_PATH)).toEqual([]);
});

test.each([
  ["is not JSON", "not json"],
  ["has another schema version", JSON.stringify({ schemaVersion: 2, countries: {} })],
])("the command exits 3 when the stored manifest %s", async (_case, stored) => {
  const command = await commandModule();
  const blobs = new InMemoryBlobStore();
  blobs.store(MANIFEST_PATH, new TextEncoder().encode(stored));

  const { exitCode } = await printedBy(() =>
    command.calibrationDriftPublicationMain([requestFile()], WITH_TOKEN, blobs.client()));

  expect(exitCode).toBe(3);
});

// The document is stored before the listing; a manifest that already lists
// the submission with other details disagrees with the store, so the store is
// retried rather than the submission rejected.
test("a stored manifest listing the submission with other details fails the store without a refusal", async () => {
  const drift = await driftModule();
  const blobs = new InMemoryBlobStore();
  const listed = await manifestListing(SUBMISSION);
  blobs.store(MANIFEST_PATH, new TextEncoder().encode(listed));

  const error = await store(blobs).catch((caught: unknown) => caught);

  expect(error).not.toBeInstanceOf(drift.CalibrationDriftRefusedError);
  expect(error).toBeInstanceOf(Error);
  expect(blobs.text(MANIFEST_PATH)).toBe(listed);
});

test("the command exits 3 when the stored manifest lists the submission with other details", async () => {
  const command = await commandModule();
  const blobs = new InMemoryBlobStore();
  blobs.store(MANIFEST_PATH, new TextEncoder().encode(await manifestListing(SUBMISSION)));

  const { exitCode, printed } = await printedBy(() =>
    command.calibrationDriftPublicationMain([requestFile()], WITH_TOKEN, blobs.client()));

  expect(exitCode).toBe(3);
  expect(printed).toEqual([]);
});

test("the command exits 3 when the store cannot be written", async () => {
  const command = await commandModule();
  const blobs = new InMemoryBlobStore();
  blobs.writeError = new Error("The store is unavailable.");

  const { exitCode } = await printedBy(() =>
    command.calibrationDriftPublicationMain([requestFile()], WITH_TOKEN, blobs.client()));

  expect(exitCode).toBe(3);
});

test.each([
  ["no token", () => [requestFile()], {}],
  ["no arguments", () => [], WITH_TOKEN],
  ["two arguments", () => [requestFile(), requestFile()], WITH_TOKEN],
  ["a request that is not JSON", () => ["/no/such/publication.json"], WITH_TOKEN],
  ["a request with an unknown key", () => [requestFile(reportBytes(), { extra: 1 })], WITH_TOKEN],
  ["a report file that cannot be read", () => [requestFile(reportBytes(), { reportFile: "/no/such/report.json" })], WITH_TOKEN],
  ["a report whose SHA-256 is not the request's", () => [requestFile(reportBytes(), { sha256: "0".repeat(64) })], WITH_TOKEN],
])("the command exits 1 with %s, reading nothing from the store", async (_case, argv, environment) => {
  const command = await commandModule();
  const blobs = new InMemoryBlobStore();

  const { exitCode } = await printedBy(() =>
    command.calibrationDriftPublicationMain(argv(), environment as Record<string, string>, blobs.client()));

  expect(exitCode).toBe(1);
  expect(blobs.gets).toEqual([]);
  expect(blobs.puts).toEqual([]);
});
