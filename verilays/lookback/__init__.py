"""Look-back: check past tool calls against the records as they are now, from files.

Standard library and PyYAML; reading Excel needs the excel extra.
"""
from .compare import mark_duplicates, run_lookback
from .csv_io import FileError, read_actions, read_records
from .guess import draft_setup, render_draft, summarize_tools
from .load import load_actions, load_records
from .report_text import render, render_brief, render_html
from .setup_yaml import read_columns, read_setup
from .types import Action, FieldDiff, ToolSetup, Verdict

__all__ = [
    "Action", "FieldDiff", "FileError", "ToolSetup", "Verdict",
    "draft_setup", "load_actions", "load_records", "mark_duplicates",
    "read_actions", "read_columns", "read_records", "read_setup",
    "render", "render_brief", "render_draft", "render_html", "run_lookback", "summarize_tools",
]
