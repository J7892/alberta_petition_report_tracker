from collections import Counter
import html
import json
import os
import re
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from monitor_utils import CheckOutcome, MonitorError, fetch_with_retries


DEFAULT_MAX_SEARCH_PAGES = 20
DETAIL_LINK_RE = re.compile(r"/en/CBL/businessdetail/", re.I)


def extract_guid(url):
    """Extract the business detail GUID from a Consumer Beware List detail URL."""
    if not url:
        return ""
    path = urlparse(url).path.rstrip("/")
    if not path:
        return ""
    return path.rsplit("/", 1)[-1].lower()


def parse_company_details(html_content):
    """Parse key/value detail rows from a Consumer Beware List detail page."""
    soup = BeautifulSoup(html_content, "html.parser")
    table = soup.find("table", class_="table")
    if not table:
        return None

    details = {}
    for row in table.find_all("tr"):
        th = row.find("th")
        td = row.find("td")
        if th and td:
            key = th.get_text(strip=True)
            val = " ".join(td.get_text().split()).strip()
            details[key] = val

    return details if details else None


def parse_search_results_page(html_content, current_url, base_url):
    """Extract business links and next-page URLs from a Consumer Beware List search page."""
    soup = BeautifulSoup(html_content, "html.parser")

    target_table = None
    for candidate in soup.find_all("table"):
        if candidate.find("a", href=DETAIL_LINK_RE):
            target_table = candidate
            break

    if target_table is None:
        for candidate in soup.find_all("table"):
            header_text = " ".join(
                th.get_text(" ", strip=True).lower() for th in candidate.find_all("th")
            )
            if "business" in header_text or "name" in header_text:
                target_table = candidate
                break

    if target_table is None:
        raise MonitorError(
            "Could not find Consumer Beware List results table on the page.",
            exit_code=3,
        )

    entries = []
    for a in target_table.find_all("a", href=DETAIL_LINK_RE):
        name = a.get_text(strip=True)
        detail_url = urljoin(base_url, a["href"])
        entries.append((name, detail_url))

    base_host = urlparse(base_url).netloc.lower()
    next_urls = []
    for a in soup.select(
        "ul.pagination a[href], nav[aria-label*='pagination' i] a[href], a[rel='next'][href]"
    ):
        href = a.get("href", "").strip()
        if not href or href.startswith("#"):
            continue
        full_url = urljoin(current_url, href)
        parsed_next = urlparse(full_url)
        if (
            parsed_next.netloc.lower() == base_host
            and "/searchresult" in parsed_next.path.lower()
            and full_url not in next_urls
        ):
            next_urls.append(full_url)

    return entries, next_urls


def build_unique_company_map(raw_entries):
    """Key companies uniquely, preserving plain names unless duplicate names exist."""
    name_counts = Counter(entry["name"] for entry in raw_entries)
    companies = {}
    for idx, entry in enumerate(raw_entries, start=1):
        name = entry["name"]
        guid = entry["guid"]
        if name_counts[name] > 1:
            suffix = guid[:8] if guid else f"#{idx}"
            key = f"{name} ({suffix})"
        else:
            key = name

        if key in companies:
            key = f"{name} ({guid or idx})"

        companies[key] = {
            "url": entry["url"],
            "details": entry["details"],
        }
    return companies


def compare_companies(old_companies, current_companies):
    """Compare old and current companies, matching by GUID first and key second."""
    old_by_guid = {}
    for old_key, old_info in old_companies.items():
        guid = extract_guid(old_info.get("url", ""))
        if guid and guid not in old_by_guid:
            old_by_guid[guid] = (old_key, old_info)

    matched_old_keys = set()
    added = []
    modified = []
    removed = []

    for key, info in current_companies.items():
        guid = extract_guid(info.get("url", ""))
        matched = None
        if guid and guid in old_by_guid:
            matched = old_by_guid[guid]
        elif key in old_companies and key not in matched_old_keys:
            matched = (key, old_companies[key])

        if matched is None:
            added.append((key, info))
        else:
            old_key, old_info = matched
            matched_old_keys.add(old_key)
            old_details = old_info.get("details") or {}
            new_details = info.get("details") or {}
            if new_details != old_details:
                all_fields = sorted(set(new_details.keys()) | set(old_details.keys()))
                diffs = []
                for field in all_fields:
                    old_v = old_details.get(field, "")
                    new_v = new_details.get(field, "")
                    if new_v != old_v:
                        diffs.append((field, old_v, new_v))
                modified.append((key, info, diffs))

    for old_key, old_info in old_companies.items():
        if old_key not in matched_old_keys:
            removed.append((old_key, old_info))

    return added, removed, modified


def run(config):
    """Monitor Ontario Consumer Beware List search results and business detail pages."""
    search_url = config["url"]
    base_url = config.get("base_url", "https://www.consumerbewarelist.mgs.gov.on.ca")
    max_search_pages = int(config.get("max_search_pages", DEFAULT_MAX_SEARCH_PAGES))
    state_file = config["state_file"]
    name = config["name"]
    subject_prefix = config.get(
        "email_subject_prefix", "Ontario Consumer Beware List Alert"
    )
    link_label = config.get(
        "email_link_label", "Ontario Consumer Beware List (Ticket Sales)"
    )

    is_initial_run = not os.path.exists(state_file)
    if not is_initial_run:
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                old_state = json.load(f)
            if not isinstance(old_state, dict) or not isinstance(
                old_state.get("companies"), dict
            ):
                raise ValueError("Missing or invalid 'companies' dictionary.")
        except Exception as e:
            raise MonitorError(f"Failed to load {state_file}: {e}", exit_code=3) from e
    else:
        old_state = {"companies": {}}

    old_companies = old_state["companies"]

    to_visit = [search_url]
    visited_urls = set()
    seen_entry_ids = set()
    all_link_entries = []

    while to_visit and len(visited_urls) < max_search_pages:
        page_url = to_visit.pop(0)
        if page_url in visited_urls:
            continue
        visited_urls.add(page_url)

        response = fetch_with_retries(page_url, timeout=20)
        page_entries, next_urls = parse_search_results_page(
            response.text, page_url, base_url
        )

        for company_name, detail_url in page_entries:
            entry_id = extract_guid(detail_url) or detail_url
            if entry_id not in seen_entry_ids:
                seen_entry_ids.add(entry_id)
                all_link_entries.append((company_name, detail_url))

        for next_url in next_urls:
            if next_url not in visited_urls and next_url not in to_visit:
                to_visit.append(next_url)

    print(f"Found {len(all_link_entries)} company entries in Ticket Sales.")
    if not all_link_entries and old_companies:
        raise MonitorError(
            "Search returned 0 company entries while baseline is non-empty. Aborting to prevent false wipeout.",
            exit_code=3,
        )

    raw_entries = []
    for company_name, detail_url in all_link_entries:
        print(f"Fetching details for '{company_name}'...")
        try:
            detail_resp = fetch_with_retries(detail_url, timeout=20)
        except MonitorError as e:
            raise MonitorError(
                f"Failed to fetch company details for '{company_name}': {e}",
                exit_code=4,
            ) from e

        details = parse_company_details(detail_resp.text)
        if details is None:
            raise MonitorError(
                f"Details table missing or empty for '{company_name}' ({detail_url}).",
                exit_code=4,
            )

        raw_entries.append(
            {
                "name": company_name,
                "guid": extract_guid(detail_url),
                "url": detail_url,
                "details": details,
            }
        )

    current_companies = build_unique_company_map(raw_entries)

    if is_initial_run:
        print(f"Initial run: saving baseline of {len(current_companies)} companies to {state_file}.")
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"companies": current_companies}, f, indent=2)
        return CheckOutcome(
            changed=False,
            summary="Initial baseline saved",
            email_subject=f"{subject_prefix}: Baseline Initialized",
            email_html="",
            log_note=f"Baseline initialized ({len(current_companies)} companies)",
            initial_baseline=True,
        )

    added, removed, modified = compare_companies(old_companies, current_companies)

    if added or removed or modified:
        summary_lines = []
        email_lines = []

        if added:
            summary_lines.append(f"Added {len(added)} new company/companies.")
            email_lines.append("<h3>New Companies Added:</h3>")
            for company_name, info in added:
                esc_name = html.escape(company_name, quote=True)
                esc_url = html.escape(info["url"], quote=True)
                email_lines.append(
                    f"<p><strong>{esc_name}</strong> - <a href='{esc_url}'>View Details</a></p>"
                )
                email_lines.append("<ul>")
                for k, v in info["details"].items():
                    if v:
                        esc_k = html.escape(str(k), quote=True)
                        esc_v = html.escape(str(v), quote=True)
                        email_lines.append(f"  <li><strong>{esc_k}</strong>: {esc_v}</li>")
                email_lines.append("</ul>")

        if removed:
            summary_lines.append(f"Removed {len(removed)} company/companies.")
            email_lines.append("<h3>Companies Removed:</h3>")
            for company_name, _info in removed:
                esc_name = html.escape(company_name, quote=True)
                email_lines.append(
                    f"<p><strong>{esc_name}</strong> (no longer on list)</p>"
                )

        if modified:
            summary_lines.append(
                f"Updated details for {len(modified)} company/companies."
            )
            email_lines.append("<h3>Company Details Updated:</h3>")
            for company_name, info, diffs in modified:
                esc_name = html.escape(company_name, quote=True)
                esc_url = html.escape(info["url"], quote=True)
                email_lines.append(
                    f"<p><strong>{esc_name}</strong> - <a href='{esc_url}'>View Details</a></p>"
                )
                email_lines.append("<ul>")
                for field, old_v, new_v in diffs:
                    esc_field = html.escape(str(field), quote=True)
                    esc_old = html.escape(str(old_v), quote=True)
                    esc_new = html.escape(str(new_v), quote=True)
                    email_lines.append(
                        f"  <li><strong>{esc_field}</strong>: changed from '{esc_old}' to '{esc_new}'</li>"
                    )
                email_lines.append("</ul>")

        summary_text = " / ".join(summary_lines)
        print(f"CHANGES DETECTED: {summary_text}")

        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"companies": current_companies}, f, indent=2)

        email_html = (
            f"<h3>{html.escape(name)} Update</h3>"
            "<p>The following changes were detected on Ontario's Consumer Beware List:</p>"
            "<hr/>"
            f"<div>{''.join(email_lines)}</div>"
            "<hr/>"
            f'<p>Check the live list here: <a href="{html.escape(search_url, quote=True)}">{html.escape(link_label)}</a></p>'
        )
        return CheckOutcome(
            changed=True,
            summary=summary_text,
            email_subject=f"{subject_prefix}: {summary_text}",
            email_html=email_html,
            log_note=summary_text,
        )

    print("No changes detected on Ontario Consumer Beware List (Ticket Sales).")
    return CheckOutcome(
        changed=False,
        summary="No changes detected",
        email_subject=f"{subject_prefix}: No Changes",
        email_html="",
        log_note=f"No changes ({len(current_companies)} companies tracked)",
    )
