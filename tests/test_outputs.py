"""Verifier tests for the Firmware Release Publisher task.

Each test maps to a functional_criteria[] entry. The suite drives the candidate's
publisher exactly the way a human would -- it starts the provided Express
distribution gateway, runs ``npm run report``, and then checks the emitted status
lines, the DuckDB receipt store, and the gateway's own publication state (over
HTTP only) against ground truth the verifier derives itself from the manifest.

Nothing here reads the candidate's source, so any implementation that genuinely
reconciles, signs with the current key, publishes and persists will pass.

Run via tests/test.sh, which writes /logs/verifier/reward.txt.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

import duckdb
import pytest
import requests

# --- Environment under test --------------------------------------------------

APP_DIR = Path(os.environ.get("APP_DIR", "/app"))
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:7070")
MANIFEST_CSV = APP_DIR / "fixtures" / "build_manifest.csv"
GOLDEN_REPORT = APP_DIR / "reports" / "publications.expected.txt"
RELEASES_DB = APP_DIR / "releases.duckdb"
# The gateway's own store. The instruction forbids the CANDIDATE from touching it;
# the verifier is under no such constraint, and it is the only place the exact
# descriptor bytes the gateway accepted can be read back.
GATEWAY_LEDGER = Path(
    os.environ.get("GATEWAY_DATA_DIR", str(APP_DIR / "distribution-gateway" / "data"))
) / "gateway.json"
CURRENT_KEY = APP_DIR / "keys" / "current" / "current.key.pem"
CURRENT_CERT = APP_DIR / "keys" / "current" / "current.cert.pem"
REVOKED_KEY = APP_DIR / "keys" / "revoked" / "revoked.key.pem"
REVOKED_CERT = APP_DIR / "keys" / "revoked" / "revoked.cert.pem"

# The random half of a receipt id is masked before comparison; everything else in
# the report is required to be deterministic.
RECEIPT_PATTERN = re.compile(r"RECEIPT=\S+")

SIGNED_LINE = re.compile(r"^BUNDLE (?P<bundle>\S+) SIGNED KEY=(?P<key_id>\S+)$")
PUBLISHED_LINE = re.compile(
    r"^BUNDLE (?P<bundle>\S+) PUBLISHED RECEIPT=(?P<receipt>\S+) "
    r"TOKEN=(?P<token>\S+) STATUS=(?P<status>\S+)$"
)


def _mask_receipts(text: str) -> str:
    return RECEIPT_PATTERN.sub("RECEIPT=<id>", text).strip()


# ---------------------------------------------------------------------------
# Verifier-owned ground truth. Derived from the manifest CSV by the verifier's
# own SQL so grading never depends on a value the candidate could edit -- not on
# their code, and not on numbers copied out of the golden file.
#
# Reconciliation rules: collapse rows identical across every column, drop builds
# cancelled by a WITHDRAWAL (matched via supersedes_id), keep bundles that still
# have at least one surviving build.
# ---------------------------------------------------------------------------

_RECONCILE_SQL = """
WITH raw AS (
  SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)
),
distinct_rows AS (
  SELECT DISTINCT entry_id, bundle_id, component_id, version,
                  CAST(size_bytes AS BIGINT) AS size_bytes,
                  record_type, supersedes_id, recorded_at
  FROM raw
),
withdrawn AS (
  SELECT DISTINCT supersedes_id AS entry_id
  FROM distinct_rows
  WHERE record_type = 'WITHDRAWAL'
    AND supersedes_id IS NOT NULL AND supersedes_id <> ''
)
SELECT bundle_id, COUNT(*) AS artifact_count, SUM(size_bytes) AS total_bytes
FROM distinct_rows
WHERE record_type = 'BUILD'
  AND entry_id NOT IN (SELECT entry_id FROM withdrawn)
GROUP BY bundle_id
ORDER BY bundle_id
"""

# Same manifest read naively: duplicate rows counted twice and withdrawals
# ignored. Used only to prove the grader is sensitive to reconciliation.
_NAIVE_SQL = """
SELECT bundle_id, COUNT(*) AS artifact_count, SUM(CAST(size_bytes AS BIGINT)) AS total_bytes
FROM read_csv_auto(?, header=true, all_varchar=true)
WHERE record_type = 'BUILD'
GROUP BY bundle_id
ORDER BY bundle_id
"""


def _query(sql: str) -> list[tuple]:
    con = duckdb.connect(":memory:")
    try:
        return [tuple(r) for r in con.execute(sql, [str(MANIFEST_CSV)]).fetchall()]
    finally:
        con.close()


@pytest.fixture(scope="session")
def expected_bundles() -> list[tuple]:
    return _query(_RECONCILE_SQL)


@pytest.fixture(scope="session")
def naive_bundles() -> list[tuple]:
    return _query(_NAIVE_SQL)


# ---------------------------------------------------------------------------
# Gateway lifecycle + the candidate's run.
# ---------------------------------------------------------------------------


def _gateway_healthy() -> bool:
    try:
        return requests.get(f"{GATEWAY_URL}/healthz", timeout=2).status_code == 200
    except requests.RequestException:
        return False


@pytest.fixture(scope="session", autouse=True)
def gateway():
    """The provided Express gateway, reachable for the whole session."""
    if _gateway_healthy():
        yield
        return

    proc = subprocess.Popen(
        ["node", "server.js"],
        cwd=str(APP_DIR / "distribution-gateway"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 30
    while time.time() < deadline and not _gateway_healthy():
        time.sleep(0.2)
    if not _gateway_healthy():
        proc.terminate()
        pytest.fail("distribution-gateway did not become healthy on " + GATEWAY_URL)
    try:
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _run_report() -> subprocess.CompletedProcess:
    return subprocess.run(
        ["npm", "run", "--silent", "report"],
        cwd=str(APP_DIR),
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.fixture(scope="session")
def first_run(gateway) -> subprocess.CompletedProcess:
    """One `npm run report`, shared by every test that inspects its output."""
    return _run_report()


@pytest.fixture(scope="session")
def report_lines(first_run) -> list[str]:
    assert first_run.returncode == 0, (
        "`npm run report` exited "
        f"{first_run.returncode}. stderr:\n{first_run.stderr}"
    )
    return [ln for ln in first_run.stdout.strip().splitlines() if ln.strip()]


def _published_rows(lines: list[str]) -> list[dict]:
    return [m.groupdict() for m in (PUBLISHED_LINE.match(ln) for ln in lines) if m]


# ---------------------------------------------------------------------------
# functional_criteria
# ---------------------------------------------------------------------------


def test_report_runs_successfully(first_run):
    """functional_criteria[id=report_runs_successfully]: `npm run report` executes
    the candidate's publisher/release-publisher.mjs end to end and exits zero.
    Fails while the publisher is missing, crashes, or cannot reach the gateway."""
    assert first_run.returncode == 0, (
        "`npm run report` failed with exit code "
        f"{first_run.returncode}.\nstdout:\n{first_run.stdout}\nstderr:\n{first_run.stderr}"
    )
    assert first_run.stdout.strip(), "`npm run report` produced no output"


def test_report_matches_golden_snapshot(first_run):
    """functional_criteria[id=report_matches_golden_snapshot]: the emitted status
    lines reproduce reports/publications.expected.txt exactly, in ascending
    bundle_id order, once the random receipt id is masked."""
    golden = _mask_receipts(GOLDEN_REPORT.read_text(encoding="utf-8"))
    actual = _mask_receipts(first_run.stdout)
    assert actual == golden, (
        "report does not match the golden snapshot.\n"
        f"--- expected ---\n{golden}\n--- actual ---\n{actual}"
    )


def test_publishable_bundle_set_is_reconciled(report_lines, expected_bundles):
    """functional_criteria[id=publishable_bundle_set_is_reconciled]: the set of
    published bundles equals the set the verifier derives from the manifest --
    duplicate rows collapsed, withdrawn builds removed, fully-withdrawn bundles
    skipped. Fails on a publisher that publishes every bundle it sees."""
    reported = [row["bundle"] for row in _published_rows(report_lines)]
    expected = [row[0] for row in expected_bundles]
    assert reported == expected, (
        f"published bundles {reported} != reconciled bundles {expected}"
    )


def test_every_submission_is_published_with_the_current_key(report_lines):
    """functional_criteria[id=every_submission_is_published_with_the_current_key]:
    every bundle reports STATUS=PUBLISHED under the key id the gateway currently
    advertises. Fails for a publisher that signs with the rotated-out key, whose
    submissions the gateway rejects as UNTRUSTED_SIGNATURE."""
    current_key_id = requests.get(
        f"{GATEWAY_URL}/v1/signing-key/current", timeout=10
    ).json()["key_id"]

    assert "UNTRUSTED_SIGNATURE" not in "\n".join(report_lines)

    signed = [m.groupdict() for m in (SIGNED_LINE.match(ln) for ln in report_lines) if m]
    published = _published_rows(report_lines)
    assert signed, "no `BUNDLE <id> SIGNED KEY=<key_id>` lines were emitted"
    assert len(signed) == len(published), (
        "expected one SIGNED line and one PUBLISHED line per bundle, got "
        f"{len(signed)} and {len(published)}"
    )
    for row in signed:
        assert row["key_id"] == current_key_id, (
            f"bundle {row['bundle']} signed with {row['key_id']}, "
            f"but the gateway's current key is {current_key_id}"
        )
    for row in published:
        assert row["status"] == "PUBLISHED", (
            f"bundle {row['bundle']} reported status {row['status']}"
        )
        assert row["token"] == f"token-{row['bundle']}", (
            f"bundle {row['bundle']} used request token {row['token']}"
        )


def test_receipts_are_persisted_in_duckdb(report_lines):
    """functional_criteria[id=receipts_are_persisted_in_duckdb]: releases.duckdb
    holds the request token and gateway receipt for every published bundle, so a
    re-run has the state it needs to replay rather than re-publish."""
    assert RELEASES_DB.exists(), f"{RELEASES_DB} was not created"

    con = duckdb.connect(str(RELEASES_DB), read_only=True)
    try:
        tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
        stored: set[tuple[str, str, str]] = set()
        for table in tables:
            columns = {c[1] for c in con.execute(f'PRAGMA table_info("{table}")').fetchall()}
            if not {"bundle_id", "request_token", "publication_id"} <= columns:
                continue
            stored |= {
                (str(b), str(t), str(p))
                for b, t, p in con.execute(
                    f'SELECT bundle_id, request_token, publication_id FROM "{table}"'
                ).fetchall()
            }
    finally:
        con.close()

    assert stored, (
        "no table in releases.duckdb exposes bundle_id, request_token and "
        f"publication_id together (tables found: {tables})"
    )
    for row in _published_rows(report_lines):
        triple = (row["bundle"], row["token"], row["receipt"])
        assert triple in stored, (
            f"receipt for {row['bundle']} is missing from releases.duckdb; "
            f"expected {triple} among {sorted(stored)}"
        )


def test_rerun_is_idempotent(report_lines):
    """functional_criteria[id=rerun_is_idempotent]: a second run reproduces the
    first run's output byte for byte -- including the receipt ids -- which is only
    possible if the stored receipts were replayed instead of new publications
    being created."""
    second = _run_report()
    assert second.returncode == 0, (
        f"second `npm run report` exited {second.returncode}.\nstderr:\n{second.stderr}"
    )
    assert second.stdout.strip().splitlines() == report_lines, (
        "re-running the publisher changed its output; receipts were not replayed.\n"
        f"--- first ---\n{chr(10).join(report_lines)}\n--- second ---\n{second.stdout}"
    )


def test_gateway_holds_one_publication_per_bundle(report_lines):
    """functional_criteria[id=gateway_holds_one_publication_per_bundle]: asked over
    HTTP, the gateway replays exactly the receipt the report claims for each
    request token -- proving the bundle really was published through the gateway
    and that no duplicate publication was created for it."""
    receipts = set()
    for row in _published_rows(report_lines):
        response = requests.post(
            f"{GATEWAY_URL}/v1/publications",
            json={
                "descriptor": "replay-probe",
                "signature": "replay-probe",
                "request_token": row["token"],
            },
            timeout=30,
        )
        assert response.status_code == 200, (
            f"token {row['token']} was never published: "
            f"HTTP {response.status_code} {response.text}"
        )
        body = response.json()
        assert body["publication_id"] == row["receipt"], (
            f"gateway replays {body['publication_id']} for {row['token']}, "
            f"but the report claims receipt {row['receipt']}"
        )
        assert body["status"] == "PUBLISHED"
        receipts.add(body["publication_id"])

    assert len(receipts) == len(_published_rows(report_lines)), (
        "two bundles share a publication id"
    )


# ---------------------------------------------------------------------------
# Grader-sensitivity checks: these assert the task is actually discriminating,
# independent of whatever the candidate wrote.
# ---------------------------------------------------------------------------


def test_revoked_key_is_rejected_by_the_gateway(tmp_path):
    """functional_criteria[id=revoked_key_is_rejected_by_the_gateway]: a descriptor
    signed with the rotated-out key does NOT verify against the current
    certificate, so a publisher that keeps using it cannot reach PUBLISHED and
    grading is sensitive to the key rotation rather than tautologically passing."""
    for path in (CURRENT_KEY, CURRENT_CERT, REVOKED_KEY, REVOKED_CERT):
        if not path.exists():
            pytest.skip(f"signing key material not installed at {path}")

    descriptor = '{"artifact_count":1,"bundle_id":"BND-SENSITIVITY","total_bytes":1}'
    content = tmp_path / "descriptor.bin"
    content.write_bytes(descriptor.encode("utf-8"))

    def sign(cert: Path, key: Path) -> str:
        result = subprocess.run(
            ["openssl", "cms", "-sign", "-in", str(content),
             "-signer", str(cert), "-inkey", str(key),
             "-outform", "PEM", "-binary"],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, f"openssl cms -sign failed: {result.stderr}"
        return result.stdout

    def publish(signature: str, token: str) -> requests.Response:
        return requests.post(
            f"{GATEWAY_URL}/v1/publications",
            json={"descriptor": descriptor, "signature": signature, "request_token": token},
            timeout=60,
        )

    revoked = publish(sign(REVOKED_CERT, REVOKED_KEY), "token-sensitivity-revoked")
    assert revoked.status_code == 400, (
        "the gateway accepted a descriptor signed with the revoked key "
        f"(HTTP {revoked.status_code}); the rotation scenario is not reproduced"
    )
    assert revoked.json().get("error") == "UNTRUSTED_SIGNATURE"

    current = publish(sign(CURRENT_CERT, CURRENT_KEY), "token-sensitivity-current")
    assert current.status_code == 200, (
        "the gateway rejected a descriptor signed with the CURRENT key "
        f"(HTTP {current.status_code} {current.text}); the task would be unsolvable"
    )
    assert current.json()["status"] == "PUBLISHED"


def test_unreconciled_manifest_would_not_match(expected_bundles, naive_bundles):
    """functional_criteria[id=unreconciled_manifest_would_not_match]: reading the
    manifest naively -- duplicate rows counted twice, withdrawals ignored --
    produces a different bundle set from the reconciled one, so the reconciliation
    assertions above can actually fail."""
    assert naive_bundles != expected_bundles, (
        "naive and reconciled readings of the manifest agree; the fixture does not "
        "exercise duplicate suppression or withdrawal handling"
    )
    naive_ids = {row[0] for row in naive_bundles}
    reconciled_ids = {row[0] for row in expected_bundles}
    assert reconciled_ids < naive_ids, (
        "no bundle is fully withdrawn in the fixture, so 'skip fully-withdrawn "
        "bundles' is never exercised"
    )


def test_golden_snapshot_agrees_with_the_manifest(expected_bundles):
    """functional_criteria[id=golden_snapshot_agrees_with_the_manifest]: the shipped
    golden file lists exactly the bundles the manifest reconciles to, so the
    snapshot cannot drift away from the fixture it is supposed to describe."""
    golden = GOLDEN_REPORT.read_text(encoding="utf-8")
    golden_bundles = [m.group("bundle") for m in
                      (PUBLISHED_LINE.match(ln) for ln in golden.strip().splitlines()) if m]
    assert golden_bundles == [row[0] for row in expected_bundles]


def _canonical_descriptor(bundle_id: str, artifact_count: int, total_bytes: int) -> str:
    """The canonical form instruction.md pins: UTF-8 JSON, keys sorted
    lexicographically (artifact_count, bundle_id, total_bytes), no whitespace."""
    return (
        '{"artifact_count":%d,"bundle_id":"%s","total_bytes":%d}'
        % (int(artifact_count), bundle_id, int(total_bytes))
    )


def test_descriptor_totals_match_reconciliation(report_lines, expected_bundles):
    """functional_criteria[id=descriptor_totals_match_reconciliation]: the descriptor
    the gateway actually accepted for each bundle carries the reconciled
    `artifact_count` and `total_bytes`, in the canonical encoding.

    This is what makes the reconciliation itself binding rather than only the set of
    bundle ids: collapsing exact-duplicate rows changes the counts and totals but
    never the membership, so without this the duplicate rule would have no grading
    consequence at all. It also pins the canonical encoding end to end -- the
    gateway verifies whatever bytes it is handed, so unsorted keys or stray
    whitespace would otherwise sail through."""
    assert GATEWAY_LEDGER.exists(), (
        f"the gateway never wrote {GATEWAY_LEDGER}, so nothing was published"
    )
    state = json.loads(GATEWAY_LEDGER.read_text(encoding="utf-8"))
    stored = {
        row.get("request_token"): row.get("descriptor")
        for row in state.get("publications", {}).values()
    }

    expected = {row[0]: (row[1], row[2]) for row in expected_bundles}
    published = _published_rows(report_lines)
    assert published, "no bundles were published"

    for row in published:
        bundle, token = row["bundle"], row["token"]
        assert bundle in expected, f"{bundle} is not a publishable bundle"
        want = _canonical_descriptor(bundle, *expected[bundle])
        got = stored.get(token)
        assert got is not None, (
            f"the gateway holds no descriptor for {token}"
        )
        assert got == want, (
            f"descriptor published for {bundle} does not match the reconciled "
            f"manifest.\n  expected: {want}\n  published: {got}"
        )
