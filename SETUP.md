# Setup Guide

Search works out of the box (Reed HTML, Earthworks, and browser-first paced
Totaljobs — no keys needed). The steps below unlock the rest.

## 1. Applicant profile (2 minutes)

Edit `config.toml` → `[applicant]`: `full_name`, `email`, `phone`, and the
wizard answers boards ask during applications (`date_of_birth`,
`nationality`, `right_to_work`, `age_group`, `gender`, `earliest_start_date`
…). These are injected into every apply plan so screening questions answer
automatically. Location intelligence (`home_location`, `daily_commute_miles`,
`occasional_commute_miles`, `willing_to_relocate`, `relocate_areas`) also
lives here.

### Multiple candidates

The supplied configuration keeps the first candidate in the original layout:

```toml
[general]
active_profile = "primary"

[profiles.primary]
display_name = "Primary candidate"
inherit_legacy = true
data_dir = "data"
cv_dir = "CV_collection"
```

This is deliberately non-migrating: the current CV index, application history
and browser logins continue to work as before. Add another person
with isolated nested settings:

```toml
[profiles.partner]
display_name = "Partner"
instructions = "Search goals and candidate-specific application guidance."

[profiles.partner.applicant]
full_name = "..."
email = "..."
phone = "..."
home_location = "..."

[profiles.partner.auth]
google_account = "..."
auto_google_signin = true
```

Unless overridden, this creates `profiles/partner/CV_collection/`,
`profiles/partner/data/work_researcher.db`, and browser logins under
`profiles/partner/data/browser_profile/`. List or switch candidates with:

```text
work-researcher profiles
work-researcher use-profile partner
```

The selector accepts either the profile id or the full `display_name`, without
case sensitivity (for example `work-researcher use-profile "Irena Lobodzinska"`).

An MCP agent uses `manage_profiles(action="list")` and
`manage_profiles(action="switch", profile="partner")`; the latter closes the
old browser context before changing identity. `WORK_RESEARCHER_PROFILE` is an
optional per-process override and takes precedence at startup.

For concurrent tasks, start each MCP process with
`work-researcher serve --profile primary` / `--profile partner` (or set the
environment override per process). Each process then stays pinned to its own
candidate even if another task changes the default profile in `config.toml`.

## 2. Free API keys (5 minutes, optional but recommended)

| Provider | Where to get | Where to put |
|---|---|---|
| Adzuna | https://developer.adzuna.com (sign up → Application) | `[providers.adzuna]` `app_id`/`app_key` or env `ADZUNA_APP_ID`/`ADZUNA_APP_KEY` |
| Reed | https://www.reed.co.uk/developers (free partner key) | `[providers.reed]` `api_key` or env `REED_API_KEY` |
| Jooble | https://jooble.org/api/about (request a key) | `[providers.jooble]` `api_key` or env `JOOBLE_API_KEY` |

Without keys the server still searches Reed(HTML) + Earthworks and provides the
browser-first paced Totaljobs pass; `get_status` shows missing credentials.

## 2b. Anti-bot protected job boards (v0.5.8+; network retry + Indeed computer-use v0.5.10)

**Transient network errors:** paced sources automatically retry ONCE after pacing delay
on transient protocol/timeout errors (`net::ERR_HTTP2_PROTOCOL_ERROR`, connection reset,
navigation timeout; `[browser.pacing].max_network_retries=1`). Challenge/403/429 responses
are never retried. If the retry still fails, record source status `error` and use the
fallback link.

**Indeed CAPTCHA:** an Indeed `challenge_required` response carries
`computer_use_required=true` and `computer_use` instructions (`computer-use:computer-use`
via `mcp__node_repl__js`, main agent only, visible Edge window). Complete verification
through computer-use in the same visible Edge window, wait for the real page, then call
`browser_snapshot`/`browser_wait` once and continue; never auto-loop CAPTCHA.

**Glassdoor:** use `browser_open("https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=<query>&sc.location=<place>")`
— the MCP resolves the UK location to the canonical SERP URL (e.g. Blackpool `IC3527387`)
and opens it in the paced visible Edge profile. `browser_extract_cards` returns real cards
with `source_page_url`; save them with `submit_job_observations`. Never open `/job-listing/`
directly (Cloudflare 403). Call `fetch_job_description` with one Glassdoor job per call:
it reopens the saved SERP URL with `?jl=<source_job_id>` and reads the full JD from the
selected detail pane. If location resolution ever falls back to UK-wide, use
`browser_type("#searchBar-location", "<place>")`, `browser_wait(selector='li[role="option"]')`,
then `browser_click("li[role='option']:has-text('<place>')")`.

**CV-Library:** use the direct SEO URL returned by the provider fallback:
`https://www.cv-library.co.uk/<query-slug>-jobs-in-<place-slug>?distance=<radius>`
(never rely on generic `search-jobs?keywords=`). Read every `browser_extract_cards` page
via `has_more`/`next_offset`, then follow `pagination.next_url` (`?page_number=2`);
extract includes company, location, work_mode, salary+period, contract_type, posted_at,
snippet and source_job_id. Save relevant direct-employer cards even if the page is
agency-heavy; `fetch_job_description` (one job per call) reads full `JobView_jobDescription`.


Indeed, Totaljobs, Glassdoor, CV-Library, LinkedIn and configured/learned blocked
hosts always use the real headed Edge profile with engine pacing: random 1-2s
action delay, random 2-4s navigation delay, at most 3 consecutive navigations per
source then a 10-20s cooldown. Official ATS/API pages stay fast. On a Cloudflare,
Akamai, 403 or 429 page the browser returns `status="challenge_required"`,
`user_action_required=true`, `auto_retry=false` and `manual_review_url`: stop the
source, complete verification manually in the visible Edge window if the user is
available, then `browser_snapshot`/`browser_wait` and retry pending IDs once;
otherwise use the direct/original link. Never bypass CAPTCHA/MFA/paywall. Hosts
that first challenge are learned and persisted under `data/pacing_learned_hosts.json`;
thresholds are configurable in `[browser.pacing]` (`config.example.toml`).

## 3. Two canonical CVs with automatic Google Drive sync

Each candidate has exactly two active CVs, configured under
`[profiles.<id>.cv_sync]` (or a legacy top-level `[cv_sync]`):

```toml
[profiles.andrew_remniow.cv_sync]
enabled = true
auto_check = true
min_interval_seconds = 300
timeout_seconds = 20
download_url_template = "https://drive.google.com/uc?export=download&id={file_id}"

[[profiles.andrew_remniow.cv_sync.documents]]
track = "engineering_geology"
filename = "Andrew_Remniow_CV_Engineering_Geology.docx"
drive_file_id = "16D1bPUoJG7l9pVCBvALr_OlYOpBoML2N"

[[profiles.andrew_remniow.cv_sync.documents]]
track = "data_engineering"
filename = "Andrew_Remniow_CV_Data_Engineering.docx"
drive_file_id = "1pLauXGAd-Z9SGsacZisp0BXj6qhpaYnJ"
```

Google Drive is the single source of truth; sync is one-way (Drive → local),
using fixed file IDs and public direct links — no OAuth, Google Cloud project,
API key, token store, cookies, cron, schedule task or background process.
Before a new task and before a new application stage the MCP downloads both
DOCX files into memory, verifies they are real DOCX archives (HTML pages are
rejected), compares SHA-256 with the local files, atomically replaces only
changed/missing/corrupt files and reindexes only stale SQLite entries. If the
checksums match, nothing is written or reindexed. If Google Drive is
unavailable, the last verified local copy is used and the agent receives a
warning; if a local CV is missing/corrupt while Drive is unreachable, CV use
and applications are blocked.

Optional manual check / repair:

```text
work-researcher sync-cvs      # one-shot Drive → local sync + index check
work-researcher doctor        # shows active CVs and last sync state
```

Keep `CV_collection/` to exactly these two DOCX files. Cover letters and
statements are generated per vacancy outside the collection
(`data/cover_letters/`); converted PDFs for portals are temporary only. Old
CVs from application history are archived and cannot be selected for new
searches/applications.

Default locations:

- Existing `primary`/`andre` profile: `CV_collection/`
- New `partner` profile: `profiles/partner/CV_collection/`
- Any other profile: `profiles/<profile-id>/CV_collection/`

## 4. Board logins for applications

The embedded browser keeps a persistent login profile (`data/browser_profile`,
real Edge by default). `browser_login(url)` walks "Sign in with Google" and
picks the pre-approved account from `[auth].google_account` WITHOUT asking;
on 2FA/captcha it stops and asks you to finish in the visible window. Boards
without Google SSO (e.g. CV-Library, GOV.UK One Login) need a one-time
manual sign-in in that window — the profile persists afterwards.

## 5. Verify

```
uv run work-researcher doctor     # config / DB / providers / active CVs + sync state
uv run work-researcher sync-cvs   # one-shot public Drive CV check
uv run work-researcher selftest   # in-process smoke test
```

## Where things live

- `config.toml` — all settings (see the annotated `config.example.toml`)
- `data/work_researcher.db` — jobs, searches, applications, CV index, blocklist
- `CV_collection/` — the two synchronized canonical DOCX CVs for the default profile
- `profiles/<id>/CV_collection/` — two synchronized canonical DOCX CVs for new profiles
- `data/browser_profile/` — persistent browser logins
- `data/screenshots/` — application evidence
