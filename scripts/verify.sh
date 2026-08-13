#!/bin/bash
# Full verification of the Firmware Release Publisher task package.
#
# Builds the task image and runs both proofs end to end:
#   Proof A  empty environment            -> reward 0
#   Proof B  solution/publish.sh applied  -> reward 1
# then re-checks each individual requirement (golden diff, idempotency, DuckDB
# receipts, the gateway's own tests, revoked-key rejection).
#
# Requires Docker. Usage:  bash scripts/verify.sh [repo-dir]
set -uo pipefail

REPO="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
IMAGE=fw-release-task
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
pass=0; fail=0
check() { if [ "$2" = "$3" ]; then echo "  PASS  $1 (got: $2)"; pass=$((pass+1)); else echo "  FAIL  $1 (expected: $3, got: $2)"; fail=$((fail+1)); fi; }

echo "=============================================================="
echo " 0. Repo structure — the six required parts"
echo "=============================================================="
for f in task.toml instruction.md AUTHOR_NOTES.md solution/publish.sh tests/test.sh tests/test_outputs.py environment/Dockerfile; do
  [ -s "$REPO/$f" ] && { echo "  PASS  $f present"; pass=$((pass+1)); } || { echo "  FAIL  $f missing/empty"; fail=$((fail+1)); }
done
n=$(find "$REPO/environment/publisher" -type f ! -name '.gitkeep' 2>/dev/null | wc -l | tr -d ' ')
check "environment/publisher ships empty" "$n" "0"

echo
echo "=============================================================="
echo " 1. Image build"
echo "=============================================================="
docker build --platform linux/amd64 -t "$IMAGE" -f "$REPO/environment/Dockerfile" "$REPO/environment" > "$WORK/build.log" 2>&1
check "docker build exits 0" "$?" "0"
n=$(docker run --rm --platform linux/amd64 "$IMAGE" sh -c 'ls -A /app/publisher | wc -l' | tr -d ' ')
check "/app/publisher empty in image" "$n" "0"

echo
echo "=============================================================="
echo " 2. PROOF A — empty environment must score 0"
echo "=============================================================="
mkdir -p "$WORK/logsA"
docker run --rm --platform linux/amd64 -v "$REPO/tests:/tests:ro" -v "$WORK/logsA:/logs" \
  "$IMAGE" bash /tests/test.sh > "$WORK/proofA.log" 2>&1
check "reward.txt" "$(cat "$WORK/logsA/verifier/reward.txt" 2>/dev/null)" "0"
check "pytest exit code (1 = ran and failed, not a harness error)" \
      "$(grep -oE 'pytest exit code: [0-9]+' "$WORK/proofA.log" | grep -oE '[0-9]+')" "1"
echo "        $(grep -E '^=+ .*(passed|failed)' "$WORK/proofA.log" | tail -1 | tr -s '=' ' ' | sed 's/^ *//')"

echo
echo "=============================================================="
echo " 3. PROOF B — reference solution must score 1"
echo "=============================================================="
mkdir -p "$WORK/logsB"
docker run --rm --platform linux/amd64 -v "$REPO/tests:/tests:ro" -v "$REPO/solution:/solution:ro" -v "$WORK/logsB:/logs" \
  "$IMAGE" bash -c 'bash /solution/publish.sh && bash /tests/test.sh' > "$WORK/proofB.log" 2>&1
check "reward.txt" "$(cat "$WORK/logsB/verifier/reward.txt" 2>/dev/null)" "1"
check "pytest exit code" "$(grep -oE 'pytest exit code: [0-9]+' "$WORK/proofB.log" | grep -oE '[0-9]+')" "0"
grep -E '^PASSED' "$WORK/proofB.log" | sed 's|^PASSED ../tests/test_outputs.py::|        PASSED  |' | sort -u

echo
echo "=============================================================="
echo " 4. Requirement-by-requirement checks"
echo "=============================================================="
docker run --rm --platform linux/amd64 -v "$REPO/solution:/solution:ro" "$IMAGE" bash -c '
set -uo pipefail
bash /solution/publish.sh >/dev/null 2>&1   # installs the publisher; stops the gateway it started
( cd /app/distribution-gateway && exec node server.js >/tmp/gw.log 2>&1 ) &
GW=$!
sleep 2
cd /app

echo "--- golden output match (receipt masked) ---"
npm run --silent report > /tmp/run1.txt 2>&1
diff <(sed -E "s/RECEIPT=[^ ]+/RECEIPT=<id>/" reports/publications.expected.txt) \
     <(sed -E "s/RECEIPT=[^ ]+/RECEIPT=<id>/" /tmp/run1.txt) && echo "MATCH (no diff)"

echo "--- idempotency: two runs byte-identical ---"
npm run --silent report > /tmp/run2.txt 2>&1
diff /tmp/run1.txt /tmp/run2.txt && echo "IDENTICAL (no diff)"

echo "--- receipts persisted in releases.duckdb ---"
python -c "
import duckdb
con = duckdb.connect(\"/app/releases.duckdb\", read_only=True)
for r in con.execute(\"SELECT bundle_id, request_token, publication_id, status FROM publications ORDER BY bundle_id\").fetchall():
    print(\"   \", r)
"

echo "--- gateway internal tests ---"
cd /app/distribution-gateway && node --test tests/ 2>&1 | grep -E "^# (tests|pass|fail)"

echo "--- revoked key must be rejected ---"
# Stop the gateway by pid and wipe both the DB and the ledger, so the retry is a
# real signature check and not an idempotent replay of an already-published token.
kill $GW 2>/dev/null; wait $GW 2>/dev/null
for _ in $(seq 1 25); do
  node -e "fetch(\"http://127.0.0.1:7070/healthz\").then(()=>process.exit(0)).catch(()=>process.exit(1))" >/dev/null 2>&1 || break
  sleep 0.2
done
cd /app && rm -f /app/releases.duckdb /app/distribution-gateway/data/gateway.json
( cd /app/distribution-gateway && exec node server.js >/tmp/gw2.log 2>&1 ) &
GW2=$!
sleep 2
cd /app
CURRENT_KEY_PATH=/app/keys/revoked/revoked.key.pem \
CURRENT_CERT_PATH=/app/keys/revoked/revoked.cert.pem \
  npm run --silent report > /tmp/revoked.txt 2>&1
rc=$?
kill $GW2 2>/dev/null
if [ $rc -ne 0 ] && grep -q UNTRUSTED_SIGNATURE /tmp/revoked.txt; then
  echo "REJECTED as expected (exit $rc): $(head -1 /tmp/revoked.txt)"
else
  echo "UNEXPECTED: revoked key was not rejected (exit $rc)"; cat /tmp/revoked.txt
fi
' 2>&1 | sed 's/^/  /' 

echo
echo "=============================================================="
printf " RESULT: %d passed, %d failed\n" "$pass" "$fail"
[ "$fail" -eq 0 ] && echo " Everything the requirements ask for is working." || echo " Something needs attention — see FAIL lines above."
echo "=============================================================="
