"""A tool's events read from Google Calendar: one paged list of the events changed since the first call,
then one get for each event id a call names that the list didn't hold. The worker's credentials and calendar
(GOOGLE_APPLICATION_CREDENTIALS, VERILAYS_GOOGLE_CALENDAR), read-only.
"""
import os
from datetime import timedelta

from verilays.checks import ConfigError
from verilays.lookback.types import LiveError
from verilays.systems import google_calendar
from verilays.systems.google_calendar import HttpError


def read_rows(keys, columns, setup, limiter, connections, since=None):
    """Each event as a row shaped like an .ics export's (id, start, end, title, attendee_email, last_modified,
    status), cancelled ones included so a call can be "cancelled later"."""
    env = google_calendar.VERILAYS_GOOGLE_CALENDAR_ENV
    if env not in os.environ:
        raise LiveError(f"{env} is not set; set it to the id of the calendar to check")
    calendar_id = os.environ[env]
    if since is None:
        raise LiveError("no call has a time to list the calendar's changes from")
    try:
        service = google_calendar._service()
    except ConfigError as e:
        raise LiveError(str(e)) from None

    events = {}
    try:
        # updatedMin: an event a call wrote changed after it. An hour earlier, in case the call's time was
        # logged after the tool ran.
        updated_min = (since - timedelta(hours=1)).isoformat()
        page_token = None
        while True:
            limiter.wait()
            page = service.events().list(calendarId=calendar_id, updatedMin=updated_min, showDeleted=True,
                                         singleEvents=True, maxResults=2500, pageToken=page_token).execute()
            for event in page.get("items", []):
                events[event["id"]] = event
            page_token = page.get("nextPageToken")
            if page_token is None:
                break

        # An event no call changed isn't in the list; a call naming it still needs it, to say mismatch, not missing.
        named_ids = set()
        if setup.lookup_field is not None:
            lookup_columns = tuple(setup.lookup_field)
            named_ids = {key[0] for key in keys.get(lookup_columns, ())}
        for event_id in sorted(named_ids - events.keys()):
            limiter.wait()
            try:
                events[event_id] = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
            except HttpError as e:
                if e.resp.status not in (404, 410):
                    raise
    except HttpError as e:
        raise LiveError(f"couldn't read the calendar in {env}: HTTP {e.resp.status}") from None
    return [_as_row(event) for event in events.values()]


def _as_row(event):
    start = event.get("start") or {}
    end = event.get("end") or {}
    # A list, so an expected email matches when it's any one of the guests.
    emails = [attendee["email"] for attendee in event.get("attendees", []) if attendee.get("email")]
    return {
        "id": event["id"],
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "title": event.get("summary"),
        "attendee_email": emails,
        "attendee_emails": emails,
        "last_modified": event.get("updated"),
        "status": event.get("status"),
    }
