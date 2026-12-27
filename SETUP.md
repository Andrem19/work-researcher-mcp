# Setup Guide

## 0. Job Review PWA publication (v0.5.15)

Ordinary job searches publish one private report to `https://devbot.remart.ovh/job`
through `publish_job_report`. Store the dedicated write-only publish key (from the
PWA server `/etc/job-review-pwa/publisher-api-key.txt`) in
`secrets/job_review_publish_key.txt` inside the project (gitignored, restricted
ACL for the MCP account) or provide `JOB_REVIEW_PUBLISH_KEY` /
`JOB_REVIEW_PUBLISH_KEY_FILE`. Never put the key in chat, logs, command arguments
or Git; never use the owner password. Check `get_status().job_review.publish_key_configured`
(value never shown). Local test receivers may override `JOB_REVIEW_BASE_URL` to
loopback HTTP only; production stays fixed HTTPS with certificate verification
and no redirects.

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

## 2z. Config guard, backups and finding preservation (v0.5.13)

- `config_guard.py` runs automatically for the real local `config.toml` outside tests. It stores a
  last-good checkpoint in the gitignored `data/config_guard/` directory and quarantines/restores
  atomically if a load silently truncates the active profile, search profiles, provider credentials
  or CV-sync configuration. `data/applicant_profile.json`, CVs and application history are never
  overwritten by this guard.
- Before maintenance/repair, make a consistent SQLite backup with the SQLite backup API under a new
  timestamped `data/backups/` directory (never copy a live WAL file by hand and never restore an
  old database over a newer one).
- Every page card captured through connectors, `browser_extract_cards`, `browser_eval` or manual
  observation is stored as a metadata-only `page_cards` snapshot before import; interrupted imports
  reconcile on resume, unresolved references are reported explicitly, and application history is
  never moved by title/company similarity.
- Run pytest only with `WORK_RESEARCHER_TEST_MODE=1` / the pytest isolation guard; tests fail closed
  on production paths. Evaluation engine version is `evidence-match-v0.5.14-r7`.
- v0.5.14 adds no schema migration; new `search_evaluated_card`/`selection` snapshots and evaluation
  cache rows use engine `evidence-match-v0.5.14-r7`, so stale v0.5.13 cache is ignored automatically.
  Owner profile/config/CVs/application history and original search materials remain untouched;
  user settings in `config.toml` are not rewritten. See `CHANGELOG.md` v0.5.14 for rollback (revert commit).

## 2a. Learned answers for new application questions (v0.5.12)

When `browser_form` returns `profile_questions` or `ask_user`/`unknown` fields, ask the
user for the missing answers in one message. After the user answers, call
`browser_form(employer=..., job_source=..., fill_values={...}, remember_answers=true)`:
the MCP fills those fields and saves each user-confirmed answer to the local candidate
profile (`<data_dir>/applicant_profile.json` → `learned_answers`, with `source` and
`confirmed_at`). Future forms with the same exact normalized question text resolve
automatically (`source=learned-answer`) and are not asked again. Only previously
unresolved fields are learned; canonical profile facts are never overwritten; file
uploads, generic/ambiguous labels, and employer-specific/consent/reference questions
without `employer` context are skipped. Employer-scoped answers are reused only for the
same employer; latest confirmation wins. `manage_profiles(action="profile_get")` shows
the learned answers.

## 2b. Anti-bot protected job boards (v0.5.8+; Totaljobs + native-Edge CAPTCHA v0.5.11)

**Transient network errors:** paced sources automatically retry ONCE after pacing delay
on transient protocol/timeout errors (`net::ERR_HTTP2_PROTOCOL_ERROR`, connection reset,
navigation timeout; `[browser.pacing].max_network_retries=1`). Challenge/403/429 responses
are never retried. If the retry still fails, record source status `error` and use the
fallback link.

**Indeed CAPTCHA (v0.5.11):** an Indeed `challenge_required` response releases Playwright
and launches a normal non-Playwright Edge window with the Work Researcher persistent profile
using the same benign first-run switches as Playwright (`--no-first-run`,
`--no-default-browser-check`, `--disable-sync`) — still no automation/stealth flags — so the
dedicated profile never re-opens the Welcome/Microsoft-account sync wizard and keeps its
existing site cookies untouched.
`computer_use` carries `max_attempts=10`, `verify_timeout_s=35` and `native_edge{pid,close_hint,
resume_call}`. The main agent (only) uses `computer-use:computer-use` via `mcp__node_repl__js`
on that window, clicks `Verify you are human` with a fresh index, and waits/polls up to 35s after
each click because `Additional Verification Required` is often transitional. On success close
native Edge gracefully (`CloseMainWindow`/Close X) so `cf_clearance` is flushed, then call
`browser_open(url, captcha_verified=true)` once to reopen the profile and continue. Hard cap 10
consecutive attempts; never auto-loop, never use stealth/proxy/fingerprint/third-party solvers;
after 10 failures report `challenge_required`/`manual_review_url`.

**Totaljobs (v0.5.11):** open the canonical localized URL
`https://www.totaljobs.com/jobs/<query-slug>/in-<place-slug>` (legacy
`/jobs/<query>-in-<place>` URLs are normalized and `radius` dropped; MCP normalizes automatically).
Confirm search inputs show the query and location; `browser_extract_cards` reads real
`article[data-at="job-item"]` cards + pagination `next_url`, and `fetch_job_description` extracts
`[data-at="job-ad-content"]` from HTTP 200 detail pages.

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
