# Changelog

All notable changes to Work Researcher MCP are documented here.

## v0.5.15: Job Review PWA integration and publication

- **New public tool `publish_job_report`** (`prepare`, `get`, `update`, `publish`, `status`): turns a completed search into a local draft, enriches every final card with Russian `summary_ru` (2–4 factual sentences), `why_ru` (1–2 concrete reasons), `check_ru` («Сначала уточнить» when mandatory unknowns/possible repeat/direct-employer unknown), complete semantic `requirements` (`coverage complete|partial|unknown`, `required/preferred/unspecified` from the full description + full matrix by meaning, preserving names/numbers/negations/alternatives) and source-referenced clarifications, then publishes one schema v1.0 JSON report. The model cannot override facts, exact CM/OV, ranks, source URLs, report ID, destination/auth.
- **Persistence & idempotency:** new SQLite `job_report_drafts` / `job_report_publications` tables plus response snapshots (`job_report_draft`, `job_report_request`, `job_report_publication`); draft survives MCP restart; exact request body + external ID saved and committed before HTTPS POST; 201 new / 200 identical repeat; repeated publish/prepare returns old link without another POST; timeout/429/5xx bounded retry with same body/id + Retry-After; 409 conflict never auto-generates a new ID; 401/403/413/422 return safe errors; failures remain local/pending with no fabricated URL. Dedicated write-only key resolved from env or local `secrets/job_review_publish_key.txt` (gitignored, never output); fixed HTTPS destination with cert verification and no redirects; response UUID/domain/HTTPS/path/job_count validation; local schema mirror of real PWA validator, 2 MiB/100 jobs.
- **Proven selection/transfer fixes:** target constraint context separation and re-evaluation (no mixing constraint hashes); combined tracks merged into one deterministic order with cross-track dedup/variant office merge and justified cross-CV record choice (duties/semantics, never max score, provenance preserved); full Evidence Matrix retained (removed 4-row truncation; full rows loaded by `evaluation_key`; historical scores preserved); blocklist normalization fixed (Ltd/Limited equivalences, `Penguin Recruitment Ltd` matches blocklist, similar names like Penguin Books not overblocked) and applied at finalization; direct-employer default for Andrew enforced final-stage (agency excluded, unknown requires check) without rewriting historical evaluation contexts; possible repeat matches stay viewable with explicit warning (not confirmed); confirmed applications/closed jobs/blocklist/mandatory failures excluded; every initial-top exclusion carries reason/evidence; merged duplicates and reserve promotion recorded; boundary review & coverage aggregation incl. technical-failure guard and honest empty report.
- **Docs, skill, hook:** MCP INSTRUCTIONS, README/WORKFLOW/SETUP/CHANGELOG, active + canonical `work-researcher` skill updated (v0.5.15, 35 tools); old long chat-table requirement superseded by 2–4 line answer with one report URL; ZCode Stop hook extended to remind once about publication after search/evaluate (never blocks, no infinite retry; explicit no-publish honored in instructions).
- **Verification:** full pytest suite 407 passed; real PWA validator integration + local idempotent HTTP receiver tests (429/5xx retry exact body, redirect refusal, 413, foreign URL refusal); synthetic `is_demo=true` production HTTPS publication 201 then 200 same URL/no duplicate; archive SQLite copy controls on IT/geology/environmental-data/Metal/Crowder/FCMS searches passed; engine unchanged `evidence-match-v0.5.14-r7`; no applications sent; CVs, config, owner profile and application history untouched. Rollback: revert release commit and remove local `secrets/job_review_publish_key.txt` if desired; new tables/snapshots are additive and leave existing data intact.

## v0.5.14: Ranking & Selection

- **Ranking/selection architecture:** new `selection.py` centralizes all numeric rules; every unique finding gets a preliminary decision; queue 20–35 with exact pagination; owner shortlist independent of legacy `recommended`/thresholds; unified 55/35/≤10 score with bounded potential gap (`0.25`, cap 10) and advertised-copy priority; duplicate publication clustering with `same_role_other_job_ids`; order-invariant sorting; provisional/stub rules; top-boundary recheck and Russian compact report contract.
- **Calibrated Candidate Match & Evidence Matrix:** B=5/C=3/D=1; coverage 100/85/60/40/0; employer-trained 85–90%; UNKNOWN in denominator with zero; exact-unrounded bands 90/80/70/60; semantic precedence over later deterministic recomputation; composite/alternatives handling; Atom one-language requirement, UK residence profile verification, plain Security Check route; incomplete/external-summary adverts rejected from numeric CM; stale cache invalidation.
- **Opportunity Value & extraction:** weights pay25/career25/direction25/arrangement10/location10/benefits5; confirmed/potential/confidence separated; unknown salary neutral; aggregator estimates unconfirmed; base/bonus/training/benefits/travel/day-rate breakdown; cleans glued aggregator tails (`Related jobs...Browse more jobs`); equal salary ranges not a conflict; real conflicts preserved; field salary strict >£35,000 + paid travel (IT exempt); location options (East Acton/Coventry); environmental-data/geology classification; opportunity interpolation and benefits no longer override duties.
- **Verification & release:** `engine_version=evidence-match-v0.5.14-r7`; full suite 388 passed (baseline 369 + 19 new v0.5.14 tests); isolated historical replay on consistent backup copies of both 26.12.2026 searches (`sch_28e745134a4b`, `sch_077867670750`) completed with exact totals, queue fully paginated/read, all findings accounted and semantic finalists; local MCP instructions, active ZCode skill, README/CHANGELOG/WORKFLOW/SETUP/docs synchronized. No applications submitted; CVs, config, applicant profile, history and original search materials untouched. Rollback = revert this commit (no DB schema migration; old snapshots retained).

## v0.5.13: Production stabilization, finding preservation and search quality

- **Config loss protection and test isolation:** new `config_guard.py` keeps a last-good config checkpoint/manifest and supports atomic restore; new fail-closed `safety.py` boundary plus pytest isolation guard confine tests to temporary paths. Restored the production `config.toml` (active profile `andrew_remniow`, Adzuna, CV Sync, two canonical CV tracks) from the merged candidate; preserved `applicant_profile.json`, CVs and application history.
- **Findings & history preservation:** `findings.py` captures indexed `page_cards` metadata snapshots for connector/browser/manual imports and reconciles them with outcomes across resumed imports; external ID/canonical URL resolution recovers unknown internal `job_id`s; unresolved references and unverified `check_applied` counts are explicit; confirmed duplicate vs possible match separated; Crowder Software Test Engineer repaired as a distinct job without moving the developer application.
- **Candidate Match / geography / providers / Opportunity Value:** owner-confirmed night-shift refusal Hard Block, quote-to-skill validation, degree-route parsing, desirable-section classification, DBS timing, salary/expense conflicts and evaluation cache/history stability; validated postcode/outcode/admin-hint geocoding with ambiguous/region-only UNKNOWN, separate straight-line vs road-estimate fields and production cache/jobs repair; Totaljobs filter preservation + bounded HTTP/2 retry that clears only stale `ak_bmsc` cookie (auth cookies kept); Reed agency-heavy continuation with `stop_reason` and public-sector centralized recruitment vs commercial agency; Indeed nav/messages filtering; duty-aware Opportunity Value career weighting; separate per-CV interdisciplinary evaluation (no pin change/evidence merge); compact query-family coverage in the WorkResearcher skill.
- **Dedicated Edge profile Welcome/sync fix:** native Edge CAPTCHA handoff now passes the same benign `--no-first-run`, `--no-default-browser-check` and `--disable-sync` switches as Playwright, so a fresh or partially initialized `data/browser_profile` no longer re-opens the full-screen Welcome/Microsoft-account sync wizard on opening. Verified on a disposable fresh profile (wizard reproduced before, absent after) and with four sequential open/close cycles on the production profile alternating Playwright/ordinary Edge (0 overlays; FRE/sync flags unchanged; all 1217 cookies including Totaljobs `AuthCA`/`AuthCARefresh`/`AnonymousUser` preserved). Profile/cookies are never deleted and no personal Edge settings are touched.
- **Skill/instructions/docs:** local + canonical Work Researcher skill, server `INSTRUCTIONS`, README/CHANGELOG/SETUP/WORKFLOW, and `evidence-match-v0.5.13-r3` metadata updated. 34 tools. Verification results and local deployment details are recorded in the stabilization acceptance report.
- **Real-search hardening:** `completion_check` now merges permanent owner-profile facts identically to `evaluate_jobs` (fixing false stale-all shortlist results); explicit field duties (soil/rock logging, in-situ testing, GI supervision) activate permanent field-travel classification and field salary/expense gates, and `daily expenses` is recognised; seller classification distinguishes public-sector centralized recruitment and ordinary direct-employer wording (`working with an analyst`) from agencies; genuine apprenticeship descriptions mentioning a bootcamp are no longer treated as paid training ads; `evidence-match-v0.5.13-r3` re-validates quote-to-skill support. Full suite: 369 passed; fresh-copy control acceptance preserved all 83 applications and evaluation history with 0 controls FAIL, 0 spread across three runs and idempotent cache hits.

## v0.5.12: Learned answers for new application-form questions

- **Learned form answers:** `browser_form(..., fill_values={...}, remember_answers=true)` now persists user-confirmed answers to previously unresolved (`ask_user`/`unknown`) form questions in the local candidate profile under `learned_answers` (`question`, `question_key`, `answer`, `field_type`, `scope`, `employer`, `source=user-confirmed`, `confirmed_at`). Future forms with the same exact normalized question text resolve automatically (`source=learned-answer`, `learned=true`) and are no longer asked. `browser_form` returns `learned_answers{saved,skipped,saved_count}`; `manage_profiles(action="profile_get")` exposes the map; `plan.applicant_profile.learned_answers_count` reports the count.
- **Safety and scope:** only fields that were unresolved before the user's answer are learned; existing canonical profile facts are never overwritten. File/hidden/password fields, generic/ambiguous labels (`Please provide details`, `Additional information`, etc.) and employer-specific/consent/reference questions without `employer` context are skipped. Employer-scoped answers are reused only for the same normalized employer; global answers match exact normalized question text only. Latest confirmation wins; stale confirmations cannot overwrite newer answers; option mismatches ask the user again.
- **Skill/instructions v0.5.12:** canonical + local Work Researcher Skill, server `INSTRUCTIONS`, `browser_form`/`manage_profiles` docstrings and docs updated. 34 tools; evaluation engine unchanged (`evidence-match-v0.5.7`). Verification: 327 pytest tests on Windows and WSL Linux (5 new v0.5.12 tests in `tests/test_v0512_learned_form_answers.py` covering persistence/scope/option mismatch, canonical-gap filling, canonical leaf fill, browser_form remember flow, restart persistence and non-overwrite rules). No real applications submitted; CVs/application history untouched.

## v0.5.11: Totaljobs localized DOM extraction and native-Edge CAPTCHA loop (max 10 attempts)

- **Totaljobs localized URL fix:** `search_jobs` browser-first fallback, provider URL and `browser_open` now use the canonical localized path `https://www.totaljobs.com/jobs/<query-slug>/in-<place-slug>`. The legacy single-slug URL (`/jobs/<query>-in-<place>`, optionally with `?radius=...`) was parsed by Totaljobs as ONE keyword with an empty location field (returning UK-wide out-of-area jobs) and could reset with `net::ERR_HTTP2_PROTOCOL_ERROR`; `resolve_totaljobs_search_url` now normalizes it to the canonical path, drops `radius`, preserves pagination (`siteId`/`page`) and never rewrites detail/company URLs.
- **Totaljobs real DOM extraction:** `_EXTRACT_CARDS_JS` now reads real `article[data-at="job-item"]` cards and extracts `job-item-title`, `job-item-company-name`, `job-item-location`, `job-item-salary-info`, `job-item-timeago`, description snippet (`jobcard-content`/`job-item-middle`), numeric `source_job_id` from `job-item-<id>`/`-job<id>`, excludes `/jobs/<company>?cmpId=` logo links, facet links and duplicate cards, and returns pagination `next_url` (`?siteId=4&page=2`). Live verification: HTTP 200 "Data Engineer Jobs in Blackpool - Updated Daily"; both search inputs show `Data Engineer` / `Blackpool`; 38 unique localized cards/page 1 + 41/page 2; full JD via `fetch_job_description`/`[data-at="job-ad-content"]` returned 3,910 chars; no challenge. `ObservationIn` accepts relative ages (`1 week ago`, `16 hours ago`, `1 month ago`, etc.).
- **Clean Edge launch:** Playwright on Windows now launches Edge with `chromium_sandbox=True` and NO `--no-sandbox` / `--disable-blink-features=AutomationControlled` flags (unsupported command-line flags broke Cloudflare verification and showed an Edge infobar).
- **Indeed CAPTCHA — native-Edge bounded computer-use flow:** on `challenge_required` for configured `computer_use_sources` (default `["indeed"]`), the MCP releases the Playwright browser profile and launches a NORMAL non-Playwright visible Microsoft Edge window on the same persistent profile and challenged URL. The handoff adds `computer_use.max_attempts=10` (hard clamp 1–10), `computer_use.verify_timeout_s=35`, and `computer_use.native_edge{launched, pid, close_hint, resume_call, transitional_markers, success_conditions}`. The main agent (never a subagent) operates that native Edge via `computer-use:computer-use`/`mcp__node_repl__js`: up to 10 consecutive attempts; re-query current elements and click `Verify you are human` with a fresh index; wait/poll up to 35s after each click because `Additional Verification Required` is often transitional and redirects to jobs several seconds later; on success close native Edge gracefully (`close_hint`/`CloseMainWindow`) to flush `cf_clearance`, then call `browser_open(url, captcha_verified=true)` once. New `clear_challenge`/`captcha_verified` path clears the in-memory challenge block, reopens the Playwright profile, confirms the real HTTP 200 page and continues search/extract; `ensure` waits for a closing native Edge instead of force-killing the profile. Failure after 10 attempts stops with `challenge_required`/`manual_review_url`; MCP never auto-retries CAPTCHA; no stealth/proxy/fingerprint/third-party solvers. Live verified on an isolated profile copy: challenge → native Edge launched (pid) → one click on Turnstile → waited → Indeed jobs page → graceful CloseMainWindow → `browser_open(..., captcha_verified=true)` HTTP 200 + 8 cards. Other challenge sources still ask the user.
- **Skill v0.5.11 / instructions v0.5.11:** canonical + local Work Researcher Skill updated (Totaljobs verified workflow, native-Edge CAPTCHA loop max 10 attempts, wait rule, graceful close/resume); server `INSTRUCTIONS`, `config.example.toml` (`captcha_max_attempts=10`, `captcha_verify_timeout_s=35`, `native_edge_verification=true`), `get_status().browser_pacing` summary, docs and provider fallbacks updated. Evaluation engine unchanged (`evidence-match-v0.5.7`); 34 tools.
- **Verification:** 322 pytest tests pass on Windows and WSL Linux (9 new v0.5.11 tests in `tests/test_v0511_totaljobs_captcha.py` covering URL builder/resolver, relative posted ages, real-DOM Totaljobs extraction via Playwright routing, hard 10-attempt cap + challenge clearing, native-edge handoff payload, clean Edge launch flags, `browser_open(captcha_verified=true)` verified reload, native-lock error handling and `get_status` pacing fields). No real applications submitted; CVs/profile/history untouched.

## v0.5.10: Network-error retry and Indeed computer-use CAPTCHA handoff

- **One paced retry for transient network errors:** on protected sources (`Totaljobs`, `Indeed`, `Glassdoor`, `CV-Library`, `LinkedIn`, extra hosts), `browser_open` now retries ONCE after pacing delay/cooldown for transient network/protocol/timeout failures such as `net::ERR_HTTP2_PROTOCOL_ERROR`, connection reset/closed/aborted, empty response and navigation timeout (`[browser.pacing].max_network_retries=1`; configurable; successful response reports `pacing.network_retries`). Anti-bot challenge/403/429/Cloudflare/Akamai responses are NEVER retried. After the retry still fails, the error tells the agent to record source status `error` (not `blocked`/`challenge_required`) and continue with fallback.
- **Indeed CAPTCHA → computer-use handoff:** when an Indeed `challenge_required` is returned by `browser_*` or `fetch_job_description`, responses now include `computer_use_required=true` and a compact `computer_use` object (`skill: computer-use:computer-use`, `tool: mcp__node_repl__js`, `main_agent_only: true`, target visible Edge window, steps, resume rule) plus an updated `next_action`. The source is still stopped with `auto_retry=false`; the agent switches (main agent only, never subagent) to ZCode's computer-use skill/tool, completes the Cloudflare/Indeed human verification in the SAME visible Edge window via screenshot/Accessibility actions, waits for the real jobs page, then calls `browser_snapshot`/`browser_wait` once to clear the block only on a real page and continues the search or retries `pending_challenge_job_ids` once. No auto-looping, stealth, proxy or fingerprint tricks; other protected sources still use user-assisted verification/manual-review fallback.
- **Skill v0.5.10 / instructions v0.5.10:** updated canonical and local Work Researcher Skill, server `INSTRUCTIONS`, `config.example.toml` (`max_network_retries`, `computer_use_sources=["indeed"]`), `get_status().browser_pacing` summary fields, docs and provider fallbacks. Evaluation engine unchanged (`evidence-match-v0.5.7`).
- **Verification:** 313 tests pass on Windows and WSL Linux (8 new v0.5.10 tests covering transient-error classifier, paced one-retry success/exhaustion/non-network stop, challenge no-retry + computer-use payload, configured-source isolation, and `fetch_job_description` handoff propagation). Live verification of network retry/computer-use handoff uses controlled/browser tests and fresh stdio MCP on desktop-pc; no real applications submitted.

## [0.5.9] - 2026-12-26
- **Glassdoor UK end-to-end:** `browser_open("https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=<q>&sc.location=<place>")` resolves the UK city through Glassdoor's public autocomplete endpoint to the canonical SEO SERP URL (`/Job/<place>-<query>-jobs-SRCH_..._IC<id>_KO...htm`) and opens one paced visible-Edge navigation. Live Blackpool probe verified HTTP 200, "15 data analyst jobs in Blackpool"; a UI fallback (`#searchBar-location` + `li[role="option"]` click) is documented if resolution fails.
- **Glassdoor real-DOM extraction:** `_EXTRACT_CARDS_JS` now accepts Glassdoor `/job-listing/...?jl=` links and `[data-test="jobListing"]` cards, extracts company/location/salary/posted age/snippet/source_job_id and adds per-card `source_page_url`; `"Show more"` (`show-more-cta`) is explicitly NOT treated as pagination (it expands the detail pane). Verified live: 12 cards with fields; card links canonicalized and `show-more` ignored.
- **Glassdoor full JDs via SERP pane:** direct `/job-listing/` URLs remain Cloudflare 403 and are never opened by `fetch_job_description`; instead `source_page_url` is persisted through `ObservationIn`/job extra (auto-filled from the active Glassdoor SERP tab if omitted) and `fetch_job_description` reopens the SERP URL with `?jl=<source_job_id>` to extract `JobDetails_jobDescription` from the selected detail pane. Verified live: 5,232-char Perch Capital JD; relative ages (`30d+`, `17d`) accepted as approximate `posted_at`.
- **CV-Library direct workflow:** provider fallback now builds `https://www.cv-library.co.uk/<query>-jobs-in-<place>?distance=<radius>` (verified live HTTP 200, 82 vacancies, no challenge) instead of the generic `search-jobs?keywords=` page. `_EXTRACT_CARDS_JS` extracts company, cleaned location, work_mode from "Hybrid in ..." or "Mode of working: ...", salary + period, contract type, posted date, description snippet, source_job_id and drops ephemeral `search_id`/`locationHash`; pagination returns `?page_number=2` next_url. `fetch_job_description` extracts full `JobView_jobDescription` from HTTP 200 detail pages (verified live 3,369-char Snowflake Data Analyst JD).
- **Docs/Skill/instructions v0.5.9:** mandatory Glassdoor and CV-Library workflows added locally and canonically; provider fallback notes and setup/workflow/job-site docs updated. Evaluation engine unchanged (`evidence-match-v0.5.7`); no schema migrations; no real applications submitted.
- **Verification:** full suite passes Windows + WSL Linux; 7 new tests (`tests/test_v059_glassdoor_cv.py`) cover URL builders/resolution, Playwright-routed Glassdoor/CV-Library DOM fixtures, JD selectors, `source_page_url` persistence/auto-fill, and Glassdoor SERP-pane fetch.

## [0.5.8] - 2026-12-26
- **Paced anti-bot browser architecture for protected boards:** Indeed, Totaljobs, Glassdoor, CV-Library, LinkedIn and configured/learned blocked hosts (historical defaults `adnoc.ae`, `qatarenergy.qa`, `saipem.com`, `geoxyz.com`) always use the real headed Edge persistent profile with engine pacing — random 1-2s before interactive actions, random 2-4s before each navigation, max 3 consecutive navigations per source then a 10-20s burst cooldown; official ATS/API sources stay fast. `get_status().browser_pacing` exposes the active policy.
- **Browser-first Totaljobs:** after repeated Akamai `Challenge Validation` refusals, `search_jobs` skips the HTTP provider by policy and returns browser fallback guidance; source coverage aggregates new honest statuses `challenge_required` and `manual_review` through both `submit_job_observations` and browser-pass observations.
- **Stop-on-challenge, no automatic retries:** Cloudflare/Akamai/403/429 detection across `browser_open`/`snapshot`/`click`/`set`/`type`/`press`/`upload`/`wait`/`extract_cards` and `fetch_job_description` returns `status="challenge_required"`, `user_action_required=true`, `auto_retry=false`, `manual_review_url`, `challenge.kind` and `next_action`; the source stops immediately and already fetched data is preserved. The user completes verification in visible Edge; `browser_snapshot`/`browser_wait` confirms the real page before any one-time retry of pending IDs, otherwise direct/original employer link is used. CAPTCHA/MFA/paywall bypass remains prohibited.
- **One protected page per call and manual-review persistence:** `fetch_job_description` keeps fast official-ATS jobs batched but trims at the first protected job; returns `challenge_required_job_ids`, `pending_challenge_job_ids`, `manual_review_urls`; persists `manual_review_required`, `manual_review_reason`, `manual_review_url`, `challenge_required_at` in job extras without consuming description-fetch attempts. `get_job` exposes these fields.
- **Learned-host persistence + config safety:** newly challenged hosts are learned and persisted atomically to `data/pacing_learned_hosts.json`; `[browser.pacing]` is documented in `config.example.toml`; settings deep-copy defaults so per-profile/test overrides cannot mutate shared `DEFAULTS`.
- **Skill/instructions v0.5.8:** adds mandatory Paced anti-bot policy to the canonical Work Researcher Skill and server instructions (visible Edge, engine delay rules, one page at a time, stop-on-challenge, user-assisted verification, honest manual-review/insufficient-evidence fallback).
- **Verification:** 298 pytest tests pass on Windows and WSL Linux (12 new v0.5.8 pacing/challenge tests); controlled real Edge (msedge) scenario verified forced headed launch, pacing delay, `challenge_required` with `auto_retry=false`, and immediate block of repeated open. Historical production DB read-only audit: 95 searches in last 3 days, Totaljobs 131 HTTP blocked/challenge hits (166 all-history `Challenge Validation`), Indeed 8 blocked browser passes vs 5 ok, Glassdoor 8 partial vs 3 ok, CV-Library 1 blocked vs 5 ok. No real applications submitted (`AWAITING_USER_SELECTION`); CVs/profile/history untouched.
- **Evaluation engine unchanged:** `evidence-match-v0.5.7` (no scoring/cache version bump).

## [0.5.7] - 2026-12-25
- **Evaluation accuracy & prose filtering:** Full-JD vacancies with low Candidate Match (<55%, `potential_match < 75%`) or confirmed uncompensable core gaps (e.g. NES Fircroft MWD Specialist 22.7%, 5+ yrs required) stay `not_recommended` instead of being promoted to `promising_verification_required` on low confidence. Third-person client/company marketing prose (`"Their leading technologies..."`, `"Our client is a leading..."`) is excluded as `company_description` and never leaks into `unknown_conditions`.
- **Compact `evaluate_jobs` pagination:** Continuation pages (`offset > 0`) omit repeated static page-0 metadata (`detail_hint`, `match_thresholds`, `constraints_used`, `coverage_summary`, `unique_jobs_by_channel`, `user_ranking`) and tighten compact record strings so 4-6+ records fit per 6 KB page instead of 1-2.
- **`browser_extract_cards` fixes:** Rejects `»`/`>>`/Last/Previous buttons as `next_url` and picks the smallest positive pagination step (`startrow=25` over `startrow=375` on SuccessFactors/Halliburton); adds single 1.5s SPA settle retry when `offset=0` returns 0 cards (fixes NES Fircroft hydration); extracts numeric `source_job_id` on `nesfircroft.com`; adds Coveo `<atomic-result>` fallback for SLB.
- **`submit_job_observations` ergonomics:** `ObservationIn` accepts `employer` / `employer_name` as aliases for `company` (rejecting conflicting values).
- **UK-run hotfixes (`_research_completion` & `fetch_job_description`):** `_research_completion` now hashes `evaluation.clean_description(desc)` (matching `evaluate_jobs` so Adzuna/LinkedIn raw prefixes never cause false `stale_or_wrong_cv`); `_EXTRACT_JD_JS` caps `text` at 8,000 chars + `body_text_sample` at 1,500 chars so long job pages (>12 KB, e.g. RSK `current-vacancies.com`) never trigger `browser_eval`'s 12 KB string truncation and `persist_error: 'str' object has no attribute 'get'`, with a defensive string-payload fallback in `_process`.
- **Skill v0.5.7:** Enforces finishing `has_more=true` pages via `next_action`, dual-track searches (both CVs + two `search_id`s), zero `ReadSession` shortcuts on fresh searches, zero report-only promising vacancies, and clear separation of `match_confidence` vs `opportunity_confidence`.

## [0.5.6] - 2026-12-25
- **Mandatory evaluate_jobs gate:** `evaluate_jobs` is required before Ready to Apply / Promising recommendations; `completion_check=True` reports per-shortlist current-evidence status (`research_completion.status`), accepts `insufficient_evidence` with recorded reasons, and prevents silent skipping (Skill + work-researcher Stop-hook reminder). User weights are accepted as `constraints.preferences.user_ranking_weights` and used only as secondary ordering.
- **CV/role_domain pinning:** deterministic caller-supplied search IDs; new browser contexts require explicit `cv_id`+`role_domain` (`needs_cv_selection`/`cv_pin_conflict`/`domain_pin_conflict`); no silent Engineering Geology fallback; contexts inherit pins across search/submit/evaluate/descriptions/application preparation; interdisciplinary jobs can be evaluated separately per CV; repaired `sch_3a7486d68cae` with audit history.
- **Completeness & reuse:** `browser_extract_cards` `next_action` separates card pages from site pages; complete 23-card read verified; observation `verification_status`/`attractiveness_reasons` persisted; recovered report-only promising vacancies; resume/cache reuse verified.
- **Extraction fixes:** Airswift real cards (footer/nav excluded, location/contract/date/URL ID; no invented employer); Rigzone ID precedence (URL numeric beats prose labels, German `Stellenreferenznummer` parsed as requisition); Workday labelled work-mode values only (no title-word inference) incl. saved Fugro On Site/Hybrid/Remote/Multiple Locations; MWD vs German m/w/d page-query relevance keeps genuine MWD/MLWD cards and drops m/w/d-only adverts.
- **Release:** version 0.5.6, engine `evidence-match-v0.5.6`, 34 tools, 279 Windows/WSL tests, Agent Workspace v3.8.0; no real applications submitted (`AWAITING_USER_SELECTION`).

## [0.5.5] - 2026-12-25

### Changed
- **Pagination/budget hardening:** records always win the byte budget in search/evaluate/
  list/observations/browser_extract_cards; diagnostics attach only when they fit with explicit
  `diagnostics_compacted`/`diagnostics_omitted`; no empty stalled pages (minimal-record fallback,
  explicit `page_budget_exceeded` with advancing cursor, incompatible/unknown cursor errors);
  search metadata exposes `overall_total` vs `scope_total`; `get_job` packs wide description
  batches with `remaining_job_ids`; `list_stored_jobs` enriches history only for the returned page.
- **Opportunity Value v0.5.5:** Confirmed Opportunity, Potential Opportunity and Opportunity
  Confidence; non-negated fact extraction; package/domain/training/rotation factors; unknown
  salary neutral for Confirmed and lowers Confidence; practical groups `recommended` /
  `promising_verification_required` / `not_recommended` with per-card reasons; hard-block and
  mandatory-salary guards preserved; calibration 22 cases (95.5% category agreement, 100%
  potential/confidence in range, 3.8/3.0pp mean deviation).
- **Extraction fixes:** Workday labelled `remote type On Site` → `onsite`; multi-format
  `work_modes`, `rotation_pattern`; Workday/Rigzone/Halliburton/Baker Hughes/SLB metadata, IDs and
  canonical URLs; official-portal employer inference; MWD vs German m/w/d relevance; token-boundary
  term coverage with geography/engineering synonyms; zero-relevance filter never drops partial
  matches; detail pages inherit official employer/location/IDs; ObservationIn accepts
  `requisition_id` and broader rotation/work-mode values.
- **Candidate Match uncertainty:** partial/truncated JD → `preliminary_match` with range, no
  final numeric; `description_status` + missing data; 7-check `verification` object with bounded
  2-attempt fetch tracking; vague Advanced/Fluent English vs formal CEFR; HND "or equivalent"
  conditional PARTIAL_MATCH; certificate timing fix (`certificates?`); cross-dimension duplicate
  degree reconciliation; specialist years (MWD/LWD, mud logging) not credited by general tenure;
  rotational/international location handling; UK RTW not inferred for foreign roles.
- **Verification:** 263 pytest tests pass on Windows and WSL; real-data artifacts and live bounded
  three-direction search checks recorded; release v0.5.5 tagged and pinned in Agent Workspace.

## [0.5.4] - 2026-12-25

### Changed
- **Candidate Match accuracy (hybrid semantic + MCP):** requirement classification into
  eligibility / core competency / preferred / desirable / future duty / employer-trained
  skill / employment condition / company description / service info; excludes posting/
  requisition/title metadata, company prose, benefits-only and pure future-duty rows;
  merges duplicate concepts across wordings; separates eligibility and conditions from
  professional Candidate Match; unknown/confirmed-gap conditions (rotation, visa, flights,
  benefits) never lower professional match; certificate timing distinguishes active/
  before-application (possible Hard Block) from before-start/employer-provided/unknown
  (never Hard Block); entry-level/graduate/trainee core learnable gaps and unresolved
  general experience get partial credit while concrete named tool gaps still count;
  semantic completeness review records omitted deterministic items without adding false
  rows; re-evaluating without assessments reuses the latest cached semantic result.
- **Opportunity Value & ranking:** confirmed vs potential attractiveness separated
  (`opportunity_confirmed`, `opportunity_potential`); unknown salary uses a neutral base
  and no longer has an artificial below-strategic cap; explicit career growth, training/
  mentoring, early-career pathways, high-growth tech/data exposure, remote/hybrid,
  offshore/rotation/international exposure, benefits, long-term pipeline and geology +
  data/software domain synergy are scored; unconfirmed pay never looks maximal.
- **Constraints path:** supported keys from `preferences` (min_salary, field_min_salary,
  field_requires_expenses, etc.) are now honoured and reflected in `constraints_used`;
  unsupported keys are listed in `constraints_split.ignored_preferences`; snapshot
  pagination preserves constraints; non-GBP or unknown salary produces an honest unknown
  gate, never an invented comparison; international/offshore rotational roles are exempt
  from Blackpool daily commute limits.
- **Schemas/work mode:** `work_mode="offshore"` accepted end-to-end in
  browser_extract_cards/ObservationIn/submit_job_observations/DB/evaluation/filters;
  separate `rotation_pattern` (rotation/FIFO/residential) distinguishes offshore, onshore
  field, rotation and residential roles without collapsing offshore to field.
- **Pagination/compact:** fixed zero-record pages caused by large coverage diagnostics
  evicting all records (search/evaluate/list/observations); useful records are packed
  first, diagnostics attach only when they fit, minimal-record fallback prevents stalled
  cursors, and `list_stored_jobs` cursors now encode the full query scope.
- **Browser tools:** `browser_extract_cards` now filters Reed account/search/category/nav
  links structurally, climbs to real card metadata containers, extracts path-based IDs on
  known boards, detects Reed/pager next controls, parses structured JSON-LD JobPosting and
  handles LinkedIn/Rigzone/Workday/generic career links; `browser_inspect_form` verified
  across Indeed, SmartRecruiters, Eploy, Workday, SuccessFactors and Ashby; `browser_set`
  supports custom combobox options plus radio/checkbox values.
- **Skill/instructions/release:** compact 14-step Skill v0.5.4 with ATS playbooks and
  explicit tool-call/schema-error recovery guidance (direct object arguments; no wrapper
  priming); Agent Workspace pins/lock/docs updated. 241 pytest tests pass on Windows and
  WSL; saved-real-data production acceptance covers Geology/Geotechnical, Data/Software
  and International Offshore/Oil & Gas/MWD/LWD with zero service rows, zero duplicates
  and 100% reference Hard Block/category agreement (live search remains pending owner
  permission).

## [0.5.3] - 2026-12-25

### Added
- **`browser_inspect_form` MCP tool** — single-call light DOM + nested open `shadowRoot` +
  accessible iframe form inspection: inputs/textareas/selects/custom comboboxes/radios/
  checkboxes/file inputs/dropzones/buttons and inline validation errors, native/custom
  options (label/value/selected/disabled), frame/shadow-aware actionable locators (`ref` usable
  with `browser_set`/`browser_click`/`browser_upload`, stable selector, shadow_path, frame),
  `state_token`/`since_state_token` stale-state detection, `field_ref`/`frame_url`/
  `shadow_host` targeted reinspection, bounded <=8 KB output with explicit control/option
  truncation, inaccessible-frame and closed-shadow-root reporting, hidden/password/token
  redaction.
- **`browser_extract_cards` MCP tool** — single-call deduplicated job listing cards from light
  DOM + nested open `shadowRoot` containers (title/company/location/absolute canonical href/
  snippet/posted date, advertised salary `{raw,currency,period}`, Job/requisition ID, work
  mode, contract type, source/frame/shadow provenance) plus pagination next-page link/button
  with actionable ref; strong-ID/exact-canonical-link dedup only; `limit`/`offset`/
  `keyword_filter`; deterministic <=6 KB budget with continuation metadata.
- **Compact paginated job pipeline** — `search_jobs`, `evaluate_jobs`, `list_stored_jobs`,
  `submit_job_observations` default to `compact=True` concise records (id/title/company/
  location/score/verdict/status/url/<=200-char rationale) with explicit `total`/`offset`/
  `limit`/`has_more`/`next_cursor` <=6 KB pages. Preliminary vs final scores labelled via
  `score_kind`; hard blocks, unknowns, confidence and critical flags preserved; compact=False/
  include_matrix/get_job/fetch_job_description retain full details and Evidence Matrix.

### Changed
- **Browser action tools compact by default** — `browser_open`, `browser_click`, `browser_set`
  and `browser_upload` return <=3 KB summaries (URL/title, HTTP/navigation status, control and
  validation-error counts, action outcome/diff); `include_snapshot=true` or `browser_snapshot`
  returns full elements/text. Click summaries distinguish confirmed/ambiguous/unknown
  submission evidence with confirmation text/reference/URL and never infer success from a
  click; upload summaries retain verified filename/document/evidence/errors; oversized
  evidence persists under `data/browser_evidence/` behind `evidence_ref` retrievable with
  `browser_snapshot(evidence_ref=...)`.
- **Reproducible Stage 3 benchmark** — `scripts/stage3_benchmark.py` workflow vs baseline
  `v0.5.2` `a238f0e`: total tool output bytes 260,772 → 70,936 (-72.8%) and `browser_eval`
  calls 6 → 0 (-100%) on the same mock-ATS + seeded-local-pipeline workflow (full details in
  gitignored `data/stage3/benchmark_*.json`).
- **Tests/skill/release** — 225 pytest tests pass on Windows and WSL; work-researcher Skill
  updated for `browser_inspect_form`, `browser_extract_cards`, compact job pagination and
  compact browser action defaults; Agent Workspace pins/lock/skill synced.
- Version 0.5.3 across pyproject, package `__version__`, `importlib.metadata`, CLI
  (`--version`, `doctor`), MCP `get_status`, Skill and Agent Workspace pins.

## [0.5.2] - 2026-12-25

### Added
- **Evidence-based Candidate Match (`evidence_match.py`):** Requirement Evidence Matrix
  validation (verbatim job/CV/profile quotes, unsupported VERIFIED claims downgraded,
  HARD_BLOCK only for critical A, duplicate dedup, alternatives as one requirement,
  deterministic completeness reconciliation with source labels), deterministic scoring
  (B=5/C=3/D=1; 1.0/0.75/0.5/0.25/0), separate potential upper bound, independent
  confidence, low-confidence priority clarification queue, incomplete-description
  `insufficient_evidence`, and per-job cache bound to job/description/CV/profile/engine/
  semantic hashes in existing SQLite.
- **Competence profile** from the chosen CV and confirmed Permanent Profile cached in SQLite:
  commercial vs academic vs adjacent/practical vs independent/freelance vs willingness;
  in-progress degrees never counted as awarded; no equality/diversity fields used.
- **Two-stage workflow support:** Stage 1 compact filtering; Stage 2 semantic matrix
  submission for top ~15–25 per direction via `evaluate_jobs(assessments=..., include_matrix=...)`;
  final `recommendations` carry title/employer, location/work mode, salary/source,
  Candidate Match, Opportunity Value, confidence, category, chosen CV, confirmed matches,
  gaps/compensability, unknowns, ranking reason and direct URL.
- **Opportunity Value v2:** neutral unknown-salary base with cap below strategic threshold,
  separate offshore/international/rotation, travel/relocation, training/progression,
  remote/graduate and explicit benefits factors; international/offshore rotational roles no
  longer failed by daily commute limits from Blackpool; stale wrong stored work-mode metadata
  ignored for mode but conflict still surfaces a recheck gate.
- **Critical eligibility coverage:** active SC/DV clearance vs obtainable SC/DBS/BOSIET/OGUK/
  CSCS; WA/Australian licence mismatch; Singapore/country citizenship/location restrictions;
  advanced/upper-intermediate language requirements and language alternatives; strict
  Engineering degree without alternatives; flexible related/portfolio/equivalent-experience
  degree routes; seniority/architecture scope gaps for Principal/Senior data roles.
- Tests: `tests/test_v052_evidence_match.py` (16 tests covering formula, unknown denominator,
  sparse 100% cap, thresholds, Hard Block, low confidence queue, quote validation,
  alternatives, duplicates, reconciliation, cache binding, MCP summary fields and history
  preservation). Full suite 213 passed on Windows and WSL Linux.
- Local expert-reference calibration/control harness under
  `data/backups/calibration_v052/evaluate_calibration.py` (gitignored); 36 real jobs, locked
  reference and metrics under `data/backups/calibration_v052/`.

### Fixed
- **Compact paged evaluation responses:** `evaluate_jobs` no longer embeds a duplicate full
  evidence matrix in both requirement and match objects; paging compacts matrices/lists at
  levels 1–3 and guarantees at least one card fits under the 40 KB response budget instead of
  returning `returned: 0` for a large card.

### Changed
- `evaluate_jobs` accepts `assessments` and `include_matrix`; responses expose
  `priority_clarification`, `assessment_validation`, improved compact summary and matrix
  evidence; requirements gate now blocks only on critical/core requirements (desirable gaps
  lower score/confidence, not gate).
- Version 0.5.2 across pyproject, package `__version__`, `importlib.metadata`, CLI
  (`--version`, `doctor`), MCP `get_status`, Skill and Agent Workspace release pins.
- Python environment synchronized: locked `.venv/Scripts/work-researcher.exe` released by
  stopping only the Work Researcher MCP process tree; `uv sync --extra dev` now installs
  `work-researcher-mcp==0.5.2`.

## [0.5.1] - 2026-12-25

### Fixed
- **DeferredToolCall / argument compatibility:** analyzed recorded sessions
  `sess_fa29e59a-3356-4fe5-8916-5f0243c407dd` (650 tool calls, 37/37
  DeferredToolCall failures = client-side `input` passed as JSON string for
  `browser_eval`) and `session_cf6d98f891c642089a9dfd0006586ec8` (3 failures).
  Removed `DeferredToolCall` priming from server instructions, tool
  descriptions and Skill; added safe pre-validation normalization in
  `tool_args.py`/`create_server` that parses only valid JSON strings matching
  an object/array schema (scalar strings and ambiguous/invalid values remain
  strict). Added regression tests with recorded payloads and idempotency check
  (no duplicate applications on retry).
- **Application status metadata:** `update_application` now sets current
  `evidence.status`/`record_status` to the top-level status, preserves stale
  `blocker`/status fields as dated `evidence.history` events (idempotent) and
  keeps submission proofs/CV checksum. Added audited migration
  `scripts/fix_application_status_metadata.py` (backup, proof-only fixes,
  idempotent, `PRAGMA integrity_check`). Fixed Halliburton
  `app_0cc224379fa7` (submitted consistent, BLOCKED/applying moved to history)
  and SLB `app_00a0c75841d0` (remains withdrawn/not submitted); audit found no
  other top-level contradictions among 77 applications.

### Added
- **Browser efficiency:** `browser_open`/`browser_snapshot` `extract="job"`
  one-call structured job detail (title, employer, location, salary,
  description, mandatory/desirable requirements, apply_url, source_job_id);
  `browser_form(autofill=true, fill_values=...)` batch-fills mapped independent
  fields in one call with per-field verification and remaining questions;
  compact responses (`compacted`, `elements_total`, `details_hint`) under the
  client transfer limit; `state_changed`/`no_change_streak` and loop guards
  (`duplicate_prevented`, `repeated_noop_action`) with concrete next actions;
  short host-specific portal playbooks (SuccessFactors, Workday, Indeed, Reed,
  SmartRecruiters, Eploy, Ashby) loaded only when on that host; shorter
  settle wait.
- **Flexible matching and ranking:** `evaluate_jobs` now classifies
  requirements into critical/substantial/desirable/unknown, computes separate
  Candidate Match (0–100 weighted expert estimate) and Opportunity Value
  (0–100 from explicit verified salary/benefits/conditions only), reports
  match confidence/reason, matches/missing/compensable/unknown conditions,
  supports Hard Block, Excellent 95+, Strong 90–94, Strategic Opportunity
  80–89% admitted when Opportunity Value >= configurable threshold (default 85
  in `[evaluation]` or per-call constraints), Low <80 excluded from
  `recommendations`. Compensable gaps (years/industry/equipment/software/
  obtainable certificates) lower the score instead of auto-excluding.
  Unpublished salary is not inflated; incomplete descriptions get low
  confidence/capped score. `recommendations` is ranked; Strategic can outrank
  a boring higher-match role. Same agency reference with materially different
  titles/responsibilities (Ernest Gordon `BBBH28462`) stays separate with
  `related_opportunities` and both application histories; identical vacancies
  across boards still merge.
- Tests: `test_task1_tool_args.py` (5), `test_task2_browser_optimization.py`
  (3, includes same-page call/time benchmark), `test_task3_match_ranking.py`
  (6, scenario table + ranking + thresholds + dedup), `test_task4_status_metadata.py`
  (4), session fixture `tests/fixtures/session_fa29_deferred_errors.json`.
  Full suite: 197 passed on Windows and WSL Linux (same revision).

### Changed
- `evaluate_jobs` docstring and `get_status`/`list_cvs` trust metadata;
  config `[evaluation]` thresholds; Skill v0.5.1 updated for direct tool calls,
  structured browser extraction/batch autofill/loop guards, flexible match
  reporting and status metadata rules.

## [0.5.0] - 2026-12-24

### Added
- **Two canonical CVs + automatic public Google Drive sync.** `[cv_sync]`
  (profile-scoped) pins exactly two documents by fixed Drive file ID and local
  filename: Engineering Geology and Data Engineering. Each check uses
  unauthenticated direct download into memory (no OAuth, API key, token store,
  cookies, cron or background process), validates a real DOCX archive (HTML
  pages rejected), compares SHA-256 with local files, atomically replaces only
  changed/missing/corrupt files via temp file + fsync + verification, and
  reindexes only stale SQLite entries. Unchanged checksums cause zero file
  writes and zero reindexing.
- MCP-level automatic freshness check on `get_status`, `list_cvs`, a new
  `search_jobs` task (not synonyms/pagination), `evaluate_jobs`,
  `start_application` and a canonical CV `browser_upload`, TTL-guarded by
  `min_interval_seconds`; `sync_cvs` forces a manual check. Restarting the MCP
  re-checks cleanly.
- Failure safety: Drive unavailable → last verified local copy with a warning;
  missing/corrupt local CV with Drive unavailable → CV unavailable and
  applications refused (`cv_not_ready`); failed atomic update keeps the
  previous working file and blocks submission until updated.
- SQLite `cv_sync_state` (last checksum/version/status) and `cv_versions`
  (every indexed checksum with first_seen/retired timestamps). Active `cvs`
  rows gain `is_active`/`archived_at`; history-referenced old CV rows are
  archived instead of deleted, and archived CVs cannot be listed/selected/
  searched/uploaded for new applications.
- Application records now store `actual_cv_sha256` and `actual_cv_version`
  (Drive `Last-Modified` when available) alongside `actual_cv_id` and
  `actual_cv_filename`; `start_application` plan exposes CV checksum/version/
  Drive ID. `list_applications` returns the new fields.
- Two search tracks: Engineering Geology CV for Engineering Geology,
  Geotechnical Engineering, Geo-Environmental Engineering, Ground Investigation,
  Environmental Geoscience, Geophysics and adjacent roles; Data Engineering CV
  for Data Engineering, Software Engineering, Data Analytics, Geospatial Data
  Engineering, GIS, Backend Development, Database Engineering, Data & Systems
  Engineering, Automation and adjacent IT roles. CV selection matches role
  track first, then real CV text; general requests without a direction use
  both tracks with separate `search_id`s.
- `scripts/consolidate_cvs.py` (dry-run by default, `--apply`) performs the
  one-time backup outside `CV_collection/`, cleanup, two-CV sync, reindex and
  history/checksum verification. New CLI command `work-researcher sync-cvs`;
  `doctor` reports active CVs and sync state.

### Tests
- `tests/test_cv_drive_sync.py` (42 tests): initial sync, unchanged repeat
  (0 writes/0 reindex), one/both CV changed, deleted/corrupt local repair,
  stale index repair without file rewrite, Drive unavailable verified fallback
  and untracked local refusal, HTTP/HTML/download errors, failed atomic replace
  preserves previous file, MCP restart, TTL guard, same-MCP new-task change
  detection (get_status without waiting for TTL), Windows<->Linux cv_dir move
  preserving CV IDs without duplicates, two-track selection (including
  adjacent roles), exactly-two active CVs, archived CV refusal and application
  history/checksum preservation, recorded CV checksum/version.
- Full suite 179 passed on Windows and WSL Linux (same revision).

## [0.4.0] - 2026-12-24

### Added
- Permanent Applicant Profile stored only in the local, gitignored
  `<profile data_dir>/applicant_profile.json`: four sections (`permanent_facts`,
  `standing_preferences`, `employer_specific`, `application_specific`), per-answer
  `source` and `confirmed_at`, partial updates through existing
  `manage_profiles(action="profile_get" | "profile_update")`, latest confirmation wins,
  and strict per-candidate data-directory isolation. Derived UK residence duration is
  calculated relative to the current date; relocation is conditional on employer
  assistance; salary expectations are application-specific and ask the user.
- `browser_form(employer=..., job_source=...)` returns semantic `profile_suggestions`
  (resolved value/form option with condition, or `ask_user`/`unknown` without inventing)
  and `profile_questions`; employer-specific answers (e.g. AECOM) never transfer to
  another employer. `start_application` loads the profile only at application stage and
  leaves only truly unknown facts (primarily salary expectations) for the user.
- Local mock ATS forms for Indeed Smart Apply, SmartRecruiters, Eploy, Workday and
  SAP SuccessFactors, plus `tests/test_permanent_applicant_profile.py` covering negations,
  conditional relocation/travel, education status, check willingness vs current
  clearance, persistence across restart, profile isolation and source/date precedence.

### Tests
- Full isolated suite 137 passed on Windows and WSL Linux.

## [0.3.6] - 2026-12-24

### Fixed
- Salary-source detection recognizes the `Est.` abbreviation (e.g. `(Glassdoor Est.)`)
  as `aggregator_estimate` in observation import, persistence and evaluation, so
  aggregator estimates never count as advertised salary or satisfy field thresholds.
- A placeholder `salary_raw` (e.g. `Pay not provided`) is upgraded by a later real
  advertised salary even when legacy numeric `salary_min/max` already existed, while
  estimates still never overwrite a real advertised range.
- Duplicate `job_id` values in a search snapshot/delta order are deduplicated per page,
  so one vacancy cannot appear twice in a search response page.
- Short workflow skill clarifies reporting exact tool counts (`stored`/`invalid`) and
  only counted manual exclusions.

### Tests
- Added `tests/test_stage2_card05_remediation.py` covering all three code fixes.
- Full isolated Windows + WSL Linux suites remain green on the final revision.

## [0.3.5] - 2026-12-24

### Added
- Byte-bounded compact JSON responses (`resultBudget`, `detailsAvailable`) for
  `search_jobs` and `evaluate_jobs` with snapshot-backed `next_cursor` pagination;
  synonym delta results (`results_scope="new_in_query"`) and evaluation cards paged
  without re-evaluating; full data remains local in SQLite.
- Generic browser job extraction `browser_open(..., extract="jobs")` /
  `browser_snapshot(extract="jobs")` (JSON-LD JobPosting + universal DOM cards, 16 fields
  per record, honest empty result) and verified Smart Apply upload confirmation
  (`upload.confirmed`, converted preview/new document checks, duplicate prevention,
  pending/unknown/rejected statuses). Browser-pass coverage (`empty`/`partial`) is
  recorded honestly; `skipped_by_domain` no longer cached across synonyms.
- Stage 2 card 02 identity/field hardening: conservative company matching (generic
  "Consulting/Solutions" tokens no longer match), junior/trainee seniority and location
  conflicts, conflict checks for already-linked URLs, field-preserving upsert (advertised
  salary never replaced by estimate, observed `work_mode` preserved, future `observed_at`
  ignored, server `received_at`), canonical observation aliases (`location`, `salary`,
  `text`, `workMode`, `external_id`) with unknown-field validation, shorthand salary
  parsing (`£34–39k`), unified application-history status across tools, and auditable
  migration `scripts/migrate_stage2_card02.py` (dry-run copy, backup, transaction,
  restore/rollback) that separated mis-merged IGE/Hardgate and AECOM records, merged the
  Tetra Tech duplicate and restored dropped Groundsolve/IGE fields without altering any
  application.
- Stage 2 card 03 evaluation boundaries: `constraints` layers (`mandatory`, `preferences`,
  `defaults`), no automatic 25/50-mile or 3-month-start limits, far hybrid with explicit
  1–2 office days accepted, boundary salary ranges straddling a threshold become
  `unknown`, aggregator estimates never prove match/fail, paid expenses checked separately,
  permanent field travel vs possible visits, mandatory vs desirable requirements compared
  with the actual CV, `data_conflict` recheck gate with preserved `previous_basis`,
  deterministic ranking by verified fit → advertised income → travel, and unique job_id
  counts across duplicate requests. Short workflow skill updated accordingly.

### Fixed
- Result truncation at ZCode's 50 KB rendered output limit removed for search and
  evaluation responses (measured wire JSON under 40 KB; zero truncations).
- Mis-merged vacancies from fuzzy company matching and legacy polluted URLs no longer
  occur; conflicting cards cannot overwrite descriptions/derived fields.
- Missing observation location/salary/work_mode and future `observed_at` data loss fixed.

## [0.3.4] - 2026-12-23

### Fixed
- The new `selftest` regression test now runs in a subprocess with an isolated temporary `WORK_RESEARCHER_CONFIG`, so running `pytest` can never write to the production database/CV index. Production DB fingerprint remained identical before/after the full 113-test run.

## [0.3.3] - 2026-12-23

### Fixed
- Linux portability of two tests: candidate-profile isolation now checks path parts instead of Windows backslashes, and stale browser cleanup covers both Windows and POSIX branches. Full 113-test suite (including mock ATS browser tests with Playwright Chromium) and `selftest` pass in isolated WSL Linux. Supersedes the immutable v0.3.2 tag (v0.3.2 added the selftest confirmation fix).

## [0.3.2] - 2026-12-23

### Fixed
- `work-researcher selftest` failed `apply_guard` after the v0.3.1 explicit-permission guard: the smoke test now calls `start_application(..., user_confirmed=True)`. Added a regression test (113 tests total). Supersedes the v0.3.1 tag, which remains immutable on the private remote.

## [0.3.1] - 2026-12-23

### Added
- Strict `evaluate_jobs` hard gates (`verified_match` / `verified_fail` / `unknown` with reason, source URL, check date and facts) and three final groups: `suitable_now` (only when all gates are verified match), `needs_clarification` with concrete questions, `excluded`.
- CV pinning per `search_id`: `cv_id`, `role_domain` and `cv_pinning`; synonym searches keep the pin, conflicting CV/domain is refused (`cv_pin_conflict` / `domain_pin_conflict`), adjacent roles start a new `search_id`.
- Provider coverage per search (`source_coverage`, `coverage_summary`, `unique_jobs_by_channel`): statuses `ok`/`empty`/`partial`/`browser_required`/`blocked`/`not_configured`/`skipped_by_domain`/`error`, method, browser fallback, reuse of known blocked/not-configured/browser-required sources across synonyms.
- Byte-bounded pagination (`next_cursor` / `next_offset`, `has_more`, `total`, `returned`, `truncated`) for search results, stored jobs and applications.
- Verified cross-board application identities (`application_identities`) and migration script `scripts/migrate_v031_identities.py` with dry-run, backup, apply and rollback.
- Safe submission validation: explicit `user_confirmed`, positive/negative/ambiguous confirmation classification, employer/title/requisition/actual-CV matching, `pending_verification` for unknown results, idempotent replay, refusal of foreign or mismatched confirmations.
- Browser bridge improvements: stable `data-wr-n` refs across frames without reuse, iframe/popup support, targeted `browser_wait` state waits, `browser_upload` accepting one concrete file inside profile `cv_dir`/`data_dir` with `upload.confirmed`, filename/size and sha256 verification.
- `WORKFLOW.md` with one compact workflow diagram, invariants, lessons learned and verification map.
- `h2` dependency for HTTP/2 providers with graceful HTTP/1.1 fallback.

### Fixed
- `geoscience`/`geology` CV selection no longer picks the Data Analytics CV; role purpose/filename/domain dominate over incidental full-text keyword coverage; cover letters, statements and other non-CV documents are excluded from CV selection.
- Earthworks provider HTTP/2 failure (`h2` missing), site WAF UA handling and graceful fallback; GOV.UK Work Hub search URL moved to `/jobs/search?keywords=...&locationId=&location=...`.
- Requirements matching for BSc/MSc/Hons, degree levels, short synonyms and subject groups; false matches across unrelated domains.
- Work-mode/office-days parsing and field-travel salary rules (`> £35,000` strictly, expenses where requested; estimates never prove advertised salary).
- Historical applications on a different board/agency row are discoverable through evidence-backed identities without title-only inference.

### Changed
- `start_application` requires `user_confirmed=true`; without it returns `needs_user_permission` and creates no row.
- `record_application(status="submitted")` validates the confirmation and actual CV identity before writing `submitted_at`; ambiguous results become `pending_verification`, negative portal results become `failed`.
- `fetch_job_description` uses per-item timeout isolation (12s/24s budgets), returns partial results plus `remaining_job_ids`/`retryable_job_ids` and structured errors instead of aborting a batch.
- Server instructions shortened to 2726 characters while retaining the workflow and `DeferredToolCall` JSON-object contract.
- Default search/store application responses fit under the 50KB rendered output limit; full data remains paged.

### Tests
- 112 tests pass, including v0.3.0 regressions and new v0.3.1 suites for identity/history, bounded MCP responses, provider coverage, evaluation fixtures, mock ATS browser scenarios, submission integrity, resume after a new server connection, and real stdio.

## [0.3.0] - earlier

- Unified canonical job identity and dedup across boards, CV `doc_type` classification, staged search/apply pipeline, provider fixes, cross-platform browser support and candidate profiles.
