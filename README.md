# Work Researcher MCP v0.5.15

## v0.5.15: Job Review PWA report publication

- **Standard final stage:** every ordinary search now ends with one private Job Review report via the single public tool `publish_job_report` (`prepare` → `get` → `update` → `publish`; plus `status` and saved-numbering explanations). Final chat answer is 2–4 Russian lines with ONE verified `https://devbot.remart.ovh/job/r/<uuid>` link; no long chat tables/card dumps; no applications/emails/CVs/forms are ever sent by publication.
- **Draft & enrichment safety:** drafts persist across MCP restarts (SQLite + response snapshots); `prepare` takes exact completed search IDs, constraint context and `top_n=10`, ranks a unified Russian selection (combined tracks in one order/dedup), records reserve/exclusions/boundary review, honest coverage incl. empty/technical-failure protection. `get` exposes full descriptions and complete Evidence Matrix rows by job ID (old 4-row truncation removed; DWP 15, Atom 6, Pick Everard 17 controls; historical scores 93.2/93.3 preserved). `update` accepts only per-job Russian text, complete `required/preferred/unspecified` requirements and source-referenced clarifications; facts, ranks, CM/OV, source URLs, report ID, destination and auth remain MCP-owned.
- **Publication guarantees:** schema v1.0 JSON matching the real PWA validator; one immutable request snapshot + stable `external_report_id` saved before one HTTPS POST with dedicated write-only Bearer key from env/secure file (never printed/logged/stored in Git); certificate verification, fixed destination, no redirects; 201 new / 200 identical repeat; bounded retry on timeout/429/5xx with the exact same body/id honoring `Retry-After`; 409 never invents a new ID; 401/403/413/422 return safe actionable errors; failures stay local with no fabricated URL; repeated publish returns the existing link.
- **Selection/transfer fixes:** constraint-context separation (never mix hashes), justified cross-CV record choice based on duties/evidence (not max score), full semantic verification for finalists, blocklist normalization/reconciliation at final stage (`Penguin Recruitment Ltd` excluded, similar names not overblocked), Andrew's direct-employer default enforced at finalization (explicit agencies excluded, unknown requires check), possible repeat matches stay viewable with explicit warning (not a confirmed application), confirmed applications/closed jobs/blocklist/mandatory constraints applied at final stage with reason+evidence for every initial-top exclusion, merged duplicates recorded, reserve used after exclusions, no weak padding.
- **Verification:** isolated archive copy controls (IT `sch_847009784b7a`, geology+Environmental Data `sch_89b9dc3838f3` + `sch_3d3868f75c5b`, Metal Solutions/Crowder stubs, FCMS possible repeat), synthetic `is_demo=true` production HTTPS publication verified 201 then 200 same URL/no duplicate, full pytest suite 406 passed, real PWA validator compatibility + local idempotent receiver tests; engine unchanged `evidence-match-v0.5.14-r7`; 35 tools. Details in `CHANGELOG.md` and final acceptance report.

## v0.5.14: Ranking & Selection

- **Every unique finding is traceable:** full-search preliminary decisions (`evaluated`, `duplicate`, `confirmed_exclusion`, `needs_review`, `low_priority`) cover the whole result set; the deep-review queue is 20–35 unique jobs and pages completely (including the last five) without arrival-order/source/response-size cutoffs. Already-applied identities are excluded across URLs/publications.
- **Calibrated Candidate Match:** B=5/C=3/D=1; coverage VERIFIED=100%, TRANSFERABLE=85%, PARTIAL=60%, concrete LEARNABLE=40%, employer-trained=85–90%, CONFIRMED_GAP/UNKNOWN=0%; UNKNOWN stays in denominator without points; exact unrounded bands ≥90 Excellent, ≥80 Good, ≥70 Realistic, ≥60 Conditional, <60 low priority. Partial/stub descriptions get preliminary range/insufficient evidence, never false precision.
- **Opportunity Value & extraction:** pay 25%, career 25%, direction 25%, arrangement 10%, location 10%, benefits 5%; confirmed/potential/confidence separated; unknown salary/conditions neither bonus nor penalty; aggregator estimates never confirm base pay; base salary/bonus/training/benefits/travel/day-rate separated; glued aggregator tails, equal salary ranges, field thresholds and real salary conflicts handled; company prose and non-essential benefits do not override day-to-day duties.
- **Unified owner Top 5–10:** independent `owner_shortlist` is not hidden by legacy `recommended=false`/thresholds/low confidence; score = 55% CM + 35% confirmed OV + ≤10 justified additional potential (gap factor bounded so advertised confirmed value cannot lose to an aggregator estimate); duplicate same-role publications share one slot; distinct roles stay separate; order-invariant; provisional no-CM only with full description + confirmed OV + concrete removable question (stub never takes a top slot); top-boundary recheck and compact Russian table/report.
- **Semantic Evidence Matrix:** finalists/contested candidates require quote-validated semantic rows on full JD; cached rows invalidate on description/CV/profile/rule/engine changes; deterministic fallback never overwrites semantic evaluation.
- **Verification:** full pytest suite 388 passed (baseline 369 + 19 new v0.5.14 regression/control tests); engine `evidence-match-v0.5.14-r7`; 34 tools. Historical replay on isolated SQLite copies of both 26.12.2026 searches verified exact totals, full queue read/accounting and semantic finalist ranking. No applications submitted; CVs, owner profile, config, application history and original materials untouched.

## v0.5.13: Production stabilization, finding preservation and search quality

A local [Model Context Protocol](https://modelcontextprotocol.io/) server for
**UK job search, CV management and end-to-end job applications**. Built for
agent workflows: ask "find junior Data Analyst vacancies near me", the agent
searches multiple job boards in parallel, deduplicates and ranks the results,
checks them against your CVs — then submits real applications through an
embedded browser with persistent logins.

## What it does

```
you: "find trainee/junior jobs within 25 miles, or remote"
      │
      ▼
search_jobs ──► Reed, Adzuna, Earthworks (HTTP/API)
      │         + Totaljobs browser-first; Indeed/CV-Library/Glassdoor/GOV.UK
      │           via the paced visible-Edge browser
      ▼
dedup + rank + filter:
  ✂ cross-board duplicates merged
  ✂ paid training/course ads excluded
  ✂ out-of-commute on-site jobs dropped (work-mode aware)
  ✂ hard-requirement gaps flagged against your CVs
  ✂ blocked agencies/agencies hidden
      │
      ▼
you pick ──► start_application ──► browser fills the real form
             (CV upload, cover letter, screening questions, wizards)
      │
      ▼
record_application ──► SQLite memory: never apply to the same job twice
```

## Features

- **Multi-board search** — Reed and Earthworks over plain HTTP (Adzuna and
  Jooble via free API keys); Totaljobs is browser-first and anti-bot
  protected boards (Indeed, CV-Library, Glassdoor, LinkedIn, GOV.UK Work
  Hub) feed into the same store through `submit_job_observations` using the
  paced visible-Edge policy (v0.5.8+) with verified Glassdoor/CV-Library extraction and full-JD workflows (v0.5.9).
- **Cross-board deduplication** — the same vacancy posted on several boards
  merges into one canonical job (exact hash + fuzzy title/company matching).
- **Paid-training-ad guard** — course marketing dressed up as "trainee"
  jobs (fee language, known course-mill providers, bait salary ranges) is
  excluded automatically; real paid apprenticeships stay.
- **Location intelligence** — home base + work-mode-aware commute limits
  (daily office ≤ configurable miles; hybrid/field ≤ a larger radius;
  remote = UK-wide). Distances via postcodes.io with caching.
- **Requirements matching** — hard requirements (qualifications, licences,
  experience years) parsed from descriptions and checked against your CV
  text; jobs with unmet hard requirements are flagged or dropped.
- **Agency vs employer** — every listing is tagged `posted_by: agency |
  employer` so you always see who is hiring.
- **Application memory** — SQLite-backed history; searches mark
  `already_applied`; `start_application` refuses duplicates; `check_applied`
  matches by URL or fuzzy title+company across boards.
- **Two canonical CVs + automatic Google Drive sync (v0.5.0)** — exactly two
  active CVs per configured candidate: Engineering Geology and Data
  Engineering. Before a new task and before a new application stage the MCP
  downloads both DOCX files from public Google Drive links into memory (no
  OAuth, API key, token store, cookies, cron or background process), verifies
  they are real DOCX archives, compares SHA-256 with local files, atomically
  replaces only changed/missing/corrupt files and repairs a stale SQLite
  index. If Drive is unavailable the last verified local copy is used with a
  warning; superseded checksums stay in `cv_versions` and historical CV rows
  referenced by applications are archived, never deleted.
- **Agent-optimized browser** — persistent login profile (real Edge by
  default), Google SSO walkthrough, compact <=3 KB summaries for open/click/
  set/upload with `include_snapshot=true` opt-in, one-call
  `browser_inspect_form` (light DOM + open Shadow DOM + iframes, options,
  errors, stale-state detection) and `browser_extract_cards` (deduplicated
  job cards + pagination next control), application forms with human-readable
  field labels, apply-wizard isolation (`browser_snapshot(modal_only=true)`),
  direct file setting on hidden inputs, cover-letter generation above board
  file-size minimums.
- **Adaptive response sizing** — tools accept the calling model's
  `context_window` (or an explicit `response_profile`), so a small local
  model gets compact resumable pages while a large model can take wider
  pages. Full result sets always live in SQLite.
- **v0.5.1 reliability & quality**: safe MCP argument normalization for
  stringified JSON objects/arrays (no guessing, no DeferredToolCall priming);
  structured one-call job extraction (`browser_open(..., extract="job")`),
  batch profile autofill (`browser_form(autofill=true)`), compact browser
  payloads, loop/no-op guards and short portal playbooks; flexible Candidate
  Match + Opportunity Value with Hard Block, Strategic Opportunity (80–89%
  match with configurable opportunity threshold), ranked `recommendations`
  and confidence/reason fields; consistent application status metadata with
  dated history of superseded blockers.
- **Isolated candidate profiles** — switch between people without mixing CVs,
  application history or persistent browser logins. The
  original single-account folders remain the default and require no migration.
- **Statement-assessed applications** — Civil Service Jobs / DWP-style
  vacancies are detected automatically; the apply plan then carries the
  mandatory assessment protocol (read the advert's "Selection process
  details" first, copy the essential criteria verbatim, fill the word budget,
  quantify the outcomes) and `check_statement` gates every text before it is
  pasted into the form. See below.

## Tool surface (grouped, 35 tools)

| Group | Tools |
|---|---|
| profile | `manage_profiles` (list/switch candidate; live and persistent) |
| search | `get_status`, `search_jobs`, `get_job`, `list_stored_jobs`, `fetch_job_description`, `submit_job_observations`, `evaluate_jobs` |
| report | `publish_job_report` (prepare/get/update/publish/status for private Job Review PWA reports) |
| cv | `list_cvs` (exactly two active CVs), `sync_cvs` (manual Drive refresh + reindex) |
| apply | `start_application`, `record_application`, `list_applications`, `check_applied`, `manage_blocklist`, `make_cover_letter` |
| statements | `check_statement` (quality gate), `record_sift_feedback` (panel scores → fixes) |
| browser | `browser_login`, `browser_open`, `browser_snapshot`, `browser_inspect_form`, `browser_extract_cards`, `browser_form`, `browser_click`, `browser_set`, `browser_type`, `browser_upload`, `browser_press`, `browser_wait`, `browser_screenshot`, `browser_eval`, `browser_tabs`, `browser_close` |

## Quick start

```bash
uv sync
uv run playwright install chromium      # bundled fallback (Edge used if present)
uv run work-researcher doctor           # config / DB / provider report
uv run work-researcher selftest         # in-process smoke test
uv run work-researcher serve --transport stdio
```

1. Copy `config.example.toml` → `config.toml` and fill in your profile:
   name, location, commute preferences, optional wizard answers
   (right-to-work, date of birth, etc. — boards ask these on apply).
2. Free API keys (optional but recommended): Adzuna, Reed, Jooble —
   see `SETUP.md`.
3. Configure the two canonical CVs in `[profiles.<id>.cv_sync]` (or a legacy
   top-level `[cv_sync]`) with their fixed Google Drive file IDs and filenames
   (see `config.example.toml`), then run `work-researcher sync-cvs` once (the
   MCP also checks automatically). Keep `CV_collection/` to exactly these two
   DOCX files; cover letters/statements belong outside it (`data/cover_letters/`)
   and old CVs are archived from history, never selected for new applications.
4. Connect to your MCP host with the stdio command:

```
uv run --directory /path/to/work-researcher-mcp work-researcher serve --transport stdio
```

Board coverage and tiers: `JOB_SITES.md`. Full setup guide: `SETUP.md`.

## Canonical CV sync and two tracks (v0.5.0)

Google Drive is the single source of truth for the two canonical CVs; sync is
strictly one-way (Drive → local) and uses fixed file IDs (never filename search):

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

- **When it runs:** MCP-level automatic check. `get_status` (the task-start
  snapshot) always verifies Google Drive, even inside the TTL; `list_cvs` and
  a new `search_jobs` task (not synonyms/pagination) start a check outside the
  short startup burst; `start_application` checks a new application stage;
  `evaluate_jobs` / CV `browser_upload` reuse the TTL result. Repeated calls
  inside one task therefore do not re-download. `sync_cvs` forces a check.
- **What it does:** public direct download into memory → DOCX signature/zip/XML
  validation (HTML pages rejected) → SHA-256 compare → temp-file write with
  fsync + verification + `os.replace` → reindex only stale entries. No write
  and no reindex when checksums match.
- **Failure safety:** Drive unavailable → last verified local copy with a
  warning; never delete working files or corrupt the index. A local file that
  is missing/corrupt while Drive is unreachable is marked unavailable and the
  MCP refuses to start/record an application with an unverified CV.

## v0.5.13: Production stabilization, finding preservation and search quality

- **Config protection:** last-good `config.toml` checkpoint/restore guard (`config_guard.py`) prevents silent truncation; test runs are fail-closed on disposable paths (`WORK_RESEARCHER_TEST_MODE`/pytest guard). Restored the active profile, both canonical CVs and Adzuna/CV-Sync configuration without touching CVs or application history.
- **Findings preservation:** every page card read before/at import is durably captured as a metadata-only `page_cards` snapshot and reconciled against stored jobs/evaluations; external IDs/canonical URLs recover lost internal `job_id`s; unresolved references are explicitly counted and never reported as checked; confirmed duplicates stay separate from possible matches; `submitted` history is never transferred by title/company similarity.
- **Candidate Match:** owner-confirmed conditions (e.g. night-shift refusal) override general CV travel/rotation; quotes must support named skills; degree alternatives route-aware and in-progress degrees not awarded; desirable rows stay desirable; DBS timing and salary/expense conflicts stay unresolved; repeated runs are deterministic and evaluation history is retained; `insufficient_evidence` is counted even with a non-empty partial matrix.
- **Geography:** exact UK postcode → outcode → admin-checked settlement (legacy polluted cache rows re-geocoded), region-only/ambiguous locations stay unknown, straight-line distance separated from labelled road estimate; repaired affected location cache/jobs on the local DB without changing applications.
- **Providers:** Totaljobs page 2 keeps localized query/location + filters and avoids page-1 rereads; transient HTTP/2 failures retry once and clear only a stale Akamai `ak_bmsc` cookie (auth cookies preserved), exhausted → status `error`; Reed continues past an agency-dominated first page with `stop_reason`; centralized public-sector recruitment is distinguished from commercial agencies; Indeed extraction excludes nav/messages and network error pages.
- **Dedicated Edge profile:** native Edge CAPTCHA handoff uses the same benign `--no-first-run`, `--no-default-browser-check` and `--disable-sync` switches as Playwright, so opening `data/browser_profile` natively never re-triggers the full-screen Welcome/Microsoft-account sync wizard on a fresh or partially initialized profile; existing cookies, profile state and the normal non-Playwright CAPTCHA flow are preserved. Verified over sequential Playwright/native open-close cycles with no overlays or cookie loss.
- **Opportunity Value & skill:** day-to-day duties and target-profession transition drive direction (procurement/admin apprenticeship perks do not outrank hands-on data work); interdisciplinary vacancies can be evaluated separately per CV without changing the original search pin or merging evidence; Skill adds compact IT/geology/interdisciplinary query-family coverage and connector+browser contribution rules. 34 tools; evaluation engine `evidence-match-v0.5.13-r3`.
- **Completion/field-role hardening:** `completion_check` hashes the same owner-profile merge as `evaluate_jobs` (eliminating false stale-all on a confirmed shortlist); explicit field duties (soil/rock logging, in-situ testing, GI supervision) activate field-travel classification and field salary/expense gates; daily expenses are recognised separately from explicit refusals.

## v0.5.12: Learned answers for new application-form questions

- **Ask once, reuse automatically:** when `browser_form` returns `profile_questions` or `ask_user`/`unknown` fields, the agent asks the user in one message. After the user answers, `browser_form(employer=..., job_source=..., fill_values={...}, remember_answers=true)` fills the fields and persists each user-confirmed answer to the local candidate profile (`learned_answers`, `source=user-confirmed`, `confirmed_at`). Future forms with the same normalized question resolve automatically (`source=learned-answer`) and are not asked again.
- **Safe scoping:** only previously unresolved fields are learned; existing canonical profile facts are never overwritten; file uploads, generic/ambiguous labels, and employer-specific/consent/reference questions without employer context are skipped. Employer-scoped answers are reused only for the same employer; global answers only for exact normalized question text. Latest confirmation wins; stale confirmations cannot overwrite newer answers.
- **Profile visibility:** `manage_profiles(action="profile_get")` exposes `learned_answers`; `plan.applicant_profile.learned_answers_count` reports the count; `browser_form` returns `learned_answers{saved,skipped,saved_count}` when `remember_answers=true`. Skill/instructions v0.5.12 updated; 34 tools; evaluation engine unchanged (`evidence-match-v0.5.7`).

## v0.5.11: Totaljobs localized DOM and native-Edge CAPTCHA loop (max 10 attempts)

- **Totaljobs now works end-to-end:** the browser-first fallback and `browser_open` use the localized URL `https://www.totaljobs.com/jobs/<query-slug>/in-<place-slug>`; legacy `/jobs/<query>-in-<place>` URLs are normalized and `radius` is dropped (it caused UK-wide keyword parsing and intermittent `ERR_HTTP2_PROTOCOL_ERROR`). Real DOM extraction reads `article[data-at="job-item"]` (title, company, location, salary, timeago, snippet, numeric `source_job_id`), excludes company-logo/facet links and duplicates, and returns `?siteId=4&page=2` pagination. Live verified HTTP 200 "Data Engineer Jobs in Blackpool", 38 localized cards on page 1, 41 on page 2, 3,910-char full JD via `fetch_job_description`, no challenge.
- **Indeed CAPTCHA — bounded native-Edge computer-use loop (hard max 10 consecutive attempts):** Playwright launches clean Edge (`chromium_sandbox=True`, no `--no-sandbox`/automation flags). On Indeed `challenge_required`, the MCP releases the Playwright profile and opens a NORMAL non-Playwright visible Edge window with the Work Researcher persistent profile on the challenged URL; handoff includes `max_attempts=10`, `verify_timeout_s=35`, and `native_edge{pid,close_hint,resume_call,...}`. The main agent (only) uses `computer-use:computer-use` via `mcp__node_repl__js`, clicks `Verify you are human` using a fresh element index, and polls/waits up to 35s after each click because `Additional Verification Required` is often transitional (it can redirect to Indeed jobs several seconds later). On success close native Edge gracefully (`CloseMainWindow`/Close X) to flush `cf_clearance`, then call `browser_open(url, captcha_verified=true)` once to clear the block and continue. Max 10 attempts; after that stop with `challenge_required`/`manual_review_url`; no stealth/proxy/fingerprint/third-party solvers; MCP never auto-retries. Live verified on an isolated profile copy: challenge → native Edge → one click → waited → jobs page → graceful close → resumed Playwright HTTP 200 + cards.
- **Skill v0.5.11 / instructions v0.5.11:** canonical + local Skill updated with the Totaljobs verified workflow and bounded native-Edge CAPTCHA loop; `config.example.toml`, `get_status().browser_pacing`, README/CHANGELOG/WORKFLOW/SETUP/JOB_SITES updated; 322 Windows + WSL tests pass; evaluation engine unchanged (`evidence-match-v0.5.7`).

## v0.5.10: Network-error retry and Indeed computer-use CAPTCHA handoff

- **One paced retry for transient network errors:** on protected sources (`Totaljobs`, `Indeed`, `Glassdoor`, `CV-Library`, `LinkedIn`, extra hosts), `browser_open` now retries ONCE after pacing delay/cooldown for transient network/protocol/timeout failures such as `net::ERR_HTTP2_PROTOCOL_ERROR`, connection reset/closed/aborted, empty response and navigation timeout (`[browser.pacing].max_network_retries=1`; configurable; successful response reports `pacing.network_retries`). Anti-bot challenge/403/429/Cloudflare/Akamai responses are NEVER retried. After the retry still fails, the error tells the agent to record source status `error` (not `blocked`/`challenge_required`) and continue with fallback.
- **Indeed CAPTCHA → computer-use handoff:** when an Indeed `challenge_required` is returned by `browser_*` or `fetch_job_description`, responses now include `computer_use_required=true` and a compact `computer_use` object (`skill: computer-use:computer-use`, `tool: mcp__node_repl__js`, `main_agent_only: true`, target visible Edge window, steps, resume rule) plus an updated `next_action`. The source is still stopped with `auto_retry=false`; the agent switches (main agent only, never subagent) to ZCode's computer-use skill/tool, completes the Cloudflare/Indeed human verification in the SAME visible Edge window via screenshot/Accessibility actions, waits for the real jobs page, then calls `browser_snapshot`/`browser_wait` once to clear the block only on a real page and continues the search or retries `pending_challenge_job_ids` once. No auto-looping, stealth, proxy or fingerprint tricks; other protected sources still use user-assisted verification/manual-review fallback.
- **Skill v0.5.10 / instructions v0.5.10:** updated canonical and local Work Researcher Skill, server `INSTRUCTIONS`, `config.example.toml` (`max_network_retries`, `computer_use_sources=["indeed"]`), `get_status().browser_pacing` summary fields, docs and provider fallbacks. Evaluation engine unchanged (`evidence-match-v0.5.7`).
- **Verification:** 313 tests pass on Windows and WSL Linux (8 new v0.5.10 tests covering transient-error classifier, paced one-retry success/exhaustion/non-network stop, challenge no-retry + computer-use payload, configured-source isolation, and `fetch_job_description` handoff propagation). Live verification of network retry/computer-use handoff uses controlled/browser tests and fresh stdio MCP on desktop-pc; no real applications submitted.

## v0.5.9: Glassdoor and CV-Library end-to-end extraction

- **Glassdoor UK verified workflow:** `browser_open("https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=data+analyst&sc.location=Blackpool")` resolves the UK location via Glassdoor's public autocomplete to the canonical SEO SERP URL (`.../Job/blackpool-data-analyst-jobs-SRCH_IL.0,9_IC3527387_KO10,22.htm`) and opens it in one paced visible-Edge navigation (Blackpool test: HTTP 200, title "15 data analyst jobs in Blackpool"). `browser_extract_cards` now reads Glassdoor's real DOM (12 cards with title, company, location, salary, posted age, source_job_id=`jl`, source_page_url); "Show more" is correctly treated as a JD-pane expander, not pagination.
- **Glassdoor full descriptions without Cloudflare detail pages:** direct `/job-listing/...` URLs still return Cloudflare 403 and are never opened by `fetch_job_description`. Instead each Glassdoor card carries `source_page_url`; `submit_job_observations` persists it (also auto-filled from the active SERP tab), and `fetch_job_description` reopens that SERP URL with `?jl=<source_job_id>` to extract the full JD from the selected detail pane (`JobDetails_jobDescription`; verified 5,232 chars for Perch Capital's Strategy Analyst).
- **CV-Library direct URL & structured cards:** provider fallback now builds the working SEO URL `https://www.cv-library.co.uk/<query>-jobs-in-<place>?distance=<radius>` (verified 82 vacancies, HTTP 200, no challenge; generic `search-jobs?keywords=` was replaced). Extraction now returns company, cleaned location, `work_mode` (from "Hybrid in ..." or "Mode of working: ..."), salary + period, contract type, posted date, description snippet, source_job_id and `pagination.next_url` (`?page_number=2`). Full JDs come from HTTP 200 detail pages (`JobView_jobDescription`; verified 3,369 chars for Snowflake Data Analyst).
- **Observation/report integrity:** `ObservationIn` accepts relative Glassdoor ages (`30d+`, `17d`) as approximate `posted_at`; `source_page_url` is persisted/exposed via `get_job`; CV-Library canonical card links drop ephemeral `search_id`/`locationHash`; provider coverage fallbacks now use working direct URLs.
- **Skill/instructions v0.5.9:** adds mandatory Glassdoor and CV-Library verified workflows (location resolution, `source_page_url`, never opening Glassdoor `/job-listing/` directly, SERP-pane JD fetch, CV-Library pagination/direct-employer saving).
- **Verification:** 305 tests pass on Windows and WSL Linux (7 new v0.5.9 tests covering URL builders, real DOM fixtures via Playwright routing, observation source_page_url and Glassdoor SERP fetch). Evaluation engine unchanged (`evidence-match-v0.5.7`); no real applications submitted.

## v0.5.8: Paced anti-bot browser architecture for protected job boards

Production history showed repeated anti-bot refusals concentrated on **Totaljobs**
(Akamai `Challenge Validation`, 131 HTTP challenge hits across recent runs), **Indeed**
(Cloudflare/403), **Glassdoor** detail pages (403), **CV-Library** (403) and a few
corporate portals (`adnoc.ae`, `qatarenergy.qa`, `saipem.com`, `geoxyz.com`). v0.5.8
moves those sources to a careful, human-paced visible browser workflow without trying to
defeat protection:

- **Paced visible Edge:** Indeed, Totaljobs, Glassdoor, CV-Library, LinkedIn and configured
  blocked hosts always open in the real headed Edge persistent profile (even if
  `headless=true` was requested); official ATS/API sources are not slowed.
- **Engine-controlled pacing:** random 1-2s before click/set/type/press/upload, random
  2-4s before each navigation, max 3 consecutive navigations per source, then a 10-20s
  burst cooldown. Read-only snapshot/extract/wait calls are not slowed. `get_status()`
  exposes `browser_pacing`.
- **Browser-first Totaljobs:** `search_jobs` skips the repeatedly challenged HTTP provider
  and returns a browser fallback; browser-pass observations and `challenge_required` /
  `manual_review` statuses are aggregated honestly in source coverage.
- **Stop-on-challenge, no auto retry:** Cloudflare/Akamai/403/429 pages return
  `status="challenge_required"`, `user_action_required=true`, `auto_retry=false`,
  `manual_review_url` and `challenge.kind`; the source stops immediately and preserves
  fetched data. The agent asks the user to complete verification in visible Edge, confirms
  with `browser_snapshot`/`browser_wait`, and retries only pending challenge IDs once;
  otherwise it uses the direct/original employer link. CAPTCHA/MFA/paywall bypass and
  stealth/proxy tricks are explicitly forbidden.
- **One protected page at a time:** `fetch_job_description` keeps fast official-ATS jobs
  batched but trims a batch at the first protected job and returns
  `challenge_required_job_ids`, `pending_challenge_job_ids`, `manual_review_urls`; job
  extras persist `manual_review_required`, `manual_review_reason`, `manual_review_url`,
  `challenge_required_at` without consuming description attempts.
- **Learned hosts:** hosts that serve their first challenge are paced automatically and
  persisted to `data/pacing_learned_hosts.json`; historical blocked corporate portals are
  in `[browser.pacing].extra_paced_hosts` defaults.
- **Skill/instructions v0.5.8:** adds a mandatory Paced anti-bot policy to the local
  Work Researcher Skill and server instructions, including honest manual-review fallback.
- **Verification:** 298 tests pass on Windows and WSL Linux (12 new v0.5.8 pacing/challenge
  tests); controlled real Edge (msedge) scenario verified forced headed launch, pacing delay,
  `challenge_required` (`auto_retry=false`) and immediate block of repeated open; production
  SQLite audited read-only (95 searches in last 3 days; Totaljobs 131 HTTP blocked hits /
  166 all-history challenge responses; Indeed browser pass 8 blocked vs 5 ok; Glassdoor 8
  partial vs 3 ok). No real applications submitted (`AWAITING_USER_SELECTION`).

## v0.5.6: Workflow reliability & production acceptance — mandatory evaluation, CV pinning, completeness and Browser Extract Cards

- **Mandatory evaluate_jobs workflow gate:** search/browser results remain preliminary; `evaluate_jobs` is required for every shortlisted Ready/Promising job and persists the Evidence Matrix. `evaluate_jobs(..., completion_check=True)` verifies current evaluations/Evidence Matrix for the pinned CV and returns `research_completion.status=complete|needs_evaluation` with exact next actions; objectively unavailable JDs stay valid `insufficient_evidence` records with reasons. Optional `constraints.preferences.user_ranking_weights` is a secondary ordering only (never changes Candidate Match/Opportunity/practical_group/Hard Block).
- **Explicit CV/role_domain pinning:** caller-supplied search IDs are deterministic contexts; new browser contexts require explicit `cv_id`+`role_domain` (no silent Engineering Geology fallback; conflicts return `needs_cv_selection`/`cv_pin_conflict`/`domain_pin_conflict`). Existing contexts inherit pins; `start_application` inherits the single pinned CV or requires explicit choice when a job sits in both CV contexts. `sch_3a7486d68cae` was safely corrected to Data Engineering with audit history (no evaluations existed).
- **Completeness and persistence:** `browser_extract_cards` exposes `next_action` distinguishing card-page offsets from the next site page; all 23/23 cards are read without loss/duplicates. `submit_job_observations` stores `verification_status` and `attractiveness_reasons`; report-only promising findings were recovered/saved into their pinned contexts.
- **Browser Extract Cards:** Airswift token-aware card containers (footer "View all jobs" excluded; location/contract/date/ID extracted; no invented employer); Rigzone URL numeric ad ID outranks German prose labels (`erenznummer` impossible; `Stellenreferenznummer` parsed as requisition); Workday `remote type On Site` = onsite, Hybrid = hybrid, Remote = remote, no title-word work-mode inference; German `m/w/d` relevance filtering keeps genuine MWD/MLWD cards, including MWD cards that also contain m/w/d.
- **Production application check:** active CVs/SHA/Drive sync verified; 12 control vacancies evaluated in their pinned contexts (2 with semantic assessments, Evidence Matrix persisted, completion complete); 0 Ready to Apply, 6 Promising — Verification Required (clarify before applying), 1 Hard Block (TotalEnergies MSc requirement), 5 Not Recommended / already applied; no real submissions — `AWAITING_USER_SELECTION`.
- **Verification:** 279 tests pass on Windows and Linux/WSL; Agent Workspace v3.8.0 pins v0.5.6 + updated Skill + work-researcher Stop-hook reminder; ASUS compatibility prepared (no physical deployment); real data preserved (`data/backups/pre_v056_20261225-150758`, `data/backups/acceptance_v056/`).

## v0.5.5: Reliability & production acceptance — pagination, Opportunity, extraction, uncertainty

- **Pagination/budget:** in every paged tool (`search_jobs`, `evaluate_jobs`, `list_stored_jobs`,
  `submit_job_observations`, `browser_extract_cards`, `get_job`) useful records always win the
  byte budget; diagnostics attach only when they fit and are marked `diagnostics_compacted` /
  `diagnostics_omitted`. Empty pages with a stalled cursor are impossible: records are compacted
  to fit, and if even a minimal record cannot fit an explicit `page_budget_exceeded` error page
  advances the cursor. `overall_total`/`scope_total` clarify search vs delta scopes; incompatible
  cursors return explicit errors; `get_job` packs long-description batches with `remaining_job_ids`.
- **Opportunity Value:** Confirmed Opportunity (explicit, non-negated facts only), Potential
  Opportunity (career direction/training/transferable value + bounded scenarios requiring
  confirmation) and Opportunity Confidence (information coverage/completeness/source quality)
  replace the single score logic; unknown salary is neutral for Confirmed and lowers Confidence,
  never auto-low/auto-high. Three practical groups: `recommended`, `promising_verification_required`,
  `not_recommended` with reasons; confirmed Hard Blocks and failed mandatory gates are never
  overridden. Opportunity calibration: 22 independent cases — potential in range 100%, category
  agreement 95.5%, confidence 100%, mean absolute deviation 3.8pp confirmed / 3.0pp potential.
- **Card extraction:** labelled values are parsed instead of labels (`remote type On Site` →
  `onsite`, not remote); Remote/Hybrid/On-site/Offshore/Onshore/Field/Rotational/FIFO/Residential
  and Multiple Locations are distinguished (`work_modes`, `rotation_pattern`); Workday, Rigzone,
  Halliburton, Baker Hughes and SLB company/location/requisition/source IDs are extracted with
  portal-ownership inference only for official careers hosts; canonical URLs drop listing
  tracking params; MWD no longer matches German `m/w/d` adverts; zero-relevance filtering never
  drops a partial-keyword match.
- **Candidate Match uncertainty:** partial/short/truncated JDs return `preliminary_match` (or
  `insufficient_evidence`) with `candidate_match=null`, `preliminary_match_range`, missing data and
  `verification_required` 7-check checklist (bounded max 2 fetch attempts); vague
  "Advanced/Fluent English" without CEFR/test is `UNKNOWN` (not a Hard Block) for B2 while formal
  C1/test requirements remain strict; HND/engineering "or equivalent" stays conditional
  `PARTIAL_MATCH`; safety certificates with unknown timing never Hard Block; rotational roles
  ignore Blackpool commute limits and international on-site roles are not false commute mismatches;
  UK right-to-work never proves foreign work rights; specialist experience gaps (MWD/LWD, mud
  logging) are not satisfied by general/data experience.
- **Verification:** 263 tests pass on Windows and WSL (19 new v0.5.5 test modules); real-data
  calibration/control artifacts under `data/backups/calibration_v055/` and
  `data/backups/acceptance_v055/`; fresh-session MCP `get_status` reports 0.5.5/34 tools. Real
  applications remain `awaiting_user_selection` (no vacancy was selected by the user).

## v0.5.4: Final stabilization — Candidate Match, Opportunity, pagination, browser & schemas

- **Candidate Match:** nine-way requirement classification, clean deterministic fallback
  (no service/requisition/company/duty noise or duplicate rows), semantic completeness
  review, eligibility/conditions separation, certificate timing (before-application vs
  before-start/employer-provided/unknown), entry-level partial credit, duplicate concept
  merging, and cached semantic reuse on re-evaluation.
- **Opportunity/constraints:** confirmed vs potential opportunity split, rebalanced
  explicit growth/training/remote/domain-synergy factors, unknown-salary neutral base,
  full preferences/constraints pass-through with ignored-key reporting, non-GBP salary
  honesty, and offshore/rotation commute exemption.
- **Stability:** fixed compact zero-record pagination, self-contained list cursors,
  offshore work_mode/rotation_pattern schema, Reed/multi-board/JSON-LD card extraction,
  custom combobox setting, ATS form inspection (Workday, SuccessFactors, Indeed, Eploy,
  Ashby, SmartRecruiters), and compact 14-step Skill/ATS playbooks.
- **Verification:** 241 tests pass on Windows/WSL; mock benchmark 66,437 bytes (-74.5% vs
  v0.5.2 baseline) and 0 browser_eval calls (-100%); saved-real-data acceptance covers
  three production tasks with zero service metadata rows/duplicate matrix rows. Live
  production search/application acceptance remains pending explicit owner permission.

## v0.5.3: Stage 3 compact responses, batch browser tools and paginated pipelines

- **Browser action defaults are compact:** `browser_open`, `browser_click`, `browser_set`
  and `browser_upload` return <=3 KB structured summaries (URL/title, HTTP/navigation status,
  visible input/button/validation-error counts, action outcome). Full numbered elements/page
  text remain available via `include_snapshot=true` or `browser_snapshot`. Click summaries
  distinguish confirmed / ambiguous / unknown submission evidence (explicit confirmation text,
  reference, URL; never inferred from a click alone) and upload summaries retain verified
  filename, preview/portal acknowledgement and errors. Oversized evidence is persisted under
  `data/browser_evidence/` and returned as an `evidence_ref` retrievable with
  `browser_snapshot(evidence_ref=...)`.
- **`browser_inspect_form`** replaces repetitive form micro-probes in one browser call: light
  DOM + nested open `shadowRoot` + accessible iframes; inputs/textarea/select/custom combobox/
  radio/checkbox/file inputs/dropzones/buttons; labels, required/value/checked/disabled,
  validation errors, native/custom options with disabled/selected state, stable selector/
  shadow_path/frame + actionable `ref` for `browser_set`/`browser_click`/`browser_upload`.
  Bounded <=8 KB output with explicit control/option truncation and `field_ref`/`frame_url`/
  `shadow_host` targeted reinspection; `state_token`/`since_state_token` detects dynamic/stale
  state. Hidden inputs, passwords and token/secret values are never exposed; inaccessible
  frames and suspected closed shadow roots are reported explicitly.
- **`browser_extract_cards`** extracts deduplicated job listing cards in one call (including
  open shadowRoot containers): title/company/location/absolute canonical href/snippet/posted
  date, explicit salary `{raw,currency,period}`, Job/requisition ID, work mode, contract type,
  source/frame/shadow provenance, plus next-page link/button with actionable ref. Missing
  values stay null; deduplication uses only strong identifiers or exact canonical links;
  `limit`/`offset`/`keyword_filter` and a deterministic <=6 KB budget with continuation.
- **Compact paginated job pipeline:** `search_jobs`, `evaluate_jobs`, `list_stored_jobs` and
  `submit_job_observations` default to `compact=True` concise records (id/title/company/
  location/score/verdict/status/url/rationale <=200 chars) with explicit `total`/`offset`/
  `limit`/`has_more`/`next_cursor` and <=6 KB pages. Preliminary search scores
  (`score_kind="preliminary"`) are separated from final Candidate Match
  (`score_kind="final_candidate_match"`); hard blocks, unknowns, confidence and recommendation
  flags are never omitted. Full rows/cards and Evidence Matrix remain retrievable via
  `compact=False`, `include_matrix=true`, `get_job` and `fetch_job_description`; cursors
  preserve compact/full mode across pages.
- **Verification:** new Stage 3 tests cover compact budgets, mock ATS forms/shadow/iframes,
  card extraction, dynamic fields, stale locators, inaccessible frames, upload/submission
  evidence and full-vs-compact evaluation integrity. Full pytest suite: 225 passed on
  Windows and WSL. Reproducible mock-ATS benchmark (`scripts/stage3_benchmark.py`) vs
  baseline v0.5.2: total tool output bytes 260,772 → 70,936 (-72.8%), `browser_eval` calls
  6 → 0 (-100%). Real production search/application acceptance remains separately gated by
  explicit owner permission.
- **Environment:** metadata and console executable synchronized to 0.5.3 (`importlib.metadata`,
  CLI `--version`, `doctor`, MCP `get_status`).

## v0.5.2: evidence-based Candidate Match and production acceptance

- **Requirement Evidence Matrix (hybrid MCP + DeepSeek):** for promising jobs the agent submits
  structured semantic requirement rows via `evaluate_jobs(assessments={job_id: ...})`; MCP
  validates every job/CV/profile quote (unsupported VERIFIED claims downgraded), reconciles
  omitted critical/core requirements via a deterministic completeness check, deduplicates, and
  computes Candidate Match deterministically: B(core)=5, C(supporting)=3, D(desirable)=1;
  VERIFIED=1.0, TRANSFERABLE=0.75, PARTIAL=0.5, LEARNABLE=0.25, GAP/UNKNOWN=0; UNKNOWN stays in
  the denominator. Category A is a separate Hard Block gate; `potential_match` is a separate
  upper bound never used as the confirmed score. Incomplete description returns
  `insufficient_evidence` (`candidate_match: null`).
- **Independent confidence:** computed from description completeness/source reliability,
  evidence coverage, unknown critical/core items, contradictions and validation downgrades.
  Low-confidence cards never enter the final ranking and appear in `priority_clarification`.
- **Competence profile & cache:** structured competencies parsed from the chosen CV and confirmed
  Permanent Profile (commercial vs academic vs adjacent/freelance vs willingness; in-progress
  degree not obtained) cached in existing SQLite. Match cache key binds job ID + description
  hash + CV hash + Permanent Profile version + engine version + semantic hash; criteria changes
  reuse the matrix but recompute opportunity/gates; each search still rechecks live
  status/history.
- **Opportunity Value:** unknown salary is a neutral base (capped below strategic threshold,
  never zero/high); explicit offshore/international/rotation, paid travel/relocation,
  training/progression and remote/graduate factors are scored separately; international
  offshore rotational roles are not failed by Blackpool daily-commute limits.
- **Examples fixed via root causes:** SLB strict Engineering degree no longer passes on Geology;
  Halliburton/Sophos flexible degree/portfolio alternatives verified per advert; MJ Quinn's
  poster-added 1+ years JavaScript requirement detected alongside the Python-or-JavaScript
  alternative; Harnham Principal seniority/truncated advert returns low/insufficient instead of
  85%; Gardline offshore attractiveness raised; Zendesk mandatory language alternative detected
  as Hard Block; DV/SC active clearance, WA licence and country work-authorization restrictions
  handled as critical eligibility; obtainable BOSIET/OGSC/DBS/CSCS routes are learnable, not
  Hard Blocks.
- **Calibration/control set:** 36 real stored vacancies (20 calibration incl. all named problem
  jobs + 16 independent control) with independent expert reference locked before implementation;
  full comparison saved locally under `data/backups/calibration_v052/` (not committed).
- **Environment:** PYTHON metadata and console executable synchronized to 0.5.2 (`importlib.metadata`,
  CLI `--version`, `doctor`, MCP `get_status`). Tests: 213 passed on Windows/WSL (197 prior + 16
  evidence-match tests).

## v0.5.1: evaluation, browser and status-metadata improvements

- **Argument compatibility:** `MCPServer.call_tool` normalizes ONLY strings
  that are valid JSON matching a declared object/array schema before strict
  validation (scalar/string fields such as `js`/`query` are untouched;
  malformed or wrong-shaped values still fail closed). Tool descriptions and
  instructions no longer mention/prime `DeferredToolCall` and tell the model to
  call tools directly with JSON objects/arrays.
- **Browser efficiency:** `browser_open`/`browser_snapshot` accept
  `extract="job"` returning title, employer, location, salary, description,
  mandatory/desirable requirements, apply_url and source_job_id in one call;
  `browser_form(autofill=true, employer=..., job_source=..., fill_values=...)`
  fills all mapped independent fields in one call and returns per-field
  verification + remaining questions. Responses are compacted under the client
  transfer limit (`compacted`, `elements_total`, `details_hint`); repeated
  identical no-op evals/clicks/sets return `loop_guard`/`repeated_noop_action`
  with `state_changed`/`no_change_streak`; short portal playbooks are returned
  only for matching hosts (SuccessFactors, Workday, Indeed, Reed,
  SmartRecruiters, Eploy, Ashby).
- **Flexible matching:** `evaluate_jobs` adds requirement categories
  (critical/substantial/desirable/unknown), `candidate_match` (0–100 weighted
  expert estimate, not a probability), `opportunity_value` (0–100 from
  explicit salary/benefits/conditions only), `match_confidence`,
  `match_category` (`excellent`/`strong`/`strategic`/`low`/`hard_block`),
  `matches`, `missing`, `compensable`, `unknown_conditions`, short
  `recommendation_reason`, and a ranked top-level `recommendations` list.
  Hard Blocks (critical legal/licence/clearance/language/degree
  incompatibilities) are excluded regardless of salary; compensable gaps lower
  the match but do not auto-exclude; Strategic Opportunities (80–89%) enter
  only when `opportunity_value >= strategic_min_opportunity` (default 85,
  configurable in `[evaluation]` or per-call constraints). An incomplete
  description yields low confidence/capped estimate; unpublished salary is
  never inflated. Same-agency-reference postings with different
  titles/responsibilities remain separate with `related_opportunities`
  (Ernest Gordon `BBBH28462` case); identical vacancies across boards still
  merge through dedup.
- **Status metadata:** `update_application` keeps `evidence.status` /
  `record_status` consistent with the top-level status and moves stale
  `blocker`/status fields into `evidence.history` events (idempotent, proofs
  and CV checksum preserved). Audited migration
  `scripts/fix_application_status_metadata.py` fixes only records with
  sufficient proof, backs up SQLite first and runs `PRAGMA integrity_check`.
  Halliburton `app_0cc224379fa7` is consistent; SLB stays withdrawn/not
  submitted; historical attempts remain in `history`.
- **Two tracks:** `engineering_geology` CV for Engineering Geology,
  Geotechnical Engineering, Geo-Environmental Engineering, Ground Investigation,
  Environmental Geoscience, Geophysics and adjacent geological/engineering
  roles; `data_engineering` CV for Data Engineering, Software Engineering, Data
  Analytics, Geospatial Data Engineering, GIS, Backend Development, Database
  Engineering, Data & Systems Engineering, Automation and adjacent IT roles.
  A general request without a direction searches both tracks with separate
  `search_id`s. CV selection matches the role track first, then real skills
  from the CV text (no invented skills).
- **History:** applied CV ID, actual filename, SHA-256 and Drive version are
  recorded on submission; superseded checksums live in `cv_versions`; old CV
  rows referenced by applications are archived (`is_active=0`) and refused for
  new applications/searches/uploads. Cover letters are generated per vacancy
  via `make_cover_letter` outside `CV_collection/`; PDF copies (when a portal
  requires one) are temporary and never stored in the collection.

## Intended agent workflow (v0.5.0)

See `WORKFLOW.md` for the single workflow diagram, invariants and Stage 1 lessons learned.
Short version: confirm profile and pin the matching CV (`search_jobs(cv_id=..., role_domain=...)`,
one `search_id`) → API + browser sources → `submit_job_observations(search_id=...)` BEFORE
reporting → `fetch_job_description(search_id=..., job_ids=[2–3])` → `evaluate_jobs(...)`
strict hard gates and three groups (`suitable_now` only when ALL gates are verified_match,
unknown → needs_clarification, verified_fail → excluded) → Russian report with cards and
source coverage. Search-only tasks never apply. Applications need a later explicit user
request for the specific vacancy: `check_applied(job_ids=[…])` →
`start_application(..., user_confirmed=true)` → verified form + `browser_upload` (one
concrete allowed file, `upload.confirmed`) → `record_application(status="submitted", ...)`
only on unambiguous positive confirmation (unknown → `pending_verification`, never resubmit).

## Statement-assessed applications (Civil Service / DWP)

Some employers do not read a CV file at all — they score written statements
band by band (Not demonstrated → Outstanding) against the advert's essential
criteria. Civil Service Jobs vacancies are detected automatically (CSJ hosts,
e-foms, DWP/Government Recruitment Service employers, or an advert that
mentions a personal/technical/supporting statement), and the apply plan then
carries the mandatory protocol:

1. **Read the advert first.** Open it and read "Selection process details" in
   full — it names which statement the initial sift uses (DWP sifts the
   technical statement first) and the pass mark. Never write from a search
   snippet.
2. **Copy the essential criteria verbatim** from the advert into your notes.
3. **Fill the budget:** ≥90% of each limit, one block per criterion, each
   with what you did, how, and the outcome in numbers.
4. **Technical statement = quantified STARs** covering design / build / test /
   document / integrate / operate, with a *different* example from the
   personal statement.
5. **Humanise:** run `mcp__sapling__aidetect` on every text we send —
   personal statement, technical statement, employment history, cover letter,
   free-text answers — and rewrite until it reports **0% AI** (Sapling needs
   500+ characters to be reliable).
6. **Gate every text** with `check_statement(text, kind, word_limit,
   criteria, other_text=…, ai_score=0, ai_score_required=True)` and fix every
   block and warning before pasting it into the form — a non-zero Sapling
   score blocks, and a statement-assessed text cannot reach `pass` until the
   detector has been run.
7. **Close the loop:** when the panel's scores arrive, `record_sift_feedback`
   stores them and returns the fixes for the next application.

`start_application` returns `assessment_protocol` + `statement_plan` for these
vacancies (with criteria extracted from the stored description when it is
complete); ordinary board applications are untouched — no protocol, no extra
steps.

The 2026-08-30 DWP "Data Engineer Level I" rejection is the regression this
guards: technical 4/7 (exactly the bar), personal statement 3/7 (below it),
employment history not assessed — 441 of 750 words used and no quantified
outcomes. The same texts now come back from `check_statement` as `revise`
(under budget, no quantification, reused example, filler phrasing), and Sapling
scored them 66.8% (personal statement) / 60.9% (technical statement) AI — the
detector step exists because those readings should never have gone out.

## Configuration

All settings live in `config.toml` (annotated template in
`config.example.toml`). `[general].active_profile` selects the startup
candidate. `manage_profiles(action="list")` shows available profiles and
`manage_profiles(action="switch", profile="partner")` changes the candidate
immediately and persists the choice. The equivalent CLI commands are
`work-researcher profiles` and `work-researcher use-profile partner`.
Both the MCP tool and CLI accept either a canonical id such as
`irena_lobodzinska` or its full display name, for example `"Irena Lobodzinska"`.

The existing account uses `inherit_legacy=true`, so its traditional top-level
applicant/auth settings and its `CV_collection/` + `data/` folders remain
untouched. New profiles omit `inherit_legacy`; by default they use
`profiles/<id>/CV_collection`, `profiles/<id>/data`, a separate SQLite history,
a separate CV index, and a separate persistent browser login directory.
Shared search/provider/browser defaults remain top-level. Secrets can also come
from environment variables.

Each profile may define nested `[profiles.<id>.applicant]`, `.auth`,
`.search`, `.browser`, `.providers`, and `.blocklist` tables plus a free-form
`instructions` string. Profile IDs are limited to letters, numbers, `_` and
`-`; use `display_name` for a human-readable name.

For simultaneous independent tasks, pin each MCP process explicitly with
`work-researcher serve --profile <id>` (or `WORK_RESEARCHER_PROFILE=<id>`).
This avoids dependence on the globally persisted default while still using the
same isolated per-profile folders.

## Architecture

```
src/work_researcher/
  server.py        MCP wiring + tools            browser.py    Playwright session (persistent profile)
  providers/       totaljobs reed adzuna jooble  tracker.py    apply plans + per-site playbooks
                   earthworks govuk_workhub       dedup.py      cross-board duplicate merge
  persistence.py   SQLite (jobs/searches/apps/    geo.py        geocoding + work-mode commute policy
                   cvs/blocklist/locations)       cvmanager.py  CV parse + domain tagging + matching
  requirements.py  hard-requirements matching    ranking.py     relevance scoring
  training.py      paid-course-ad detection
  seller.py        agency vs employer             config.py     config.toml + env
```

## License

MIT
