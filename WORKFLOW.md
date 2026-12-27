# Workflow and lessons learned (stabilization v0.5.15)

## v0.5.15 Job Review publication (standard final stage)

1. Finish search + `evaluate_jobs(..., completion_check=True)` until `status="complete"` (queue 0, findings accounted, explicit full-search/coverage status).
2. `publish_job_report(action="prepare", search_ids=[...exact IDs...], top_n=10, constraints=...)` — both CV tracks in ONE call for general requests; unified Russian ranking/dedup; saves draft/reserve/exclusions/boundary/coverage.
3. `publish_job_report(action="get", draft_id=..., job_ids=[...], include_descriptions=true, include_matrix=true)` — paginate full descriptions + complete Evidence Matrix references; never SQL/Bash.
4. `publish_job_report(action="update", draft_id=..., updates=[...])` — per-job Russian `summary_ru`, `why_ru`, `check_ru`, complete `requirements` (`required/preferred/unspecified`, coverage) and source-referenced clarifications; validate errors and retry.
5. `publish_job_report(action="publish", draft_id=...)` — one saved-body HTTPS POST, returns verified private URL; reply in 2–4 Russian lines with ONE link. Failure stays local; never invent a URL. If owner explicitly says not to publish, skip prepare/publish.
6. Explain №N from the saved report numbering via `action="get"` (`report_id`/`rank`/`job_ids`), quoting saved published cards; no chat tables/card dumps. Never submit applications.

## v0.5.14 ranking/selection path (mandatory)

1. Search all pages/sources as before; search and browser records remain PRELIMINARY.
2. `evaluate_jobs(search_id, completion_check=True)` exposes the full preliminary decision registry and the deep-review queue (20–35 unique). Page `promising_boundary_queue` via `queue_offset/next_offset` until `has_more=false`, including the last five.
3. Fetch full descriptions (`fetch_job_description`/`get_job`) and submit a verbatim-quoted semantic Requirement Evidence Matrix for finalists/contested candidates. Partial/stub descriptions = preliminary range/insufficient_evidence + missing-description action, never a fake numeric CM or top slot.
4. Re-run `evaluate_jobs(..., completion_check=True, constraints=...)`; `owner_shortlist` is the primary 5–10 best unique answer. It is independent of legacy `recommended`/old thresholds; score = 55% CM + 35% confirmed OV + ≤10 justified additional potential. Identical publications collapse to one strongest primary; independent roles stay separate.
5. Recheck the top boundary; record exact missing fact/next step. Report compact Russian owner table + coverage summary + separate detailed registry; never apply.

Key rules: exact-unrounded CM bands 90/80/70/60; coverage B=5/C=3/D=1, 100/85/60/40/0, employer-trained 85–90%; OV weights 25/25/25/10/10/5; unknown salary/conditions no bonus or penalty; aggregator estimate never confirms base pay; field salary strict >£35,000 + paid travel; legacy thresholds/old multipliers do not drive owner ranking. All numbers live in `selection.py`.

One compact path from a request to a verified, honest answer:

```
get_status / manage_profiles list
  → list_cvs() + list_cvs(cv_id, include_text=true)   (read the chosen CV once)
  → search_jobs(query, cv_id, role_domain, context_window=1000000) → ONE search_id
      ├─ compact pages (<=6 KB) via next_cursor/next_offset; compact=false only for detail
      └─ browser pass: browser_extract_cards for job listings, browser_inspect_form for
         forms (light + open Shadow DOM + iframes), compact browser_open/set/upload/click,
         include_snapshot=true only when full DOM/text is needed; submit_job_observations
  → list_stored_jobs(search_id) / get_job (no SQL, no Bash on the DB)
  → fetch_job_description(search_id, job_ids=[2–3])  (24s budget; retry failed only;
     paced protected sources: ONE job per call, stop on challenge)
  → evaluate_jobs(search_id, job_ids, constraints=<current request>)
      → compact final Candidate Match pages (<=6 KB); include_matrix/compact=false for full matrix
      → hard gates verified_match / verified_fail / unknown + source URL + date
      → groups: suitable_now (ALL verified_match) | needs_clarification | excluded
  → publish_job_report prepare → get full descriptions/matrix → update Russian
     summary/why/check/requirements → publish → 2–4 lines + one report URL
  → search-only stops here; no application, letter or profile change
```

## Invariants moved into the MCP (not model memory)

- **Stage 3 context efficiency (v0.5.3):** `browser_open`/`browser_click`/`browser_set`/
  `browser_upload` default to compact <=3 KB summaries with `include_snapshot=true` opt-in;
  upload/confirmation evidence survives the cap (or persists behind `evidence_ref`), and a
  click never implies successful submission without explicit confirmation text/reference/URL.
  `browser_inspect_form` returns bounded form controls/options/errors across light DOM,
  nested open shadowRoot and accessible iframes with `ref`/selector/shadow_path/frame locators
  and `state_token` stale detection; `browser_extract_cards` extracts deduplicated job cards +
  pagination next control in one call (<=6 KB with continuation). `search_jobs`,
  `evaluate_jobs`, `list_stored_jobs` and `submit_job_observations` default to compact <=6 KB
  pages with `total`/`offset`/`limit`/`has_more` metadata; preliminary vs final scores are
  labelled via `score_kind`, critical flags/Evidence Matrix stay in storage and full detail is
  available via `compact=false`, `include_matrix=true`, `get_job`, `fetch_job_description`.
- **Evidence-based Candidate Match (v0.5.2):** the agent does semantic requirement
  extraction/matching for top candidates and submits `assessments` to `evaluate_jobs`; MCP
  validates every quote, reconciles omitted critical/core requirements, deduplicates and
  computes B=5/C=3/D=1 weighted score with multipliers 1.0/0.75/0.5/0.25/0, UNKNOWN in the
  denominator, separate `potential_match`, independent confidence (unknown critical → low
  confidence/priority queue), separate Hard Block gate and insufficient_evidence for
  incomplete descriptions. Cache is bound to job/description/CV/profile/engine/semantic hashes;
  criteria changes reuse matrix but recompute opportunity/gates; each search rechecks live
  status/history.
- **Argument compatibility (v0.5.1):** MCP normalizes JSON-string objects/arrays
  before validation only when the declared schema expects that type and the
  parsed shape matches; scalar strings are never guessed and invalid values
  fail closed. Instructions tool descriptions avoid `DeferredToolCall` priming
  and direct the model to call tools by name with JSON objects/arrays.
- **Browser efficiency (v0.5.1):** `extract="job"` returns one-call structured job
  details + requirements; `browser_form(autofill=true)` batch-fills verified
  profile answers in one call and leaves only ask_user/unknown/cv_upload/dynamic
  fields; responses carry `compacted` metadata under the client limit; repeated
  identical no-op actions are stopped with `loop_guard`/`repeated_noop_action`;
  short portal playbooks are returned only on the matching host.
- **Flexible match (v0.5.1):** `evaluate_jobs` classifies critical/substantial/
  desirable/unknown requirements, estimates Candidate Match and Opportunity
  Value separately (confidence shown; no false precision), excludes Hard Blocks,
  admits 90%+ and Strategic Opportunities (80–89% + opportunity threshold,
  default 85), drops low matches from `recommendations`, and keeps related
  same-reference/different-role postings separate.
- **Consistent status metadata (v0.5.1):** status updates rewrite current
  `evidence.status`/`record_status`, move stale blocker/status values into dated
  `evidence.history`, preserve submission proofs/CV checksum and never
  auto-fix unproven records.
- **Two canonical CVs + automatic sync (v0.5.0):** `list_cvs()` exposes exactly two
  active CVs — Engineering Geology and Data Engineering. The MCP checks both public
  Google Drive file IDs at task start (`get_status`, `list_cvs`, new `search_jobs`,
  `evaluate_jobs`) and at a new application stage (`start_application`, CV
  `browser_upload`), TTL-guarded inside one task. It downloads into memory, rejects
  HTML/corrupt downloads, compares SHA-256, writes changed/missing/corrupt files via a
  verified temp file + atomic replace and reindexes only stale SQLite entries. Drive
  outage → last verified local copy + warning; missing/corrupt local CV + Drive outage
  → CV unavailable and applications refused. Superseded checksums are kept in
  `cv_versions`; application history stays intact and old CV rows are archived
  (`is_active=0`), never selectable for new searches/applications/uploads.
- **Two search directions:** `engineering_geology` CV covers Engineering/Geotechnical/
  Geo-Environmental/Environmental Geoscience/Geophysics/Ground Investigation and adjacent
  geology/engineering roles; `data_engineering` CV covers Data/Software Engineering,
  Data Analytics, Geospatial/GIS, Backend, Database, Data & Systems, Automation/IT.
  A general request without a direction runs BOTH tracks with separate `search_id`s;
  selection matches the role track first, then actual CV text skills (never invented).
- **Pinned CV/domain:** `search_id` stores `cv_pinning` (`cv_id`, `filename`, `purpose`,
  `role_domain`). Synonyms reuse it; conflicting `cv_id`/`role_domain` returns
  `cv_pin_conflict`/`domain_pin_conflict`; another role uses a NEW `search_id`.
- **Provider coverage:** one `search_id` records every source's status
  (`ok`/`empty`/`partial`/`browser_required`/`blocked`/`not_configured`/`skipped_by_domain`/
  `error`), reason, method and query coverage; known blocked/not-configured/browser-required
  sources are reused instead of re-requested on each synonym. Browser observations join the
  same run with canonical job IDs, `observed_at` and `discovered_via`.
- **Strict selection:** `evaluate_jobs` recomputes facts from the fetched/live text (not
  stale cached fields), marks advertised vs aggregator-estimate salary, validates field
  travel (`> £35k` strictly + paid expenses when requested), office days/commute, start
  dates, prior history; unknown is never promoted to match or fail.
- **Safe application:** `check_applied(job_ids=[…])` → `start_application(..., user_confirmed=true)`
  (without permission: zero rows) → one consolidated question list for missing facts →
  draft CV swap keeps the same application_id → `record_application(status='submitted')`
  requires explicit permission, unambiguous positive `confirmation_text`, matching
  `confirmed_employer`/`confirmed_job_title`/`confirmed_requisition_id`, and the real
  `actual_cv_id`/`actual_cv_filename`. Unknown/ambiguous result → `pending_verification`
  (never submit, never resubmit); repeats are idempotent; foreign/mismatched confirmations
  are refused.
- **Learned form answers (v0.5.12):** when `browser_form` returns `profile_questions` or
  `ask_user`/`unknown` fields, ask the user in one message. After the user answers, fill
  them with `browser_form(employer=..., job_source=..., fill_values={...},
  remember_answers=true)`; the MCP fills the fields and saves each user-confirmed answer
  to the local candidate profile `learned_answers` (`source=user-confirmed`,
  `confirmed_at`). Identical normalized questions resolve automatically next time
  (`source=learned-answer`) and are not asked again. Only previously unresolved fields
  are learned; canonical profile facts are never overwritten; employer-specific/consent/
  reference answers are scoped to that employer and skipped without employer context;
  generic/ambiguous labels and file uploads are skipped; latest confirmation wins.
- **Totaljobs & bounded native-Edge CAPTCHA (v0.5.11):** Totaljobs opens the canonical
  localized URL `https://www.totaljobs.com/jobs/<query>/in-<place>` (legacy hyphen URLs are
  normalized, `radius` dropped), extracts real `article[data-at="job-item"]` cards + `next_url`
  and fetches full JDs from `[data-at="job-ad-content"]`. On Indeed `challenge_required`,
  Playwright releases its profile and the MCP launches a normal non-Playwright Edge window;
  the main agent (only) uses `computer-use:computer-use` with `max_attempts=10` and
  `verify_timeout_s=35`: click `Verify you are human` with a fresh index, poll/wait after each
  click (`Additional Verification Required` is often transitional), close native Edge
  gracefully to flush `cf_clearance`, then call `browser_open(url, captcha_verified=true)` once
  and continue. Never exceed 10 consecutive attempts; no stealth/proxy/fingerprint/third-party
  solvers; MCP never auto-retries.
- **Network retry & Indeed handoff (v0.5.10):** paced sources retry once after pacing on
  transient network errors (`ERR_HTTP2_PROTOCOL_ERROR`, connection reset/timeout; challenge/403/429
  never retried) and propagate `computer_use_required`/`computer_use`; on retry exhaustion record
  `error`, not `blocked`.
- **Glassdoor/CV-Library extraction (v0.5.9):** Glassdoor friendly search URLs with
  `sc.location` resolve to the canonical SERP URL; cards include `source_page_url` and
  `source_job_id` (`jl`), and full JDs are fetched from the SERP `?jl=` detail pane (never
  direct `/job-listing/`, which remains Cloudflare 403). CV-Library uses direct SEO URLs
  `/<query>-jobs-in-<place>?distance=<radius>`, extracts company/location/work_mode/salary/
  contract/snippet + `pagination.next_url`, and reads full `JobView_jobDescription` from
  HTTP 200 detail pages. Relative ages (`30d+`) are accepted; `source_page_url` persists in
  job extras and is auto-filled from the active Glassdoor SERP tab.
- **Paced anti-bot browser (v0.5.8):** anti-bot protected sources (Indeed, Totaljobs,
  Glassdoor, CV-Library, LinkedIn + configured/learned blocked hosts) always use the
  real headed Edge profile with engine pacing (1-2s action delay, 2-4s navigation delay,
  max 3 consecutive navigations then 10-20s cooldown); official ATS/API pages are not
  slowed. Challenge/403/429/Cloudflare/Akamai returns `status="challenge_required"` with
  `user_action_required=true`, `auto_retry=false`, `manual_review_url`, stops that source,
  preserves already fetched data and never reopens automatically. `fetch_job_description`
  keeps fast ATS jobs batched but includes at most one protected job per call and returns
  `challenge_required_job_ids`/`pending_challenge_job_ids`/`manual_review_urls`; manual
  verification in visible Edge (confirm via `browser_snapshot`/`browser_wait`) is required
  before any one-time retry, otherwise use manual review/direct link and honest status.
- **Browser bridge:** `browser_upload` accepts one concrete file inside the profile
  `cv_dir`/`data_dir` (hidden input, chooser, iframe and popup supported), verifies
  filename+size and returns `upload.confirmed`/`sha256`; refs are stable per DOM node and
  never reused after navigation/re-render; `browser_wait` supports state waits
  (`text`/`text_gone`/`selector`/`url_contains`).

## Lessons learned (Stage 1 audit)

- ZCode `DeferredToolCall` failed 24 times because `input` was a JSON string, not an
  object (client-side schema validation before the MCP). Pass a JSON object; never invent
  `DeferredCall`/`DeferredTurn`.
- Heavy tool responses were truncated at 50 KB. Default pages are now byte-bounded
  (< 28 KB compact / < 50 KB rendered) with `total/returned/offset/has_more/next_cursor`
  and full data reachable by pages; 240-char excerpts are explicitly not full JDs.
- Missing `h2` broke Earthworks; beyond the dependency, the site's WAF drops Chrome/131 and
  non-browser UAs (Firefox 128 works over HTTP/2 and HTTP/1.1 fallback).
- GOV.UK Work Hub moved search results to `/jobs/search?keywords=…&locationId=&location=…`;
  the old `/jobs?keywords=…` lands on the homepage with zero cards.
- `geoscience` previously picked the Data Analytics CV because full-text keyword coverage
  outweighed role purpose; role-domain + filename/purpose now dominates and every search
  pins its CV.
- Salary estimates never prove an advertised floor; strict `> £35,000` fails at exactly
  £35,000; unknown location/office-days go to clarification, not suitable.
- Repeated browser uploads and stale refs came from re-rendered DOM/new tabs and arbitrary
  retries; stable refs, frame-aware snapshots and `upload.confirmed` fix the flow without
  Bash/Base64/credential workarounds.
- "Submitted" must never be written from an ambiguous portal response; keep
  `pending_verification`, verify, then update the same row idempotently.

## Stabilization additions (v0.5.13)

- Never edit `config.toml` destructively; the automatic last-good guard restores a truncated config
  and test runs are confined to disposable paths.
- Findings are captured before import and reconciled on resume; recover a lost internal `job_id`
  via external ID/canonical URL, keep unresolved cases explicit, and never move `submitted`
  history by similar title/company alone.
- Candidate Match uses owner-confirmed conditions (including night-shift refusal), quote-to-skill
  validation, degree-route alternatives and day-to-day duty evidence for Opportunity Value.
- Interdisciplinary vacancy: evaluate once under the pinned `search_id`/CV, then separately with
  the other active CV via `evaluate_jobs(job_ids=[...], cv_id=... )` WITHOUT `search_id`; label
  both by CV and never merge evidence or change the search pin.
- For protected pagination, preserve query/location/filters; one bounded transient retry may drop
  only stale `ak_bmsc` (auth cookies preserved). Reed continues past an agency-heavy first page and
  reports `stop_reason`; never weaken the agency filter.
- `evaluate_jobs(completion_check=True)` hashes the same merged owner-profile applicant as
  `evaluate_jobs`; do not treat a shortlist as stale when only config-vs-profile values differ.
- Explicit field duties (soil/rock logging, in-situ testing, ground-investigation supervision)
  establish permanent field travel even without the phrase "field-based"; apply field salary and
  paid-expenses gates to those roles, and recognise plain `daily expenses` package lines.

## Verification map

- `tests/test_v031_*` — identity/history, bounded responses, provider coverage,
  evaluation fixtures, mock ATS browser scenarios, submission integrity, MCP stdio.
- `tests/test_stage3_card0*.py` — compact browser action budgets/evidence, compact paginated
  job pipeline parity, `browser_inspect_form` (light/shadow/iframe/dynamic/stale/secrets),
  `browser_extract_cards` (dedup/metadata/pagination/byte caps).
- `scripts/stage3_benchmark.py` — reproducible baseline v0.5.2 vs Stage 3 mock-ATS workflow
  byte/eval-count benchmark (results kept under gitignored `data/stage3/`).
- `scripts/migrate_v031_identities.py` — audited migration with backup/rollback.
- Local reports/metrics live outside Git in `stage1/evidence` (no personal data in Git).
