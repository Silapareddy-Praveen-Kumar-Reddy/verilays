"""A tool's rows read from Postgres in a few batched queries, with the worker's variables
(VERILAYS_POSTGRES, VERILAYS_POSTGRES_<DB>). A tool of 1000 calls sends one query per 1000 ids, not one per call.
"""
import os

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from verilays.lookback.types import LiveError
from verilays.store import plain_postgres_url
from verilays.systems.postgres import CHECK_TIMEOUT_SECONDS, VERILAYS_POSTGRES_ENV

# Values per query; a longer look-back is read in several.
CHUNK = 1000


def read_rows(keys, columns, setup, limiter, connections, since=None):
    """The rows matching any of the keys, each row once."""
    if not setup.table:
        raise LiveError("system postgres needs a table")
    column_list = sql.SQL(", ").join(sql.Identifier(c) for c in sorted(columns))
    conn = _connect(setup.db, connections, setup.url_env)
    rows = {}
    for lookup_columns, values in keys.items():
        values = sorted(values)
        for start in range(0, len(values), CHUNK):
            chunk = values[start:start + CHUNK]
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


def _connect(db, connections, url_env=None):
    """One read-only connection per database for the whole run."""
    env = VERILAYS_POSTGRES_ENV
    if url_env is not None:
        env = url_env
    elif db is not None:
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
