# Search PR Tracker Bot

A Slack bot for tracking PRs with GitHub and Google Sheets integration. Automatically assigns reviewers using capacity-based load balancing (SDE1=2, SDE2=3, SDE3=4 concurrent reviews).

---

## Setup

### 1. Install Dependencies

```bash
pip install -r requirements.txt
```

### 2. Create a Slack App 

1. Go to [api.slack.com/apps](https://api.slack.com/apps)
2. Click **Create New App** → **From scratch**
3. Name it **Search PR Tracker** and select your workspace

### 3. Configure the Slack App

#### Enable Socket Mode

- Go to **Socket Mode** in the sidebar
- Toggle **Enable Socket Mode** → ON
- Create an App-Level Token with `connections:write` scope
- Copy the token (starts with `xapp-`)

#### Set Bot Permissions

- Go to **OAuth & Permissions**
- Under **Scopes → Bot Token Scopes**, add:
  - `app_mentions:read`
  - `chat:write`
  - `im:history`
  - `im:read`
  - `commands`
  - `users:read`
  - `users:read.email` (required for looking up reviewers by email)

#### Enable Events

- Go to **Event Subscriptions**
- Toggle **Enable Events** → ON
- Under **Subscribe to bot events**, add:
  - `app_mention`
  - `message.im`

#### Create Slash Command

- Go to **Slash Commands**
- Click **Create New Command**
- **Command:** `/request-search-review`
- **Short Description:** `Request a PR review for Search team`
- **Usage Hint:** `[optional]`
- Ensure the command is enabled

### 4. Install the App

- Go to **Install App**
- Click **Install to Workspace**
- Copy the **Bot User OAuth Token** (starts with `xoxb-`)

### 5. Create a Channel

- Create a channel for PR reviews (e.g. `#search-pr-reviews`)
- Invite the bot to the channel: `/invite @Search PR Tracker`

### 6. Set Environment Variables

Copy `.env.example` to `secrets.env`:

```bash
cp .env.example secrets.env
```

Edit `secrets.env` and fill in (all values required except `PR_REVIEWS_CHANNEL`):

```
SLACK_BOT_TOKEN=xoxb-your-bot-token
SLACK_APP_TOKEN=xapp-your-app-token
CREDENTIALS_FILE=google-sheets-cred.json
SPREADSHEET_ID=your-google-spreadsheet-id
PR_REVIEWS_CHANNEL=#search-pr-reviews
```

### 7. Google Sheets Setup

#### Create a Google Cloud Service Account

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project or select existing
3. Enable **Google Sheets API** and **Google Drive API**
4. Go to **IAM & Admin** → **Service Accounts** → **Create Service Account**
5. Download the JSON key and save as `google-sheets-cred.json` in the project root
6. Share your Google Spreadsheet with the service account email (e.g. `xxx@project.iam.gserviceaccount.com`) with **Editor** access

#### Create the Spreadsheet

Create a Google Spreadsheet with these worksheets:

**1. `pr_reviews`** — One row per PR. Headers (row 1):

| PR ID | PR URL | Requester | Type | Level | Complexity | Description | Test Cases Covered | Service | Ctx Req | Reviewer | Status | ETA | Remarks | Raised At | Accepted At | Finished At | Message TS | Attempt_Count | Declined_Reviewers |
|-------|--------|-----------|------|-------|------------|-------------|-------------------|---------|---------|----------|--------|-----|---------|-----------|-------------|-------------|------------|---------------|-------------------|

**2. `engg_info_l1`** — L1 reviewers. Headers:

| Engineers - L1 | Role | Capacity | Current_Load |
|----------------|------|----------|--------------|
| alice@meesho.com | SDE1 | 2 | 0 |
| bob@meesho.com | SDE1 | 2 | 0 |

**3. `engg_info_l2`** — L2 reviewers. Headers:

| Engineers - L2 | Role | Capacity | Current_Load |
|----------------|------|----------|--------------|
| charlie@meesho.com | SDE2 | 3 | 0 |
| dave@meesho.com | SDE3 | 4 | 0 |

**Role → Capacity mapping:** SDE1=2, SDE2=3, SDE3=4 (max concurrent reviews per reviewer).

### 8. Run the Bot

```bash
python main.py
```

---

## Usage

1. Go to your PR reviews channel (e.g. `#search-pr-reviews`)
2. Run `/request-search-review`
3. Fill the modal: PR URL, Level (L1/L2), Complexity (1–5), Type, Service, Description, Test Cases, optional Manual Reviewer
4. Click **Submit**
5. A message appears in the channel; a reviewer is auto-assigned and notified via DM
6. Reviewer can **Accept** (with ETA) or **Decline** (with reason)
7. After accepting, reviewer clicks **Review Completed** when done and adds remarks

