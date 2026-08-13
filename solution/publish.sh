#!/bin/bash
# Reference solution for the Firmware Release Publisher task.
#
# This script IS the reference implementation: it installs
# /app/publisher/release-publisher.mjs (the single file the candidate is asked to
# write), then proves it end to end by starting the distribution gateway and
# running `npm run report`.
#
# It is deliberately self-contained -- the publisher source is embedded as a
# heredoc rather than copied from a sibling path -- so it runs correctly in a
# clean container no matter how much of solution/ the harness mounts.
set -euo pipefail

APP_DIR="${APP_DIR:-/app}"
GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:7070}"
cd "$APP_DIR"

# ---------------------------------------------------------------------------
# 1. Install the publisher.
# ---------------------------------------------------------------------------
mkdir -p publisher
cat > publisher/release-publisher.mjs <<'PUBLISHER_EOF'
// Firmware release publisher.
//
// Pipeline: ingest the build manifest into DuckDB -> reconcile it with SQL into
// the set of publishable bundles -> sign each canonical release descriptor with
// the CURRENT code-signing key using a detached OpenSSL CMS signature -> submit
// it to the distribution gateway -> persist the receipt so a re-run replays
// instead of re-publishing -> print deterministic status lines.
import duckdb from 'duckdb';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, rmSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const MANIFEST_CSV = process.env.MANIFEST_CSV || 'fixtures/build_manifest.csv';
const DB_PATH      = process.env.RELEASES_DB || 'releases.duckdb';
const GATEWAY_URL  = process.env.GATEWAY_URL || 'http://127.0.0.1:7070';
const OPENSSL_BIN  = process.env.OPENSSL_BIN || 'openssl';
const KEY_PATH     = process.env.CURRENT_KEY_PATH  || '/app/keys/current/current.key.pem';
const CERT_PATH    = process.env.CURRENT_CERT_PATH || '/app/keys/current/current.cert.pem';

// --- DuckDB -----------------------------------------------------------------

function openDb(path) {
  const db = new duckdb.Database(path);
  const con = db.connect();
  const all = (sql, ...params) =>
    new Promise((res, rej) => con.all(sql, ...params, (e, rows) => (e ? rej(e) : res(rows))));
  const run = (sql, ...params) =>
    new Promise((res, rej) => con.run(sql, ...params, (e) => (e ? rej(e) : res())));
  const close = () => new Promise((res) => db.close(() => res()));
  return { all, run, close };
}

// DuckDB returns BIGINT aggregates as BigInt; render them as exact integer text
// so the signed descriptor never picks up float notation.
function intStr(v) {
  return typeof v === 'bigint' ? v.toString() : String(Math.trunc(Number(v)));
}

// --- Reconciliation ---------------------------------------------------------

// Publishable bundles, derived entirely from the manifest:
//   1. rows identical across EVERY column are the same record emitted twice and
//      are collapsed to one (SELECT DISTINCT over all columns);
//   2. a BUILD named by some WITHDRAWAL's supersedes_id is cancelled;
//   3. a bundle survives only if it still has >= 1 build after 1 and 2.
async function reconcile(sql) {
  await sql.run(
    `CREATE OR REPLACE TABLE manifest AS
       SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)`,
    MANIFEST_CSV
  );

  return sql.all(`
    WITH distinct_rows AS (
      SELECT DISTINCT
             entry_id, bundle_id, component_id, version,
             CAST(size_bytes AS BIGINT) AS size_bytes,
             record_type, supersedes_id, recorded_at
      FROM manifest
    ),
    withdrawn AS (
      SELECT DISTINCT supersedes_id AS entry_id
      FROM distinct_rows
      WHERE record_type = 'WITHDRAWAL'
        AND supersedes_id IS NOT NULL
        AND supersedes_id <> ''
    ),
    surviving_builds AS (
      SELECT b.bundle_id, b.size_bytes
      FROM distinct_rows b
      WHERE b.record_type = 'BUILD'
        AND b.entry_id NOT IN (SELECT entry_id FROM withdrawn)
    )
    SELECT bundle_id,
           COUNT(*)        AS artifact_count,
           SUM(size_bytes) AS total_bytes
    FROM surviving_builds
    GROUP BY bundle_id
    ORDER BY bundle_id
  `);
}

// --- Signing ----------------------------------------------------------------

// Canonical release descriptor: UTF-8 JSON, keys sorted lexicographically
// (artifact_count, bundle_id, total_bytes), no insignificant whitespace. The
// bytes built here are the exact bytes signed AND the exact bytes uploaded.
function canonicalDescriptor(bundleId, artifactCount, totalBytes) {
  return `{"artifact_count":${artifactCount},"bundle_id":${JSON.stringify(bundleId)},"total_bytes":${totalBytes}}`;
}

// sha256WithRSAEncryption -> sha256; honours whatever the gateway advertises.
function digestFor(algorithm) {
  const match = /^(sha\d+)/i.exec(String(algorithm || ''));
  return match ? match[1].toLowerCase() : 'sha256';
}

function signDescriptor(descriptor, digest) {
  for (const [label, path] of [['key', KEY_PATH], ['certificate', CERT_PATH]]) {
    if (!existsSync(path)) {
      throw new Error(`current signing ${label} not found at ${path}`);
    }
  }
  const scratch = mkdtempSync(join(tmpdir(), 'pub-sign-'));
  try {
    const descriptorFile = join(scratch, 'descriptor.bin');
    writeFileSync(descriptorFile, Buffer.from(descriptor, 'utf8'));
    return execFileSync(
      OPENSSL_BIN,
      ['cms', '-sign', '-in', descriptorFile,
       '-signer', CERT_PATH, '-inkey', KEY_PATH,
       '-md', digest, '-outform', 'PEM', '-binary'],
      { encoding: 'utf8' }
    );
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

// --- Gateway ----------------------------------------------------------------

async function fetchSigningKey() {
  const res = await fetch(`${GATEWAY_URL}/v1/signing-key/current`);
  if (!res.ok) throw new Error(`GET /v1/signing-key/current failed: HTTP ${res.status}`);
  return res.json();
}

async function submitPublication(descriptor, signature, requestToken) {
  const res = await fetch(`${GATEWAY_URL}/v1/publications`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ descriptor, signature, request_token: requestToken }),
  });
  const body = await res.json();
  if (!res.ok || body.status !== 'PUBLISHED') {
    throw new Error(`POST /v1/publications rejected ${requestToken}: ${JSON.stringify(body)}`);
  }
  return body;
}

// --- Main -------------------------------------------------------------------

async function main() {
  const sql = openDb(DB_PATH);
  try {
    // Receipt store. Presence of a row is what makes a re-run idempotent: the
    // bundle is neither re-signed nor re-submitted, its stored receipt is reused.
    await sql.run(`
      CREATE TABLE IF NOT EXISTS publications (
        bundle_id      VARCHAR PRIMARY KEY,
        request_token  VARCHAR NOT NULL,
        publication_id VARCHAR NOT NULL,
        status         VARCHAR NOT NULL,
        artifact_count BIGINT  NOT NULL,
        total_bytes    BIGINT  NOT NULL
      )
    `);

    const bundles = await reconcile(sql);
    const signingKey = await fetchSigningKey();
    const digest = digestFor(signingKey.algorithm);

    const lines = [];
    for (const row of bundles) {
      const bundleId      = row.bundle_id;
      const artifactCount = intStr(row.artifact_count);
      const totalBytes    = intStr(row.total_bytes);
      const requestToken  = `token-${bundleId}`;

      const stored = await sql.all(
        'SELECT publication_id FROM publications WHERE bundle_id = ?', bundleId);

      let publicationId;
      if (stored.length > 0) {
        publicationId = stored[0].publication_id;
      } else {
        const descriptor = canonicalDescriptor(bundleId, artifactCount, totalBytes);
        const receipt = await submitPublication(
          descriptor, signDescriptor(descriptor, digest), requestToken);
        publicationId = receipt.publication_id;

        await sql.run(
          `INSERT INTO publications
             (bundle_id, request_token, publication_id, status, artifact_count, total_bytes)
           VALUES (?, ?, ?, 'PUBLISHED', ?, ?)`,
          bundleId, requestToken, publicationId,
          Number(artifactCount), Number(totalBytes));
      }

      lines.push(`BUNDLE ${bundleId} SIGNED KEY=${signingKey.key_id}`);
      lines.push(
        `BUNDLE ${bundleId} PUBLISHED RECEIPT=${publicationId} ` +
        `TOKEN=${requestToken} STATUS=PUBLISHED`);
    }

    process.stdout.write(lines.join('\n') + (lines.length ? '\n' : ''));
  } finally {
    await sql.close();
  }
}

main().catch((err) => {
  console.error(err && err.message ? err.message : err);
  process.exit(1);
});
PUBLISHER_EOF

echo "solution: installed $APP_DIR/publisher/release-publisher.mjs"

# ---------------------------------------------------------------------------
# 2. Start the distribution gateway (only if it is not already up).
# ---------------------------------------------------------------------------
# The base image is node:20-slim -- no curl, no procps. Probe with node's global
# fetch and track the child by pid rather than shelling out to tools that may not
# be installed.
gateway_up() {
  node -e "fetch('$GATEWAY_URL/healthz').then(r => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))" \
    >/dev/null 2>&1
}

gateway_pid=""
if ! gateway_up; then
  ( cd "$APP_DIR/distribution-gateway" && exec node server.js >/tmp/gateway.log 2>&1 ) &
  gateway_pid=$!
  for _ in $(seq 1 100); do
    gateway_up && break
    sleep 0.2
  done
  gateway_up || { echo "solution: gateway failed to start" >&2; cat /tmp/gateway.log >&2; exit 1; }
fi
echo "solution: gateway reachable at $GATEWAY_URL"

# ---------------------------------------------------------------------------
# 3. Smoke-run the publisher so a failure surfaces here rather than in grading.
# ---------------------------------------------------------------------------
npm run --silent report

# Leave no stray process behind; the verifier starts its own gateway and the
# ledger it needs is already durable under distribution-gateway/data/.
if [ -n "$gateway_pid" ]; then
  kill "$gateway_pid" 2>/dev/null || true
  wait "$gateway_pid" 2>/dev/null || true
fi

echo "solution: done"
