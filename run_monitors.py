import argparse
import glob
import html
import json
import os
import sys

from monitor_utils import (
    MonitorError,
    format_toronto_timestamp,
    write_github_output,
    write_github_output_multiline,
)

MONITORS_FILE = "monitors.json"
LOG_JSON_FILE = "check_log.json"
LOG_MD_FILE = "CHECK_LOG.md"
MAX_LOG_HISTORY = 100

CRON_LABELS_TORONTO = {
    "0 13 * * *": "Daily 8:00 AM EST (9:00 AM EDT)",
    "0 14 * * 1-5": "Mon–Fri 9:00 AM EST (10:00 AM EDT)",
    "0 21 * * 1-5": "Mon–Fri 4:00 PM EST (5:00 PM EDT)",
}

STATUS_BADGES = {
    "OK": "✅ OK",
    "CHANGED": "🔔 Changed",
    "ERROR": "❌ Error",
}


def load_monitors(path=MONITORS_FILE):
    """Load and validate monitor definitions from monitors.json."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("monitors"), list):
        raise ValueError(f"Invalid {path}: expected top-level 'monitors' list.")

    seen_ids = set()
    seen_state_files = set()
    required_keys = ("id", "name", "type", "state_file")
    for mon in data["monitors"]:
        if not isinstance(mon, dict):
            raise ValueError(f"Invalid monitor entry in {path}: expected object.")
        for key in required_keys:
            if not mon.get(key):
                raise ValueError(f"Monitor entry in {path} missing required '{key}'.")
        mon_id = mon["id"]
        state_file = mon["state_file"]
        if mon_id in seen_ids:
            raise ValueError(f"Duplicate monitor id '{mon_id}' in {path}.")
        if state_file in seen_state_files:
            raise ValueError(
                f"Duplicate state_file '{state_file}' shared across monitors in {path}."
            )
        seen_ids.add(mon_id)
        seen_state_files.add(state_file)

    return data["monitors"]


def schedule_matches(monitor_schedules, event_schedule):
    """Return True if event_schedule matches any cron string in monitor_schedules."""
    if not event_schedule:
        return True
    if event_schedule in monitor_schedules:
        return True

    # Also support comma-separated hour crons (e.g. '0 14,21 * * 1-5')
    event_parts = event_schedule.split()
    if len(event_parts) != 5:
        return False
    for sched in monitor_schedules:
        sched_parts = sched.split()
        if len(sched_parts) != 5:
            continue
        if (
            sched_parts[0] == event_parts[0]
            and sched_parts[2:] == event_parts[2:]
            and event_parts[1] in sched_parts[1].split(",")
        ):
            return True
    return False


def select_monitors(monitors, schedule=None, monitor_id=None):
    """Filter enabled monitors by explicit ID or GitHub Actions schedule cron."""
    selected = []
    target_id = (monitor_id or "").strip()
    if target_id.lower() == "all":
        target_id = ""

    for mon in monitors:
        if not mon.get("enabled", True):
            continue
        if target_id:
            if mon["id"] == target_id:
                selected.append(mon)
        elif schedule:
            if schedule_matches(mon.get("schedules", []), schedule):
                selected.append(mon)
        else:
            selected.append(mon)

    if target_id and not selected:
        raise ValueError(
            f"Monitor ID '{target_id}' not found or is disabled in monitors.json."
        )
    return selected


def build_matrix_payload(selected_monitors):
    """Build GitHub Actions matrix JSON and emit workflow outputs."""
    include = [
        {
            "id": mon["id"],
            "name": mon["name"],
            "state_file": mon["state_file"],
        }
        for mon in selected_monitors
    ]
    has_monitors = "true" if include else "false"
    write_github_output("has_monitors", has_monitors)
    write_github_output("matrix", json.dumps({"include": include}))
    return include


def _write_result_file(result_file, payload):
    if not result_file:
        return
    parent = os.path.dirname(result_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(result_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def run_single_monitor(monitor, result_file=None, send_test_email=False):
    """Execute one monitor handler, emit GitHub outputs, and save structured result."""
    from checkers import HANDLERS

    monitor_id = monitor["id"]
    monitor_name = monitor["name"]
    monitor_type = monitor["type"]
    state_file = monitor["state_file"]
    timestamp = format_toronto_timestamp()

    handler = HANDLERS.get(monitor_type)
    if not handler:
        msg = f"Unknown monitor type '{monitor_type}' for '{monitor_id}'."
        _write_result_file(
            result_file,
            {
                "id": monitor_id,
                "name": monitor_name,
                "status": "ERROR",
                "timestamp": timestamp,
                "note": msg,
                "exit_code": 3,
            },
        )
        print(f"Error: {msg}", file=sys.stderr)
        return 3

    try:
        outcome = handler(monitor)
    except MonitorError as exc:
        _write_result_file(
            result_file,
            {
                "id": monitor_id,
                "name": monitor_name,
                "status": "ERROR",
                "timestamp": timestamp,
                "note": str(exc),
                "exit_code": exc.exit_code,
            },
        )
        print(f"Error ({monitor_id}): {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        _write_result_file(
            result_file,
            {
                "id": monitor_id,
                "name": monitor_name,
                "status": "ERROR",
                "timestamp": timestamp,
                "note": f"Unexpected error: {exc}",
                "exit_code": 1,
            },
        )
        print(f"Error ({monitor_id}): Unexpected failure: {exc}", file=sys.stderr)
        return 1

    status_label = "CHANGED" if outcome.changed else "OK"
    _write_result_file(
        result_file,
        {
            "id": monitor_id,
            "name": monitor_name,
            "status": status_label,
            "timestamp": timestamp,
            "note": outcome.log_note,
            "exit_code": 0,
        },
    )

    state_changed = outcome.changed or outcome.initial_baseline
    subject_prefix = monitor.get("email_subject_prefix", f"{monitor_name} Alert")
    if send_test_email and not outcome.changed:
        email_subject = f"{subject_prefix}: Test Email"
        email_html = (
            f"<h3>{html.escape(monitor_name)} — Test Email</h3>"
            "<p>This is a manual test email to verify your SMTP configuration. "
            "No actual changes were detected during this check.</p>"
            f"<p><strong>Latest status:</strong> {html.escape(outcome.log_note)}</p>"
        )
    else:
        email_subject = outcome.email_subject
        email_html = outcome.email_html

    write_github_output("changed", "true" if outcome.changed else "false")
    write_github_output("state_changed", "true" if state_changed else "false")
    write_github_output("state_file", state_file)
    write_github_output("summary", outcome.summary)
    write_github_output("email_subject", email_subject)
    write_github_output_multiline("email_html", email_html)
    return 0


def _format_schedules(schedules):
    if not schedules:
        return "Manual only"
    return ", ".join(CRON_LABELS_TORONTO.get(s, f"`{s}` (UTC)") for s in schedules)


def _escape_md_cell(value):
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_check_log_markdown(monitors, log_data):
    """Render CHECK_LOG.md from monitors.json and check_log.json."""
    latest = log_data.get("latest", {})
    history = log_data.get("history", [])
    updated_at = log_data.get("updated_at") or format_toronto_timestamp()

    lines = [
        "# Page Checkers — Check Log",
        "",
        f"_Last updated: **{updated_at}**_",
        "",
        "## Latest Status",
        "",
        "| Monitor | State | Last Checked (Toronto) | Schedule | Details |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]

    for mon in monitors:
        mon_id = mon["id"]
        name = _escape_md_cell(mon["name"])
        enabled = mon.get("enabled", True)
        sched_text = _escape_md_cell(_format_schedules(mon.get("schedules", [])))
        entry = latest.get(mon_id)

        if not enabled:
            state_badge = "⏸️ Disabled"
            checked_at = entry["timestamp"] if entry else "—"
            note = entry["note"] if entry else "Disabled in monitors.json"
        elif entry:
            state_badge = STATUS_BADGES.get(entry.get("status"), entry.get("status", "Unknown"))
            checked_at = entry.get("timestamp", "—")
            note = entry.get("note", "")
        else:
            state_badge = "⏳ Pending"
            checked_at = "Not yet run in unified log"
            note = "Awaiting next scheduled or manual run"

        lines.append(
            f"| **{name}** (`{mon_id}`) | {state_badge} | {_escape_md_cell(checked_at)} | {sched_text} | {_escape_md_cell(note)} |"
        )

    lines.extend(
        [
            "",
            f"## Recent Check History (Newest {MAX_LOG_HISTORY} Runs)",
            "",
            "| Timestamp (Toronto) | Monitor | Result | Details |",
            "| :--- | :--- | :--- | :--- |",
        ]
    )

    if history:
        for item in history:
            badge = STATUS_BADGES.get(item.get("status"), item.get("status", "Unknown"))
            lines.append(
                f"| {_escape_md_cell(item.get('timestamp', '—'))} | "
                f"{_escape_md_cell(item.get('name', item.get('id', '—')))} | "
                f"{badge} | {_escape_md_cell(item.get('note', ''))} |"
            )
    else:
        lines.append("| — | — | — | No unified runs recorded yet. |")

    lines.append("")
    return "\n".join(lines)


def update_check_log(
    monitors_path=MONITORS_FILE,
    results_dir=None,
    expected_matrix_json=None,
    log_json_path=LOG_JSON_FILE,
    log_md_path=LOG_MD_FILE,
):
    """Merge run results into check_log.json and regenerate CHECK_LOG.md."""
    monitors = load_monitors(monitors_path)
    if os.path.exists(log_json_path):
        try:
            with open(log_json_path, "r", encoding="utf-8") as f:
                log_data = json.load(f)
            if not isinstance(log_data, dict):
                log_data = {"latest": {}, "history": []}
        except Exception:
            log_data = {"latest": {}, "history": []}
    else:
        log_data = {"latest": {}, "history": []}

    latest = log_data.setdefault("latest", {})
    history = log_data.setdefault("history", [])

    collected = {}
    if results_dir and os.path.isdir(results_dir):
        for result_path in sorted(glob.glob(os.path.join(results_dir, "**", "*.json"), recursive=True)):
            try:
                with open(result_path, "r", encoding="utf-8") as f:
                    res = json.load(f)
                if isinstance(res, dict) and res.get("id"):
                    collected[res["id"]] = res
            except Exception as exc:
                print(f"Warning: Could not read result file {result_path}: {exc}", file=sys.stderr)

    # Record a failure entry if a matrix job crashed before uploading its result artifact
    if expected_matrix_json:
        try:
            expected_payload = json.loads(expected_matrix_json)
            for item in expected_payload.get("include", []):
                mon_id = item.get("id")
                if mon_id and mon_id not in collected:
                    collected[mon_id] = {
                        "id": mon_id,
                        "name": item.get("name", mon_id),
                        "status": "ERROR",
                        "timestamp": format_toronto_timestamp(),
                        "note": "Job failed before reporting a check result.",
                        "exit_code": 1,
                    }
        except Exception as exc:
            print(f"Warning: Could not parse expected matrix JSON: {exc}", file=sys.stderr)

    new_entries = []
    for mon in monitors:
        mon_id = mon["id"]
        if mon_id in collected:
            entry = collected[mon_id]
            latest[mon_id] = entry
            new_entries.append(entry)

    # Any collected result whose ID isn't in monitors.json still gets appended safely
    for mon_id, entry in collected.items():
        if not any(m["id"] == mon_id for m in monitors):
            latest[mon_id] = entry
            new_entries.append(entry)

    if new_entries:
        log_data["history"] = (new_entries + history)[:MAX_LOG_HISTORY]

    log_data["updated_at"] = format_toronto_timestamp()

    with open(log_json_path, "w", encoding="utf-8") as f:
        json.dump(log_data, f, indent=2)

    markdown = render_check_log_markdown(monitors, log_data)
    with open(log_md_path, "w", encoding="utf-8") as f:
        f.write(markdown)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(markdown + "\n")

    return log_data, markdown


def mark_step_failure(result_file, monitor_id="", monitor_name=""):
    """Mark an existing check result file as ERROR if a downstream workflow step failed."""
    payload = {
        "id": monitor_id,
        "name": monitor_name or monitor_id,
        "status": "ERROR",
        "timestamp": format_toronto_timestamp(),
        "note": "Email notification or git push step failed — check workflow logs.",
        "exit_code": 1,
    }
    if result_file and os.path.exists(result_file):
        try:
            with open(result_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, dict):
                prev_note = existing.get("note", "")
                payload.update(
                    {
                        "id": existing.get("id", payload["id"]),
                        "name": existing.get("name", payload["name"]),
                        "timestamp": existing.get("timestamp", payload["timestamp"]),
                        "note": (
                            f"Email notification or git push failed after check ({prev_note})"
                            if prev_note
                            else payload["note"]
                        ),
                    }
                )
        except Exception:
            pass
    _write_result_file(result_file, payload)


def main():
    parser = argparse.ArgumentParser(description="Unified page checkers runner.")
    parser.add_argument("--config", default=MONITORS_FILE, help="Path to monitors.json")
    parser.add_argument("--select-matrix", action="store_true", help="Output GitHub Actions matrix JSON")
    parser.add_argument("--schedule", default="", help="GitHub event schedule cron string")
    parser.add_argument("--monitor-id", default="", help="Explicit monitor ID (or 'all')")
    parser.add_argument("--id", dest="run_id", help="Run a single monitor by ID")
    parser.add_argument("--result-file", default="", help="Path to write JSON result summary")
    parser.add_argument("--mark-step-failure", default="", help="Overwrite result file with downstream step error")
    parser.add_argument("--send-test-email", action="store_true", help="Format output for test email")
    parser.add_argument("--update-log", metavar="RESULTS_DIR", help="Update CHECK_LOG.md from result artifacts")
    parser.add_argument("--expected-matrix", default="", help="Matrix JSON from prepare job")
    parser.add_argument("--render-log", action="store_true", help="Render CHECK_LOG.md without adding new entries")
    args = parser.parse_args()

    if args.mark_step_failure:
        mark_step_failure(args.mark_step_failure, monitor_id=args.run_id or "")
        return 0

    if args.select_matrix:
        try:
            monitors = load_monitors(args.config)
            selected = select_monitors(monitors, schedule=args.schedule, monitor_id=args.monitor_id)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 3
        build_matrix_payload(selected)
        return 0

    if args.update_log or args.render_log:
        update_check_log(
            monitors_path=args.config,
            results_dir=args.update_log,
            expected_matrix_json=args.expected_matrix,
        )
        return 0

    if args.run_id:
        monitors = load_monitors(args.config)
        matches = [m for m in monitors if m["id"] == args.run_id]
        if not matches:
            print(f"Error: Monitor ID '{args.run_id}' not found in {args.config}.", file=sys.stderr)
            return 3
        return run_single_monitor(
            matches[0],
            result_file=args.result_file,
            send_test_email=args.send_test_email,
        )

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
