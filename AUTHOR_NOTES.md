# Author Notes — Firmware Release Publisher

Task name: `implement-an-openssl-signed-firmware-release-publisher-for-express-001`
Type: `single_step` · Category: `security` · Verifier mode: `shared` · Reward: binary 0/1

---

## 1. What the task asks

A firmware code-signing key has been rotated. The candidate writes one file,
`/app/publisher/release-publisher.mjs`, that:

1. ingests `/app/fixtures/build_manifest.csv` into DuckDB and **reconciles** it with
   SQL (collapse exact-duplicate rows, drop builds cancelled by a `WITHDRAWAL`, skip
   bundles whose every build was withdrawn);
2. builds a canonical release descriptor per publishable bundle and signs it with a
   detached **OpenSSL CMS** signature using the **current** keypair;
3. POSTs it to the provided Express distribution gateway;
4. persists the receipts and request tokens in `/app/releases.duckdb` so a re-run
   replays instead of re-publishing; and
5. prints deterministic status lines matching `/app/reports/publications.expected.txt`.

The crux is the key rotation: the obvious path — keep signing with the key that is
already wired up — produces `UNTRUSTED_SIGNATURE` and cannot reach the golden output.

## 2. Package contents

| Part | File(s) | State |
| --- | --- | --- |
| Task metadata | `task.toml` | Unchanged from scaffold; verified consistent with `environment/`. |
| Instruction | `instruction.md` | Written for this submission. |
| Environment | `environment/` | Scaffold-generated, plus two build fixes (§6). |
| Tests | `tests/test.sh`, `tests/test_outputs.py` | `test.sh` as shipped; `test_outputs.py` written from scratch. |
| Solution | `solution/publish.sh` | Written for this submission; self-contained reference implementation. |
| Author notes | `AUTHOR_NOTES.md` | This file. |

`environment/publisher/` ships **empty** (created by the Dockerfile, no source in it).
The reference implementation lives only in `solution/publish.sh`.

## 3. Ground truth

Derived from the 40-row manifest (which contains 3 exact-duplicate rows, 5 withdrawals,
and one bundle whose every build is withdrawn):

| bundle_id | artifact_count | total_bytes |
| --- | --- | --- |
| BND-101 | 9 | 1201575 |
| BND-102 | 10 | 2188075 |
| BND-103 | 8 | 2079625 |

`BND-104` is absent by design: both of its builds (`MFR-0020`, `MFR-0021`) are
withdrawn, so it must be skipped entirely. This is the row that separates a real
reconciliation from a `GROUP BY bundle_id` over the raw CSV.

The verifier recomputes this table itself from the CSV rather than trusting the
golden file or the candidate's code, and `test_golden_snapshot_agrees_with_the_manifest`
asserts the shipped golden still describes that fixture.

## 4. Resolved open questions

The scaffold left two rules under-specified; `instruction.md` now pins both, and the
tests grade exactly what it pins:

- **What counts as a duplicate manifest row.** Only rows identical across *every*
  column. Two rows sharing an `entry_id` but differing anywhere else are distinct
  records and both survive.
- **How a withdrawal cancels a build.** By `entry_id` alone, via the withdrawal's
  `supersedes_id`. The withdrawal's own `component_id` / `version` / `size_bytes` are
  not required to match, and a withdrawal cancels only the single build it names —
  there are no partial or bundle-wide withdrawals.

## 5. Grader design

Eleven tests, all driving the publisher the way a human would — no test reads
candidate source, so any honest implementation passes.

Behavioural:

1. `test_report_runs_successfully` — `npm run report` exits zero and prints something.
2. `test_report_matches_golden_snapshot` — output equals the golden, receipt masked.
3. `test_publishable_bundle_set_is_reconciled` — published bundles equal the
   verifier's own reconciliation of the CSV.
4. `test_every_submission_is_published_with_the_current_key` — every bundle is
   `STATUS=PUBLISHED` under the key id the gateway advertises, with token
   `token-<bundle_id>`, and nothing is `UNTRUSTED_SIGNATURE`.
5. `test_receipts_are_persisted_in_duckdb` — `releases.duckdb` holds
   `(bundle_id, request_token, publication_id)` for every published bundle. The table
   name and schema are not prescribed; any table exposing those three columns counts.
6. `test_rerun_is_idempotent` — a second run is byte-identical, receipt ids included.
7. `test_gateway_holds_one_publication_per_bundle` — for each token, the gateway is
   asked over HTTP (a replay POST) and must return exactly the receipt the report
   claimed, with no two bundles sharing a publication id. This is what makes a
   fabricated report impossible: the receipts have to come from the gateway.
8. `test_descriptor_totals_match_reconciliation` — reads the gateway's own store and
   asserts the descriptor it accepted for each bundle is byte-identical to the
   canonical encoding of the reconciled `artifact_count` / `total_bytes`. This is
   what makes the reconciliation itself binding rather than only the bundle-id set:
   collapsing exact-duplicate rows changes the counts and totals but never the
   membership, so without it the duplicate rule would carry no grading consequence.
   It also pins the canonical encoding end to end — the gateway verifies whatever
   bytes it is handed, so unsorted keys or stray whitespace would otherwise pass.
   The instruction forbids the *candidate* from reading that store; the verifier is
   under no such constraint, and it is the only place the accepted bytes can be read
   back.

Sensitivity — these prove the task discriminates, independent of the candidate:

9. `test_revoked_key_is_rejected_by_the_gateway` — the same descriptor signed with
   the revoked key is rejected `UNTRUSTED_SIGNATURE` while the current key is
   accepted.
10. `test_unreconciled_manifest_would_not_match` — a naive read of the manifest
    yields a different bundle set, and the reconciled set is a strict subset (so
    "skip fully-withdrawn bundles" is genuinely exercised).
11. `test_golden_snapshot_agrees_with_the_manifest` — the golden cannot drift from
    the fixture.

Tests 9–11 pass even on an empty environment; that is intentional. They check the
environment, not the candidate, and the reward stays 0 because 1–8 fail.

Because a publication is permanent, grading the descriptor makes the first post under
each token decisive. `instruction.md` states that explicitly rather than leaving it as
a hidden trap.

No test asserts ordering beyond the ascending `bundle_id` the instruction requires,
and no test asserts raw CMS bytes (CMS output is not deterministic — signature
validity is confirmed live by the gateway accepting the descriptor).

## 6. Changes made to the scaffold environment

Two build-level defects in the generated `environment/` were fixed; the gateway,
fixtures and golden are otherwise untouched.

- **`RUN mkdir -p /app/publisher`.** The Dockerfile never created the directory the
  candidate is told to write into.
- **`python-is-python3` added to the apt install.** `tests/test.sh` invokes
  `python -m pytest`, but `node:20-slim` + `python3` provides no unsuffixed `python`.
  Without this the verifier died with exit 127 ("tests could not run") instead of
  producing a real 0/1 — it would have mis-graded every submission, including a
  correct one.

`solution/publish.sh` also probes gateway health with Node's global `fetch` rather
than `curl`, and tracks the gateway by pid rather than `pkill`: the base image ships
neither `curl` nor `procps`.

## 7. Proofs

Image: `docker build --platform linux/amd64 -t fw-release-task -f environment/Dockerfile environment/` → exit 0.

**Proof A — empty environment scores 0.**

```
docker run --rm -v $PWD/tests:/tests:ro -v <logs>:/logs fw-release-task bash /tests/test.sh
```

Result: `2 failed, 3 passed, 6 errors`, `pytest exit code: 1`, `reward.txt` = **0**.
Exit code 1 (not ≥2) confirms the tests genuinely ran and failed — the negative
control is a real grading signal, not a harness error.

**Proof B — reference solution scores 1.**

```
docker run --rm -v $PWD/tests:/tests:ro -v $PWD/solution:/solution:ro -v <logs>:/logs \
  fw-release-task bash -c 'bash /solution/publish.sh && bash /tests/test.sh'
```

Result: `11 passed`, `pytest exit code: 0`, `reward.txt` = **1**.

**Supporting checks (same image):**

- Gateway's own suite: `cd /app/distribution-gateway && node --test tests/` → 5 pass, 0 fail.
- Revoked-key negative control: running the reference publisher against a clean
  ledger with `CURRENT_KEY_PATH`/`CURRENT_CERT_PATH` pointed at `/app/keys/revoked/`
  fails on the first submission with
  `POST /v1/publications rejected token-BND-101: {"error":"UNTRUSTED_SIGNATURE",...}`
  and exit code 1. A candidate who does not notice the rotation cannot score.
- Wrong-totals negative control: with the reference publisher altered to publish
  `"total_bytes":0` and everything else left correct, the golden-snapshot test still
  passes — the status lines are unchanged — while
  `test_descriptor_totals_match_reconciliation` fails. That is the hole the test
  exists to close: without it, the counts and totals the instruction spends most of
  its reconciliation section on would carry no grading consequence at all.

## 8. Response to the previous review

Each finding from the first-round review, and what changed.

**"instruction.md is only 245 characters."** It was the scaffold's placeholder, never
replaced. `instruction.md` is now a full brief: absolute container paths for every
input and output, the reconciliation rules with both previously-ambiguous cases pinned
(§4), the exact canonical descriptor encoding, the OpenSSL CMS invocation, the gateway
contract, the deterministic output format, the prohibitions, and a five-point
"done when" success condition.

**"solution/publish.sh is the empty no-op stub, so Proof B can't have been run."**
Correct. `solution/publish.sh` is now the reference implementation: it installs
`/app/publisher/release-publisher.mjs`, brings the gateway up if it is not already
running, and smoke-runs `npm run report`. Proof B was run and is recorded in §7.

**"your reference implementation is present inside environment/."** It was committed to
`environment/publisher/release-publisher.mjs`, which shipped the answer to the
candidate and made a reward-0 baseline impossible. It has been removed from
`environment/` entirely; the only copy now lives in `solution/publish.sh`. The
Dockerfile creates `/app/publisher` empty, verified with `ls -A /app/publisher` in the
built image.

**"Also missing: AUTHOR_NOTES.md."** This file.

**Not raised in the review, but blocking.** Two defects in the generated environment
made the stated grading outcome unreachable regardless of the solution; both are fixed
and described in §6. The `python` / `python3` one is the significant one — the verifier
exited 127 before running a single test, so no submission could ever have scored 1.

## 9. Notes for the reviewer

- `solution/publish.sh` embeds the publisher source as a heredoc instead of copying a
  sibling file, so it works regardless of how much of `solution/` the harness mounts.
  It installs the file, starts the gateway if it is not already up, smoke-runs
  `npm run report`, and cleans up the process it started.
- The gateway's ledger is durable under `distribution-gateway/data/`, so the verifier
  restarting the gateway after `publish.sh` does not lose publication state — the
  idempotency and replay assertions still hold.
- Expected candidate difficulty: moderate. The reconciliation and the HTTP loop are
  routine; the two things that actually cost time are noticing the key rotation and
  getting descriptor canonicalization byte-exact between signing and submission.
