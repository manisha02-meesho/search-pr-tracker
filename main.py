"""
Search PR Tracker Bot

A Slack bot for tracking PRs with GitHub and Google Sheets integration.
Uses capacity-based reviewer assignment (SDE1=2, SDE2=3, SDE3=4).
"""

import os
import re
import json
import time
import logging
import threading
from datetime import datetime
from typing import Optional

import requests
from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
import gspread
from google.oauth2.service_account import Credentials

# Load from secrets.env or .env
load_dotenv("secrets.env")
load_dotenv(".env")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = App(token=os.environ["SLACK_BOT_TOKEN"])

# Config from env
CREDENTIALS_FILE = os.environ.get("CREDENTIALS_FILE", "google-sheets-cred.json")
SPREADSHEET_ID = os.environ["SPREADSHEET_ID"]
SHEET_NAME = "pr_reviews"
PR_REVIEWS_CHANNEL = os.environ.get("PR_REVIEWS_CHANNEL", "#search-pr-reviews")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# Level -> Default Capacity (max concurrent reviews)
# L1 (R1 review) = 3, L2 (R2 review) = 4
LEVEL_CAPACITY = {"L1": 3, "L2": 4}

# Search team services (dropdown)
SEARCH_SERVICES = [
    "feature-computation-service",
    "feed-cg",
    "semantic-search",
    "semantic-search-manager",
    "semantic-search-client",
    "semantic-search-jobs",
    "semantic-search-legacy",
    "platform-jobs",
    "query-feed-iop",
    "query-feed-iop-component",
    "feed-iop-reactive-java-client",
    "suggestion-feed-iop-component",
    "suggestion-feed-iop",
    "QueryUnderstandingLayer",
    "query-lens",
    "qwest",
    "rx-feed-aggregator",
    "search-autocomplete",
    "search-cg",
    "search-cg-algo",
    "cg-algo-starter",
    "cg-algo-data-source",
    "search-iacg",
    "search-jobs",
    "search-orchestrator",
    "search-preprocessor",
    "search-rule-engine",
    "search-dag-visualiser",
    "feed-iop",

]

# PR types for Search
PR_TYPES = [
    "Bug fix",
    "Feature",
    "Refactor",
    "Config Changes",
    "Logic Change",
    "Performance",
    "Other",
]

STATUS_TO_BE_PICKED = "TO_BE_PICKED"
STATUS_REVIEWING = "REVIEWING"
STATUS_DECLINED = "DECLINED"
STATUS_WAITLISTED = "WAITLISTED"
STATUS_COMPLETED = "COMPLETED"

_sheets_client = None


def get_sheets_client():
    global _sheets_client
    if _sheets_client is None:
        creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
        _sheets_client = gspread.authorize(creds)
    return _sheets_client


def get_pr_reviews_sheet():
    client = get_sheets_client()
    return client.open_by_key(SPREADSHEET_ID).worksheet(SHEET_NAME)


# =============================================================================
# PR URL
# =============================================================================


def validate_pr_url(url: str) -> tuple[bool, str]:
    if not url:
        return False, "PR URL is required"
    if not url.startswith("https://github.com/"):
        return False, "PR URL must start with https://github.com/"
    if "/pull/" not in url:
        return False, "PR URL must contain /pull/"
    return True, ""


def derive_pr_id(pr_url: str) -> str:
    match = re.match(r"https://github\.com/[^/]+/([^/]+)/pull/(\d+)", pr_url)
    if match:
        return f"{match.group(1)}#{match.group(2)}"
    return ""


def check_duplicate_pr(pr_id: str) -> bool:
    try:
        sheet = get_pr_reviews_sheet()
        for record in sheet.get_all_records():
            if record.get("PR ID") == pr_id:
                status = record.get("Status", "")
                if status in [STATUS_TO_BE_PICKED, STATUS_REVIEWING, STATUS_WAITLISTED]:
                    return True
        return False
    except Exception as e:
        logger.error(f"Error checking duplicate: {e}")
        return False


# =============================================================================
# Reviewer Selection (Capacity-Based)
# =============================================================================


def _get_engineer_records(level: str) -> list[dict]:
    try:
        client = get_sheets_client()
        spreadsheet = client.open_by_key(SPREADSHEET_ID)
        if level == "L1":
            sheet = spreadsheet.worksheet("engg_info_l1")
            col = "Engineers - L1"
        elif level == "L2":
            sheet = spreadsheet.worksheet("engg_info_l2")
            col = "Engineers - L2"
        else:
            return []
        records = []
        for r in sheet.get_all_records():
            email = r.get(col, "")
            if email:
                records.append({"email": email, **r})
        return records
    except Exception as e:
        logger.error(f"Error fetching engineers: {e}")
        return []


def _parse_int(val, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val)) if isinstance(val, (int, float)) else int(str(val).strip())
    except (ValueError, TypeError):
        return default


def increment_reviewer_load(email: str, level: str) -> bool:
    """Increment Current_Load for a reviewer. Used when assigning a PR."""
    try:
        client = get_sheets_client()
        spreadsheet = client.open_by_key(SPREADSHEET_ID)
        sheet = spreadsheet.worksheet("engg_info_l1" if level == "L1" else "engg_info_l2")
        cell = sheet.find(email)
        if not cell:
            logger.warning(f"increment_reviewer_load: could not find '{email}' in sheet")
            return False
        col_name = "Current_Load"
        headers = sheet.row_values(1)
        logger.info(f"increment_reviewer_load: headers={headers}, email='{email}', cell=({cell.row},{cell.col})")
        if col_name not in headers:
            logger.warning(f"increment_reviewer_load: '{col_name}' not in headers: {headers}")
            return False
        col_idx = headers.index(col_name) + 1
        current = _parse_int(sheet.cell(cell.row, col_idx).value)
        sheet.update_cell(cell.row, col_idx, current + 1)
        logger.info(f"Incremented load for {email} to {current + 1}")
        return True
    except Exception as e:
        logger.error(f"Error incrementing load: {e}")
        return False


def decrement_reviewer_load(email: str, level: str) -> bool:
    """Decrement Current_Load for a reviewer. Used when completing or declining."""
    try:
        client = get_sheets_client()
        spreadsheet = client.open_by_key(SPREADSHEET_ID)
        sheet = spreadsheet.worksheet("engg_info_l1" if level == "L1" else "engg_info_l2")
        cell = sheet.find(email)
        if not cell:
            return False
        col_name = "Current_Load"
        headers = sheet.row_values(1)
        if col_name not in headers:
            return False
        col_idx = headers.index(col_name) + 1
        current = _parse_int(sheet.cell(cell.row, col_idx).value)
        new_val = max(0, current - 1)
        sheet.update_cell(cell.row, col_idx, new_val)
        logger.info(f"Decremented load for {email} to {new_val}")
        return True
    except Exception as e:
        logger.error(f"Error decrementing load: {e}")
        return False


def _has_capacity(email: str, level: str) -> bool:
    """Check if a reviewer is under capacity (current_load < capacity)."""
    try:
        records = _get_engineer_records(level)
        col = "Engineers - L1" if level == "L1" else "Engineers - L2"
        for r in records:
            r_email = r.get(col) or r.get("email", "")
            if r_email != email:
                continue
            capacity = _parse_int(r.get("Capacity"), LEVEL_CAPACITY.get(level, 3))
            load = _parse_int(r.get("Current_Load"))
            return load < capacity
        return True  # Not found in sheet, allow
    except Exception as e:
        logger.error(f"Error checking capacity for {email}: {e}")
        return True


def _get_oldest_waitlisted_pr(level: str) -> Optional[dict]:
    """Return oldest WAITLISTED PR for the given level, or None."""
    try:
        sheet = get_pr_reviews_sheet()
        records = sheet.get_all_records()
        candidates = []
        for i, rec in enumerate(records, start=2):  # row 2 is first data row
            if rec.get("Status", "") == STATUS_WAITLISTED and rec.get("Level", "") == level:
                candidates.append({
                    "row": i,
                    "pr_id": rec.get("PR ID", ""),
                    "pr_url": rec.get("PR URL", ""),
                    "requester": rec.get("Requester", ""),
                    "service": rec.get("Service", ""),
                    "description": rec.get("Description", ""),
                    "message_ts": str(rec.get("Message TS", "")).lstrip("'"),
                    "raised_at": rec.get("Raised At", ""),
                })
        if not candidates:
            return None
        candidates.sort(key=lambda x: x["raised_at"])
        return candidates[0]
    except Exception as e:
        logger.error(f"Error fetching waitlist: {e}")
        return None


def process_waitlist(level: str, client) -> bool:
    """Try to assign oldest waitlisted PR at `level` to a newly-available reviewer."""
    try:
        waitlisted = _get_oldest_waitlisted_pr(level)
        if not waitlisted:
            return False
        reviewer = select_reviewer(level)
        if reviewer == "no_reviewer_available":
            return False
        # Update sheet row: assign reviewer (col I), set status TO_BE_PICKED (col J)
        sheet = get_pr_reviews_sheet()
        r = waitlisted["row"]
        sheet.batch_update([
            {"range": f"I{r}", "values": [[reviewer]]},
            {"range": f"J{r}", "values": [[STATUS_TO_BE_PICKED]]},
        ], value_input_option="USER_ENTERED")
        logger.info(f"Waitlist: assigned {waitlisted['pr_id']} to {reviewer}")
        # Notify in thread
        if waitlisted["message_ts"]:
            try:
                client.chat_postMessage(
                    channel=PR_REVIEWS_CHANNEL,
                    thread_ts=waitlisted["message_ts"],
                    text=f"🎉 *Auto-assigned from waitlist* to {reviewer}\n_Reviewer has been notified via DM_"
                )
            except Exception as e:
                logger.error(f"Error posting waitlist thread update: {e}")
        # Notify reviewer via DM
        notify_reviewer(client, reviewer, waitlisted["pr_id"], waitlisted["pr_url"],
                        waitlisted["requester"], level, "", waitlisted["service"], waitlisted["description"])
        return True
    except Exception as e:
        logger.error(f"Error processing waitlist: {e}")
        return False


def get_last_assigned_reviewer(level: str) -> Optional[str]:
    try:
        sheet = get_pr_reviews_sheet()
        for record in reversed(sheet.get_all_records()):
            if record.get("Level") == level and record.get("Reviewer"):
                return record.get("Reviewer")
        return None
    except Exception as e:
        logger.error(f"Error getting last assigned: {e}")
        return None


def select_reviewer_capacity_based(level: str, exclude_reviewers: list[str] = None) -> str:
    """
    Select reviewer using capacity-based logic: available = current_load < capacity.
    Pick lowest load; on tie, use round-robin.
    """
    exclude_reviewers = exclude_reviewers or []
    records = _get_engineer_records(level)
    if not records:
        return "no_reviewer_available"

    col = "Engineers - L1" if level == "L1" else "Engineers - L2"
    available = []
    for r in records:
        email = r.get(col) or r.get("email", "")
        if not email or email in exclude_reviewers:
            continue
        capacity = _parse_int(r.get("Capacity"), LEVEL_CAPACITY.get(level, 3))
        load = _parse_int(r.get("Current_Load"))
        if load < capacity:
            available.append({"email": email, "load": load, "capacity": capacity})

    if not available:
        logger.warning(f"No available reviewers for level {level} (capacity exhausted)")
        return "no_reviewer_available"

    # Sort by load (asc), then use round-robin for ties
    available.sort(key=lambda x: x["load"])
    min_load = available[0]["load"]
    same_load = [a for a in available if a["load"] == min_load]
    last = get_last_assigned_reviewer(level)
    if last and len(same_load) > 1:
        emails = [a["email"] for a in same_load]
        if last in emails:
            idx = (emails.index(last) + 1) % len(emails)
            selected = same_load[idx]["email"]
        else:
            selected = same_load[0]["email"]
    else:
        selected = same_load[0]["email"]

    increment_reviewer_load(selected, level)
    logger.info(f"Capacity-based selected: {selected} for level {level}")
    return selected


def select_reviewer_round_robin_fallback(level: str, exclude_reviewers: list[str] = None) -> str:
    """Fallback when capacity columns are missing."""
    exclude_reviewers = exclude_reviewers or []
    records = _get_engineer_records(level)
    col = "Engineers - L1" if level == "L1" else "Engineers - L2"
    engineers = [r.get(col) or r.get("email") for r in records if r.get(col) or r.get("email")]
    engineers = [e for e in engineers if e and e not in exclude_reviewers]
    if not engineers:
        return "no_reviewer_available"
    last = get_last_assigned_reviewer(level)
    if last and last in engineers:
        idx = (engineers.index(last) + 1) % len(engineers)
        return engineers[idx]
    return engineers[0]


def select_reviewer(level: str, exclude_reviewers: list[str] = None) -> str:
    """Select reviewer: capacity-based if sheet has Capacity/Current_Load, else round-robin."""
    records = _get_engineer_records(level)
    if records:
        logger.info(f"select_reviewer: level={level}, record keys={list(records[0].keys())}")
    has_capacity = records and any("Current_Load" in r or "Capacity" in r for r in records)
    if has_capacity:
        logger.info(f"select_reviewer: using capacity-based assignment for {level}")
        return select_reviewer_capacity_based(level, exclude_reviewers)
    logger.info(f"select_reviewer: falling back to round-robin for {level} (has_capacity={has_capacity})")
    return select_reviewer_round_robin_fallback(level, exclude_reviewers)


def get_all_reviewers() -> list[str]:
    try:
        client = get_sheets_client()
        spreadsheet = client.open_by_key(SPREADSHEET_ID)
        all_emails = set()
        for sheet_name, col in [("engg_info_l1", "Engineers - L1"), ("engg_info_l2", "Engineers - L2")]:
            try:
                sheet = spreadsheet.worksheet(sheet_name)
                for r in sheet.get_all_records():
                    e = r.get(col, "")
                    if e:
                        all_emails.add(e)
            except Exception:
                pass
        return sorted(all_emails)
    except Exception as e:
        logger.error(f"Error fetching reviewers: {e}")
        return []


def get_pr_details(pr_id: str) -> Optional[dict]:
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if not r:
            return None
        row = sheet.row_values(r)
        return {
            "pr_id": row[0] if len(row) > 0 else "",
            "pr_url": row[1] if len(row) > 1 else "",
            "requester": row[2] if len(row) > 2 else "",
            "type": row[3] if len(row) > 3 else "",
            "level": row[4] if len(row) > 4 else "",
            "description": row[5] if len(row) > 5 else "",
            "test_cases_covered": row[6] if len(row) > 6 else "",
            "service": row[7] if len(row) > 7 else "",
            "reviewer": row[8] if len(row) > 8 else "",
            "status": row[9] if len(row) > 9 else "",
        }
    except Exception as e:
        logger.error(f"Error getting PR details: {e}")
        return None


def get_message_ts(pr_id: str) -> Optional[str]:
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if not r:
            return None
        ts = sheet.cell(r, 16).value
        return ts.lstrip("'") if ts else None
    except Exception as e:
        logger.error(f"Error getting message_ts: {e}")
        return None


def post_thread_update(client, message_ts: str, text: str) -> bool:
    if not message_ts:
        return False
    try:
        client.chat_postMessage(channel=PR_REVIEWS_CHANNEL, thread_ts=message_ts, text=text)
        return True
    except Exception as e:
        logger.error(f"Error posting thread update: {e}")
        return False


def post_pr_to_channel(client, pr_id: str, pr_url: str, requester_email: str,
                       level: str, complexity: str, service: str, description: str,
                       pr_type: str = "") -> Optional[str]:
    try:
        resp = client.chat_postMessage(
            channel=PR_REVIEWS_CHANNEL,
            text=f"📋 New PR Review Request: {pr_id}",
            blocks=[{
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"📋 *New PR Review Request*\n\n"
                        f"*PR:* <{pr_url}|{pr_id}>\n"
                        f"*Requester:* {requester_email}\n"
                        f"*Level:* {level}\n"
                        f"*Type:* {pr_type}\n"
                        f"*Service:* {service}\n\n"
                        f"*Description:* {description[:200]}{'...' if len(description) > 200 else ''}"
                    )
                }
            }]
        )
        return resp.get("ts")
    except Exception as e:
        logger.error(f"Error posting to channel: {e}")
        return None


def notify_reviewer(client, reviewer_email: str, pr_id: str, pr_url: str,
                    requester_email: str, level: str, complexity: str,
                    service: str, description: str):
    try:
        user_id = get_user_id_by_email(client, reviewer_email)
        if not user_id:
            logger.warning(f"Could not find Slack user for {reviewer_email}")
            return False
        client.chat_postMessage(
            channel=user_id,
            text=f"🔔 New PR Review Assigned: {pr_id}",
            blocks=[
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            f"🔔 *New PR Review Assigned to You*\n\n"
                            f"*PR:* <{pr_url}|{pr_id}>\n"
                            f"*Requester:* {requester_email}\n"
                            f"*Level:* {level}\n"
                            f"*Service:* {service}\n"
                            f"*Description:* {description[:100]}{'...' if len(description) > 100 else ''}"
                        )
                    }
                },
                {
                    "type": "actions",
                    "block_id": f"pr_action_{pr_id}",
                    "elements": [
                        {"type": "button", "text": {"type": "plain_text", "text": "✅ Accept"},
                         "style": "primary", "action_id": "accept_pr", "value": pr_id},
                        {"type": "button", "text": {"type": "plain_text", "text": "❌ Decline"},
                         "style": "danger", "action_id": "decline_pr", "value": pr_id}
                    ]
                }
            ]
        )
        return True
    except Exception as e:
        logger.error(f"Error notifying reviewer: {e}")
        return False


def get_user_email(client, user_id: str) -> str:
    try:
        result = client.users_info(user=user_id)
        if result.get("ok"):
            email = result["user"].get("profile", {}).get("email", "")
            if email:
                return email
        return user_id
    except Exception as e:
        logger.error(f"Error fetching user email: {e}")
        return user_id


def get_user_id_by_email(client, email: str) -> Optional[str]:
    try:
        result = client.users_lookupByEmail(email=email)
        if result.get("ok"):
            return result["user"]["id"]
        return None
    except Exception as e:
        logger.error(f"Error looking up email {email}: {e}")
        return None


# =============================================================================
# Sheet Operations
# =============================================================================


def append_pr_to_sheet(pr_id: str, pr_url: str, requester: str, level: str, complexity: str,
                       description: str, service: str, pr_type: str,
                       test_cases_covered: str, reviewer: str, message_ts: str = "",
                       status_override: str = "") -> bool:
    try:
        sheet = get_pr_reviews_sheet()
        # A=PR ID, B=PR URL, C=Requester, D=Type, E=Level,
        # F=Description, G=Test Cases, H=Service, I=Reviewer, J=Status,
        # K=ETA, L=Remarks, M=Raised At, N=Accepted At, O=Finished At,
        # P=Message TS, Q=Attempt_Count, R=Declined_Reviewers
        status = status_override or STATUS_TO_BE_PICKED
        row = [
            pr_id, pr_url, requester, pr_type, level, description,
            test_cases_covered, service, reviewer, status,
            "", "", datetime.now().isoformat(), "", "",
            f"'{message_ts}" if message_ts else "", "1", ""
        ]
        sheet.append_row(row, value_input_option="USER_ENTERED")
        return True
    except Exception as e:
        logger.error(f"Error appending to sheet: {e}")
        return False


def _find_latest_pr_row(sheet, pr_id: str) -> Optional[int]:
    """Find the last (most recent) row matching pr_id to avoid stale duplicates."""
    try:
        cells = sheet.findall(pr_id)
        if not cells:
            return None
        return max(cell.row for cell in cells)
    except Exception:
        return None


def update_pr_status(pr_id: str, new_status: str, remarks: str = "", accepted_at: str = "",
                     finished_at: str = "", eta: str = "") -> bool:
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if not r:
            logger.warning(f"update_pr_status: PR {pr_id} not found in sheet")
            return False
        logger.info(f"update_pr_status: PR {pr_id} at row {r}, setting status={new_status}, eta={eta}, remarks={remarks[:20] if remarks else ''}")
        # J=Status, K=ETA, L=Remarks, N=Accepted At, O=Finished At
        updates = [{"range": f"J{r}", "values": [[new_status]]}]
        if eta:
            updates.append({"range": f"K{r}", "values": [[eta]]})
        if remarks:
            updates.append({"range": f"L{r}", "values": [[remarks]]})
        if accepted_at:
            updates.append({"range": f"N{r}", "values": [[accepted_at]]})
        if finished_at:
            updates.append({"range": f"O{r}", "values": [[finished_at]]})
        sheet.batch_update(updates, value_input_option="USER_ENTERED")
        logger.info(f"update_pr_status: Successfully updated row {r}")
        return True
    except Exception as e:
        logger.error(f"Error updating status: {e}")
        return False


def get_pr_attempt_info(pr_id: str) -> tuple[int, list[str]]:
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if not r:
            return 1, []
        attempt = _parse_int(sheet.cell(r, 17).value, 1)
        declined = (sheet.cell(r, 18).value or "").split(",")
        declined = [d.strip() for d in declined if d.strip()]
        return attempt, declined
    except Exception as e:
        return 1, []


def reassign_pr_reviewer(pr_id: str, new_reviewer: str, declined_reviewer: str) -> bool:
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if not r:
            return False
        attempt = _parse_int(sheet.cell(r, 17).value, 1) + 1
        declined = (sheet.cell(r, 18).value or "").split(",")
        declined = [d.strip() for d in declined if d.strip()]
        if declined_reviewer and declined_reviewer not in declined:
            declined.append(declined_reviewer)
        sheet.batch_update([
            {"range": f"I{r}", "values": [[new_reviewer]]},
            {"range": f"J{r}", "values": [[STATUS_TO_BE_PICKED]]},
            {"range": f"Q{r}", "values": [[str(attempt)]]},
            {"range": f"R{r}", "values": [[",".join(declined)]]},
        ], value_input_option="RAW")
        return True
    except Exception as e:
        logger.error(f"Error reassigning: {e}")
        return False


def mark_pr_exhausted(pr_id: str, declined_reviewer: str) -> bool:
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if not r:
            return False
        declined = (sheet.cell(r, 18).value or "").split(",")
        declined = [d.strip() for d in declined if d.strip()]
        if declined_reviewer and declined_reviewer not in declined:
            declined.append(declined_reviewer)
        sheet.batch_update([
            {"range": f"J{r}", "values": [[STATUS_DECLINED]]},
            {"range": f"R{r}", "values": [[",".join(declined)]]},
        ], value_input_option="RAW")
        return True
    except Exception as e:
        return False


# =============================================================================
# Modal
# =============================================================================


def _get_reviewers_by_level(level: str) -> list[str]:
    """Get reviewer emails for a specific level."""
    records = _get_engineer_records(level)
    col = "Engineers - L1" if level == "L1" else "Engineers - L2"
    return [r.get(col) or r.get("email", "") for r in records if r.get(col) or r.get("email")]


def _build_reviewer_options(emails: list[str], level_label: str) -> list[dict]:
    options = []
    for email in emails:
        name = email.split("@")[0].replace(".", " ").title()
        options.append({"text": {"type": "plain_text", "text": f"[{level_label}] {name} ({email})"}, "value": email})
    return options


def build_pr_review_modal(l1_reviewers: list[str] = None, l2_reviewers: list[str] = None):
    service_options = [{"text": {"type": "plain_text", "text": s}, "value": s} for s in SEARCH_SERVICES]
    service_options.append({"text": {"type": "plain_text", "text": "Other (type below)"}, "value": "__OTHER__"})
    type_options = [{"text": {"type": "plain_text", "text": t}, "value": t} for t in PR_TYPES]

    l1_options = _build_reviewer_options(l1_reviewers or [], "L1")
    l2_options = _build_reviewer_options(l2_reviewers or [], "L2")

    blocks = [
        {"type": "input", "block_id": "pr_url_block",
         "element": {"type": "plain_text_input", "action_id": "pr_url_input",
                     "placeholder": {"type": "plain_text", "text": "https://github.com/org/repo/pull/123"}},
         "label": {"type": "plain_text", "text": "PR URL"},
         "hint": {"type": "plain_text", "text": "Must be a valid GitHub PR URL"}},
        {"type": "input", "block_id": "level_block",
         "element": {"type": "static_select", "action_id": "level_select",
                     "placeholder": {"type": "plain_text", "text": "Select review round"},
                     "options": [{"text": {"type": "plain_text", "text": "L1"}, "value": "L1"},
                                {"text": {"type": "plain_text", "text": "L2"}, "value": "L2"}]},
         "label": {"type": "plain_text", "text": "Level"}},
        {"type": "input", "block_id": "type_block",
         "element": {"type": "static_select", "action_id": "type_select",
                     "placeholder": {"type": "plain_text", "text": "Select type"}, "options": type_options},
         "label": {"type": "plain_text", "text": "Type"}},
        {"type": "input", "block_id": "service_block",
         "element": {"type": "static_select", "action_id": "service_select",
                     "placeholder": {"type": "plain_text", "text": "Select service"}, "options": service_options},
         "label": {"type": "plain_text", "text": "Service"}},
        {"type": "input", "block_id": "service_custom_block",
         "element": {"type": "plain_text_input", "action_id": "service_custom_input",
                     "placeholder": {"type": "plain_text", "text": "Only fill if 'Other' selected above"}},
         "label": {"type": "plain_text", "text": "Custom Service"},
         "hint": {"type": "plain_text", "text": "Only used if you selected 'Other' in Service"},
         "optional": True},
        {"type": "input", "block_id": "desc_block",
         "element": {"type": "plain_text_input", "action_id": "desc_input", "multiline": True, "min_length": 10,
                     "placeholder": {"type": "plain_text", "text": "Describe what this PR does..."}},
         "label": {"type": "plain_text", "text": "Description"},
         "hint": {"type": "plain_text", "text": "Min 10 characters"}},
        {"type": "input", "block_id": "test_cases_block",
         "element": {"type": "plain_text_input", "action_id": "test_cases_input", "multiline": True,
                     "placeholder": {"type": "plain_text", "text": "Describe test cases covered (optional)"}},
         "label": {"type": "plain_text", "text": "Test Cases Covered"}, "optional": True},
    ]
    # Manual reviewer: show L1 reviewers and L2 reviewers grouped
    all_reviewer_options = l1_options + l2_options
    if all_reviewer_options:
        option_groups = []
        if l1_options:
            option_groups.append({
                "label": {"type": "plain_text", "text": "L1 Reviewers (R1)"},
                "options": l1_options
            })
        if l2_options:
            option_groups.append({
                "label": {"type": "plain_text", "text": "L2 Reviewers (R2)"},
                "options": l2_options
            })
        blocks.append({
            "type": "input", "block_id": "manual_reviewer_block",
            "element": {"type": "static_select", "action_id": "manual_reviewer_select",
                        "placeholder": {"type": "plain_text", "text": "Select reviewer (or leave empty for auto-assign)"},
                        "option_groups": option_groups},
            "label": {"type": "plain_text", "text": "Manual Reviewer Assignment"},
            "hint": {"type": "plain_text", "text": "Pick from L1 for R1 review, L2 for R2 review"},
            "optional": True
        })
    return {"type": "modal", "callback_id": "pr_review_submission",
            "title": {"type": "plain_text", "text": "Request PR Review"},
            "submit": {"type": "plain_text", "text": "Submit"}, "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": blocks}


# =============================================================================
# Handlers
# =============================================================================


@app.command("/request-search-review")
def handle_request_pr_review(ack, body, client):
    ack()
    try:
        # Open modal immediately (trigger_id expires in 3s, Google Sheets is slow)
        resp = client.views_open(trigger_id=body["trigger_id"],
                                 view=build_pr_review_modal())
        # Then fetch reviewers and update the modal with manual reviewer dropdown
        def _update_modal_with_reviewers():
            try:
                view_id = resp.get("view", {}).get("id")
                if not view_id:
                    return
                l1_reviewers = _get_reviewers_by_level("L1")
                l2_reviewers = _get_reviewers_by_level("L2")
                if l1_reviewers or l2_reviewers:
                    client.views_update(view_id=view_id,
                                        view=build_pr_review_modal(l1_reviewers=l1_reviewers, l2_reviewers=l2_reviewers))
            except Exception as e:
                logger.error(f"Error updating modal with reviewers: {e}")
        threading.Thread(target=_update_modal_with_reviewers, daemon=True).start()
    except Exception as e:
        logger.error(f"Error opening modal: {e}")


@app.view("pr_review_submission")
def handle_pr_review_submission(ack, body, client, view):
    values = view["state"]["values"]
    pr_url = values["pr_url_block"]["pr_url_input"]["value"]
    level = values["level_block"]["level_select"]["selected_option"]["value"]
    complexity = ""
    pr_type = (values.get("type_block", {}).get("type_select", {}).get("selected_option", {}).get("value") or "")
    service = (values.get("service_block", {}).get("service_select", {}).get("selected_option", {}).get("value") or "")
    custom_service = (values.get("service_custom_block", {}).get("service_custom_input", {}).get("value") or "").strip()
    if service == "__OTHER__":
        service = custom_service
    description = values["desc_block"]["desc_input"]["value"]
    test_cases = (values.get("test_cases_block", {}).get("test_cases_input", {}).get("value") or "")
    manual_reviewer = (values.get("manual_reviewer_block", {}).get("manual_reviewer_select", {})
                       .get("selected_option", {}) or {}).get("value", "") or ""

    errors = {}
    is_valid, err = validate_pr_url(pr_url)
    if not is_valid:
        errors["pr_url_block"] = err
    if len(description) < 10:
        errors["desc_block"] = "Description must be at least 10 characters"
    pr_id = derive_pr_id(pr_url) if is_valid else ""
    if is_valid and pr_id and check_duplicate_pr(pr_id):
        errors["pr_url_block"] = f"PR {pr_id} already has an open review request"
    if is_valid and not pr_id:
        errors["pr_url_block"] = "Could not parse PR URL. Please check the format."
    if manual_reviewer and not _has_capacity(manual_reviewer, level):
        errors["manual_reviewer_block"] = f"{manual_reviewer} is at full capacity. Choose someone else or leave empty for auto-assign."
    if not service:
        errors["service_custom_block"] = "Type the service name here since you selected 'Other'."

    if errors:
        ack(response_action="errors", errors=errors)
        return

    ack()
    requester = body["user"]["id"]
    requester_email = get_user_email(client, requester)

    # Post to channel first
    message_ts = post_pr_to_channel(client, pr_id, pr_url, requester_email, level, complexity, service, description, pr_type)

    # Immediate ack in thread (UX improvement)
    if message_ts:
        post_thread_update(client, message_ts, "⏳ Request received, assigning reviewer...")

    # Select reviewer
    if manual_reviewer:
        reviewer = manual_reviewer
        assignment_type = "manually assigned"
        increment_reviewer_load(reviewer, level)
    else:
        reviewer = select_reviewer(level)
        assignment_type = "auto-assigned"

    if reviewer == "no_reviewer_available":
        # All reviewers full — add to waitlist
        waitlist_success = append_pr_to_sheet(
            pr_id, pr_url, requester_email, level, complexity, description,
            service, pr_type, test_cases, "", message_ts or "", status_override=STATUS_WAITLISTED,
        )
        if waitlist_success and message_ts:
            post_thread_update(client, message_ts,
                               f"⏳ *Waitlisted* — all {level} reviewers are at full capacity. Will auto-assign as soon as a reviewer frees up.")
        client.chat_postMessage(channel=requester, text=(
            f"⏳ *PR added to waitlist*\n\n"
            f"*PR:* <{pr_url}|{pr_id}>\n*Level:* {level}\n*Status:* {STATUS_WAITLISTED}\n\n"
            f"All {level} reviewers are at full capacity. You'll be notified when a reviewer is assigned."
        ))
        # Immediate one-off GitHub poll for this new PR (runs in background)
        threading.Thread(target=_poll_pr_immediately, args=(pr_id, pr_url, message_ts or ""), daemon=True).start()
        return

    # Thread update: reviewer assigned
    if message_ts:
        post_thread_update(client, message_ts, f"👤 *Reviewer Assigned:* {reviewer} ({assignment_type})\n_Reviewer has been notified via DM_")

    success = append_pr_to_sheet(pr_id, pr_url, requester_email, level, complexity, description,
                                service, pr_type, test_cases, reviewer, message_ts or "")

    if success:
        client.chat_postMessage(channel=requester, text=(
            f"✅ *PR review request created*\n\n"
            f"*PR:* <{pr_url}|{pr_id}>\n*Level:* {level}\n"
            f"*Type:* {pr_type}\n*Service:* {service}\n*Assigned Reviewer:* {reviewer}\n"
            f"*Status:* {STATUS_TO_BE_PICKED}"
        ))
        notify_reviewer(client, reviewer, pr_id, pr_url, requester_email, level, complexity, service, description)
        # Immediate one-off GitHub poll for this new PR (runs in background)
        threading.Thread(target=_poll_pr_immediately, args=(pr_id, pr_url, message_ts or ""), daemon=True).start()
    else:
        decrement_reviewer_load(reviewer, level)  # Rollback load if sheet failed
        client.chat_postMessage(channel=requester, text=f"❌ Failed to create PR review request. Please try again.")


# =============================================================================
# Accept / Decline / Complete
# =============================================================================


def _send_accept_followup(client, user_id: str, pr_id: str):
    client.chat_postMessage(channel=user_id, text=f"✅ You have *accepted* the PR review for *{pr_id}*. Status updated to REVIEWING.")
    client.chat_postMessage(channel=user_id, text=f"When you're done reviewing {pr_id}, click below:",
                            blocks=[
                                {"type": "section", "text": {"type": "mrkdwn", "text": f"📝 *PR Review in Progress:* {pr_id}\n\nWhen you've completed your review, click the button below."}},
                                {"type": "actions", "block_id": f"comp_{pr_id}",
                                 "elements": [{"type": "button", "text": {"type": "plain_text", "text": "✅ Review Completed"},
                                               "style": "primary", "action_id": "done_review", "value": pr_id}]}
                            ])


@app.action("accept_pr")
def handle_accept_pr(ack, body, client):
    ack()
    pr_id = body["actions"][0]["value"]
    pr_details = get_pr_details(pr_id)
    if pr_details and pr_details.get("status") in [STATUS_REVIEWING, STATUS_COMPLETED, STATUS_DECLINED]:
        client.chat_postMessage(channel=body["user"]["id"],
                                text=f"⚠️ PR *{pr_id}* is already *{pr_details['status']}*. No action needed.")
        return
    trigger_id = body.get("trigger_id")
    if not trigger_id:
        return
    eta_options = [{"text": {"type": "plain_text", "text": "Same day"}, "value": "0"}]
    eta_options += [{"text": {"type": "plain_text", "text": f"{i} day(s)"}, "value": str(i)} for i in range(1, 6)]
    try:
        client.views_open(trigger_id=trigger_id, view={
            "type": "modal", "callback_id": "accept_pr_submission", "private_metadata": pr_id,
            "title": {"type": "plain_text", "text": "Accept PR Review"},
            "submit": {"type": "plain_text", "text": "Accept"}, "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f"You are accepting the review for *{pr_id}*. Select your ETA."}},
                {"type": "input", "block_id": "eta_block",
                 "element": {"type": "static_select", "action_id": "eta_select",
                             "placeholder": {"type": "plain_text", "text": "Select ETA"},
                             "options": eta_options},
                 "label": {"type": "plain_text", "text": "ETA"}}
            ]
        })
    except Exception as e:
        logger.exception(f"accept_pr failed: {e}")
        try:
            client.chat_postMessage(channel=body["user"]["id"], text=f"❌ Could not open ETA form. Please try again.")
        except Exception:
            pass


def _run_accept_after_submit(client, user_id: str, pr_id: str, eta: str):
    accepted_at = datetime.now().isoformat()
    if update_pr_status(pr_id, STATUS_REVIEWING, accepted_at=accepted_at, eta=eta):
        _send_accept_followup(client, user_id, pr_id)
        msg_ts = get_message_ts(pr_id)
        if msg_ts:
            reviewer_email = get_user_email(client, user_id)
            eta_txt = f" (ETA: {eta} day(s))" if eta and eta != "0" else " (Same day)"
            post_thread_update(client, msg_ts, f"✅ *Accepted* by {reviewer_email}{eta_txt}")
    else:
        client.chat_postMessage(channel=user_id, text=f"❌ Failed to update PR {pr_id}.")


@app.view("accept_pr_submission")
def handle_accept_submission(ack, body, client, view):
    ack()
    pr_id = view.get("private_metadata", "")
    user_id = (body.get("user") or {}).get("id", "")
    eta = (view.get("state", {}).get("values", {}).get("eta_block", {}).get("eta_select", {}).get("selected_option", {}).get("value", "0"))
    if pr_id and user_id:
        threading.Thread(target=_run_accept_after_submit, args=(client, user_id, pr_id, eta), daemon=True).start()


@app.action("decline_pr")
def handle_decline_pr(ack, body, client):
    ack()
    pr_id = body["actions"][0]["value"]
    pr_details = get_pr_details(pr_id)
    if pr_details and pr_details.get("status") in [STATUS_REVIEWING, STATUS_COMPLETED, STATUS_DECLINED]:
        client.chat_postMessage(channel=body["user"]["id"],
                                text=f"⚠️ PR *{pr_id}* is already *{pr_details['status']}*. Cannot decline.")
        return
    client.views_open(trigger_id=body["trigger_id"], view={
        "type": "modal", "callback_id": "decline_pr_submission", "private_metadata": pr_id,
        "title": {"type": "plain_text", "text": "Decline PR Review"},
        "submit": {"type": "plain_text", "text": "Submit"}, "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"You are declining the review for *{pr_id}*.\n\n_This helps us assign someone else and track capacity._"}},
            {"type": "input", "block_id": "remarks_block",
             "element": {"type": "plain_text_input", "action_id": "remarks_input", "multiline": True, "min_length": 10,
                         "placeholder": {"type": "plain_text", "text": "Please provide a reason for declining..."}},
             "label": {"type": "plain_text", "text": "Reason for Declining"},
             "hint": {"type": "plain_text", "text": "Mandatory (min 10 characters)"}}
        ]
    })


@app.action("done_review")
def handle_done_review(ack, body, client):
    ack()
    pr_id = body["actions"][0]["value"]
    pr_details = get_pr_details(pr_id)
    if pr_details and pr_details.get("status") == STATUS_COMPLETED:
        client.chat_postMessage(channel=body["user"]["id"],
                                text=f"⚠️ PR *{pr_id}* is already *COMPLETED*. No action needed.")
        return
    client.views_open(trigger_id=body["trigger_id"], view={
        "type": "modal", "callback_id": "complete_review_submission", "private_metadata": pr_id,
        "title": {"type": "plain_text", "text": "Complete Review"},
        "submit": {"type": "plain_text", "text": "Submit"}, "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"Completing review for *{pr_id}*"}},
            {"type": "input", "block_id": "done_remarks_block",
             "element": {"type": "plain_text_input", "action_id": "done_remarks_input", "multiline": True, "min_length": 10,
                         "placeholder": {"type": "plain_text", "text": "Add your review remarks, feedback, or notes..."}},
             "label": {"type": "plain_text", "text": "Review Remarks"},
             "hint": {"type": "plain_text", "text": "Mandatory (min 10 characters)"}}
        ]
    })


@app.view("complete_review_submission")
def handle_complete_review(ack, body, client, view):
    pr_id = view["private_metadata"]
    user_id = body["user"]["id"]
    values = view["state"]["values"]
    remarks = values.get("done_remarks_block", {}).get("done_remarks_input", {}).get("value", "")
    if len(remarks) < 10:
        ack(response_action="errors", errors={"done_remarks_block": "Remarks must be at least 10 characters"})
        return
    ack()
    pr_details = get_pr_details(pr_id)
    finished_at = datetime.now().isoformat()
    if update_pr_status(pr_id, STATUS_COMPLETED, remarks=remarks, finished_at=finished_at):
        if pr_details:
            decrement_reviewer_load(pr_details.get("reviewer", ""), pr_details.get("level", ""))
            process_waitlist(pr_details.get("level", ""), client)
        msg_ts = get_message_ts(pr_id)
        if msg_ts:
            reviewer_email = get_user_email(client, user_id)
            post_thread_update(client, msg_ts, f"🎉 *Review Completed* by {reviewer_email}\n*Remarks:* {remarks[:100]}{'...' if len(remarks) > 100 else ''}")
        client.chat_postMessage(channel=user_id, text=f"✅ *Review completed* for *{pr_id}*!\n*Remarks:* {remarks}")
    else:
        client.chat_postMessage(channel=user_id, text=f"❌ Failed to update PR {pr_id}.")


@app.view("decline_pr_submission")
def handle_decline_submission(ack, body, client, view):
    pr_id = view["private_metadata"]
    remarks = view["state"]["values"]["remarks_block"]["remarks_input"]["value"]
    user_id = body["user"]["id"]
    if len(remarks) < 10:
        ack(response_action="errors", errors={"remarks_block": "Reason must be at least 10 characters"})
        return
    ack()
    pr_details = get_pr_details(pr_id)
    if not pr_details:
        client.chat_postMessage(channel=user_id, text=f"❌ Could not find PR {pr_id}.")
        return
    current_reviewer = pr_details.get("reviewer", "")
    level = pr_details.get("level", "")
    pr_url = pr_details.get("pr_url", "")
    requester = pr_details.get("requester", "")
    attempt_count, declined_list = get_pr_attempt_info(pr_id)
    message_ts = get_message_ts(pr_id)
    declining_email = get_user_email(client, user_id)

    decrement_reviewer_load(current_reviewer, level)
    process_waitlist(level, client)

    if message_ts:
        post_thread_update(client, message_ts, f"❌ *Declined* by {declining_email} (Attempt {attempt_count}/3)\n*Reason:* {remarks[:100]}{'...' if len(remarks) > 100 else ''}")

    if attempt_count >= 3:
        mark_pr_exhausted(pr_id, current_reviewer)
        if message_ts:
            post_thread_update(client, message_ts, "🚫 *PR Review Request Exhausted*\n_Declined 3 times. Please reassign manually._")
            _post_reassign_button_in_thread(client, message_ts, pr_id)
        client.chat_postMessage(channel=user_id, text=f"❌ You have *declined* PR *{pr_id}*.\n⚠️ This was the 3rd decline. No more automatic reassignments.")
        return

    exclude = declined_list + ([current_reviewer] if current_reviewer not in declined_list else [])
    new_reviewer = select_reviewer(level, exclude_reviewers=exclude)

    if new_reviewer == "no_reviewer_available":
        mark_pr_exhausted(pr_id, current_reviewer)
        if message_ts:
            post_thread_update(client, message_ts, "🚫 *No Available Reviewers*\n_All eligible reviewers have declined._")
            _post_reassign_button_in_thread(client, message_ts, pr_id)
        client.chat_postMessage(channel=user_id, text=f"❌ You have *declined* PR *{pr_id}*.\n⚠️ No other reviewers available.")
        return

    if reassign_pr_reviewer(pr_id, new_reviewer, current_reviewer):
        if message_ts:
            post_thread_update(client, message_ts, f"🔄 *Reassigned* to {new_reviewer} (Attempt {attempt_count + 1}/3)")
            _post_reassign_button_in_thread(client, message_ts, pr_id)
        client.chat_postMessage(channel=user_id, text=f"❌ You have *declined* PR *{pr_id}*.\n🔄 Reassigned to {new_reviewer}.")
        notify_reviewer(client, new_reviewer, pr_id, pr_url, requester, level,
                       pr_details.get("complexity", ""), pr_details.get("service", ""),
                       pr_details.get("description", ""))
    else:
        client.chat_postMessage(channel=user_id, text=f"❌ You have *declined* PR *{pr_id}*.\n⚠️ Failed to reassign.")


# =============================================================================
# Manual Reassign
# =============================================================================


def _get_reassignable_prs() -> list[dict]:
    """Return PRs in active states (TO_BE_PICKED / REVIEWING / WAITLISTED) for reassignment."""
    try:
        sheet = get_pr_reviews_sheet()
        records = sheet.get_all_records()
        active = []
        for rec in records:
            if rec.get("Status", "") in (STATUS_TO_BE_PICKED, STATUS_REVIEWING, STATUS_WAITLISTED):
                active.append({
                    "pr_id": rec.get("PR ID", ""),
                    "level": rec.get("Level", ""),
                    "reviewer": rec.get("Reviewer", ""),
                    "status": rec.get("Status", ""),
                })
        return active
    except Exception as e:
        logger.error(f"Error fetching reassignable PRs: {e}")
        return []


def _post_reassign_button_in_thread(client, message_ts: str, pr_id: str):
    """Post a message with a Reassign button in the thread."""
    try:
        client.chat_postMessage(
            channel=PR_REVIEWS_CHANNEL,
            thread_ts=message_ts,
            text=f"Need to reassign {pr_id}?",
            blocks=[
                {"type": "section", "text": {"type": "mrkdwn",
                    "text": "_Want to pick a different reviewer?_"}},
                {"type": "actions",
                 "block_id": f"reassign_thread_{pr_id}",
                 "elements": [{
                     "type": "button",
                     "text": {"type": "plain_text", "text": "🔄 Reassign Reviewer"},
                     "action_id": "open_reassign_modal",
                     "value": pr_id
                 }]},
            ]
        )
    except Exception as e:
        logger.error(f"Error posting reassign button for {pr_id}: {e}")


def _build_reassign_modal_for_pr(pr_id: str) -> dict:
    """Build a reassign modal with the PR locked and only reviewer dropdown visible."""
    pr_details = get_pr_details(pr_id)
    if not pr_details:
        return {
            "type": "modal", "callback_id": "reassign_pr_submission",
            "title": {"type": "plain_text", "text": "Reassign PR"},
            "close": {"type": "plain_text", "text": "Close"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"❌ PR *{pr_id}* not found."}}],
        }

    level = pr_details.get("level", "")
    current_reviewer = pr_details.get("reviewer", "")
    # Only show reviewers with available capacity and exclude current reviewer
    all_reviewers = _get_reviewers_by_level(level)
    reviewers = [r for r in all_reviewers if r != current_reviewer and _has_capacity(r, level)]

    if not reviewers:
        return {
            "type": "modal", "callback_id": "reassign_pr_submission",
            "title": {"type": "plain_text", "text": "Reassign PR"},
            "close": {"type": "plain_text", "text": "Close"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn",
                "text": f"❌ No {level} reviewers with available capacity. Try again later when someone frees up."}}],
        }
    reviewer_opts = _build_reviewer_options(reviewers, level)

    return {
        "type": "modal", "callback_id": "reassign_pr_submission",
        "private_metadata": pr_id,
        "title": {"type": "plain_text", "text": "Reassign PR"},
        "submit": {"type": "plain_text", "text": "Reassign"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn",
                "text": (f"*PR:* <{pr_details.get('pr_url', '')}|{pr_id}>\n"
                         f"*Level:* {level}\n"
                         f"*Current Reviewer:* {pr_details.get('reviewer', '—')}\n"
                         f"*Status:* {pr_details.get('status', '')}")}},
            {"type": "divider"},
            {"type": "input", "block_id": "new_reviewer_block",
             "element": {"type": "static_select", "action_id": "new_reviewer_select",
                         "placeholder": {"type": "plain_text", "text": f"Select new {level} reviewer"},
                         "options": reviewer_opts},
             "label": {"type": "plain_text", "text": "New Reviewer"}},
        ],
    }


@app.action("open_reassign_modal")
def handle_open_reassign_modal(ack, body, client):
    ack()
    pr_id = body["actions"][0]["value"]
    try:
        client.views_open(trigger_id=body["trigger_id"], view=_build_reassign_modal_for_pr(pr_id))
    except Exception as e:
        logger.error(f"Error opening reassign modal for {pr_id}: {e}")


@app.command("/reassign-search-review")
def handle_reassign_command(ack, body, client):
    ack()
    try:
        # Open empty modal immediately (trigger_id expires in 3s)
        resp = client.views_open(trigger_id=body["trigger_id"], view={
            "type": "modal", "callback_id": "reassign_pr_submission",
            "title": {"type": "plain_text", "text": "Reassign PR"},
            "submit": {"type": "plain_text", "text": "Reassign"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Loading active PRs..."}}],
        })

        def _populate():
            try:
                view_id = resp.get("view", {}).get("id")
                if not view_id:
                    return
                prs = _get_reassignable_prs()
                # Only show reviewers with available capacity
                l1 = [r for r in _get_reviewers_by_level("L1") if _has_capacity(r, "L1")]
                l2 = [r for r in _get_reviewers_by_level("L2") if _has_capacity(r, "L2")]
                l1_opts = _build_reviewer_options(l1, "L1")
                l2_opts = _build_reviewer_options(l2, "L2")

                if not prs:
                    view = {
                        "type": "modal", "callback_id": "reassign_pr_submission",
                        "title": {"type": "plain_text", "text": "Reassign PR"},
                        "close": {"type": "plain_text", "text": "Close"},
                        "blocks": [{"type": "section", "text": {"type": "mrkdwn",
                                    "text": "_No active PRs available to reassign._"}}],
                    }
                else:
                    pr_options = []
                    for p in prs:
                        label = f"{p['pr_id']} ({p['level']}, {p['status']}, current: {p['reviewer'] or '—'})"
                        pr_options.append({"text": {"type": "plain_text", "text": label[:75]}, "value": p["pr_id"]})

                    option_groups = []
                    if l1_opts:
                        option_groups.append({"label": {"type": "plain_text", "text": "L1 Reviewers"}, "options": l1_opts})
                    if l2_opts:
                        option_groups.append({"label": {"type": "plain_text", "text": "L2 Reviewers"}, "options": l2_opts})

                    view = {
                        "type": "modal", "callback_id": "reassign_pr_submission",
                        "title": {"type": "plain_text", "text": "Reassign PR"},
                        "submit": {"type": "plain_text", "text": "Reassign"},
                        "close": {"type": "plain_text", "text": "Cancel"},
                        "blocks": [
                            {"type": "input", "block_id": "pr_block",
                             "element": {"type": "static_select", "action_id": "pr_select",
                                         "placeholder": {"type": "plain_text", "text": "Select PR"},
                                         "options": pr_options},
                             "label": {"type": "plain_text", "text": "PR to Reassign"}},
                            {"type": "input", "block_id": "new_reviewer_block",
                             "element": {"type": "static_select", "action_id": "new_reviewer_select",
                                         "placeholder": {"type": "plain_text", "text": "Select new reviewer"},
                                         "option_groups": option_groups},
                             "label": {"type": "plain_text", "text": "New Reviewer"},
                             "hint": {"type": "plain_text", "text": "Pick from L1 for L1 PRs, L2 for L2 PRs"}},
                        ],
                    }
                client.views_update(view_id=view_id, view=view)
            except Exception as e:
                logger.error(f"Error populating reassign modal: {e}")

        threading.Thread(target=_populate, daemon=True).start()
    except Exception as e:
        logger.error(f"Error opening reassign modal: {e}")


@app.view("reassign_pr_submission")
def handle_reassign_submission(ack, body, client, view):
    values = view["state"]["values"]
    # PR id comes from dropdown (slash command flow) or private_metadata (button flow)
    pr_id = (values.get("pr_block", {}).get("pr_select", {}).get("selected_option", {}).get("value", "")
             or view.get("private_metadata", ""))
    new_reviewer = values.get("new_reviewer_block", {}).get("new_reviewer_select", {}).get("selected_option", {}).get("value", "")
    user_id = body["user"]["id"]

    pr_details = get_pr_details(pr_id)
    if not pr_details:
        ack(response_action="errors", errors={"pr_block": f"PR {pr_id} not found in sheet."})
        return

    level = pr_details.get("level", "")
    old_reviewer = pr_details.get("reviewer", "")

    # Validate reviewer is at the right level
    level_reviewers = _get_reviewers_by_level(level)
    if new_reviewer not in level_reviewers:
        ack(response_action="errors", errors={"new_reviewer_block":
            f"{new_reviewer} is not a {level} reviewer. This PR needs a {level} reviewer."})
        return

    # Check capacity
    if not _has_capacity(new_reviewer, level):
        ack(response_action="errors", errors={"new_reviewer_block":
            f"{new_reviewer} is at full capacity."})
        return

    if new_reviewer == old_reviewer:
        ack(response_action="errors", errors={"new_reviewer_block":
            f"{new_reviewer} is already the current reviewer."})
        return

    ack()

    # Decrement old, increment new
    if old_reviewer:
        decrement_reviewer_load(old_reviewer, level)
    increment_reviewer_load(new_reviewer, level)

    # Update sheet: reviewer (I) + status → TO_BE_PICKED (J)
    try:
        sheet = get_pr_reviews_sheet()
        r = _find_latest_pr_row(sheet, pr_id)
        if r:
            sheet.batch_update([
                {"range": f"I{r}", "values": [[new_reviewer]]},
                {"range": f"J{r}", "values": [[STATUS_TO_BE_PICKED]]},
            ], value_input_option="USER_ENTERED")
    except Exception as e:
        logger.error(f"Error updating sheet for reassign: {e}")

    # Notify in thread
    msg_ts = get_message_ts(pr_id)
    if msg_ts:
        old_txt = f"from *{old_reviewer}*" if old_reviewer else "from waitlist"
        post_thread_update(client, msg_ts,
                           f"🔄 *Reassigned* {old_txt} to *{new_reviewer}* (by <@{user_id}>)\n_New reviewer has been notified via DM_")

    # Notify new reviewer via DM
    notify_reviewer(client, new_reviewer, pr_id, pr_details.get("pr_url", ""),
                    pr_details.get("requester", ""), level, "",
                    pr_details.get("service", ""), pr_details.get("description", ""))

    # Confirm to requester
    client.chat_postMessage(channel=user_id,
                            text=f"✅ Reassigned *{pr_id}* to {new_reviewer}.")


@app.event("message")
def handle_message(event, say):
    if event.get("channel_type") == "im":
        user = event.get("user")
        if user:
            say(f"Hi <@{user}>! 👋\n\nUse `/request-search-review` in the PR reviews channel to submit a PR for review.")


# =============================================================================
# GitHub Comment Polling
# =============================================================================

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
# Default: 4 hours (14400s). Override via GITHUB_POLL_INTERVAL in secrets.env.
GITHUB_POLL_INTERVAL = int(os.environ.get("GITHUB_POLL_INTERVAL", "14400"))
GITHUB_STATE_FILE = "pr_comment_state.json"
GITHUB_CHECK_STATE_FILE = "pr_check_state.json"
ACTIVE_STATUSES = {STATUS_TO_BE_PICKED, STATUS_REVIEWING}


def _load_comment_state() -> dict:
    try:
        if os.path.exists(GITHUB_STATE_FILE):
            with open(GITHUB_STATE_FILE, "r") as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"Error loading state: {e}")
    return {}


def _load_check_state() -> dict:
    try:
        if os.path.exists(GITHUB_CHECK_STATE_FILE):
            with open(GITHUB_CHECK_STATE_FILE, "r") as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"Error loading check state: {e}")
    return {}


def _save_check_state(state: dict):
    try:
        with open(GITHUB_CHECK_STATE_FILE, "w") as f:
            json.dump(state, f)
    except Exception as e:
        logger.error(f"Error saving check state: {e}")


def _save_comment_state(state: dict):
    try:
        with open(GITHUB_STATE_FILE, "w") as f:
            json.dump(state, f)
    except Exception as e:
        logger.error(f"Error saving state: {e}")


def _parse_pr_url(pr_url: str) -> Optional[tuple]:
    """Return (owner, repo, pr_number) from a GitHub PR URL."""
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)", pr_url)
    if m:
        return m.group(1), m.group(2), m.group(3)
    return None


def _github_get(url: str) -> list:
    try:
        resp = requests.get(url, headers={
            "Authorization": f"token {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
        }, timeout=10)
        if resp.status_code == 200:
            return resp.json()
        logger.warning(f"GitHub API {url} returned {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        logger.error(f"GitHub API error for {url}: {e}")
    return []


def _fetch_unresolved_review_comments(owner: str, repo: str, pr_num: str) -> list:
    """Fetch inline review comments from UNRESOLVED threads using GraphQL."""
    query = """
    query($owner: String!, $repo: String!, $num: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $num) {
          reviewThreads(first: 100) {
            nodes {
              isResolved
              comments(first: 100) {
                nodes {
                  author { login }
                  createdAt
                }
              }
            }
          }
        }
      }
    }
    """
    try:
        resp = requests.post(
            "https://api.github.com/graphql",
            headers={"Authorization": f"token {GITHUB_TOKEN}"},
            json={"query": query, "variables": {"owner": owner, "repo": repo, "num": int(pr_num)}},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning(f"GraphQL {resp.status_code}: {resp.text[:200]}")
            return []
        threads = (resp.json().get("data", {}).get("repository", {})
                   .get("pullRequest", {}).get("reviewThreads", {}).get("nodes", []) or [])
        results = []
        for t in threads:
            if t.get("isResolved"):
                continue
            for c in (t.get("comments", {}) or {}).get("nodes", []) or []:
                author = ((c.get("author") or {}).get("login")) or "?"
                created_at = c.get("createdAt", "")
                if created_at:
                    results.append((author, created_at, "review comment"))
        return results
    except Exception as e:
        logger.error(f"GraphQL error for {owner}/{repo}#{pr_num}: {e}")
        return []


def _fetch_pr_comments(owner: str, repo: str, pr_num: str) -> list:
    """Return list of (author, created_at, kind) tuples — ONLY inline review comments from UNRESOLVED threads."""
    return _fetch_unresolved_review_comments(owner, repo, pr_num)


def _fetch_failed_checks(owner: str, repo: str, pr_num: str) -> list:
    """Return list of failed check names for the PR's latest commit."""
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}",
            headers={"Authorization": f"token {GITHUB_TOKEN}",
                     "Accept": "application/vnd.github+json"},
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        head_sha = resp.json().get("head", {}).get("sha", "")
        if not head_sha:
            return []
        failed = []
        check_runs = _github_get(
            f"https://api.github.com/repos/{owner}/{repo}/commits/{head_sha}/check-runs?per_page=100"
        )
        # _github_get returns list directly; but this endpoint returns {check_runs: [...]}
        # Re-fetch raw to handle the wrapper
        resp2 = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/commits/{head_sha}/check-runs?per_page=100",
            headers={"Authorization": f"token {GITHUB_TOKEN}",
                     "Accept": "application/vnd.github+json"},
            timeout=10,
        )
        if resp2.status_code == 200:
            for run in resp2.json().get("check_runs", []):
                if run.get("status") == "completed" and run.get("conclusion") in ("failure", "timed_out", "action_required"):
                    failed.append(run.get("name", "?"))
        return failed
    except Exception as e:
        logger.error(f"Error fetching checks for {owner}/{repo}#{pr_num}: {e}")
        return []


def _get_active_prs() -> list[dict]:
    """Return active PRs (TO_BE_PICKED or REVIEWING) with pr_id, pr_url, reviewer, message_ts."""
    try:
        sheet = get_pr_reviews_sheet()
        records = sheet.get_all_records()
        active = []
        for rec in records:
            status = rec.get("Status", "")
            if status not in ACTIVE_STATUSES:
                continue
            pr_id = rec.get("PR ID", "")
            pr_url = rec.get("PR URL", "")
            reviewer = rec.get("Reviewer", "")
            msg_ts = str(rec.get("Message TS", "")).lstrip("'")
            if pr_id and pr_url and msg_ts:
                active.append({"pr_id": pr_id, "pr_url": pr_url, "reviewer": reviewer, "message_ts": msg_ts})
        return active
    except Exception as e:
        logger.error(f"Error fetching active PRs: {e}")
        return []


def _poll_pr_immediately(pr_id: str, pr_url: str, message_ts: str):
    """One-off poll for a single newly-added PR (runs in background thread)."""
    if not GITHUB_TOKEN or not message_ts:
        return
    parsed = _parse_pr_url(pr_url)
    if not parsed:
        return
    owner, repo, pr_num = parsed
    try:
        # Comments
        comments = _fetch_pr_comments(owner, repo, pr_num)
        if comments:
            text = f"💬 <{pr_url}|{pr_id}> has unresolved comments, please address."
            try:
                app.client.chat_postMessage(channel=PR_REVIEWS_CHANNEL, thread_ts=message_ts, text=text)
            except Exception as e:
                logger.error(f"Initial poll comment notify failed for {pr_id}: {e}")
            comment_state = _load_comment_state()
            latest = max(t for (_, t, _) in comments if t)
            comment_state[pr_id] = latest
            _save_comment_state(comment_state)

        # Failed checks
        failed = _fetch_failed_checks(owner, repo, pr_num)
        if failed:
            checks_str = ", ".join(f"`{c}`" for c in failed)
            text = f"🚨 *CI check{'s' if len(failed) > 1 else ''} failed* on <{pr_url}|{pr_id}>: {checks_str}"
            try:
                app.client.chat_postMessage(channel=PR_REVIEWS_CHANNEL, thread_ts=message_ts, text=text)
            except Exception as e:
                logger.error(f"Initial poll check notify failed for {pr_id}: {e}")
        check_state = _load_check_state()
        check_state[pr_id] = failed
        _save_check_state(check_state)
        logger.info(f"Initial poll for new PR {pr_id} complete: {len(comments)} comments, {len(failed)} failed checks")
    except Exception as e:
        logger.error(f"Initial poll error for {pr_id}: {e}")


def _poll_github_once():
    if not GITHUB_TOKEN:
        return
    state = _load_comment_state()
    check_state = _load_check_state()
    active_prs = _get_active_prs()
    if not active_prs:
        return
    logger.info(f"GitHub polling: checking {len(active_prs)} active PRs")

    for pr in active_prs:
        parsed = _parse_pr_url(pr["pr_url"])
        if not parsed:
            continue
        owner, repo, pr_num = parsed

        # ---------- Comment polling (unresolved only) ----------
        comments = _fetch_pr_comments(owner, repo, pr_num)
        if comments:
            # One reminder per PR per poll cycle if any unresolved comments exist
            text = f"💬 <{pr['pr_url']}|{pr['pr_id']}> has unresolved comments, please address."
            try:
                app.client.chat_postMessage(channel=PR_REVIEWS_CHANNEL, thread_ts=pr["message_ts"], text=text)
                logger.info(f"Posted unresolved-comment reminder for {pr['pr_id']} ({len(comments)} unresolved)")
            except Exception as e:
                logger.error(f"Error posting comment notification for {pr['pr_id']}: {e}")
            # Track latest timestamp (kept for state-file shape consistency)
            latest = max(t for (_, t, _) in comments if t)
            state[pr["pr_id"]] = latest

        # ---------- Failed check polling ----------
        failed = _fetch_failed_checks(owner, repo, pr_num)
        previously_failed = set(check_state.get(pr["pr_id"], []))
        newly_failed = [c for c in failed if c not in previously_failed]
        if newly_failed:
            checks_str = ", ".join(f"`{c}`" for c in newly_failed)
            text = f"🚨 *CI check{'s' if len(newly_failed) > 1 else ''} failed* on <{pr['pr_url']}|{pr['pr_id']}>: {checks_str}"
            try:
                app.client.chat_postMessage(channel=PR_REVIEWS_CHANNEL, thread_ts=pr["message_ts"], text=text)
                logger.info(f"Posted check failure notification for {pr['pr_id']}: {newly_failed}")
            except Exception as e:
                logger.error(f"Error posting check failure notification for {pr['pr_id']}: {e}")
        check_state[pr["pr_id"]] = failed

    _save_comment_state(state)
    _save_check_state(check_state)


def _github_poll_loop():
    # Initial poll immediately on startup (don't wait the full interval)
    logger.info("GitHub polling: running initial poll on startup")
    try:
        _poll_github_once()
    except Exception as e:
        logger.error(f"GitHub poll error on startup: {e}")

    while True:
        time.sleep(GITHUB_POLL_INTERVAL)
        try:
            _poll_github_once()
        except Exception as e:
            logger.error(f"GitHub poll error: {e}")


# =============================================================================
# Daily Status Digest
# =============================================================================

DIGEST_TIMES = [t.strip() for t in os.environ.get("DIGEST_TIMES", "10:00,17:00").split(",") if t.strip()]


def _build_digest_message() -> str:
    try:
        sheet = get_pr_reviews_sheet()
        records = sheet.get_all_records()
    except Exception as e:
        logger.error(f"Error fetching records for digest: {e}")
        return ""

    reviewing, to_be_picked, waitlisted = [], [], []
    for rec in records:
        status = rec.get("Status", "")
        entry = {
            "pr_id": rec.get("PR ID", ""),
            "pr_url": rec.get("PR URL", ""),
            "reviewer": rec.get("Reviewer", ""),
            "requester": rec.get("Requester", ""),
            "level": rec.get("Level", ""),
            "eta": rec.get("ETA", ""),
            "raised_at": rec.get("Raised At", ""),
        }
        if status == STATUS_REVIEWING:
            reviewing.append(entry)
        elif status == STATUS_TO_BE_PICKED:
            to_be_picked.append(entry)
        elif status == STATUS_WAITLISTED:
            waitlisted.append(entry)

    lines = ["*📊 Search PR Status Digest*", ""]
    if reviewing:
        lines.append(f"*🔍 In Review ({len(reviewing)}):*")
        for r in reviewing:
            eta_txt = f", ETA: {r['eta']}d" if r["eta"] else ""
            lines.append(f"• <{r['pr_url']}|{r['pr_id']}> — reviewer: *{r['reviewer']}* (by {r['requester']}, {r['level']}{eta_txt})")
        lines.append("")
    if to_be_picked:
        lines.append(f"*⏳ Waiting to be Picked ({len(to_be_picked)}):*")
        for r in to_be_picked:
            lines.append(f"• <{r['pr_url']}|{r['pr_id']}> — assigned to *{r['reviewer']}* (by {r['requester']}, {r['level']})")
        lines.append("")
    if waitlisted:
        waitlisted.sort(key=lambda x: x["raised_at"])
        lines.append(f"*🚧 Waitlisted — all reviewers full ({len(waitlisted)}):*")
        for r in waitlisted:
            lines.append(f"• <{r['pr_url']}|{r['pr_id']}> — requested by {r['requester']} ({r['level']})")
        lines.append("")
    if not reviewing and not to_be_picked and not waitlisted:
        lines.append("🎉 No active PRs. All clear!")
    return "\n".join(lines).strip()


def _digest_loop():
    last_posted = {}  # {"HH:MM": "YYYY-MM-DD"}
    logger.info(f"Digest scheduler started for times: {DIGEST_TIMES}")
    while True:
        try:
            now = datetime.now()
            time_str = now.strftime("%H:%M")
            date_str = now.strftime("%Y-%m-%d")
            if time_str in DIGEST_TIMES and last_posted.get(time_str) != date_str:
                msg = _build_digest_message()
                if msg:
                    app.client.chat_postMessage(channel=PR_REVIEWS_CHANNEL, text=msg)
                    logger.info(f"Posted daily digest at {time_str}")
                last_posted[time_str] = date_str
        except Exception as e:
            logger.error(f"Digest loop error: {e}")
        time.sleep(30)


# =============================================================================
# Main
# =============================================================================

if __name__ == "__main__":
    print("⚡️ Search PR Tracker bot is starting...", flush=True)
    if GITHUB_TOKEN:
        threading.Thread(target=_github_poll_loop, daemon=True).start()
        print(f"🐙 GitHub polling enabled (every {GITHUB_POLL_INTERVAL}s)", flush=True)
    else:
        print("ℹ️  GITHUB_TOKEN not set, skipping PR comment polling", flush=True)
    threading.Thread(target=_digest_loop, daemon=True).start()
    print(f"📅 Daily digest scheduled at: {', '.join(DIGEST_TIMES)}", flush=True)
    handler = SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"], ping_interval=30)
    print("🚀 Bot connected! Listening for events...", flush=True)
    handler.start()
