import threading

import pytest

from verilays.worker import run_once
from tests.test_webhook import WebhookServer
from tests.test_worker import SECOND, book_tool, late_deadline, only_row


@pytest.fixture
def cloud(monkeypatch):
    server = WebhookServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    monkeypatch.setenv("VERILAYS_CLOUD_URL", f"http://{host}:{port}/hook")
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def webhook(monkeypatch):
    server = WebhookServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    monkeypatch.setenv("VERILAYS_WEBHOOK_URL", f"http://{host}:{port}/hook")
    yield server
    server.shutdown()
    server.server_close()


def test_verified_is_posted_once_with_no_params_or_result(bookings, cloud):
    book_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    run_once(now=deadline - 20 * SECOND)

    [body] = cloud.received
    assert body["status"] == "verified"
    assert body["tool_name"] == "create_booking"
    assert body["action_id"] == str(only_row(bookings)["action_id"])
    assert body["evidence"] == {"key": {"id": 1}}
    assert "params" not in body
    assert "result" not in body
    assert "text" not in body
    assert body["run_id"] is None
    assert body["span_id"] is None
    assert body["created_at"]
    assert body["checked_at"]
    assert only_row(bookings)["cloud_sent"]


def test_mismatch_is_posted_only_after_the_late_deadline(bookings, cloud):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET room = 9")
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline - 30 * SECOND)
    assert only_row(bookings)["status"] == "mismatch"
    assert cloud.received == []

    run_once(now=deadline)
    assert cloud.received == []  # the late window could still see the write corrected

    run_once(now=late)
    run_once(now=late + SECOND)

    assert cloud.statuses() == ["mismatch"]
    assert cloud.received[0]["evidence"]["diff"] == {"room": {"expected": 4, "got": "9"}}


def test_with_both_urls_the_webhook_gets_only_failures_and_the_cloud_everything(bookings, cloud, webhook):
    book_tool()(room=4, start_time="10:00")
    book_tool(writes=False)(room=5, start_time="10:00")
    rows = bookings.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()
    deadline = rows[0]["deadline_at"]
    late = max(late_deadline(row) for row in rows)

    run_once(now=deadline - 30 * SECOND)
    assert cloud.statuses() == ["verified"]
    assert webhook.received == []

    run_once(now=late)
    run_once(now=late + SECOND)

    assert cloud.statuses() == ["verified", "missing"]
    assert webhook.statuses() == ["missing"]
    rows = bookings.execute("SELECT notified, cloud_sent FROM verilays_actions ORDER BY created_at").fetchall()
    assert [(row["notified"], row["cloud_sent"]) for row in rows] == [(False, True), (True, True)]


def test_down_cloud_finishes_the_pass_and_sends_on_the_next_pass(bookings, cloud):
    book_tool()(room=4, start_time="10:00")
    book_tool()(room=5, start_time="10:00")
    deadline = bookings.execute("SELECT min(deadline_at) AS d FROM verilays_actions").fetchone()["d"]
    cloud.answer = 500

    run_once(now=deadline - 30 * SECOND)

    # The checks still ran; only the first send was tried.
    statuses = [r["status"] for r in bookings.execute("SELECT status FROM verilays_actions")]
    assert statuses == ["verified", "verified"]
    assert len(cloud.received) == 1
    assert not any(r["cloud_sent"] for r in bookings.execute("SELECT cloud_sent FROM verilays_actions"))

    cloud.answer = 200
    cloud.received.clear()
    run_once(now=deadline - 20 * SECOND)
    run_once(now=deadline - 10 * SECOND)

    assert cloud.statuses() == ["verified", "verified"]
    assert all(r["cloud_sent"] for r in bookings.execute("SELECT cloud_sent FROM verilays_actions"))


def test_verified_then_ambiguous_is_a_second_event(bookings, cloud):
    book_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    assert cloud.statuses() == ["verified"]

    bookings.execute("UPDATE bookings SET room = 9")
    run_once(now=deadline - 20 * SECOND)
    run_once(now=deadline - 10 * SECOND)

    assert only_row(bookings)["status"] == "ambiguous"
    assert cloud.statuses() == ["verified", "ambiguous"]
    assert only_row(bookings)["cloud_sent"]


def test_without_a_cloud_url_nothing_is_marked_cloud_sent(bookings, monkeypatch):
    monkeypatch.delenv("VERILAYS_CLOUD_URL", raising=False)
    book_tool()(room=4, start_time="10:00")

    run_once(now=only_row(bookings)["deadline_at"] - SECOND)

    row = only_row(bookings)
    assert row["status"] == "verified"
    assert not row["cloud_sent"]
