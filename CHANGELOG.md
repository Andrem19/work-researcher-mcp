# Changelog

All notable changes to Work Researcher MCP are documented here.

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
