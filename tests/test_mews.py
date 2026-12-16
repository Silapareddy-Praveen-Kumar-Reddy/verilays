import dataclasses
import datetime
import io
import json
import os
import urllib.error
from zoneinfo import ZoneInfo

import pytest

import verilays
from verilays.checks import ConfigError, DatabaseDown
from verilays.systems import mews as mews_system
from verilays.worker import run_once

# A reservation as reservations/getAll/2023-06-06 returns it on Mews's demo hotel (Europe/Budapest),
# trimmed to the fields the check reads plus a few it ignores: two guests, Feb 12 to 14, confirmed.
RESERVATION = {
    "Id": "a892110f-4a05-47fc-adcd-b51f015c1334",
    "Number": "179319",
    "State": "Confirmed",
    "AccountId": "e64eaac2-6d82-4d62-b7c1-b51f015c0fc1",
    "AccountType": "Customer",
    "RateId": "26736277-e5cc-4d66-9e49-b51f015c1058",
    "RequestedResourceCategoryId": "810e43e1-e2cd-44e3-88da-345a0d34ae24",
    "AssignedResourceId": None,
    "ScheduledStartUtc": "2027-02-12T13:00:00Z",   # 14:00 at the hotel
    "ScheduledEndUtc": "2027-02-14T09:00:00Z",     # 10:00 at the hotel
    "PersonCounts": [{"AgeCategoryId": "c202559b-c900-48f9-b8ba-ade8008e4070", "Count": 2}],
    "CreatedUtc": "2026-12-13T21:07:18Z",
    "UpdatedUtc": "2026-12-13T21:07:18Z",
    "CancelledUtc": None,
    "CancellationReason": None,
}
CANCELED = {**RESERVATION, "State": "Canceled", "CancelledUtc": "2026-12-13T21:07:36Z", "CancellationReason": "Other"}
BUDAPEST = ZoneInfo("Europe/Budapest")
FIELDS = ("arrival", "departure", "room_category_id", "rate_id", "guests")
PARAMS = {"arrival": "2027-02-12", "departure": "2027-02-14",
          "room_category_id": RESERVATION["RequestedResourceCategoryId"],
          "rate_id": RESERVATION["RateId"], "guests": 2}
RESULT = {"reservation_id": RESERVATION["Id"]}
OTHER_CATEGORY = "abf5282b-0000-4000-8000-000000000001"
OTHER_RATE = "7b3558c2-5874-4411-b41b-b06100950576"


def check(reservations, fields_to_compare=FIELDS, time_zone=BUDAPEST, **kwargs):
    """A check reading from a fake Mews: id → reservation, unknown ids → None."""
    by_id = {reservation["Id"]: reservation for reservation in reservations}
    return mews_system.reservation_matches(
        by_id.get, lambda: time_zone, "reservation_id", mews_system.by_column(list(fields_to_compare)), **kwargs)


def test_a_confirmed_reservation_with_the_same_fields_is_verified():
    res = check([RESERVATION])(PARAMS, RESULT, None)

    assert res.status == "verified"
    assert res.evidence == {"key": RESULT}


def test_ids_compare_in_any_case():
    # Mews writes ids in lowercase; an agent passing the same id in uppercase booked the same room type.
    params = {**PARAMS, "room_category_id": PARAMS["room_category_id"].upper()}
    assert check([RESERVATION])(params, RESULT, None).status == "verified"


def test_dates_compare_as_dates_or_as_aware_datetimes():
    params = {**PARAMS, "arrival": datetime.date(2027, 2, 12),
              "departure": datetime.datetime(2027, 2, 14, 10, 0, tzinfo=BUDAPEST)}
    assert check([RESERVATION])(params, RESULT, None).status == "verified"


def test_arrival_is_the_date_at_the_hotel_not_in_utc():
    # Auckland is UTC+13 in February: a stay from 11:00 on the 12th starts on the 11th in UTC.
    early = {**RESERVATION, "ScheduledStartUtc": "2027-02-11T22:00:00Z", "ScheduledEndUtc": "2027-02-13T21:00:00Z"}

    res = check([early], time_zone=ZoneInfo("Pacific/Auckland"))(PARAMS, RESULT, None)

    assert res.status == "verified"


def test_a_stay_one_night_early_at_the_hotel_is_a_mismatch_on_the_dates():
    # The tool turned "2027-02-12" into midnight UTC, a day early in Auckland: the 11th to the 13th.
    shifted = {**RESERVATION, "ScheduledStartUtc": "2027-02-10T22:00:00Z", "ScheduledEndUtc": "2027-02-12T21:00:00Z"}

    res = check([shifted], time_zone=ZoneInfo("Pacific/Auckland"))(PARAMS, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"arrival": {"expected": "2027-02-12", "got": "2027-02-11"},
                                    "departure": {"expected": "2027-02-14", "got": "2027-02-13"}}


def test_another_room_category_is_a_mismatch_with_the_diff():
    booked = {**RESERVATION, "RequestedResourceCategoryId": OTHER_CATEGORY}

    res = check([booked])(PARAMS, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"room_category_id": {"expected": PARAMS["room_category_id"], "got": OTHER_CATEGORY}}


def test_another_rate_is_a_mismatch():
    booked = {**RESERVATION, "RateId": OTHER_RATE}

    res = check([booked])(PARAMS, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"rate_id": {"expected": PARAMS["rate_id"], "got": OTHER_RATE}}


def test_guests_is_the_total_of_the_person_counts():
    family = {**RESERVATION, "PersonCounts": [{"AgeCategoryId": "adult", "Count": 2}, {"AgeCategoryId": "child", "Count": 1}]}

    assert check([family])({**PARAMS, "guests": 3}, RESULT, None).status == "verified"
    assert check([family])(PARAMS, RESULT, None).evidence["diff"] == {"guests": {"expected": 2, "got": 3}}


def test_a_canceled_reservation_is_a_mismatch_naming_its_state_and_reason():
    # The dates, room and rate are right; the state alone must hold it back.
    res = check([CANCELED])(PARAMS, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"state": {"expected": "Confirmed", "got": "Canceled"}}
    assert res.evidence["cancellation_reason"] == "Other"


def test_a_tool_that_holds_a_room_expects_optional():
    held = {**RESERVATION, "State": "Optional"}

    assert check([held], expected_state="Optional")(PARAMS, RESULT, None).status == "verified"
    assert check([held])(PARAMS, RESULT, None).evidence["diff"] == {"state": {"expected": "Confirmed", "got": "Optional"}}


def test_no_reservation_with_that_id_is_not_found():
    result = {"reservation_id": "00000000-0000-0000-0000-000000000001"}
    assert check([RESERVATION])(PARAMS, result, None).status == "not_found"


def test_an_id_that_is_not_a_guid_is_not_found_without_asking_mews():
    def fetch(reservation_id):
        raise AssertionError("Mews answers a non-GUID id with a 400; it must not be asked")

    res = mews_system.reservation_matches(fetch, lambda: BUDAPEST, "reservation_id", {"guests": "guests"})(
        PARAMS, {"reservation_id": "999"}, None)

    assert res.status == "not_found"
    assert res.evidence == {"key": {"reservation_id": "999"}}


def test_an_argument_left_as_none_is_not_compared():
    assert check([RESERVATION])({**PARAMS, "rate_id": None}, RESULT, None).status == "verified"


@pytest.mark.parametrize("bad", [
    {"lookup_field": "reservation_id", "fields_to_compare": ["card_number"]},     # not a reservation field
    {"lookup_field": "reservation_id", "fields_to_compare": ["arrival"], "expected_state": "Cancelled"},
    {"lookup_field": "reservation_id", "fields_to_compare": ["arrival"], "duplicate_window": "1 day"},
    {"lookup_field": 42, "fields_to_compare": ["arrival"]},                       # lookup_field isn't a str
    {"lookup_field": "reservation_id", "fields_to_compare": ["arrival"], "hotel": "split", "instance": "split"},
])
def test_a_bad_setting_still_runs_the_tool_unchecked(db, bad):
    @verilays.action.mews(**bad)
    def book_room(arrival):
        return RESULT

    assert book_room("2027-02-12") == RESULT
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


def test_saves_only_the_checked_arguments_and_the_reservation_id(db):
    @verilays.action.mews(lookup_field="reservation_id", fields_to_compare={"arrival": "check_in"})
    def book_room(check_in, guest_email, card_number):
        return {"reservation_id": RESERVATION["Id"], "confirmation_url": "https://hotel.example/r/abc"}

    book_room("2027-02-12", "dana@example.com", "4242424242424242")

    row = db.execute("SELECT action_type, system, params, result FROM verilays_actions").fetchone()
    assert (row["action_type"], row["system"]) == ("book_room", "mews")
    assert row["params"] == {"check_in": "2027-02-12"}
    assert row["result"] == {"reservation_id": RESERVATION["Id"]}


def test_a_langgraph_node_reads_the_checked_fields_from_its_state(db):
    @verilays.langgraph.mews(lookup_field="reservation_id", fields_to_compare=["arrival"])
    def book_room(state):
        return {"reservation_id": RESERVATION["Id"]}

    book_room({"arrival": "2027-02-12", "messages": ["book me a room"]})

    assert db.execute("SELECT params FROM verilays_actions").fetchone()["params"] == {"arrival": "2027-02-12"}


class FakeMews:
    """Mews's Connector API over urlopen: answers with the recorded responses and keeps every request."""

    def __init__(self, reservations=(RESERVATION,), time_zone="Europe/Budapest"):
        self.reservations = {reservation["Id"]: reservation for reservation in reservations}
        self.time_zone = time_zone
        self.requests = []

    def __call__(self, request, timeout=None):
        body = json.loads(request.data)
        path = request.full_url.removeprefix("https://api.mews-demo.com/api/connector/v1/")
        self.requests.append((path, body))
        if path == "configuration/get":
            answer = {"NowUtc": "2026-12-13T21:00:00Z", "Enterprise": {"TimeZoneIdentifier": self.time_zone}}
        else:
            found = [self.reservations[i] for i in body["ReservationIds"] if i in self.reservations]
            answer = {"Reservations": found, "Cursor": None}
        return io.BytesIO(json.dumps(answer).encode())


@pytest.fixture
def mews(monkeypatch):
    """The worker's Mews settings, with urlopen answered by a FakeMews."""
    monkeypatch.setenv("VERILAYS_MEWS_CLIENT_TOKEN", "client-token-value")
    monkeypatch.setenv("VERILAYS_MEWS", "access-token-value")
    monkeypatch.setenv("VERILAYS_MEWS_URL", "https://api.mews-demo.com")
    fake = FakeMews()
    monkeypatch.setattr(mews_system.urllib.request, "urlopen", fake)
    return fake


def book_room_tool(**settings):
    @verilays.action.mews(lookup_field="reservation_id", fields_to_compare=list(FIELDS), deadline="2m", **settings)
    def book_room(arrival, departure, room_category_id, rate_id, guests, reservation_id=RESERVATION["Id"]):
        return {"reservation_id": reservation_id}

    return book_room


def statuses(db):
    return [r["status"] for r in db.execute("SELECT status FROM verilays_actions ORDER BY created_at")]


def deadline(db):
    return db.execute("SELECT max(deadline_at) AS d FROM verilays_actions").fetchone()["d"]


def test_worker_verifies_a_reservation_and_asks_mews_only_to_read(db, mews):
    book_room_tool()(**PARAMS)
    run_once()

    assert statuses(db) == ["verified"]
    assert [path for path, _ in mews.requests] == ["reservations/getAll/2023-06-06", "configuration/get"]
    path, body = mews.requests[0]
    assert body["ReservationIds"] == [RESERVATION["Id"]]
    assert body["Limitation"] == {"Count": 1}
    assert body["Client"].startswith("Verilays ")
    assert (body["ClientToken"], body["AccessToken"]) == ("client-token-value", "access-token-value")


def test_worker_reads_the_hotel_time_zone_once_per_pass(db, mews):
    book_room = book_room_tool()
    book_room(**PARAMS)
    book_room(**{**PARAMS, "guests": 2})
    run_once()

    assert [path for path, _ in mews.requests].count("configuration/get") == 1


def test_worker_reads_another_hotel_from_its_own_variable(db, mews, monkeypatch):
    monkeypatch.setenv("VERILAYS_MEWS_SPLIT", "split-token-value")

    book_room_tool(hotel="split")(**PARAMS)
    run_once()

    assert statuses(db) == ["verified"]
    assert mews.requests[0][1]["AccessToken"] == "split-token-value"


def test_worker_marks_a_reservation_mews_never_had_missing_after_the_deadline(db, mews):
    book_room_tool()(**PARAMS, reservation_id="00000000-0000-0000-0000-000000000001")

    run_once(now=deadline(db) - datetime.timedelta(seconds=1))
    assert statuses(db) == ["pending"]
    run_once(now=deadline(db))
    assert statuses(db) == ["missing"]


def test_worker_marks_a_canceled_reservation_mismatch(db, mews):
    mews.reservations[RESERVATION["Id"]] = CANCELED

    book_room_tool()(**PARAMS)
    run_once()

    row = db.execute("SELECT status, evidence FROM verilays_actions").fetchone()
    assert row["status"] == "mismatch"
    assert row["evidence"]["diff"] == {"state": {"expected": "Confirmed", "got": "Canceled"}}
    assert row["evidence"]["cancellation_reason"] == "Other"


def test_canceled_after_verified_before_the_deadline_is_ambiguous(db, mews):
    book_room_tool()(**PARAMS)
    run_once()
    assert statuses(db) == ["verified"]

    # Minutes later the channel manager cancels it, still inside the deadline.
    mews.reservations[RESERVATION["Id"]] = CANCELED
    run_once(now=deadline(db) - datetime.timedelta(seconds=1))

    assert statuses(db) == ["ambiguous"]


def test_canceled_after_the_deadline_is_not_seen(db, mews):
    # A verified action is rechecked only until its deadline; a later cancellation leaves it verified.
    book_room_tool()(**PARAMS)
    run_once()

    mews.reservations[RESERVATION["Id"]] = CANCELED
    run_once(now=deadline(db))

    assert statuses(db) == ["verified"]


def test_the_same_booking_twice_is_listed_as_a_duplicate(db, mews):
    # The tool timed out, the agent retried, and Mews now holds two reservations for the same nights.
    second = {**RESERVATION, "Id": "5968c2f9-9279-4f40-9e4d-b51f01584e95", "Number": "179320"}
    mews.reservations[second["Id"]] = second
    book_room = book_room_tool()

    book_room(**PARAMS)
    book_room(**PARAMS, reservation_id=second["Id"])
    run_once()

    first, again = db.execute("SELECT action_id, status, duplicate_of FROM verilays_actions ORDER BY created_at").fetchall()
    assert (first["status"], again["status"]) == ("verified", "verified")
    assert first["duplicate_of"] is None
    assert again["duplicate_of"] == first["action_id"]


def test_another_booking_in_the_window_is_not_a_duplicate(db, mews):
    book_room = book_room_tool()
    book_room(**PARAMS)
    book_room(**{**PARAMS, "arrival": "2027-03-01", "departure": "2027-03-03"})
    run_once()

    assert [r["duplicate_of"] for r in db.execute("SELECT duplicate_of FROM verilays_actions")] == [None, None]


def test_no_tokens_set_is_a_config_error(monkeypatch):
    monkeypatch.delenv("VERILAYS_MEWS_CLIENT_TOKEN", raising=False)
    monkeypatch.setenv("VERILAYS_MEWS", "access-token-value")
    saved = {"hotel": None, "lookup_field": "reservation_id", "fields_to_compare": {"arrival": "arrival"}}

    with pytest.raises(ConfigError):
        mews_system.Mews().verify_from_saved(saved, {})


def http_error(code, headers=None):
    def urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, code, "error", headers or {},
                                     io.BytesIO(b'{"Message":"Cannot perform operation or session has expired."}'))
    return urlopen


def verify_once(connections=None):
    saved = {"hotel": None, "lookup_field": "reservation_id", "fields_to_compare": {"guests": "guests"}}
    return mews_system.Mews().verify_from_saved(saved, {} if connections is None else connections)(PARAMS, RESULT, None)


def test_rejected_tokens_are_a_config_error_that_never_echoes_them(mews, monkeypatch):
    monkeypatch.setattr(mews_system.urllib.request, "urlopen", http_error(401))

    with pytest.raises(ConfigError) as error:
        verify_once()

    assert "access-token-value" not in str(error.value)
    assert "client-token-value" not in str(error.value)


def test_a_rate_limited_token_waits_for_the_next_pass(mews, monkeypatch):
    monkeypatch.setattr(mews_system.urllib.request, "urlopen", http_error(429, {"Retry-After": "12"}))

    with pytest.raises(DatabaseDown, match="Retry-After: 12s"):
        verify_once()


def test_a_rate_limit_without_retry_after_does_not_name_one(mews, monkeypatch):
    monkeypatch.setattr(mews_system.urllib.request, "urlopen", http_error(429))

    with pytest.raises(DatabaseDown) as error:
        verify_once()

    assert "rate limiting" in str(error.value)
    assert "Retry-After" not in str(error.value)
    assert "None" not in str(error.value)


def test_mews_down_skips_its_other_rows_until_the_next_pass(mews, monkeypatch):
    def down(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(mews_system.urllib.request, "urlopen", down)
    connections = {}

    with pytest.raises(urllib.error.URLError):
        verify_once(connections)
    with pytest.raises(DatabaseDown):
        verify_once(connections)


def tokens_read(monkeypatch, saved_check):
    """The access tokens the worker connects with for one saved check: each variable holds its own name."""
    monkeypatch.setenv("VERILAYS_MEWS_CLIENT_TOKEN", "client-token-value")
    for env in ("VERILAYS_MEWS", "VERILAYS_MEWS_SPLIT", "MEWS_ACCESS_TOKEN"):
        monkeypatch.setenv(env, env)
    tokens = []
    monkeypatch.setattr(mews_system.Mews, "connect", lambda self, value, env: tokens.append(value))
    mews_system.Mews().verify_from_saved(saved_check, {})
    return tokens


@pytest.mark.parametrize("names, token", [
    ({}, "VERILAYS_MEWS"),
    ({"instance": "split"}, "VERILAYS_MEWS_SPLIT"),
    ({"hotel": "split"}, "VERILAYS_MEWS_SPLIT"),
    ({"env_var": "MEWS_ACCESS_TOKEN"}, "MEWS_ACCESS_TOKEN"),
])
def test_the_worker_reads_the_token_the_decorator_names(monkeypatch, names, token):
    check = mews_system.MewsCheck(**names, lookup_field="reservation_id", fields_to_compare=["arrival"])

    assert tokens_read(monkeypatch, dataclasses.asdict(check)) == [token]


def test_a_row_saved_with_hotel_reads_that_hotels_token(monkeypatch):
    saved = {"hotel": "split", "lookup_field": "reservation_id", "fields_to_compare": {"arrival": "arrival"}}

    assert tokens_read(monkeypatch, saved) == ["VERILAYS_MEWS_SPLIT"]


def test_the_worker_closes_the_mews_client_through_the_system(db, mews, monkeypatch):
    closed = []
    monkeypatch.setattr(mews_system.Mews, "close", lambda self, client: closed.append(client))

    book_room_tool()(**PARAMS)
    run_once()

    assert len(closed) == 1
    assert isinstance(closed[0], mews_system.MewsClient)


# Mews's public demo hotel, with the tokens Mews publishes for it:
# https://docs.mews.com/connector-api/guidelines/environments ("Gross pricing").
DEMO_URL = "https://api.mews-demo.com"
DEMO_CLIENT_TOKEN = "E0D439EE522F44368DC78E1BFB03710C-D24FB11DBE31D4621C4817E028D9E1D"
DEMO_ACCESS_TOKEN = "C66EF7B239D24632943D115EDE9CB810-EA00F8FD8294692C940F6B5A8F9453D"


@pytest.mark.skipif(os.environ.get("VERILAYS_MEWS_LIVE") != "1", reason="talks to Mews's demo; set VERILAYS_MEWS_LIVE=1")
def test_live_a_demo_reservation_reads_back_as_verified(monkeypatch):
    """Reads one recent reservation from the demo hotel and checks it against its own values. Writes nothing."""
    client = mews_system.MewsClient(DEMO_URL, DEMO_CLIENT_TOKEN, DEMO_ACCESS_TOKEN, "VERILAYS_MEWS")
    now = datetime.datetime.now(datetime.timezone.utc)
    recent = client._post("reservations/getAll/2023-06-06", {
        "UpdatedUtc": {"StartUtc": (now - datetime.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "EndUtc": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
        "Limitation": {"Count": 1}})["Reservations"]
    if not recent:
        pytest.skip("the demo hotel has no reservation updated in the last 3 days")
    reservation = recent[0]
    tz = client.time_zone()
    params = {field: mews_system._got(reservation, field, tz) for field in (*FIELDS, "state")}

    monkeypatch.setenv("VERILAYS_MEWS_CLIENT_TOKEN", DEMO_CLIENT_TOKEN)
    monkeypatch.setenv("VERILAYS_MEWS", DEMO_ACCESS_TOKEN)
    monkeypatch.setenv("VERILAYS_MEWS_URL", DEMO_URL)
    saved = {"lookup_field": "reservation_id", "fields_to_compare": {f: f for f in (*FIELDS, "state")}}
    verify = mews_system.Mews().verify_from_saved(saved, {})

    assert verify(params, {"reservation_id": reservation["Id"]}, None).status == "verified"
    shifted = {**params, "arrival": (datetime.date.fromisoformat(params["arrival"]) - datetime.timedelta(days=1)).isoformat()}
    assert verify(shifted, {"reservation_id": reservation["Id"]}, None).status == "mismatch"
