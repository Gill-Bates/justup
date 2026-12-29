#!/usr/bin/env python3
#
# tests/test_spooler_recovery.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Spooler crash recovery and corrupt-row handling; SignalRateLimited construction."""
# ruff: noqa: SLF001

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app.db import sqlite as sqlite_db
from app.services.notifications.signal_errors import SignalError, SignalRateLimited
from app.services.notifications.spooler import NotificationSpooler, QueueStatus
from tests import _support  # noqa: F401 - imported for its sys.path side effect


@pytest.fixture
def spooler(tmp_path: Path):
    db_path = tmp_path / "spool.db"
    boot = sqlite_db.connect(db_path)
    sqlite_db.init_schema(boot)
    sqlite_db.close_connection(boot)
    return NotificationSpooler(lambda: sqlite_db.connect(db_path)), db_path


def _row(db_path: Path, queue_id: int):
    conn = sqlite_db.connect(db_path)
    try:
        return conn.execute(
            "SELECT status, retry_count, last_error FROM notification_queue WHERE id = ?", (queue_id,)
        ).fetchone()
    finally:
        sqlite_db.close_connection(conn)


def _enqueue(spooler_obj, **kw):
    return spooler_obj.enqueue(
        "alert", "email", 1, "R", "r@example.com", kw.pop("payload", {"subject": "s", "body": "b"}), **kw
    )


def _set(db_path: Path, queue_id: int, **cols):
    conn = sqlite_db.connect(db_path)
    try:
        sets = ", ".join(f"{k} = ?" for k in cols)
        conn.execute(f"UPDATE notification_queue SET {sets} WHERE id = ?", [*cols.values(), queue_id])  # noqa: S608
        conn.commit()
    finally:
        sqlite_db.close_connection(conn)


def test_stuck_processing_item_is_recovered_and_keeps_short_error(spooler):
    sp, db_path = spooler
    qid = _enqueue(sp, error="smtp down")
    old = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    _set(db_path, qid, status=QueueStatus.PROCESSING.value, updated_at=old, last_error="smtp down")
    items = sp.get_pending_items()
    assert [i.id for i in items] == [qid]
    status, retries, last_error = _row(db_path, qid)
    assert status == QueueStatus.PROCESSING.value
    assert retries == 1
    assert last_error == "smtp down [RECOVERED]"


def test_stuck_item_with_long_error_is_truncated(spooler):
    sp, db_path = spooler
    qid = _enqueue(sp)
    old = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    _set(db_path, qid, status=QueueStatus.PROCESSING.value, updated_at=old, last_error="x" * 2000)
    sp.get_pending_items()
    _, _, last_error = _row(db_path, qid)
    assert last_error.startswith("[...] ")
    assert last_error.endswith("[RECOVERED]")
    assert len(last_error) < 500


def test_corrupt_item_fails_permanently_instead_of_hot_looping(spooler):
    sp, db_path = spooler
    qid = _enqueue(sp)
    _set(db_path, qid, payload="{not json", next_retry_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
    assert sp.get_pending_items() == []
    status, _, last_error = _row(db_path, qid)
    assert status == QueueStatus.FAILED.value
    assert last_error.startswith("Parse error")
    assert sp.get_pending_items() == []


def test_rate_limited_accepts_retry_after():
    assert SignalRateLimited("x").retry_after_seconds == 3600
    exc = SignalRateLimited("slow down", retry_after_seconds=120)
    assert exc.retry_after_seconds == 120
    assert str(exc) == "slow down"
    assert isinstance(exc, SignalError)


def test_down_and_up_alert_events_are_distinct_but_each_is_idempotent(spooler):
    sp, _ = spooler

    def alert(event: str) -> int:
        return _enqueue(sp, payload={"alert_id": "a-1", "alert_event": event, "subject": "s", "body": "b"})

    down, up = alert("open"), alert("resolved")
    assert down != up
    assert alert("open") == down
    assert alert("resolved") == up


def test_late_retry_never_resurrects_a_sent_job(spooler):
    sp, db_path = spooler
    qid = _enqueue(sp)
    sp.mark_sent(qid)
    # A late failure handler must not move a terminally-SENT job back into the retry queue.
    assert sp.mark_retry(qid, "late failure") is False
    status, retries, _ = _row(db_path, qid)
    assert status == QueueStatus.SENT.value
    assert retries == 0  # the increment is also rejected for a terminal job


def test_late_retry_never_resurrects_a_failed_job(spooler):
    sp, db_path = spooler
    qid = _enqueue(sp)
    sp.mark_failed_permanent(qid, "invalid recipient")
    assert sp.mark_retry(qid, "late failure") is False
    status, retries, _ = _row(db_path, qid)
    assert status == QueueStatus.FAILED.value
    assert retries == 0


def test_retry_is_rejected_for_unknown_job(spooler):
    sp, _ = spooler
    assert sp.mark_retry(999999, "no such job") is False


def test_concurrent_completion_and_late_retry_keep_the_job_sent(spooler):
    sp, db_path = spooler
    qid = _enqueue(sp)
    sp.mark_processing(qid)
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def complete():
        barrier.wait(5)
        sp.mark_sent(qid)

    def late_retry():
        barrier.wait(5)
        results["retry"] = sp.mark_retry(qid, "racing failure")

    threads = [threading.Thread(target=complete), threading.Thread(target=late_retry)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    # Whichever ordering the serialized immediate transactions take, a SENT job is terminal:
    # it is never left PENDING, so it is never re-delivered.
    status, _, _ = _row(db_path, qid)
    assert status in (QueueStatus.SENT.value, QueueStatus.PROCESSING.value)
    assert status != QueueStatus.PENDING.value


@pytest.mark.parametrize(
    ("exc", "tagged"),
    [(None, False), (TimeoutError("slow"), True)],
)
def test_failed_test_message_is_closed_by_the_spooler_not_retried(spooler, exc, tagged):
    sp, db_path = spooler
    qid = sp.enqueue("test", "email", 1, "R", "r@example.com", {"subject": "s", "text_body": "b"}, immediate=True)

    def send_email(*_args):
        if exc:
            raise exc
        return False

    assert sp.process_queue_sync(send_email=send_email) == (1, 0)
    status, retries, error = _row(db_path, qid)
    assert status == QueueStatus.FAILED.value
    assert retries == 0
    assert ("[UNCERTAIN]" in error) is tagged


# --- upgrade edge case: test messages queued as PENDING with earlier attempts by an older version ---
def _legacy_rows(db_path: Path):
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    ids = {}
    for key, kind in (("test", "test"), ("alert", "alert")):
        conn = sqlite_db.connect(db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO notification_queue (notification_type, channel_type, recipient_id, recipient_name,
                    recipient_address, payload, status, retry_count, next_retry_at, last_error, created_at, updated_at)
                VALUES (?, 'email', 1, 'R', 'r@example.com', '{"subject": "s", "text_body": "b"}',
                    'pending', 2, ?, 'smtp down', ?, ?)
                """,
                (kind, past, past, past),
            )
            conn.commit()
            ids[key] = cur.lastrowid
        finally:
            sqlite_db.close_connection(conn)
    return ids


def test_legacy_pending_test_message_with_attempts_is_closed_and_never_sent(spooler):
    from app.services.notifications.spooler import TEST_FINAL_SQL

    sp, db_path = spooler
    ids = _legacy_rows(db_path)
    conn = sqlite_db.connect(db_path)
    try:  # the status API predicate already reports the legacy row as final
        assert conn.execute(
            f"SELECT {TEST_FINAL_SQL} FROM notification_queue WHERE id = ?",  # noqa: S608
            (ids["test"],),
        ).fetchone()[0]
        assert sp._finalize_retried_tests(conn) == 1  # startup migration step
        conn.commit()
        assert sp._finalize_retried_tests(conn) == 0  # idempotent
    finally:
        sqlite_db.close_connection(conn)
    assert _row(db_path, ids["test"])[0] == QueueStatus.FAILED.value
    assert _row(db_path, ids["alert"])[0] == QueueStatus.PENDING.value  # regular retries are untouched

    sent = []
    sp.process_queue_sync(send_email=lambda *a: sent.append(a) or True)
    assert len(sent) == 1  # only the regular alert goes out
    assert _row(db_path, ids["test"])[0] == QueueStatus.FAILED.value


def test_claim_guard_closes_legacy_test_message_created_after_startup(spooler):
    sp, db_path = spooler
    ids = _legacy_rows(db_path)  # inserted after the spooler's startup migration already ran
    claimed = sp.get_pending_items()
    assert [i.id for i in claimed] == [ids["alert"]]
    assert _row(db_path, ids["test"])[0] == QueueStatus.FAILED.value


@pytest.mark.parametrize("case", ["matching", "open", "missing", "mismatch", "deleted", "malformed", "test"])
def test_log_event_link_comes_only_from_a_matching_existing_alert(spooler, case):
    sp, path = spooler
    conn = sqlite_db.connect(path)
    start = datetime(2026, 11, 6, 10, tzinfo=UTC)
    end = start + timedelta(hours=1)
    try:
        tid = sqlite_db.create_target(
            conn, {"name": "Safe target", "host": "example.invalid", "interval_seconds": 60, "retention_days": 30}
        )
        other = sqlite_db.create_target(
            conn, {"name": "Other target", "host": "other.invalid", "interval_seconds": 60, "retention_days": 30}
        )
        sqlite_db.create_alert(
            conn,
            alert_id="event-1",
            target_id=other if case == "mismatch" else tid,
            target_name="Safe target",
            failed_service="PING",
            started_at=start,
            recipients_notified=[],
        )
        if case != "open":
            sqlite_db.resolve_alert(conn, "event-1", end)
        rid = sqlite_db.create_recipient(conn, name="Synthetic receiver", email="receiver@example.invalid")
    finally:
        sqlite_db.close_connection(conn)
    qid = sp.enqueue(
        "test" if case == "test" else "alert",
        "email",
        rid,
        "Synthetic receiver",
        "receiver@example.invalid",
        {"alert_id": "absent" if case == "missing" else "event-1", "text_body": "private message"},
        target_id=tid,
    )
    if case in {"deleted", "malformed"}:
        conn = sqlite_db.connect(path)
        try:
            if case == "deleted":
                conn.execute("DELETE FROM targets WHERE id=?", (tid,))
            else:
                conn.execute("UPDATE notification_queue SET payload=? WHERE id=?", ("{invalid", qid))
            conn.commit()
        finally:
            sqlite_db.close_connection(conn)
    result = sp.get_log()
    assert result["total"] == 1
    entry = result["entries"][0]
    assert entry["id"] == qid
    assert "payload" not in entry and "private message" not in str(entry)
    if case in {"matching", "open"}:
        link = urlsplit(entry["event_url"])
        assert link.scheme == link.netloc == ""
        assert link.path == f"/ui/targets/{tid}"
        query = parse_qs(link.query)
        assert datetime.fromisoformat(query["from"][0]) == start - timedelta(minutes=30)
        if case == "matching":
            assert datetime.fromisoformat(query["to"][0]) == end + timedelta(minutes=30)
        else:
            assert datetime.fromisoformat(query["to"][0]) > start
    else:
        assert entry["event_url"] is None
