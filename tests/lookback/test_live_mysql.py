"""`verilays lookback` reading the records live from MySQL (the test database on localhost:55306)."""
import pymysql
import pytest

from tests.conftest import MYSQL_DSN, mysql_conn
from tests.lookback.test_live import ACTIONS, SETUP, CountingLimiter, booking_calls, statuses
from verilays.lookback import Action, load_actions, read_setup
from verilays.lookback.live import read_live
from verilays.lookback.systems.mysql import _connection

MYSQL_SETUP = SETUP.replace("system: postgres", "system: mysql")


@pytest.fixture
def table(monkeypatch):
    """lookback_bookings: booking 1 as booked, 2 moved after the call, 3 never written."""
    try:
        conn = mysql_conn()
    except pymysql.err.OperationalError:
        pytest.skip(f"no MySQL at {MYSQL_DSN} (docker compose up -d mysql)")
    monkeypatch.setenv("VERILAYS_MYSQL", MYSQL_DSN)
    with conn.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS lookback_bookings")
        cursor.execute("CREATE TABLE lookback_bookings (id INT, start_time DATETIME, email VARCHAR(100),"
                       " updated_at DATETIME)")
        cursor.execute("INSERT INTO lookback_bookings VALUES"
                       " (1, '2026-11-03 10:00:00', 'dana@example.com', '2026-11-02 10:00:30'),"
                       " (2, '2026-11-03 13:00:00', 'omer@example.com', '2026-11-05 08:00:00')")
    yield conn
    with conn.cursor() as cursor:
        cursor.execute("DROP TABLE lookback_bookings")
    conn.close()


def insert(conn, rows):
    with conn.cursor() as cursor:
        cursor.executemany("INSERT INTO lookback_bookings VALUES (%s, '2026-11-03 10:00:00', 'dana@example.com', NULL)",
                           rows)


def test_a_moved_and_a_missing_booking_read_live_from_mysql(table, tmp_path):
    (tmp_path / "actions.csv").write_text(ACTIONS)
    actions = load_actions(str(tmp_path / "actions.csv"))
    setups = read_setup(MYSQL_SETUP)

    records, skipped = read_live(actions, setups, CountingLimiter())

    assert statuses(actions, setups, records, skipped) == {
        "call-1": ("verified", ""),
        "call-2": ("ambiguous", "changed later"),
        "call-3": ("missing", "not found now: may have been deleted since"),
    }


def test_a_thousand_calls_of_one_tool_send_one_query(table):
    insert(table, [(n,) for n in range(3, 1001)])
    limiter = CountingLimiter()

    records, skipped = read_live(booking_calls(1000), read_setup(MYSQL_SETUP), limiter)

    assert limiter.queries == 1
    assert len(records["create_booking"]) == 1000
    assert skipped == {}


def test_a_row_found_both_by_id_and_by_fields_is_read_once_and_a_double_row_stays_two(table):
    setups = read_setup(MYSQL_SETUP.replace("last_changed: updated_at", "find_by_fields: true"))
    by_id = booking_calls(1)[0]
    by_fields = Action(**{**by_id.__dict__, "call_id": "call-9", "result": {}})

    records, _ = read_live([by_id, by_fields], setups, CountingLimiter())
    assert [row["id"] for row in records["create_booking"]] == [1]

    insert(table, [(1,)])  # the same booking written twice
    records, _ = read_live([by_id, by_fields], setups, CountingLimiter())
    assert [row["id"] for row in records["create_booking"]] == [1, 1]


def test_a_call_without_an_id_is_found_by_its_fields(table):
    setups = read_setup(MYSQL_SETUP.replace("last_changed: updated_at", "find_by_fields: true"))
    by_fields = Action(**{**booking_calls(1)[0].__dict__, "result": {}})

    records, _ = read_live([by_fields], setups, CountingLimiter())

    assert [row["id"] for row in records["create_booking"]] == [1]


def test_the_connection_refuses_writes(table):
    conn = _connection(None, {})

    with pytest.raises(pymysql.err.OperationalError):
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM lookback_bookings")
    conn.close()


def test_an_unknown_table_skips_the_tool(table):
    setups = read_setup(MYSQL_SETUP.replace("lookback_bookings", "no_such_table"))

    records, skipped = read_live(booking_calls(1), setups, CountingLimiter())

    assert records == {}
    assert set(skipped) == {"create_booking"}


def test_url_env_reads_the_database_from_the_agents_own_variable(table, monkeypatch):
    monkeypatch.delenv("VERILAYS_MYSQL")
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)
    setups = read_setup(MYSQL_SETUP.replace("    table:", "    url_env: DATABASE_URL\n    table:"))

    records, skipped = read_live(booking_calls(1), setups, CountingLimiter())

    assert skipped == {}
    assert [row["id"] for row in records["create_booking"]] == [1]
