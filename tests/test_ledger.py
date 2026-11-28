import pytest

from refund_audit import ledger
from refund_audit.util import ConflictError, ValidationError


def test_batch_numbers_are_assigned_only_on_commit(conn):
    first = ledger.create_batch(conn, [("A", 100)], "one")
    assert first.seq is None
    assert ledger.posted_watermark(conn) == 0
    committed = ledger.commit_batch(conn, first.id)
    assert committed.seq == 1

    second = ledger.create_batch(conn, [("B", 50)], "two")
    assert second.seq is None
    assert ledger.next_seq(conn) == 2
    assert ledger.posted_watermark(conn) == 1
    committed = ledger.commit_batch(conn, second.id)
    assert committed.seq == 2


def test_only_one_staged_batch_at_a_time(conn):
    ledger.create_batch(conn, [("A", 100)])
    with pytest.raises(ConflictError):
        ledger.create_batch(conn, [("B", 200)])


def test_failed_batch_does_not_consume_a_number(conn):
    batch = ledger.create_batch(conn, [("A", 100)])
    ledger.fail_batch(conn, batch.id, "mismatch")
    assert ledger.posted_watermark(conn) == 0
    assert ledger.next_seq(conn) == 1
    again = ledger.create_batch(conn, [("B", 10)])
    assert ledger.commit_batch(conn, again.id).seq == 1


def test_failed_batch_cannot_be_committed(conn):
    batch = ledger.create_batch(conn, [("A", 100)])
    ledger.fail_batch(conn, batch.id)
    with pytest.raises(ConflictError):
        ledger.commit_batch(conn, batch.id)


def test_committed_batch_cannot_be_failed(conn):
    batch = ledger.create_batch(conn, [("A", 100)])
    ledger.commit_batch(conn, batch.id)
    with pytest.raises(ConflictError):
        ledger.fail_batch(conn, batch.id)


def test_deltas_are_not_duplicated_per_batch(conn):
    for seq in range(1, 6):
        batch = ledger.create_batch(conn, [("A", seq)])
        ledger.commit_batch(conn, batch.id)
    count = conn.execute("SELECT COUNT(*) FROM batch_deltas").fetchone()[0]
    assert count == 5  # one delta row per batch, not a full ledger copy


def test_duplicate_store_in_batch_rejected(conn):
    with pytest.raises(ValidationError, match="重复"):
        ledger.create_batch(conn, [("A", 1), ("A", 2)])


def test_empty_batch_rejected(conn):
    with pytest.raises(ValidationError):
        ledger.create_batch(conn, [])


def test_amount_must_be_integer_cents(conn):
    with pytest.raises(ValidationError, match="整数分"):
        ledger.create_batch(conn, [("A", "1.25")])


def test_business_date_is_optional_and_validated(conn):
    batch = ledger.create_batch(conn, [("A", 1)], biz_date="2026-11-27")
    assert batch.biz_date == "2026-11-27"
    ledger.fail_batch(conn, batch.id)
    with pytest.raises(ValidationError, match="YYYY-MM-DD"):
        ledger.create_batch(conn, [("A", 1)], biz_date="2026/11/27")
    other = ledger.create_batch(conn, [("A", 1)])
    assert other.biz_date is None


def _post_with_date(conn, rows, biz_date):
    batch = ledger.create_batch(conn, rows, biz_date=biz_date)
    return ledger.commit_batch(conn, batch.id)


def _post_without_date(conn, rows):
    batch = ledger.create_batch(conn, rows)
    return ledger.commit_batch(conn, batch.id)


def test_ledger_date_starts_undetermined(conn):
    assert ledger.ledger_date(conn) is None
    assert ledger.ledger_date_conflict(conn) == []


def test_first_posted_dated_batch_anchors_ledger_date(conn):
    posted = _post_with_date(conn, [("A", 100)], "2026-11-27")
    assert posted.seq == 1
    assert ledger.ledger_date(conn) == "2026-11-27"


def test_empty_biz_date_posts_and_never_anchors(conn):
    first = _post_without_date(conn, [("A", 100)])
    assert first.seq == 1
    assert ledger.ledger_date(conn) is None  # empty date does not anchor
    second = _post_without_date(conn, [("A", 50)])
    assert second.seq == 2
    assert ledger.ledger_date(conn) is None


def test_staged_and_failed_batches_do_not_anchor(conn):
    staged = ledger.create_batch(conn, [("A", 100)], biz_date="2026-11-27")
    assert ledger.ledger_date(conn) is None  # staged does not anchor
    ledger.fail_batch(conn, staged.id, "wrong file")
    assert ledger.ledger_date(conn) is None  # failed does not anchor either
    # A later same-day batch then becomes the anchor.
    _post_with_date(conn, [("A", 100)], "2026-11-28")
    assert ledger.ledger_date(conn) == "2026-11-28"


def test_same_day_batch_posts_against_anchor(conn):
    _post_with_date(conn, [("A", 100)], "2026-11-27")
    second = _post_with_date(conn, [("A", 50)], "2026-11-27")
    assert second.seq == 2
    assert ledger.ledger_date(conn) == "2026-11-27"


def test_other_day_commit_is_refused_and_keeps_status_and_seq(conn):
    _post_with_date(conn, [("A", 100)], "2026-11-27")
    foreign = ledger.create_batch(conn, [("A", 50)], biz_date="2026-11-28")
    with pytest.raises(ConflictError, match="业务日期冲突"):
        ledger.commit_batch(conn, foreign.id)
    refreshed = ledger.get_batch(conn, foreign.id)
    assert refreshed.status == "in_progress"
    assert refreshed.seq is None  # no batch number consumed
    assert ledger.posted_watermark(conn) == 1
    assert ledger.next_seq(conn) == 2
    # The same batch can still be marked failed afterwards.
    ledger.fail_batch(conn, foreign.id, "wrong day")
    assert ledger.posted_watermark(conn) == 1


def test_empty_date_batch_posts_after_anchor(conn):
    _post_with_date(conn, [("A", 100)], "2026-11-27")
    no_date = _post_without_date(conn, [("A", 50)])
    assert no_date.seq == 2
    assert ledger.ledger_date(conn) == "2026-11-27"


def test_anchor_taken_from_smallest_posted_seq_not_latest(conn):
    _post_with_date(conn, [("A", 100)], "2026-11-27")
    _post_without_date(conn, [("A", 10)])
    assert ledger.ledger_date(conn) == "2026-11-27"


def test_legacy_mixed_dates_block_new_posting(conn):
    _post_with_date(conn, [("A", 100)], "2026-11-27")
    # Simulate a legacy posting that predates the single-day rule.
    conn.execute(
        "INSERT INTO batches(seq, status, biz_date, note, created_at, committed_at) "
        "VALUES (2, 'posted', '2026-11-28', 'legacy', ?, ?)",
        ("2026-11-28T00:00:00Z", "2026-11-28T00:01:00Z"),
    )
    legacy_id = conn.execute("SELECT id FROM batches WHERE seq = 2").fetchone()[0]
    conn.execute(
        "INSERT INTO batch_deltas(batch_id, store_code, delta_cents) VALUES (?, 'A', 50)",
        (legacy_id,),
    )
    assert ledger.ledger_date_conflict(conn) == ["2026-11-27", "2026-11-28"]
    with pytest.raises(ConflictError, match="冲突日期"):
        ledger.ensure_ledger_consistent(conn)
    staged = ledger.create_batch(conn, [("A", 5)], biz_date="2026-11-27")
    with pytest.raises(ConflictError, match="冲突日期"):
        ledger.commit_batch(conn, staged.id)
    refreshed = ledger.get_batch(conn, staged.id)
    assert refreshed.status == "in_progress"
    assert refreshed.seq is None
    # Even an undated batch cannot post while the ledger is in conflict.
    ledger.fail_batch(conn, staged.id, "blocked by conflict")
    undated = ledger.create_batch(conn, [("B", 5)])
    with pytest.raises(ConflictError):
        ledger.commit_batch(conn, undated.id)
