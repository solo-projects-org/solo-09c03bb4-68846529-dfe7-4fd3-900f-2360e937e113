import io

from refund_audit import ledger, reports
from refund_audit.db import get_db

CSV_FULL = (
    "page,store,net_refund\n"
    "1,S001,0\n1,S002,0\n"
    "2,S001,1200\n2,S002,-300\n"
    "3,S001,1200\n3,S002,-300\n"
)


def seed(app):
    with app.app_context():
        conn = get_db()
        b1 = ledger.create_batch(conn, [("S001", "1200"), ("S002", "-300")])
        ledger.commit_batch(conn, b1.id)


def upload(client, text, filename="report.csv"):
    return client.post(
        "/audit",
        data={"report": (io.BytesIO(text.encode()), filename)},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def test_healthz(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_index_renders(app, client):
    seed(app)
    response = client.get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "已入账最高批号" in body
    assert "批次记录" in body


def test_full_audit_flow(app, client):
    seed(app)
    response = upload(client, CSV_FULL)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "整表同批" in body
    # page 1 and 2 both show batch 0/1 balances; page 3 repeats page 2.
    assert "第 3 页" in body


def test_break_page_reported(app, client):
    seed(app)
    text = (
        "page,store,net_refund\n"
        "1,S001,1200\n1,S002,-300\n"
        "2,S001,1200\n2,S002,-300\n"
        "3,S001,999\n3,S002,-300\n"
    )
    response = upload(client, text)
    body = response.get_data(as_text=True)
    assert "无法拼全整表" in body
    assert "第 3 页" in body


def test_audit_still_works_while_supplementary_batch_is_staged(app, client):
    seed(app)
    with app.app_context():
        conn = get_db()
        ledger.create_batch(conn, [("S001", "9999")])
        assert ledger.active_batch(conn) is not None
    response = upload(client, CSV_FULL)
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "处于补账中" in body


def test_audit_snapshot_stable_after_new_postings(app, client):
    seed(app)
    upload(client, CSV_FULL)
    with app.app_context():
        conn = get_db()
        b2 = ledger.create_batch(conn, [("S001", "1")])
        ledger.commit_batch(conn, b2.id)
    page = client.get("/audit/1").get_data(as_text=True)
    assert "历史快照" in page


def test_invalid_csv_shows_error(app, client):
    response = upload(client, "page,store,net_refund\n1,A,1.5\n")
    assert response.status_code == 200
    assert "整数分" in response.get_data(as_text=True)


def test_missing_file_shows_error(app, client):
    response = client.post("/audit", data={}, follow_redirects=True)
    assert "请选择日报 CSV 文件" in response.get_data(as_text=True)


def test_audit_run_not_found_redirects(app, client):
    response = client.get("/audit/999", follow_redirects=True)
    assert "核查记录不存在" in response.get_data(as_text=True)


def test_json_export(app, client):
    seed(app)
    upload(client, CSV_FULL)
    response = client.get("/audit/1/export.json")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["full_export"] is True
    assert payload["pages"][0]["page_no"] == 1


def test_batch_form_commit_and_fail(app, client):
    response = client.post(
        "/batches",
        data={"store": ["S001"], "amount": ["100"], "note": "n"},
        follow_redirects=True,
    )
    assert "已暂存" in response.get_data(as_text=True)
    # only one active batch allowed
    response = client.post(
        "/batches", data={"store": ["S001"], "amount": ["5"]}, follow_redirects=True
    )
    assert "处于“补账中”" in response.get_data(as_text=True)
    response = client.post("/batches/1/commit", follow_redirects=True)
    assert "已入账为第 1 批" in response.get_data(as_text=True)
    response = client.post("/batches/1/fail", follow_redirects=True)
    assert "只有“补账中”" in response.get_data(as_text=True)


def test_batch_form_validation_error(app, client):
    response = client.post(
        "/batches", data={"store": ["S001"], "amount": ["abc"]}, follow_redirects=True
    )
    assert "整数分" in response.get_data(as_text=True)


def test_csrf_required_when_enabled(app):
    app.config["CSRF_ENABLED"] = True
    client = app.test_client()
    response = client.post(
        "/batches", data={"store": ["A"], "amount": ["1"]}, follow_redirects=True
    )
    assert "表单已过期" in response.get_data(as_text=True)

    page = client.get("/").get_data(as_text=True)
    import re

    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    response = client.post(
        "/batches",
        data={"store": ["A"], "amount": ["1"], "csrf_token": token},
        follow_redirects=True,
    )
    assert "已暂存" in response.get_data(as_text=True)


def test_audit_storage_is_not_a_per_batch_ledger_copy(app, client):
    from refund_audit import ledger
    from refund_audit.db import get_db

    with app.app_context():
        conn = get_db()
        for i in range(20):
            batch = ledger.create_batch(conn, [("S001", str(i + 1)), ("S002", "0")])
            ledger.commit_batch(conn, batch.id)
        delta_rows = conn.execute("SELECT COUNT(*) FROM batch_deltas").fetchone()[0]
        # 20 batches x 2 stores: only deltas, no cumulative copies.
        assert delta_rows == 40
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "balances" not in tables
        assert "batch_balances" not in tables

    upload(client, CSV_FULL)
    with app.app_context():
        conn = get_db()
        # One audit saved exactly the uploaded six rows, once.
        assert conn.execute("SELECT COUNT(*) FROM audit_observations").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM audit_runs").fetchone()[0] == 1


def test_audit_with_no_posted_batches_only_matches_zero(app, client):
    response = upload(client, "page,store,net_refund\n1,A,0\n2,A,0\n")
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "整表同批" in body
    assert "可以" in body


def test_audit_with_no_posted_batches_reports_break(app, client):
    response = upload(client, "page,store,net_refund\n1,A,5\n")
    body = response.get_data(as_text=True)
    assert "第 1 页" in body
    assert "都没有匹配" in body


def test_oversized_upload_is_rejected(app, client):
    big = "page,store,net_refund\n1,A,0\n".encode() + b"#" * (6 * 1024 * 1024)
    response = client.post(
        "/audit",
        data={"report": (io.BytesIO(big), "big.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "过大" in response.get_data(as_text=True)


def test_pages_may_cover_different_store_subsets(app, client):
    with app.app_context():
        conn = get_db()
        b1 = ledger.create_batch(conn, [("S001", "100"), ("S002", "50")])
        ledger.commit_batch(conn, b1.id)
    # Page 1 only lists S001; page 2 only lists S002. Both from batch 1.
    response = upload(client, "page,store,net_refund\n1,S001,100\n2,S002,50\n")
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body


def _stage(client, store, amount, biz_date=""):
    return client.post(
        "/batches",
        data={"store": [store], "amount": [str(amount)], "biz_date": biz_date},
        follow_redirects=True,
    )


def _commit(client, batch_id):
    return client.post(f"/batches/{batch_id}/commit", follow_redirects=True)


def test_different_business_date_commit_refused_over_http(app, client):
    _stage(client, "S001", 1200, biz_date="2026-11-27")
    body = _commit(client, 1).get_data(as_text=True)
    assert "已入账为第 1 批" in body
    assert "2026-11-27" in body  # ledger date card

    _stage(client, "S001", 300, biz_date="2026-11-28")
    body = _commit(client, 2).get_data(as_text=True)
    assert "业务日期冲突" in body
    assert "2026-11-27" in body and "2026-11-28" in body
    # Still 补账中, still no seq, watermark unchanged.
    with app.app_context():
        conn = get_db()
        stuck = ledger.get_batch(conn, 2)
        assert stuck.status == "in_progress"
        assert stuck.seq is None
        assert ledger.posted_watermark(conn) == 1
        assert ledger.ledger_date(conn) == "2026-11-27"


def test_two_day_combined_report_no_longer_looks_complete(app, client):
    # The bug scenario: two batches for the same stores with different
    # business dates.  The second posting is now refused, so the combined
    # report (which expects the second day's movement) cannot match.
    _stage(client, "S001", 1200, biz_date="2026-11-27")
    _commit(client, 1)
    _stage(client, "S002", -300, biz_date="2026-11-27")
    _commit(client, 2)
    _stage(client, "S007", 42, biz_date="2026-11-28")
    refused = _commit(client, 3).get_data(as_text=True)
    assert "业务日期冲突" in refused

    response = upload(
        client,
        "page,store,net_refund\n1,S001,1200\n1,S002,-300\n1,S007,42\n",
        filename="report_two_days.csv",
    )
    body = response.get_data(as_text=True)
    assert "无法拼全整表" in body  # not the old false "可拼全"
    assert "第 1 页" in body


def test_audit_run_records_and_shows_ledger_date(app, client):
    seed(app)  # undated posting: ledger date stays 未定
    response = upload(client, CSV_FULL)
    body = response.get_data(as_text=True)
    assert "当时台账业务日期" in body
    assert "未定" in body
    with app.app_context():
        conn = get_db()
        run = reports.load_run(conn, 1)
        assert run["ledger_date"] is None

    # A dated posting anchors the date; the next run stores and shows it.
    _stage(client, "S001", 10, biz_date="2026-11-27")
    _commit(client, 2)
    upload(client, CSV_FULL)
    with app.app_context():
        conn = get_db()
        run = reports.load_run(conn, 2)
        assert run["ledger_date"] == "2026-11-27"
    page = client.get("/audit/2").get_data(as_text=True)
    assert "2026-11-27" in page
    payload = client.get("/audit/2/export.json").get_json()
    assert payload["ledger_date"] == "2026-11-27"
    # The older run remains available with its own undetermined date.
    old_page = client.get("/audit/1").get_data(as_text=True)
    assert "历史快照" in old_page


def _seed_legacy_conflict(app, start_seq=1):
    with app.app_context():
        conn = get_db()
        cur = conn.execute(
            "INSERT INTO batches(seq, status, biz_date, note, created_at, committed_at) "
            "VALUES (?, 'posted', '2026-11-27', 'legacy', ?, ?)",
            (start_seq, "2026-11-27T00:00:00Z", "2026-11-27T00:01:00Z"),
        )
        first = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO batches(seq, status, biz_date, note, created_at, committed_at) "
            "VALUES (?, 'posted', '2026-11-28', 'legacy', ?, ?)",
            (start_seq + 1, "2026-11-28T00:00:00Z", "2026-11-28T00:01:00Z"),
        )
        second = cur.lastrowid
        conn.executemany(
            "INSERT INTO batch_deltas(batch_id, store_code, delta_cents) VALUES (?, ?, ?)",
            [(first, "S001", 1200), (second, "S001", 300)],
        )
        conn.commit()


def test_legacy_conflict_blocks_audit_without_saving_run(app, client):
    # A run saved before the conflict must remain viewable and downloadable.
    seed(app)  # posts seq 1 (undated)
    upload(client, CSV_FULL)
    _seed_legacy_conflict(app, start_seq=2)  # legacy seqs 2 and 3

    audit_page = client.get("/audit").get_data(as_text=True)
    assert "冲突日期" in audit_page
    assert "2026-11-27" in audit_page and "2026-11-28" in audit_page
    assert "disabled" in audit_page

    response = upload(client, CSV_FULL)
    body = response.get_data(as_text=True)
    assert "冲突日期" in body
    assert "拒绝新的核查" in body
    with app.app_context():
        conn = get_db()
        assert conn.execute("SELECT COUNT(*) FROM audit_runs").fetchone()[0] == 1

    # Historical run and its original JSON stay available.
    old = client.get("/audit/1").get_data(as_text=True)
    assert "可以拼出完整导出" in old and "冲突日期" in old
    payload = client.get("/audit/1/export.json").get_json()
    assert payload["full_export"] is True


def test_legacy_conflict_blocks_new_posting_over_http(app, client):
    _seed_legacy_conflict(app)
    _stage(client, "S001", 5, biz_date="2026-11-27")
    body = _commit(client, 3).get_data(as_text=True)
    assert "冲突日期" in body
    with app.app_context():
        conn = get_db()
        stuck = ledger.get_batch(conn, 3)
        assert stuck.status == "in_progress"
        assert stuck.seq is None
    home = client.get("/").get_data(as_text=True)
    assert "台账业务日期" in home

    # Free the single active slot; even an undated batch still cannot post.
    client.post("/batches/3/fail", data={"reason": "blocked"}, follow_redirects=True)
    _stage(client, "S002", 9)
    body = _commit(client, 4).get_data(as_text=True)
    assert "冲突日期" in body
    with app.app_context():
        conn = get_db()
        assert ledger.get_batch(conn, 4).status == "in_progress"


def test_posting_does_not_wait_for_running_audit(app, client):
    # A long audit (large posted ledger) must not lock out supplementary
    # posting: audits only read, posting takes its own short write txn.
    import threading

    with app.app_context():
        conn = get_db()
        for i in range(200):
            batch = ledger.create_batch(conn, [("S001", 1), ("S002", 0)])
            ledger.commit_batch(conn, batch.id)

    from refund_audit.reconcile import PageObservation, analyze as run_analyze

    errors = []

    def long_audit():
        try:
            with app.app_context():
                audit_conn = get_db()
                pages = [
                    PageObservation(1, (("S001", 200), ("S002", 0))),
                    PageObservation(2, (("S001", 150),)),
                    PageObservation(3, (("S001", 200), ("S002", 0))),
                ]
                result = run_analyze(audit_conn, pages, 200)
                assert result.watermark == 200
        except BaseException as exc:  # pragma: no cover - failure reporting
            errors.append(exc)

    threads = [threading.Thread(target=long_audit) for _ in range(4)]
    for thread in threads:
        thread.start()
    _stage(client, "S001", 7, biz_date="2026-11-27")
    commit_body = _commit(client, 201).get_data(as_text=True)
    for thread in threads:
        thread.join()
    assert not errors
    assert "已入账为第 201 批" in commit_body
    with app.app_context():
        conn = get_db()
        assert ledger.posted_watermark(conn) == 201
        assert ledger.ledger_date(conn) == "2026-11-27"
