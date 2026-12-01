import html
import os
from bs4 import BeautifulSoup
from monitor_utils import CheckOutcome, MonitorError, fetch_with_retries


def parse_table_cell(html_content, row_match, cell_index):
    """Extract normalized text from cell_index of the innermost <tr> matching row_match."""
    soup = BeautifulSoup(html_content, "html.parser")

    for row in soup.find_all("tr"):
        if row.find("tr"):
            continue
        cells = row.find_all("td")
        if not cells:
            continue

        row_has_target = any(
            row_match in " ".join(cell.get_text(" ", strip=True).split())
            for cell in cells
        )
        if not row_has_target:
            continue

        if len(cells) <= cell_index:
            raise MonitorError(
                f"Unexpected row structure. Expected at least {cell_index + 1} cells, found {len(cells)}.",
                exit_code=3,
            )

        cell_text = " ".join(cells[cell_index].get_text(" ", strip=True).split())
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
