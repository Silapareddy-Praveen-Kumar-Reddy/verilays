"""Systems lookback reads a tool's records from live: one file per system.

A system file has:
  read_rows(keys, columns, setup, limiter, connections, since) → list of row dicts
      keys         {(the columns a call is looked up by): {their values, one tuple of strings per call}}
      columns      the columns the comparison needs
      connections  shared for the whole run (name → open connection); live.py closes them
      since        the tool's first call, for a system that lists what changed instead of looking up keys
  It reads read-only and raises LiveError when the tool's records can't be read.

Add it to LIVE below.
"""
from verilays.lookback.systems import google_calendar, mysql, postgres

# A setup's `system` → that system's read_rows.
LIVE = {"postgres": postgres.read_rows, "mysql": mysql.read_rows, "google_calendar": google_calendar.read_rows}
