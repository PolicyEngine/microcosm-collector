# Artifact submissions

Contract version 1. The collector implements it in its intake endpoints and
worker framework; the emitter implements it in its submission module.

A build hands files to the collector as one **submission**: a kind, the build's
provenance, and an inventory of files. A `releases-record` submission hands it
a release repo's `releases.json` after a change made a build current, with
that build's provenance. A `drift-report` submission hands it a drift report:
one published build measured under one newer model version (see "Drift
reports"). The file bytes never pass through the
collector API. They go straight to a private intake bucket through signed
upload URLs, because the API accepts request bodies of at most 1 MiB and runs
with 512 MiB of memory and a 30 s request timeout. Work on the files runs later
in a worker job (Cloud Run Jobs), which has its own memory and time limits.

## Flow

1. **Credential.** `POST /v1/auth/huggingface/exchange` with the body
   `{"scope": "artifacts:submit"}`. A collector with intake switched on
   returns a session token whose `scope` claim is `artifacts:submit`, and the
   response's `scope` field says so (see "Token exchange"). An exchange without
   a body, or with `{}`, still returns a `telemetry:write` token, as before.
   Each scope works only on its own endpoints.
2. **Create.** `POST /v1/submissions` with the submission (below). The
   collector validates it, derives the submission ID, records it, and returns
   its status with one signed upload instruction for each file that is not
   yet stored.
3. **Upload.** The client sends each file with `PUT` to its URL, with exactly
   the headers the instruction lists, plus `Content-Length`. An object can be
   created only once, so a repeated upload of a stored file gets 412, which
   means it is already there.
4. **Complete.** `POST /v1/submissions/{submission_id}/complete`. The collector
   lists the submission's stored objects and checks that every inventory file
   exists, has the declared size, and carries the declared SHA-256 in its
   metadata. A missing file gets a 409, so the client uploads it and completes
   again. A stored object with another size or SHA-256 rejects the submission,
   because stored objects are never replaced. Otherwise the collector records
   each object's generation, so later overwrites cannot change what is
   processed, then records a job and dispatches it: a Cloud Task starts a
   worker job execution.
5. **Process.** The worker claims the job, reads each file at its recorded
   generation and recomputes its SHA-256, then runs the kind's handler.
6. **Result.** The client polls `GET /v1/submissions/{submission_id}` and,
   once the status is final, reads `GET /v1/submissions/{submission_id}/receipt`.

The API checks sizes and recorded digests without reading file bytes; the
worker checks the bytes. Hashing gigabytes inside a 30 s request is not safe,
so the byte-level SHA-256 check belongs to the worker.

## Token exchange

The request body is absent, `{}`, `{"scope": "telemetry:write"}` or
`{"scope": "artifacts:submit"}`. A `telemetry:write` request may also carry
`lifetime_seconds`, a positive integer, for a build on another machine (see the
README's "Tokens for builds on other machines"); `"lifetime_seconds": null` is
the same as leaving the field out. Any other field or scope, and a lifetime
with `artifacts:submit`, is refused with 422.
A successful exchange answers 200 with:

```json
{
  "access_token": "…",
  "token_type": "bearer",
  "expires_in": 3600,
  "scope": "artifacts:submit"
}
```

`scope` repeats the scope of the token, and `expires_in` is its lifetime in
seconds.

### When intake is not available

A collector may have no intake: one released before intake existed, or one
with intake switched off. A client recognises both, and never mistakes either
for an unknown submission:

| Collector | Exchange for `artifacts:submit` | Any path under `/v1/submissions` |
|---|---|---|
| Released before intake | 200 with a `telemetry:write` token and no `scope` field | 404 without a `code` |
| Intake switched off | 404 with `"code": "intake_not_enabled"` | 404 with `"code": "intake_not_enabled"` |
| Intake switched on | 200 with `"scope": "artifacts:submit"` | as in "Responses" |

**Client rule:** use a token for submissions only when the exchange answered
200 with `"scope": "artifacts:submit"`. Any other 200 answer, a 404 from the
exchange, or a 404 from a submission path without
`"code": "submission_not_found"` means intake is not available. The client
then keeps the files queued with their preserved copies, discards any
`artifacts:submit` token, sends no further submission requests to that
collector, and tries the exchange again later (for example, after an hour). It
never treats this as a final refusal, and never creates the submission again
because of it.

## The submission

```json
{
  "contract_version": 1,
  "kind": "calibration-diagnostics",
  "licensed_data": true,
  "provenance": {
    "run_id": "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71",
    "build_id": "uk-frs-calibration-attempt-20261019T083323Z-6cba5d71",
    "country_code": "UK",
    "release": "microcosm-uk-2024-25-national",
    "huggingface": {
      "repo": "policyengine/populace-uk-private",
      "commit": "0123456789abcdef0123456789abcdef01234567",
      "folder": "releases/microcosm-uk-2024-25-national/uk-frs-calibration-attempt-20261019T083323Z-6cba5d71"
    }
  },
  "files": [
    {
      "name": "calibration_diagnostics.json",
      "role": "calibration_diagnostics",
      "size": 18734221,
      "sha256": "…64 lowercase hex characters…"
    }
  ]
}
```

| Field | Rule |
|---|---|
| `contract_version` | The integer `1`. |
| `kind` | `calibration-diagnostics`, `orrery-inputs`, `releases-record` or `drift-report`. |
| `licensed_data` | Required boolean: whether the build used licensed microdata. See "Disclosure". |
| `provenance` | An object with the five keys below, plus `models` for `drift-report` and for no other kind. Each of the five is required: `release` and `huggingface` may be `null`, but are never left out. |
| `provenance.run_id` | The telemetry run ID: 1–192 characters from `A-Z`, `a-z`, `0-9`, `.`, `_`, `:` and `-`, starting with a letter or digit (`[A-Za-z0-9][A-Za-z0-9._:-]{0,191}`), as for `POST /v1/runs`. The run does not have to be registered with the collector. |
| `provenance.build_id` | The build: the attempt ID Microcosm assigns, the same from staging through release. 1–128 characters from `A-Z`, `a-z`, `0-9`, `.`, `_` and `-`, starting with a letter or digit (`[A-Za-z0-9][A-Za-z0-9._-]{0,127}`). This is the emitter interface's `safe_identifier` rule. |
| `provenance.country_code` | Two upper-case letters, as in run registration. |
| `provenance.release` | The release ID, with the `build_id` syntax. For a staged build, the candidate release it was staged for, or `null` when it names none; a staging calibration tree is labelled with it, or with the run ID. Required (not `null`) for `releases-record`: the release whose current build the change set. Required for `drift-report`: the release of the published build measured. |
| `provenance.huggingface` | Where the same bytes live on Hugging Face: an object with exactly `repo`, `commit` and `folder`, or `null`. Required (not `null`) for `calibration-diagnostics`, `releases-record` and `drift-report`. For `orrery-inputs` it may be `null`, for a build that exists only on the build machine. |
| `provenance.huggingface.repo` | The dataset repo, `owner/name`. Each of the two parts is 1–96 characters with the `build_id` character set, starting with a letter or digit. |
| `provenance.huggingface.commit` | 40 lowercase hex characters: the full ID of the Hugging Face commit that added the folder, which is the commit that wrote these files there. Never a later commit, a branch or a tag, so the same folder always gives the same submission ID. For `releases-record`, the commit that wrote the submitted `releases.json`, so each change is its own submission. For `drift-report`, the commit that added the drift folder. |
| `provenance.huggingface.folder` | 1–512 characters: one or more segments joined by `/`, each with the `build_id` syntax. There is no leading or trailing `/`, and no empty, `.` or `..` segment. Each file's Hugging Face path is `<folder>/<name>`, except for `releases-record`: there the folder must be `releases/<release>/<build_id>`, the folder of the build the change made current, and the file is the repo's root `releases.json`. For `drift-report` the folder must be `drift/<release>/<build_id>/<package>_<version>`, with the measured model's package and version joined by `_` in one segment (see "Drift reports"). |
| `provenance.models` | `drift-report` only, and required there: an object with exactly `build`, the model version the build was made with, and `measured`, the newer version the report measures it under. The collector checks that the two versions differ, not which is newer. Any other kind that sends `models`, even as `null`, is refused. |
| `provenance.models.build`, `provenance.models.measured` | Each an object with exactly `package` and `version`. Both name the same package, and their versions differ. |
| `provenance.models.*.package` | The country model's distribution name in normalized form (PEP 503): 1–128 characters, runs of `a-z` and `0-9` joined by single hyphens (`[a-z0-9]+(-[a-z0-9]+)*`), such as `policyengine-us`. |
| `provenance.models.*.version` | A PEP 440 public version in normalized form, without an epoch or a local part: 1–64 characters of numbers joined by `.`, optionally followed by `a`, `b` or `rc` and a number, then `.post` and a number, then `.dev` and a number, where no number has a leading zero, such as `1.459.0`, `2.0.0rc1` or `1.2.3.post1`. Versions are compared as written, so `1.0` and `1.0.0`, which PEP 440 treats as one version, count as two: write each as the installed package reports it. |
| `files[].name` | A flat file name: `[A-Za-z0-9][A-Za-z0-9._-]{0,191}`, unique within the submission. |
| `files[].role` | One of the kind's roles below. |
| `files[].size` | The file's length in bytes: an integer, at least 1, within the role's limit. The emitter's file entries (its Orrery `PublicationFile` and its bundle hand-over entries) call the same number `bytes`, and a client copies that value here unchanged. |
| `files[].sha256` | 64 lowercase hex characters. |

The collector compares and hashes every value exactly as sent. Each string
field is ASCII by its syntax, and the collector applies no case folding,
trimming or Unicode normalisation.

Unknown fields are refused (422), so a client cannot believe the collector
recorded something it ignored.

## Kinds and file roles

| Kind | Role | Count | Size limit per file | Consumer |
|---|---|---|---|---|
| `calibration-diagnostics` | `calibration_diagnostics` | exactly 1 | 1 GiB | calibration tree handler |
| | `build_manifest` | 0 or 1 | 64 MiB | |
| | `release_manifest` | 0 or 1 | 64 MiB | |
| | `demographics` | 0 or 1 | 64 MiB | |
| | `parent_build_manifest` | 0 or 1 | 64 MiB | stored as a copy; no tree is built from it |
| | `reform_validation` | 0 or 1 | 64 MiB | stored as a copy; no tree is built from it |
| `orrery-inputs` | `schema` | exactly 1 | 64 MiB | Orrery graph handler (see "Orrery graph files") |
| | `execution_overlay` | 0 or 1; 0 only for a reconstructed schema (see "Reconstructed schemas") | 32 MiB | |
| | `upstream` | 0 or more | 64 MiB | |
| | `evidence` | 0 or more | 2 GiB | kept private, never published |
| `releases-record` | `releases_record` | exactly 1 | 4 MiB | `releases-record` handler (the README's "Moving the latest when releases.json changes") |
| `drift-report` | `drift_report` | exactly 1 | 64 MiB | drift handler (see "Drift reports"; the README's "Storing drift reports") |

The calibration roles are the files the calibration-tree publisher reads for a
build today, and `parent_build_manifest` and `reform_validation`, which are only
stored as copies. The Orrery roles are the inputs the projection needs
(`orrery_json_from_schema(schema, execution=overlay)`), plus the native evidence
files that stay in private intake storage. Intake checks each file's role,
count and size, not its name, and never reads a file, so it accepts an
`orrery-inputs` submission without an overlay whatever its schema holds. The
Orrery graph handler rejects a submission whose files it cannot use,
including a schema over 32 MiB, an `upstream` file not named
`upstream-<its SHA-256>.json`, and an overlay that is missing or present
against what the schema says (see "Orrery graph files").

### Reconstructed schemas

UK builds made before microcosm#1144 recorded their graph declaration
(`graph.json`) but no execution evidence, so they have no execution overlay.
Microcosm's reconstruction command (`python -m
microcosm.build.uk_runtime.orrery_reconstruction`, microcosm#1297) rebuilds
such a build's `graph.schema.json` from that declaration alone and marks it
with the `microcosm.reconstruction` extension: the marker binds the
declaration and the build's other files it read by SHA-256, names the code
revision that declared the graph and the one that rebuilt the schema, and
says that nothing was observed running. Only the machine that holds the
build's output directory can run it, since staged bundles never carried
`graph.json`.

Such a schema is submitted as an `orrery-inputs` submission with one
`schema` file and no `execution_overlay`:

- `provenance.huggingface` may be `null`, as for any `orrery-inputs`
  submission of a build that exists only on the build machine; the run in
  `provenance.run_id` need not be registered with the collector. A client
  sends the build's own run ID when it has one, so that the document is
  listed with that run.
- `licensed_data` is the build's, as for any submission. A licensed UK
  build must say `true` itself: the Orrery read service makes a document
  recorded `public` private only when another submission of the same run or
  build had licensed data (see "Disclosure"), and a build this old may have
  none.
- `upstream` and `evidence` files are allowed, as for any `orrery-inputs`
  submission. Microcosm's command writes no presentation contract into the
  schema it rebuilds, so that schema's document links to no upstream file
  and none is published.

The Orrery graph handler checks the marker with Microcosm's own code and
records the document as reconstructed (see "Orrery graph files"). The
emitter's `microcosm-emitter backfill-orrery <dir>` command (emitter#103)
sends such submissions: run on the machine that holds the build's output
directory, for a build directory with neither `graph.schema.json` nor
`execution.evidence.json` (and no `--schema` given) it runs Microcosm's
reconstruction command and submits the marked schema alone, with country
`UK`, `licensed_data` true and `provenance.huggingface` `null`. Its
`provenance.run_id` is the build ID unless the operator passes the build's
own run ID with `--run-id`. The emitter README's "Builds that exist only on
one machine" lists the command's options.

A `releases-record` submission is what Microcosm sends after a change to a
release repo's `releases.json` made a published build current without a new
build (`microcosm-publish-release-build --promote`): its one file is the
`releases.json` that change wrote, at most 4 MiB, the largest the record's
writer accepts, named `releases.json`. Its `build_id`, `release` and
`licensed_data` are those of the build made current, and its `run_id` is the
run that made the change (the collector doesn't read it). Its `commit` makes
each change its own submission, so a later change back to the same build is
processed again. The collector stores the `releases.json` at the repo's head
after it handles the submission, not the submitted file.

### Drift reports

A `drift-report` submission hands the collector one drift report: one
published build measured under one newer version of its country model
package. Microcosm's drift command is to write the report, the emitter's
`write_drift_report` (microcosm-emitter 0.21.0 and later) writes it to the
build's release repo, and the emitter is to submit it here. Each report
gives the headline totals and every calibration target computed with the
build's weights under both versions, and lists the targets it leaves out,
such as the 11 US JCT tax-expenditure targets, with a reason for each.

- **Provenance.** `build_id`, `release` and `country_code` name the published
  build measured, and `licensed_data` is that build's. `run_id` is the drift
  command's own run. As with any submission that has licensed data, the
  Orrery read service counts its `run_id` and `build_id` when it decides
  which Orrery graph files are private (see "Disclosure"). `models.build` is
  the model version the build was made with, and `models.measured` the version
  the report measures it under. `huggingface.repo` is the build's release
  repo, `commit` the commit that added the drift folder, and `folder` is
  `drift/<release>/<build_id>/<package>_<version>`, the folder the
  emitter's `drift_folder` gives: the measured model's package and version
  joined by `_` in one segment, such as
  `drift/microcosm-us-2024/<build_id>/policyengine-us_1.459.0`. Neither a
  normalized package name nor a normalized version holds `_`, so the segment
  names one package and version. Like every folder segment it is at most 128
  characters, as the emitter's identifier rule also requires, so a package
  and version longer than that together can't be submitted. The report's
  file in that folder is `drift_report.json`; intake doesn't check the name.
  The emitter also writes `drift_manifest.json` there, naming the release,
  build, package and version; a submission leaves it out (intake accepts no
  other role), since the provenance names the same.
- **One file.** Its role is `drift_report`, and it is at most 64 MiB.
  Intake checks the role, count and size and never reads the file.
- **Submission IDs.** `provenance.models` is hashed with the rest of the
  provenance, so the same build measured under another version is another
  submission. So is a report written to the same folder again in a later
  commit, since `huggingface.commit` differs.
- **Handling.** Where the worker job has its calibration tree Blob token,
  the drift handler (`telemetry_collector.calibration_drift`) checks the
  report and writes it to the calibration tree store: the submitted bytes as
  one document per submission, and an entry in the store's drift manifest,
  which lists every report of each build under each measured model version
  and names the newest (the README's "Storing drift reports"). Its result is
  `{"processed_by": "calibration-drift", "outcome": "stored", "visibility":
  "public", "path": ..., "sha256": ..., "bytes": ..., "document_created":
  true, "newest_submission_id": ...}`, with `outcome` `already_stored` when
  the store already held the report. A report whose country has no release
  repo the collector lists, or whose output the disclosure rules make
  private, stays in intake storage with the result `{"processed_by":
  "intake-only", "verified_files": 1, "reason": ...}` (`country_not_registered`
  or `not_public`). The handler rejects a submission whose repo is not its
  country's release repo (`repo_not_registered`), whose report breaks the
  format or is already stored with other bytes (`drift_report_refused`), or
  whose report names another build or model version than its provenance
  (`provenance_mismatch`). Reports kept in intake storage before the handler
  was deployed are processed with `python -m telemetry_collector.operations
  reprocess --kind drift-report --intake-only` (see "Reprocessing").

#### The drift report file

The report is one UTF-8 JSON object. `telemetry_collector.drift_reports`
defines it and parses it (`parse_drift_report`), and
[`contracts/drift-report/drift-report.schema.json`](../contracts/drift-report/drift-report.schema.json)
is its JSON Schema (draft 2020-12), written from that code by
`tools/update-drift-report-schema.py`.
[`contracts/drift-report/example.json`](../contracts/drift-report/example.json)
is an example. Unknown fields are refused at every level.

| Field | Rule |
|---|---|
| `schema_version` | The integer `1`. |
| `country_code`, `release`, `build_id` | The build measured, with the syntax of the provenance fields of the same names. |
| `models` | `build` and `measured`, as in `provenance.models`. |
| `year` | The year the totals and targets are computed for, an integer from 1900 to 2200. |
| `computed_at` | When the drift command computed the report: UTC, `YYYY-MM-DDTHH:MM:SSZ`, optionally with 1–6 fractional digits of a second before the `Z`. |
| `headline_totals` | At least one `{name, build_model_value, measured_model_value}`. `name` is 1–128 characters from `a-z`, `0-9` and `_`, starting with a letter, such as `household_net_income`; each name appears once. |
| `targets` | At least one `{name, target_value, build_model_value, measured_model_value}`: a calibration target's name as the build's calibration diagnostics give it (1–1024 characters), its target value, and the build's estimate of it under each model version. |
| `not_measured` | Zero or more `{name, reason}`: a calibration target the report leaves out, named as in `targets` (1–1024 characters), and why (1–500 characters). |

Target names and reasons hold no control characters (U+0000 to U+001F and
U+007F to U+009F) and no line or paragraph separator (U+2028 and U+2029), so
no line breaks or tabs either.

Every value is a finite JSON number, an integer or not, never a string,
`true`, `false` or `null`. A target the report cannot compute under one of
the versions goes in `not_measured` with a reason. The parser also refuses
what the JSON Schema cannot express:

- a target named more than once across `targets` and `not_measured`, or a
  headline total named more than once;
- two model packages, or the same model version twice;
- a `computed_at` that is not a real time, such as month 13;
- a number too large for a double (such as `1e400`), `NaN` or `Infinity`;
- a key repeated within an object, a byte order mark, or bytes that are not
  UTF-8;
- an escaped unpaired surrogate in a string, such as `"\ud800"`, which is
  not a Unicode character;
- a file over 64 MiB;
- a `schema_version` or `year` written with a fraction, such as `1.0`.

Every pattern in the JSON Schema ends in `$`. JSON Schema reads patterns as
ECMA-262 regular expressions, where `$` matches only at the end of the
string, as it does in the parser. Validators that use Python's `re` module
instead, such as the `jsonschema` package, let `$` also match before a final
line feed, so they accept a string field ending in one, such as a `release`
of `"microcosm-us-2024\n"`; the parser refuses it.

A report's `country_code`, `release`, `build_id` and `models` must equal
those of its submission's provenance. `parse_drift_report` reads only the
file and doesn't compare them; the drift handler does, and rejects a report
that differs (`provenance_mismatch`).

### The roles the emitter sends

The emitter (emitter#27) builds submissions from a staged bundle: each bundle
file has a role in the bundle hand-over, named in emitter#27's
`microcosm_emitter_interface`. The emitter sends the contract role in
`files[].role`; bundle roles never reach the collector.

| Kind | Bundle role | Contract role sent | File Microcosm writes |
|---|---|---|---|
| `calibration-diagnostics` | `calibration_diagnostics` | `calibration_diagnostics` | the build's diagnostics file, such as `calibration_diagnostics.json` or `<dataset>.diagnostics.json` |
| | `build_manifest` | `build_manifest` | `build_manifest.json` |
| | `release_manifest` | `release_manifest` | `release_manifest.json` |
| | `demographics` | `demographics` | the build's demographics file |
| `orrery-inputs` | `orrery_schema` | `schema` | `graph.schema.json` |
| | `execution_overlay` | `execution_overlay` | `graph.execution.json` |
| | `orrery_upstream` | `upstream` | `upstream-<sha256>.json` |
| | `orrery_evidence` | `evidence` | the native evidence files: `execution.evidence.json` and `evidence-<phase>-{graph,manifest,binding,summaries}.json` |

A bundle gives a `calibration-diagnostics` submission when it has a
`calibration_diagnostics` file, and an `orrery-inputs` submission when it has
both an `orrery_schema` and an `execution_overlay` file. No bundle holds a
reconstructed schema (see "Reconstructed schemas"). Its other files, such
as the dataset and its sidecars, are not submitted. The contract accepts
`parent_build_manifest` and `reform_validation` files, which the emitter does
not send yet.

### The emitter's earlier Orrery publication roles

Emitters before 0.20.0 also queued Orrery uploads for microcosm-runs, with
another set of roles: emitter#22's `PublicationFileRole`. Emitter 0.20.0
(emitter#105) removes that upload. The uploads earlier emitters queued stay
in the emitter's event queue file, each with its files preserved in the
attempt's `orrery-publication` directory, and `microcosm-emitter
resubmit-queued-graphs --python <interpreter>` re-submits them as
`orrery-inputs` submissions, where `--python` is the interpreter of a
Microcosm checkout's environment. The emitter's README describes its
options, the status it records for each upload and its exit codes.

`PublicationFileRole` has no execution overlay role, so no preserved
directory holds a `graph.execution.json`. For each queued upload, the
emitter runs Microcosm's inputs command (`python -m
microcosm.build.uk_runtime.orrery_inputs`), which computes the overlay from
the preserved `graph.schema.json` and evidence index
(`execution.evidence.json`), the per-phase evidence files the index lists,
and the build's content store, the graph store three directories above the
preserved directory. The command checks each evidence file's SHA-256 and
refuses summaries that carry a target row's figures or a check's failure
lines; the emitter then
records the upload as not re-submitted. The emitter submits only the files
that command writes:

| `PublicationFileRole` | File | In the re-submission |
|---|---|---|
| `schema` | `graph.schema.json` | sent as `schema`, as the inputs command writes it |
| `upstream` | `upstream-<sha256>.json` | sent as `upstream`, as the inputs command writes them |
| `index` | `execution.evidence.json` | read by the inputs command to compute the `execution_overlay` it writes (`graph.execution.json`); not sent |
| `declaration`, `manifest`, `binding`, `summaries` | `evidence-<phase>-{graph,manifest,binding,summaries}.json` | read by the inputs command through the index; not sent |
| `graph` | `graph.orrery.json` | not sent: the collector projects its own graph file (see "Orrery graph files") |

The submission's provenance has country code `UK`, `huggingface` `null`,
`release` `null`, and the build and run IDs the attempt's `request.json`
records, each standing in for the other when one is missing; its
`licensed_data` is `true`. An upload whose build recorded no evidence index
has no overlay and is not re-submitted: the only schema submitted without an
overlay is a reconstructed one (see "Reconstructed schemas"), which that
path never queued.

The emitter doesn't check whether the collector already holds a document
for the build. A build is a country code and a build ID, and the newest of
its documents is current (the README's "Serving Orrery graph files"), so a
re-submission becomes current over an earlier `UK` document with the same
build ID, such as one from another attempt or from `backfill-orrery`. The
collector's own projections of past builds (the README's "Projecting past
builds again") are recorded with country code `GB`, so a re-submission never
replaces one of them, and both stay current.

## Limits

| Limit | Value | Why |
|---|---|---|
| Request body | 1 MiB | The collector API refuses larger bodies (413). |
| Files per submission | 256 | Keeps the inventory and the response, with one signed URL per file, well under 1 MiB; the emitter reads at most 1 MiB of any response. |
| Total size per submission | 8 GiB | Bounds one worker job. |
| Signed URL lifetime | 30 minutes | A client that runs out of time creates the submission again for fresh URLs; the request is idempotent. |
| Job attempts | 3 per processing round | See "Attempts, dispatches and recovery". |
| Worker dispatches | 3 per processing round | See "Attempts, dispatches and recovery". |

### Signed uploads

Each upload instruction allows one `PUT` of one object. Its `headers` list
every header the signature covers, and the client sends exactly these,
unchanged, plus `Content-Length: <size>`:

| Header | Value |
|---|---|
| `Content-Type` | `application/octet-stream` |
| `Host` | the URL's host, `storage.googleapis.com`, which HTTP clients send from the URL anyway |
| `x-goog-content-length-range` | `<size>,<size>` |
| `x-goog-if-generation-match` | `0` |
| `x-goog-meta-sha256` | the file's declared SHA-256 |

So the storage service refuses an upload of any other size, records the
declared SHA-256 as object metadata, and refuses to replace an object once it
exists. The client adds no other `x-goog-` header and does not follow
redirects.

## Identifiers

The collector derives every identifier; clients never send one. Canonical JSON
means UTF-8, keys sorted, no whitespace, non-ASCII characters escaped.

| Identifier | Derivation |
|---|---|
| `files_sha256` | SHA-256 of the canonical JSON of `files`, sorted by `name`, each with exactly `name`, `role`, `size`, `sha256` |
| `submission_id` | `sub-` + the first 32 hex characters of the SHA-256 of the canonical JSON of `{contract_version, kind, licensed_data, provenance, files}` (files sorted by name). The hashed `provenance` always holds all five keys, with `null` written as JSON `null`; `huggingface`, when present, holds exactly its three keys. A `drift-report` submission's also holds `models`; every other kind's holds no `models` key, so its submission IDs are those it had before the `drift-report` kind existed. |
| `job_id` | `job-` + the first 32 hex characters of the SHA-256 of the canonical JSON of `{submission_id, job_type, processing_round}`. `job_type` is the kind. `processing_round` is `1` for the job completion records, and one more for each reprocessing (see "Reprocessing"). |
| Cloud Task name | `<job_id>-<dispatch number>`, counting dispatches from 1 within the job |
| Object name | `submissions/<submission_id>/<name>` in the intake bucket |
| `receipt_sha256` | SHA-256 of the canonical JSON of the receipt without `receipt_sha256` |

`files_sha256` is not the emitter's `inventory_sha256`. That digest covers the
emitter inventory's `version` and `publication_id` as well as its files, whose
sizes it calls `bytes`, so the two never match and neither replaces the other.

So the same request always names the same submission, and every request in the
flow can be retried. A staging submission and a release submission of the same
diagnostics bytes are different submissions, because their provenance differs.
A submission belongs to the Hugging Face user who created it; another user
creating the same submission gets 403.

## Statuses

| Status | Meaning | Final |
|---|---|---|
| `awaiting_upload` | Recorded; files may still be missing. | no |
| `queued` | Completion found every object with the declared size and recorded digest; a job is recorded. Also the status between a failed attempt and the next one, and after an operator asks for reprocessing. | no |
| `processing` | A worker holds the job. | no |
| `succeeded` | The worker matched every file's SHA-256 and the kind's handler finished. | yes |
| `rejected` | A stored object or its bytes did not match the inventory, or the handler refused the content. Repeating the same submission cannot succeed. | yes |
| `failed` | The job failed for another reason on its last attempt, or did not finish within its attempts or dispatches. An operator can reprocess it. | yes |

Final means final for the client: only an operator's reprocessing returns a
final submission to `queued`.

## Responses

### Response bodies

Create, completion and status answer with the submission's status document:

```json
{
  "contract_version": 1,
  "submission_id": "sub-…",
  "kind": "calibration-diagnostics",
  "status": "awaiting_upload",
  "files_sha256": "…",
  "created_at": "2026-10-20T09:00:00.123456+00:00",
  "updated_at": "2026-10-20T09:00:00.123456+00:00",
  "accepted_at": null,
  "finished_at": null,
  "job": null,
  "rejection": null,
  "uploads": [
    {
      "name": "calibration_diagnostics.json",
      "method": "PUT",
      "url": "https://storage.googleapis.com/…",
      "headers": {
        "Content-Type": "application/octet-stream",
        "Host": "storage.googleapis.com",
        "x-goog-content-length-range": "18734221,18734221",
        "x-goog-if-generation-match": "0",
        "x-goog-meta-sha256": "…"
      },
      "expires_at": "2026-10-20T09:30:00.123456+00:00"
    }
  ]
}
```

- **Timestamps** are ISO 8601 in UTC with an explicit `+00:00` offset.
  `accepted_at` and `finished_at` stay `null` until the submission gets there.
- **`job`** is `null` until completion records a job, then
  `{"job_id": "job-…", "processing_round": 1, "attempts": 0}` for the
  current processing round, counting the worker's attempts in that round.
- **`rejection`** is `null` unless the status is `rejected` or `failed`, and
  then `{"code": …, "message": …}` (see "Receipt").
- **`uploads`** is only in create responses. It holds one instruction for each
  file not yet stored, in name order, and is empty once the status is past
  `awaiting_upload`. Each instruction's `method` is `PUT`, its `headers` are
  those in "Signed uploads", and `expires_at` is when its URL stops working,
  30 minutes after signing.

Every error body has a `detail` message. Errors specific to intake also have a
`code`, which the tables below name.

### Collector answers

| Request | Answer | What the client does |
|---|---|---|
| Exchange | 200 with `"scope": "artifacts:submit"` | Use the token until shortly before `expires_in` runs out, then exchange again. |
| Exchange | 200 with another `scope`, or none | Intake is not available (see "When intake is not available"). |
| Exchange | 404 `intake_not_enabled` | Intake is not available. |
| Exchange | 401 or 403 | Hugging Face refused the token (401), or its user is not a PolicyEngine organization member (403). Final for that Hugging Face token. |
| Create | 201 (new) or 200 (exists) | Upload each listed file, then complete. |
| Create | 403 `submission_owned_by_another_user` | Final. |
| Complete | 202 (`queued` or `processing`) or 200 (final) | Poll the status. |
| Complete | 200 with status `rejected` and the rejection code `stored_object_mismatch` | Final: a stored object has another size or recorded SHA-256, and stored objects are never replaced. |
| Complete | 409 `files_missing`, with `problems`: one `{"name": …, "problem": "missing"}` for each file not stored | Create again for fresh URLs, upload those files, complete again. |
| Complete | 503 `worker_queue_unavailable`, with `Retry-After: 30` | Retry completion after 30 seconds; the job stays recorded until it is dispatched. |
| Receipt | 200 once final; before that, 409 `submission_not_final`, with `status` | Poll the status first. |
| Complete, status or receipt | 404 `submission_not_found` | The collector has no such submission (for example after a database reset): create it again. |
| Any submission path | 404 `intake_not_enabled`, or 404 without a `code` | Intake is not available. |
| Any | 401 | The session token expired or was refused: exchange again. |
| Any | 403 without a `code` | The token's scope does not allow the request: exchange again for `artifacts:submit`. Final if a fresh token is refused the same way. |
| Any | 413 or 422 | Final: the request breaks this contract. |
| Any | 429 | Too many requests, from Cloud Run or the collector: retry after `Retry-After` seconds when it is given, otherwise with exponential backoff. |
| Any | 503 without a `code`, with `Retry-After: 60` | Maintenance mode: during a deployment the collector answers every path except `/health` this way. Retry after 60 seconds. |
| Any | Another 5xx, a timeout or a connection error | Retry with exponential backoff, keeping the files queued. Every request in the flow can be repeated. |

### Storage answers to an upload

| Answer | Meaning | What the client does |
|---|---|---|
| 200 | Stored. | Upload the next file. |
| 412 | The object already exists. | Treat it as stored; completion checks it. |
| 408, 429, another 5xx, a timeout or a connection error | A transient failure. | Retry the same URL with exponential backoff until `expires_at`, then create again for fresh URLs. |
| Another 4xx, such as 400 or 403 | The URL cannot be used: it expired, or the request does not match its signature. | Create again for fresh URLs (create signs only files not yet stored) and upload with those, without changing any header. Retry with exponential backoff, keeping the files queued. |

## Receipt

```json
{
  "contract_version": 1,
  "submission_id": "sub-…",
  "kind": "calibration-diagnostics",
  "status": "succeeded",
  "licensed_data": true,
  "provenance": {"…": "as submitted"},
  "files_sha256": "…",
  "files": [
    {"name": "calibration_diagnostics.json", "role": "calibration_diagnostics",
     "size": 18734221, "sha256": "…", "generation": "1760866403123456"}
  ],
  "submitted_by": "huggingface-username",
  "created_at": "…",
  "accepted_at": "…",
  "finished_at": "…",
  "job": {"job_id": "job-…", "processing_round": 1, "attempts": 1},
  "result": {"…": "the handler's output, for example the published build's reference"},
  "rejection": null,
  "receipt_sha256": "…"
}
```

`rejection` is `{code, message}` for a rejected or failed submission, and
`result` is `null` then. `job` is `null` for a submission rejected at
completion, which never had a job, and its `files` have no `generation`,
because completion recorded none. The collector's own codes are:

| Code | Status | Meaning |
|---|---|---|
| `stored_object_mismatch` | `rejected` | At completion, a stored object had another size or recorded SHA-256. |
| `content_mismatch` | `rejected` | The worker read bytes that differ from the inventory. |
| `object_missing` | `rejected` | The worker found an object gone at its recorded generation. |
| `worker_error` | `failed` | The last attempt failed with an error that was not a rejection. |
| `attempts_exhausted` | `failed` | The job's last attempt ended without recording a result. |
| `worker_unavailable` | `failed` | No worker execution finished the job within its dispatches. |

A handler may reject with its own code. The emitter stores the receipt beside
its queued upload. The receipt of a reprocessed submission describes its
latest processing round.

## Disclosure

- **Intake storage is private for every submission.** The bucket uses uniform
  bucket-level access with public access prevention enforced, and only the
  collector's own service accounts can read it. A signed URL allows only the
  upload of one object of one size.
- **Orrery graph files of licensed builds stay private.** The Orrery graph
  handler records every graph file derived from a submission with
  `licensed_data: true` with visibility `private`. It stays in the
  collector's private Orrery bucket; no clearance step makes it public.
  Graph files from submissions with `licensed_data: false` are recorded
  `public`.
- **Only microcosm-runs reads Orrery graph files,** public or private. The
  collector's Orrery read service serves them: a separate Cloud Run service,
  run from the collector's image, that allows no unauthenticated calls and
  whose IAM policy grants the Cloud Run Invoker role only to
  microcosm-runs' own service account. Anyone granted, on the collector's
  project, its folder or the organization, any role that includes
  `run.routes.invoke`, such as the project's owners and the deployment
  service account, can call it too, and so can anyone who may make identity
  tokens as microcosm-runs' account (the README's "Who else can call it"
  lists the roles). Cloud Run checks the caller's Google identity token
  before a request reaches the read service, which checks no credential
  itself; the collector's main service doesn't serve the files (the
  README's "Serving Orrery graph files").
  microcosm-runs shows licensed runs' files only to people signed in with
  policyengine.org Google accounts, and may show public ones to anyone
  (tracker 2b · 7 and 4b · 3). Each answer gives a document's effective visibility, computed when it is
  served: `private` when its row is, or when any recorded submission with
  `licensed_data: true` has the `provenance.run_id` or the
  `provenance.build_id` of the document or of a producing submission of one
  of its upstream files. `licensed_data` describes the build, and one build
  can be submitted from more than one run, so a licensed submission of the
  same build counts as well as one of the same run. The build ID is matched
  alone, whatever the `provenance.country_code`, which can only make more
  documents private. The producing submissions of an upstream file are
  those that submitted, in any role but `upstream`, a file with the SHA-256
  its name gives, since an upstream file is a byte copy of a producing
  run's own file. An upstream file that no recorded submission holds in
  another role doesn't change the visibility.
- **Calibration data may be public, licensed or not.** Calibration trees built
  from a `calibration-diagnostics` submission may be published publicly,
  including when `licensed_data` is `true`.
- **Drift reports may be public, licensed or not.** Documents made from a
  `drift-report` submission may be published publicly, including when
  `licensed_data` is `true`: like a calibration tree, a drift report holds
  weighted totals and per-target values, not records. A UK report's copy on
  Hugging Face is private only because its whole repo is. The drift handler
  records each report's visibility in its result and writes only a public
  one to the calibration tree store, which the dashboard shows without
  sign-in.
- **Native evidence is never published,** whatever `licensed_data` says. A
  published graph file doesn't link to it: each evidence reference keeps its
  label and SHA-256 but loses its link, whatever the link's scheme (see
  "Orrery graph files").
- **`licensed_data` has no default,** so a producer must state it. The worker
  framework applies these rules for every handler, so no handler derives them
  again.
- **Status and receipts go only to the submitting user,** and hold names,
  sizes and digests, never file contents.

## Workers

The worker framework claims a job (one holder at a time, through a lease),
checks every file's bytes, and then calls the handler registered for the kind
with the submission record and a reader for each file at its recorded
generation. A handler returns a JSON result, which goes into the receipt, or
refuses the content, which rejects the submission. Before it records a
result, a rejection or an error's message, the framework replaces each NUL
and unpaired surrogate in its text with U+FFFD, because PostgreSQL's `jsonb`
cannot store them. Where the worker job has its calibration tree Blob token,
`calibration-diagnostics` submissions build calibration trees (the README's
"Building trees from submissions") and `releases-record` submissions move a
country's latest tree (the README's "Moving the latest when releases.json
changes"), and where it has its private Orrery
bucket, `orrery-inputs` submissions publish Orrery graph files (see "Orrery
graph files"). With the same Blob token, `drift-report` submissions write
drift reports to the calibration tree store (see "Drift reports"). Until a
kind has a handler, its submissions only have their bytes checked and are
kept in intake storage,
with the result `{"processed_by": "intake-only", "verified_files": <count>}`;
an operator reprocesses them once a handler exists. The calibration tree
handler also keeps a submission in intake storage, with a `reason`, when its
folder is neither a build folder nor a staged bundle, or its country is not
one the collector lists; the drift handler does when its country is not one
the collector lists, or its output would be private.

### Orrery graph files

For a submission without an execution overlay, the Orrery graph handler
checks the schema as the projection does and then the reconstruction marker
in its extensions with Microcosm's own checks (`validate_reconstruction`,
copied unchanged into
`telemetry_collector/orrery/projection/reconstruction.py`); it checks the
marker, not the build's country or date. A submission with an overlay is
handled as before, unless its schema's extensions name the marker or its
overlay holds JSON `null`. The handler projects the schema and execution
overlay with
`orrery_json_from_schema(schema, execution=overlay)`, or a reconstructed
schema with no overlay, with no title of its own; a schema Microcosm's
reconstruction command wrote has no presentation contract, so its document
gets the default title, `UK graph schema` for a UK one. It removes the links a
published document could not resolve, validates the document with the
collector's pinned Orrery validator, and writes it, with the upstream files it
links to, to `graphs/<submission_id>/<document sha256>/` in the collector's
private Orrery bucket. Evidence files are never downloaded, written or linked,
and upstream files the document doesn't link to are neither downloaded nor
written.

- **Links a published document keeps:**
  - In evidence references, only a `url` or `uri` that names a submitted
    upstream file before any `#`, such as `upstream-<sha256>.json` or
    `upstream-<sha256>.json#nodes`. The evidence references are the
    overlay's phase references (`metadata.execution.phases[].references`)
    and the document's `artifacts`, which the projection builds from the
    overlay, copying each phase reference's `url` into its artifact's `uri`.
    So each evidence reference keeps its label and SHA-256 but no link,
    whatever the link's scheme, `https://` included.
  - Everywhere else, a `url` or `uri` that starts with `https://` or names a
    submitted upstream file before any `#`.

  Every other `url` and `uri` is removed, and the rest of its object, such as
  `label` and `sha256`, stays, so an upstream reference to a file that was
  not submitted keeps its label and SHA-256 too.
- **What removal changes:** each node or edge that lost a link has the
  projection's `revision` digest of the record as published.
  `metadata.execution` is the submitted overlay with its links removed as
  above, and `metadata.microcosm.extensions` the schema's extensions
  likewise; `metadata.microcosm.schema_sha256` and the document's own
  `revision` still describe the schema and overlay as submitted. A document
  with nothing removed has the projection's exact bytes.
- **Result:** `{"processed_by": "orrery-graph", "object_prefix": "graphs/<submission_id>/<document sha256>/", "document_sha256", "document_bytes", "upstream_files", "orrery_version", "visibility", "removed_links"}`.
  `upstream_files` counts the upstream files written beside the document,
  `orrery_version` is the Orrery version that validated it, `visibility` is
  `private` or `public` (see "Disclosure"), and `removed_links` counts the
  removed `url` and `uri` keys.
- **Reconstructed:** the document's row in `orrery_graph_files`, and its
  entry in the Orrery read service's listings, say `reconstructed: true`
  when the schema carries the reconstruction marker, as they do for a
  document the collector rebuilt from a past build's staged inputs. The
  document keeps the marker at `metadata.microcosm.extensions`. Documents of
  the same build sit side by side, and the newest is current, whether
  reconstructed or not.
- **Rejections:** the handler treats the schema and overlay as Microcosm's
  own command treats its input at the projection's source commit, and adds
  its own rules for the overlay's presence and the reconstruction marker.
  - `orrery_inputs_unusable` when:
    - the schema or overlay is over 32 MiB, Microcosm's reader's limit (so a
      schema intake accepts, up to 64 MiB, can still be rejected here);
    - it is not strict JSON: UTF-8, no key repeated within an object, no
      `NaN` or infinity;
    - it is nested too deeply for Python's JSON decoder to parse;
    - the projection raises a `TypeError`, `ValueError` or `RecursionError`
      for it (its message, shortened to 500 characters);
    - the schema has no reconstruction marker and the submission no
      execution overlay, or an overlay holding JSON `null`, which the
      projection would skip;
    - the schema's extensions name the marker and the submission has an
      execution overlay, which is downloaded, as before, but never read;
    - the marker fails Microcosm's checks, such as a protocol other than
      `microcosm.graph.reconstruction.v1`, a basis other than
      `declaration_only`, a field added or missing, a JSON array or object
      where one of a set of strings belongs, or a declaration input whose
      SHA-256 is not the schema's `graph_sha256` (the check's message,
      which starts `Graph reconstruction:`);
    - or an `upstream` file's name is not `upstream-<sha256>.json`, where
      `<sha256>` is 64 lowercase hex characters and is the file's own
      SHA-256, the one in its `files[]` entry. Microcosm names each
      producing run's file it copies that way (`save_graph_schema`), and the
      Orrery read service takes a served upstream file's SHA-256 from its
      name. The
      rule also keeps an upstream file from being named `graph.orrery.json`.
  - `orrery_document_refused` when the validator refuses the document,
    naming its code and its first issue's path.

  Any other failure fails the attempt, so it runs again: for example, any
  exception from the projection other than a `TypeError`, `ValueError` or
  `RecursionError` (such as a `KeyError` or an `AttributeError`, on which
  Microcosm's own command would crash), a validator that could not run, or an
  object already stored with other content.
- **Reprocessing** with the same code writes the same folder and keeps the
  objects already there and the document's first record; after the
  projection changes, it writes the new document to a new folder. A change of
  Orrery version alone builds the same document, so its folder and first
  record, with the Orrery version that first validated it, stay.

### Attempts, dispatches and recovery

- **A dispatch** creates one Cloud Task, named `<job_id>-<dispatch number>`,
  which starts one execution of the worker job. A task name can be used only
  once, so repeating a dispatch never starts a second execution.
- **An attempt** is one claim of the job by a worker. A claim leases the job
  for 65 minutes, longer than the worker job's one-hour task timeout, so a
  lease expires only after its attempt has ended. Cloud Run runs a failed task
  up to twice more within the same execution, and each of those runs is a new
  attempt by the same lease holder.
- **Limits:** 3 attempts and 3 dispatches in each processing round. An error
  on the third attempt fails the job with `worker_error`.
- **Recovery** runs every 10 minutes and finds attempts that ended without
  recording a result, such as a memory kill, a task timeout, or an execution
  that exited before claiming its job:
  - A job whose lease expired after its third attempt is `failed` with
    `attempts_exhausted`. With fewer attempts, it is queued and dispatched
    again.
  - A queued job with no claim, release or dispatch for 30 minutes is
    dispatched again.
  - A job that would need a fourth dispatch is `failed` with
    `worker_unavailable`.

  So every job reaches a final status within its 3 attempts or 3 dispatches.

### Reprocessing

An operator can reprocess any final submission that has recorded object
generations, which excludes one rejected at completion. Reprocessing records a
new job with the next `processing_round`, which reads the same object
generations, and returns the submission to `queued`. Earlier jobs and their
results stay recorded. This is how stored Orrery inputs are projected again
when the projection or Orrery changes, and how intake-only submissions are
processed once a handler is registered for their kind.
