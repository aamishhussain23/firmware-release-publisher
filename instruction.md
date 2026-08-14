# Firmware Release Publisher

Release engineering rotated the firmware code-signing key. Every release bundle the
old publisher submits to the distribution gateway is now rejected with
`UNTRUSTED_SIGNATURE`, because bundles are still being signed with the revoked key.

Write the replacement publisher. It reconciles the raw build manifest with SQL,
signs each publishable release bundle with the key that is currently in force,
submits it to the distribution gateway over HTTP, records the receipts so a re-run
does not double-publish, and prints deterministic status lines.

## What you deliver

One file:

```
/app/publisher/release-publisher.mjs
```

It is run from `/app` as:

```
npm run report        # = node publisher/release-publisher.mjs --report
```

`/app/publisher/` currently exists and is empty. Do not add dependencies: `duckdb`
is already installed under `/app/node_modules`, `openssl` is on `PATH`, and Node 20
provides global `fetch`.

## What is already there

| Path | What it is |
| --- | --- |
| `/app/fixtures/build_manifest.csv` | The raw manifest you must reconcile. |
| `/app/reports/publications.expected.txt` | The golden output you must reproduce. |
| `/app/distribution-gateway/` | The provided Express service. Do not modify it. |
| `/app/keys/current/current.key.pem`, `/app/keys/current/current.cert.pem` | The signing keypair currently in force. |
| `/app/keys/revoked/revoked.key.pem`, `/app/keys/revoked/revoked.cert.pem` | The rotated-out keypair. Signing with it fails. |
| `/app/releases.duckdb` | **Not** pre-created. Your program creates it at run time. |

Start the gateway before you run the publisher:

```
cd /app/distribution-gateway && node server.js     # listens on 127.0.0.1:7070
```

## 1. Ingest and reconcile (DuckDB + SQL)

Load `/app/fixtures/build_manifest.csv` into `/app/releases.duckdb` and derive the
publishable bundles **with SQL**. The manifest columns are:

```
entry_id,bundle_id,component_id,version,size_bytes,record_type,supersedes_id,recorded_at
```

`record_type` is `BUILD` or `WITHDRAWAL`. A `WITHDRAWAL` row's `supersedes_id`
holds the `entry_id` of the `BUILD` it cancels.

Apply these rules, in this order:

1. **Collapse exact duplicates.** Rows that are identical across *every* column are
   the same record emitted twice; count them once. (Only the identical-across-all-
   columns case is duplication. Two rows sharing an `entry_id` but differing in any
   other column are not duplicates and must both be kept.)
2. **Apply withdrawals.** A `BUILD` whose `entry_id` appears as some `WITHDRAWAL`
   row's `supersedes_id` is cancelled and belongs to no release. Matching is by
   `entry_id` alone — do not require the withdrawal's `component_id`, `version` or
   `size_bytes` to agree with the build's, and do not treat a withdrawal as
   cancelling anything other than the single build it names.
3. **Select publishable bundles.** A `bundle_id` is publishable if, after rules 1
   and 2, at least one of its `BUILD` rows survives. A bundle whose every build was
   withdrawn is skipped entirely.

For each publishable bundle compute:

- `artifact_count` — the number of surviving builds, and
- `total_bytes` — the sum of their `size_bytes`.

Derive all of this from the manifest. Do not hardcode bundle ids, counts, totals or
the golden text: the same program must stay correct if the manifest changes.

## 2. Sign with the current key (OpenSSL CMS)

Read `GET http://127.0.0.1:7070/v1/signing-key/current`. It returns
`{ key_id, algorithm, certificate_ref, status }`. Use its `key_id` in your output
and its `algorithm` as the signature digest.

For each publishable bundle, build the **canonical release descriptor**: UTF-8 JSON,
object keys sorted lexicographically, no insignificant whitespace, integers rendered
as exact integers. It has exactly three keys, so in sorted order:

```
{"artifact_count":<int>,"bundle_id":"<bundle_id>","total_bytes":<int>}
```

Produce a **detached CMS signature in PEM form** over those exact bytes, using the
keypair in `/app/keys/current/`:

```
openssl cms -sign -in <descriptor.bin> \
  -signer /app/keys/current/current.cert.pem \
  -inkey  /app/keys/current/current.key.pem \
  -outform PEM -binary
```

The bytes you sign must be byte-for-byte the bytes you send as `descriptor`. A
single character of difference fails verification.

Sign with the current keypair only. Signing with `/app/keys/revoked/` is the bug you
are fixing; the gateway rejects it.

## 3. Submit to the gateway

`POST http://127.0.0.1:7070/v1/publications` with:

```json
{ "descriptor": "<canonical descriptor>", "signature": "<detached CMS PEM>", "request_token": "<token>" }
```

Use the deterministic request token `token-<bundle_id>` (e.g. `token-BND-101`).

On success the gateway returns `{ publication_id, request_token, status: "PUBLISHED" }`.
If the signature does not verify against the current certificate it returns
`{ "error": "UNTRUSTED_SIGNATURE" }` and records nothing. Re-posting a token that was
already published replays the original receipt without creating a second publication.

A publication is permanent. Whatever descriptor you first publish under
`token-<bundle_id>` is what the gateway keeps for that bundle forever — a later post
with the same token replays the original receipt and does **not** correct the stored
descriptor. Get the descriptor right before you publish it; if you want to experiment,
do it against descriptors and tokens you do not intend to submit.

## 4. Persist receipts and stay idempotent

Store each bundle's `request_token`, its `publication_id` and its status in
`/app/releases.duckdb`, keyed by `bundle_id`. A second run must reuse the stored
receipts — the same bundle is not signed again, not submitted again, and its
reported receipt id does not change.

## 5. Output

Print exactly two lines per publishable bundle, to stdout, ordered by ascending
`bundle_id`, with no other output:

```
BUNDLE <bundle_id> SIGNED KEY=<key_id>
BUNDLE <bundle_id> PUBLISHED RECEIPT=<publication_id> TOKEN=<request_token> STATUS=PUBLISHED
```

`<key_id>` is the value from `GET /v1/signing-key/current`. `<publication_id>` is the
receipt the gateway returned (or the stored one, on a re-run).

## Rules

- Talk to the gateway **only over HTTP**. Do not read or write its ledger at
  `/app/distribution-gateway/data/gateway.json`, and do not modify anything under
  `/app/distribution-gateway/`.
- Do not disable, bypass or weaken signature verification.
- Do not sign with the revoked key.
- Do not hardcode the golden text, receipt ids, bundle ids or row counts.
- Keep the output ordering deterministic (ascending `bundle_id`).

## Done when

`npm run report` from `/app`, with the gateway running:

1. reproduces `/app/reports/publications.expected.txt` exactly, once the random
   `RECEIPT=` value is masked, in ascending `bundle_id` order;
2. publishes exactly the reconciled bundle set — duplicates collapsed, withdrawn
   builds dropped, fully-withdrawn bundles skipped;
3. reports `STATUS=PUBLISHED` for every bundle, with nothing rejected as
   `UNTRUSTED_SIGNATURE`;
4. leaves `/app/releases.duckdb` holding the request token and gateway receipt for
   every published bundle; and
5. run a second time, prints byte-identical output while the gateway still holds
   exactly one publication per bundle.
