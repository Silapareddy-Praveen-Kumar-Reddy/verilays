import datetime
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, fields

from verilays.checks import CheckResult, ConfigError, DatabaseDown, by_column, lookup_value

VERILAYS_CALCOM_ENV = "VERILAYS_CALCOM"
API_URL = "https://api.cal.com/v2/bookings"
API_VERSION = "2024-08-13"
CHECK_TIMEOUT_SECONDS = 5

BOOKING_FIELDS = ("start", "end", "attendee_email", "status")
BOOKING_STATUSES = ("accepted", "pending", "cancelled", "rejected")


@dataclass(kw_only=True)
class CalcomCheck:
    account: str | None = None
    lookup_field: str
    fields_to_compare: list | dict
    expected_status: str = "accepted"

    def __post_init__(self):
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"{f.name} must be {f.type}, got {value!r}")
        self.fields_to_compare = by_column(self.fields_to_compare)
        for field, argument in self.fields_to_compare.items():
            if field not in BOOKING_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; a booking has {', '.join(BOOKING_FIELDS)}")
            if not isinstance(argument, str):
                raise TypeError(f"argument names must be str, got {field!r}: {argument!r}")
        if self.expected_status not in BOOKING_STATUSES:
            raise ValueError(f"expected_status is {self.expected_status!r}; a booking is one of {', '.join(BOOKING_STATUSES)}")

    @classmethod
    def from_saved(cls, saved):
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in saved.items() if k in known})


def _instant(value):
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime) or value.tzinfo is None:
        return None
    return value.astimezone(datetime.timezone.utc)


def _got(booking, field):
    if field == "attendee_email":
        return [a["email"].lower() for a in booking.get("attendees") or [] if a.get("email")]
    return booking.get(field)


def _same(field, expected, got):
    if got is None:
        return False
    if field in ("start", "end"):
        instant = _instant(expected)
        return instant is not None and instant == _instant(got)
    if field == "attendee_email":
        return str(expected).lower() in got
    return expected == got


def _shown(expected):
    if isinstance(expected, datetime.datetime):
        return expected.isoformat()
    return expected


def _compare(booking, fields_to_compare, expected_status, params):
    expected = {}
    for field, argument in fields_to_compare.items():
        if params[argument] is not None:
            expected[field] = params[argument]
    if "status" not in expected:
        expected["status"] = expected_status

    diff = {}
    for field, value in expected.items():
        got = _got(booking, field)
        if not _same(field, value, got):
            diff[field] = {"expected": _shown(value), "got": got}
    return diff


def booking_matches(fetch, lookup_field, fields_to_compare, expected_status="accepted"):
    def check(params, result, row):
        uid = lookup_value(params, result, lookup_field)
        key = {"booking_uid": uid}
        booking = fetch(str(uid))
        if booking is None:
            return CheckResult.not_found(key=key)
        diff = _compare(booking, fields_to_compare, expected_status, params)
        if diff:
            evidence = {"key": key, "diff": diff}
            if "status" in diff and booking.get("cancellationReason"):
                evidence["cancellation_reason"] = booking["cancellationReason"]
            return CheckResult.mismatch(**evidence)
        return CheckResult.verified(key=key)

    return check


class CalcomClient:
    def __init__(self, api_key, env):
        self._key = api_key
        self.env = env

    def booking(self, uid):
        request = urllib.request.Request(
            f"{API_URL}/{urllib.parse.quote(uid, safe='')}",
            headers={"Authorization": f"Bearer {self._key}", "cal-api-version": API_VERSION,
         "User-Agent": "verilays", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT_SECONDS) as response:
                return json.load(response)["data"]
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (401, 403):
                raise ConfigError(f"Cal.com rejected the key in {self.env}; set it to a Cal.com API key that can read bookings") from None
            if e.code == 429:
                raise DatabaseDown(f"Cal.com is rate limiting the key in {self.env}") from None
            raise

    def close(self):
        pass


def verify_from_saved(saved_check, connections):
    check = CalcomCheck.from_saved(saved_check)
    env = VERILAYS_CALCOM_ENV
    if check.account is not None:
        env = f"{VERILAYS_CALCOM_ENV}_{check.account.upper()}"
    if env not in os.environ:
        raise ConfigError(f"{env} is not set; set it to a Cal.com API key that can read bookings")

    key = ("calcom", env)
    if key in connections and connections[key] is None:
        raise DatabaseDown("Cal.com didn't answer earlier in this pass")
    if key not in connections:
        connections[key] = CalcomClient(os.environ[env], env)
    client = connections[key]

    check_booking = booking_matches(client.booking, check.lookup_field, check.fields_to_compare, check.expected_status)

    def verify(params, result, row):
        try:
            return check_booking(params, result, row)
        except (urllib.error.URLError, TimeoutError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                raise
            connections[key] = None
            raise

    return verify