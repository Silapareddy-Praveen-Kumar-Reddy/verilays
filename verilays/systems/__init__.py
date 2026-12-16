"""Systems the worker checks an action against: one file per system.

A system file has:
  a dataclass      what its decorator saves in the action's `check` (PostgresCheck);
                   a database's extends DBCheck (systems/db.py) and adds where the record lives (table)
  verify_from_saved(saved_check, connections)
                   turns that saved check into verify(params, result, row) → CheckResult.
                   It reads its connection from VERILAYS_<SYSTEM> (VERILAYS_<SYSTEM>_<DB> when
                   the check names a db; DBCheck.read_env does this for a database), opens it read-only once per pass, and keeps it in
                   `connections` (URL → connection, or None once it failed to answer in this pass).

Add it to SYSTEMS below.
"""
from verilays.systems import google_calendar, mews, mongodb, mysql, postgres, stripe

# The row's `system` column → that system's verify_from_saved.
SYSTEMS = {"postgres": postgres.Postgres().verify_from_saved, "mysql": mysql.MySQL().verify_from_saved,
           "mongodb": mongodb.MongoDB().verify_from_saved,
           "google_calendar": google_calendar.GoogleCalendar().verify_from_saved, "stripe": stripe.Stripe().verify_from_saved,
           "mews": mews.verify_from_saved}
