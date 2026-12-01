# AGENTS.md — Page Checkers Guide

This repository monitors websites for changes on a schedule using GitHub Actions, sends email alerts (or falls back to intentional workflow failure notifications if SMTP secrets are not configured), and maintains a rolling status log in `CHECK_LOG.md`.

## Architecture

- `monitors.json`: Single source of truth for all enabled/disabled monitors, target URLs, state files, and UTC cron schedules.
- `run_monitors.py`: Unified CLI dispatcher (`--select-matrix`, `--id`, `--mark-step-failure`, `--update-log`, `--render-log`).
- `checkers/`: Modular handler package:
  - `checkers/__init__.py`: `HANDLERS` registry mapping `"type"` strings to handler `run(config)` functions.
  - `checkers/text.py`: Generic text/CSS-selector diff monitor across one or more URLs (`"type": "text"`).
  - `checkers/table_cell.py`: Generic HTML table row/cell monitor (`"type": "table_cell"`).
  - `checkers/bc_foi.py`: Custom B.C. FOI Open Information Catalogue crawler (`"type": "bc_foi"`).
  - `checkers/ontario_cbl.py`: Custom Ontario Consumer Beware List crawler (`"type": "ontario_cbl"`).
- `monitor_utils.py`: Shared helpers (`CheckOutcome`, `MonitorError`, `fetch_with_retries`, `get_html_diff`, `write_github_output`, `write_github_output_multiline`, Toronto time formatting).
- `.github/workflows/monitor.yml`: Single 3-stage matrix workflow (`prepare` -> `check` matrix -> `update-log`).
- `CHECK_LOG.md` & `check_log.json`: Human-readable check status/history log (capped at 100 entries) and its JSON backing store.
- `tests/test_checkers.py`: `unittest` suite using mocked HTTP responses and temporary directories.

## Adding a New Monitor

### Simple page (`text` or `table_cell`)
1. Add a new object to `"monitors"` in `monitors.json`:
   - For `"type": "text"`, provide `"url"` (or `"urls": {"key": "https://..."}`), optional `"selector"` (CSS selector, e.g. `"main"`), and `"state_file": "status_<id>.json"`.
   - For `"type": "table_cell"`, provide `"url"`, `"row_match"`, `"cell_index"`, and `"state_file": "status_<id>.txt"`.
2. Reuse an existing cron in `"schedules"` (`"0 13 * * *"`, `"0 14 * * 1-5"`, or `"0 21 * * 1-5"`), or add a new `- cron:` line to `.github/workflows/monitor.yml` (and optionally add its label to `CRON_LABELS_TORONTO` in `run_monitors.py`).
3. Refresh `CHECK_LOG.md` with `python3 -S run_monitors.py --render-log`.

### Complex page (custom API, embedded JSON, or multi-page crawl)
1. Create `checkers/<new_type>.py` with `run(config) -> CheckOutcome`.
2. Register `"<new_type>": <module>.run` in `checkers/__init__.py`.
3. Add the monitor entry to `monitors.json` (and `.github/workflows/monitor.yml` if a new cron time is needed).
4. Add unit tests in `tests/test_checkers.py` and refresh `CHECK_LOG.md`.

## Critical Invariants (Do Not Break)

- **Keep `run_monitors.py` and `monitor_utils.py` free of top-level third-party imports:** The `prepare` and `update-log` jobs in `.github/workflows/monitor.yml` intentionally skip `pip install` and run with Python's standard library only. Third-party imports (`requests`, `bs4`) belong inside `checkers/` or lazy-imported inside `fetch_with_retries`.
- **Raise `MonitorError(..., exit_code=...)`, never `sys.exit()` in handlers:** `run_monitors.py` catches `MonitorError` to record the failure in the check result JSON for `CHECK_LOG.md` before exiting with `exit_code` (`2` = network error, `3` = parse/config error, `4` = detail-fetch error).
- **Unique `id` and `state_file` per monitor:** Parallel `check` matrix jobs commit their own `state_file` concurrently; sharing a `state_file` across monitors would cause git conflicts and is rejected by `load_monitors()`.
- **Silent initial baseline:** When `state_file` does not exist yet, handlers must save the initial baseline and return `CheckOutcome(changed=False, ..., initial_baseline=True)` so new monitors don't fire a false alert on run 1.
- **Escape HTML in email bodies:** Always use `html.escape(..., quote=True)` for any scraped text or URLs interpolated into `email_html`.
- **Timezones:** GitHub Actions `cron` triggers run in fixed UTC (they do not auto-adjust for DST). User-facing timestamps in `CHECK_LOG.md` use `America/Toronto`.

## Verification Commands

Run these after any edit:

```bash
python3 -m unittest discover -s tests -v
python3 -S run_monitors.py --select-matrix --schedule "0 14 * * 1-5"
python3 -S run_monitors.py --render-log
```

## Keeping This Guide Up to Date

Update `AGENTS.md` whenever you change the repository architecture, add a new handler type in `checkers/`, modify `.github/workflows/monitor.yml` stages, or change CLI flags/invariants. (Adding, editing, or removing individual monitors in `monitors.json` does not require updating this file.)
