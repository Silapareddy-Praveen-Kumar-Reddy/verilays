"""Live records: each tool's records read from the system it writes to, in a few batched reads.

This file picks what to look up for each tool; lookback/systems/<system>.py reads it. compare.py then judges
each call against those rows.
"""
from datetime import timezone

from .compare import _answer_value
from .normalize import normalize, parse_time
from .rate import RateLimiter
from .systems import LIVE
from .types import LiveError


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
                read_rows = LIVE.get(setup.system)
                if read_rows is None:
                    raise LiveError(f"can't read {setup.system} live; use postgres, mysql, google_calendar or a --records file")
                keys, columns = _keys_and_columns(calls, setup)
                since = _first_call_time(calls)
                records[tool] = read_rows(keys, columns, setup, limiter, connections, since)
            except LiveError as e:
                skipped[tool] = str(e)
    finally:
        for conn in connections.values():
            conn.close()
    return records, skipped


def _keys_and_columns(calls, setup):
    """What to look each call up by (its id where it has one, else its compared fields), and the columns to read."""
    # {the columns a call is looked up by: their values, one tuple per call}
    keys = {}
    for action in calls:
        value = None
        if setup.lookup_field is not None:
            [(lookup_column, name)] = setup.lookup_field.items()
            value = _answer_value(action, name)
        if normalize(value) is not None:
            keys.setdefault((lookup_column,), set()).add((str(value),))
        elif setup.lookup_field is None or setup.find_by_fields:
            values = [action.arguments.get(argument) for argument in setup.fields_to_compare.values()]
            # A call missing one of the fields matches no record: compare.py says "missing" without a query.
            if None not in values:
                keys.setdefault(tuple(setup.fields_to_compare), set()).add(tuple(map(str, values)))

    columns = {*setup.fields_to_compare, *setup.expected}
    if setup.lookup_field is not None:
        columns.update(setup.lookup_field)
    for column in (setup.last_changed, setup.status_column):
        if column:
            columns.add(column)
    return keys, columns


def _first_call_time(calls):
    """The earliest call's time, UTC when it has no zone; None when no call's time can be read."""
    times = []
    for action in calls:
        moment = parse_time(action.time)
        if moment is not None:
            times.append(moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc))
    return min(times, default=None)
