"""Live records: each tool's records read from the system it writes to, in a few batched queries.

Read-only, with the worker's variables (VERILAYS_POSTGRES, VERILAYS_POSTGRES_<DB>). A tool of 1000 calls
sends one query per 1000 ids, not one per call; compare.py then judges each call against those rows.
"""
import os

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from verilays.store import plain_postgres_url
from verilays.systems.postgres import CHECK_TIMEOUT_SECONDS, VERILAYS_POSTGRES_ENV

from .compare import _answer_value
from .normalize import normalize
from .rate import RateLimiter

# Values per query; a longer look-back is read in several.
CHUNK = 1000


class LiveError(Exception):
    """A tool's records can't be read (unset variable, unknown table, database down); the message says why."""


def read_live(actions, setups, limiter=None):
    """({tool: its records}, {tool: why it was skipped}) for every tool whose setup names a system."""
    limiter = limiter or RateLimiter()
    connections = {}
    records, skipped = {}, {}
    try:
        for tool, setup in setups.items():
            if setup.system is None:
                continue
            calls = [a for a in actions if a.tool == tool and not a.fetch_error and a.result_readable]
            if not calls:
                continue
            try:
                if setup.system != "postgres":
                    raise LiveError(f"can't read {setup.system} live; use postgres or a --records file")
                records[tool] = _read_postgres(calls, setup, limiter, connections)
            except LiveError as e:
                skipped[tool] = str(e)
    finally:
        for conn in connections.values():
            conn.close()
    return records, skipped


def _connect(db, connections):
    """One read-only connection per database for the whole run."""
    env = VERILAYS_POSTGRES_ENV
    if db is not None:
        db_name = str(db).upper()
        env = f"{VERILAYS_POSTGRES_ENV}_{db_name}"
    if env not in os.environ:
        raise LiveError(f"{env} is not set; set it to the URL of the database to check")
    if env not in connections:
        url = plain_postgres_url(os.environ[env])
        try:
            # read_only: Postgres refuses writes here even if the URL's user is allowed to write.
            connections[env] = psycopg.connect(
                url, autocommit=True, row_factory=dict_row, connect_timeout=CHECK_TIMEOUT_SECONDS,
                options=f"-c statement_timeout={CHECK_TIMEOUT_SECONDS}s -c default_transaction_read_only=on")
        except psycopg.ProgrammingError:
            # psycopg's message repeats the whole URL, password included.
            raise LiveError(f"{env} must look like postgresql://user:password@host:5432/database") from None
        except psycopg.OperationalError as e:
            raise LiveError(f"couldn't connect to the database in {env}: {e}") from None
    return connections[env]


def _read_postgres(calls, setup, limiter, connections):
    """The rows any of the calls could resolve to: by id where the call has one, else by its compared fields."""
    if not setup.table:
        raise LiveError("system postgres needs a table")
    # {the columns a call is looked up by: their values, one tuple per call}
    lookups = {}
    for action in calls:
        value = None
        if setup.lookup_field is not None:
            [(lookup_column, name)] = setup.lookup_field.items()
            value = _answer_value(action, name)
        if normalize(value) is not None:
            lookups.setdefault((lookup_column,), set()).add((str(value),))
        elif setup.lookup_field is None or setup.find_by_fields:
            values = [action.arguments.get(argument) for argument in setup.fields_to_compare.values()]
            # A call missing one of the fields matches no record: compare.py says "missing" without a query.
            if None not in values:
                lookups.setdefault(tuple(setup.fields_to_compare), set()).add(tuple(map(str, values)))

    columns = {*setup.fields_to_compare, *setup.expected}
    if setup.lookup_field is not None:
        columns.update(setup.lookup_field)
    for column in (setup.last_changed, setup.status_column):
        if column:
            columns.add(column)
    column_list = sql.SQL(", ").join(sql.Identifier(c) for c in sorted(columns))

    conn = _connect(setup.db, connections)
    rows = {}
    for lookup_columns, keys in lookups.items():
        keys = sorted(keys)
        for start in range(0, len(keys), CHUNK):
            chunk = keys[start:start + CHUNK]
            # (booking_id) IN ((%s), (%s), ...), or (start_time, email) IN ((%s, %s), ...) by fields.
            # Values go as text, so Postgres reads each as its column's type: "812" matches an int id.
            # shortcut: one value Postgres can't read as the column's type fails the tool's whole query;
            # read a chunk's values one by one then, if agents answer with such ids.
            one_key = sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() for _ in lookup_columns))
            # ctid tells apart rows found both by id and by fields, so one row isn't counted twice.
            query = sql.SQL("SELECT ctid::text AS ctid, {columns} FROM {table} WHERE ({lookup}) IN ({keys})").format(
                columns=column_list, table=sql.Identifier(setup.table),
                lookup=sql.SQL(", ").join(sql.Identifier(c) for c in lookup_columns),
                keys=sql.SQL(", ").join(one_key for _ in chunk))
            params = [value for key in chunk for value in key]
            limiter.wait()
            try:
                found = conn.execute(query, params).fetchall()
            except psycopg.Error as e:
                first_line = str(e).splitlines()[0]
                raise LiveError(f"couldn't read {setup.table}: {first_line}") from None
            for row in found:
                ctid = row.pop("ctid")
                rows[ctid] = row
    return list(rows.values())
