import html
import json
import os
from bs4 import BeautifulSoup
from monitor_utils import CheckOutcome, MonitorError, fetch_with_retries


DEFAULT_MAX_PAGES = 10
DEFAULT_MAX_STORED_UIDS = 1000


def parse_search_results(html_content, page_num):
    """Extract search result field dicts from Next.js __NEXT_DATA__ JSON."""
    soup = BeautifulSoup(html_content, "html.parser")
    next_data_script = soup.find("script", id="__NEXT_DATA__")
    if not next_data_script or not next_data_script.string:
        raise MonitorError(
            f"__NEXT_DATA__ script not found on page {page_num}.", exit_code=3
        )

    try:
        next_data = json.loads(next_data_script.string)
    except Exception as e:
        raise MonitorError(
            f"Error parsing JSON from page {page_num}: {e}", exit_code=3
        ) from e

    results_list = []
    try:
        page_component = next_data["props"]["pageProps"]["data"]["results"][0]
        comps = page_component.get("components", [])
        search_comp = next(c for c in comps if c.get("type") == "SEARCH_INSTANCE")
        search_body = next(
            c for c in search_comp.get("children", []) if c.get("name") == "search_body"
        )
        search_results = next(
            c for c in search_body.get("children", []) if c.get("name") == "search_results"
        )
        result_items = search_results.get("children", [])

        for item in result_items:
            if item.get("name") == "result":
                fields = {f.get("name"): f.get("value") for f in item.get("fields", [])}
                results_list.append(fields)
    except Exception as e:
        raise MonitorError(
            f"Error traversing Next.js component tree on page {page_num}: {e}",
            exit_code=3,
        ) from e

    return results_list


def prune_uid_map(updated_uids, current_uids, max_total=DEFAULT_MAX_STORED_UIDS):
    """Keep all currently visible UIDs, filling remaining capacity with newest history."""
    if len(updated_uids) <= max_total:
        return updated_uids

    pruned = {uid: updated_uids[uid] for uid in current_uids if uid in updated_uids}
    remaining_slots = max(0, max_total - len(pruned))
    if remaining_slots > 0:
        historical_keys = [uid for uid in updated_uids if uid not in current_uids]
        historical_keys.sort(key=lambda k: (updated_uids[k], k), reverse=True)
        for uid in historical_keys[:remaining_slots]:
            pruned[uid] = updated_uids[uid]
    return pruned


def run(config):
    """Monitor B.C. Open Information Catalogue completed FOI requests."""
    url_template = config["url_template"]
    live_url = config["url"]
    state_file = config["state_file"]
    name = config["name"]
    max_pages = int(config.get("max_pages", DEFAULT_MAX_PAGES))
    max_stored_uids = int(config.get("max_stored_uids", DEFAULT_MAX_STORED_UIDS))
    subject_prefix = config.get("email_subject_prefix", "B.C. FOI Digest Alert")
    link_label = config.get("email_link_label", "B.C. Open Information Catalogue")

    is_initial_run = not os.path.exists(state_file)
    old_uids = {}

    if not is_initial_run:
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            if not isinstance(state_data, dict) or not isinstance(
                state_data.get("uids"), dict
            ):
                raise ValueError("Missing or invalid 'uids' dictionary.")
            old_uids = state_data["uids"]
        except Exception as e:
            raise MonitorError(f"Failed to load {state_file}: {e}", exit_code=3) from e

    all_results = []
    seen_in_run = set()
    page_num = 1
    headers = {"Referer": "https://www2.gov.bc.ca/"}

    while page_num <= max_pages:
        print(f"Fetching Page {page_num}...")
        response = fetch_with_retries(
            url_template.format(page=page_num), headers=headers, timeout=30
        )
        page_results = parse_search_results(response.text, page_num)
        print(f"Found {len(page_results)} results on Page {page_num}.")

        if page_num == 1 and not page_results:
            raise MonitorError("Page 1 returned 0 FOI results.", exit_code=3)

        if not page_results:
            break

        page_new_count = 0
        for item in page_results:
            uid = item.get("recordUid")
            if not uid or uid in seen_in_run:
                continue
            seen_in_run.add(uid)
            all_results.append(item)
            if uid not in old_uids:
                page_new_count += 1

        if page_num >= 2 and (is_initial_run or page_new_count == 0):
            break
        page_num += 1

    new_items = []
    current_uids = {}
    for item in all_results:
        uid = item.get("recordUid")
        if not uid:
            continue
        current_uids[uid] = item.get("Publication Date", "")
        if uid not in old_uids and not is_initial_run:
            new_items.append(item)

    if is_initial_run:
        print(f"Initial run: saving baseline records to {state_file} without alerting.")
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"uids": current_uids}, f, indent=2)
        return CheckOutcome(
            changed=False,
            summary="Initial baseline saved",
            email_subject=f"{subject_prefix}: Baseline Initialized",
            email_html="",
            log_note=f"Baseline initialized ({len(current_uids)} UIDs)",
            initial_baseline=True,
        )

    if new_items:
        print(f"Detected {len(new_items)} new FOI releases!")
        new_items.sort(
            key=lambda item: (item.get("Publication Date", ""), item.get("recordUid", ""))
        )

        html_details = []
        for item in new_items:
            uid = html.escape(str(item.get("recordUid", "N/A")), quote=True)
            title = html.escape(str(item.get("title", f"FOI Request - {uid}")), quote=True)
            url = html.escape(str(item.get("url", "#")), quote=True)
            desc = html.escape(
                str(item.get("description", "No description provided.")), quote=True
            )
            ministry = html.escape(
                str(item.get("Ministry", "Unknown Ministry")), quote=True
            )
            pub_date = html.escape(
                str(item.get("Publication Date", "Unknown Date")), quote=True
            )
            app_type = html.escape(str(item.get("Applicant Type", "N/A")), quote=True)
            fees = html.escape(
                str(item.get("Fees paid by applicant", "N/A")), quote=True
            )

            html_details.append(
                f"""
            <div style="margin-bottom: 20px; border-left: 4px solid #003366; padding-left: 15px;">
                <h4 style="margin: 0 0 5px 0; color: #003366;">
                    <a href="{url}" style="text-decoration: underline; color: #003366;">{title}</a>
                </h4>
                <p style="margin: 0 0 5px 0; font-size: 0.9em; color: #555;">
                    <strong>Published:</strong> {pub_date} | 
                    <strong>Ministry:</strong> {ministry} | 
                    <strong>Applicant:</strong> {app_type} | 
                    <strong>Fees:</strong> {fees}
                </p>
                <p style="margin: 5px 0 0 0; line-height: 1.4; color: #222;">{desc}</p>
            </div>
            """
            )

        updated_uids = old_uids.copy()
        updated_uids.update(current_uids)
        updated_uids = prune_uid_map(updated_uids, current_uids, max_total=max_stored_uids)

        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"uids": updated_uids}, f, indent=2)

        summary = f"{len(new_items)} New FOI Release(s)"
        email_html = (
            "<h3>B.C. Freedom of Information Completed Requests Daily Digest</h3>"
            "<p>The following new completed FOI requests were published by the B.C. Government:</p>"
            '<hr style="border: 0; border-top: 1px solid #ccc; margin: 15px 0;"/>'
            f"<div>{''.join(html_details)}</div>"
            '<hr style="border: 0; border-top: 1px solid #ccc; margin: 15px 0;"/>'
            f'<p>Search completed FOI records here: <a href="{html.escape(live_url, quote=True)}">{html.escape(link_label)}</a></p>'
        )
        return CheckOutcome(
            changed=True,
            summary=summary,
            email_subject=f"{subject_prefix}: {summary}",
            email_html=email_html,
            log_note=summary,
        )

    print(f"No changes detected for {name}.")
    return CheckOutcome(
        changed=False,
        summary="No changes detected",
        email_subject=f"{subject_prefix}: No Changes",
        email_html="",
        log_note=f"No changes ({len(current_uids)} checked, {len(old_uids)} tracked)",
    )
