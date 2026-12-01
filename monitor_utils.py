from dataclasses import dataclass
from datetime import datetime
import difflib
import html
import os
import sys
import time
import uuid
from zoneinfo import ZoneInfo


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
TORONTO_TZ = ZoneInfo("America/Toronto")


class MonitorError(Exception):
    """Error raised by a monitor handler with an explicit process exit code."""

    def __init__(self, message, exit_code=3):
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class CheckOutcome:
    """Normalized result returned by every monitor handler."""

    changed: bool
    summary: str
    email_subject: str
    email_html: str
    log_note: str
    initial_baseline: bool = False


def now_toronto():
    """Return the current timezone-aware datetime in America/Toronto."""
    return datetime.now(TORONTO_TZ)


def format_toronto_timestamp(dt=None):
    """Format a datetime in Toronto time, e.g. '2026-11-30 09:00 AM EST'."""
    dt = dt or now_toronto()
    return dt.strftime("%Y-%m-%d %I:%M %p %Z")


def write_github_output(name, value):
    """Write a single-line key=value pair to GITHUB_OUTPUT if configured."""
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        clean_value = str(value).replace("\r", " ").replace("\n", " ")
        with open(output_file, "a", encoding="utf-8") as f:
            f.write(f"{name}={clean_value}\n")


def write_github_output_multiline(name, value):
    """Write a multiline value to GITHUB_OUTPUT using a unique heredoc delimiter."""
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        delimiter = f"DELIMITER_{uuid.uuid4().hex}"
        with open(output_file, "a", encoding="utf-8") as f:
            f.write(f"{name}<<{delimiter}\n")
            f.write(f"{value}\n")
            f.write(f"{delimiter}\n")


def fetch_with_retries(url, headers=None, timeout=30, max_retries=3, backoff=2):
    """Fetch a URL via requests.get with exponential backoff retries."""
    import requests

    merged_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        merged_headers.update(headers)

    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(url, headers=merged_headers, timeout=timeout)
            response.raise_for_status()
            return response
        except Exception as exc:
            last_exc = exc
            print(
                f"Warning: Attempt {attempt} to fetch {url} failed: {exc}",
                file=sys.stderr,
            )
            if attempt < max_retries:
                sleep_time = backoff ** attempt
                print(f"Retrying in {sleep_time} seconds...", file=sys.stderr)
                time.sleep(sleep_time)
    raise MonitorError(f"Failed to fetch {url}: {last_exc}", exit_code=2) from last_exc


def get_html_diff(old_lines, new_lines):
    """Render a unified diff between two line lists as styled HTML."""
    diff = difflib.unified_diff(old_lines, new_lines, lineterm="")
    html_lines = []

    diff_list = list(diff)
    if len(diff_list) > 2:
        diff_list = diff_list[2:]

    for line in diff_list:
        if line.startswith("+"):
            escaped = html.escape(line[1:])
            html_lines.append(
                f'<div style="color: #2e7d32; background-color: #e8f5e9; padding: 2px 5px; font-family: monospace; white-space: pre-wrap;">+ {escaped}</div>'
            )
        elif line.startswith("-"):
            escaped = html.escape(line[1:])
            html_lines.append(
                f'<div style="color: #c62828; background-color: #ffebee; padding: 2px 5px; font-family: monospace; white-space: pre-wrap;">- {escaped}</div>'
            )
        elif line.startswith("@@"):
            escaped = html.escape(line)
            html_lines.append(
                f'<div style="color: #1565c0; font-style: italic; margin-top: 10px; font-family: monospace; white-space: pre-wrap;">{escaped}</div>'
            )
        else:
            context = line[1:] if line.startswith(" ") else line
            escaped = html.escape(context)
            html_lines.append(
                f'<div style="color: #555555; padding: 2px 5px; font-family: monospace; white-space: pre-wrap;">&nbsp;&nbsp;{escaped}</div>'
            )

    return "\n".join(html_lines)
