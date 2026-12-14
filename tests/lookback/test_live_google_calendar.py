"""`verilays lookback` reading the events live from Google Calendar, through a fake calendar."""
import httplib2
import pytest
from googleapiclient.errors import HttpError

from tests.lookback.test_live import CountingLimiter, statuses
from verilays.lookback import Action, read_setup
from verilays.lookback.live import read_live
from verilays.systems import google_calendar

SETUP = """tools:
  create_booking:
    system: google_calendar
    lookup_field: {id: event_id}
    fields_to_compare: [start, attendee_email]
    last_changed: last_modified
    status_column: status
    cancelled_value: cancelled
"""


class FakeCalendar:
    """Lists like Google: only events updated since updatedMin, a page of `page_size` at a time."""

    def __init__(self, events, page_size=2):
        self.events_by_id = {event["id"]: event for event in events}
        self.page_size = page_size
        self.lists, self.gets = [], []

    def events(self):
        return self

    def list(self, calendarId, updatedMin, pageToken=None, **query):
        self.lists.append({"updatedMin": updatedMin, **query})
        changed = [e for e in self.events_by_id.values() if e["updated"] >= updatedMin]
        start = int(pageToken or 0)
        page = {"items": changed[start:start + self.page_size]}
        if start + self.page_size < len(changed):
            page["nextPageToken"] = str(start + self.page_size)
        self.response = page
        return self

    def get(self, calendarId, eventId):
        self.gets.append(eventId)
        if eventId in self.events_by_id:
            self.response = self.events_by_id[eventId]
        else:
            self.response = HttpError(httplib2.Response({"status": 404}), b"Not Found")
        return self

    def execute(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def event(event_id, start, updated, status="confirmed"):
    return {"id": event_id, "status": status, "updated": updated, "summary": "Haircut",
            "start": {"dateTime": start}, "end": {"dateTime": start},
            "attendees": [{"email": "dana@example.com"}]}


def call(event_id):
    return Action(call_id=f"call-{event_id}", time="2026-11-02T10:00:00Z", agent="receptionist",
                  tool="create_booking", arguments={"start": "2026-11-03T10:00:00Z", "attendee_email": "dana@example.com"},
                  result={"event_id": event_id})


@pytest.fixture
def calendar(monkeypatch):
    fake = FakeCalendar([
        event("ev1", "2026-11-03T10:00:00Z", "2026-11-02T10:00:05Z"),                    # as booked
        event("ev2", "2026-11-03T13:00:00Z", "2026-11-05T08:00:00Z"),                    # moved after the call
        event("ev4", "2026-11-03T10:00:00Z", "2026-11-05T08:00:00Z", status="cancelled"),  # cancelled after
        event("ev5", "2026-11-03T12:00:00Z", "2026-10-01T08:00:00Z"),                    # untouched since October
    ])
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", "clinic@example.com")
    monkeypatch.setattr(google_calendar, "_service", lambda: fake)
    return fake


def test_each_kind_of_event_gets_its_verdict(calendar):
    actions = [call("ev1"), call("ev2"), call("ev3"), call("ev4"), call("ev5")]
    setups = read_setup(SETUP)

    records, skipped = read_live(actions, setups, CountingLimiter())

    assert statuses(actions, setups, records, skipped) == {
        "call-ev1": ("verified", ""),
        "call-ev2": ("ambiguous", "changed later"),
        "call-ev3": ("missing", "not found"),
        "call-ev4": ("ambiguous", "cancelled later"),
        "call-ev5": ("mismatch", ""),  # not in the list of changes, read by its id
    }


def test_one_paged_list_then_a_get_only_for_the_ids_it_missed(calendar):
    actions = [call("ev1"), call("ev2"), call("ev3"), call("ev4"), call("ev5")]
    limiter = CountingLimiter()

    read_live(actions, read_setup(SETUP), limiter)

    assert [(q["updatedMin"], q["showDeleted"]) for q in calendar.lists] == [("2026-11-02T09:00:00+00:00", True)] * 2
    assert calendar.gets == ["ev3", "ev5"]
    assert limiter.queries == 4


def test_no_calendar_variable_skips_the_tool(calendar, monkeypatch):
    monkeypatch.delenv("VERILAYS_GOOGLE_CALENDAR")

    records, skipped = read_live([call("ev1")], read_setup(SETUP), CountingLimiter())

    assert records == {}
    assert "VERILAYS_GOOGLE_CALENDAR" in skipped["create_booking"]
