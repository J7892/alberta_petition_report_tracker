import html
import json
import os
from bs4 import BeautifulSoup
from monitor_utils import CheckOutcome, MonitorError, fetch_with_retries, get_html_diff


DEFAULT_STRIP_TAGS = ["script", "style", "noscript"]


def extract_page_lines(html_content, selector=None, strip_tags=None):
    """Extract normalized non-empty lines from HTML, optionally scoped by CSS selector."""
    soup = BeautifulSoup(html_content, "html.parser")
    if selector:
        target = soup.select_one(selector)
        if not target:
            raise MonitorError(
                f"CSS selector '{selector}' matched no element.", exit_code=3
            )
    else:
        target = soup

    for elem in target.find_all(strip_tags or DEFAULT_STRIP_TAGS):
        elem.decompose()

    text_content = target.get_text(separator="\n")
    lines = [line.strip() for line in text_content.splitlines() if line.strip()]
    if not lines:
        raise MonitorError("Extracted 0 lines of visible text from page.", exit_code=3)
    return lines


def _resolve_urls(config):
    if config.get("urls"):
        return dict(config["urls"])
    if config.get("url"):
        return {"page": config["url"]}
    raise MonitorError("Monitor config missing 'url' or 'urls'.", exit_code=3)


def run(config):
    """Run a generic text/selector diff check across one or more URLs."""
    urls = _resolve_urls(config)
    selector = config.get("selector")
    strip_tags = config.get("strip_tags", DEFAULT_STRIP_TAGS)
    state_file = config["state_file"]
    name = config["name"]
    subject_prefix = config.get("email_subject_prefix", f"{name} Alert")

    current_state = {}
    for key, url in urls.items():
        print(f"Fetching current content for {key} ({url})...")
        response = fetch_with_retries(url, timeout=30)
        current_state[key] = extract_page_lines(
            response.text, selector=selector, strip_tags=strip_tags
        )

    if not os.path.exists(state_file):
        print(f"Initial run: saving baseline text content to {state_file}.")
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(current_state, f, indent=2)
        return CheckOutcome(
            changed=False,
            summary="Initial baseline saved",
            email_subject=f"{subject_prefix}: Baseline Initialized",
            email_html="",
            log_note=f"Baseline initialized ({len(urls)} page(s))",
            initial_baseline=True,
        )

    try:
        with open(state_file, "r", encoding="utf-8") as f:
            old_state = json.load(f)
        if not isinstance(old_state, dict):
            raise ValueError("Baseline JSON must be an object.")
    except Exception as e:
        raise MonitorError(
            f"Failed to load baseline {state_file}: {e}", exit_code=3
        ) from e

    changes = []
    change_summaries = []
    for key in urls:
        old_lines = old_state.get(key, [])
        new_lines = current_state.get(key, [])
        if old_lines != new_lines:
            print(f"CHANGE DETECTED on {key} page!")
            diff_html = get_html_diff(old_lines, new_lines)
            label = html.escape(key.capitalize())
            changes.append(f"<h4>Changes on {label} Page:</h4>")
            changes.append(
                f'<div style="background-color: #fafafa; border: 1px solid #ddd; padding: 10px; border-radius: 4px; overflow-x: auto; margin-bottom: 20px;">{diff_html}</div>'
            )
            change_summaries.append(f"{key.capitalize()} page updated")

    links_html = "".join(
        f'<li><a href="{html.escape(url, quote=True)}">{html.escape(key.capitalize())} Page</a></li>'
        for key, url in urls.items()
    )

    if changes:
        combined_summary = " & ".join(change_summaries)
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(current_state, f, indent=2)

        email_html = (
            f"<h3>{html.escape(name)} Change Detected</h3>"
            f"<p>The following changes were detected on {html.escape(name)}:</p>"
            '<hr style="border: 0; border-top: 1px solid #ccc; margin: 15px 0;"/>'
            f"<div>{''.join(changes)}</div>"
            '<hr style="border: 0; border-top: 1px solid #ccc; margin: 15px 0;"/>'
            f"<p>Visit the live page(s):</p><ul>{links_html}</ul>"
        )
        return CheckOutcome(
            changed=True,
            summary=combined_summary,
            email_subject=f"{subject_prefix}: {combined_summary}",
            email_html=email_html,
            log_note=combined_summary,
        )

    print(f"No changes detected for {name}.")
    return CheckOutcome(
        changed=False,
        summary="No changes detected",
        email_subject=f"{subject_prefix}: No Changes",
        email_html="",
        log_note=f"No changes ({len(urls)} page(s))",
    )
