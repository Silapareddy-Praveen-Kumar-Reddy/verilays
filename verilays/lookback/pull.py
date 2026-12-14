"""Pull the last 7 days of calls straight from Retell, Vapi or Langfuse, with the team's own key.

Only reads: it lists the calls in the window, then gets each one, at about 5 requests a second.
The window is never longer than 7 days back from now; --since and --until may narrow it.

Keys come from environment variables and are never printed:
    Retell     RETELL_API_KEY
    Vapi       VAPI_API_KEY (the private key)
    Langfuse   LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, and LANGFUSE_BASE_URL or LANGFUSE_HOST
Each platform's address can be changed with RETELL_BASE_URL / VAPI_BASE_URL (tests point them at a fake).
"""
import base64
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .compare import time_order
from .langfuse import read_langfuse_actions
from .rate import RateLimiter
from .retell import read_retell_actions
from .types import Action
from .vapi import read_vapi_actions

PLATFORMS = ("retell", "vapi", "langfuse")
WINDOW = timedelta(days=7)
TIMEOUT_SECONDS = 15
# Langfuse lists every TOOL observation in the window; stop scanning after this many.
LANGFUSE_MAX_SCAN = 5000
NOT_FETCHED = "(call not fetched)"


class PullError(Exception):
    """The pull can't start or list calls (no key, refused key, platform down); the message says why."""


class _HttpError(Exception):
    def __init__(self, status, text):
        super().__init__(f"HTTP {status}: {text[:200]}" if status else text)
        self.status = status


class _Http:
    def __init__(self, limiter, headers):
        self.limiter = limiter
        self.headers = {"Accept": "application/json", **headers}

    def _send(self, request):
        self.limiter.wait()
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as e:
            raise _HttpError(e.code, e.read().decode("utf-8", "replace")) from e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            raise _HttpError(None, f"couldn't reach {request.full_url.split('?')[0]}: {e}") from e
        except json.JSONDecodeError as e:
            raise _HttpError(None, f"the answer wasn't JSON: {e}") from e

    def get(self, url, params=None):
        if params:
            url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
        return self._send(urllib.request.Request(url, headers=self.headers))

    def post(self, url, body):
        headers = {**self.headers, "Content-Type": "application/json"}
        return self._send(urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers))


@dataclass
class Pulled:
    """What a pull got: the actions, and the window for the report's first lines."""
    platform: str
    actions: list
    since: datetime
    until: datetime
    # Calls (Retell, Vapi) or tool calls (Langfuse) taken.
    taken: int
    # False when the listing stopped before the window's start, so the window may hold more.
    complete: bool
    unit: str

    def summary(self):
        window = f"{_iso(self.since)} to {_iso(self.until)}"
        if self.complete:
            took = f"checked all {self.taken} {self.unit}"
        else:
            took = f"checked the latest {self.taken} {self.unit} (the window may hold more)"
        failed = sum(1 for action in self.actions if action.fetch_error)
        tail = f"; {failed} couldn't be fetched" if failed else ""
        return f"Pulled from {self.platform.capitalize()}, {window}: {took}{tail}."


def _now():
    return datetime.now(timezone.utc)


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ms(moment):
    return int(moment.timestamp() * 1000)


def parse_moment(text, now):
    """"7d" (or 30m, 12h, 1w) → that long before now; an ISO time as is (UTC when it has no zone)."""
    units = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    match = re.fullmatch(r"\s*(\d+)\s*([mhdw])\s*", str(text))
    if match:
        unit = units[match[2]]
        return now - timedelta(**{unit: int(match[1])})
    try:
        moment = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        raise PullError(f"a time must be a duration like 7d or an ISO time, got {text!r}") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _window(since, until, now):
    """(since, until) as datetimes, inside the last 7 days. Refuses a since older than that."""
    earliest = now - WINDOW
    since = parse_moment(since, now) if since else earliest
    until = min(parse_moment(until, now), now) if until else now
    if since < earliest:
        raise PullError(f"--since {_iso(since)} is more than 7 days back: the look-back checks the last"
                        " 7 days only")
    if since >= until:
        raise PullError(f"the window is empty: since {_iso(since)} isn't before until {_iso(until)}")
    return since, until


def _key(name, platform):
    value = os.environ.get(name)
    if not value:
        raise PullError(f"{name} is not set: set it to the team's {platform} key to pull calls from {platform}")
    return value


def _not_fetched(call_id, agent, time, error):
    """A call listed but not fetched: one unchecked action with the reason, and the run carries on."""
    return Action(call_id=str(call_id), time=time or "", agent=agent or "", tool=NOT_FETCHED, arguments={},
                  fetch_error=str(error))


def _listing_failed(platform, env_names, error):
    """Names the key's variable, never its value."""
    if error.status in (401, 403):
        return PullError(f"{platform} refused the key in {env_names} (HTTP {error.status}). Check it's the"
                         " right key and can read calls.")
    return PullError(f"couldn't list {platform} calls: {error}")


def _read_call(reader, call):
    """One fetched call as actions; an answer that isn't a call is that call's fetch error, not the run's."""
    if not isinstance(call, dict):
        raise _HttpError(None, f"the answer wasn't a call (got {type(call).__name__})")
    try:
        return reader(call)
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise _HttpError(None, f"couldn't read the call: {e!r}") from e


def _pull_retell(http, since, until):
    base = os.environ.get("RETELL_BASE_URL", "https://api.retellai.com").rstrip("/")
    criteria = {"start_timestamp": {"type": "range", "op": "bt", "value": [_ms(since), _ms(until)]}}
    body = {"filter_criteria": criteria, "sort_order": "descending", "limit": 1000}
    listed = []
    try:
        while True:
            page = http.post(f"{base}/v3/list-calls", body)
            listed += page.get("items") or []
            if not page.get("has_more") or not page.get("pagination_key"):
                break
            body = {**body, "pagination_key": page["pagination_key"]}
    except _HttpError as e:
        raise _listing_failed("Retell", "RETELL_API_KEY", e) from e

    actions = []
    for call in listed:
        call_id = call.get("call_id")
        quoted = urllib.parse.quote(str(call_id), safe="")
        try:
            full = http.get(f"{base}/v2/get-call/{quoted}")
            actions += _read_call(read_retell_actions, full)
        except _HttpError as e:
            started = call.get("start_timestamp")
            time = _iso(datetime.fromtimestamp(started / 1000, tz=timezone.utc)) if started else ""
            actions.append(_not_fetched(call_id, call.get("agent_id"), time, e))
    return actions, len(listed), True


VAPI_PAGE = 1000


def _list_vapi(http, base, since, until):
    """The calls in the window, newest first, page by page: each next page goes back from the last one's
    oldest call, that instant included (calls created in the same millisecond may not all have fit), and
    repeats are dropped. Returns (calls, complete): complete when the list reached the window's start.
    """
    calls, seen = [], set()
    end = {"createdAtLt": _iso(until)}
    while True:
        params = {"createdAtGe": _iso(since), **end, "limit": VAPI_PAGE}
        page = http.get(f"{base}/call", params) or []
        new = [call for call in page if call.get("id") not in seen]
        seen.update(call.get("id") for call in new)
        calls += new
        if len(page) < VAPI_PAGE:
            return calls, True
        oldest = min((call.get("createdAt") or "" for call in page), default="")
        if not new or not oldest:
            # A whole page of calls created at one instant: can't page past it without skipping some.
            return calls, False
        end = {"createdAtLe": oldest}


def _pull_vapi(http, since, until):
    base = os.environ.get("VAPI_BASE_URL", "https://api.vapi.ai").rstrip("/")
    try:
        listed, complete = _list_vapi(http, base, since, until)
    except _HttpError as e:
        raise _listing_failed("Vapi", "VAPI_API_KEY", e) from e

    actions = []
    for call in listed:
        quoted = urllib.parse.quote(str(call.get("id")), safe="")
        try:
            full = http.get(f"{base}/call/{quoted}")
            actions += _read_call(read_vapi_actions, full)
        except _HttpError as e:
            actions.append(_not_fetched(call.get("id"), call.get("assistantId"), call.get("createdAt"), e))
    return actions, len(listed), complete


def _pull_langfuse(http, since, until):
    base = (os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST")
            or "https://cloud.langfuse.com").rstrip("/")
    params = {"fromStartTime": _iso(since), "toStartTime": _iso(until), "fields": "core,basic,io",
              "type": "TOOL", "limit": 1000}
    kept, cursor, complete = [], None, True
    try:
        while True:
            page_params = {**params, "cursor": cursor} if cursor else params
            page = http.get(f"{base}/api/public/v2/observations", page_params)
            kept += page.get("data") or []
            cursor = (page.get("meta") or {}).get("cursor")
            if not cursor:
                break
            if len(kept) >= LANGFUSE_MAX_SCAN:
                complete = False
                break
    except _HttpError as e:
        raise _listing_failed("Langfuse", "LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY", e) from e
    return read_langfuse_actions(kept), len(kept), complete


def pull(platform, since=None, until=None, limiter=None):
    """The platform's calls in the window as actions. since/until: "2d" or an ISO time, inside the last
    7 days; None is the window's edge. Raises PullError when it can't list them.
    """
    since, until = _window(since, until, _now())
    limiter = limiter or RateLimiter()
    if platform == "retell":
        http = _Http(limiter, {"Authorization": f"Bearer {_key('RETELL_API_KEY', 'Retell')}"})
        actions, taken, complete = _pull_retell(http, since, until)
        unit = "calls"
    elif platform == "vapi":
        http = _Http(limiter, {"Authorization": f"Bearer {_key('VAPI_API_KEY', 'Vapi')}"})
        actions, taken, complete = _pull_vapi(http, since, until)
        unit = "calls"
    elif platform == "langfuse":
        pair = f"{_key('LANGFUSE_PUBLIC_KEY', 'Langfuse')}:{_key('LANGFUSE_SECRET_KEY', 'Langfuse')}"
        token = base64.b64encode(pair.encode()).decode()
        http = _Http(limiter, {"Authorization": f"Basic {token}"})
        actions, taken, complete = _pull_langfuse(http, since, until)
        unit = "tool calls"
    else:
        raise PullError(f"unknown platform {platform!r}: use one of {', '.join(PLATFORMS)}")
    # Platforms list newest first; the report and the duplicate check read oldest first, like a file.
    actions.sort(key=time_order)
    return Pulled(platform, actions, since, until, taken, complete, unit)
