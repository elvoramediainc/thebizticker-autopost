# The Biz Ticker — GitHub Actions Auto-Post

Automated Instagram (`@thebizticker`) & Facebook Page (`The Biz Ticker`) publishing powered by **Gemini API** + **GitHub Actions** + **GitHub raw media hosting** (zero Cloudinary).

## Required GitHub Repository Secrets
Add these under **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Value |
|---|---|
| `META_PAGE_TOKEN` | Your Meta Graph API token |
| `IG_USER_ID` | `17841464369571214` |
| `META_PAGE_ID` | `1438789699328676` |
| `GEMINI_API_KEY` | Your Google AI Studio Gemini API key |

## Active Workflows
- `feed_posts.yml` — Runs daily at **09:00 IST**, **12:00 IST**, and **14:00 IST** (renders 1080×1350 Feed + 1080×1920 Story JPEGs, pushes to `media/`, and publishes via Meta Graph API v24.0).
