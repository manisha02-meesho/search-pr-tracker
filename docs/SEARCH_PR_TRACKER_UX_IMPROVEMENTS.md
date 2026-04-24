# Search PR Tracker – More User-Friendly Improvements (Plan)

This document captures UX improvements for the Search PR Tracker bot, using the Ranking team’s flow as reference. It is a separate plan from the main Search PR Tracker Bot plan.

**Code reference:** Full Ranking team implementation is in the **`pr-tracker/`** folder in this repo (`main.py`, `requirements.txt`, etc.). Use it as the baseline when implementing the Search PR Tracker.

**Assignment logic:** See [SEARCH_PR_TRACKER_ASSIGNMENT_LOGIC.md](SEARCH_PR_TRACKER_ASSIGNMENT_LOGIC.md) for capacity-based reviewer selection (SDE1=2, SDE2=3, SDE3=4, lowest-load-first).

---

## Reference: Ranking PR Tracker flow (from screenshots)

- **Slash command:** `/request-pr-review` in channel.
- **Modal:** PR URL, Level, Complexity (1–5), Type, Service (text), Description (min 10 chars), Test Cases Covered (optional), Manual Reviewer Assignment (optional dropdown).
- **Submit:** Channel message with PR details; thread reply “Reviewer Assigned: @user (auto-assigned)”, “Reviewer has been notified via DM”.
- **Reviewer DM:** Accept / Decline buttons. Decline → modal “Decline PR Review” with mandatory “Reason for Declining” (min 10 chars). Accept → modal “Accept PR Review” with “ETA (days)” dropdown, then Accept.
- **After accept:** DM shows “Review Completed” button; thread shows “Accepted by @user (ETA: 1 days)”.
- **Complete review:** Click “Review Completed” → modal “Complete Review” with “Review Remarks” (min 10 chars), Submit.
- **Done:** Thread shows “Review Completed by @user”, “Remarks: …”; DM to requester “✅ Review completed for &lt;pr&gt;! Remarks: …”. Status values: TO_BE_PICKED, REVIEWING, etc.

---

## More user-friendly improvements (vs Ranking flow)

These changes make the Search bot easier and faster to use while keeping the same end-to-end flow.

### Modal and request flow

- **Service as dropdown:** Replace free-text “Service” with a **dropdown** of Search team services (from config or Sheet). Reduces typos and keeps data consistent for reporting.
- **Fewer required fields for simple PRs:** For L1 / low-complexity PRs, consider making Description or Test Cases optional or shorter (e.g. “Brief description (optional)” with a higher min only when provided). Keep strict validation only where it adds value.
- **Progressive disclosure:** Use a **two-step modal** or **sections:** Step 1 = PR URL + Level + Complexity + Type + Service; Step 2 = Description + Test Cases + Manual Reviewer. Or keep one modal but group fields with clear headings so the form feels shorter and less overwhelming.
- **Inline validation and hints:** Show validation rules next to fields (e.g. “Min 10 characters”) in friendly copy (“Add a short description to help the reviewer”) and validate on submit with **clear, field-specific errors** (e.g. “Description is too short”) instead of generic “Validation failed.”
- **PR URL → auto-fill:** After user pastes a valid PR URL, **fetch PR title (and optionally author) from GitHub** and show them in the modal or in the channel message. Reduces duplicate typing and confirms the right PR.

### Reviewer experience (Accept / Decline / Complete)

- **ETA options:** Besides “1 day”, “2 days”, add **“Same day”** or **“Within 4 hours”** for small PRs. Keep “ETA (days)” but allow same-day as a first-class option.
- **Decline flow:** Keep mandatory reason; add a short line in the modal: “This helps us assign someone else and track capacity.” Pre-fill modal title with PR id (e.g. “Decline review for search-service#123”) so the reviewer is sure which PR they’re declining.
- **Complete Review modal:** Show **PR title and link** at the top of the “Complete Review” modal so the reviewer has context without leaving Slack. Keep “Review Remarks” with min 10 characters; consider supporting **optional** “Approve with no comment” for L1 if the team agrees.
- **One-click in DM:** Keep a single clear CTA in the reviewer DM (“Review Completed” button). Avoid extra steps before they can complete.

### Channel and thread UX

- **Immediate acknowledgment:** Post **“Request received, assigning reviewer…”** in the thread as soon as the modal is submitted (before Google Sheets/assignment). Then post **“Reviewer Assigned: @user”** when done. Avoids “try again, Sheets can be slow” by making the delay explicit and expected.
- **Rich message blocks:** In the channel message, show **PR link**, **requester**, **level**, **complexity**, **type**, **service**, **assigned reviewer**, **status**. Use Slack blocks so key info is scannable; for long description use “See more” or a short summary + link to PR.
- **Actions in thread:** Add **buttons in the thread** (or in the first message) where appropriate: e.g. “Reassign”, “Remind reviewer”, “Mark as urgent”. Only show “Reassign” to requester or admins to avoid noise.
- **Status wording:** Use **clear status labels** (e.g. “Waiting for reviewer”, “In review”, “Review done”) in addition to or instead of TO_BE_PICKED / REVIEWING so non-technical viewers understand at a glance.

### Consistency and polish

- **Same flow, clearer copy:** Use one consistent wording for the bot (e.g. “Search PR Tracker”). In DMs and threads, use the same terms (e.g. “Review completed” vs “Review done”) everywhere.
- **Help in Slack:** Add a **short help** (e.g. “What to put in Description”, “When to use Manual Reviewer”) in the modal footer or via a “Help” link that opens a short doc or Confluence link.
- **Optional Sheet link:** In the thread or DM, add an optional “View in tracker” link to the Google Sheet row so requester/reviewer can open the full record when needed.
