"""The look-back report as plain text and as an HTML page, both built from one list of blocks, and a brief
without values for the command line."""
import html
import math
from collections import Counter
from pathlib import Path

from .compare import time_order
from .normalize import parse_time

# The per-agent table's columns: each status, with duplicates counted in their own column whatever their status.
COLUMNS = ("verified", "mismatch", "missing", "duplicate", "ambiguous", "unchecked")
VERIFIED_EXAMPLES = 3


def _show(value):
    """A value as printed: text trimmed, so a stray space in the data doesn't end the line."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(_show(item)) for item in value)
    return value.strip() if isinstance(value, str) else value


def _values(values):
    return "  ".join(f"{column}={_show(value)}" for column, value in values.items())


def _in_expected_zone(expected, got):
    """got written in expected's timezone, when both are instants, so the two read side by side:
    "expected 14:00Z, got 15:00Z" rather than "expected 14:00Z, got 10:00-05:00".
    """
    a, b = parse_time(expected), parse_time(got)
    if a is None or b is None or a.tzinfo is None or b.tzinfo is None:
        return got
    shown = b.astimezone(a.tzinfo).isoformat()
    return shown[:-6] + "Z" if expected.strip().endswith("Z") and shown.endswith("+00:00") else shown


def _diff_text(verdict):
    return "; ".join(f"{d.column}: expected {_show(d.expected)}, got {_show(_in_expected_zone(d.expected, d.got))}"
                     for d in verdict.diff)


def _table_rows(verdicts):
    """[agent, one count per column of COLUMNS] per agent."""
    rows = []
    for agent in sorted({verdict.action.agent for verdict in verdicts}):
        mine = [_column(verdict) for verdict in verdicts if verdict.action.agent == agent]
        rows.append([agent, *(mine.count(column) for column in COLUMNS)])
    return rows


def _column(verdict):
    return "duplicate" if verdict.duplicate_of is not None else verdict.status


def _table(rows):
    width = max([len("agent"), *(len(row[0]) for row in rows)])
    lines = ["agent".ljust(width) + "".join(f"  {column}" for column in COLUMNS)]
    for agent, *counts in rows:
        lines.append(agent.ljust(width) + "".join(f"  {n:>{len(column)}}" for n, column in zip(counts, COLUMNS)))
    return lines


def _line(call_id, label, *parts):
    """One call's line, as its parts: the call id, a label, then what was found."""
    return [str(call_id), str(label), *(str(part) for part in parts if part)]


def _needs_attention(verdict):
    return verdict.status in ("mismatch", "missing") or verdict.duplicate_of is not None


def _attention_lines(verdict):
    call_id = verdict.action.call_id
    if verdict.status == "mismatch":
        yield _line(call_id, verdict.reason or "mismatch", _diff_text(verdict), *verdict.notes)
    elif verdict.status == "missing":
        yield _line(call_id, "missing", verdict.reason)
    if verdict.duplicate_of is not None:
        key = ", ".join(f"{column}={_show(value)}" for column, value in verdict.key.items())
        yield _line(call_id, "duplicate", f"same record as {verdict.duplicate_of} ({key})")


def _example_line(verdict):
    found = f"found by {', '.join(verdict.key)}" if verdict.found_by_fields else _values(verdict.key)
    return _line(verdict.action.call_id, found, _values(verdict.matched), *verdict.notes)


def _sample_sentence(attention, judged):
    """How often the agent's calls fail, from k misses in n calls; with none, the rule of three's bound."""
    if not judged:
        return "No tool call could be checked."
    if attention:
        return f"{attention} of {judged} checked tool calls need attention ({100 * attention / judged:.0f}%)."
    return f"No misses in {judged} tool calls: fewer than about 1 in {math.ceil(judged / 3)} fail."


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _counted(verdicts):
    """What was counted: tool calls, and the platform's calls they came in when the export names them."""
    counted = _plural(len(verdicts), "tool call")
    calls = {verdict.action.trace_id for verdict in verdicts if verdict.action.trace_id}
    if calls:
        counted += f" in {_plural(len(calls), 'call')}"
    return counted


def _window(verdicts, checked_at):
    checked = f"checked at {checked_at:%Y-%m-%d %H:%M} UTC"
    if not verdicts:
        return f"No tool calls, {checked}."
    by_time = sorted((v.action for v in verdicts), key=time_order)
    return f"{_counted(verdicts)} from {by_time[0].time} to {by_time[-1].time}, {checked}."


def _not_checked(skipped):
    """Calls of tools the setup doesn't check (read-only tools, usually), once per tool."""
    tools = Counter(v.action.tool for v in skipped)
    return ", ".join(f"{tool} \u00d7{n}" for tool, n in sorted(tools.items()))


def blocks(verdicts, checked_at, pulled=None):
    """The report for one look-back run as blocks; checked_at is a UTC datetime. pulled: what was pulled
    from a platform, when the calls came from one.

    ("lead", [sentences]), ("table", heading, rows), ("lines", heading, [[call id, label, part, ...]], tone: bad, warn, muted or ok),
    ("text", sentence). Calls of tools with no check in the setup are listed once at the end and left
    out of everything else.
    """
    skipped = [verdict for verdict in verdicts if verdict.no_setup]
    verdicts = [verdict for verdict in verdicts if not verdict.no_setup]
    lead = []
    if verdicts and all(v.status == "verified" and not _needs_attention(v) for v in verdicts):
        lead.append("The checked tool call passed." if len(verdicts) == 1
                    else f"All {len(verdicts)} checked tool calls passed.")
    if pulled is not None:
        lead.append(pulled.summary())
    lead.append(_window(verdicts, checked_at))
    out = [("lead", lead), ("table", "Results per agent", _table_rows(verdicts))]

    attention = [verdict for verdict in verdicts if _needs_attention(verdict)]
    if attention:
        out.append(("lines", "Needs attention", [line for v in attention for line in _attention_lines(v)], "bad"))

    ambiguous = [verdict for verdict in verdicts if verdict.status == "ambiguous"]
    if ambiguous:
        out.append(("lines", "Changed by someone else after the call (not counted against the agent)",
                    [_line(v.action.call_id, v.reason, _diff_text(v), *v.notes) for v in ambiguous], "warn"))

    unchecked = [verdict for verdict in verdicts if verdict.status == "unchecked"]
    if unchecked:
        out.append(("lines", "Couldn't check", [_line(v.action.call_id, v.reason) for v in unchecked], "muted"))

    verified = [v for v in verdicts if v.status == "verified" and not _needs_attention(v)][:VERIFIED_EXAMPLES]
    if verified:
        out.append(("lines", "Verified examples", [_example_line(v) for v in verified], "ok"))

    # The rate is over the calls we could judge, and every call that needs attention is one of them.
    judged = [verdict for verdict in verdicts
              if verdict.status in ("verified", "mismatch", "missing") or _needs_attention(verdict)]
    out.append(("text", _sample_sentence(len(attention), len(judged))))
    if skipped:
        out.append(("text", f"Not checked (no setup for these tools): {_not_checked(skipped)}"))
    read = f"calls from {pulled.platform.capitalize()} and the records" if pulled is not None else "these files"
    out.append(("text", f"Verilays only read {read}. It never called the agent's tools."))
    return out


def render(verdicts, checked_at, pulled=None):
    """The report as plain text, as the command line prints it."""
    lines = []
    for block in blocks(verdicts, checked_at, pulled=pulled):
        kind = block[0]
        if kind == "lead":
            lines += block[1]
        elif kind == "table":
            lines += ["", block[1], *_table(block[2])]
        elif kind == "lines":
            lines += ["", block[1], *("  ".join(parts) for parts in block[2])]
        else:
            lines += ["", block[1]]
    return "\n".join(lines)


def _row_tone(section_tone, label):
    """A row's color: green only for verified, orange only for a mismatch, red for missing and duplicate."""
    if section_tone == "bad":
        return "missing" if label in ("missing", "duplicate") else "mismatch"
    return {"ok": "verified"}.get(section_tone, "muted")


def render_html(verdicts, checked_at, pulled=None):
    """The same report as a page that opens on its own: every sentence and line of the text, with the
    table and one row per call in cards, and the styles inline.
    """
    e = html.escape
    lead, out = [], []
    for block in blocks(verdicts, checked_at, pulled=pulled):
        kind = block[0]
        if kind == "lead":
            lead += [f'<p class="vl-sub">{e(sentence)}</p>' for sentence in block[1]]
        elif kind == "table":
            head = "".join(f"<th>{e(name)}</th>" for name in ("agent", *COLUMNS))
            rows = []
            for agent, *counts in block[2]:
                cells = "".join(f'<td class="{"vl-n-" + column if n else "vl-zero"}" data-label="{column}">{n}</td>'
                                for column, n in zip(COLUMNS, counts))
                rows.append(f"<tr><th>{e(agent)}</th>{cells}</tr>")
            out.append(f'<section class="vl-card"><h2>{e(block[1])}</h2><div class="vl-scroll"><table class="vl-table">'
                       f"<thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div></section>")
        elif kind == "lines":
            heading, lines, tone = block[1], block[2], block[3]
            items = []
            for call_id, label, *parts in lines:
                row_tone = _row_tone(tone, label)
                call = f'<span class="vl-id">{e(call_id)}</span>'
                # A verified example's label is the lookup, so it reads as text and the pill says verified.
                if tone == "ok":
                    what = " ".join(e(part) for part in (label, *parts))
                    items.append(f'<li class="vl-row vl-{row_tone}">{call}<span class="vl-what">{what}</span>'
                                 f'<span class="vl-pill">verified</span></li>')
                else:
                    what = " ".join(e(part) for part in parts)
                    items.append(f'<li class="vl-row vl-{row_tone}">{call}<span class="vl-pill">{e(label)}</span>'
                                 f'<span class="vl-what">{what}</span></li>')
            hot = " vl-hot" if tone == "bad" else ""
            out.append(f'<section class="vl-card{hot}"><h2>{e(heading)}</h2><ul class="vl-rows">{"".join(items)}</ul></section>')
        else:
            out.append(f'<p class="vl-text">{e(block[1])}</p>')
    out.append('<p class="vl-next">This looked back at past calls. From now on, the decorator and the worker'
               ' check every action as it happens.</p>')
    style = Path(__file__).with_name("report.css").read_text(encoding="utf-8")
    logo = ('<svg viewBox="0 0 100 100" width="22" height="22" aria-hidden="true">'
            '<path d="M14 52 L38 74 L80 28" fill="none" stroke="#1F2A44" stroke-width="13" stroke-linecap="round" stroke-linejoin="round"/>'
            '<path d="M88.7,9.9 Q90.4,16.7 97.2,18.4 Q90.4,20.1 88.7,26.9 Q87.0,20.1 80.2,18.4 Q87.0,16.7 88.7,9.9Z" fill="#F2A33B"/></svg>')
    page = "\n".join([
        '<!doctype html>', '<html lang="en">', '<head>', '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>Verilays report {checked_at:%Y-%m-%d}</title>", f"<style>\n{style}</style>", "</head>", "<body>",
        '<main class="vl-page">',
        '<h1>What the agent said it did,<br><span class="vl-accent">checked against the records.</span></h1>',
        *lead, *out,
        f'<footer class="vl-foot"><span>verilays lookback · {checked_at:%Y-%m-%d}</span>'
        f'<span class="vl-brand">{logo}verilays</span></footer>',
        "</main>", "</body>", "</html>", "",
    ])
    return page


def _catch_line(verdict):
    """One catch with no values: the tool, when, what was wrong, and which columns differed."""
    parts = [verdict.action.tool]
    when = parse_time(verdict.action.time)
    if when is not None:
        parts.append(f"{when.day} {when:%b %H:%M}")
    if verdict.status == "mismatch":
        parts.append(verdict.reason or "mismatch")
        if verdict.diff:
            parts.append(f"{', '.join(d.column for d in verdict.diff)} differed")
    elif verdict.status == "missing":
        parts += ["missing", verdict.reason]
    if verdict.duplicate_of is not None:
        parts += ["duplicate", "same record as an earlier call"]
    return " \u00b7 ".join(parts)


def render_brief(verdicts, report_path):
    """What the command line prints: counts and one line per catch, with none of the calls' or records'
    values (no names, emails or times as written), and where the full report is.
    """
    verdicts = [verdict for verdict in verdicts if not verdict.no_setup]
    counts = Counter(_column(verdict) for verdict in verdicts)
    found = ", ".join(f"{counts[column]} {column}" for column in COLUMNS if counts[column])
    lines = [f"{_counted(verdicts)} checked: {found or 'nothing to check'}."]
    lines += [_catch_line(verdict) for verdict in verdicts if _needs_attention(verdict)]
    lines.append(f"Full report, with values: {report_path}")
    return "\n".join(lines)
