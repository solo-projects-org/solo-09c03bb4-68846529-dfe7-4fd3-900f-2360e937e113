#!/usr/bin/env bash
# Reproduce the legacy "one single-day ledger already holds batches with
# different business dates" state described in the bug report.
#
# The application itself now refuses to create this state through the UI;
# this helper writes it directly into the SQLite database so the recovery
# behaviour can be demonstrated on the web pages:
#   * /         -> red conflict banner, new posting refused
#   * /audit    -> red conflict banner, upload disabled; POST also refused
#   * /audit/<id> and /audit/<id>/export.json -> old runs still viewable,
#     original JSON still downloadable, no new audit_runs row is written
#
# Usage:
#   scripts/seed_date_conflict.sh /data/refunds.sqlite3
set -euo pipefail

DB_PATH="${1:?usage: seed_date_conflict.sh <path-to-refunds.sqlite3>}"

python3 - "$DB_PATH" <<'PY'
import sqlite3
import sys

path = sys.argv[1]
conn = sqlite3.connect(path)
conn.execute("PRAGMA foreign_keys = ON")
try:
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM batches").fetchone()
    next_seq = int(row[0]) + 1
    cur = conn.execute(
        "INSERT INTO batches(seq, status, biz_date, note, created_at, committed_at) "
        "VALUES (?, 'posted', '2026-11-27', 'legacy day-1 posting', "
        "'2026-11-27T09:00:00Z', '2026-11-27T09:05:00Z')",
        (next_seq,),
    )
    first = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO batches(seq, status, biz_date, note, created_at, committed_at) "
        "VALUES (?, 'posted', '2026-11-28', 'legacy day-2 posting', "
        "'2026-11-28T09:00:00Z', '2026-11-28T09:05:00Z')",
        (next_seq + 1,),
    )
    second = cur.lastrowid
    conn.executemany(
        "INSERT INTO batch_deltas(batch_id, store_code, delta_cents) VALUES (?, ?, ?)",
        [
            (first, "S001", 1200),
            (first, "S002", -300),
            (second, "S001", 300),
        ],
    )
    conn.commit()
except BaseException:
    conn.rollback()
    raise
finally:
    conn.close()
print(f"seeded legacy mixed-date batches (seqs {next_seq}-{next_seq + 1}) into {path}")
PY
