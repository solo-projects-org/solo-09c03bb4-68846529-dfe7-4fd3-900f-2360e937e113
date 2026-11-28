"""Append-only batch ledger operations.

A supplementary batch (补账) is staged with its per-store integer-cent deltas,
then either posted atomically or marked failed.  Batch numbers are only
assigned when a batch is posted, so the posted sequence is always contiguous
starting at 1.  Nothing here duplicates the whole ledger per batch.

Single-day rule
---------------
The ledger covers one business day.  The first *posted* batch carrying a
business date anchors the ledger date: every later batch whose business date
differs is refused at commit time and stays 补账中 without consuming a batch
number.  Batches without a business date post normally and never anchor the
date.  Staged (补账中) and failed batches take no part in anchoring.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .util import (
    ConflictError,
    ValidationError,
    parse_amount,
    parse_biz_date,
    parse_store,
    utcnow,
)


@dataclass(frozen=True)
class Batch:
    id: int
    seq: int | None
    status: str
    note: str
    biz_date: str | None
    created_at: str
    committed_at: str | None
    failed_at: str | None
    deltas: tuple[tuple[str, int], ...]

    @property
    def delta_total(self) -> int:
        return sum(amount for _, amount in self.deltas)


def _row_to_batch(row: sqlite3.Row, deltas=()) -> Batch:
    return Batch(
        id=int(row["id"]),
        seq=None if row["seq"] is None else int(row["seq"]),
        status=row["status"],
        note=row["note"],
        biz_date=row["biz_date"],
        created_at=row["created_at"],
        committed_at=row["committed_at"],
        failed_at=row["failed_at"],
        deltas=tuple(deltas),
    )


def list_batches(conn, limit: int = 200) -> list[Batch]:
    rows = conn.execute(
        """
        SELECT * FROM batches
         ORDER BY CASE status
                    WHEN 'in_progress' THEN 0
                    WHEN 'posted' THEN 1
                    ELSE 2
                  END,
                  seq DESC, id DESC
         LIMIT ?
        """,
        (limit,),
    ).fetchall()
    if not rows:
        return []
    ids = [int(r["id"]) for r in rows]
    placeholders = ",".join("?" for _ in ids)
    delta_rows = conn.execute(
        f"""
        SELECT batch_id, store_code, delta_cents
          FROM batch_deltas
         WHERE batch_id IN ({placeholders})
         ORDER BY store_code
        """,
        ids,
    ).fetchall()
    grouped: dict[int, list[tuple[str, int]]] = {}
    for row in delta_rows:
        grouped.setdefault(int(row["batch_id"]), []).append(
            (row["store_code"], int(row["delta_cents"]))
        )
    return [_row_to_batch(row, grouped.get(int(row["id"]), ())) for row in rows]


def get_batch(conn, batch_id: int) -> Batch | None:
    row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    if row is None:
        return None
    deltas = conn.execute(
        "SELECT store_code, delta_cents FROM batch_deltas "
        "WHERE batch_id = ? ORDER BY store_code",
        (batch_id,),
    ).fetchall()
    return _row_to_batch(row, [(r["store_code"], int(r["delta_cents"])) for r in deltas])


def posted_watermark(conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS watermark FROM batches WHERE status = 'posted'"
    ).fetchone()
    return int(row["watermark"])


def next_seq(conn) -> int:
    return posted_watermark(conn) + 1


def posted_biz_dates(conn) -> list[str]:
    """All distinct non-empty business dates already in the posted ledger."""
    rows = conn.execute(
        "SELECT DISTINCT biz_date FROM batches "
        "WHERE status = 'posted' AND biz_date IS NOT NULL ORDER BY biz_date"
    ).fetchall()
    return [row["biz_date"] for row in rows]


def ledger_date(conn) -> str | None:
    """The business date anchored by the posted ledger, or ``None``.

    The first posted batch that carries a business date (i.e. the posted
    batch with the smallest ``seq``) fixes the ledger date.  If no posted
    batch has a business date yet, the ledger date is undetermined.
    """
    row = conn.execute(
        "SELECT biz_date FROM batches "
        "WHERE status = 'posted' AND biz_date IS NOT NULL "
        "ORDER BY seq LIMIT 1"
    ).fetchone()
    return None if row is None else row["biz_date"]


def ledger_date_conflict(conn) -> list[str]:
    """Posted business dates when the ledger is no longer single-day.

    A healthy single-day ledger has zero or one posted business date.  Two
    or more distinct dates can only come from data written before this rule
    existed; callers must then refuse new postings and new audits and show
    the conflicting dates.
    """
    dates = posted_biz_dates(conn)
    return dates if len(dates) > 1 else []


def ensure_ledger_consistent(conn) -> None:
    """Raise :class:`ConflictError` if the posted ledger mixes business dates."""
    dates = ledger_date_conflict(conn)
    if dates:
        raise ConflictError(
            "台账中已有不同业务日期的批次入账（冲突日期："
            + "、".join(dates)
            + "），台账处于日期冲突状态；请先人工处理历史数据，"
            "在此之前拒绝新的入账和新的核查。"
        )


def active_batch(conn) -> Batch | None:
    row = conn.execute(
        "SELECT * FROM batches WHERE status = 'in_progress' ORDER BY id LIMIT 1"
    ).fetchone()
    return None if row is None else get_batch(conn, int(row["id"]))


def normalize_deltas(raw_rows) -> list[tuple[str, int]]:
    """Validate and de-duplicate user supplied store/delta rows."""
    if not raw_rows:
        raise ValidationError("至少需要一行门店变动")
    cleaned: dict[str, int] = {}
    for index, (raw_store, raw_amount) in enumerate(raw_rows, start=1):
        store = parse_store(raw_store, f"第 {index} 行门店")
        amount = parse_amount(raw_amount, f"第 {index} 行金额")
        if store in cleaned:
            raise ValidationError(f"门店 {store!r} 在本批中重复出现；请先合并为一行")
        cleaned[store] = amount
    return sorted(cleaned.items())


def create_batch(conn, raw_rows, note: str = "", biz_date: str = "") -> Batch:
    """Stage a batch. Only one in-progress batch is allowed at a time."""
    deltas = normalize_deltas(raw_rows)
    note = (note or "").strip()
    if len(note) > 200:
        raise ValidationError("备注不能超过 200 个字符")
    biz_date = parse_biz_date(biz_date)

    conn.execute("BEGIN IMMEDIATE")
    try:
        busy = conn.execute(
            "SELECT id FROM batches WHERE status = 'in_progress' LIMIT 1"
        ).fetchone()
        if busy is not None:
            raise ConflictError(
                f"已有补账批次 #{int(busy['id'])} 处于“补账中”，"
                "请先完成入账或标记失败后再提交新批次。"
            )
        cur = conn.execute(
            "INSERT INTO batches(status, note, biz_date, created_at) "
            "VALUES ('in_progress', ?, ?, ?)",
            (note, biz_date or None, utcnow()),
        )
        batch_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO batch_deltas(batch_id, store_code, delta_cents) VALUES (?, ?, ?)",
            [(batch_id, store, amount) for store, amount in deltas],
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    batch = get_batch(conn, batch_id)
    assert batch is not None
    return batch


def commit_batch(conn, batch_id: int) -> Batch:
    """Post a staged batch atomically and assign the next consecutive number.

    Posting enforces the single-day rule: the first posted batch with a
    business date anchors the ledger date.  A later batch carrying a
    different business date is refused, keeps its 补账中 status and never
    consumes a batch number.  Batches without a business date always post.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT id, status, biz_date FROM batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if row is None:
            raise ConflictError("批次不存在")
        if row["status"] != "in_progress":
            raise ConflictError(f"批次状态为 {row['status']}，只有“补账中”的批次可以入账")

        # Legacy data may already mix business dates: block every new posting
        # until a human sorts the ledger out.
        conflicting = ledger_date_conflict(conn)
        if conflicting:
            raise ConflictError(
                "台账中已有不同业务日期的批次入账（冲突日期："
                + "、".join(conflicting)
                + "），拒绝新入账；请先人工处理历史数据。"
            )

        anchored = ledger_date(conn)
        candidate = row["biz_date"]
        if anchored is not None and candidate is not None and candidate != anchored:
            raise ConflictError(
                f"业务日期冲突：台账日期已由首个带业务日期的入账批次定为 {anchored}，"
                f"本批次业务日期为 {candidate}；已保留“补账中”状态，未分配批号。"
            )

        expected = next_seq(conn)
        clash = conn.execute(
            "SELECT id FROM batches WHERE seq = ?", (expected,)
        ).fetchone()
        if clash is not None:  # pragma: no cover - guarded by invariants
            raise ConflictError("批号已被占用，请刷新后重试")

        conn.execute(
            "UPDATE batches SET status = 'posted', seq = ?, committed_at = ? WHERE id = ?",
            (expected, utcnow(), batch_id),
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    batch = get_batch(conn, batch_id)
    assert batch is not None
    return batch


def fail_batch(conn, batch_id: int, reason: str = "") -> Batch:
    """Mark a staged batch as failed; it never consumes a batch number."""
    note = (reason or "").strip()
    if len(note) > 200:
        raise ValidationError("失败原因不能超过 200 个字符")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT id, status, note FROM batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if row is None:
            raise ConflictError("批次不存在")
        if row["status"] != "in_progress":
            raise ConflictError(f"批次状态为 {row['status']}，只有“补账中”的批次可以标记失败")
        merged = row["note"] or ""
        if note:
            merged = (merged + " | " if merged else "") + f"失败：{note}"
        conn.execute(
            "UPDATE batches SET status = 'failed', failed_at = ?, note = ? WHERE id = ?",
            (utcnow(), merged, batch_id),
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    batch = get_batch(conn, batch_id)
    assert batch is not None
    return batch
