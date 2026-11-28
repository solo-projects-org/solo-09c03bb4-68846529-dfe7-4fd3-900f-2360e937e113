#!/usr/bin/env bash
# Local smoke test without Docker: boots the WSGI app with a throwaway DB and
# exercises the full ledger + audit workflow over HTTP.
set -euo pipefail

PORT="${PORT:-8099}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'kill "${PID:-}" 2>/dev/null || true; rm -rf "$TMP"' EXIT

DATABASE_PATH="$TMP/smoke.sqlite3" SECRET_KEY=smoke \
  python3 -m gunicorn --bind "127.0.0.1:$PORT" --workers 1 wsgi:app \
  >"$TMP/server.log" 2>&1 &
PID=$!

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.25
done

BASE="http://127.0.0.1:$PORT"
JAR="$TMP/cookies.txt"
pass() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; exit 1; }

[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/healthz")" = 200 ] \
  && pass "healthz" || fail "healthz"

[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/")" = 200 ] \
  && pass "ledger page" || fail "ledger page"
[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/audit")" = 200 ] \
  && pass "audit page" || fail "audit page"

# POST without a CSRF token must be refused.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/nocsrf.html" \
  "$BASE/batches" -d 'store=X&amount=1'
grep -q "表单已过期" "$TMP/nocsrf.html" && pass "csrf rejection" || fail "csrf rejection"

token() { curl -sS -c "$JAR" -b "$JAR" "$BASE/" | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' | head -1; }
T="$(token)"
[ -n "$T" ] && pass "csrf token issued" || fail "csrf token"

# Batch 1: opening→day one movement on S001/S002.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" \
  -d 'store=S001&amount=1200&store=S002&amount=-300&note=day1'
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/1/commit" \
  --data-urlencode "csrf_token=$T"
pass "batch 1 posted"

# A run taken before any dated batch anchors the ledger must store 未定.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/predate.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "未定" "$TMP/predate.html" && pass "undated ledger shown as 未定" \
  || fail "undated ledger display"
PREDATE_RUN="$(grep -o '核查 #[0-9]*' "$TMP/predate.html" | head -1 | grep -o '[0-9]*')"
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/predate.json" \
  "$BASE/audit/$PREDATE_RUN/export.json"
python3 -c "import json; d=json.load(open('$TMP/predate.json')); assert d['ledger_date'] is None" \
  && pass "pre-date JSON stores ledger_date null" || fail "pre-date json"

# Batch 2: S001 top-up, carrying the same business date; it anchors the day.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" \
  -d 'store=S001&amount=300&biz_date=2026-11-27&note=topup'
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/2/commit" \
  --data-urlencode "csrf_token=$T"
pass "batch 2 posted (anchors 2026-11-27)"

curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/full.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "可以拼出完整导出" "$TMP/full.html" && pass "full export recognized" \
  || fail "full export"

curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/break.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_break.csv"
grep -q "最早接不上的页" "$TMP/break.html" && pass "break page reported" \
  || fail "break page"

# A staged (补账中) batch must not affect the audit.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" -d 'store=S009&amount=77&note=staged'
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/staged.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "处于补账中" "$TMP/staged.html" && grep -q "可以拼出完整导出" "$TMP/staged.html" \
  && pass "audit ignores staged batch" || fail "staged batch isolation"

# Second staged batch is rejected (one open supplementary batch at a time).
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/conflict.html" \
  "$BASE/batches" --data-urlencode "csrf_token=$T" -d 'store=S009&amount=1' 
grep -q "处于“补账中”" "$TMP/conflict.html" && pass "concurrent staged batch rejected" \
  || fail "staged conflict"

# Invalid amount is rejected with a readable message.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/bad.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_bad_amount.csv"
grep -q "整数分" "$TMP/bad.html" && pass "non-integer amount rejected" \
  || fail "bad amount"

# JSON export is downloadable (use the pre-date run captured above).
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/run.json" "$BASE/audit/$PREDATE_RUN/export.json"
python3 -c "import json,sys; d=json.load(open('$TMP/run.json')); assert d['watermark'] == 1" \
  && pass "json export" || fail "json export"

# --- Single-day ledger date rules -------------------------------------------
# Release the staged S009 batch left over from the isolation check above.
STAGED_ID="$(curl -sS -c "$JAR" -b "$JAR" "$BASE/" \
  | sed -n 's/.*action="\/batches\/\([0-9]*\)\/fail".*/\1/p' | head -1)"
if [ -n "$STAGED_ID" ]; then
  curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/$STAGED_ID/fail" \
    --data-urlencode "csrf_token=$T" --data-urlencode "reason=smoke cleanup"
fi

# A new batch carrying another business date must be refused on commit; it
# stays 补账中 and never consumes a seq.  It touches S007, which therefore
# must stay invisible to every later audit.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" \
  -d 'store=S007&amount=42&biz_date=2026-11-28&note=other-day'
OTHER_ID="$(curl -sS -c "$JAR" -b "$JAR" "$BASE/" \
  | sed -n 's/.*action="\/batches\/\([0-9]*\)\/commit".*/\1/p' | head -1)"
[ -n "$OTHER_ID" ] && pass "staged other-day batch #$OTHER_ID" || fail "find staged batch id"
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/dateconflict.html" \
  "$BASE/batches/$OTHER_ID/commit" --data-urlencode "csrf_token=$T"
grep -q "业务日期冲突" "$TMP/dateconflict.html" \
  && grep -q "2026-11-27" "$TMP/dateconflict.html" \
  && grep -q "2026-11-28" "$TMP/dateconflict.html" \
  && pass "different biz_date commit refused" || fail "biz date conflict"

# The combined report expects S007=42, which only the blocked batch could
# explain: it must be judged 无法拼全 (before the fix it looked 可拼全).
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/twodays.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_two_days.csv"
grep -q "无法拼全整表" "$TMP/twodays.html" \
  && ! grep -q 'class="verdict ok"' "$TMP/twodays.html" \
  && pass "combined two-day report not treated as complete" \
  || fail "two-day report verdict"

# Mark the conflicting batch failed, then post an undated batch: it succeeds
# and the ledger date remains anchored at 2026-11-27.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/$OTHER_ID/fail" \
  --data-urlencode "csrf_token=$T" --data-urlencode "reason=wrong day"
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" -d 'store=S003&amount=9&note=no-date'
NODATE_ID="$(curl -sS -c "$JAR" -b "$JAR" "$BASE/" \
  | sed -n 's/.*action="\/batches\/\([0-9]*\)\/commit".*/\1/p' | head -1)"
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/nodate.html" \
  "$BASE/batches/$NODATE_ID/commit" --data-urlencode "csrf_token=$T"
grep -q "已入账为第 3 批" "$TMP/nodate.html" \
  && pass "empty biz_date posts without changing ledger date" \
  || fail "undated posting"
curl -sS -c "$JAR" -b "$JAR" "$BASE/" -o "$TMP/home.html"
grep -q "2026-11-27" "$TMP/home.html" && pass "ledger date shown on ledger page" \
  || fail "ledger date display"

# A new audit run stores and displays the ledger date.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/datedrun.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "当时台账业务日期" "$TMP/datedrun.html" \
  && grep -q "2026-11-27" "$TMP/datedrun.html" \
  && pass "audit run shows ledger biz date" || fail "audit ledger date"
# The pre-date run's original JSON must remain available and unchanged
# (ledger_date null) even though the ledger has since been anchored.
python3 -c "import json; d=json.load(open('$TMP/predate.json')); assert d['ledger_date'] is None" \
  && pass "old JSON keeps original payload (undated snapshot)" || fail "old json payload"

# --- Legacy mixed-date ledger: posting and auditing are blocked --------------
DB="$(find "$TMP" -name 'smoke.sqlite3' | head -1)"
"$ROOT/scripts/seed_date_conflict.sh" "$DB" >/dev/null && pass "legacy conflict seeded" \
  || fail "seed legacy conflict"
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/blocked-home.html" "$BASE/"
grep -q "冲突日期" "$TMP/blocked-home.html" \
  && grep -q "2026-11-27" "$TMP/blocked-home.html" \
  && grep -q "2026-11-28" "$TMP/blocked-home.html" \
  && pass "conflict banner on ledger page" || fail "conflict banner"
RUNS_BEFORE="$(python3 -c "import sqlite3;print(sqlite3.connect('$DB').execute('SELECT COUNT(*) FROM audit_runs').fetchone()[0])")"
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/blocked-audit.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "拒绝新的核查" "$TMP/blocked-audit.html" && pass "new audit refused in conflict state" \
  || fail "audit blocked"
RUNS_AFTER="$(python3 -c "import sqlite3;print(sqlite3.connect('$DB').execute('SELECT COUNT(*) FROM audit_runs').fetchone()[0])")"
[ "$RUNS_BEFORE" = "$RUNS_AFTER" ] && pass "no new audit record saved" \
  || fail "audit record unexpectedly saved"
# Historical run and its JSON are still available with the original payload.
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/old-run.json" "$BASE/audit/$PREDATE_RUN/export.json"
python3 -c "import json; d=json.load(open('$TMP/old-run.json')); assert d['watermark'] == 1 and d['ledger_date'] is None" \
  && pass "historical JSON still downloadable" || fail "historical json"

echo "all smoke checks passed"
