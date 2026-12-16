"""A tool's rows read from MySQL in a few batched queries, with the worker's variables
(VERILAYS_MYSQL, VERILAYS_MYSQL_<DB>). A tool of 1000 calls sends one query per 1000 ids, not one per call.
"""
import os
from collections import Counter

import pymysql
from pymysql.cursors import DictCursor

from verilays.checks import ConfigError
from verilays.lookback.types import LiveError
from verilays.systems.mysql import VERILAYS_MYSQL_ENV, MySQL, _ident

# Values per query; a longer look-back is read in several.
CHUNK = 1000


def read_rows(keys, columns, setup, limiter, connections, since=None):
    """The rows matching any of the keys, each row once."""
    if not setup.table:
        raise LiveError("system mysql needs a table")
    column_list = ", ".join(_ident(c) for c in sorted(columns))
    conn = _connection(setup.db, connections, setup.url_env)
    # MySQL has no ctid to tell rows apart. A row found both by id and by fields comes back once per lookup,
    # so each lookup's rows are counted, and | keeps the larger count: two identical rows stay two.
    rows = Counter()
    for lookup_columns, values in keys.items():
        found_here = Counter()
        values = sorted(values)
        for start in range(0, len(values), CHUNK):
            chunk = values[start:start + CHUNK]
            # (booking_id) IN ((%s), (%s), ...), or (start_time, email) IN ((%s, %s), ...) by fields.
            # Values go as text, so MySQL reads each as its column's type: "812" matches an int id.
            one_key = "(" + ", ".join("%s" for _ in lookup_columns) + ")"
            lookup = ", ".join(_ident(c) for c in lookup_columns)
            key_list = ", ".join(one_key for _ in chunk)
            query = f"SELECT {column_list} FROM {_ident(setup.table)} WHERE ({lookup}) IN ({key_list})"
            params = [value for key in chunk for value in key]
            limiter.wait()
            try:
                with conn.cursor(DictCursor) as cursor:
                    cursor.execute(query, params)
                    found = cursor.fetchall()
            except pymysql.MySQLError as e:
                # pymysql's error is (code, message); the message alone reads like Postgres's.
                message = e.args[-1] if e.args else e
                raise LiveError(f"couldn't read {setup.table}: {message}") from None
            for row in found:
                row_values = tuple(row.items())
                found_here[row_values] += 1
        rows |= found_here
    return [dict(row_values) for row_values in rows.elements()]


def _connection(db, connections, url_env=None):
    """One read-only connection per database for the whole run."""
    env = VERILAYS_MYSQL_ENV
    if url_env is not None:
        env = url_env
    elif db is not None:
        db_name = str(db).upper()
        env = f"{VERILAYS_MYSQL_ENV}_{db_name}"
    if env not in os.environ:
        raise LiveError(f"{env} is not set; set it to the URL of the database to check")
    if env not in connections:
        try:
            connections[env] = MySQL().connect(os.environ[env], env)
        except ConfigError as e:
            raise LiveError(str(e)) from None
        except pymysql.MySQLError as e:
            message = e.args[-1] if e.args else e
            raise LiveError(f"couldn't connect to the database in {env}: {message}") from None
    return connections[env]
