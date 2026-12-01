import html
import os
import re
from bs4 import BeautifulSoup
from monitor_utils import CheckOutcome, MonitorError, fetch_with_retries


ROW_SPLIT_RE = re.compile(r"<tr\b[^>]*>", re.I)
ROW_END_RE = re.compile(r"</tr\b|</table\b", re.I)
CELL_SPLIT_RE = re.compile(r"<td\b[^>]*>", re.I)
CELL_END_RE = re.compile(r"</td\b|</tr\b|</table\b", re.I)


def _clean_html_fragment(fragment):
    text = BeautifulSoup(fragment, "html.parser").get_text(" ", strip=True)
    return " ".join(text.split())


def parse_table_cell(html_content, row_match, cell_index):
    """Extract normalized text from cell_index of a <tr> matching row_match.

    Handles both well-formed HTML and unclosed ColdFusion <tr>/<td> tags
    without bleeding into subsequent rows or trailing page HTML.
    """
    row_chunks = ROW_SPLIT_RE.split(html_content)[1:]

    for raw_row in row_chunks:
        row_end = ROW_END_RE.search(raw_row)
        row_body = raw_row[: row_end.start()] if row_end else raw_row

        raw_cells = CELL_SPLIT_RE.split(row_body)[1:]
        if not raw_cells:
            continue

        cells = []
        for raw_cell in raw_cells:
            cell_end = CELL_END_RE.search(raw_cell)
            cell_body = raw_cell[: cell_end.start()] if cell_end else raw_cell
            cells.append(_clean_html_fragment(cell_body))

        if not any(row_match in cell for cell in cells):
            continue

        if len(cells) <= cell_index:
            raise MonitorError(
                f"Unexpected row structure. Expected at least {cell_index + 1} cells, found {len(cells)}.",
                exit_code=3,
            )

        cell_text = cells[cell_index]
        if not cell_text:
            raise MonitorError(
                f"Found matching row, but target cell (index {cell_index}) is empty.",
                exit_code=3,
            )
        return cell_text

    raise MonitorError(
        f"Target row '{row_match}' not found in page content.", exit_code=3
    )


def run(config):
    """Monitor a specific cell inside an HTML table row."""
    url = config["url"]
    row_match = config["row_match"]
    cell_index = int(config.get("cell_index", 4))
    default_status = config.get("default_status")
    state_file = config["state_file"]
    name = config["name"]
    subject_prefix = config.get("email_subject_prefix", f"{name} Alert")
    link_label = config.get("email_link_label", name)

    state_exists = os.path.exists(state_file)
    if state_exists:
        with open(state_file, "r", encoding="utf-8") as f:
            old_status = f.read().strip()
    else:
        old_status = default_status

    print(f"Last known status: '{old_status}'")

    response = fetch_with_retries(url, timeout=30)
    new_status = parse_table_cell(response.text, row_match=row_match, cell_index=cell_index)
    print(f"Current scraped status: '{new_status}'")

    if not state_exists and default_status is None:
        print(f"Initial run: saving baseline status '{new_status}' to {state_file}.")
        with open(state_file, "w", encoding="utf-8") as f:
            f.write(new_status + "\n")
        return CheckOutcome(
            changed=False,
            summary="Initial baseline saved",
            email_subject=f"{subject_prefix}: Baseline Initialized",
            email_html="",
            log_note=f"Baseline initialized ({new_status})",
            initial_baseline=True,
        )

    if new_status != old_status:
        print("CHANGE DETECTED!")
        print(f"Old status: '{old_status}'")
        print(f"New status: '{new_status}'")

        with open(state_file, "w", encoding="utf-8") as f:
            f.write(new_status + "\n")

        summary = f"Status changed to '{new_status}'"
        email_html = (
            f"<h3>{html.escape(name)} Updated!</h3>"
            f"<p>This is a notification that the tracked status for <strong>{html.escape(row_match)}</strong> has changed.</p>"
            f"<p><strong>Old Status:</strong> {html.escape(old_status)}</p>"
            f"<p><strong>New Status:</strong> {html.escape(new_status)}</p>"
            f'<p>Check the live page here: <a href="{html.escape(url, quote=True)}">{html.escape(link_label)}</a></p>'
        )
        return CheckOutcome(
            changed=True,
            summary=summary,
            email_subject=f"{subject_prefix}: Financial Statement Updated",
            email_html=email_html,
            log_note=f"Changed: '{old_status}' -> '{new_status}'",
        )

    print("No change detected.")
    return CheckOutcome(
        changed=False,
        summary="No change detected",
        email_subject=f"{subject_prefix}: No Changes",
        email_html="",
        log_note=f"No changes ({new_status})",
    )
