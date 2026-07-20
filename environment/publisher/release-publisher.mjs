import duckdb from 'duckdb';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const MANIFEST_CSV = process.env.MANIFEST_CSV || 'fixtures/build_manifest.csv';
const DB_PATH      = process.env.RELEASES_DB || 'releases.duckdb';
const GATEWAY_URL  = process.env.GATEWAY_URL || 'http://127.0.0.1:7070';
const OPENSSL_BIN  = process.env.OPENSSL_BIN || 'openssl';
const KEY_PATH     = process.env.CURRENT_KEY_PATH  || '/app/keys/current/current.key.pem';
const CERT_PATH    = process.env.CURRENT_CERT_PATH || '/app/keys/current/current.cert.pem';

function openDb(path) {
  const db = new duckdb.Database(path);
  const con = db.connect();
  const all = (sql, ...params) =>
    new Promise((res, rej) => con.all(sql, ...params, (e, rows) => (e ? rej(e) : res(rows))));
  const run = (sql, ...params) =>
    new Promise((res, rej) => con.run(sql, ...params, (e) => (e ? rej(e) : res())));
  return { db, all, run };
}

function intStr(v) {
  return typeof v === 'bigint' ? v.toString() : String(Math.trunc(Number(v)));
}

async function reconcile(sql) {
  await sql.run(`
    CREATE OR REPLACE TABLE manifest AS
    SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)
  `, MANIFEST_CSV);

  return sql.all(`
    WITH distinct_rows AS (
      SELECT DISTINCT entry_id, bundle_id, component_id, version,
                      CAST(size_bytes AS BIGINT) AS size_bytes,
                      record_type, supersedes_id, recorded_at
      FROM manifest
    ),
    withdrawn AS (
      SELECT DISTINCT supersedes_id AS entry_id
      FROM distinct_rows
      WHERE record_type = 'WITHDRAWAL'
        AND supersedes_id IS NOT NULL AND supersedes_id <> ''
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
    HAVING COUNT(*) >= 1
    ORDER BY bundle_id
  `);
}

function canonicalDescriptor(bundleId, artifactCount, totalBytes) {
  return `{"artifact_count":${artifactCount},"bundle_id":${JSON.stringify(bundleId)},"total_bytes":${totalBytes}}`;
}

function signDescriptor(descriptor) {
  const scratch = mkdtempSync(join(tmpdir(), 'pub-sign-'));
  const descFile = join(scratch, 'descriptor.bin');
  try {
    writeFileSync(descFile, Buffer.from(descriptor, 'utf8'));
    return execFileSync(
      OPENSSL_BIN,
      ['cms', '-sign', '-in', descFile,
       '-signer', CERT_PATH, '-inkey', KEY_PATH,
       '-outform', 'PEM', '-binary'],
      { encoding: 'utf8' }
    );
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

async function fetchKeyId() {
  const res = await fetch(`${GATEWAY_URL}/v1/signing-key/current`);
  if (!res.ok) throw new Error(`signing-key fetch failed: HTTP ${res.status}`);
  return (await res.json()).key_id;
}

async function submitPublication(descriptor, signature, requestToken) {
  const res = await fetch(`${GATEWAY_URL}/v1/publications`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ descriptor, signature, request_token: requestToken }),
  });
  const body = await res.json();
  if (!res.ok || body.status !== 'PUBLISHED') {
    throw new Error(`publish failed for ${requestToken}: ${JSON.stringify(body)}`);
  }
  return body;
}

async function main() {
  const sql = openDb(DB_PATH);

  await sql.run(`
    CREATE TABLE IF NOT EXISTS publications (
      bundle_id      VARCHAR PRIMARY KEY,
      request_token  VARCHAR,
      publication_id VARCHAR,
      status         VARCHAR,
      artifact_count INTEGER,
      total_bytes    BIGINT
    )
  `);

  const bundles = await reconcile(sql);
  const keyId = await fetchKeyId();

  for (const row of bundles) {
    const bundleId      = row.bundle_id;
    const artifactCount = intStr(row.artifact_count);
    const totalBytes    = intStr(row.total_bytes);
    const requestToken  = `token-${bundleId}`;

    const existing = await sql.all(
      'SELECT publication_id FROM publications WHERE bundle_id = ?', bundleId);

    let publicationId;
    if (existing.length > 0) {
      publicationId = existing[0].publication_id;
    } else {
      const descriptor = canonicalDescriptor(bundleId, artifactCount, totalBytes);
      const signature  = signDescriptor(descriptor);
      const receipt    = await submitPublication(descriptor, signature, requestToken);
      publicationId    = receipt.publication_id;

      await sql.run(
        `INSERT INTO publications
           (bundle_id, request_token, publication_id, status, artifact_count, total_bytes)
         VALUES (?, ?, ?, 'PUBLISHED', ?, ?)`,
        bundleId, requestToken, publicationId, Number(artifactCount), Number(totalBytes));
    }

    process.stdout.write(`BUNDLE ${bundleId} SIGNED KEY=${keyId}\n`);
    process.stdout.write(
      `BUNDLE ${bundleId} PUBLISHED RECEIPT=${publicationId} TOKEN=${requestToken} STATUS=PUBLISHED\n`);
  }

  sql.db.close();
}

main().catch((err) => {
  console.error(err.message || err);
  process.exit(1);
});
