"""`verilays lookback --from`: Retell, Vapi and Langfuse faked at the HTTP boundary.

The fake (examples/lookback/fake_platforms.py) serves Sunrise Dental's calls.json in each platform's own
shape, so a pull must give the same verdicts as calls.json read from the file. The clock is set to
10 December 2026, so the clinic's calls (7 and 8 December) are inside the 7-day window.
"""
import importlib.util
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from verilays.cli import main
from verilays.lookback import load_actions, load_records, read_setup, run_lookback
from verilays.lookback import pull as pull_module
from verilays.lookback.pull import PullError, parse_moment, pull
from verilays.lookback.rate import RateLimiter

KIT = Path(__file__).parents[2] / "examples" / "lookback"
CHECK = ["--records", str(KIT / "calendar.ics"), "--setup", str(KIT / "setup.yaml")]
NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
DEC_3_MS = 1796256000000  # NOW minus 7 days
DEC_8_MS = 1796688000000

_spec = importlib.util.spec_from_file_location("fake_platforms", KIT / "fake_platforms.py")
fake_platforms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake_platforms)


@pytest.fixture
def fake(monkeypatch):
    """Start the fake; returns a function that starts it with options and gives its request log."""
    servers = []

    def start(**options):
        server, served, base = fake_platforms.start(**options)
        servers.append(server)
        for name, value in fake_platforms.env(base).items():
            monkeypatch.setenv(name, value)
        return served

    monkeypatch.setattr(pull_module, "_now", lambda: NOW)
    monkeypatch.setattr(pull_module, "RateLimiter", lambda: RateLimiter(per_second=None))
    yield start
    for server in servers:
        server.shutdown()


def run(*args):
    return CliRunner().invoke(main, ["lookback", *args])


def verdicts_of(actions):
    records = load_records(KIT / "calendar.ics")
    setups = read_setup((KIT / "setup.yaml").read_text())
    verdicts = run_lookback(actions, records, setups)
    return {v.action.call_id: (v.status, v.reason, v.duplicate_of) for v in verdicts if not v.no_setup}


def retell_call(call_id, start_ms, tool_call_id):
    """A Retell call with one create_booking."""
    arguments = {"start_time": "2026-12-09T10:00:00Z"}
    transcript = [
        {"role": "tool_call_invocation", "tool_call_id": tool_call_id, "name": "create_booking",
         "arguments": json.dumps(arguments)},
        {"role": "tool_call_result", "tool_call_id": tool_call_id, "content": json.dumps({"event_id": "e1"})},
    ]
    return {"call_id": call_id, "agent_id": "agent_a", "start_timestamp": start_ms,
            "transcript_with_tool_calls": transcript}


@pytest.mark.parametrize("platform", ["retell", "vapi", "langfuse"])
def test_pulling_gives_the_same_verdicts_as_the_sunrise_dental_files(fake, platform):
    fake()

    pulled = pull(platform)

    from_file = verdicts_of(load_actions(KIT / "calls.json"))
    assert verdicts_of(pulled.actions) == from_file
    assert from_file["tc_03a"] == ("mismatch", "", None)
    assert pulled.complete


def test_lookback_from_a_platform_prints_the_report(fake):
    fake()

    result = run("--from", "vapi", *CHECK)

    assert result.exit_code == 0, result.output
    assert "missing · not found" in result.output


def test_a_refused_key_stops_and_names_the_variable_not_the_value(fake, monkeypatch):
    fake()
    monkeypatch.setenv("RETELL_API_KEY", "bad")

    result = run("--from", "retell", *CHECK)

    assert result.exit_code != 0
    assert "RETELL_API_KEY" in result.output
    assert "bad" not in result.output.replace("RETELL_API_KEY", "")


def test_a_missing_key_names_the_variable_to_set(fake, monkeypatch):
    fake()
    monkeypatch.delenv("LANGFUSE_SECRET_KEY")

    with pytest.raises(PullError, match="LANGFUSE_SECRET_KEY"):
        pull("langfuse")


@pytest.mark.parametrize("platform", ["retell", "vapi"])
def test_a_call_that_cant_be_fetched_is_unchecked_and_the_rest_are_checked(fake, platform):
    fake(fail=["call_03"], empty=["call_05"])

    pulled = pull(platform)

    got = verdicts_of(pulled.actions)
    assert got["call_03"][0] == "unchecked"
    assert got["call_05"][0] == "unchecked"
    assert "tc_03a" not in got and "tc_05a" not in got
    assert got["tc_04a"] == ("missing", "not found", None)


def test_the_platform_is_never_asked_for_more_than_the_last_7_days(fake):
    served = fake()

    pull("retell")

    [body] = [body for method, path, body in served.requests if path.endswith("list-calls")]
    assert body["filter_criteria"]["start_timestamp"]["value"] == [DEC_3_MS, int(NOW.timestamp() * 1000)]


@pytest.mark.parametrize("since", ["8d", "2026-12-02T23:59:00Z"])
def test_a_since_older_than_7_days_is_refused_before_any_request(fake, since):
    served = fake()

    result = run("--from", "retell", "--since", since, *CHECK)

    assert result.exit_code != 0
    assert served.requests == []


def test_since_narrows_the_window(fake):
    fake()

    pulled = pull("retell", since="2026-12-08")

    # Calls 1-3 were on 7 December.
    assert pulled.taken == 5
    assert "tc_01b" not in verdicts_of(pulled.actions)


@pytest.mark.parametrize("args", [["--actions", str(KIT / "calls.json"), "--from", "retell"], [],
                                  ["--actions", str(KIT / "calls.json"), "--since", "2d"]])
def test_actions_and_from_are_one_of(fake, args):
    fake()

    result = run(*args, *CHECK)

    assert result.exit_code == 2


@pytest.mark.parametrize("platform", ["retell", "langfuse"])
def test_every_page_of_the_list_is_followed(fake, platform):
    fake(page_size=3)

    pulled = pull(platform)

    assert verdicts_of(pulled.actions) == verdicts_of(load_actions(KIT / "calls.json"))


def test_vapi_pages_back_and_keeps_calls_created_at_the_same_instant(fake, monkeypatch):
    monkeypatch.setattr(pull_module, "VAPI_PAGE", 3)
    calls = [retell_call(f"c{n}", DEC_8_MS + ms, f"tc_{n}") for n, ms in enumerate([5000, 4000, 3000, 3000, 1000])]
    served = fake(calls=calls, page_size=3)

    pulled = pull("vapi")

    fetched = sorted(path.rsplit("/", 1)[1] for method, path, _ in served.requests if path.startswith("/vapi/call/"))
    assert fetched == ["c0", "c1", "c2", "c3", "c4"]
    assert pulled.complete


def test_when_langfuse_stops_scanning_early_the_pull_is_not_complete(fake, monkeypatch):
    monkeypatch.setattr(pull_module, "LANGFUSE_MAX_SCAN", 4)
    fake(page_size=3)

    pulled = pull("langfuse")

    assert not pulled.complete


def test_requests_are_spaced_by_the_rate(fake):
    fake()

    started = time.monotonic()
    pull("retell", limiter=RateLimiter(per_second=10))

    # One list and eight calls fetched: nine requests at 10 a second take at least 0.8 s.
    assert time.monotonic() - started >= 0.8


def test_since_takes_minutes_hours_days_weeks_and_iso_times():
    assert parse_moment("7d", NOW) == datetime(2026, 12, 3, tzinfo=timezone.utc)
    assert parse_moment("12h", NOW) == datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
    assert parse_moment("1w", NOW) == datetime(2026, 12, 3, tzinfo=timezone.utc)
    assert parse_moment("30m", NOW) == datetime(2026, 12, 9, 23, 30, tzinfo=timezone.utc)
    assert parse_moment("2026-12-08", NOW) == datetime(2026, 12, 8, tzinfo=timezone.utc)
    with pytest.raises(PullError):
        parse_moment("last week", NOW)
