"""Sends every final verdict to the URL in VERILAYS_CLOUD_URL, as a JSON POST.

Unlike the webhook, which sends only final failures with the saved params and
result for a person's Slack, the cloud gets every verdict — verified included —
with only what was checked: no params, no result, no text.
"""
import json
import urllib.request

ENV = "VERILAYS_CLOUD_URL"

# A down cloud must not hold up the worker for long.
TIMEOUT_SECONDS = 5


def payload(row):
    """The verdict, small: what was checked and how it came out, never the
    tool's arguments or return value. run_id and span_id are null outside a trace.
    checked_at is when the verdict was last set."""
    return {
        "action_id": row["action_id"],
        "tool_name": row["action_type"],
        "system": row["system"],
        "status": row["status"],
        "evidence": row["evidence"],
        "error": row["error"],
        "checker_version": row["checker_version"],
        "run_id": row["run_id"],
        "span_id": row["span_id"],
        "duplicate_of": row["duplicate_of"],
        "attempts": row["attempts"],
        "created_at": row["created_at"],
        "deadline_at": row["deadline_at"],
        "checked_at": row["updated_at"],
    }


def send(url, row):
    """POST the row's payload to url. Raises if the cloud doesn't answer with a 2xx in time."""
    # uuids and timestamps are sent as their str().
    body = json.dumps(payload(row), default=str).encode()
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    # urlopen raises HTTPError on a non-2xx answer.
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
        pass
