// The collector's stored promotion records: one private JSON object per
// release build, saying how the build last became current or was withdrawn,
// the package's reader, and the command that writes a record unless the store
// already holds a newer one.
import { afterEach, expect, spyOn, test } from "bun:test";
import { BlobError, BlobPreconditionFailedError } from "@vercel/blob";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type { CalibrationTreeBlobClient } from "./calibration-tree-blob";

const RECORDS_MODULE = join(import.meta.dir, "calibration-tree-promotion-records.ts");
const TOKEN = "vercel_blob_rw_test_token";
const TOKEN_VARIABLE = "CALIBRATION_TREE_BLOB_READ_WRITE_TOKEN";
const WITH_TOKEN = { [TOKEN_VARIABLE]: TOKEN };
const RELEASE = "microcosm-uk-2024-25-national";
const BUILD = "uk-frs-calibration-attempt-20261113T120000Z-6cba5d71";
const EARLIER_BUILD = "uk-frs-calibration-attempt-20261001T000000Z-0a1b2c3d";
const STORED_PATH = `calibration-tree-sources/uk/promotions/${RELEASE}/${BUILD}.json`;
const ACCEPTED_AT = "2026-11-13T12:05:00Z";
const LATER = "2026-11-14T08:00:00Z";
const EARLIER = "2026-11-12T08:00:00Z";
const SUBMISSION_ID = `sub-${"5".repeat(32)}`;
const LOWER_SUBMISSION_ID = `sub-${"1".repeat(32)}`;
const HIGHER_SUBMISSION_ID = `sub-${"9".repeat(32)}`;
const DOCUMENT_KEYS = [
  "acceptedAt",
  "build",
  "country",
  "hfCommitSha",
  "hfRepo",
  "promotion",
  "release",
  "schemaVersion",
  "submissionId",
];

// While the module is missing, each test fails on its first assertion.
async function recordsModule() {
  expect(existsSync(RECORDS_MODULE)).toBe(true);
  return await import("./calibration-tree-promotion-records");
}

function promotion(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    change: "promote",
    previous_current: EARLIER_BUILD,
    withdrawn_build: null,
    verification_report_sha256: "9".repeat(64),
    forced_reason: null,
    ...overrides,
  };
}

/** A write request, as the collector's store_promotion_record writes it. */
function recordRequest(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    country: "uk",
    release: RELEASE,
    build: BUILD,
    submissionId: SUBMISSION_ID,
    acceptedAt: ACCEPTED_AT,
    hfRepo: "policyengine/populace-uk-private",
    hfCommitSha: "f".repeat(40),
    promotion: promotion(),
    ...overrides,
  };
}

/** The stored form of a request: its fields, with the schema version. */
function storedDocument(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return { schemaVersion: 1, ...recordRequest(overrides) };
}

function encoded(text: string): Uint8Array {
  return new TextEncoder().encode(text);
}

function decoded(bytes: Uint8Array): string {
  return new TextDecoder().decode(bytes);
}

interface RecordedGet {
  pathname: string;
  access: unknown;
  useCache: unknown;
  acceptEncoding: string | undefined;
  token: unknown;
}

// Vercel Blob's rules: without allowOverwrite an existing blob is not
// replaced, and a blob whose ETag differs from ifMatch is not replaced.
class InMemoryBlobStore {
  readonly blobs = new Map<string, { bytes: Uint8Array; etag: string }>();
  readonly gets: RecordedGet[] = [];
  readonly puts: { pathname: string; body: string; options: Record<string, any> }[] = [];
  /** Runs before each write, as another writer that gets in first. */
  beforeWrite: (() => void) | null = null;
  writeError: Error | null = null;
  private written = 0;

  store(pathname: string, text: string): string {
    this.written += 1;
    const etag = `"etag-${this.written}"`;
    this.blobs.set(pathname, { bytes: encoded(text), etag });
    return etag;
  }

  storeDocument(document: unknown = storedDocument()): string {
    return this.store(STORED_PATH, typeof document === "string" ? document : JSON.stringify(document));
  }

  document(): Record<string, any> {
    return JSON.parse(decoded(this.blobs.get(STORED_PATH)!.bytes));
  }

  getClient(): Pick<CalibrationTreeBlobClient, "get"> {
    const get = async (pathname: string, options: Record<string, any> = {}) => {
      const acceptEncoding = options.headers?.["accept-encoding"];
      this.gets.push({ pathname, access: options.access, useCache: options.useCache, acceptEncoding, token: options.token });
      const stored = this.blobs.get(pathname);
      if (!stored) return null;
      return {
        statusCode: 200,
        stream: new Response(Buffer.from(stored.bytes)).body,
        headers: new Headers(),
        blob: { pathname, etag: stored.etag, contentType: "application/json", size: stored.bytes.byteLength },
      };
    };
    return { get } as unknown as Pick<CalibrationTreeBlobClient, "get">;
  }

  client(): CalibrationTreeBlobClient {
    const put = async (pathname: string, body: string, options: Record<string, any>) => {
      this.puts.push({ pathname, body, options });
      const hook = this.beforeWrite;
      hook?.();
      if (this.writeError) throw this.writeError;
      const existing = this.blobs.get(pathname);
      if (existing && !options.allowOverwrite) {
        throw new BlobError("This blob already exists, use `allowOverwrite: true` if you want to overwrite it.");
      }
      if (options.ifMatch && existing?.etag !== options.ifMatch) throw new BlobPreconditionFailedError();
      return { pathname, etag: this.store(pathname, body) };
    };
    return { ...this.getClient(), put } as unknown as CalibrationTreeBlobClient;
  }
}

const temporaryDirectories: string[] = [];

afterEach(() => {
  for (const directory of temporaryDirectories.splice(0)) {
    rmSync(directory, { recursive: true, force: true });
  }
});

function requestFile(request: unknown): string {
  const directory = mkdtempSync(join(tmpdir(), "calibration-tree-promotion-records-"));
  temporaryDirectories.push(directory);
  const filePath = join(directory, "promotion-record.json");
  writeFileSync(filePath, typeof request === "string" ? request : JSON.stringify(request));
  return filePath;
}

async function writeRecord(store: InMemoryBlobStore, overrides: Record<string, unknown> = {}) {
  const records = await recordsModule();
  return records.writeStoredPromotionRecord({
    request: records.parsePromotionRecordRequest(recordRequest(overrides)),
    token: TOKEN,
    client: store.client(),
  });
}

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

// Where a record lives -------------------------------------------------------------

test("each release build's record has one path, beside the stored releases.json copy", async () => {
  const records = await recordsModule();

  expect(records.storedPromotionRecordPath("uk", RELEASE, BUILD)).toBe(STORED_PATH);
});

test.each([
  ["a country not registered", "fr", RELEASE, BUILD],
  ["a release that climbs out of its folder", "uk", "..", BUILD],
  ["a build with a folder in its name", "uk", RELEASE, `other/${BUILD}`],
  ["an empty build", "uk", RELEASE, ""],
])("no path is given for %s", async (_case, country, release, build) => {
  const records = await recordsModule();

  expect(() => records.storedPromotionRecordPath(country as never, release, build)).toThrow();
});

// The stored form ------------------------------------------------------------------

test("a stored record has exactly its keys and the promotion's five fields", async () => {
  const records = await recordsModule();
  const request = records.parsePromotionRecordRequest(recordRequest());

  const document = JSON.parse(records.storedPromotionRecordDocument(request));

  expect(Object.keys(document).sort()).toEqual(DOCUMENT_KEYS);
  expect(document).toEqual(storedDocument());
  expect(records.parseStoredPromotionRecord(JSON.stringify(document))).toEqual(document);
});

test.each([
  ["an unknown key", storedDocument({ extra: true })],
  ["another schema version", { ...storedDocument(), schemaVersion: 2 }],
  ["no submission", storedDocument({ submissionId: null })],
  ["an accepted time that is not a time", storedDocument({ acceptedAt: "yesterday" })],
  ["an unknown change", storedDocument({ promotion: promotion({ change: "rollback" }) })],
  ["a promotion without a forced_reason", storedDocument({
    promotion: Object.fromEntries(Object.entries(promotion()).filter(([key]) => key !== "forced_reason")),
  })],
  ["a report digest that is not a SHA-256", storedDocument({
    promotion: promotion({ verification_report_sha256: "A".repeat(64) }),
  })],
  ["a reason over 500 characters", storedDocument({ promotion: promotion({ forced_reason: "r".repeat(501) }) })],
  ["a previous build that is not a build name", storedDocument({ promotion: promotion({ previous_current: "../x" }) })],
])("a stored record with %s is refused", async (_case, document) => {
  const records = await recordsModule();

  expect(() => records.parseStoredPromotionRecord(JSON.stringify(document))).toThrow(
    records.StoredPromotionRecordError,
  );
});

// The collector's PromotionRecord sees a reason as Python's str.strip() does:
// U+FEFF is not white space there, so a reason of it alone is not blank, and
// the command must accept every reason the collector accepted.
test.each([
  ["a byte-order mark alone", "\ufeff", true],
  ["a byte-order mark among spaces", " \ufeff ", true],
  ["Unicode spaces alone", " \u00a0\u3000 ", false],
])("a forced reason of %s is accepted as the collector accepts it", async (_case, reason, accepted) => {
  const records = await recordsModule();
  const parse = () =>
    records.parsePromotionRecordRequest(recordRequest({ promotion: promotion({ forced_reason: reason }) }));

  if (accepted) {
    expect(parse).not.toThrow();
  } else {
    expect(parse).toThrow(records.PromotionRecordRequestError);
  }
});

// Reading a record -----------------------------------------------------------------

test("reads a stored record with get alone", async () => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();
  store.storeDocument();

  const stored = await records.readStoredPromotionRecord({
    country: "uk",
    release: RELEASE,
    build: BUILD,
    token: TOKEN,
    client: store.getClient(),
  });

  expect(stored as unknown).toEqual(storedDocument());
  expect(store.gets).toEqual([
    { pathname: STORED_PATH, access: "private", useCache: true, acceptEncoding: undefined, token: TOKEN },
  ]);
});

test("a build without a record reads as null", async () => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();

  const stored = await records.readStoredPromotionRecord({
    country: "uk",
    release: RELEASE,
    build: BUILD,
    client: store.getClient(),
  });

  expect(stored).toBeNull();
});

test("a stored record of another build is refused by the reader", async () => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();
  store.storeDocument(storedDocument({ build: EARLIER_BUILD }));

  const read = records.readStoredPromotionRecord({
    country: "uk",
    release: RELEASE,
    build: BUILD,
    client: store.getClient(),
  });

  await expect(read).rejects.toThrow(records.StoredPromotionRecordError);
});

// Writing a record -----------------------------------------------------------------

test("the first record is created only if there still is none", async () => {
  const store = new InMemoryBlobStore();

  const written = await writeRecord(store);

  expect(written).toEqual({ outcome: "stored", path: STORED_PATH, etag: store.blobs.get(STORED_PATH)!.etag });
  expect(store.document()).toEqual(storedDocument());
  const [put] = store.puts;
  expect(put.options).toMatchObject({ access: "private", token: TOKEN, addRandomSuffix: false, allowOverwrite: false });
  expect(put.options.ifMatch).toBeUndefined();
  // The stored record is read past the cache, with the strong ETag a
  // conditional write matches.
  expect(store.gets[0]).toMatchObject({ pathname: STORED_PATH, useCache: false, acceptEncoding: "identity" });
});

test("keeps the newer of two records", async () => {
  // A record accepted later stays; reprocessing an older submission changes nothing.
  const store = new InMemoryBlobStore();
  const newer = storedDocument({ acceptedAt: LATER, promotion: promotion({ forced_reason: "Newer." }) });
  store.storeDocument(newer);

  const kept = await writeRecord(store);

  expect(kept).toEqual({ outcome: "kept", path: STORED_PATH, etag: store.blobs.get(STORED_PATH)!.etag });
  expect(store.puts).toEqual([]);
  expect(store.document()).toEqual(newer);

  // A record accepted earlier is replaced, only in the version read.
  const older = new InMemoryBlobStore();
  const olderEtag = older.storeDocument(storedDocument({ acceptedAt: EARLIER }));

  const replaced = await writeRecord(older);

  expect(replaced.outcome).toBe("replaced");
  expect(older.document()).toEqual(storedDocument());
  expect(older.puts[0].options).toMatchObject({ allowOverwrite: true, ifMatch: olderEtag });
});

test.each([
  ["the same submission", SUBMISSION_ID, "kept"],
  ["a submission whose ID sorts after", HIGHER_SUBMISSION_ID, "kept"],
  ["a submission whose ID sorts before", LOWER_SUBMISSION_ID, "replaced"],
])("a record accepted at the same time from %s is %s", async (_case, storedId, outcome) => {
  const store = new InMemoryBlobStore();
  store.storeDocument(storedDocument({ submissionId: storedId }));

  const written = await writeRecord(store);

  expect(written.outcome as string).toBe(outcome);
});

test("the same instant written another way is the same time", async () => {
  const store = new InMemoryBlobStore();
  store.storeDocument(storedDocument({ acceptedAt: "2026-11-13T12:05:00.000+00:00", submissionId: HIGHER_SUBMISSION_ID }));

  const written = await writeRecord(store);

  expect(written.outcome).toBe("kept");
});

test("a stored record that breaks the rules is replaced", async () => {
  const store = new InMemoryBlobStore();
  store.storeDocument("not json");

  const written = await writeRecord(store);

  expect(written.outcome).toBe("replaced");
  expect(store.document()).toEqual(storedDocument());
});

test("a write another writer got in first starts again from the read", async () => {
  const store = new InMemoryBlobStore();
  store.storeDocument(storedDocument({ acceptedAt: EARLIER }));
  // Before this write, another writer stores a record accepted later.
  store.beforeWrite = () => {
    store.beforeWrite = null;
    store.storeDocument(storedDocument({ acceptedAt: LATER }));
  };

  const written = await writeRecord(store);

  expect(written.outcome).toBe("kept");
  expect(store.document().acceptedAt).toBe(LATER);
  expect(store.puts).toHaveLength(1);
});

test("a first write another writer got in first starts again from the read", async () => {
  const store = new InMemoryBlobStore();
  store.beforeWrite = () => {
    store.beforeWrite = null;
    store.storeDocument(storedDocument({ acceptedAt: LATER }));
  };

  const written = await writeRecord(store);

  expect(written.outcome).toBe("kept");
  expect(store.document().acceptedAt).toBe(LATER);
});

test("a write that keeps meeting another writer stops after three attempts", async () => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();
  store.storeDocument(storedDocument({ acceptedAt: EARLIER }));
  // Another writer replaces the stored record with an older one before each write.
  store.beforeWrite = () => {
    store.storeDocument(storedDocument({ acceptedAt: EARLIER }));
  };

  const error = await writeRecord(store).catch((caught: unknown) => caught);

  expect(error).toBeInstanceOf(records.PromotionRecordConflictError);
  expect(store.puts).toHaveLength(3);
});

// The command line -----------------------------------------------------------------

test("write prints what became of the record as one JSON line", async () => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();

  const { exitCode, printed } = await printedBy(() =>
    records.promotionRecordMain(["write", requestFile(recordRequest())], WITH_TOKEN, store.client()));

  expect(exitCode).toBe(0);
  expect(printed).toEqual([{ outcome: "stored", path: STORED_PATH, etag: store.blobs.get(STORED_PATH)!.etag }]);
});

test.each([
  ["no token", () => ["write", requestFile(recordRequest())], {}],
  ["no arguments", () => [], WITH_TOKEN],
  ["another action", () => ["read", requestFile(recordRequest())], WITH_TOKEN],
  ["a request that is not JSON", () => ["write", requestFile("not json")], WITH_TOKEN],
  ["a request file that does not exist", () => ["write", "/no/such/promotion-record.json"], WITH_TOKEN],
  ["a request with an unknown key", () => ["write", requestFile(recordRequest({ extra: 1 }))], WITH_TOKEN],
  ["a request missing a key", () => {
    const { hfRepo: _, ...request } = recordRequest();
    return ["write", requestFile(request)];
  }, WITH_TOKEN],
  ["a country not registered", () => ["write", requestFile(recordRequest({ country: "fr" }))], WITH_TOKEN],
  ["a release that is not a name", () => ["write", requestFile(recordRequest({ release: "../x" }))], WITH_TOKEN],
  ["a build that is not a name", () => ["write", requestFile(recordRequest({ build: "a/b" }))], WITH_TOKEN],
  ["a submission that is not an ID", () => ["write", requestFile(recordRequest({ submissionId: "sub-x" }))], WITH_TOKEN],
  ["a commit that is not a commit", () => ["write", requestFile(recordRequest({ hfCommitSha: "main" }))], WITH_TOKEN],
  ["a repo that is not a repo", () => ["write", requestFile(recordRequest({ hfRepo: "populace" }))], WITH_TOKEN],
  ["an unknown change", () => ["write", requestFile(recordRequest({ promotion: promotion({ change: "x" }) }))], WITH_TOKEN],
])("the command exits 1 with %s and touches nothing", async (_case, argv, environment) => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();

  const { exitCode, printed } = await printedBy(() =>
    records.promotionRecordMain(argv(), environment as Record<string, string>, store.client()));

  expect(exitCode).toBe(1);
  expect(printed).toEqual([]);
  expect(store.gets).toEqual([]);
  expect(store.puts).toEqual([]);
});

test("the command exits 3 when the store fails", async () => {
  const records = await recordsModule();
  const store = new InMemoryBlobStore();
  store.writeError = new Error("The store is unavailable.");

  const { exitCode, printed } = await printedBy(() =>
    records.promotionRecordMain(["write", requestFile(recordRequest())], WITH_TOKEN, store.client()));

  expect(exitCode).toBe(3);
  expect(printed).toEqual([]);
});
