#!/usr/bin/env python3
#
# tests/test_notifications.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Notification inbox: events, visibility, read state, deduplication, delivery and report access."""

from __future__ import annotations

import re
import threading
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.db import notifications as inbox
from app.db import sqlite as sqlite_db
from app.models.users import hash_password, hash_token, new_token
from app.services.notifications.dispatcher import AlertPayload, NotificationDispatcher
from app.services.notifications.spooler import NotificationSpooler
from app.utils import crypto
from app.utils.constants import SettingKeys
from app.utils.time import utcnow
from tests import _support


@pytest.fixture
def db(tmp_path: Path):
    path = tmp_path / "n.db"
    conn = sqlite_db.connect(path)
    sqlite_db.init_schema(conn)
    yield conn, path
    sqlite_db.close_connection(conn)


def _user(conn, name: str, *, admin: bool = False) -> dict:
    uid = sqlite_db.create_user(conn, username=name, password_hash="x", is_admin=admin)  # noqa: S106
    return {"id": uid, "username": name, "is_admin": 1 if admin else 0}


def _target(conn, name: str = "T1") -> int:
    cur = conn.execute(
        "INSERT INTO targets (name, interval_seconds, retention_days, enable_ping, enable_http_check, "
        "enable_cert_expiration, host, created_at, updated_at) VALUES (?, 60, 30, 1, 0, 0, 'h', ?, ?)",
        (name, utcnow(), utcnow()),
    )
    conn.commit()
    return int(cur.lastrowid)


def _alert(conn, tid: int, aid: str = "a1"):
    sqlite_db.create_alert(
        conn,
        alert_id=aid,
        target_id=tid,
        target_name="T1",
        failed_service="PING",
        started_at=utcnow(),
        recipients_notified=[],
    )


# ─── Events and transactions ────────────────────────────────────────────────


def test_alert_opened_and_resolved_create_one_notification_each(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    tid = _target(conn)
    _alert(conn, tid)
    sqlite_db.resolve_alert(conn, "a1", utcnow() + timedelta(seconds=5))
    sqlite_db.resolve_alert(conn, "a1", utcnow() + timedelta(seconds=9))  # repeated: no duplicate
    items, total = inbox.list_notifications(conn, admin)
    assert total == 2
    assert {i["event_type"] for i in items} == {"monitoring.alert.opened", "monitoring.alert.resolved"}


def test_dispatcher_reports_configured_signal_render_failure_for_outbox_retry(db):
    conn, _ = db
    target_id = _target(conn)
    recipient_id = sqlite_db.create_recipient(conn, name="Receiver", phone="+15555550100")
    sqlite_db.set_target_recipients(conn, target_id, [recipient_id])
    sqlite_db.set_setting(conn, SettingKeys.SIGNAL_CHANNEL_ENABLED, True)
    sqlite_db.set_setting(conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, "+15555550101")
    dispatcher = NotificationDispatcher(conn, db_conn_factory=lambda: sqlite_db.connect(db[1]))
    alert = AlertPayload(
        alert_id="dispatch-render-failure",
        target_id=target_id,
        target_name="T1",
        failed_service="PING",
        status="open",
        started_at=utcnow(),
    )
    with (
        mock.patch.object(dispatcher, "_render_signal_message", side_effect=ValueError("template failure")),
        mock.patch("app.services.notifications.spooler.get_spooler"),
    ):
        result = dispatcher.dispatch_alert(alert)
    assert result.channels_attempted == 1
    assert result.channels_succeeded == 0
    assert result.send_results[0].error == "ValueError"


def test_alert_context_and_rendering_are_shared_across_channels_and_recipients(db):
    conn, _ = db
    target_id = _target(conn, name="Context target")
    recipients = []
    for name, phone, email in (
        ("Signal and email", "+15555550100", "one@example.org"),
        ("Email only", None, "two@example.org"),
    ):
        recipients.append(sqlite_db.create_recipient(conn, name=name, phone=phone, email=email))
    sqlite_db.set_target_recipients(conn, target_id, recipients)
    sqlite_db.set_setting(conn, SettingKeys.SIGNAL_CHANNEL_ENABLED, True)
    sqlite_db.set_setting(conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, "+15555550101")
    sqlite_db.set_setting(conn, SettingKeys.SMTP_ENABLED, True)
    dispatcher = NotificationDispatcher(conn, db_conn_factory=lambda: sqlite_db.connect(db[1]))
    alert = AlertPayload(
        alert_id="context-shared",
        target_id=target_id,
        target_name="Context target",
        failed_service="PING",
        status="open",
        started_at=utcnow(),
    )
    queued = []
    fake_spooler = mock.Mock()
    fake_spooler.enqueue.side_effect = lambda **kwargs: queued.append(kwargs) or len(queued)

    with (
        mock.patch.object(dispatcher, "_build_alert_inputs", wraps=dispatcher._build_alert_inputs) as inputs,  # noqa: SLF001
        mock.patch.object(dispatcher, "_render_signal_message", wraps=dispatcher._render_signal_message) as signal,  # noqa: SLF001
        mock.patch.object(dispatcher, "_render_email_content", wraps=dispatcher._render_email_content) as email,  # noqa: SLF001
        mock.patch("app.services.notifications.spooler.get_spooler", return_value=fake_spooler),
    ):
        result = dispatcher.dispatch_alert(alert)

    assert result.channels_attempted == result.channels_succeeded == 3
    assert inputs.call_count == 1
    assert signal.call_count == email.call_count == 1
    assert len(queued) == 3
    signal_messages = [item["payload"]["message"] for item in queued if item["channel_type"] == "signal"]
    email_payloads = [item["payload"] for item in queued if item["channel_type"] == "email"]
    assert len(signal_messages) == 1 and "Context target" in signal_messages[0] and "PING" in signal_messages[0]
    assert len(email_payloads) == 2 and all("Context target" in item["html_body"] for item in email_payloads)
    assert {item["alert_id"] for item in (item["payload"] for item in queued)} == {"context-shared"}


def test_no_notification_when_the_transaction_fails(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    with pytest.raises(RuntimeError), sqlite_db.transaction(conn):
        inbox.notify_target_created(conn, target_id=1, name="X", actor=admin)
        raise RuntimeError("boom")
    assert inbox.count_unread(conn, admin) == 0


def test_duplicate_events_are_ignored_across_parallel_writers(db):
    conn, path = db
    admin = _user(conn, "root", admin=True)
    errors: list[BaseException] = []

    def writer():
        c = sqlite_db.connect(path)
        try:
            inbox.notify_user_created(c, user_id=99, username="n", actor=admin)
            c.commit()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            sqlite_db.close_connection(c)

    threads = [threading.Thread(target=writer) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert inbox.list_notifications(conn, admin)[1] == 1


# ─── Visibility and read state ──────────────────────────────────────────────


def test_visibility_and_per_user_unread_counts(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    alice = _user(conn, "alice")
    bob = _user(conn, "bob")
    tid = _target(conn)
    sqlite_db.set_target_alert_users(conn, tid, [alice["id"]])
    _alert(conn, tid)
    inbox.notify_admin_password_changed(conn, user_id=admin["id"], username="root", event_key="k1")
    inbox.notify_report(conn, stage="completed", job_id="j1", user_id=alice["id"], target_id=tid, target_name="T1")
    conn.commit()
    assert inbox.count_unread(conn, admin) == 2  # alert + admin password change; alice's PDF is private
    assert inbox.count_unread(conn, alice) == 2  # responsible for the target + own PDF
    assert inbox.count_unread(conn, bob) == 0  # no admin events, no foreign target
    assert inbox.mark_read(conn, admin, 1)
    assert inbox.count_unread(conn, admin) == 1
    assert inbox.count_unread(conn, alice) == 2  # read state is per user


def test_target_visibility_follows_the_assigned_linked_recipient(db):
    conn, _ = db
    alice, bob = _user(conn, "alice"), _user(conn, "bob")
    tid = _target(conn)
    standalone = sqlite_db.create_recipient(conn, name="ops", email="ops@example.org")
    # Alice's own recipient has no channel and is therefore disabled for delivery.
    linked = conn.execute("SELECT id FROM recipients WHERE user_id = ?", (alice["id"],)).fetchone()[0]
    sqlite_db.set_target_recipients(conn, tid, [standalone, linked])
    _alert(conn, tid)
    conn.commit()
    nid = conn.execute("SELECT id FROM notifications WHERE target_id = ?", (tid,)).fetchone()[0]

    assert inbox.list_notifications(conn, alice)[1] == 1
    assert inbox.count_unread(conn, alice) == 1
    assert inbox.get_summary(conn, alice)["unread"] == 1
    assert inbox.list_notifications(conn, bob) == ([], 0)
    assert inbox.get_summary(conn, bob)["items"] == []
    assert inbox.mark_read(conn, bob, nid) is False
    assert inbox.mark_all_read(conn, bob) == 0
    assert inbox.dismiss(conn, bob, nid) is False
    assert inbox.mark_read(conn, alice, nid) is True
    assert inbox.dismiss(conn, alice, nid) is True

    sqlite_db.set_target_recipients(conn, tid, [standalone])
    assert inbox.dismiss(conn, alice, nid) is False


def test_legacy_successful_login_notifications_are_hidden_without_deleting_history(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    notification_id = inbox.emit(
        conn,
        event_type="security.login.success",
        category="security",
        severity="info",
        title="Successful sign-in",
        idempotency_key="legacy-login:k1",
        audience=inbox.AUDIENCE_ADMINS,
    )
    conn.commit()

    assert notification_id is not None
    assert inbox.count_unread(conn, admin) == 0
    assert inbox.get_summary(conn, admin)["items"] == []
    assert inbox.list_notifications(conn, admin) == ([], 0)
    assert inbox.get_notification(conn, admin, notification_id) is None
    assert inbox.mark_read(conn, admin, notification_id) is False
    assert conn.execute("SELECT COUNT(*) FROM notifications WHERE id=?", (notification_id,)).fetchone()[0] == 1


def test_foreign_private_notification_cannot_be_read_or_marked(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    alice = _user(conn, "alice")
    bob = _user(conn, "bob")
    tid = _target(conn)
    inbox.notify_report(conn, stage="completed", job_id="j1", user_id=alice["id"], target_id=tid, target_name="T1")
    nid = inbox.list_notifications(conn, alice)[0][0]["id"]
    for other in (bob, admin):
        assert inbox.get_notification(conn, other, nid) is None
        assert inbox.mark_read(conn, other, nid) is False
    assert inbox.count_unread(conn, alice) == 1


def test_mark_read_does_not_change_the_alert(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    tid = _target(conn)
    _alert(conn, tid)
    inbox.mark_all_read(conn, admin)
    row = sqlite_db.get_alert(conn, "a1")
    assert row["status"] == "open" and not row["is_acknowledged"]
    sqlite_db.resolve_alert(conn, "a1", utcnow())
    assert inbox.count_unread(conn, admin) == 1  # resolved is a new unread event, independent of read


# ─── Reports ────────────────────────────────────────────────────────────────


def test_report_notifications_go_only_to_the_requester_and_are_not_duplicated(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    alice = _user(conn, "alice")
    tid = _target(conn)
    sqlite_db.create_report_job(conn, "job1", tid, user_id=alice["id"])
    for _ in range(2):  # worker repetition
        sqlite_db.update_report_job(conn, "job1", status="completed", filename="f.pdf", completed=True)
    sqlite_db.create_report_job(conn, "job2", tid, user_id=alice["id"])
    sqlite_db.update_report_job(conn, "job2", status="failed", error="Traceback secret", completed=True)
    items, total = inbox.list_notifications(conn, alice)
    assert total == 2  # completed, failed; the request itself raises no inbox event
    assert {i["event_type"] for i in items} >= {"report.completed", "report.failed"}
    assert "secret" not in repr(items)
    assert inbox.list_notifications(conn, admin)[1] == 0


# ─── Delivery ───────────────────────────────────────────────────────────────


@pytest.fixture
def frozen_window(monkeypatch: pytest.MonkeyPatch):
    """Pin the clock to the start of a 10-minute slot so grouped sends never straddle a boundary."""
    from datetime import UTC, datetime

    fixed = datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)
    monkeypatch.setattr(inbox, "utcnow", lambda: fixed)


@pytest.fixture
def spooler(db):
    _, path = db
    return NotificationSpooler(lambda: sqlite_db.connect(path))


def _enqueue(sp):
    return sp.enqueue("alert", "email", 1, "R", "secret@example.com", {"subject": "s", "body": "private"})


def test_regular_success_is_silent_and_failure_is_an_event(db, spooler):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    qid = _enqueue(spooler)
    spooler.mark_retry(qid, "temporary")
    assert inbox.list_notifications(conn, admin)[1] == 0  # retries are silent
    spooler.mark_sent(qid)
    spooler.mark_sent(qid)
    assert inbox.list_notifications(conn, admin)[1] == 0  # a successful regular send writes no row
    failed = _enqueue(spooler)
    spooler.mark_failed_permanent(failed, "[PERMANENT] rejected")
    spooler.mark_failed_permanent(failed, "[PERMANENT] rejected")  # repeated call: no second event
    items, _ = inbox.list_notifications(conn, admin)
    assert [i["event_type"] for i in items] == ["delivery.email.failed"]
    assert items[0]["category"] == "delivery" and items[0]["severity"] == "error"
    assert "secret@example.com" not in repr(items) and "private" not in repr(items)


@pytest.mark.parametrize(("channel", "address"), [("email", "secret@example.com"), ("signal", "+491110009999")])
def test_explicit_test_send_reports_success_and_failure(db, spooler, channel, address):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    payload = {"message": "private"} if channel == "signal" else {"subject": "s", "body": "private"}
    ok = spooler.enqueue("test", channel, 0, "T", address, payload)
    spooler.mark_sent(ok)
    spooler.mark_sent(ok)  # repeated call: no second event
    bad = spooler.enqueue("test", channel, 0, "T2", address, {**payload, "n": 2})
    spooler.mark_failed_permanent(bad, "[PERMANENT] rejected")
    items, total = inbox.list_notifications(conn, admin, category="delivery")
    assert total == 2
    assert {(i["event_type"], i["severity"]) for i in items} == {
        (f"delivery.{channel}.sent", "success"),
        (f"delivery.{channel}.failed", "error"),
    }
    assert inbox.count_unread(conn, admin) == 2
    assert address not in repr(items) and "private" not in repr(items)


@pytest.mark.usefixtures("frozen_window", "spooler")
def test_sent_events_are_grouped_per_channel_window(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    for _ in range(3):
        inbox.emit_delivery_sent(conn, "email")
    items, total = inbox.list_notifications(conn, admin)
    assert total == 1 and items[0]["event_count"] == 3 and "(3)" in items[0]["title"]


@pytest.mark.usefixtures("frozen_window", "spooler")
def test_grouped_delivery_after_read_becomes_unread_again(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    inbox.emit_delivery_sent(conn, "email")
    item = inbox.list_notifications(conn, admin)[0][0]
    seq_before = inbox.get_summary(conn, admin)["unread_event_seq"]
    assert inbox.mark_read(conn, admin, item["id"])
    assert inbox.count_unread(conn, admin) == 0  # admin has caught up

    # A further delivery folds into the same grouped row; it must surface as unread again so the
    # bell re-triggers instead of staying silently read.
    inbox.emit_delivery_sent(conn, "email")
    summary = inbox.get_summary(conn, admin)
    assert summary["unread"] == 1
    # The grouped row keeps its id, so latest_unread_id cannot change; the bell must instead
    # re-animate off a monotonic unread-activity sequence that does rise here.
    assert summary["latest_unread_id"] == item["id"]
    assert summary["unread_event_seq"] > seq_before
    assert inbox.list_notifications(conn, admin)[0][0]["event_count"] == 2
    again = inbox.list_notifications(conn, admin)[0][0]
    assert again["id"] == item["id"] and again["event_count"] == 2 and again["is_read"] is False


def test_permanent_failure_after_crash_recovery_notifies_once(db, spooler):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    qid = _enqueue(spooler)
    spooler.mark_failed_permanent(qid, "smtp rejected secret@example.com")
    spooler.mark_failed_permanent(qid, "again")
    items, total = inbox.list_notifications(conn, admin)
    assert total == 1 and items[0]["severity"] == "error" and items[0]["event_type"] == "delivery.email.failed"
    assert "secret@example.com" not in repr(items)


# ─── HTTP: report access, UI page, legacy redirect ──────────────────────────


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    with TemporaryDirectory(prefix="justup-notif-") as temp_dir:
        monkeypatch.setenv("JUSTUP_DATA_DIR", temp_dir)
        monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode("ascii"))
        monkeypatch.delenv("SECRET_KEYS", raising=False)
        monkeypatch.setattr(crypto, "_primary_key", None)
        from app.main import create_app

        app = create_app()
        conn = sqlite_db.connect(app.state.db_path)
        sqlite_db.init_schema(conn)
        tokens: dict[str, str] = {}
        for name, admin in (("boss", True), ("alice", False), ("bob", False)):
            uid = sqlite_db.create_user(conn, username=name, password_hash=hash_password("Passw0rd!x1"), is_admin=admin)
            token, expires, max_expires = new_token()
            sqlite_db.issue_token(
                conn, user_id=uid, token_hash=hash_token(token), expires_at=expires, max_expires_at=max_expires
            )
            tokens[name] = token
        tid = _target(conn)
        alice_id = sqlite_db.get_user_by_username(conn, "alice")["id"]
        sqlite_db.create_report_job(conn, "alicejob", tid, user_id=alice_id)
        sqlite_db.update_report_job(conn, "alicejob", status="completed", filename="a.pdf", completed=True)
        sqlite_db.close_connection(conn)
        c = TestClient(app)
        c.get("/ui/login")
        yield c, tokens


def _h(tokens, name):
    return {"Authorization": f"Bearer {tokens[name]}"}


def test_report_job_access_owner_and_admin_only(client):
    c, tokens = client
    assert c.get("/reports/jobs/alicejob", headers=_h(tokens, "alice")).status_code == 200
    assert c.get("/reports/jobs/alicejob", headers=_h(tokens, "boss")).status_code == 200  # admin sees all
    assert c.get("/reports/jobs/alicejob", headers=_h(tokens, "bob")).status_code == 404
    assert c.get("/reports/jobs/alicejob/download", headers=_h(tokens, "bob")).status_code == 404


def test_expired_report_download_is_gone(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    conn.execute("UPDATE report_jobs SET expires_at = ?", (utcnow() - timedelta(minutes=1),))
    conn.commit()
    sqlite_db.close_connection(conn)
    assert c.get("/reports/jobs/alicejob/download", headers=_h(tokens, "alice")).status_code == 410


def test_download_action_only_on_ready_report_notification(client):
    c, tokens = client
    items = c.get("/ui/notifications/items?category=reports", headers=_h(tokens, "alice")).json()["items"]
    actions = {i["event_type"]: i["action"] for i in items}
    assert "report.requested" not in actions
    assert actions["report.completed"]["type"] == "download"


def test_action_urls_are_only_internal_paths_or_https_release_pages(db):
    from urllib.parse import urlsplit

    from app.api.notifications import _action
    from app.services import release_check

    conn, _ = db
    admin = _user(conn, "root", admin=True)
    tid = _target(conn)
    hostile = ["javascript:alert(1)", "//evil.example/x", "https://evil.example/v1.0.0", "v1.0.0/../x", "v1.0.0\n"]
    items = [
        {"resource_type": "target", "resource_id": str(tid), "event_type": "x"},
        {"resource_type": "queue", "resource_id": "1", "event_type": "x"},
        {"resource_type": "x", "resource_id": "v1.2.3", "event_type": release_check.EVENT_TYPE},
        *({"resource_type": "x", "resource_id": h, "event_type": release_check.EVENT_TYPE} for h in hostile),
    ]
    urls = [a["url"] for i in items if (a := _action(conn, admin, i)) and "url" in a]
    assert len(urls) == 3  # hostile tags yield no action at all
    for url in urls:
        parts = urlsplit(url)
        assert (parts.scheme, parts.netloc) in {("", ""), ("https", "github.com")}, url
        assert parts.scheme or url.startswith("/ui/")


def test_summary_endpoint_is_private_and_scoped(client):
    c, tokens = client
    r = c.get("/ui/notifications/summary", headers=_h(tokens, "alice"))
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert r.json()["unread"] == 1  # completed
    assert c.get("/ui/notifications/summary", headers=_h(tokens, "bob")).json()["unread"] == 0
    assert c.get("/ui/notifications/summary").status_code == 401
    assert c.post("/ui/notifications/1/read", headers=_h(tokens, "bob")).status_code in (403, 404)


def test_notifications_page_renders_and_alerts_redirects(client):
    c, tokens = client
    c.cookies.set("token", tokens["boss"])
    page = c.get("/ui/notifications")
    assert page.status_code == 200 and "Notifications" in page.text
    mon = c.get("/ui/notifications?category=monitoring")
    assert mon.status_code == 200 and "alert-filters" in mon.text
    legacy = c.get("/ui/alerts?status=open", follow_redirects=False)
    assert legacy.status_code == 302 and legacy.headers["location"].startswith("/ui/notifications?category=monitoring")


def test_crash_recovered_item_yields_no_sent_event(db, spooler):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    qid = _enqueue(spooler)
    old = (utcnow() - timedelta(days=1)).isoformat()
    conn.execute("UPDATE notification_queue SET status='processing', updated_at=? WHERE id=?", (old, qid))
    conn.commit()
    assert [i.id for i in spooler.get_pending_items()] == [qid]  # recovery re-claims the stuck item
    assert inbox.list_notifications(conn, admin)[1] == 0  # recovery itself is not a delivery
    spooler.mark_sent(qid)
    assert inbox.list_notifications(conn, admin)[1] == 0  # silent on success


def test_backup_snapshot_keeps_notifications_and_read_state(db, tmp_path: Path):
    from app.utils import backup as backup_mod

    conn, path = db
    admin = _user(conn, "root", admin=True)
    inbox.notify_admin_password_changed(conn, user_id=admin["id"], username="root", event_key="a")
    inbox.notify_admin_password_changed(conn, user_id=admin["id"], username="root", event_key="b")
    inbox.mark_read(conn, admin, 1)
    conn.commit()
    snap = tmp_path / "snap"
    snap.mkdir()
    backup_mod.snapshot_sqlite_dir(path.parent, snap)  # online backup: includes uncheckpointed WAL data
    restored = sqlite_db.connect(snap / "n.db")
    try:
        sqlite_db.init_schema(restored)  # what the restarted application does after a restore
        assert inbox.count_unread(restored, admin) == 1
        assert inbox.list_notifications(restored, admin)[1] == 2
    finally:
        sqlite_db.close_connection(restored)


def test_admin_login_is_silent_but_required_password_change_notifies(client):
    c, _tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        admin = dict(sqlite_db.get_user_by_username(conn, "boss"))
        sqlite_db.update_user_password(
            conn,
            int(admin["id"]),
            str(admin["password_hash"]),
            must_change_password=True,
        )
    finally:
        sqlite_db.close_connection(conn)

    first_login = c.post(
        "/login",
        json=_support.login_payload("boss", "Passw0rd!x1"),
        headers={"Origin": "http://testserver", "X-CSRF-Token": _csrf(c)},
    )
    assert first_login.status_code == 200 and first_login.json()["must_change_password"] is True

    changed = c.post(
        "/me/complete-required-change",
        json={"new_password": "Admin-New-pass-2!"},
        headers={"Origin": "http://testserver", "X-CSRF-Token": _csrf(c)},
    )
    assert changed.status_code == 200

    second_login = c.post(
        "/login",
        json=_support.login_payload("boss", "Admin-New-pass-2!"),
        headers={"Origin": "http://testserver", "X-CSRF-Token": _csrf(c)},
    )
    assert second_login.status_code == 200

    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        items, total = inbox.list_notifications(conn, admin)
        assert total == 1
        assert items[0]["event_type"] == "security.admin_password.changed"
        assert items[0]["title"] == "Administrator password changed"
        login_events = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE event_type='security.login.success'"
        ).fetchone()[0]
        assert login_events == 0
    finally:
        sqlite_db.close_connection(conn)


def test_admin_reset_of_admin_password_creates_security_notification(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        admin = dict(sqlite_db.get_user_by_username(conn, "boss"))
    finally:
        sqlite_db.close_connection(conn)

    response = c.put(
        f"/users/{admin['id']}",
        json={
            "username": "boss",
            "is_admin": True,
            "can_close_alerts": True,
            "new_password": "Temporary-Admin-4!",
        },
        headers={**_h(tokens, "boss"), "X-CSRF-Token": _csrf(c)},
    )
    assert response.status_code == 200, response.text

    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        items, total = inbox.list_notifications(conn, admin)
        assert total == 1
        assert items[0]["event_type"] == "security.admin_password.reset"
        assert items[0]["title"] == "Administrator password reset"
        assert "boss" in items[0]["body"]
    finally:
        sqlite_db.close_connection(conn)


def test_regular_user_password_change_does_not_notify_admins(client):
    c, tokens = client
    response = c.post(
        "/me/password",
        json={"current_password": "Passw0rd!x1", "new_password": "Alice-New-pass-3!"},
        headers={**_h(tokens, "alice"), "X-CSRF-Token": _csrf(c)},
    )
    assert response.status_code == 200, response.text
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        password_events = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE event_type LIKE 'security.admin_password.%'"
        ).fetchone()[0]
        assert password_events == 0
    finally:
        sqlite_db.close_connection(conn)


def test_expired_report_status_is_gone_and_terminal_state_is_entered_once(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    conn.execute("UPDATE report_jobs SET expires_at = ?", (utcnow() - timedelta(minutes=1),))
    conn.commit()
    sqlite_db.update_report_job(conn, "alicejob", status="failed", error="late", completed=True)  # already completed
    row = conn.execute("SELECT status FROM report_jobs WHERE job_id='alicejob'").fetchone()
    sqlite_db.close_connection(conn)
    assert row["status"] == "completed"
    assert c.get("/reports/jobs/alicejob", headers=_h(tokens, "alice")).status_code == 410


def test_retries_are_silent_until_the_final_permanent_failure(db, spooler):
    from app.services.notifications.spooler import MAX_RETRIES

    conn, _ = db
    admin = _user(conn, "root", admin=True)
    qid = _enqueue(spooler)
    for _ in range(MAX_RETRIES):
        assert spooler.mark_retry(qid, "temporary") is True
        assert inbox.list_notifications(conn, admin)[1] == 0
    assert spooler.mark_retry(qid, "still failing") is False  # retries exhausted
    assert spooler.mark_retry(qid, "late duplicate") is False
    items, total = inbox.list_notifications(conn, admin)
    assert total == 1 and items[0]["event_type"] == "delivery.email.failed"


def test_quiesce_refuses_notification_writes_and_the_triggering_operation(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        attempts_before = conn.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0]
    finally:
        sqlite_db.close_connection(conn)
    assert sqlite_db.begin_quiesce(timeout=5) is True
    try:
        with pytest.raises(sqlite_db.DatabaseQuiescedError):
            sqlite_db.connect(c.app.state.db_path)
        # The CSRF token rotates after every validated POST, so fetch a fresh one per request.
        read = c.post("/ui/notifications/read-all", headers={**_h(tokens, "alice"), "X-CSRF-Token": _csrf(c)})
        login = c.post(
            "/login", json={"username": "alice", "password": "Passw0rd!x1"}, headers={"X-CSRF-Token": _csrf(c)}
        )
        assert read.status_code == 503 and login.status_code == 503  # existing contract: 503 + Retry-After
        assert read.headers["retry-after"] == "30"
    finally:
        sqlite_db.end_quiesce()
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        # The refused login must not have been recorded as an attempt either.
        assert conn.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == attempts_before
        assert (
            conn.execute("SELECT COUNT(*) FROM notifications WHERE event_type='security.login.success'").fetchone()[0]
            == 0
        )
    finally:
        sqlite_db.close_connection(conn)


def _csrf(c) -> str:
    c.get("/ui/login")
    return c.cookies.get("csrf_token")


# ─── Context rendering ──────────────────────────────────────────────────────


def _admin_page(c, tokens, category="all") -> str:
    c.cookies.set("token", tokens["boss"])
    return c.get(f"/ui/notifications?category={category}").text


def test_creation_events_name_the_object_and_the_actor(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    tid = _target(conn, "example.com")
    inbox.notify_target_created(conn, target_id=tid, name="example.com", actor=admin)
    inbox.notify_user_created(conn, user_id=77, username="newbie", actor=admin)
    items, _ = inbox.list_notifications(conn, admin)
    by_type = {i["event_type"]: i for i in items}
    assert by_type["activity.target.created"]["title"] == "Target created: example.com"
    assert by_type["activity.target.created"]["body"] == "Created by root"
    assert by_type["activity.user.created"]["title"] == "User created: newbie"
    assert by_type["activity.user.created"]["actor"] == "root"


def test_monitoring_report_and_delivery_events_carry_their_context(db, spooler):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    alice = _user(conn, "alice")
    tid = _target(conn, "T1")
    _alert(conn, tid)
    sqlite_db.create_report_job(conn, "jx", tid, user_id=alice["id"])
    spooler.mark_failed_permanent(_enqueue(spooler), "[PERMANENT] rejected")
    texts = {i["event_type"]: (i["title"], i["body"]) for i in inbox.list_notifications(conn, admin)[0]}
    assert texts["monitoring.alert.opened"] == ("Alert opened: T1", "Check: PING")
    assert texts["delivery.email.failed"][1].startswith("Channel: Email")
    assert inbox.list_notifications(conn, alice)[1] == 0  # a pending report job raises no inbox event


def test_deleted_target_keeps_its_name_and_offers_no_link(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    boss = dict(sqlite_db.get_user_by_username(conn, "boss"))
    tid = _target(conn, "Gone Host")
    inbox.notify_target_created(conn, target_id=tid, name="Gone Host", actor=boss)
    conn.execute("DELETE FROM targets WHERE id = ?", (tid,))
    conn.commit()
    sqlite_db.close_connection(conn)
    html = _admin_page(c, tokens, "activity")
    assert "Target created: Gone Host" in html
    assert f'href="/ui/targets/{tid}"' not in html
    assert "Target no longer exists" in html


def test_names_are_escaped_in_the_page(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    boss = dict(sqlite_db.get_user_by_username(conn, "boss"))
    tid = _target(conn, "<script>alert(1)</script>")
    inbox.notify_target_created(conn, target_id=tid, name="<script>alert(1)</script>", actor=boss)
    inbox.notify_user_created(conn, user_id=90, username='"><img src=x onerror=alert(2)>', actor=boss)
    sqlite_db.close_connection(conn)
    html = _admin_page(c, tokens, "activity")
    assert "<script>alert(1)" not in html and "<img src=x" not in html
    assert "&lt;script&gt;alert(1)" in html


def test_old_rows_without_context_render_without_none(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    conn.execute(
        "INSERT INTO notifications (event_type, category, severity, title, body, created_at, audience, "
        "idempotency_key) VALUES ('activity.target.created', 'activity', 'info', 'Target created', '', ?, "
        "'admins', 'legacy-1')",
        (utcnow(),),
    )
    conn.commit()
    sqlite_db.close_connection(conn)
    html = _admin_page(c, tokens, "activity")
    assert "Target created" in html and "None" not in html
    summary = c.get("/ui/notifications/summary", headers=_h(tokens, "boss")).json()
    assert all(i["body"] is not None and i["title"] for i in summary["items"])


def test_unread_text_is_visually_hidden_in_the_page_list(client):
    c, tokens = client
    html = _admin_page(c, tokens, "reports")  # admin has no reports; use a visible event instead
    conn = sqlite_db.connect(c.app.state.db_path)
    inbox.notify_user_created(
        conn, user_id=91, username="zed", actor=dict(sqlite_db.get_user_by_username(conn, "boss"))
    )
    sqlite_db.close_connection(conn)
    html = _admin_page(c, tokens, "activity")
    assert '<span class="visually-hidden">Unread: </span>' in html
    assert "ju-unread-dot" in html


def test_cli_admin_password_reset_notifies_admins_without_secret(db, tmp_path: Path, monkeypatch, capsys):
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    conn, path = db
    admin = _user(conn, "root", admin=True)
    _user(conn, "alice")
    conn.commit()
    cli_path = Path(__file__).resolve().parents[1] / "app" / "justup-cli"
    loader = SourceFileLoader("justup_cli_under_test", str(cli_path))
    cli = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(cli)
    monkeypatch.setattr(cli, "DB_PATH", path)
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path)

    assert cli.reset_password("alice") == 0  # regular user: no security event
    assert cli.reset_password("admin") == 0
    new_password = next(ln.split(": ", 1)[1] for ln in capsys.readouterr().out.splitlines() if "New password" in ln)

    items, total = inbox.list_notifications(conn, admin)
    assert total == 1
    assert items[0]["event_type"] == "security.admin_password.reset"
    assert "root" in items[0]["body"] and "host CLI (justup-cli)" in items[0]["body"]
    assert new_password not in items[0]["body"] + items[0]["title"]


def _queue_row(path: Path, qid: int):
    conn = sqlite_db.connect(path)
    try:
        return conn.execute(
            "SELECT status, retry_count, payload FROM notification_queue WHERE id = ?", (qid,)
        ).fetchone()
    finally:
        sqlite_db.close_connection(conn)


def test_queued_email_is_sent_by_the_worker_and_carries_no_smtp_secret(db, spooler):
    _, path = db
    qid = spooler.enqueue(
        "alert",
        "email",
        1,
        "R",
        "rcpt@example.com",
        {"subject": "s", "text_body": "t", "html_body": "<p>h</p>"},
        immediate=True,
    )
    sent: list[tuple] = []

    def send_email(to, subject, text, html):
        sent.append((to, subject, text, html))
        return True

    assert spooler.process_queue_sync(send_email=send_email) == (1, 1)
    assert sent == [("rcpt@example.com", "s", "t", "<p>h</p>")]
    status, _, payload = _queue_row(path, qid)
    assert status == "sent"
    assert "password" not in payload.lower()


def test_email_smtp_failure_is_retried_and_signal_path_is_untouched(db, spooler):
    _, path = db
    mail_id = spooler.enqueue(
        "alert", "email", 1, "R", "rcpt@example.com", {"subject": "s", "text_body": "t"}, immediate=True
    )
    sig_id = spooler.enqueue(
        "alert", "signal", 2, "S", "+4915112345678", {"message": "m", "sender": "+4930000000"}, immediate=True
    )
    signal_calls: list[tuple] = []

    def send_signal(phone, message, sender):
        signal_calls.append((phone, message, sender))
        return True

    def send_email(*_args):
        raise OSError("smtp down")

    processed, succeeded = spooler.process_queue_sync(send_signal=send_signal, send_email=send_email)
    assert (processed, succeeded) == (2, 1)
    assert signal_calls == [("+4915112345678", "m", "+4930000000")]
    assert _queue_row(path, sig_id)[0] == "sent"
    status, retries, _ = _queue_row(path, mail_id)
    assert status == "pending" and retries == 1


# ─── SLA threshold in alert mails ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("actual", "sla_enabled"),
    [(99.89, True), (99.9, True), (99.91, True), (99.5, False)],
    ids=["below", "equal", "above", "sla-disabled"],
)
def test_alert_mail_uses_per_target_sla_threshold(db, actual, sla_enabled):
    from app.services.notifications.dispatcher import AlertPayload, NotificationDispatcher

    conn, _ = db
    tid = _target(conn)
    conn.execute(
        "UPDATE targets SET sla_enabled = ?, sla_availability_pct = 99.9 WHERE id = ?", (int(sla_enabled), tid)
    )
    conn.execute(
        "INSERT INTO target_status (target_id, uptime_percent, updated_at) VALUES (?, ?, ?)", (tid, actual, utcnow())
    )
    conn.commit()
    alert = AlertPayload("a1", tid, "T1", "PING", "open", utcnow())

    _, html = NotificationDispatcher(conn)._render_email_content(alert)  # noqa: SLF001 - render path is the contract

    if sla_enabled:
        assert "99.90%" in html and f"{actual:.2f}%" in html
    else:
        assert "99.90%" not in html


# ─── Certificate expiry ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("days_left", "expected_title"),
    [(8, None), (7, "Certificate warning"), (3, "Certificate warning"), (0, "Certificate warning")],
)
def test_certificate_expiry_threshold_creates_inbox_warning(db, days_left, expected_title):
    import asyncio
    from contextlib import contextmanager

    from app.monitor.scheduler import MonitorScheduler, TargetRuntime

    conn, _ = db
    admin = _user(conn, "root", admin=True)
    tid = _target(conn)

    sched = MonitorScheduler.__new__(MonitorScheduler)
    # Thread-call epoch state normally set by __init__.
    MonitorScheduler._init_thread_call_state(sched)  # noqa: SLF001
    sched._rt = {tid: TargetRuntime(next_due=utcnow())}  # noqa: SLF001

    @contextmanager
    def _conn():
        yield conn

    sched._db_conn = _conn  # noqa: SLF001

    asyncio.run(sched._maybe_cert_alert(target_id=tid, target_name="T1", days_left=days_left, cert_host="h"))  # noqa: SLF001

    items, _ = inbox.list_notifications(conn, admin)
    if expected_title is None:
        assert items == []
        assert conn.execute("SELECT COUNT(*) FROM alert_dispatch_outbox").fetchone()[0] == 0
        return
    assert [i["event_type"] for i in items] == ["monitoring.certificate.warning"]
    assert items[0]["title"].startswith(expected_title)
    assert items[0]["severity"] == "warning"
    # Delivery is owned by the durable outbox: exactly one pending open event, no direct dispatch.
    outbox = conn.execute("SELECT event_type, status FROM alert_dispatch_outbox").fetchall()
    assert [tuple(r) for r in outbox] == [("open", "pending")]


# ─── Per-user dismissal ─────────────────────────────────────────────────────


def _admin_event(conn, admin: dict, user_id: int = 500, name: str = "newbie") -> int:
    inbox.notify_user_created(conn, user_id=user_id, username=name, actor=admin)
    return int(
        conn.execute(
            "SELECT id FROM notifications WHERE idempotency_key = ?", (f"activity.user.created:{user_id}",)
        ).fetchone()[0]
    )


def test_dismissal_hides_a_notification_for_that_user_only(db):
    conn, _ = db
    first, second = _user(conn, "root", admin=True), _user(conn, "root2", admin=True)
    nid = _admin_event(conn, first)
    assert inbox.dismiss(conn, first, nid) is True
    assert inbox.list_notifications(conn, first) == ([], 0)
    assert inbox.count_unread(conn, first) == 0
    assert inbox.get_summary(conn, first)["items"] == []
    assert inbox.get_notification(conn, first, nid) is None
    assert [i["id"] for i in inbox.list_notifications(conn, second)[0]] == [nid]  # other admins keep it
    assert inbox.count_unread(conn, second) == 1


def test_dismissal_is_idempotent_and_stored_once(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    nid = _admin_event(conn, admin)
    assert inbox.dismiss(conn, admin, nid) is True
    assert inbox.dismiss(conn, admin, nid) is True
    assert conn.execute("SELECT COUNT(*) FROM notification_dismissals").fetchone()[0] == 1
    assert inbox.mark_read(conn, admin, nid) is False  # a dismissed row is gone for this user


def test_dismissal_refuses_rows_the_user_may_not_see(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    alice, bob = _user(conn, "alice"), _user(conn, "bob")
    tid = _target(conn)
    sqlite_db.create_report_job(conn, "private", tid, user_id=alice["id"])
    sqlite_db.update_report_job(conn, "private", status="completed", filename="f.pdf", completed=True)
    alice_item = inbox.list_notifications(conn, alice)[0][0]["id"]
    admin_only = _admin_event(conn, admin)
    assert inbox.dismiss(conn, bob, alice_item) is False  # foreign private row
    assert inbox.dismiss(conn, admin, alice_item) is False  # admins do not see private rows either
    assert inbox.dismiss(conn, alice, admin_only) is False  # regular user vs admin audience
    assert inbox.dismiss(conn, admin, 99999) is False
    assert conn.execute("SELECT COUNT(*) FROM notification_dismissals").fetchone()[0] == 0
    assert inbox.list_notifications(conn, alice)[1] == 1


@pytest.mark.usefixtures("frozen_window", "spooler")
def test_new_grouped_delivery_resurfaces_after_dismissal(db):
    conn, _ = db
    admin = _user(conn, "root", admin=True)
    inbox.emit_delivery_sent(conn, "email")
    item = inbox.list_notifications(conn, admin)[0][0]
    assert inbox.dismiss(conn, admin, item["id"]) is True
    assert inbox.list_notifications(conn, admin)[1] == 0
    inbox.emit_delivery_sent(conn, "email")  # same window: the grouped row is reused
    again = inbox.list_notifications(conn, admin)[0]
    assert [i["id"] for i in again] == [item["id"]] and again[0]["is_read"] is False


def test_dismissals_are_removed_with_the_notification_and_the_user(db):
    conn, _ = db
    first, second = _user(conn, "root", admin=True), _user(conn, "root2", admin=True)
    gone, kept = _admin_event(conn, first, 501, "a"), _admin_event(conn, first, 502, "b")
    for user in (first, second):
        inbox.dismiss(conn, user, gone)
    inbox.dismiss(conn, second, kept)
    conn.execute("DELETE FROM notifications WHERE id = ?", (gone,))
    conn.execute("DELETE FROM users WHERE id = ?", (second["id"],))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM notification_dismissals").fetchone()[0] == 0


def _bearer_with_csrf(c, tokens, name: str) -> dict[str, str]:
    # The CSRF token rotates after each validated POST, so every request needs a fresh one.
    return {**_h(tokens, name), "X-CSRF-Token": _csrf(c)}


def _boss_event(c) -> int:
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        boss = dict(sqlite_db.get_user_by_username(conn, "boss"))
        return _admin_event(conn, boss, 600, "dismiss-me")
    finally:
        sqlite_db.close_connection(conn)


def test_dismiss_endpoint_hides_the_row_for_the_caller_and_is_private(client):
    c, tokens = client
    nid = _boss_event(c)
    r = c.post(f"/ui/notifications/{nid}/dismiss", headers=_bearer_with_csrf(c, tokens, "boss"))
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert r.json()["id"] == nid
    items = c.get("/ui/notifications/items", headers=_h(tokens, "boss")).json()
    assert nid not in {i["id"] for i in items["items"]}
    summary = c.get("/ui/notifications/summary", headers=_h(tokens, "boss")).json()
    assert nid not in {i["id"] for i in summary["items"]}
    again = c.post(f"/ui/notifications/{nid}/dismiss", headers=_bearer_with_csrf(c, tokens, "boss"))
    assert again.status_code == 200  # idempotent


def test_dismiss_endpoint_does_not_hide_the_row_for_other_users(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    uid = sqlite_db.create_user(conn, username="boss2", password_hash=hash_password("Passw0rd!x1"), is_admin=True)
    token, expires, max_expires = new_token()
    sqlite_db.issue_token(
        conn, user_id=uid, token_hash=hash_token(token), expires_at=expires, max_expires_at=max_expires
    )
    sqlite_db.close_connection(conn)
    tokens["boss2"] = token
    nid = _boss_event(c)
    assert c.post(f"/ui/notifications/{nid}/dismiss", headers=_bearer_with_csrf(c, tokens, "boss")).status_code == 200
    seen = c.get("/ui/notifications/items", headers=_h(tokens, "boss2")).json()["items"]
    assert nid in {i["id"] for i in seen}


def test_dismiss_endpoint_requires_csrf_and_authentication(client):
    c, tokens = client
    nid = _boss_event(c)
    url = f"/ui/notifications/{nid}/dismiss"
    assert c.post(url, headers=_h(tokens, "boss")).status_code == 403  # no CSRF header
    forged = {**_h(tokens, "boss"), "X-CSRF-Token": "forged"}
    assert c.post(url, headers=forged).status_code == 403
    cross_origin = {**_bearer_with_csrf(c, tokens, "boss"), "Origin": "https://evil.example"}
    assert c.post(url, headers=cross_origin).status_code == 403
    assert c.post(url, headers={"X-CSRF-Token": _csrf(c)}).status_code == 401  # CSRF alone is no login
    still = c.get("/ui/notifications/items", headers=_h(tokens, "boss")).json()["items"]
    assert nid in {i["id"] for i in still}  # none of the rejected requests dismissed anything


def test_dismiss_endpoint_treats_foreign_and_unknown_ids_as_missing(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    alice_item = inbox.list_notifications(conn, dict(sqlite_db.get_user_by_username(conn, "alice")))[0][0]["id"]
    sqlite_db.close_connection(conn)
    for name, nid in (("bob", alice_item), ("boss", alice_item), ("boss", 99999), ("boss", 0)):
        r = c.post(f"/ui/notifications/{nid}/dismiss", headers=_bearer_with_csrf(c, tokens, name))
        assert r.status_code == 404, (name, nid)
    summary = c.get("/ui/notifications/summary", headers=_h(tokens, "alice")).json()
    assert alice_item in {i["id"] for i in summary["items"]}


def test_linked_notification_rows_render_as_real_anchors(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    try:
        boss = dict(sqlite_db.get_user_by_username(conn, "boss"))
        tid = _target(conn, "anchor.example.com")
        inbox.notify_target_created(conn, target_id=tid, name="anchor.example.com", actor=boss)
    finally:
        sqlite_db.close_connection(conn)
    html = _admin_page(c, tokens, "activity")
    rows = re.findall(r'<a class="ju-notif-swipe-content[^>]*>', html)
    assert rows, "a row with a target must render as <a href>"
    assert all(f' href="/ui/targets/{tid}"' in tag and 'role="link"' not in tag for tag in rows)
    assert 'role="link"' not in html and "data-href" not in html


def test_page_renders_swipe_markup_and_drops_dismissed_rows(client):
    c, tokens = client
    nid = _boss_event(c)
    html = _admin_page(c, tokens, "activity")
    assert 'class="list-group-item ju-notif-item ju-notif-swipe-item' in html
    assert 'class="ju-notif-swipe-content is-actionable" role="button" tabindex="0" data-action="read"' in html
    assert "Mark read" not in html and "Open target" not in html and "np-mark" not in html
    assert f'class="ju-notif-dismiss-button" data-notification-id="{nid}"' in html
    assert 'aria-label="Delete notification: User created: dismiss-me"' in html
    assert c.post(f"/ui/notifications/{nid}/dismiss", headers=_bearer_with_csrf(c, tokens, "boss")).status_code == 200
    assert "dismiss-me" not in _admin_page(c, tokens, "activity")


# ─── Frontend contract (route, template, JS, CSS) ───────────────────────────

_ROOT = Path(__file__).resolve().parents[1]


def test_dismiss_contract_is_consistent_across_route_template_js_and_css():
    import re

    from app.api import notifications as notifications_api

    js = (_ROOT / "app/static/js/notifications.js").read_text(encoding="utf-8")
    page_js = (_ROOT / "app/static/js/notifications-page.js").read_text(encoding="utf-8")
    template = (_ROOT / "app/templates/notifications.html").read_text(encoding="utf-8")
    css = (_ROOT / "app/static/css/notifications.css").read_text(encoding="utf-8")

    routes = {(m, r.path) for r in notifications_api.router.routes for m in getattr(r, "methods", ())}
    assert ("POST", "/ui/notifications/{notification_id}/dismiss") in routes
    for source in (js, page_js):
        assert re.search(r"'/ui/notifications/' \+ encodeURIComponent\(.+\) \+ '/dismiss'", source)
    assert "dismiss.dataset.notificationId" in page_js and "dismiss.dataset.notificationId" in js
    for cls in ("ju-notif-swipe-item", "ju-notif-swipe-content", "ju-notif-dismiss-action", "ju-notif-dismiss-button"):
        assert cls in template, cls
        assert f".{cls}" in css, cls
    assert "data-notification-id" in template
    assert "is-dismiss-revealed" in js and ".is-dismiss-revealed" in css
    assert "notifications.js" in (_ROOT / "app/templates/base.html").read_text(encoding="utf-8")


# ─── Uptime fragment: color follows the target's SLA ────────────────────────
def _uptime_fragment(client, tokens, *, uptime: float, sla_enabled: bool, sla_pct: float | None) -> str:
    c = client
    conn = sqlite_db.connect(c.app.state.db_path)
    tid = _target(conn, name=f"U{uptime}-{sla_enabled}-{sla_pct}")
    conn.execute(
        "UPDATE targets SET sla_enabled = ?, sla_availability_pct = ? WHERE id = ?",
        (int(sla_enabled), sla_pct, tid),
    )
    conn.execute(
        "INSERT INTO target_status (target_id, uptime_percent, updated_at) VALUES (?, ?, ?)",
        (tid, uptime, utcnow()),
    )
    conn.commit()
    sqlite_db.close_connection(conn)
    response = c.get(f"/ui/fragments/uptime/{tid}", headers=_h(tokens, "boss"))
    assert response.status_code == 200
    return response.text


@pytest.mark.parametrize(
    ("uptime", "sla_enabled", "sla_pct", "css", "cue"),
    [
        (99.5, True, 99.9, "uptime-bad", "critical"),  # no warn band under an SLA
        (99.95, True, 99.9, "uptime-ok", None),
        (96.0, True, 95.0, "uptime-ok", None),  # fixed limits would say yellow
        (99.5, False, 99.9, "uptime-ok", None),  # SLA disabled: stored goal is ignored
        (99.5, True, None, "uptime-ok", None),  # no goal: fallback to 99/95
        (96.0, False, None, "uptime-warn", "warning"),
        (90.0, False, None, "uptime-bad", "critical"),
    ],
)
def test_uptime_fragment_color_follows_sla_goal(client, uptime, sla_enabled, sla_pct, css, cue):
    c, tokens = client
    html = _uptime_fragment(c, tokens, uptime=uptime, sla_enabled=sla_enabled, sla_pct=sla_pct)
    assert css in html
    if cue:
        assert f"visually-hidden'> ({cue})" in html  # state is not conveyed by color alone
    else:
        assert "visually-hidden" not in html


# ─── Report download: attachment headers on the browser-navigation route ────
def _ready_pdf(monkeypatch, tmp_path):
    pdf = tmp_path / "alicejob.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr("app.api.reports.get_pdf_path", lambda _job_id: pdf)
    return pdf


def test_ui_report_download_is_forced_attachment(client, monkeypatch, tmp_path):
    c, tokens = client
    _ready_pdf(monkeypatch, tmp_path)
    r = c.get("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "alice"))
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert r.headers["content-type"] == "application/pdf"
    disposition = r.headers["content-disposition"]
    assert disposition.startswith("attachment;") and 'filename="a.pdf"' in disposition
    assert "filename*=UTF-8''a.pdf" in disposition
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-store"


def test_ui_report_download_head_matches_get_status(client, monkeypatch, tmp_path):
    c, tokens = client
    _ready_pdf(monkeypatch, tmp_path)
    assert c.head("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "alice")).status_code == 200
    assert c.head("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "bob")).status_code == 404


def test_ui_report_download_foreign_job_and_missing_file(client, monkeypatch, tmp_path):
    c, tokens = client
    _ready_pdf(monkeypatch, tmp_path)
    assert c.get("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "bob")).status_code == 404
    assert c.get("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "boss")).status_code == 200
    monkeypatch.setattr("app.api.reports.get_pdf_path", lambda _job_id: tmp_path / "missing.pdf")
    assert c.get("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "alice")).status_code == 404


def test_ui_report_download_requires_authentication(client, monkeypatch, tmp_path):
    c, _tokens = client
    _ready_pdf(monkeypatch, tmp_path)
    r = c.get("/ui/reports/jobs/alicejob/download", follow_redirects=False)
    assert r.status_code in (302, 401)
    assert "application/pdf" not in r.headers.get("content-type", "")


def test_ui_report_download_not_ready_and_expired(client, monkeypatch, tmp_path):
    c, tokens = client
    _ready_pdf(monkeypatch, tmp_path)
    conn = sqlite_db.connect(c.app.state.db_path)
    conn.execute("UPDATE report_jobs SET expires_at = ?", (utcnow() - timedelta(minutes=1),))
    conn.commit()
    assert c.get("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "alice")).status_code == 410
    conn.execute("UPDATE report_jobs SET status = 'pending', expires_at = NULL")
    conn.commit()
    sqlite_db.close_connection(conn)
    assert c.get("/ui/reports/jobs/alicejob/download", headers=_h(tokens, "alice")).status_code == 400


# ─── Ready PDF: notification text, scoping and attachment link ───────────────
def test_ready_pdf_notification_is_short_scoped_and_carries_the_attachment_url(client):
    c, tokens = client
    own = c.get("/ui/notifications/items?category=reports", headers=_h(tokens, "alice")).json()["items"]
    ready = [i for i in own if i["event_type"] == "report.completed"]
    assert len(ready) == 1
    assert (ready[0]["title"], ready[0]["body"], ready[0]["severity"]) == ("PDF ready", "a.pdf", "success")
    assert ready[0]["action"]["url"] == "/ui/reports/jobs/alicejob/download"
    for other in ("bob", "boss"):  # private to the requester, admins included
        seen = c.get("/ui/notifications/items", headers=_h(tokens, other)).json()
        assert seen["items"] == [] and seen["unread"] == 0
        assert c.get("/ui/notifications/summary", headers=_h(tokens, other)).json()["unread"] == 0


def test_ready_pdf_row_is_a_real_download_anchor_only_for_the_requester(client):
    c, tokens = client
    page = c.get("/ui/notifications?category=reports", headers=_h(tokens, "alice")).text
    assert 'href="/ui/reports/jobs/alicejob/download" download' in page
    assert 'data-action="download"' in page and '<a class="ju-notif-swipe-content' in page
    assert "alicejob" not in c.get("/ui/notifications?category=reports", headers=_h(tokens, "bob")).text


def test_ready_pdf_notification_turns_into_expired_state_with_the_report(client):
    c, tokens = client
    conn = sqlite_db.connect(c.app.state.db_path)
    conn.execute("UPDATE report_jobs SET expires_at = ?", (utcnow() - timedelta(minutes=1),))
    conn.commit()
    sqlite_db.close_connection(conn)
    item = c.get("/ui/notifications/items?category=reports", headers=_h(tokens, "alice")).json()["items"][0]
    assert item["action"] == {"type": "unavailable", "label": "Report expired"}
    page = c.get("/ui/notifications?category=reports", headers=_h(tokens, "alice")).text
    assert "/download" not in page and "Report expired" in page
    # The status is plain text on its own line after the description: no link, shared body container.
    status = re.search(r'<span class="ju-notif-unavailable">.*?</span>\s*</div>', page, re.DOTALL)
    assert status and "Report expired" in status.group(0) and "<a " not in status.group(0)
    assert page.index('class="ju-notif-context"') < page.index('class="ju-notif-unavailable"')


def test_failed_report_notification_is_short_private_and_links_to_the_target(db):
    conn, _ = db
    alice, bob = _user(conn, "alice"), _user(conn, "bob")
    tid = _target(conn)
    sqlite_db.create_report_job(conn, "bad", tid, user_id=alice["id"])
    sqlite_db.update_report_job(conn, "bad", status="failed", error="boom", completed=True)
    [item] = inbox.list_notifications(conn, alice)[0]
    assert (item["title"], item["severity"], item["category"]) == ("PDF failed", "error", "reports")
    assert "boom" not in repr(item)
    assert inbox.list_notifications(conn, bob)[1] == 0


def _incident_rows(conn):
    sql = "SELECT id, event_type FROM notifications WHERE event_type LIKE 'incident.%' ORDER BY id"
    return conn.execute(sql).fetchall()


def test_open_incident_row_survives_inbox_retention(db):
    from app.db.retention import run_retention

    conn, _ = db
    old = utcnow() - timedelta(days=400)
    nid = inbox.report_incident(conn, "smtp", title="down", body="b", now=old)
    assert nid is not None
    run_retention(conn)
    assert inbox.get_incident(conn, "smtp")["notification_id"] == nid
    assert [r["id"] for r in _incident_rows(conn)] == [nid]
    inbox.resolve_incident(conn, "smtp", title="up", body="b")
    run_retention(conn)  # the closed incident row is now ordinary history and ages out
    assert [r["event_type"] for r in _incident_rows(conn)] == ["incident.smtp.recovered"]


def test_missing_incident_row_is_recreated_on_refresh(db):
    conn, _ = db
    t0 = utcnow() - timedelta(hours=2)
    nid = inbox.report_incident(conn, "smtp", title="down", body="b", now=t0)
    conn.execute("DELETE FROM notifications WHERE id = ?", (nid,))
    conn.commit()
    assert inbox.report_incident(conn, "smtp", title="still down", body="b2") is None
    new_id = inbox.get_incident(conn, "smtp")["notification_id"]
    assert new_id != nid
    assert [r["id"] for r in _incident_rows(conn)] == [new_id]


def test_failed_recovery_insert_keeps_incident_state_and_repeat_is_idempotent(db):
    conn, _ = db
    nid = inbox.report_incident(conn, "smtp", title="down", body="b")
    with mock.patch.object(inbox, "emit", return_value=None):
        assert inbox.resolve_incident(conn, "smtp", title="up", body="b") is None
    assert inbox.get_incident(conn, "smtp") is not None  # recovery can still be delivered
    first = inbox.resolve_incident(conn, "smtp", title="up", body="b")
    assert first is not None and inbox.get_incident(conn, "smtp") is None
    assert inbox.resolve_incident(conn, "smtp", title="up", body="b") is None
    assert [r["event_type"] for r in _incident_rows(conn)].count("incident.smtp.recovered") == 1
    assert nid is not None
