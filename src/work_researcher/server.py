"""MCP server wiring: search, CVs, applications and the embedded browser.

Tool surface (35 tools, prefix-grouped, backward-compatible):
  profile    manage_profiles
  search     get_status, search_jobs, get_job, list_stored_jobs,
             fetch_job_description, submit_job_observations, evaluate_jobs, manage_blocklist
  report     publish_job_report
  cv         list_cvs, sync_cvs
  apply      start_application, record_application, list_applications,
             check_applied, check_statement, record_sift_feedback,
             make_cover_letter
  browser    browser_login, browser_open, browser_snapshot, browser_inspect_form,
             browser_extract_cards, browser_form, browser_click, browser_set,
             browser_type, browser_upload, browser_press, browser_wait,
             browser_screenshot, browser_eval, browser_tabs, browser_close

Stdio transport; logs go to stderr only (stdout carries the protocol).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import sys
import time
from datetime import UTC, datetime
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent

from . import __version__, dedup
from . import applicant_profile as profile_mod
from . import persistence as db
from . import statement as statement_mod
from . import tracker as tracker_mod
from .browser import (
    glassdoor_base_serp_url,
    glassdoor_select_job_url,
    is_glassdoor_serp_url,
    pacing_config,
)
from .config import Settings, ensure_dirs, load_settings, set_active_profile
from .domain import JobCard, SearchParams
from .providers import BROWSER_ONLY_NOTES, run_search
from . import selection as selection_mod
from .ranking import score_job
from .evaluation import clean_description
from .evidence_match import ENGINE_VERSION as MATCH_ENGINE_VERSION
from .textutils import now_iso

INSTRUCTIONS = (
    f"Work Researcher MCP v{__version__} (35 tools): UK job search, strict screening, Job Review reports, safe applications.\n"
    "CVS: exactly two active canonical CVs sync automatically from public Google Drive before a new task "
    "and before a new application stage (list_cvs shows both; Engineering Geology track vs Data Engineering "
    "track; general requests cover BOTH tracks with separate search_ids). Never edit/copy CVs or use "
    "archived CVs from history; if Drive is unavailable use the verified local copy and report the warning.\n"
    "LOOP: (1) get_status/manage_profiles list + list_cvs(cv_id=include_text=true) -> confirm active "
    "profile and exact CV; pin via search_jobs(cv_id=..., role_domain=engineering_geology|data_engineering) "
    "on one search_id; synonyms "
    "keep the pin, a different role starts a NEW search_id; current user constraints override config "
    "defaults. (2) Run synonym queries with the same search_id + context_window=1000000, page via "
    "next_cursor; then browser pass with THIS server's browser_* tools only for applicable browser/blocked "
    "sources (Indeed, GOV.UK Work Hub /jobs/search?keywords=..., Totaljobs browser-first, CV-Library, "
    "Glassdoor UK, LinkedIn manual) and submit_job_observations(search_id=...) BEFORE reporting. "
    "(3) Use get_job/list_stored_jobs (never Bash/SQL on the DB) -> fetch_job_description(search_id=..., "
    "job_ids=2-3) -> evaluate_jobs(search_id=..., constraints=...) for verified_match/verified_fail/unknown "
    "hard gates and 3 groups: suitable_now only if ALL gates verified_match; unknown -> needs_clarification "
    "with a concrete question; estimates never prove advertised salary. "
    "(4) Complete search -> standard final stage V0.5.15: publish one private Job Review report with publish_job_report and answer in Russian with 2–4 lines and ONE report link (old long chat tables are superseded; search-only requests end WITHOUT applying).\n"
        "V0.5.15 JOB REVIEW REPORT PUBLICATION (MANDATORY standard step for every ordinary job search unless the owner explicitly says not to publish): "
        "(1) Finish the search and completion_check (queue 0, findings accounted, full_search_status/coverage exposed). Then call publish_job_report(action='prepare', search_ids=[...exact IDs of this task...], top_n=10, constraints=<owner task constraints>) — combined tracks go into the SAME prepare call as one unified Russian ranked report; never mix constraint contexts and never invent search IDs. Save draft_id and numbering. "
        "(2) Send the draft data accurately to the model only via publish_job_report(action='get', draft_id=..., job_ids=[...], include_descriptions=true, include_matrix=true) (paginate; full description + full Evidence Matrix are preserved). Never Bash/SQL on the DB. "
        "(3) For EVERY final card write enrichment via publish_job_report(action='update', draft_id=..., updates=[{job_id, summary_ru, why_ru, check_ru, requirements}, ...]) in batches: summary_ru = 2–4 Russian sentences about duties from the FULL description; why_ru = 1–2 concrete factual reasons (no template percentages); check_ru starts «Сначала уточнить» if must_confirm/possible repeat/direct-employer unknown; requirements = {coverage complete|partial|unknown, required[], preferred[], unspecified[]} built from the COMPLETE description and full requirements_reference matrix (every available requirement, preserving tech names, numbers, negations, alternatives as one requirement; required/preferred/unspecified judged by meaning, not matrix categories A/B/C/D). Use clarifications only with verifiable local source_ref. The model may never alter facts, ranks, numeric CM/OV, source URL, report ID, destination URL or auth. "
        "(4) Call publish_job_report(action='publish', draft_id=...). It builds schema v1.0 JSON, saves the exact request snapshot, performs one POST with the dedicated write-only key, supports 201 new / 200 identical repeat, bounded retries on timeout/429/5xx with the SAME body and external_report_id, and returns a safe structured error without any link on failure (fix validation/auth or retry; never invent a URL). Never print or request the publish key; never use the owner password; never send applications, emails, CVs or forms. "
        "(5) Final chat answer on success: 2–4 short Russian lines with the ONE actual returned URL from suggested_answer/url, the count of positions (and an honest coverage note if partial), and no duplicated card dump/table. If the owner asks for details/№N, explain using that report's saved numbering via action='get' (report_id/rank/job_ids) and cite saved published_card facts; never renumber or invent. If the owner explicitly says not to publish, skip prepare/publish and report compactly without creating a PWA report. "
        "If publish fails or returns pending_confirmation, the draft and exact request remain local; report the blocker/retry state honestly without a fabricated link.\n"
        "STAGE3 EFFICIENCY: search_jobs/evaluate_jobs/list_stored_jobs/submit_job_observations default to "
    "compact <=6 KB pages with total/offset/limit/has_more/next_cursor and preliminary vs final score_kind; "
    "page via next_cursor and use compact=false/include_matrix=true/get_job/fetch_job_description only "
    "for full detail/Evidence Matrix. For job listing pages call browser_extract_cards(limit=25, offset=0, "
    "keyword_filter=...) once before any browser_eval scraping; for forms (light + open Shadow DOM + "
    "iframes) call browser_inspect_form once (controls carry ref/selector/shadow_path/frame, options, "
    "validation errors and state_token; use field_ref/frame_url/shadow_host for targeted reinspection). "
    "browser_open/click/set/upload default to compact summaries; pass include_snapshot=true or "
    "browser_snapshot when full elements/text are needed; never infer submission success from a click alone.\n"
    "SAFETY: never read credentials/Login Data/cookies, never serve CVs via HTTP or Base64 through model/DOM; "
    "browser_upload takes ONE concrete file inside cv_dir/data_dir and must be confirmed (upload.confirmed "
    "filename/size); prefer browser_wait(text/selector/url_contains) state waits; stale ref -> fresh snapshot; "
    "CAPTCHA/2FA/manual chooser -> for Indeed follow V0.5.11 native-Edge computer-use handoff; other sources ask the user. Call work-researcher tools directly by their normal names and "
    "pass structured arguments as JSON objects/arrays (never JSON strings). State persists after compaction: reuse search_id / "
    "cv_pinning / coverage / list_stored_jobs; retry a failed operation at most once with a different approach, "
    "then report an honest blocker.\n"
        "V0.5.13 STABILIZATION (MANDATORY): protect config.toml/data/applicant_profile.json (config guard last-good; never truncate config); every page card read before/at import is durably captured and reconciled (external ID/canonical URL recovers lost internal job_id; unresolved never counted as checked; confirmed duplicate ≠ possible match; never transfer 'submitted' by similar title/company). Candidate Match: owner-confirmed conditions (e.g. night-shift refusal) override general travel/rotation CV; quotes must support the named skill; degree alternatives are evaluated per route and in-progress degrees are not awarded; desirable-section rows stay desirable; DBS used at work is not active-before-application; conflicting salary/expense claims stay unknown. Geography: exact UK postcode → outcode → admin-checked settlement; region-only/ambiguous stays unknown; straight-line distance is separate from labelled road estimate. Totaljobs page 2 must keep query+location+filters and never reread page 1; a bounded transient HTTP/2 retry may clear ONLY stale ak_bmsc cookie (preserve auth cookies), exhausted => status=error. Reed pages past an agency-dominated first page with stop_reason and never weakens the agency filter; public-sector centralized recruitment is distinguished from commercial agencies. Opportunity Value uses day-to-day duties/target-profession transition, so procurement/admin training perks cannot outrank hands-on data work. Interdisciplinary vacancy: keep original search_id pin; run a SEPARATE evaluate_jobs(job_ids=[...], cv_id=<other CV>, assessments from that CV only) WITHOUT search_id and label results per CV; never merge CV evidence or pins. "
        "V0.5.14 RANKING & SELECTION (MANDATORY; supersedes legacy 95/90/80 thresholds and old 0.75/0.5/0.25 multipliers for ranking/selection; legacy recommended/tier fields remain strict compatibility only; chat output format superseded by V0.5.15 above): "
        "(1) EVERY available unique position gets a preliminary decision: evaluated, duplicate (with primary_job_id), confirmed_exclusion, needs_review or low_priority. "
        "(2) Deep-review queue from the FULL result set is usually 20–35 unique jobs and MUST be paginated/read completely including the last five (has_more=false), never cut by arrival order/source/response size; exclude already-applied/closed/confirmed-excluded; evaluate all queue members with full JD + pinned CV. "
        "(3) Candidate Match bands use the exact UNROUNDED percentage with inclusive lower bounds: 90–100 Excellent, 80–<90 Good, 70–<80 Realistic candidate, 60–<70 Conditional, <60 usually low priority. "
        "Weights B(core)=5, C(supporting)=3, D(desirable)=1. Coverage shares: VERIFIED_MATCH=100%, TRANSFERABLE_MATCH=85%, PARTIAL_MATCH=60%, concrete LEARNABLE_GAP=40%, employer-trained=85% (90% only with recorded justification), CONFIRMED_GAP/UNKNOWN=0%. UNKNOWN stays in denominator with zero points, never invented as a gap or skill; alternatives (some or all, or equivalent, desirable, you may also have) are one requirement, not cumulative; missing licence/ticket blocks only when mandatory and unavoidable before application. CM is requirement coverage, not hiring probability. "
        "(4) Opportunity Value factors: confirmed pay 25%, career growth/mentoring/training 25%, direction/skills mix 25%, work format/schedule 10%, location/logistics 10%, benefits 5%. Keep confirmed OV, evidence-backed OV potential and data completeness/confidence separate; unknown salary/conditions get neither bonus nor penalty; aggregator salary estimates NEVER confirm base pay; base salary, bonus, training budget, benefits, travel and day rates stay separate; confirmed field roles require advertised base strictly > £35,000 and paid travel (never apply field rules to IT). "
        "(5) Each finalist/contested candidate needs a verifiable semantic Evidence Matrix on the FULL description via evaluate_jobs assessments (verbatim JD/CV quotes); rule scoring is preliminary only. Partial/stub descriptions get no final numeric CM, only preliminary range/insufficient_evidence and the missing-description next step. "
        "(6) Independent owner_shortlist is the primary answer: show 5–10 best unique opportunities by default (up to 5 if requested; fewer rather than padding). Legacy recommended=false, thresholds and low confidence MUST NOT hide a view-eligible job. Unified owner score = 55% CM + 35% confirmed OV + up to 10 justified additional potential points (never double-count confirmed OV; unknown gives no points; advertised confirmed package must not lose to an aggregator estimate). "
        "Near-ties prefer proven core-duty fit, data quality and practical conditions; result must be order-invariant for identical evidence. Distinct roles and independent vacancies from one employer stay separate; identical publications across boards share one slot with the strongest primary (prefer advertised base pay/fuller data) and preserve same_role_other_job_ids. "
        "(7) A strong vacancy with one concrete open question may rank first but is marked «Сначала уточнить», not ready to apply; no numeric CM may be provisional only when full description + confirmed OV + concrete removable question justify it, and a stub alone never takes a top slot. "
        "(8) Top-boundary recheck: inspect candidates immediately behind the top who could enter after clarifying 1–2 facts and repeat until the boundary is stable; record the exact missing fact and visible next step. "
        "(9) Detailed chat tables are SUPERSEDED by V0.5.15: for an ordinary search final answer is 2–4 lines with ONE Job Review report URL (no duplicated cards/tables in chat); only if the owner explicitly requests a chat breakdown / unpublishes the report may a compact Russian summary be shown. Detailed registry with every unique decision stays in the report/explanation; do not hide/exclude queue results or promise an application. Never send applications. "
        "(10) Before final: completion_check must expose current status, exact total, remaining queue = 0 (or explicit unavailable-proof list), all_findings_accounted; report separate focus completeness vs whole-search completeness vs site coverage. Persist rechecks/questions; numeric rules live only in selection.py. "
        "V0.5.12 LEARNED FORM ANSWERS (MANDATORY): when browser_form returns profile_questions or ask_user/unknown fields, ask the user in ONE message for the missing answers; never invent personal/legal/equal-opportunity/right-to-work/education/experience/salary answers. After the user answers, fill those fields with browser_form(employer=..., job_source=..., fill_values={...}, remember_answers=true) so the MCP fills them and persists each user-confirmed answer to the local candidate profile learned_answers (source=user-confirmed, confirmed_at). Set remember_answers=true ONLY for the user's actual answers to previously unresolved (ask_user/unknown) questions; never for invented values, already-resolved profile facts, file uploads, or employer-specific/consent/reference answers without passing employer. Future identical normalized questions resolve automatically (source=learned-answer) and are not asked again; employer-scoped learned answers are reused only for the same employer; generic/ambiguous labels are skipped. If the user corrects an existing canonical fact, use manage_profiles(action='profile_update', updates={...}, source='user-confirmed'); latest confirmation wins. "
        "V0.5.11 TOTALJOBS & BOUNDED NATIVE-EDGE CAPTCHA (MANDATORY): Totaljobs browser-first search uses canonical localized URL https://www.totaljobs.com/jobs/<query-slug>/in-<place-slug> (MCP normalizes legacy /jobs/<query>-in-<place> and drops radius); browser_extract_cards reads real DOM article[data-at='job-item'] cards (company/location/salary/timeago/snippet, numeric source_job_id, excludes company-logo/facet links and duplicates) and pagination.next_url (?siteId=4&page=2); full JD via fetch_job_description (HTTP 200, [data-at='job-ad-content']); verify search inputs show query+location, otherwise record partial honestly. Paced sources retry ONCE after pacing delay on transient network/protocol/timeout errors (ERR_HTTP2_PROTOCOL_ERROR etc; max_network_retries=1, pacing.network_retries); exhausted -> source status=error (not blocked/challenge); challenge/403/429/Cloudflare/Akamai are NEVER network-retried. Indeed challenge_required -> computer_use_required=true with computer_use{skill:computer-use:computer-use, tool:mcp__node_repl__js, main_agent_only:true, max_attempts:10 (hard cap 1-10), verify_timeout_s:35, native_edge{launched,pid,close_hint,resume_call,...}}. On Windows MCP releases the Playwright profile and opens a NORMAL non-Playwright visible Edge window on the Work Researcher persistent profile and challenged URL. Immediately switch main agent only (never a subagent) to computer-use:computer-use via mcp__node_repl__js, attach to native_edge.pid window, dismiss Restore pages / first-run prompts; never stealth/proxy/fingerprint tricks or third-party CAPTCHA solvers. Bounded loop max 10 consecutive attempts: observe screenshot+AX; real Indeed jobs page visible = success; if Turnstile checkbox 'Verify you are human' is present re-query current elements and click its fresh index (never stale index); if no checkbox reload under computer-use and count next attempt; after each click wait/poll verify_timeout_s (35s) with fresh observations because 'Additional Verification Required' is often transitional and can redirect to jobs after several seconds (do not fail immediately). On success close native Edge GRACEFULLY via native_edge.close_hint/CloseMainWindow (wait process exit so cf_clearance flushes), then call browser_open(url, captcha_verified=true) ONCE to clear the challenge block, reopen the Playwright profile and confirm the real HTTP 200 page; then continue search/extract. If Playwright still challenged resume only remaining attempts; never exceed 10 consecutive. If all 10 fail or native launch is impossible stop, record source status=challenge_required, report manual_review_url/ask user. MCP never auto-retries CAPTCHA. Other challenge sources ask the user. "
    "V0.5.9 GLASSDOOR & CV-LIBRARY (MANDATORY): Glassdoor UK search uses browser_open('https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=<q>&sc.location=<place>') — MCP resolves the UK location to the canonical location SERP URL; browser_extract_cards returns Glassdoor cards with source_page_url (never treat 'Show more' show-more-cta as pagination; it expands the JD pane). Pass source_page_url to submit_job_observations (auto-filled from the active SERP if omitted); NEVER open /job-listing/ directly (Cloudflare 403) — fetch_job_description (ONE Glassdoor job per call) automatically reopens source_page_url with ?jl=<source_job_id> and extracts the full JD from the selected SERP pane (5k+ chars); relative ages like 30d+/17d are accepted. CV-Library uses the direct SEO URL https://www.cv-library.co.uk/<query-slug>-jobs-in-<place-slug>?distance=<radius> (provided in browser fallback; not the generic search-jobs page); extract_cards returns company/location/work_mode/salary/contract/posted/snippet + pagination.next_url (?page_number=2); read all card pages then next_url, save relevant direct-employer cards even when most are agencies, and report partial/empty honestly; fetch_job_description (one job per call) extracts JobView_jobDescription from HTTP 200 detail pages. "
    "V0.5.8 PACED ANTI-BOT POLICY (MANDATORY): Indeed, Totaljobs, Glassdoor, CV-Library, LinkedIn and learned/configured blocked hosts run in the real headed Edge profile with engine pacing (random 1-2s action delay, 2-4s navigation delay, max 3 consecutive navigations then 10-20s cooldown); do NOT pass headless=true, manually reopen pages in a burst, bypass delays, or open multiple protected pages in one call. get_status().browser_pacing shows the active policy; extra hosts are learned and persisted after the first challenge. On status/code=challenge_required or Cloudflare/Akamai/403/429: STOP automatic retries for that source immediately, keep already fetched data, complete verification (for Indeed / computer_use_required=true use the V0.5.11 native-Edge computer-use flow; otherwise ask the user), then confirm the real page (browser_open(url, captcha_verified=true) after native Edge; browser_snapshot/browser_wait if a Playwright page remains); retry ONLY pending_challenge_job_ids once if needed. Never bypass via stealth/proxy/fingerprint/HTTP tricks or automatically reopen a challenged URL. Use manual_review_url/direct link or the original employer/ATS posting when verification is unavailable. fetch_job_description processes at most ONE protected job per call (fast official ATS jobs stay batched) and returns challenge_required_job_ids, pending_challenge_job_ids and manual_review_urls; record browser-pass statuses honestly (challenge_required|manual_review|blocked...). "
    "V0.5.6 WORKFLOW (MANDATORY): search_jobs/browser_extract_cards/submit_job_observations are PRELIMINARY only. "
    "Pin explicit cv_id+role_domain on the first search_jobs and every NEW browser context; an existing search_id inherits its stored CV/domain and rejects conflicts "
    "(needs_cv_selection/cv_pin_conflict/domain_pin_conflict; NEVER silent Engineering Geology fallback). "
    "Before presenting ANY Ready to Apply / Promising — Verification Required job, or applying user weights, call evaluate_jobs(search_id=..., job_ids=[...]) and persist the Evidence Matrix; "
    "user weights go to constraints.preferences.user_ranking_weights as a SECONDARY order only and never override Hard Block/Candidate Match/Opportunity. "
    "FINAL GATE: evaluate_jobs(search_id=..., job_ids=[shortlist], completion_check=True) MUST return research_completion.status='complete'. "
    "Report six sections: Ready to Apply | Promising — Verification Required | Already Applied | Talent Pools | Future Career Targets | Not Recommended + source coverage. "
    "For browser_extract_cards follow next_action: read current card pages (offset/next_offset until has_more=false) BEFORE the next site page, and save every promising finding via submit_job_observations. "
    "Browser cards: footer/nav links are excluded, Rigzone URL numeric ID outranks German prose labels, Workday labelled 'remote type On Site'=onsite; German m/w/d is stripped at search-relevance level without deleting genuine MWD cards. "
    "V0.5.5 ACCURACY: pagination always returns records first (diagnostics are trimmed/omitted with explicit markers; empty or non-advancing pages are impossible); search responses expose overall_total vs scope_total. "
    "Opportunity Value exposes opportunity_confirmed, opportunity_potential and opportunity_confidence plus practical_group: recommended | promising_verification_required | not_recommended; "
    "promising is NEVER ready to apply and needs clarification. Partial/short JDs return match_status=preliminary_match with preliminary_match_range and candidate_match=null (never false precision); "
    "verification_required lists 7 checks and max 2 targeted fetch attempts. Vague 'Advanced/Fluent English' without CEFR/test is UNKNOWN (not a Hard Block) for B2; HND/engineering 'or equivalent' stays conditional PARTIAL_MATCH; "
    "work_mode comes from the labelled value (Workday 'remote type On Site' = onsite, not remote); MWD does not match German m/w/d. "
    "Candidate Match is hybrid — submit a Quote-validated Requirement Evidence Matrix; "
    "MCP classifies eligibility/professional/employment-condition/service-info/future-duty, excludes "
    "service/company/duty noise, merges duplicate concepts, keeps unknown/confirmed-gap conditions out of "
    "Candidate Match, separates eligibility & conditions, and uses entry-level partial credit for trainable "
    "or unresolved general experience (named tool gaps still count). Certificate timing matters: only "
    "active/existing/before-application requirements can Hard Block; before-start/employer-provided/unknown "
    "must not. Constraints from mandatory OR preferences are honoured and unsupported keys reported in "
    "constraints_split.ignored_preferences; unknown or non-GBP salary is never invented (gate unknown). "
    "Offshore is a distinct work_mode with rotation_pattern (rotation|fifo|residential); Blackpool commute "
    "limits do not apply to international/offshore rotational roles. Opportunity Value separates confirmed "
    "vs potential attractiveness and uses explicit growth/training/remote/domain-synergy facts.\n"
    "TOOL CALLS: call mcp__work-researcher__* tools directly with real JSON objects/arrays "
    "(never JSON strings). If a client-required wrapper is unavoidable, its input MUST be a JSON "
    "object, not a JSON string. After a schema error verify state before retrying non-idempotent actions.\n"
    "APPLY only on a later explicit user request naming the vacancy: check_applied(job_ids=[...]) -> "
    "start_application(job_id, cv_id=..., user_confirmed=true); ask missing/conflicting facts in ONE message "
    "(never invent right-to-work/education/experience/notice/salary/personal answers); CV swap in the same "
    "draft returns cv_updated; verify employer/title/requisition/actual CV on the final screen; "
    "record_application(status='submitted', user_confirmed=true, confirmation_text, confirmed_employer, "
    "confirmed_job_title, confirmed_requisition_id, actual_cv_id, actual_cv_filename, idempotency_key, "
    "evidence) only on unambiguous positive confirmation; unknown/timeout -> pending_verification (never "
    "resubmit); mismatch/foreign confirmation is refused. Civil Service/DWP: follow assessment_protocol "
    "and gate every text with check_statement."
)

logger = logging.getLogger("work_researcher")

ResponseProfile = Literal["auto", "compact", "balanced", "wide"]

# Keep default responses well below ZCode's 50 KB tool-result truncation
# boundary even after the MCP framework pretty-prints tool JSON.
_PAGE_BYTE_BUDGET = 28_000
FETCH_BATCH_BUDGET_S = 24.0
FETCH_ITEM_TIMEOUT_S = 12.0
# Paced anti-bot sources process ONE shortlisted job per call, with extra time
# for navigation delay/burst cooldown before the real Edge browser may load it.
FETCH_PACED_BATCH_BUDGET_S = 45.0
FETCH_PACED_ITEM_TIMEOUT_S = 40.0

# Final serialized-response budget (Stage 2 card 01). The whole JSON-RPC line
# (tool payload + MCP content wrapper + framing) is kept under 40 000 UTF-8
# bytes; _RESULT_TARGET_BYTES leaves headroom for marker/notes while packing
# pages. Search and evaluation responses use compact JSON (not pretty-printed)
# so the budget pays for data, not indentation, and always expose a
# `resultBudget` marker for live verification.
RESULT_BUDGET_BYTES = 40_000
_RESULT_TARGET_BYTES = 38_500
COMPACT_PAGE_BYTES = 6_000
_COMPACT_RESULTS_TARGET_BYTES = 5_650
_SEARCH_COVERAGE_KEYS = (
    "source", "status", "method", "ok", "reason", "browser_required",
    "browser_fallback", "queries_attempted", "queries_ok", "queries_empty",
    "queries_error", "queries_blocked", "queries_browser_required",
    "queries_challenge_required", "queries_manual_review",
    "queries_reused", "jobs_sum", "new_jobs_sum", "cards_sum",
    "unique_jobs_in_run",
)
_REPORT_KEYS = (
    "provider", "source", "status", "method", "ok", "jobs", "new_jobs",
    "reused", "browser_required", "browser_fallback", "error",
)
_BOUNDARY_GEO_RE = re.compile(
    r"(?<![a-z])(?:geo|geolog\w*|geotech\w*|geoscien\w*|ground|subsurface|hydrogeolog\w*|"
    r"geophysic\w*|environment\w*|mining|quarry|drilling|borehole|soil|rock|"
    r"site\s+investigation|earth\s+science|renewable\w*)(?![a-z])",
    re.I,
)
_BOUNDARY_IT_RE = re.compile(
    r"(?<![a-z])(?:data|software|developer|programmer|analyst|analytics|gis|geospatial|"
    r"automation|python|digital|\bit\b|computer|platform|database|systems?|"
    r"machine\s+learning|artificial\s+intelligence)(?![a-z])",
    re.I,
)


def _boundary_role(title: str | None, description: str | None = None) -> bool:
    """Heuristic for geology/IT boundary roles that deserve explicit review.

    Requires both domains in the role title; incidental words like "IT",
    "ground" or "systems" inside company prose/description do not create a
    boundary role on their own.
    """
    t = str(title or "")
    return bool(_BOUNDARY_GEO_RE.search(t) and _BOUNDARY_IT_RE.search(t))


_SHORT_HINTS = [
    "Excerpts are 240-char snippets — use get_job(include_description=true) or fetch_job_description for full JDs",
    "Run browser pass on browser-only/blocked sources and save via submit_job_observations(search_id=...)",
    "Verify finalists before recommending; unknown requirements/employer/salary stay in needs_clarification",
]


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":"))


def _wire_bytes(text: str) -> int:
    """UTF-8 size of the final stdio JSON-RPC line for a text tool result."""
    envelope = {
        "jsonrpc": "2.0",
        "id": "x" * 24,
        "result": {"content": [{"type": "text", "text": text}], "isError": False},
    }
    return len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))


def _finish_budgeted(
    payload: dict[str, Any],
    *,
    trimmed: bool = False,
    omitted: list[str] | None = None,
    details: bool = True,
    page: dict[str, Any] | None = None,
    limit_bytes: int = RESULT_BUDGET_BYTES,
) -> tuple[str, int]:
    """Attach the resultBudget marker and return (compact_json, wire_bytes)."""
    marker: dict[str, Any] = {
        "limitBytes": limit_bytes,
        "wireBytes": 0,
        "trimmed": bool(trimmed),
        "truncated": False,
    }
    if omitted:
        marker["omitted"] = list(omitted)
    if details:
        marker["detailsAvailable"] = True
    if page:
        marker["page"] = page
    payload["resultBudget"] = marker
    text = ""
    wire = 0
    for _ in range(6):
        text = _compact_json(payload)
        wire = _wire_bytes(text)
        if marker["wireBytes"] == wire:
            break
        marker["wireBytes"] = wire
    return text, wire


def _refresh_budget_marker(payload: dict[str, Any]) -> tuple[str, int]:
    marker = payload.get("resultBudget")
    if not isinstance(marker, dict):
        return _finish_budgeted(payload)
    text = ""
    wire = 0
    for _ in range(6):
        text = _compact_json(payload)
        wire = _wire_bytes(text)
        if marker.get("wireBytes") == wire:
            break
        marker["wireBytes"] = wire
    return text, wire


def _budgeted_result(
    payload: dict[str, Any],
    *,
    trimmed: bool | None = None,
    omitted: list[str] | None = None,
    details: bool = True,
    page: dict[str, Any] | None = None,
    limit_bytes: int = RESULT_BUDGET_BYTES,
) -> CallToolResult:
    if isinstance(payload.get("resultBudget"), dict) and trimmed is None and omitted is None:
        text, _ = _refresh_budget_marker(payload)
    else:
        text, _ = _finish_budgeted(
            payload,
            trimmed=bool(trimmed),
            omitted=omitted,
            details=details,
            page=page,
            limit_bytes=limit_bytes,
        )
    return CallToolResult(content=[TextContent(type="text", text=text)])


def _compact_source_coverage(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {k: e[k] for k in _SEARCH_COVERAGE_KEYS if k in e}
        for e in entries if isinstance(e, dict)
    ]


def _lean_source_coverage(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Small source summary for compact pages (keeps source/status/method/fallback)."""
    keys = (
        "source", "status", "method", "ok", "browser_required",
        "browser_fallback", "reason", "unique_jobs_in_run",
    )
    out: list[dict[str, Any]] = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        out.append({
            k: (_clip_text(v, 90) if isinstance(v, str) else v)
            for k, v in e.items() if k in keys
        })
    return out


def _compact_pinning(pin: Any) -> Any:
    if not isinstance(pin, dict):
        return pin
    return {k: v for k, v in pin.items() if k != "note"}


def _compact_reports(reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {k: r[k] for k in _REPORT_KEYS if k in r}
        for r in reports if isinstance(r, dict)
    ]


def _compact_coverage_queries(coverage: Any) -> list[dict[str, Any]]:
    """Per-query change summary without repeating nested provider reports."""
    if not isinstance(coverage, list):
        return []
    out = []
    for cov in coverage:
        if not isinstance(cov, dict):
            continue
        item = {k: cov[k] for k in ("query", "source_type", "method", "at", "cards", "new_jobs") if k in cov}
        reports = cov.get("reports") or []
        item["reports"] = len(reports) if isinstance(reports, list) else 0
        out.append(item)
    return out


def _json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8"))


def _dedupe_ids(values: Any) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values or []:
        item = str(value)
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None) -> dict[str, Any] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - malformed cursor is a caller error
        return None


def _fit_items(items: list[dict[str, Any]], max_bytes: int = _PAGE_BYTE_BUDGET) -> tuple[list[dict[str, Any]], bool]:
    """Return the longest prefix of items that fits the byte budget."""
    out: list[dict[str, Any]] = []
    used = 0
    for item in items:
        size = _json_bytes(item) + 2
        if out and used + size > max_bytes - 1000:
            return out, True
        out.append(item)
        used += size
    return out, len(out) < len(items)


def _clip_text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _compact_search_record(brief: dict[str, Any]) -> dict[str, Any]:
    """Concise search result: preliminary score, status, <=200-char rationale."""
    jid = str(brief.get("job_id") or "")
    already = bool(brief.get("already_applied"))
    app_status = brief.get("application_status")
    novelty = brief.get("novelty") or ("new" if brief.get("is_new") else "seen_before")
    status = "already_applied" if already else (app_status or novelty)
    verdict = "already_applied" if already else "preliminary"
    parts: list[str] = []
    if brief.get("score") is not None:
        parts.append(f"Preliminary search score {brief['score']}")
    if brief.get("requirements_status"):
        parts.append(f"requirements {brief['requirements_status']}")
    if brief.get("location_status"):
        parts.append(f"location {brief['location_status']}")
    if brief.get("work_mode"):
        parts.append(str(brief["work_mode"]))
    if brief.get("posted_by"):
        parts.append(f"posted_by {brief['posted_by']}")
    rec: dict[str, Any] = {
        "id": jid,
        "job_id": jid,
        "title": _clip_text(brief.get("title"), 120),
        "company": _clip_text(brief.get("company"), 100),
        "location": _clip_text(brief.get("location_text"), 90),
        "match_score": brief.get("score"),
        "score_kind": "preliminary",
        "verdict": verdict,
        "status": status,
        "url": _clip_text(brief.get("url"), 300),
        "rationale": _clip_text(
            "; ".join(parts) or "Preliminary search result; not yet evaluated", 140,
        ),
    }
    if "is_new" in brief:
        rec["is_new"] = bool(brief.get("is_new"))
    if brief.get("already_applied"):
        rec["already_applied"] = True
    if brief.get("history_kind") and brief.get("history_kind") != "none":
        rec["history_kind"] = brief["history_kind"]
    if brief.get("application_status"):
        rec["application_status"] = brief["application_status"]
    if brief.get("requirements_status"):
        rec["requirements_status"] = brief["requirements_status"]
    if brief.get("observed"):
        rec["observed"] = True
    if brief.get("observed_at"):
        rec["observed_at"] = brief["observed_at"]
    if brief.get("discovered_via"):
        rec["discovered_via"] = brief["discovered_via"]
    if brief.get("description_excerpt"):
        rec["description_excerpt"] = _clip_text(brief["description_excerpt"], 120)
    return rec


def _compact_stored_record(item: dict[str, Any]) -> dict[str, Any]:
    """Concise stored-job record while keeping provenance/history flags."""
    jid = str(item.get("job_id") or "")
    already = bool(item.get("prior_application") or item.get("already_applied"))
    app_status = item.get("app_status") or item.get("application_status")
    status = "already_applied" if already else (app_status or "stored")
    verdict = "already_applied" if already else "unscored"
    score = item.get("search_score")
    parts = ["Stored local job"]
    if item.get("source"):
        parts.append(f"source {item['source']}")
    if item.get("requirements_status"):
        parts.append(f"requirements {item['requirements_status']}")
    if item.get("location_status"):
        parts.append(f"location {item['location_status']}")
    if item.get("work_mode"):
        parts.append(str(item["work_mode"]))
    rec: dict[str, Any] = {
        "id": jid,
        "job_id": jid,
        "title": _clip_text(item.get("title"), 120),
        "company": _clip_text(item.get("company"), 100),
        "location": _clip_text(item.get("location"), 90),
        "match_score": score,
        "score_kind": "preliminary" if score is not None else None,
        "verdict": verdict,
        "status": status,
        "url": _clip_text(item.get("url") or item.get("apply_url"), 300),
        "rationale": _clip_text("; ".join(parts), 200),
    }
    for key in (
        "source", "salary_raw", "work_mode", "already_applied", "app_status",
        "application_status", "history_kind", "prior_application",
        "requirements_status", "location_status", "observed", "observed_at",
        "discovered_via", "canonical_url_key",
    ):
        if key in item and item.get(key) is not None:
            rec[key] = item[key]
    return rec


def _compact_observation_record(
    item: dict[str, Any],
    job_row: dict[str, Any] | None,
    score: float | None,
) -> dict[str, Any]:
    """Concise observation result; preserves merge/conflict/history flags."""
    jid = item.get("job_id")
    if not jid:
        err: dict[str, Any] = {
            "index": item.get("index"),
            "id": None, "job_id": None,
            "verdict": "invalid", "status": "invalid",
            "error": _clip_text(item.get("error"), 200),
        }
        for key in ("title", "source"):
            if item.get(key) is not None:
                err[key] = _clip_text(item[key], 100)
        return err
    row = job_row or {}
    already = bool(item.get("prior_application") or item.get("already_applied"))
    status = item.get("status") or ("already_applied" if already else "stored")
    verdict = "already_applied" if already else "preliminary"
    parts: list[str] = []
    if score is not None:
        parts.append(f"Preliminary search score {round(float(score), 1)}")
    if item.get("merge_reason"):
        parts.append(str(item["merge_reason"]))
    if item.get("requirements_status"):
        parts.append(f"requirements {item['requirements_status']}")
    if item.get("location_status"):
        parts.append(f"location {item['location_status']}")
    if item.get("skipped_reason"):
        parts.append(f"skipped {item['skipped_reason']}")
    rec: dict[str, Any] = {
        "index": item.get("index"),
        "id": str(jid),
        "job_id": str(jid),
        "title": _clip_text(row.get("title") or item.get("title"), 120),
        "company": _clip_text(row.get("company") or item.get("company"), 100),
        "location": _clip_text(row.get("location_text") or item.get("location"), 90),
        "match_score": round(float(score), 1) if score is not None else None,
        "score_kind": "preliminary" if score is not None else None,
        "verdict": verdict,
        "status": status,
        "url": _clip_text(row.get("apply_url") or row.get("url") or item.get("url"), 300),
        "rationale": _clip_text("; ".join(parts) or "Stored browser observation", 200),
        "index": item.get("index"),
        "source": item.get("source") or row.get("source"),
        "external_id": (
            item.get("external_id") or item.get("source_job_id")
            or row.get("source_job_id") or item.get("url")
        ),
        "source_job_id": item.get("source_job_id") or row.get("source_job_id"),
    }
    if rec["external_id"] is not None:
        rec["external_id"] = _clip_text(rec["external_id"], 180)
    for key in (
        "history_kind", "prior_application", "already_applied", "application_status",
        "match_type", "merge_reason", "conflict_reason", "requirements_status",
        "location_status", "work_mode", "skipped_reason", "error",
    ):
        if key in item and item.get(key) is not None:
            val = item[key]
            rec[key] = _clip_text(val, 160) if isinstance(val, str) else val
    return rec


def _compact_evaluation_record(card: dict[str, Any], group: str) -> dict[str, Any]:
    """Concise final Candidate Match record; decision flags are never omitted."""
    m = card.get("match") or {}
    req = card.get("requirements") or {}
    jid = card.get("job_id")
    match_state = m.get("match_status") or req.get("status") or group
    hard = bool(card.get("hard_block") or m.get("hard_block"))
    hb_reasons = card.get("hard_block_reasons") or m.get("hard_block_reasons") or []
    unknown = m.get("unknown_conditions") or []
    rationale = card.get("recommendation_reason") or m.get("recommendation_reason") or m.get("reason")
    if not rationale:
        parts = [str(match_state)]
        if card.get("match_confidence"):
            parts.append(f"confidence {card['match_confidence']}")
        if card.get("match_category"):
            parts.append(str(card["match_category"]))
        if hard and hb_reasons:
            parts.append("hard block: " + "; ".join(str(x) for x in hb_reasons[:2]))
        elif unknown:
            parts.append("unknown: " + "; ".join(str(x) for x in unknown[:2]))
        rationale = "; ".join(parts)
    rec: dict[str, Any] = {
        "id": jid,
        "job_id": jid,
        "title": _clip_text(card.get("title"), 120),
        "company": _clip_text(card.get("company"), 100),
        "location": _clip_text(card.get("location_text"), 90),
        "url": _clip_text(card.get("url") or card.get("direct_url"), 300),
        "match_score": card.get("candidate_match"),
        "score_kind": (
            "preliminary_match" if match_state == "preliminary_match"
            else "final_candidate_match"
        ),
        "preliminary_match_range": card.get("preliminary_match_range", m.get("preliminary_match_range")),
        "verification_required": bool(card.get("verification_required", m.get("verification_required"))),
        "description_status": card.get("description_status", m.get("description_status")),
        "opportunity_value": card.get("opportunity_value"),
        "opportunity_confirmed": card.get("opportunity_confirmed", card.get("opportunity_value")),
        "opportunity_potential": card.get("opportunity_potential", m.get("opportunity_potential")),
        "opportunity_confidence": card.get("opportunity_confidence") or m.get("opportunity_confidence"),
        "view_eligible": bool(card.get("view_eligible", selection_mod.view_eligible_card(card))),
        "ready_to_apply": bool(
            card.get("ready_to_apply") or selection_mod.readiness_for_card(card)[0]
        ),
        "ranking_score": card.get("ranking_score"),
        "verdict": card.get("match_category") or card.get("recommendation_tier") or match_state,
        "status": match_state,
        "group": group,
        "practical_group": card.get("practical_group"),
        "practical_group_reason": _clip_text(card.get("practical_group_reason"), 140),
        "match_confidence": card.get("match_confidence") or m.get("confidence"),
        "hard_block": hard,
        "hard_block_reasons": [
            _clip_text(str(x), 90) for x in (hb_reasons[:2] if isinstance(hb_reasons, list) else [hb_reasons])
        ],
        "unknown_conditions": [
            _clip_text(str(x), 90) for x in (unknown[:2] if isinstance(unknown, list) else [unknown])
        ],
        "recommended": bool(card.get("recommended")),
        "rationale": _clip_text(rationale, 150),
    }
    for key in (
        "cv_id", "is_new_in_search", "seen_before", "history_status",
        "match_status", "candidate_match_exact", "work_mode", "rotation_pattern",
    ):
        val = card.get(key)
        if val is None and key == "match_status":
            val = m.get("match_status")
        if val is None and key == "candidate_match_exact":
            val = m.get("candidate_match_exact")
        if val is not None:
            rec[key] = _clip_text(val, 80) if isinstance(val, str) else val
    return rec


def _error_payload(code: str, message: str, *, next_action: str | None = None,
                   retryable: bool = False, **extra: Any) -> dict[str, Any]:
    err: dict[str, Any] = {
        "error": message,
        "code": code,
        "retryable": retryable,
    }
    if next_action:
        err["next_action"] = next_action
    err.update(extra)
    return err


def _aggregate_source_coverage(
    saved_stats: dict[str, Any],
    unique_by_source: dict[str, int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Aggregate per-source status across all queries of one search_id."""
    unique_by_source = unique_by_source or {}
    by_source: dict[str, dict[str, Any]] = {}

    def _entry(src: str) -> dict[str, Any]:
        return by_source.setdefault(src, {
            "source": src,
            "statuses": [],
            "method": None,
            "ok": False,
            "reason": None,
            "browser_required": False,
            "browser_fallback": None,
            "queries_attempted": 0,
            "queries_ok": 0,
            "queries_empty": 0,
            "queries_error": 0,
            "queries_blocked": 0,
            "queries_browser_required": 0,
            "queries_challenge_required": 0,
            "queries_manual_review": 0,
            "queries_reused": 0,
            "jobs_sum": 0,
            "new_jobs_sum": 0,
            "cards_sum": 0,
            "unique_jobs_in_run": unique_by_source.get(src, 0),
            "query_coverage": [],
        })

    def _add_report(rep: dict[str, Any], query: str | None) -> None:
        src = str(rep.get("provider") or rep.get("source") or "unknown")
        e = _entry(src)
        st = str(rep.get("status") or ("ok" if rep.get("ok") else "error"))
        e["statuses"].append(st)
        e["method"] = e["method"] or rep.get("method")
        e["queries_attempted"] += 1
        if st == "ok":
            e["queries_ok"] += 1
        elif st == "empty":
            e["queries_empty"] += 1
        elif st == "blocked":
            e["queries_blocked"] += 1
        elif st == "browser_required":
            e["queries_browser_required"] += 1
        elif st == "challenge_required":
            e["queries_challenge_required"] += 1
        elif st == "manual_review":
            e["queries_manual_review"] += 1
        elif st == "error":
            e["queries_error"] += 1
        if rep.get("reused"):
            e["queries_reused"] += 1
        if rep.get("browser_required") or st == "browser_required":
            e["browser_required"] = True
        if (rep.get("method") or "http").lower() == "browser":
            e.setdefault("_browser_statuses", set()).add(st)
            if st == "ok":
                e["_browser_ok"] = True
        if rep.get("browser_fallback"):
            e["browser_fallback"] = e["browser_fallback"] or rep.get("browser_fallback")
        if rep.get("error") and st not in ("ok", "empty"):
            e["reason"] = rep.get("error")
        if st == "skipped_by_domain" and rep.get("error"):
            e["reason"] = rep.get("error")
        e["jobs_sum"] += int(rep.get("jobs") or 0)
        e["new_jobs_sum"] += int(rep.get("new_jobs") or 0)
        e["query_coverage"].append({
            "query": query,
            "status": st,
            "jobs": int(rep.get("jobs") or 0),
            "new_jobs": int(rep.get("new_jobs") or 0),
            "reused": bool(rep.get("reused")),
            "error": rep.get("error"),
        })

    for cov in saved_stats.get("coverage") or []:
        if not isinstance(cov, dict):
            continue
        reports = cov.get("reports") or []
        if isinstance(cov.get("cards"), int) and not reports:
            continue
        for rep in reports:
            if isinstance(rep, dict):
                _add_report(rep, cov.get("query"))
                src = str(rep.get("provider") or rep.get("source") or "unknown")
                if src in by_source:
                    by_source[src]["cards_sum"] += int(cov.get("cards") or 0)
    if not by_source:
        for rep in (saved_stats.get("providers") or {}).values():
            if isinstance(rep, dict):
                _add_report(rep, None)

    entries: list[dict[str, Any]] = []
    for src in sorted(by_source):
        e = by_source[src]
        statuses = e.pop("statuses")
        browser_ok = bool(e.pop("_browser_ok", False))
        browser_statuses = set(e.pop("_browser_statuses", set()) or set())
        uniq = set(statuses)
        if browser_statuses:
            # A real browser pass supersedes HTTP-only blocked/browser-required
            # markers for the same board; it must keep an honest empty/partial
            # outcome instead of pretending the board was never checked.
            if "partial" in browser_statuses:
                agg = "partial"
                e["method"] = "browser"
            elif "ok" in browser_statuses:
                agg = "ok"
                e["method"] = "browser"
            elif "empty" in browser_statuses:
                agg = "empty"
                e["method"] = "browser"
            elif "challenge_required" in browser_statuses:
                agg = "challenge_required"
                e["method"] = "browser"
            elif "manual_review" in browser_statuses:
                agg = "manual_review"
                e["method"] = "browser"
            elif "blocked" in browser_statuses:
                agg = "blocked"
            elif "error" in browser_statuses:
                agg = "error"
            elif "not_configured" in browser_statuses:
                agg = "not_configured"
            elif "skipped_by_domain" in browser_statuses:
                agg = "skipped_by_domain"
            else:
                agg = "browser_required" if "browser_required" in browser_statuses else "error"
        elif uniq <= {"ok", "empty"}:
            agg = "ok" if "ok" in uniq else ("empty" if "empty" in uniq else "ok")
        elif browser_ok and uniq <= {"ok", "empty", "browser_required", "blocked"}:
            # Legacy browser-ok report shape (method recorded only on a later
            # aggregate): browser fulfilled a browser-only/blocked board.
            agg = "ok"
            e["method"] = "browser"
        elif "partial" in uniq:
            agg = "partial"
        elif uniq == {"skipped_by_domain"}:
            agg = "skipped_by_domain"
        elif uniq == {"not_configured"}:
            agg = "not_configured"
        elif uniq == {"browser_required"}:
            agg = "browser_required"
        elif uniq == {"challenge_required"}:
            agg = "challenge_required"
        elif uniq == {"manual_review"}:
            agg = "manual_review"
        elif uniq == {"blocked"}:
            agg = "blocked"
        elif len(uniq) == 1:
            agg = next(iter(uniq))
        elif any(s in ("ok", "empty") for s in statuses):
            agg = "partial"
        else:
            for priority in (
                "challenge_required", "manual_review", "blocked",
                "browser_required", "not_configured", "skipped_by_domain", "error",
            ):
                if priority in uniq:
                    agg = priority
                    break
            else:
                agg = "error"
        e["status"] = agg
        e["browser_required"] = agg == "browser_required"
        e["ok"] = agg in ("ok", "empty", "partial", "skipped_by_domain")
        entries.append(e)

    status_counts: dict[str, int] = {}
    for e in entries:
        status_counts[e["status"]] = status_counts.get(e["status"], 0) + 1
    summary = {
        "sources_total": len(entries),
        "status_counts": status_counts,
        "ok_sources": [e["source"] for e in entries if e["status"] == "ok"],
        "empty_sources": [e["source"] for e in entries if e["status"] == "empty"],
        "partial_sources": [e["source"] for e in entries if e["status"] == "partial"],
        "browser_required_sources": [e["source"] for e in entries if e["status"] == "browser_required"],
        "challenge_required_sources": [e["source"] for e in entries if e["status"] == "challenge_required"],
        "manual_review_sources": [e["source"] for e in entries if e["status"] == "manual_review"],
        "blocked_sources": [e["source"] for e in entries if e["status"] == "blocked"],
        "not_configured_sources": [e["source"] for e in entries if e["status"] == "not_configured"],
        "skipped_sources": [e["source"] for e in entries if e["status"] == "skipped_by_domain"],
        "error_sources": [e["source"] for e in entries if e["status"] == "error"],
    }
    return entries, summary


async def _channel_stats(conn, search_id: str) -> dict[str, Any]:
    cur = await conn.execute(
        """SELECT js.source AS source, COUNT(DISTINCT sr.job_id) AS cnt
           FROM search_results sr
           JOIN jobs j ON j.id = sr.job_id
           JOIN job_sources js ON js.content_hash = j.content_hash
           WHERE sr.search_id = ?
           GROUP BY js.source""",
        (search_id,),
    )
    by_source = {r["source"]: int(r["cnt"]) for r in await cur.fetchall()}
    cur = await conn.execute(
        """SELECT j.id, j.extra FROM search_results sr
           JOIN jobs j ON j.id = sr.job_id WHERE sr.search_id = ?""",
        (search_id,),
    )
    observed_total = 0
    by_via: dict[str, int] = {}
    for r in await cur.fetchall():
        try:
            extra = json.loads(r["extra"] or "{}")
        except (TypeError, ValueError):
            extra = {}
        if extra.get("observed"):
            observed_total += 1
            via = str(extra.get("discovered_via") or "browser_observation")
            by_via[via] = by_via.get(via, 0) + 1
    return {
        "unique_jobs_by_source": by_source,
        "browser_observed_jobs": observed_total,
        "observed_jobs_by_via": by_via,
    }

_SEARCH_RESPONSE_PROFILES = {
    "compact": {"default_limit": 4, "max_limit": 8},
    "balanced": {"default_limit": 12, "max_limit": 20},
    "wide": {"default_limit": 30, "max_limit": 50},
}

_EXTRACT_JD_JS = r"""
() => {
  const noise = 'nav, header, footer, aside, script, style, noscript, iframe, '
              + '[role="banner"], [role="navigation"], [role="contentinfo"], '
              + '[class*="cookie" i], [id*="cookie" i], [class*="consent" i], '
              + '[class*="similar-job" i], [class*="recommended" i], [class*="related-job" i]';
  const selectors = [
    '[data-qa="job-description"]',
    '[data-testid="job-description"]',
    '[data-at="job-ad-content"]',
    '#jobDescriptionText',
    '[class*="JobDetails_jobDescription" i]',
    '[class*="JobView_jobDescription" i]',
    '.job-description',
    '[class*="jobDescription" i]',
    '[class*="job-description" i]',
    '[itemprop="description"]',
    'main article',
    'article',
    'main',
  ];
  const pickText = (root) => {
    const clone = root.cloneNode(true);
    clone.querySelectorAll(noise).forEach(el => el.remove());
    return (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
  };
  let best = '';
  let bestSel = 'body';
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const t = pickText(el);
    if (t.length >= 200 && t.length > best.length) {
      best = t;
      bestSel = sel;
      // First specific JD container with real content wins over broad main/article/body.
      if (sel !== 'main article' && sel !== 'article' && sel !== 'main') break;
    }
  }
  if (!best) {
    best = pickText(document.body);
  }
  return {
    title: document.title || '',
    url: location.href,
    selector: bestSel,
    text: best.slice(0, 8000),
    full_len: best.length,
    body_text_sample: ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').slice(0, 1500),
  };
}
"""


def _resolve_response_policy(
    response_profile: ResponseProfile = "auto",
    context_window: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    if context_window is not None and context_window < 1:
        raise ValueError("context_window must be a positive token count")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")

    selected = response_profile
    reason = "explicit_profile"
    if selected == "auto":
        if context_window is not None:
            if context_window <= 80_000:
                selected = "compact"
            elif context_window < 300_000:
                selected = "balanced"
            else:
                selected = "wide"
            reason = "context_window"
        elif limit is not None:
            if limit <= _SEARCH_RESPONSE_PROFILES["compact"]["max_limit"]:
                selected = "compact"
            elif limit <= _SEARCH_RESPONSE_PROFILES["balanced"]["max_limit"]:
                selected = "balanced"
            else:
                selected = "wide"
            reason = "explicit_limit"
        else:
            selected = "balanced"
            reason = "safe_default"

    spec = _SEARCH_RESPONSE_PROFILES[selected]
    requested = spec["default_limit"] if limit is None else int(limit)
    page_limit = max(1, min(requested, spec["max_limit"]))
    return {
        "requested_profile": response_profile,
        "profile": selected,
        "reason": reason,
        "context_window": context_window,
        "requested_limit": limit,
        "page_limit": page_limit,
        "max_limit": spec["max_limit"],
    }


def _cache_signature(params: SearchParams, profile_id: str | None, cv_fp: str) -> dict[str, Any]:
    return {
        "profile_id": profile_id or "",
        "query": params.query.strip().lower(),
        "alt_queries": sorted(q.strip().lower() for q in params.alt_queries),
        "location": (params.location or "").strip().lower(),
        "radius_miles": int(params.radius_miles),
        "max_days_old": int(params.max_days_old),
        "work_from_home": params.work_from_home,
        "min_salary": params.min_salary,
        "sources": sorted(s.lower() for s in params.sources) if params.sources else None,
        "location_policy": (params.location_policy or "auto").lower(),
        "exclude_training": bool(params.exclude_training),
        "drop_mismatch": bool(params.drop_mismatch),
        "drop_req_gap": bool(params.drop_req_gap),
        "cv_id": params.cv_id or "",
        "role_domain": (params.role_domain or "").lower(),
        "cv_fingerprint": cv_fp,
    }


def _selection_constraints_hash(constraints: dict[str, Any] | None) -> str:
    raw = json.dumps(constraints or {}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _shortlist_card_snapshot(
    card: dict[str, Any],
    *,
    full_matrix_rows: list[dict[str, Any]] | None = None,
    full_conditions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist a full card copy for unified cross-batch owner ranking.

    v0.5.15: the previous copy truncated `match.evidence_matrix` to four rows
    (18 of 19 real shortlist snapshots carried fewer rows than the source
    Evidence Matrix).  Keep the complete matrix/conditions from
    `match_evaluations.payload` when supplied, and never truncate the stored
    card copy.
    """
    stored = dict(card)
    m = dict(card.get("match") or {}) if isinstance(card.get("match"), dict) else {}
    req = dict(card.get("requirements") or {}) if isinstance(card.get("requirements"), dict) else {}
    if full_matrix_rows is not None:
        rows = [dict(r) for r in full_matrix_rows if isinstance(r, dict)]
        m["evidence_matrix"] = rows
        m["matrix_total"] = len(rows)
        m["matrix_truncated"] = False
        m["matrix_full_stored"] = True
        req["evidence_matrix"] = rows
        req["matrix_total"] = len(rows)
        req["matrix_returned"] = len(rows)
        req["matrix_full_stored"] = True
    else:
        # Preserve whatever complete matrix the caller supplied (no [:4] cut).
        if isinstance(m.get("evidence_matrix"), list):
            m["matrix_total"] = max(int(m.get("matrix_total") or 0), len(m["evidence_matrix"]))
        if isinstance(req.get("evidence_matrix"), list):
            req["matrix_total"] = max(int(req.get("matrix_total") or 0), len(req["evidence_matrix"]))
    if full_conditions is not None:
        req["conditions_evidence"] = [dict(r) for r in full_conditions if isinstance(r, dict)]
        req["conditions_total"] = len(req["conditions_evidence"])
    stored["match"] = m
    stored["requirements"] = req
    return stored


async def _load_full_eval_rows(
    conn, evaluation_key: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the complete rows + conditions stored for one evaluation key."""
    if not evaluation_key:
        return [], []
    cur = await conn.execute(
        "SELECT payload FROM match_evaluations WHERE evaluation_key=?", (evaluation_key,),
    )
    row = await cur.fetchone()
    if row is None:
        return [], []
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return [], []
    if not isinstance(payload, dict):
        return [], []
    return (
        [dict(r) for r in (payload.get("rows") or []) if isinstance(r, dict)],
        [dict(r) for r in (payload.get("conditions") or []) if isinstance(r, dict)],
    )


async def _load_search_evaluated_cards(
    conn, search_id: str, cv_id: str | None, constraints_hash: str | None,
) -> list[dict[str, Any]]:
    if not search_id or not cv_id:
        return []
    prefix = f"evc_{search_id}_{cv_id}_"
    cur = await conn.execute(
        "SELECT payload FROM response_snapshots WHERE kind='search_evaluated_card' AND id LIKE ?",
        (prefix + "%",),
    )
    cards: dict[str, dict[str, Any]] = {}
    for r in await cur.fetchall():
        try:
            payload = json.loads(r["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if constraints_hash and payload.get("constraints_hash") != constraints_hash:
            continue
        card = payload.get("card")
        if not isinstance(card, dict):
            continue
        if card.get("match_engine_version") != MATCH_ENGINE_VERSION:
            continue
        if card.get("cv_id") != cv_id:
            continue
        cards[str(card.get("job_id") or "")] = card
    return list(cards.values())


def configure_logging(settings: Settings) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(settings.log_level)
    logger.propagate = False
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def create_server(settings: Settings | None = None) -> tuple[MCPServer, Settings]:
    settings = settings or load_settings()
    ensure_dirs(settings)
    configure_logging(settings)
    mcp = MCPServer("work-researcher", instructions=INSTRUCTIONS, version=__version__)
    _register_tools(mcp, settings)
    from .tool_args import install_argument_normalization

    install_argument_normalization(mcp)
    return mcp, settings


def _register_tools(mcp: MCPServer, settings: Settings) -> None:
    from .browser import close_profile_session, get_session
    from .cvmanager import index_cvs as _index_cvs
    from .cvmanager import pick_cvs_for_query as _pick_cvs
    from .cvmanager import recommend_cv as _recommend_cv
    from . import cv_sync as cv_sync_mod

    profile_lock = asyncio.Lock()
    cv_sync_lock = asyncio.Lock()
    cv_sync_mem: dict[str, Any] = {
        "profile_id": settings.profile_id,
        "last_attempt": 0.0,
        "last_result": None,
        "last_trigger": None,
    }

    async def _cv_fingerprint(conn) -> str:
        cur = await conn.execute(
            "SELECT COUNT(*) AS cnt, MAX(indexed_at) AS latest FROM cvs "
            "WHERE COALESCE(doc_type,'cv')='cv' AND COALESCE(is_active,1)=1"
        )
        r = await cur.fetchone()
        return f"{r['cnt']}:{r['latest'] or ''}"

    async def _run_cv_sync(trigger: str) -> dict[str, Any]:
        """Run one Drive -> local -> index check under a process-wide lock."""
        async with cv_sync_lock:
            try:
                result = await cv_sync_mod.sync_cvs_from_drive(settings, trigger=trigger)
            except Exception as exc:  # noqa: BLE001 - never break the tool on sync failure
                logger.warning("CV Drive sync failed: %s", exc)
                result = {
                    "enabled": True,
                    "trigger": trigger,
                    "documents": [],
                    "updated": [],
                    "unchanged": [],
                    "failed": [],
                    "warnings": [f"CV sync failed: {type(exc).__name__}: {str(exc)[:180]}"],
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                    "submission_ready": False,
                }
            cv_sync_mem.update({
                "profile_id": settings.profile_id,
                "last_attempt": time.monotonic(),
                "last_result": result,
                "last_trigger": trigger,
            })
            return result

    async def _auto_sync_cvs(trigger: str, *, force: bool = False) -> dict[str, Any] | None:
        """Automatic MCP-level freshness check.

        - ``get_status`` starts a new task/session snapshot, so it always
          performs the Drive check (even within the TTL).
        - ``list_cvs`` (without a specific cv_id) and a new ``search_jobs``
          (no search_id) also trigger a check when the previous check is older
          than the short task-boundary window; a check already done by
          get_status in the same startup burst is reused.
        - ``start_application`` checks when the application stage begins;
          repeated start/upload calls inside the same stage reuse the result.
        - ``evaluate_jobs`` / ``browser_upload`` / paging reuse the TTL result.
        """
        cfg = dict(settings.cv_sync or {})
        if not cfg.get("enabled") or not cv_sync_mod.configured_documents(settings):
            return None
        if not cfg.get("auto_check", True) and not force:
            return None
        if force or cv_sync_mem.get("profile_id") != settings.profile_id or cv_sync_mem.get("last_result") is None:
            return await _run_cv_sync(trigger)

        interval = float(cfg.get("min_interval_seconds", 300) or 0)
        boundary = float(cfg.get("task_boundary_seconds", 20) or 0)
        now = time.monotonic()
        elapsed = now - float(cv_sync_mem.get("last_attempt") or 0)
        last_trigger = cv_sync_mem.get("last_trigger")

        run = False
        if trigger == "get_status":
            # New task/session start: always verify Google Drive.
            run = True
        elif trigger in ("list_cvs", "search_jobs"):
            if last_trigger == "get_status" and elapsed < boundary:
                run = False  # same startup burst; get_status just checked
            elif elapsed >= boundary:
                run = True  # likely a new task started with list/search
            elif elapsed >= interval:
                run = True
            else:
                run = False
        elif trigger == "start_application":
            if last_trigger == "start_application" and elapsed < interval:
                run = False  # same application batch
            elif last_trigger == "get_status" and elapsed < boundary:
                run = False  # startup burst just checked
            elif elapsed >= boundary:
                run = True  # new independent application stage
            else:
                run = False
        else:  # evaluate_jobs, browser_upload, other hooks
            run = elapsed >= interval

        if not run:
            cached = dict(cv_sync_mem["last_result"])
            cached["cached_check"] = True
            cached["trigger"] = trigger
            cv_sync_mem["last_result"] = cached
            return cached
        return await _run_cv_sync(trigger)

    def _cv_sync_summary(result: dict[str, Any] | None) -> dict[str, Any] | None:
        if not result:
            return None
        if result.get("error") and not result.get("documents"):
            return {
                "enabled": result.get("enabled", True),
                "trigger": result.get("trigger"),
                "error": result.get("error"),
                "warnings": result.get("warnings") or [],
            }
        return {
            "trigger": result.get("trigger"),
            "checked_at": result.get("checked_at"),
            "updated": result.get("updated") or [],
            "unchanged": result.get("unchanged") or [],
            "restored": result.get("restored") or [],
            "repaired": result.get("repaired") or [],
            "failed": result.get("failed") or [],
            "files_written": result.get("files_written", 0),
            "reindexed": result.get("reindexed", 0),
            "index_stale": bool(result.get("index_stale")),
            "all_checksums_match": result.get("all_checksums_match"),
            "submission_ready": result.get("submission_ready"),
            "cached_check": bool(result.get("cached_check")),
            "warnings": result.get("warnings") or [],
            "documents": [
                {
                    k: d.get(k)
                    for k in (
                        "track", "filename", "status", "checksum_match", "local_sha256",
                        "cloud_sha256", "drive_version", "trusted", "cloud_fresh",
                        "used_cached", "submission_ready", "warning", "error",
                    )
                }
                for d in (result.get("documents") or [])
            ],
        }

    async def _evaluate_and_store_cards(
        conn,
        cards: list[JobCard],
        *,
        params: SearchParams,
        search_id: str | None = None,
        source_reports: list[dict[str, Any]] | None = None,
        observation_mode: bool = False,
        cv_id: str | None = None,
        response_policy: dict[str, Any] | None = None,
        capture_findings: bool = True,
        finding_context: dict[str, Any] | None = None,
        input_indices: list[int] | None = None,
        record_coverage: bool = True,
    ) -> dict[str, Any]:
        """Unified evaluation + storage pipeline for API, HTML, and browser cards.

        Before importing, every unique card from the actually read page is
        captured as a compact ``page_cards`` snapshot (metadata only, no HTML)
        and committed, so an interrupted import can be resumed and reconciled.
        """
        from . import findings as findings_mod
        from . import geo as geo_mod
        from . import requirements as req_mod
        from . import seller as seller_mod
        from . import training as training_mod

        # Resolve/allocate the search context BEFORE capture so the raw finding
        # row is linked to the search from its first persisted state.
        run_id = search_id
        requested_new_run_id: str | None = None
        existing_run_before = False
        old_search_job_ids: set[str] = set()
        if run_id:
            cur_run = await conn.execute("SELECT id, stats FROM searches WHERE id=?", (run_id,))
            run_row = await cur_run.fetchone()
            if run_row is None:
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}", str(run_id)):
                    requested_new_run_id = str(run_id)
                run_id = None
            else:
                existing_run_before = True
                idcur = await conn.execute(
                    "SELECT job_id FROM search_results WHERE search_id=?", (run_id,)
                )
                old_search_job_ids = {str(r[0]) for r in await idcur.fetchall()}
        if run_id is None:
            run_id = requested_new_run_id or db.new_id("sch")

        capture_meta: dict[str, dict[str, Any]] = {}
        linked_snapshot_ids: list[str] = []
        if cards and capture_findings:
            fctx = dict(finding_context or {})
            method = str(fctx.get("method") or ("manual_import" if observation_mode else "http_connector"))
            # Preserve the original observation input indexes for API mapping.
            orig_indices = list(input_indices) if input_indices is not None else list(range(len(cards)))
            linked_snapshot_ids = await findings_mod.link_import_to_unlinked_snapshots(
                conn, cards, profile_id=settings.profile_id, search_id=run_id,
            )
            # Group by source + page context so each read page is a distinct snapshot.
            groups: dict[tuple[str, str | None, str | None], list[tuple[int, JobCard]]] = {}
            for local_i, card in enumerate(cards):
                orig_i = orig_indices[local_i] if local_i < len(orig_indices) else local_i
                page_url = (
                    (card.extra or {}).get("source_page_url")
                    or fctx.get("page_url")
                )
                source_i = (card.source or "").strip().lower()
                key = (source_i, str(page_url or ""), fctx.get("batch_key"))
                groups.setdefault(key, []).append((orig_i, card))
            for (source_i, page_url, _batch), group in groups.items():
                cap = await findings_mod.capture_indexed_page_cards(
                    conn, group,
                    profile_id=settings.profile_id,
                    method=method,
                    search_id=run_id,
                    source=source_i or None,
                    query=str(fctx.get("query") or params.query or ""),
                    page_url=page_url or None,
                    page_offset=fctx.get("page_offset"),
                    status=str(fctx.get("status") or "captured"),
                    warnings=list(fctx.get("warnings") or []),
                )
                if cap is not None:
                    capture_meta[cap["snapshot_id"]] = cap
            # Make raw findings durable even when the import below is interrupted.
            await conn.commit()

        pool = await db_load_pool(conn)
        decisions, res_map, merged = dedup.resolution_map_detailed(cards, pool)

        home = await geo_mod.home_geo(settings, conn)
        home_settings = dict(
            home_lat=home and home["lat"],
            home_lon=home and home["lon"],
            home_location=settings.applicant.get("home_location", "home"),
            max_commute_miles=int(settings.applicant.get("max_commute_miles", 40)),
            daily_commute_miles=int(settings.daily_commute_miles),
            occasional_commute_miles=int(settings.occasional_commute_miles),
            willing_to_relocate=bool(settings.applicant.get("willing_to_relocate")),
            relocate_areas=list(settings.applicant.get("relocate_areas") or []),
            location_policy=params.location_policy,
            field_min_salary=settings.applicant.get("field_min_salary"),
            field_requires_expenses=bool(settings.applicant.get("field_requires_expenses", False)),
        )

        # Pick representative card per canonical hash (longest non-stub description)
        rep_cards: dict[str, JobCard] = {}
        for card, dec in zip(cards, decisions, strict=True):
            canon = dec["canonical_hash"]
            cur = rep_cards.get(canon)
            if cur is None or len(card.description or "") > len(cur.description or ""):
                rep_cards[canon] = card

        # Pin the role-relevant CV for this search_id — NEVER re-pick from a
        # synonym or drop to the 3 longest docs. Explicit cv_id wins.
        from . import cvmanager as cv_mod

        effective_cv_id = cv_id or params.cv_id
        requested_domain = cv_mod.normalize_domain(params.role_domain)
        selected_cvs, cv_pick_reason = await _pick_cvs(
            conn,
            {"title": params.query, "description": ""},
            cv_id=effective_cv_id,
            role_domain=requested_domain,
        )
        cv_text = "\n".join((c.get("full_text") or "") for c in selected_cvs)
        pinned_cv_id = selected_cvs[0]["id"] if selected_cvs else None
        pinned_purpose = (
            cv_mod.normalize_domain(selected_cvs[0].get("purpose")) if selected_cvs else None
        )
        # A pinned CV/context never gets its role_domain re-inferred from query
        # text (v0.5.6: prevented a Data CV/context being silently labelled geology).
        pinned_track = cv_mod.domain_track(pinned_purpose) if pinned_purpose else None
        requested_track = cv_mod.domain_track(requested_domain) if requested_domain else None
        pinned_domain = (
            (requested_track or pinned_track or requested_domain)
            if effective_cv_id or pinned_track
            else None
        )
        if params.cv_id is None and pinned_cv_id:
            params.cv_id = pinned_cv_id
        if params.role_domain is None and pinned_domain:
            params.role_domain = pinned_domain
        pinned_sha = None
        if pinned_cv_id:
            cur_sha = await conn.execute("SELECT sha256 FROM cvs WHERE id=?", (pinned_cv_id,))
            r_sha = await cur_sha.fetchone()
            pinned_sha = (r_sha["sha256"] if r_sha else None) or hashlib.sha256(
                cv_text.encode("utf-8")
            ).hexdigest()
        cv_pinning = {
            "cv_id": pinned_cv_id,
            "filename": selected_cvs[0]["filename"] if selected_cvs else None,
            "purpose": pinned_purpose,
            "role_domain": pinned_domain,
            "requested_role_domain": requested_domain,
            "match_reason": cv_pick_reason,
            "mode": "explicit" if effective_cv_id else "auto_domain",
            "pinned_for_search_id": True,
            "cv_sha256": pinned_sha,
            "note": "CV and role domain stay fixed for this search_id; use a separate search_id/authored profile for an adjacent role",
        }

        # Pre-check which canonical hashes already existed & whether description changed
        canon_list = list(rep_cards.keys())
        existing_by_hash: dict[str, dict[str, Any]] = {}
        if canon_list:
            marks = ",".join("?" * len(canon_list))
            cur = await conn.execute(
                f"""SELECT j.id, j.content_hash, length(COALESCE(j.description,'')) AS dlen,
                           (SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS app_count
                    FROM jobs j WHERE j.content_hash IN ({marks})""",  # noqa: S608
                canon_list,
            )
            for r in await cur.fetchall():
                existing_by_hash[r["content_hash"]] = dict(r)

        await db.ensure_seed_blocklist(conn, settings)
        blocked_companies, blocked_keywords = await db.load_blocked_norms(conn)

        sem = asyncio.Semaphore(5)

        async def _eval_geo(card: JobCard) -> dict:
            async with sem:
                try:
                    explicit_wm = card.extra.get("work_mode")
                    wm_source = card.extra.get("work_mode_source")
                    use_explicit = (
                        explicit_wm in ("remote", "hybrid", "on_site", "field", "offshore")
                        and wm_source in (None, "observed_payload")
                    )
                    wm = explicit_wm if use_explicit else geo_mod.classify_work_mode(
                        card.title, card.description
                    )
                    lat, lon = card.extra.get("latitude"), card.extra.get("longitude")
                    precision = "observed_coordinates" if lat is not None else None
                    if lat is None:
                        g = await geo_mod.geocode(settings, card.location_text, conn)
                        if g:
                            lat, lon = g["lat"], g["lon"]
                            precision = g.get("precision")
                    office_days = geo_mod.extract_office_days(card.description)
                    expenses = geo_mod.has_paid_expenses(card.description)
                    ev = geo_mod.evaluate_location(
                        work_mode=wm,
                        job_lat=lat,
                        job_lon=lon,
                        job_location=card.location_text,
                        salary_min=card.salary_min,
                        salary_max=card.salary_max,
                        salary_source=card.extra.get("salary_source"),
                        office_days_per_week=office_days,
                        expenses_paid=expenses,
                        geocode_precision=precision,
                        **home_settings,
                    )
                    ev["work_mode_source"] = (
                        "observed_payload" if use_explicit else ("classified" if wm else None)
                    )
                    return ev
                except Exception:  # noqa: BLE001
                    return {
                        "work_mode": None,
                        "work_mode_source": None,
                        "distance_miles": None,
                        "distance_type": None,
                        "straight_line_miles": None,
                        "estimated_journey_miles": None,
                        "journey_distance_type": None,
                        "distance_precision": None,
                        "office_days_per_week": None,
                        "expenses_paid": None,
                        "location_status": "unknown",
                        "reason": "geo error",
                    }

        ev_list = await asyncio.gather(*[_eval_geo(c) for c in rep_cards.values()])
        ev_by_canon = dict(zip(rep_cards.keys(), ev_list, strict=True))

        # Populate seller, geo, training, and requirements BEFORE upsert so every
        # row written to SQLite has complete derived attributes.
        for canon, card in rep_cards.items():
            ev = ev_by_canon[canon]
            card.extra.update({
                "work_mode": ev.get("work_mode"),
                "work_mode_source": ev.get("work_mode_source"),
                "distance_miles": ev.get("distance_miles"),
                "distance_type": ev.get("distance_type"),
                "straight_line_miles": ev.get("straight_line_miles"),
                "estimated_journey_miles": ev.get("estimated_journey_miles"),
                "journey_distance_type": ev.get("journey_distance_type"),
                "distance_precision": ev.get("distance_precision"),
                "office_days_per_week": ev.get("office_days_per_week"),
                "expenses_paid": ev.get("expenses_paid"),
                "location_status": ev.get("location_status"),
                "location_reason": ev.get("reason"),
            })
            pb, pb_reason, pb_conf = seller_mod.classify_detailed(
                card.company, card.description, card.extra.get("recruiter"), card.url
            )
            card.extra["posted_by"] = pb
            card.extra["posted_by_reason"] = pb_reason
            card.extra["posted_by_confidence"] = pb_conf

            is_training, t_reason = training_mod.classify(card)
            if is_training:
                card.extra["training_offer"] = True
                card.extra["training_reason"] = t_reason

            # Requirements check: always set status ('unknown' if stub/missing/no reqs)
            reqs = req_mod.extract_requirements(card.description)
            match = req_mod.match_requirements(reqs, cv_text)
            card.extra["requirements_status"] = match["status"]
            card.extra["requirements_unmet"] = [r["value"] for r in match["unmet"]]

        # Mirror computed extra back onto every card sharing a canonical hash
        for card, dec in zip(cards, decisions, strict=True):
            canon = dec["canonical_hash"]
            rep = rep_cards.get(canon)
            if rep is not None and rep is not card:
                for k in (
                    "work_mode", "work_mode_source", "distance_miles", "distance_type",
                    "straight_line_miles", "estimated_journey_miles",
                    "journey_distance_type", "distance_precision",
                    "office_days_per_week", "expenses_paid",
                    "location_status", "location_reason",
                    "posted_by", "posted_by_reason", "posted_by_confidence",
                    "training_offer", "training_reason",
                    "requirements_status", "requirements_unmet",
                ):
                    if k in rep.extra:
                        card.extra[k] = rep.extra[k]

        hashmap = await db.upsert_jobs(conn, cards, res_map, decisions=decisions)

        best: dict[str, tuple[str, float, bool, str]] = {}
        blocked_skipped = 0
        training_skipped = 0
        location_skipped = 0
        req_skipped = 0
        relevance_skipped = 0
        per_item: list[dict[str, Any]] = []
        new_by_provider: dict[str, int] = {}

        for idx, (card, dec) in enumerate(zip(cards, decisions, strict=True)):
            canon = dec["canonical_hash"]
            ch = dec["card_hash"]
            job_id, is_new = hashmap[ch]
            ex = existing_by_hash.get(canon)
            if ex is None:
                novelty = "new"
                new_by_provider[card.source] = new_by_provider.get(card.source, 0) + 1
            elif ex.get("app_count"):
                novelty = "already_applied"
            elif len(card.description or "") > (ex.get("dlen") or 0) + 80:
                novelty = "updated"
            else:
                novelty = "seen_before"

            hit = db.is_blocked(
                card.company, f"{card.title} {card.description or ''}",
                blocked_companies, blocked_keywords,
            )
            skip_reason = None
            if hit:
                blocked_skipped += 1
                skip_reason = f"blocked:{hit}"
            elif card.extra.get("training_offer") and params.exclude_training:
                training_skipped += 1
                skip_reason = "training_offer"
            else:
                ev = ev_by_canon.get(canon, {})
                wm = ev.get("work_mode") or card.extra.get("work_mode")
                ls = ev.get("location_status")
                if params.drop_mismatch and ls == "mismatch" and wm != "remote":
                    location_skipped += 1
                    skip_reason = "location_mismatch"
                elif card.extra.get("requirements_status") == "gap" and params.drop_req_gap:
                    req_skipped += 1
                    skip_reason = "requirements_gap"
                elif params.drop_mismatch and not observation_mode and params.query:
                    # Zero query-term relevance (e.g. MWD vs German m/w/d adverts)
                    # is different from a partial single-keyword match: only
                    # truly unrelated cards are skipped, never a card that
                    # matches at least one query term.
                    from .textutils import query_terms as _qterms, term_coverage as _tcov

                    _terms = _qterms(params.query)
                    if _terms:
                        _best_cov = max(
                            _tcov(_terms, card.title or ""),
                            _tcov(_terms, card.description or ""),
                        )
                        if _best_cov == 0.0:
                            relevance_skipped += 1
                            skip_reason = "query_mismatch"

            if skip_reason and not observation_mode:
                best.pop(canon, None)
            else:
                ev = ev_by_canon.get(canon, {})
                sc, _reasons = score_job(
                    card, params.query, params.min_salary,
                    params.work_from_home, ev.get("location_status"),
                    card.extra.get("requirements_status"),
                    card.extra.get("posted_by"),
                )
                prev = best.get(canon)
                if prev is None or sc > prev[1]:
                    best[canon] = (job_id, sc, novelty == "new", novelty)

            per_item.append({
                "index": idx,
                "source": card.source,
                "external_id": (
                    (dec.get("external_identity") or {}).get("external_id")
                    or card.source_job_id
                ),
                "source_job_id": card.source_job_id,
                "url": card.apply_url or card.url,
                "job_id": job_id,
                "status": "new" if novelty == "new" else ("merged" if dec["match_type"] != "new" else novelty),
                "match_type": dec["match_type"],
                "merge_reason": dec["match_type"] if dec["match_type"] != "new" else None,
                "conflict_reason": dec["conflict_reason"],
                "similar_candidates": dec["similar_candidates"],
                "already_applied": bool(ex and ex.get("app_count")),
                "posted_by": card.extra.get("posted_by"),
                "posted_by_confidence": card.extra.get("posted_by_confidence"),
                "work_mode": card.extra.get("work_mode"),
                "location_status": card.extra.get("location_status"),
                "requirements_status": card.extra.get("requirements_status"),
                "skipped_reason": skip_reason,
                "error": None,
            })

        # Persist the per-card outcome on the raw page capture(s), keyed by
        # fingerprint and search context.  A crashed/retried import therefore
        # resumes from terminal outcomes and never needs a second application
        # or duplicate vacancy row.
        if capture_meta or linked_snapshot_ids:
            fp_by_orig: dict[int, str] = {}
            for meta in capture_meta.values():
                for orig_i, fp in meta.get("index_map") or []:
                    fp_by_orig[int(orig_i)] = str(fp)
            outcomes_by_fp: dict[str, dict[str, Any]] = {}
            orig_indices_all = (
                list(input_indices) if input_indices is not None else list(range(len(cards)))
            )
            for local_i, item in enumerate(per_item):
                orig_i = orig_indices_all[local_i] if local_i < len(orig_indices_all) else local_i
                fp = fp_by_orig.get(int(orig_i))
                if not fp:
                    continue
                job_id_i = item.get("job_id")
                if not job_id_i:
                    outcome = "error"
                elif item.get("skipped_reason"):
                    outcome = "skipped"
                elif item.get("already_applied"):
                    outcome = "previously_applied"
                else:
                    outcome = "stored"
                outcomes_by_fp[fp] = {
                    "job_id": job_id_i,
                    "outcome": outcome,
                    "status": item.get("status"),
                    "merge_type": item.get("match_type"),
                    "skip_reason": item.get("skipped_reason"),
                    "conflict_reason": item.get("conflict_reason"),
                    "already_applied": bool(item.get("already_applied")),
                    "url": item.get("url"),
                    "rationale": (
                        f"{outcome}" + (f": {item.get('skip_reason')}" if item.get("skipped_reason") else "")
                    ),
                }
            if outcomes_by_fp:
                await findings_mod.apply_outcomes_to_search_snapshots(
                    conn, run_id, outcomes_by_fp,
                )

        # Update provider report new_jobs counts
        if source_reports:
            for r in source_reports:
                r["new_jobs"] = new_by_provider.get(r["provider"], 0)

        # Create or merge into existing search_id run
        cv_fp = await _cv_fingerprint(conn)
        cache_sig = _cache_signature(params, settings.profile_id, cv_fp)
        if not existing_run_before:
            stats = {
                "providers": {r["provider"]: r for r in (source_reports or [])},
                "coverage": [{
                    "query": params.query,
                    "source_type": "browser_observation" if observation_mode else "http",
                    "method": "browser" if observation_mode else "http",
                    "at": now_iso(),
                    "cards": len(cards),
                    "new_jobs": sum(new_by_provider.values()),
                    "reports": source_reports or [],
                }],
                "duplicates_merged": merged,
                "blocked_skipped": blocked_skipped,
                "training_skipped": training_skipped,
                "location_skipped": location_skipped,
                "req_skipped": req_skipped,
                "relevance_skipped": relevance_skipped,
                "home": home,
                "cv_used": cv_pick_reason,
                "cv_pinning": cv_pinning,
                "cache_signature": cache_sig,
                "response_policy": response_policy,
            }
            await db.create_search(conn, run_id, params, stats)
            ranked = sorted(best.values(), key=lambda x: -x[1])
            await db.add_search_results(conn, run_id, [
                (jid, sc, rank, is_n, nov)
                for rank, (jid, sc, is_n, nov) in enumerate(ranked, 1)
            ])
        else:
            # Merge new results & coverage into the existing run without wiping prior rows
            cur = await conn.execute("SELECT stats FROM searches WHERE id=?", (run_id,))
            old_stats = json.loads((await cur.fetchone())["stats"] or "{}")
            cov = list(old_stats.get("coverage") or [])
            if record_coverage:
                cov.append({
                    "query": params.query,
                    "source_type": "browser_observation" if observation_mode else "http",
                    "method": "browser" if observation_mode else "http",
                    "at": now_iso(),
                    "cards": len(cards),
                    "new_jobs": sum(new_by_provider.values()),
                    "reports": source_reports or [],
                })
            old_stats["coverage"] = cov
            old_stats["duplicates_merged"] = int(old_stats.get("duplicates_merged") or 0) + merged
            old_stats["blocked_skipped"] = int(old_stats.get("blocked_skipped") or 0) + blocked_skipped
            old_stats["training_skipped"] = int(old_stats.get("training_skipped") or 0) + training_skipped
            old_stats["location_skipped"] = int(old_stats.get("location_skipped") or 0) + location_skipped
            old_stats["req_skipped"] = int(old_stats.get("req_skipped") or 0) + req_skipped
            old_stats["relevance_skipped"] = int(old_stats.get("relevance_skipped") or 0) + relevance_skipped
            provs = dict(old_stats.get("providers") or {})
            for r in source_reports or []:
                provs[r["provider"]] = r
            old_stats["providers"] = provs
            if not old_stats.get("cv_pinning") and cv_pinning.get("cv_id"):
                old_stats["cv_pinning"] = cv_pinning
            await conn.execute(
                "UPDATE searches SET stats=? WHERE id=?",
                (json.dumps(old_stats, ensure_ascii=False), run_id),
            )
            # Re-rank merged results (keep best score per job_id)
            cur = await conn.execute(
                "SELECT job_id, score, is_new, novelty FROM search_results WHERE search_id=?",
                (run_id,),
            )
            combined: dict[str, tuple[str, float, bool, str]] = {}
            for r in await cur.fetchall():
                combined[r["job_id"]] = (r["job_id"], float(r["score"]), bool(r["is_new"]), r["novelty"] or "seen_before")
            for jid, sc, is_n, nov in best.values():
                prev = combined.get(jid)
                if prev is None or sc > prev[1]:
                    combined[jid] = (jid, sc, is_n or (prev[2] if prev else False), nov if prev is None else prev[3])
            ranked = sorted(combined.values(), key=lambda x: -x[1])
            await db.add_search_results(conn, run_id, [
                (jid, sc, rank, is_n, nov)
                for rank, (jid, sc, is_n, nov) in enumerate(ranked, 1)
            ])

        new_to_search_ids = _dedupe_ids(
            jid for jid, _sc, _is_n, _nov in sorted(best.values(), key=lambda x: -x[1])
            if jid not in old_search_job_ids
        )
        return {
            "search_id": run_id,
            "duplicates_merged": merged,
            "blocked_skipped": blocked_skipped,
            "training_skipped": training_skipped,
            "location_skipped": location_skipped,
            "req_skipped": req_skipped,
            "relevance_skipped": relevance_skipped,
            "cv_used": cv_pick_reason,
            "cv_pinning": cv_pinning,
            "new_jobs": sum(new_by_provider.values()),
            "new_to_search_ids": new_to_search_ids,
            "existing_run": existing_run_before,
            "per_item": per_item,
            "finding_captures": [
                {
                    "snapshot_id": meta.get("snapshot_id"),
                    "captured": meta.get("captured"),
                    "duplicates_collapsed": meta.get("duplicates_collapsed"),
                }
                for meta in capture_meta.values()
            ],
            "linked_snapshot_ids": linked_snapshot_ids,
        }

    async def _capture_browser_page_cards(
        payload: dict[str, Any] | None,
        *,
        method: str,
        search_id: str | None = None,
        cards: list[dict[str, Any]] | None = None,
        page_url: str | None = None,
        page_offset: int | None = None,
        status: str | None = None,
        reason: str | None = None,
        allow_empty: bool = True,
    ) -> dict[str, Any] | None:
        """Persist every card from a browser page using the existing snapshot store."""
        from . import findings as fm

        effective = dict(payload or {})
        card_list = cards if cards is not None else list(effective.get("cards") or [])
        url = page_url or effective.get("url") or effective.get("page_url")
        ok = effective.get("ok", True)
        page_status = status or effective.get("status") or ("ok" if ok else "error")
        warnings = [str(w) for w in (effective.get("warnings") or [])[:5]]
        try:
            async with db.connect(settings.db_path) as conn:
                query = None
                if search_id:
                    curq = await conn.execute("SELECT query FROM searches WHERE id=?", (search_id,))
                    qrow = await curq.fetchone()
                    if qrow:
                        query = qrow["query"]
                cap = await fm.capture_page_cards(
                    conn, card_list,
                    profile_id=settings.profile_id,
                    method=method,
                    search_id=search_id,
                    query=query,
                    page_url=str(url) if url else None,
                    page_offset=page_offset if page_offset is not None else effective.get("offset"),
                    status=str(page_status),
                    warnings=warnings,
                    allow_empty=allow_empty,
                )
                bad_status = str(page_status).lower() not in ("ok", "empty", "partial")
                if not ok or bad_status:
                    await fm.record_page_issue(
                        conn,
                        profile_id=settings.profile_id,
                        search_id=search_id,
                        source=effective.get("source") or (
                            next((c.get("source") for c in card_list if c.get("source")), None)
                        ),
                        page_url=str(url) if url else None,
                        status=str(page_status),
                        reason=reason or effective.get("error") or effective.get("next_action"),
                        method=method,
                    )
                await conn.commit()
                return cap
        except Exception as exc:  # noqa: BLE001 - capture must never break extraction
            logger.warning("Page-card capture failed (%s): %s", method, str(exc)[:200])
            return None

    async def _reconcile_captured_findings(conn, search_id: str) -> dict[str, Any]:
        """Recover cards captured from read pages but absent from import input.

        Runs before final completion checks and after browser imports.  A card
        that already maps to a stored job is linked to this search (so a
        cross-direction role gets search refs for both tracks); an unknown card
        is imported through the unified pipeline as metadata-only preliminary
        evidence (not a final evaluation).  Ambiguous/malformed cards stay
        explicitly unresolved with their link and reason.
        """
        from . import findings as fm

        cur = await conn.execute("SELECT params, stats FROM searches WHERE id=?", (search_id,))
        srow = await cur.fetchone()
        if not srow:
            return {"search_id": search_id, "status": "unknown_search", "recovered": 0}
        try:
            sp = json.loads(srow["params"] or "{}") or {}
        except (TypeError, ValueError):
            sp = {}
        allowed_params = {
            k: v for k, v in sp.items()
            if k in SearchParams.model_fields
        }
        try:
            sp["query"] = sp.get("query") or "captured findings"
            params = SearchParams(**allowed_params)
        except Exception:  # noqa: BLE001
            params = SearchParams(query=sp.get("query") or "captured findings")
        pin_cv = (sp.get("cv_id") or None)
        summary: dict[str, Any] = {
            "search_id": search_id,
            "status": "ok",
            "snapshots": 0,
            "recovered_cards": 0,
            "recovered_job_ids": [],
            "unresolved_cards": [],
            "linked_existing_job_ids": [],
            "recovered": 0,
        }
        snapshots = await fm.list_search_snapshots(conn, search_id)
        summary["snapshots"] = len(snapshots)
        for snap in snapshots:
            payload = snap.get("payload") or {}
            pending_entries = [
                e for e in (payload.get("cards") or [])
                if isinstance(e, dict) and fm.entry_pending_for_search(e, search_id)
            ]
            if not pending_entries:
                continue
            cards: list[JobCard] = []
            card_entries: list[dict[str, Any]] = []
            unresolved_by_fp: dict[str, dict[str, Any]] = {}
            for entry in pending_entries:
                fp = fm.fingerprint_by_lookup(entry)
                card = fm.snapshot_to_card(entry)
                if card is None:
                    unresolved_by_fp[fp] = {
                        "outcome": "unresolved",
                        "reason": "captured card has no usable title or URL",
                        "url": entry.get("url"),
                        "title": entry.get("title"),
                    }
                    summary["unresolved_cards"].append({
                        "snapshot_id": snap["id"],
                        "title": entry.get("title"),
                        "url": entry.get("url"),
                        "external_id": entry.get("external_id"),
                        "reason": "missing_title_or_url",
                    })
                    continue
                cards.append(card)
                card_entries.append(entry)
            outcomes_by_fp: dict[str, dict[str, Any]] = dict(unresolved_by_fp)
            if cards:
                ev = await _evaluate_and_store_cards(
                    conn,
                    cards,
                    params=params,
                    search_id=search_id,
                    observation_mode=True,
                    cv_id=pin_cv,
                    response_policy=payload.get("response_policy"),
                    capture_findings=False,
                    record_coverage=False,
                )
                for entry, item in zip(card_entries, ev.get("per_item") or [], strict=False):
                    fp = fm.fingerprint_by_lookup(entry)
                    jid = item.get("job_id")
                    if jid:
                        outcomes_by_fp[fp] = {
                            "job_id": jid,
                            "outcome": (
                                "previously_applied" if item.get("already_applied")
                                else "stored"
                            ),
                            "status": item.get("status"),
                            "merge_type": item.get("match_type"),
                            "conflict_reason": item.get("conflict_reason"),
                            "already_applied": bool(item.get("already_applied")),
                            "url": item.get("url") or entry.get("url"),
                            "rationale": "recovered from captured page card",
                        }
                        if jid not in summary["recovered_job_ids"]:
                            summary["recovered_job_ids"].append(jid)
                        summary["recovered_cards"] += 1
                        summary["recovered"] += 1
                    else:
                        outcomes_by_fp[fp] = {
                            "outcome": "unresolved",
                            "reason": item.get("error") or "import produced no job_id",
                            "url": entry.get("url"),
                            "title": entry.get("title"),
                        }
                        summary["unresolved_cards"].append({
                            "snapshot_id": snap["id"],
                            "title": entry.get("title"),
                            "url": entry.get("url"),
                            "external_id": entry.get("external_id"),
                            "reason": "import_failed",
                        })
            if outcomes_by_fp:
                await fm.apply_outcomes(
                    conn, snap["id"], outcomes_by_fp, search_id=search_id,
                )
        summary["recovered_job_ids"] = summary["recovered_job_ids"][:200]
        summary["unresolved_count"] = len(summary["unresolved_cards"])
        summary["unresolved_cards"] = summary["unresolved_cards"][:50]
        return summary

    async def db_load_pool(conn):
        return await dedup.load_pool(conn)

    # ----------------------------------------------------------- profile ----
    @mcp.tool()
    async def manage_profiles(
        action: Literal["list", "switch", "profile_get", "profile_update"] = "list",
        profile: str | None = None,
        updates: dict[str, Any] | None = None,
        source: str | None = None,
    ) -> dict:
        """List/switch candidate profiles and manage the permanent applicant profile.

        ``switch`` persists [general].active_profile and isolates data. ``profile_get``
        returns the active candidate's local permanent applicant profile (loaded only on
        demand, never during search). ``profile_update`` applies a partial update to
        ``permanent_facts`` / ``standing_preferences`` / ``employer_specific`` /
        ``application_specific``; every leaf records source and confirmation date and
        the latest confirmation wins. Use it for new confirmed answers only. User-confirmed
        answers to previously unresolved form questions are saved automatically by
        ``browser_form(..., fill_values=..., remember_answers=true)`` into the local
        ``learned_answers`` map (exact normalized question match; employer-scoped when
        employer-specific/consent/reference)."""
        if action == "profile_get":
            target = settings
            if profile and profile != settings.profile_id:
                try:
                    target = load_settings(settings.config_path, profile=profile)
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}
            payload = profile_mod.profile_get_payload(target)
            payload["active_profile"] = settings.profile_id
            payload["profile_id"] = target.profile_id
            return payload
        if action == "profile_update":
            if not isinstance(updates, dict) or not updates:
                return {"ok": False, "error": "updates must be a non-empty object"}
            target = settings
            if profile and profile != settings.profile_id:
                try:
                    target = load_settings(settings.config_path, profile=profile)
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}
            try:
                result = profile_mod.update_profile(
                    target, updates=updates, source=source or "user-confirmed"
                )
            except (ValueError, TypeError) as exc:
                return {"ok": False, "error": str(exc)}
            result["active_profile"] = settings.profile_id
            return result
        if action == "list":
            try:
                fresh = load_settings(settings.config_path, profile=settings.profile_id)
                catalog = fresh.available_profiles
            except RuntimeError as exc:
                return {
                    "error": f"could not reload profile catalog: {exc}",
                    "active_profile": settings.profile_id,
                    "profiles": settings.available_profiles,
                }
            return {
                "active_profile": settings.profile_id,
                "active_display_name": settings.profile_name,
                "active_instructions": settings.profile_instructions or None,
                "profiles": catalog,
                "selection": {
                    "manual": "edit [general].active_profile in config.toml",
                    "agent": "manage_profiles(action='switch', profile='<id>')",
                    "environment_override": "WORK_RESEARCHER_PROFILE",
                },
            }
        if not profile:
            return {"error": "profile is required when action='switch'"}

        async with profile_lock:
            try:
                replacement = load_settings(settings.config_path, profile=profile)
            except RuntimeError as exc:
                return {"error": str(exc), "profiles": settings.available_profiles}
            if replacement.profile_id == settings.profile_id:
                return {
                    "ok": True,
                    "changed": False,
                    "active_profile": settings.profile_id,
                    "display_name": settings.profile_name,
                    "instructions": settings.profile_instructions or None,
                    "note": "profile was already active",
                }
            await close_profile_session(settings)
            ensure_dirs(replacement)
            await db.init_db(replacement.db_path)
            try:
                persisted = set_active_profile(settings.config_path, profile)
            except (OSError, RuntimeError) as exc:
                return {
                    "error": f"profile is valid but could not be persisted: {exc}",
                    "active_profile": settings.profile_id,
                }
            settings.activate_from(persisted)
            cv_sync_mem.update({
                "profile_id": settings.profile_id,
                "last_attempt": 0.0,
                "last_result": None,
                "last_trigger": None,
            })
            configure_logging(settings)
            async with db.connect(settings.db_path) as conn:
                await db.ensure_seed_blocklist(conn, settings)
                await conn.commit()
            return {
                "ok": True,
                "changed": True,
                "active_profile": settings.profile_id,
                "display_name": settings.profile_name,
                "instructions": settings.profile_instructions or None,
                "cv_dir": str(settings.cv_dir),
                "database": str(settings.db_path),
                "browser_profile": str(settings.browser_profile_dir),
                "note": "old browser closed; new profile active and persisted in config.toml",
            }

    # ------------------------------------------------------------ search ----
    @mcp.tool()
    async def get_status() -> dict:
        """Health/config snapshot + concise source_plan (built-in vs browser
        sources, readiness, fallback paths). Call first in a session."""
        await _auto_sync_cvs("get_status")
        pacing_cfg = pacing_config(settings)
        browser_first_sources = {
            str(x).strip().lower() for x in pacing_cfg.get("browser_first_sources") or []
            if str(x).strip()
        }
        async with db.connect(settings.db_path) as conn:
            jobs = await db.count_rows(conn, "jobs")
            apps = await db.count_rows(conn, "applications")
            cvs_total = await db.count_rows(conn, "cvs")
            cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM cvs WHERE COALESCE(is_active,1)=1"
            )
            cvs = (await cur.fetchone())["cnt"]
            searches = await db.count_rows(conn, "searches")
            cur = await conn.execute(
                "SELECT COALESCE(doc_type,'cv') AS dt, COUNT(*) AS cnt FROM cvs "
                "WHERE COALESCE(is_active,1)=1 GROUP BY dt"
            )
            doc_counts = {r["dt"]: r["cnt"] for r in await cur.fetchall()}
            sync_states = await db.list_cv_sync_states(conn)
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM job_report_drafts")
            jr_drafts = (await cur.fetchone())["cnt"]
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM job_report_publications")
            jr_publications = (await cur.fetchone())["cnt"]
            cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM job_report_publications WHERE status='published'"
            )
            jr_published = (await cur.fetchone())["cnt"]

        providers = {}
        source_plan = []
        for name in ("reed", "adzuna", "totaljobs", "earthworks", "jooble", "findajob"):
            enabled = settings.provider_enabled(name)
            key_ok = True
            if name == "adzuna":
                key_ok = bool(settings.secret("adzuna", "app_id") and settings.secret("adzuna", "app_key"))
            elif name in ("reed", "jooble"):
                key_ok = bool(settings.secret(name, "api_key"))

            if name == "findajob":
                s_type, ready, fallback = "browser", True, "browser_open www.jobs.service.gov.uk/jobs/search?keywords=<q>&locationId=&location=<place> → submit_job_observations"
            elif name == "reed":
                s_type, ready, fallback = ("api" if key_ok else "html"), enabled, "HTML local search with pagination (no key needed)"
            elif name == "totaljobs":
                if "totaljobs" in browser_first_sources:
                    s_type, ready, fallback = (
                        "browser", enabled,
                        "browser-first paced visible Edge: browser_open https://www.totaljobs.com/jobs/<q>/in-<place> → browser_extract_cards (all offsets + next_url) → submit_job_observations; stop on challenge",
                    )
                else:
                    s_type, ready, fallback = (
                        "html_or_browser", enabled,
                        "if blocked/challenge page, use paced visible Edge browser_* tools",
                    )
            elif name == "earthworks":
                s_type, ready, fallback = "html_niche", enabled, "geoscience queries only; on reset check earthworks-jobs.com in browser"
            elif name == "jooble":
                s_type, ready, fallback = "api", (enabled and key_ok), "optional API key (status='not_configured' if unset)"
            else:  # adzuna
                s_type, ready, fallback = "api", (enabled and key_ok), "API key required"

            providers[name] = {
                "enabled": enabled,
                "credentials": key_ok,
                "type": s_type,
                "ready": ready,
                "fallback": fallback,
            }
            source_plan.append({
                "source": name, "type": s_type, "enabled": enabled,
                "ready": ready, "fallback": fallback,
            })
        for bname, note in (
            ("indeed", "paced visible Edge browser_open uk.indeed.com → submit_job_observations"),
            ("cv-library", "paced visible Edge: open https://www.cv-library.co.uk/<query>-jobs-in-<place>?distance=<radius> → browser_extract_cards → submit_job_observations; one job per fetch_job_description"),
            ("glassdoor", "paced visible Edge: browser_open https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=<q>&sc.location=<place> (MCP resolves canonical SERP) → extract_cards → submit with source_page_url; full JD via fetch_job_description (SERP ?jl= pane)"),
            ("linkedin", "careful/manual only (ToS); save links via submit_job_observations"),
        ):
            source_plan.append({
                "source": bname, "type": "browser", "enabled": True,
                "ready": True, "fallback": note,
            })

        try:
            import playwright  # noqa: F401

            pw = "installed"
        except ImportError:
            pw = "MISSING"
        return {
            "version": __version__,
            "active_profile": {
                "id": settings.profile_id,
                "display_name": settings.profile_name,
                "instructions": settings.profile_instructions or None,
                "available": list(settings.available_profiles),
                "cv_dir": str(settings.cv_dir),
                "data_dir": str(settings.data_dir),
            },
            "database": {
                "jobs": jobs, "applications": apps, "cvs": cvs,
                "cvs_total": cvs_total, "cvs_archived": max(0, cvs_total - cvs),
                "doc_types": doc_counts, "searches": searches,
                "path": str(settings.db_path),
            },
            "providers": providers,
            "source_plan": source_plan,
            "browser_only_sources": BROWSER_ONLY_NOTES,
            "cv_storage": {
                "mode": "google_drive_sync" if (settings.cv_sync or {}).get("enabled") else "local_manual",
                "directory": str(settings.cv_dir),
                "extensions": [".docx", ".pdf", ".doc"],
                "cv_sync": {
                    "enabled": bool((settings.cv_sync or {}).get("enabled")),
                    "auto_check": bool((settings.cv_sync or {}).get("auto_check", True)),
                    "documents": [
                        {
                            "track": d.get("track"),
                            "filename": d.get("filename"),
                            "drive_file_id": d.get("drive_file_id"),
                        }
                        for d in cv_sync_mod.configured_documents(settings)
                    ],
                    "last_check": _cv_sync_summary(cv_sync_mem.get("last_result")),
                    "states": [
                        {
                            k: s.get(k)
                            for k in (
                                "doc_key", "track", "filename", "drive_file_id", "sha256",
                                "drive_version", "source", "cloud_fresh", "trusted",
                                "last_checked_at", "last_verified_at", "last_synced_at",
                                "last_status", "last_error",
                            )
                        }
                        for s in sync_states
                    ],
                },
            },
            "playwright": pw,
            "browser_profile": str(settings.browser_profile_dir),
            "browser_channel": settings.browser.get("channel"),
            "browser_pacing": pacing_config(settings),
            "search_profiles": {k: v.get("query") for k, v in settings.search_profiles.items()},
            "home": {
                "location": settings.applicant.get("home_location"),
                "daily_commute_miles": settings.daily_commute_miles,
                "occasional_commute_miles": settings.occasional_commute_miles,
                "field_min_salary": settings.applicant.get("field_min_salary"),
                "field_requires_expenses": settings.applicant.get("field_requires_expenses"),
                "willing_to_relocate": settings.applicant.get("willing_to_relocate"),
            },
            "applicant_configured": bool(settings.applicant.get("full_name")),
            "config_guard": getattr(settings, "config_guard", {}) or {},
            "job_review": {
                **__import__(
                    "work_researcher.job_report", fromlist=["publish_config_status"]
                ).publish_config_status(settings),
                "drafts": jr_drafts,
                "publications": jr_publications,
                "published_reports": jr_published,
            },
            "workflow_next_step": (
                "1) list_cvs() & read matching CV via list_cvs(cv_id=..., include_text=true); "
                "2) pin cv_id/role_domain on the first search_jobs and every NEW browser context; "
                "existing search_id contexts keep their pinned cv_id/role_domain (never silently re-pick); "
                "3) run search_jobs + browser pass and save findings via submit_job_observations; "
                "4) verify finalists with fetch_job_description (batches of 2-3); "
                "5) MANDATORY: evaluate shortlisted jobs with evaluate_jobs(search_id=..., job_ids=[...], "
                "assessments=... for semantic Evidence Matrix); user weights are secondary ranking only; "
                "6) final gate: evaluate_jobs(search_id=..., job_ids=[shortlist], completion_check=True) "
                "must return status='complete' before presenting Ready to Apply/Promising; "
                "7) for a completed job-search task prepare/enrich/publish one private Job Review report via "
                "publish_job_report and give Andrew the single confirmed link (skip when user said «не публиковать»)."
            ),
        }

    async def _run_search(
        params: SearchParams,
        response_policy: dict[str, Any],
        attach_search_id: str | None = None,
        offset: int = 0,
        order_snapshot: list[str] | None = None,
        snapshot_id: str | None = None,
        include_details: bool = False,
        compact: bool = True,
    ) -> dict:
        # Full-signature cache guard (only when NOT explicitly attaching to an existing search_id)
        async def _recent_duplicate(cv_fp: str) -> str | None:
            if attach_search_id:
                return None
            from datetime import UTC, datetime, timedelta

            want = _cache_signature(params, settings.profile_id, cv_fp)
            try:
                async with db.connect(settings.db_path) as aconn:
                    cutoff = (datetime.now(tz=UTC) - timedelta(minutes=10)).isoformat(timespec="seconds")
                    cur = await aconn.execute(
                        "SELECT id, stats FROM searches WHERE created_at >= ? ORDER BY created_at DESC LIMIT 20",
                        (cutoff,),
                    )
                    for row in await cur.fetchall():
                        try:
                            st = json.loads(row["stats"] or "{}")
                        except (TypeError, ValueError):
                            continue
                        if st.get("cache_signature") == want:
                            return row["id"]
            except Exception:  # noqa: BLE001
                return None
            return None

        async with db.connect(settings.db_path) as conn:
            cv_fp = await _cv_fingerprint(conn)
        dup_id = await _recent_duplicate(cv_fp)
        if dup_id:
            out = await _page_results(
                dup_id, response_policy, offset=offset, include_details=include_details,
                compact=compact,
            )
            out["note_duplicate"] = (
                "identical search (same params, profile, location_policy, CV fingerprint) "
                "ran in the last 10 minutes — returning cached search; page with search_id+next_cursor"
            )
            out["cache_hit"] = True
            return out

        prior_reports: dict[str, dict[str, Any]] = {}
        if attach_search_id:
            async with db.connect(settings.db_path) as pconn:
                cur = await pconn.execute("SELECT stats FROM searches WHERE id=?", (attach_search_id,))
                prow = await cur.fetchone()
            if prow and prow["stats"]:
                try:
                    pstats = json.loads(prow["stats"] or "{}")
                    for pname, prep in (pstats.get("providers") or {}).items():
                        if isinstance(prep, dict):
                            prior_reports[pname] = prep
                except (TypeError, ValueError):
                    prior_reports = {}

        cards_by_provider, reports = await run_search(
            settings, params.model_dump(), prior_reports=prior_reports
        )
        all_cards = [c for cards in cards_by_provider.values() for c in cards]
        report_dicts = [r.model_dump() for r in reports]

        async with db.connect(settings.db_path) as conn:
            ev_summary = await _evaluate_and_store_cards(
                conn,
                all_cards,
                params=params,
                search_id=attach_search_id,
                source_reports=report_dicts,
                observation_mode=False,
                response_policy=response_policy,
                finding_context={
                    "method": "http_connector",
                    "query": params.query,
                },
            )
            await _reconcile_captured_findings(conn, ev_summary["search_id"])
            await conn.commit()

        delta_ids: list[str] | None = None
        if (
            ev_summary.get("existing_run")
            and order_snapshot is None and snapshot_id is None
            and offset == 0
        ):
            delta_ids = list(ev_summary.get("new_to_search_ids") or [])
        return await _page_results(
            ev_summary["search_id"],
            response_policy=response_policy,
            offset=offset,
            reports=report_dicts,
            merged=ev_summary["duplicates_merged"],
            blocked_skipped=ev_summary["blocked_skipped"],
            training_skipped=ev_summary["training_skipped"],
            location_skipped=ev_summary["location_skipped"],
            req_skipped=ev_summary["req_skipped"],
            relevance_skipped=ev_summary.get("relevance_skipped"),
            cv_used=ev_summary["cv_used"],
            new_jobs=ev_summary["new_jobs"],
            order_snapshot=order_snapshot,
            snapshot_id=snapshot_id,
            include_details=include_details,
            delta_job_ids=delta_ids,
            compact=compact,
        )

    async def _saved_response_policy(search_id: str) -> dict[str, Any] | None:
        async with db.connect(settings.db_path) as conn:
            cur = await conn.execute("SELECT stats FROM searches WHERE id=?", (search_id,))
            row = await cur.fetchone()
        if not row or not row["stats"]:
            return None
        try:
            policy = json.loads(row["stats"]).get("response_policy")
        except (TypeError, ValueError):
            return None
        if not isinstance(policy, dict) or policy.get("profile") not in {"compact", "balanced", "wide"}:
            return None
        return _resolve_response_policy(policy["profile"], policy.get("context_window"), policy.get("page_limit"))

    async def _resolve_cv_pin(
        conn,
        *,
        cv_id: str | None = None,
        role_domain: str | None = None,
        query_text: str = "",
        require_explicit: bool = False,
    ) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Resolve/validate (cv_id, canonical role_domain) for a new context.

        Never silently falls back to Engineering Geology when the direction is
        ambiguous. Explicit cv_id+role_domain must agree on the same canonical track.
        Returns (cv_id, role_domain, error_payload).
        """
        from . import cvmanager as cv_mod

        async def _active_cv_choices() -> list[dict[str, Any]]:
            cur = await conn.execute(
                "SELECT id, filename, purpose FROM cvs WHERE COALESCE(doc_type,'cv')='cv' "
                "AND COALESCE(is_active,1)=1 ORDER BY filename"
            )
            out = []
            for r in await cur.fetchall():
                track = cv_mod.domain_track(cv_mod.normalize_domain(r["purpose"]))
                if track in cv_mod.CANONICAL_CV_TRACKS:
                    out.append({
                        "cv_id": r["id"], "filename": r["filename"],
                        "purpose": r["purpose"], "purpose_norm": cv_mod.normalize_domain(r["purpose"]),
                        "role_domain": track,
                    })
            return out

        req_domain = cv_mod.normalize_domain(role_domain)
        req_track = cv_mod.domain_track(req_domain) if req_domain else None
        if req_domain and not req_track:
            return None, None, _error_payload(
                "unknown_role_domain",
                f"unknown role_domain {role_domain!r}; expected engineering_geology or data_engineering",
                next_action="pass role_domain='engineering_geology' or 'data_engineering'",
            )
        choices = await _active_cv_choices()
        if cv_id:
            doc = await db.get_cv(conn, cv_id)
            if not doc:
                return None, None, _error_payload(
                    "unknown_cv_id", f"unknown cv_id {cv_id}",
                    next_action="call list_cvs() and pass one of the two active canonical CVs",
                )
            if (doc.get("doc_type") or "cv") != "cv":
                return None, None, _error_payload(
                    "not_a_cv", f"document {doc['filename']} is '{doc.get('doc_type')}', not a CV",
                    next_action="choose a confirmed doc_type='cv' document via list_cvs()",
                )
            if int(doc.get("is_active") if doc.get("is_active") is not None else 1) != 1:
                return None, None, _error_payload(
                    "inactive_cv_id",
                    f"CV {doc['filename']} is archived/inactive and cannot be used for new work",
                    next_action="call list_cvs() and use one of the two active canonical CVs",
                )
            doc_track = cv_mod.domain_track(cv_mod.normalize_domain(doc.get("purpose")))
            if req_track and doc_track and req_track != doc_track:
                return None, None, _error_payload(
                    "cv_domain_conflict",
                    f"cv_id {cv_id} belongs to {doc_track}, but role_domain={role_domain!r} is {req_track}; "
                    "refusing to mix CVs",
                    next_action="pass a matching cv_id and role_domain (or start a separate context for the other track)",
                    cv_id=cv_id, cv_track=doc_track, requested_role_domain=req_domain,
                    requested_track=req_track,
                )
            resolved_domain = req_domain if req_track and (doc_track in (None, req_track)) else doc_track
            return cv_id, resolved_domain, None
        if req_domain:
            matches = [c for c in choices if c["role_domain"] == req_track]
            # Prefer the exact canonical track purpose over a legacy mapped purpose.
            exact = [c for c in matches if c.get("purpose_norm") == req_track]
            match = (exact or matches or [None])[0]
            if not match:
                return None, None, _error_payload(
                    "no_cv_for_domain",
                    f"no active canonical CV found for role_domain {role_domain!r}",
                    next_action="call list_cvs() and sync/index the canonical CVs",
                    cv_choices=choices,
                )
            return match["cv_id"], req_track, None
        if not choices and not require_explicit:
            # Legacy/test profiles without any active canonical CV keep the old
            # empty-CV path; real profiles have the two canonical CVs above.
            return None, None, None
        if len(choices) == 1 and not require_explicit:
            return choices[0]["cv_id"], choices[0]["role_domain"], None
        if require_explicit:
            missing = ["cv_id", "role_domain"]
            return None, None, _error_payload(
                "needs_cv_selection",
                "a NEW browser-observation context requires explicit cv_id and role_domain; "
                "refusing implicit Engineering Geology fallback",
                next_action=(
                    "call list_cvs(), choose the correct active canonical CV, then pass "
                    "cv_id=... and role_domain='engineering_geology'|'data_engineering' together with search_id"
                ),
                missing_fields=missing, cv_choices=choices,
            )
        inferred = sorted({
            t for t in (cv_mod.domain_track(d) for d in cv_mod.infer_role_domains(query_text)) if t
        })
        if len(inferred) == 1:
            match = next((c for c in choices if c["role_domain"] == inferred[0]), None)
            if match:
                return match["cv_id"], inferred[0], None
            return None, None, _error_payload(
                "no_cv_for_domain", f"no active canonical CV found for inferred domain {inferred[0]}",
                next_action="call list_cvs() and sync/index the two canonical CVs",
                cv_choices=choices,
            )
        return None, None, _error_payload(
            "needs_cv_selection",
            ("ambiguous direction: query text matches multiple CV tracks" if inferred else
             "direction could not be inferred from the query text"),
            next_action=(
                "call list_cvs() and pass cv_id=... and role_domain='engineering_geology'|'data_engineering' "
                "explicitly (no silent Engineering Geology fallback)"
            ),
            inferred_tracks=inferred, cv_choices=choices,
        )

    async def _research_completion(
        conn,
        search_id: str,
        focus_job_ids: list[str] | None = None,
        *,
        queue_offset: int = 0,
        queue_limit: int = 20,
    ) -> dict[str, Any]:
        """Check whether saved search candidates have a CURRENT evidence-based evaluation.

        A current evaluation means match_evaluations has a row for the pinned CV,
        current normalized job description, current applicant-profile version and
        current evidence engine, AND its persisted payload still contains the
        Evidence Matrix rows. This is a workflow gate, not a new scoring system.
        """
        from . import evidence_match as ev_mod

        cur = await conn.execute("SELECT params, stats FROM searches WHERE id=?", (search_id,))
        srow = await cur.fetchone()
        if not srow:
            return {
                "search_id": search_id, "status": "unknown_search_id",
                "next_action": "use a valid search_id returned by search_jobs/submit_job_observations",
            }
        try:
            sp = json.loads(srow["params"] or "{}")
            ss = json.loads(srow["stats"] or "{}")
        except (TypeError, ValueError):
            sp, ss = {}, {}
        sp = sp if isinstance(sp, dict) else {}
        pin = ss.get("cv_pinning") or {}
        cv_id = pin.get("cv_id") or sp.get("cv_id")
        role_domain = pin.get("role_domain") or sp.get("role_domain")
        cur = await conn.execute(
            "SELECT job_id FROM search_results WHERE search_id=? ORDER BY rank", (search_id,),
        )
        stored_ids = [str(r["job_id"]) for r in await cur.fetchall()]
        stored_set = set(stored_ids)
        outside: list[str] = []
        if focus_job_ids:
            target_ids = list(dict.fromkeys(str(j) for j in focus_job_ids if j))
            outside = [j for j in target_ids if j not in stored_set]
        else:
            target_ids = stored_ids
        base: dict[str, Any] = {
            "search_id": search_id,
            "cv_id": cv_id,
            "role_domain": role_domain,
            "scope": "focus_job_ids" if focus_job_ids else "all_search_jobs",
            "stored_jobs": len(stored_ids),
            "focus_total": len(target_ids),
            "outside_search_job_ids": outside[:20],
            "evaluated_current": 0,
            "insufficient_evidence_total": 0,
            "unevaluated_total": 0,
            "stale_or_wrong_cv_total": 0,
            "missing_evidence_total": 0,
            "insufficient_evidence_job_ids": [],
            "unevaluated_job_ids": [],
            "stale_or_wrong_cv_job_ids": [],
            "missing_evidence_job_ids": [],
            "already_applied_jobs": 0,
        }
        if not cv_id:
            base.update({
                "status": "needs_cv_pin",
                "next_action": "pin cv_id/role_domain on search_jobs or pass explicit cv_id when creating the context",
            })
            return base
        if not target_ids:
            base.update({
                "status": "empty", "note": "no saved jobs in this scope",
                "next_action": "save promising browser findings with submit_job_observations(search_id=..., cv_id=..., role_domain=...)",
            })
            return base
        cv_doc = await db.get_cv(conn, cv_id)
        if not cv_doc or (cv_doc.get("doc_type") or "cv") != "cv" or int(cv_doc.get("is_active") if cv_doc.get("is_active") is not None else 1) != 1:
            base.update({
                "status": "invalid_cv",
                "next_action": "call list_cvs() and use one of the two active canonical CVs",
            })
            return base
        from . import evaluation as eval_mod

        applicant = eval_mod._applicant_with_owner_profile(settings)
        cv_text = cv_doc.get("full_text") or ""
        profile = ev_mod.build_competence_profile(
            applicant,
            {"id": cv_doc.get("id"), "filename": cv_doc.get("filename")},
            cv_text,
            profile_id=settings.profile_id,
        )
        cv_sha = profile["cv_sha256"]
        pv = str(profile["profile_version"] or "")
        marks = ",".join("?" * len(target_ids))
        cur = await conn.execute(
            f"SELECT id, description FROM jobs WHERE id IN ({marks})", target_ids,  # noqa: S608
        )
        jobs_map = {str(r["id"]): (r["description"] or "") for r in await cur.fetchall()}
        cur = await conn.execute(
            f"""SELECT job_id, desc_sha256, cv_sha256, profile_version, engine_version, payload
                FROM match_evaluations WHERE job_id IN ({marks})
                ORDER BY updated_at DESC""",  # noqa: S608
            target_ids,
        )
        evals_by_job: dict[str, list[dict[str, Any]]] = {}
        for r in await cur.fetchall():
            evals_by_job.setdefault(str(r["job_id"]), []).append(dict(r))
        cur = await conn.execute(
            f"SELECT DISTINCT job_id, status FROM applications WHERE job_id IN ({marks})",  # noqa: S608
            target_ids,
        )
        applied: set[str] = set()
        for r in await cur.fetchall():
            if str(r["status"] or "").lower() not in ("withdrawn", "rejected", "closed"):
                applied.add(str(r["job_id"]))
        unevaluated: list[str] = []
        stale: list[str] = []
        missing_evidence: list[str] = []
        insufficient_evidence: list[str] = []
        evaluated_current = 0
        for jid in target_ids:
            desc = jobs_map.get(jid)
            rows = evals_by_job.get(jid) or []
            if desc is None:
                stale.append(jid)
                continue
            desc_clean = clean_description(desc)
            desc_sha = ev_mod._sha(ev_mod.norm_text(desc_clean))
            raw_desc_sha = ev_mod._sha(ev_mod.norm_text(desc))
            current = None
            matched_rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for er in rows:
                if (
                    er.get("desc_sha256") in (desc_sha, raw_desc_sha)
                    and er.get("cv_sha256") == cv_sha
                    and str(er.get("profile_version") or "") == pv
                    and er.get("engine_version") == ev_mod.ENGINE_VERSION
                ):
                    try:
                        ep = json.loads(er.get("payload") or "{}")
                    except (TypeError, ValueError):
                        ep = {}
                    matched_rows.append((er, ep if isinstance(ep, dict) else {}))
            semantic_rows = [pair for pair in matched_rows if pair[1].get("semantic_used")]
            if semantic_rows:
                semantic_rows.sort(key=lambda pair: str(pair[0].get("updated_at") or ""))
                current = semantic_rows[-1][0]
            elif matched_rows:
                current = matched_rows[-1][0]
            if current is None:
                if rows:
                    stale.append(jid)
                else:
                    unevaluated.append(jid)
                continue
            try:
                payload = json.loads(current.get("payload") or "{}")
            except (TypeError, ValueError):
                payload = {}
            scoring = payload.get("scoring") or {}
            mstatus = scoring.get("match_status") or payload.get("match_status")
            matrix_rows = list(payload.get("rows") or []) + list(payload.get("conditions") or [])
            # insufficient_evidence is counted even when a partial matrix exists
            # (e.g. NuEPOS): a non-empty rows array must never mask it.
            if mstatus == "insufficient_evidence" and (
                scoring.get("insufficient_reasons")
                or scoring.get("missing_information")
                or payload.get("desc_info")
                or not matrix_rows
            ):
                evaluated_current += 1
                insufficient_evidence.append(jid)
                continue
            if not matrix_rows:
                missing_evidence.append(jid)
                continue
            evaluated_current += 1
        base.update({
            "evaluated_current": evaluated_current,
            "insufficient_evidence_total": len(insufficient_evidence),
            "insufficient_evidence_job_ids": insufficient_evidence[:20],
            "unevaluated_total": len(unevaluated),
            "stale_or_wrong_cv_total": len(stale),
            "missing_evidence_total": len(missing_evidence),
            "unevaluated_job_ids": unevaluated[:20],
            "stale_or_wrong_cv_job_ids": stale[:20],
            "missing_evidence_job_ids": missing_evidence[:20],
            "already_applied_jobs": len(applied & set(target_ids)),
            "scope_jobs": len(target_ids),
        })

        # ---- Search-wide coverage vs focus completeness (v0.5.13) ----------
        # Preserve completion_check's focus contract, but never let a 7-job
        # shortlist read as "all 237 checked" or hide raw page findings that
        # never reached search_results. Every actually captured card is
        # reconciled against stored jobs/evaluations/applications with counts.
        from . import findings as findings_mod

        async def _chunk_rows(sql_prefix: str, ids: list[str], suffix: str = "") -> list[dict[str, Any]]:
            rows_out: list[dict[str, Any]] = []
            for start in range(0, len(ids), 350):
                part = ids[start:start + 350]
                if not part:
                    continue
                marks = ",".join("?" * len(part))
                cur_c = await conn.execute(
                    f"{sql_prefix} ({marks}){suffix}", part,  # noqa: S608
                )
                rows_out.extend(dict(r) for r in await cur_c.fetchall())
            return rows_out

        stored_meta: dict[str, dict[str, Any]] = {}
        for r in await _chunk_rows(
            "SELECT id,title,company,location_text,url,source,source_job_id,"
            "salary_raw,salary_min,salary_max,salary_period,extra,"
            "COALESCE(description,'') AS description FROM jobs WHERE id IN",
            stored_ids,
        ):
            stored_meta[str(r["id"])] = r
        all_evals_by_job: dict[str, list[dict[str, Any]]] = {}
        for r in await _chunk_rows(
            "SELECT job_id,desc_sha256,cv_sha256,profile_version,engine_version,payload "
            "FROM match_evaluations WHERE job_id IN",
            stored_ids, " ORDER BY updated_at DESC",
        ):
            all_evals_by_job.setdefault(str(r["job_id"]), []).append(r)
        all_applied_ids: set[str] = set()
        for r in await _chunk_rows(
            "SELECT job_id,status FROM applications WHERE job_id IN", stored_ids,
        ):
            if str(r["status"] or "").lower() not in ("withdrawn", "rejected", "closed"):
                all_applied_ids.add(str(r["job_id"]))

        search_eval_ids: set[str] = set()
        search_insufficient_ids: set[str] = set()
        search_missing_ids: set[str] = set()
        search_unreviewed_ids: list[str] = []
        current_eval_payloads: dict[str, dict[str, Any]] = {}
        for jid in stored_ids:
            if jid in all_applied_ids:
                continue
            meta = stored_meta.get(jid)
            if not meta:
                search_unreviewed_ids.append(jid)
                continue
            desc_all = meta.get("description") or ""
            clean_all = clean_description(desc_all)
            sha_all = ev_mod._sha(ev_mod.norm_text(clean_all))
            raw_sha_all = ev_mod._sha(ev_mod.norm_text(desc_all))
            matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for er in all_evals_by_job.get(jid) or []:
                if not (
                    er.get("desc_sha256") in (sha_all, raw_sha_all)
                    and er.get("cv_sha256") == cv_sha
                    and str(er.get("profile_version") or "") == pv
                    and er.get("engine_version") == ev_mod.ENGINE_VERSION
                ):
                    continue
                try:
                    epayload = json.loads(er.get("payload") or "{}")
                except (TypeError, ValueError):
                    epayload = {}
                matches.append((er, epayload if isinstance(epayload, dict) else {}))
            # Prefer a verified semantic assessment over a later deterministic
            # recalculation on the same data; automatic recomputation must never
            # destroy or supersede a saved agent-verified evaluation.
            matches.sort(key=lambda pair: (
                0 if pair[1].get("semantic_used") else 1,
                str(pair[0].get("updated_at") or ""),
            ), reverse=False)
            semantic_matches = [p for p in matches if p[1].get("semantic_used")]
            chosen_pair = semantic_matches[-1] if semantic_matches else (matches[-1] if matches else None)
            if chosen_pair is None:
                search_unreviewed_ids.append(jid)
                continue
            current_row, cur_payload = chosen_pair
            current_eval_payloads[jid] = cur_payload
            cur_scoring = cur_payload.get("scoring") or {}
            cur_mstatus = cur_scoring.get("match_status") or cur_payload.get("match_status")
            cur_rows = list(cur_payload.get("rows") or []) + list(cur_payload.get("conditions") or [])
            if cur_mstatus == "insufficient_evidence" and (
                cur_scoring.get("insufficient_reasons")
                or cur_scoring.get("missing_information")
                or cur_payload.get("desc_info")
                or not cur_rows
            ):
                search_eval_ids.add(jid)
                search_insufficient_ids.add(jid)
            elif not cur_rows:
                search_missing_ids.add(jid)
                search_unreviewed_ids.append(jid)
            else:
                search_eval_ids.add(jid)

        snaps = await findings_mod.list_search_snapshots(conn, search_id)
        page_issues = await findings_mod.list_page_issues(conn, search_id)
        raw_cards: dict[str, dict[str, Any]] = {}
        duplicate_links_collapsed = 0
        for snap in snaps:
            spayload = snap.get("payload") or {}
            duplicate_links_collapsed += int(spayload.get("duplicate_links_collapsed") or 0)
            for entry in spayload.get("cards") or []:
                if not isinstance(entry, dict):
                    continue
                fp = findings_mod.fingerprint_by_lookup(entry)
                item = raw_cards.get(fp)
                if item is None:
                    item = {
                        "fingerprint": fp,
                        "title": entry.get("title"),
                        "company": entry.get("company"),
                        "url": entry.get("url") or entry.get("apply_url"),
                        "external_id": entry.get("external_id") or entry.get("source_job_id"),
                        "outcomes": {},
                    }
                    raw_cards[fp] = item
                item["outcomes"].update(entry.get("outcomes") or {})
        raw_counts = {
            "evaluated": 0, "stored_preliminary": 0, "skipped": 0,
            "previously_applied": 0, "unresolved": 0, "pending": 0,
        }
        raw_pending: list[dict[str, Any]] = []
        raw_unresolved: list[dict[str, Any]] = []
        linked_job_ids: set[str] = set()
        raw_skip_context: dict[str, dict[str, Any]] = {}
        promising_boundary: dict[str, dict[str, Any]] = {}
        for card in raw_cards.values():
            out = (card.get("outcomes") or {}).get(search_id)
            if not isinstance(out, dict):
                out = {}
            outcome = str(out.get("outcome") or "").strip().lower()
            jid = str(out.get("job_id") or "")
            if jid:
                linked_job_ids.add(jid)
                raw_skip_context[jid] = {
                    "outcome": outcome, "skip_reason": out.get("skip_reason"),
                    "status": out.get("status"), "rationale": out.get("rationale"),
                }
            ref = {
                "job_id": jid or None,
                "title": card.get("title"),
                "company": card.get("company"),
                "url": card.get("url"),
                "external_id": card.get("external_id"),
            }
            if not outcome:
                raw_counts["pending"] += 1
                raw_pending.append({**ref, "reason": "captured but not imported/evaluated"})
            elif outcome in ("stored", "linked_existing"):
                if jid and jid in search_eval_ids:
                    raw_counts["evaluated"] += 1
                elif jid and jid in all_applied_ids:
                    raw_counts["previously_applied"] += 1
                else:
                    raw_counts["stored_preliminary"] += 1
            elif outcome == "previously_applied":
                raw_counts["previously_applied"] += 1
            elif outcome == "skipped":
                if out.get("skip_reason"):
                    raw_counts["skipped"] += 1
                else:
                    raw_counts["unresolved"] += 1
                    raw_unresolved.append({**ref, "reason": "skipped without an explicit reason"})
            else:
                raw_counts["unresolved"] += 1
                raw_unresolved.append({
                    **ref,
                    "reason": out.get("reason") or out.get("rationale") or "unresolved import",
                })
            if _boundary_role(card.get("title")):
                if outcome in ("", "error", "unresolved") or (
                    outcome == "skipped" and out.get("skip_reason") in ("query_mismatch", "requirements_gap", None, "")
                ):
                    key = jid or card.get("url") or card.get("fingerprint")
                    promising_boundary.setdefault(str(key), {
                        **ref,
                        "reason": (
                            f"boundary role with {outcome or 'pending'}"
                            + (f" ({out.get('skip_reason')})" if out.get("skip_reason") else "")
                        ),
                    })
            if jid and outcome in ("stored", "linked_existing") and jid not in search_eval_ids and jid not in all_applied_ids:
                meta = stored_meta.get(jid) or {}
                if _boundary_role(meta.get("title") or card.get("title"), meta.get("description")):
                    promising_boundary.setdefault(jid, {
                        **ref,
                        "reason": "boundary role saved to search but no current evaluation",
                    })
        for jid in search_unreviewed_ids:
            meta = stored_meta.get(jid) or {}
            if _boundary_role(meta.get("title"), meta.get("description")):
                promising_boundary.setdefault(jid, {
                    "job_id": jid,
                    "title": meta.get("title"),
                    "company": meta.get("company"),
                    "url": meta.get("url"),
                    "source": meta.get("source"),
                    "external_id": meta.get("source_job_id"),
                    "reason": "boundary role stored but not currently evaluated",
                })

        # ---- v0.5.14: preliminary decision for EVERY available unique position
        all_ids = list(dict.fromkeys(stored_ids + sorted(linked_job_ids)))
        jobs_meta_all: dict[str, dict[str, Any]] = dict(stored_meta)
        missing_meta_ids = [jid for jid in all_ids if jid not in jobs_meta_all]
        if missing_meta_ids:
            for r in await _chunk_rows(
                "SELECT id,title,company,location_text,url,source,source_job_id,"
                "salary_raw,salary_min,salary_max,salary_period,extra,"
                "COALESCE(description,'') AS description FROM jobs WHERE id IN",
                missing_meta_ids,
            ):
                jobs_meta_all[str(r["id"])] = r
        extra_applied = await _chunk_rows(
            "SELECT job_id,status FROM applications WHERE job_id IN", all_ids,
        )
        for r in extra_applied:
            if str(r["status"] or "").lower() not in ("withdrawn", "rejected", "closed"):
                all_applied_ids.add(str(r["job_id"]))
        missing_eval_ids = [jid for jid in all_ids if jid not in all_evals_by_job]
        if missing_eval_ids:
            for r in await _chunk_rows(
                "SELECT job_id,desc_sha256,cv_sha256,profile_version,engine_version,payload "
                "FROM match_evaluations WHERE job_id IN",
                missing_eval_ids, " ORDER BY updated_at DESC",
            ):
                all_evals_by_job.setdefault(str(r["job_id"]), []).append(r)

        _safe_sid = search_id.replace("'", "''")
        rank_rows = await _chunk_rows(
            "SELECT job_id,score,rank FROM search_results WHERE job_id IN",
            all_ids, f" AND search_id='{_safe_sid}'",
        )
        rank_info = {str(r["job_id"]): r for r in rank_rows}
        all_current_payloads: dict[str, dict[str, Any]] = dict(current_eval_payloads)
        previous_payloads: dict[str, list[dict[str, Any]]] = {}
        for jid in all_ids:
            meta = jobs_meta_all.get(jid) or {}
            desc_all = meta.get("description") or ""
            clean_all = clean_description(desc_all)
            sha_all = ev_mod._sha(ev_mod.norm_text(clean_all))
            raw_sha_all = ev_mod._sha(ev_mod.norm_text(desc_all))
            decoded: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for er in all_evals_by_job.get(jid) or []:
                try:
                    ep = json.loads(er.get("payload") or "{}")
                except (TypeError, ValueError):
                    ep = {}
                if not isinstance(ep, dict):
                    ep = {}
                decoded.append((er, ep))
            previous_payloads[jid] = [
                {"payload": ep, "updated_at": er.get("updated_at"), "engine_version": er.get("engine_version")}
                for er, ep in decoded
            ]
            candidates = [
                (er, ep) for er, ep in decoded
                if (
                    er.get("desc_sha256") in (sha_all, raw_sha_all)
                    and er.get("cv_sha256") == cv_sha
                    and str(er.get("profile_version") or "") == pv
                    and er.get("engine_version") == ev_mod.ENGINE_VERSION
                    and (
                        (list(ep.get("rows") or []) + list(ep.get("conditions") or []))
                        or (
                            ((ep.get("scoring") or {}).get("match_status") or ep.get("match_status"))
                            == "insufficient_evidence"
                            and (
                                (ep.get("scoring") or {}).get("insufficient_reasons")
                                or (ep.get("scoring") or {}).get("missing_information")
                                or ep.get("desc_info")
                            )
                        )
                    )
                )
            ]
            if candidates:
                sem = [p for p in candidates if p[1].get("semantic_used")]
                if sem:
                    sem.sort(key=lambda pair: str(pair[0].get("updated_at") or ""))
                    all_current_payloads[jid] = sem[-1][1]
                else:
                    candidates.sort(key=lambda pair: str(pair[0].get("updated_at") or ""))
                    all_current_payloads[jid] = candidates[-1][1]

        selection_jobs: list[dict[str, Any]] = []
        eval_info: dict[str, dict[str, Any]] = {}
        for jid in all_ids:
            meta = dict(jobs_meta_all.get(jid) or {})
            rk = rank_info.get(jid) or {}
            meta["id"] = jid
            meta["search_rank"] = int(rk.get("rank") or 100000 + all_ids.index(jid))
            meta["search_score"] = rk.get("score")
            selection_jobs.append(meta)
            payload = all_current_payloads.get(jid)
            summary: dict[str, Any] = {}
            if payload:
                sc = payload.get("scoring") or {}
                summary = {
                    "candidate_match": sc.get("candidate_match"),
                    "match_status": sc.get("match_status"),
                    "confidence": (payload.get("confidence") or {}).get("confidence"),
                    "opportunity_confirmed": None,
                }
            eval_info[jid] = {
                "summary": summary,
                "current": payload is not None,
                "previous_payloads": previous_payloads.get(jid) or [],
            }
        # Applications matched through verified cross-board identities (different
        # URL/job row, same submitted vacancy) must never re-enter the queue as a
        # new opportunity. Keep rejected/withdrawn/failed attempts out of this
        # active-application exclusion, matching evaluation's history rules.
        try:
            history_by_job = await db.history_summaries(conn, selection_jobs)
        except Exception:  # noqa: BLE001 - history matching must not break completion checks
            history_by_job = {}
        active_app_statuses = {"submitted", "interview", "offer", "planned", "applying"}
        for jid, hist in history_by_job.items():
            if not isinstance(hist, dict):
                continue
            matches = list(hist.get("confirmed_matches") or []) + list(hist.get("evidence_matches") or [])
            if any(str(m.get("status") or "").lower() in active_app_statuses for m in matches):
                all_applied_ids.add(str(jid))
        known_ids: set[str] | None = set()
        fixed_queue_ids: set[str] | None = None
        try:
            prev_sel_row = await conn.execute(
                "SELECT payload FROM response_snapshots WHERE id=? AND kind='selection'",
                (f"sel_{search_id}",),
            )
            prev_sel_row = await prev_sel_row.fetchone()
        except Exception:  # noqa: BLE001
            prev_sel_row = None
        if prev_sel_row is not None:
            try:
                prev_sel = json.loads(prev_sel_row["payload"] or "{}")
            except (TypeError, ValueError, KeyError, IndexError):
                prev_sel = {}
            if isinstance(prev_sel, dict) and prev_sel.get("schema") == "selection-v0.5.14":
                fixed_queue_ids = {str(x) for x in prev_sel.get("queue_ids") or [] if x}
                known_ids = {
                    str(d.get("job_id")) for d in prev_sel.get("decisions") or []
                    if isinstance(d, dict) and d.get("job_id")
                }
        selection_state = selection_mod.build_selection_state(
            search_id=search_id,
            jobs=selection_jobs,
            evaluations_current=set(all_current_payloads),
            evaluation_info=eval_info,
            applied_ids=all_applied_ids,
            query=sp.get("query"),
            role_domain=role_domain,
            raw_context=raw_skip_context,
            fixed_queue_ids=fixed_queue_ids,
            known_ids=known_ids,
        )
        await db.save_response_snapshot(
            conn, "selection", selection_state, snapshot_id=f"sel_{search_id}",
        )
        queue_items_all = list(selection_state.get("queue") or [])
        queue_page = selection_mod.paginate_queue(
            queue_items_all, offset=queue_offset, limit=queue_limit,
        )
        promising_list = queue_page.get("items") or []
        # Old consumers expect a compact flat list of pending boundary items.
        old_boundary_items = [
            {
                "job_id": x.get("job_id"), "title": x.get("title"),
                "company": x.get("company"), "url": x.get("url"),
                "source": x.get("source"), "external_id": x.get("external_id"),
                "reason": x.get("reason"), "basis": x.get("basis"),
                "next_step": x.get("next_step"),
            }
            for x in promising_list
        ]

        unavailable_pages: list[dict[str, Any]] = [
            {
                "source": x.get("source"), "page_url": x.get("page_url"),
                "status": x.get("status"), "reason": x.get("reason"),
                "method": x.get("method"),
            }
            for x in page_issues
        ]
        for src, rep_item in (ss.get("providers") or {}).items():
            if not isinstance(rep_item, dict):
                continue
            st = str(rep_item.get("status") or "").lower()
            if st and st not in ("ok", "empty", "skipped_by_domain", "not_configured"):
                unavailable_pages.append({
                    "source": src, "status": st,
                    "reason": rep_item.get("error") or rep_item.get("browser_fallback"),
                    "method": rep_item.get("method"),
                })

        raw_capture_available = bool(snaps)
        raw_pending_count = len(raw_pending)
        raw_unresolved_count = len(raw_unresolved)
        all_findings_accounted = bool(
            raw_capture_available and raw_pending_count == 0 and raw_unresolved_count == 0
        )
        focus_scope = bool(focus_job_ids)
        scope_all_covered = set(stored_ids) <= set(target_ids) and not focus_scope
        queue_total = int(queue_page.get("total") or 0)
        selection_complete = queue_total == 0
        search_coverage_complete = bool(
            scope_all_covered
            and not search_missing_ids
            and selection_complete
        )
        zero_loss_proven = bool(
            all_findings_accounted
            and search_coverage_complete
            and not unavailable_pages
            and len(search_insufficient_ids) == 0
        )
        if raw_pending_count or raw_unresolved_count:
            coverage_status = "needs_reconciliation"
        elif not raw_capture_available:
            coverage_status = "unknown_no_raw_capture"
        elif not zero_loss_proven:
            coverage_status = "partial"
        else:
            coverage_status = "complete"
        if raw_pending_count or raw_unresolved_count:
            full_search_status = "needs_reconciliation"
        elif queue_total > 0:
            full_search_status = "needs_selection_review"
        elif not all_findings_accounted:
            full_search_status = "unknown_coverage"
        elif unavailable_pages or search_insufficient_ids or not scope_all_covered:
            full_search_status = "partial_external_or_missing_data"
        else:
            full_search_status = "complete"
        coverage_block = {
            "scope": "focus_job_ids" if focus_scope else "all_search_jobs",
            "focus_total": len(target_ids),
            "stored_jobs": len(stored_ids),
            "search_evaluated_current": len(search_eval_ids),
            "search_insufficient_evidence_total": len(search_insufficient_ids),
            "search_missing_evidence_total": len(search_missing_ids),
            "unreviewed_stored_total": len(search_unreviewed_ids),
            "unreviewed_sample_job_ids": search_unreviewed_ids[:20],
            "raw_capture_available": raw_capture_available,
            "raw_snapshots": len(snaps),
            "raw_cards_total": len(raw_cards),
            "raw_duplicate_links_collapsed": duplicate_links_collapsed,
            "raw_decision_counts": raw_counts,
            "raw_findings_pending": raw_pending_count,
            "raw_findings_unresolved": raw_unresolved_count,
            "raw_pending_sample": raw_pending[:20],
            "raw_unresolved_sample": raw_unresolved[:20],
            "all_findings_accounted": all_findings_accounted,
            "search_coverage_complete": search_coverage_complete,
            "zero_loss_proven": zero_loss_proven,
            "loss_check_scope": (
                "raw page captures reconciled" if raw_capture_available
                else "unknown — no raw page captures saved for this search"
            ),
            "candidate_triage": {
                "total_unique_positions": int(selection_state.get("total_unique") or 0),
                "decision_counts": selection_state.get("decision_counts") or {},
                "queue_total": queue_total,
                "queue_page": {
                    k: queue_page.get(k) for k in (
                        "total", "offset", "limit", "returned", "has_more",
                        "next_offset", "next_action",
                    )
                },
                "selection_complete": selection_complete,
                "policy": selection_state.get("selection_policy") or {},
            },
            "coverage_breakdown": {
                "site_coverage": {
                    "status": "external_gaps" if unavailable_pages else "complete_for_visited_sources",
                    "unavailable_pages_count": len(unavailable_pages),
                },
                "finding_accounting": {
                    "status": "accounted" if all_findings_accounted else (
                        "needs_reconciliation" if raw_capture_available else "unknown_no_raw_capture"
                    ),
                    "raw_cards_total": len(raw_cards),
                    "pending": raw_pending_count,
                    "unresolved": raw_unresolved_count,
                },
                "candidate_selection": {
                    "status": "complete" if selection_complete else "queue_pending",
                    "total_unique": int(selection_state.get("total_unique") or 0),
                    "queue_remaining": queue_total,
                    "queue_target": [selection_mod.SELECTION_QUEUE_TARGET_MIN, selection_mod.SELECTION_QUEUE_TARGET_MAX],
                },
                "evaluation_quality": {
                    "status": "complete" if not unevaluated and not stale and not missing_evidence else "focus_needs_evaluation",
                    "focus_evaluated_current": evaluated_current,
                    "search_evaluated_current": len(search_eval_ids),
                    "insufficient_evidence": len(search_insufficient_ids),
                    "semantic_current_focus": sum(
                        1 for jid in target_ids
                        if (current_eval_payloads.get(jid) or {}).get("semantic_used")
                    ),
                },
            },
            "promising_boundary_unverified_count": queue_total,
            "promising_boundary_unverified": old_boundary_items,
            "unavailable_pages_count": len(unavailable_pages),
            "unavailable_pages": unavailable_pages[:20],
            "coverage_status": coverage_status,
            "full_search_status": full_search_status,
            "note": (
                "completion_check status describes the requested focus_job_ids only; "
                "research_coverage reports the full search scope, selection queue, finding accounting "
                "and raw page-card coverage separately. A focus shortlist does not imply every "
                "available vacancy was screened or evaluated."
            ),
        }
        base.update({
            "search_stored_jobs": len(stored_ids),
            "search_evaluated_current": len(search_eval_ids),
            "unreviewed_stored_total": len(search_unreviewed_ids),
            "raw_cards_total": len(raw_cards),
            "raw_capture_available": raw_capture_available,
            "raw_findings_pending": raw_pending_count,
            "raw_findings_unresolved": raw_unresolved_count,
            "all_findings_accounted": all_findings_accounted,
            "coverage_status": coverage_status,
            "coverage_complete": zero_loss_proven,
            "zero_loss_proven": zero_loss_proven,
            "loss_check_scope": coverage_block["loss_check_scope"],
            "full_search_status": full_search_status,
            "selection_summary": {
                "total_unique_positions": int(selection_state.get("total_unique") or 0),
                "decision_counts": selection_state.get("decision_counts") or {},
                "queue_total": queue_total,
                "queue_complete": selection_complete,
                "policy": selection_state.get("selection_policy") or {},
            },
            "promising_boundary_unverified_count": queue_total,
            "promising_boundary_unverified": old_boundary_items,
            "promising_boundary_queue": queue_page,
            "unavailable_pages_count": len(unavailable_pages),
            "unavailable_pages": unavailable_pages[:20],
            "research_coverage": coverage_block,
        })
        if focus_scope:
            if unevaluated or stale or missing_evidence:
                need = (unevaluated + stale + missing_evidence)[:10]
                base.update({
                    "status": "needs_evaluation",
                    "next_action": (
                        "call evaluate_jobs(search_id=%r, job_ids=%r) for these jobs (read full JDs first) "
                        "and persist the Evidence Matrix; do NOT present them as Ready to Apply or "
                        "Promising-verified until research_completion.status == 'complete'"
                        % (search_id, need)
                    ),
                    "note": (
                        "All jobs presented as Ready to Apply or Promising — Verification Required must have a "
                        "current evidence-based evaluation for the pinned CV. Unevaluated jobs may be filtered out "
                        "as clearly irrelevant, but any shortlisted job must be evaluated."
                    ),
                })
            else:
                base.update({"status": "complete", "next_action": None})
        else:
            # Full-search completion is based on the preliminary decision queue:
            # low-priority decisions are complete triage outcomes and do not each
            # require a full semantic evaluation.
            base["search_scope_complete"] = bool(
                queue_total == 0 and not raw_pending_count and not raw_unresolved_count
            )
            if raw_pending_count or raw_unresolved_count:
                base.update({
                    "status": "needs_reconciliation",
                    "next_action": (
                        "Re-import unresolved captured raw cards with submit_job_observations(search_id=...) "
                        "or record a concrete skip reason, then re-run completion_check."
                    ),
                })
            elif queue_total > 0:
                base.update({
                    "status": "needs_selection_review",
                    "next_action": (
                        f"paginate the full queue via evaluate_jobs(search_id={search_id!r}, "
                        f"completion_check=True, queue_offset={queue_page.get('offset')}, "
                        f"queue_limit={queue_page.get('limit')}) until has_more=false, then read full JDs "
                        "and evaluate every unique queued job with Evidence Matrix; re-check until queue_total=0"
                    ),
                })
            else:
                # Selection queue drained; remaining positions have explicit
                # low_priority/duplicate/exclusion decisions. Site gaps and
                # insufficient-description counts stay reported separately above.
                base.update({"status": "complete", "next_action": None})
        if raw_pending_count or raw_unresolved_count:
            reconcile_action = (
                "Raw page findings remain pending/unresolved for this search. Re-import the captured "
                "cards with submit_job_observations/search_id or retry unresolved external IDs/URLs "
                "before claiming complete coverage; see research_coverage.raw_pending_sample and "
                "raw_unresolved_sample."
            )
            if base.get("status") == "complete":
                base.update({
                    "status": "needs_reconciliation",
                    "next_action": reconcile_action,
                    "note": (
                        "The focus shortlist is evaluated, but captured raw findings are not all "
                        "accounted for; completion requires explicit decisions for every captured card."
                    ),
                })
            else:
                base["coverage_next_action"] = reconcile_action
        return base

    async def _page_results(
        search_id: str,
        response_policy: dict[str, Any],
        offset: int = 0,
        reports: list[dict] | None = None,
        merged: int | None = None,
        blocked_skipped: int | None = None,
        training_skipped: int | None = None,
        location_skipped: int | None = None,
        req_skipped: int | None = None,
        relevance_skipped: int | None = None,
        cv_used: str | None = None,
        new_jobs: int | None = None,
        order_snapshot: list[str] | None = None,
        snapshot_id: str | None = None,
        include_details: bool = False,
        delta_job_ids: list[str] | None = None,
        compact: bool = True,
    ) -> dict:
        limit = response_policy["page_limit"]

        def _compact_brief(brief: dict[str, Any], max_chars: int = 120) -> dict[str, Any]:
            b = dict(brief)
            for k in (
                "title", "company", "location_text", "description_excerpt",
                "posted_by_reason", "location_reason", "salary_evidence",
            ):
                v = b.get(k)
                if isinstance(v, str) and len(v) > max_chars:
                    b[k] = v[:max_chars] + "…"
            return b

        async with db.connect(settings.db_path) as conn:
            loaded_scope: str | None = None
            loaded_overall: int | None = None
            if order_snapshot is None and snapshot_id:
                loaded = await db.get_response_snapshot(conn, snapshot_id, "search_order")
                if loaded and loaded.get("search_id") == search_id:
                    order_snapshot = [str(x) for x in (loaded.get("order") or []) if isinstance(x, str)]
                    loaded_scope = loaded.get("scope") if isinstance(loaded.get("scope"), str) else None
                    if isinstance(loaded.get("overall_total"), int):
                        loaded_overall = loaded["overall_total"]
                elif loaded is None:
                    return _error_payload(
                        "unknown_search_cursor",
                        f"search snapshot {snapshot_id} not found",
                        next_action="call search_jobs(search_id=...) without cursor to restart from the start",
                        retryable=False,
                    )
                else:
                    return _error_payload(
                        "incompatible_cursor",
                        f"search snapshot {snapshot_id} belongs to search_id {loaded.get('search_id')!r}, not {search_id!r}",
                        next_action=(
                            "restart pagination for this search_id without cursor, or use the "
                            "search_id stored in the cursor"
                        ),
                        retryable=False,
                    )
            if delta_job_ids is not None:
                full_order = _dedupe_ids(x for x in delta_job_ids if isinstance(x, str))
                page_total = len(full_order)
                scope = "new_in_query"
                overall_total = len(await db.get_search_result_ids(conn, search_id))
                snap_id = (
                    await db.save_response_snapshot(conn, "search_order", {
                        "search_id": search_id, "order": full_order,
                        "scope": scope, "overall_total": overall_total,
                    })
                    if full_order else None
                )
            elif order_snapshot is not None:
                full_order = _dedupe_ids(x for x in order_snapshot if isinstance(x, str))
                page_total = len(full_order)
                overall_total = loaded_overall if loaded_overall is not None else page_total
                scope = loaded_scope or "search_page"
                snap_id = snapshot_id
            else:
                full_order = _dedupe_ids(await db.get_search_result_ids(conn, search_id))
                page_total = len(full_order)
                overall_total = page_total
                scope = "search_page"
                snap_id = (
                    await db.save_response_snapshot(conn, "search_order", {
                        "search_id": search_id, "order": full_order,
                        "scope": scope, "overall_total": overall_total,
                    })
                    if full_order else None
                )
            page_ids = full_order[offset: offset + limit] if offset < page_total else []
            rows = await db.get_search_results_for_ids(conn, search_id, page_ids)
            cur_s = await conn.execute("SELECT stats FROM searches WHERE id=?", (search_id,))
            srow = await cur_s.fetchone()
            saved_stats = json.loads(srow["stats"] or "{}") if srow and srow["stats"] else {}
            channel = await _channel_stats(conn, search_id)
            source_coverage_full, coverage_summary = _aggregate_source_coverage(
                saved_stats, channel.get("unique_jobs_by_source") or {}
            )
            raw_reports = reports if reports is not None else list((saved_stats.get("providers") or {}).values())
            if compact:
                source_cov_out = _lean_source_coverage(source_coverage_full)
                reports_out = []
                coverage_out = []
            elif include_details:
                source_cov_out = source_coverage_full
                reports_out = raw_reports
                coverage_out = saved_stats.get("coverage") or []
            else:
                source_cov_out = _compact_source_coverage(source_coverage_full)
                reports_out = _compact_reports(raw_reports)
                coverage_out = _compact_coverage_queries(saved_stats.get("coverage"))

            # Useful records always win the byte budget. Diagnostics are attached
            # only after the records for this page are chosen, in strict priority
            # order, with compact fallbacks and an explicit omission marker.
            compact_diag: dict[str, Any] = {}
            full_diag: dict[str, Any] = {}
            compact_diag_fallback: dict[str, Any] = {}
            out: dict[str, Any] = {
                "active_profile": {"id": settings.profile_id, "display_name": settings.profile_name},
                "search_id": search_id,
                "total": overall_total,
                "returned": 0,
                "offset": offset,
                "limit": limit,
                "results_scope": scope,
                "page_total": page_total,
                "overall_total": overall_total,
                "scope_total": page_total,
                "scope_note": (
                    "total/overall_total = all jobs in this search_id; "
                    "page_total/scope_total = records available in this response scope"
                ),
                "showing": f"0 of {page_total}",
                "has_more": False,
                "next_offset": None,
                "next_cursor": None,
                "truncated": False,
                "page_limited_by_budget": False,
                "compact": bool(compact),
                "response_policy": response_policy,
                "cv_used": cv_used or saved_stats.get("cv_used"),
                "cv_pinning": saved_stats.get("cv_pinning"),
                "results": [],
                "coverage": [],
                "source_coverage": [],
                "provider_reports": [],
                "hints": list(_SHORT_HINTS),
                "details_available": True,
            }
            if compact:
                compact_diag = {
                    "source_coverage": _lean_source_coverage(source_coverage_full),
                    "coverage_summary": coverage_summary,
                    "unique_jobs_by_channel": channel,
                    "cv_pinning": _compact_pinning(saved_stats.get("cv_pinning")),
                    "active_profile": {"id": settings.profile_id, "display_name": settings.profile_name},
                    "response_policy": {
                        "profile": response_policy.get("profile"),
                        "page_limit": limit,
                        "max_limit": response_policy.get("max_limit"),
                    },
                    "cv_used": cv_used or saved_stats.get("cv_used"),
                }
                out.pop("hints", None)
                out.pop("response_policy", None)
                out.pop("cv_pinning", None)
                out.pop("active_profile", None)
                out.pop("cv_used", None)
                out.pop("coverage", None)
                out.pop("source_coverage", None)
                out.pop("provider_reports", None)
                out["detail_hint"] = (
                    "Compact preliminary search scores (useful records first); use "
                    "include_details=true or compact=false for source diagnostics, "
                    "get_job/fetch_job_description for detail, evaluate_jobs for final verdicts."
                )
            else:
                full_diag = {
                    "coverage_summary": coverage_summary,
                    "unique_jobs_by_channel": channel,
                    "source_coverage": source_coverage_full if include_details else _compact_source_coverage(source_coverage_full),
                    "provider_reports": raw_reports if include_details else _compact_reports(raw_reports),
                    "coverage": (saved_stats.get("coverage") or []) if include_details else _compact_coverage_queries(saved_stats.get("coverage")),
                }
                compact_diag_fallback = {
                    "coverage_summary": coverage_summary,
                    "unique_jobs_by_channel": channel,
                    "source_coverage": _lean_source_coverage(source_coverage_full),
                    "provider_reports": _compact_reports(raw_reports),
                    "coverage": _compact_coverage_queries(saved_stats.get("coverage")),
                }
            if scope == "new_in_query":
                out["delta_total"] = page_total
            changes: dict[str, Any] = {}
            for key, val in (
                ("new_jobs", new_jobs), ("duplicates_merged", merged),
                ("blocked_skipped", blocked_skipped),
                ("training_offers_skipped", training_skipped),
                ("location_skipped", location_skipped), ("req_skipped", req_skipped),
                ("relevance_skipped", relevance_skipped),
            ):
                if val is not None:
                    out[key] = val
                    changes[key] = val
            if changes:
                out["current_query_changes"] = changes

            def _render(visible: list[dict[str, Any]], cut_by_budget: bool) -> int:
                next_pos = offset + len(visible)
                nxt = next_pos if next_pos < page_total else None
                if not visible and nxt == offset:
                    # Never emit an empty page whose cursor points to the same offset.
                    nxt = None
                out["results"] = visible
                out["returned"] = len(visible)
                prefix = "new " if scope == "new_in_query" else ""
                out["showing"] = (
                    f"{prefix}{offset + 1}-{offset + len(visible)} of {page_total}"
                    if visible else f"{prefix}0 of {page_total}"
                )
                out["has_more"] = nxt is not None
                out["next_offset"] = nxt
                out["next_cursor"] = (
                    _encode_cursor({
                        "search_id": search_id, "offset": nxt, "snap": snap_id,
                        "compact": bool(compact),
                    })
                    if nxt is not None and snap_id else None
                )
                if nxt is not None:
                    out["next_page"] = {
                        "search_id": search_id,
                        "offset": nxt,
                        "response_profile": response_policy["profile"],
                        "limit": limit,
                    }
                else:
                    out.pop("next_page", None)
                out["page_limited_by_budget"] = bool(cut_by_budget)
                _, wire = _finish_budgeted(
                    out,
                    trimmed=bool(cut_by_budget),
                    omitted=["results_after_page_budget"] if cut_by_budget else None,
                    details=True,
                    page={"returned": len(visible), "total": page_total, "searchTotal": overall_total,
                          "offset": offset, "hasMore": nxt is not None, "scope": scope},
                    limit_bytes=COMPACT_PAGE_BYTES if compact else RESULT_BUDGET_BYTES,
                )
                return wire

            limit_bytes = COMPACT_PAGE_BYTES if compact else RESULT_BUDGET_BYTES

            def _overflow_page(record_id: str | None, note: str) -> dict[str, Any]:
                """Explicit diagnostic page when even a minimal record cannot fit.

                The cursor ALWAYS advances (or terminates) so a client can never loop
                forever on an empty page; the skipped job stays retrievable via get_job.
                """
                next_off = offset + 1 if offset + 1 < page_total else None
                out["results"] = []
                out["returned"] = 0
                out["showing"] = f"0 of {page_total}"
                out["has_more"] = next_off is not None
                out["next_offset"] = next_off
                out["next_cursor"] = (
                    _encode_cursor({
                        "search_id": search_id, "offset": next_off, "snap": snap_id,
                        "compact": bool(compact),
                    })
                    if next_off is not None and snap_id else None
                )
                out.pop("next_page", None)
                out["page_limited_by_budget"] = True
                out["page_error"] = {
                    "code": "page_budget_exceeded",
                    "message": note,
                    "job_id": record_id,
                    "next_action": (
                        "call get_job(job_ids=[job_id], include_description=true) or "
                        "fetch_job_description(job_ids=[job_id]) for this record, then "
                        "continue with next_cursor/next_offset"
                    ),
                }
                out["skipped_job_ids"] = [record_id] if record_id else []
                for key in (
                    "diagnostics_hint", "detail_hint", "hints", "diagnostics_omitted",
                    "provider_reports", "coverage", "source_coverage", "coverage_summary",
                    "unique_jobs_by_channel", "cv_pinning", "response_policy",
                    "active_profile", "cv_used", "next_page",
                ):
                    _finish_budgeted(
                        out, trimmed=True, omitted=["page_budget_exceeded"], details=True,
                        page={"returned": 0, "total": page_total, "searchTotal": overall_total,
                              "offset": offset, "hasMore": next_off is not None, "scope": scope},
                        limit_bytes=limit_bytes,
                    )
                    if _wire_bytes(_compact_json(out)) <= limit_bytes:
                        break
                    if key in out:
                        out.pop(key, None)
                _finish_budgeted(
                    out, trimmed=True, omitted=["page_budget_exceeded"], details=True,
                    page={"returned": 0, "total": page_total, "searchTotal": overall_total,
                          "offset": offset, "hasMore": next_off is not None, "scope": scope},
                    limit_bytes=limit_bytes,
                )
                return out

            def _shrink_optional(visible_now: list[dict[str, Any]], cut_now: bool) -> None:
                """Last-resort removal of optional metadata; records stay untouched."""
                while _wire_bytes(_compact_json(out)) > limit_bytes:
                    removed = False
                    for key in (
                        "diagnostics_hint", "source_summary", "diagnostics_omitted",
                        "cv_used", "response_policy", "cv_pinning", "active_profile",
                        "unique_jobs_by_channel", "coverage_summary", "source_coverage",
                        "provider_reports", "coverage", "hints", "detail_hint",
                        "next_page", "diagnostics_compacted",
                    ):
                        if key in out:
                            out.pop(key, None)
                            removed = True
                            break
                    if not removed:
                        break
                    _render(visible_now, cut_now)

            def _attach_compact_diag(visible_now: list[dict[str, Any]], cut_now: bool) -> None:
                """Add diagnostics only after useful records are chosen; records win."""
                omitted = False
                for key in (
                    "cv_pinning", "cv_used", "active_profile", "response_policy",
                    "source_summary", "coverage_summary", "source_coverage",
                    "unique_jobs_by_channel",
                ):
                    val = compact_diag.get(key)
                    if val in (None, {}, []):
                        continue
                    out[key] = val
                    if _render(visible_now, cut_now) > COMPACT_PAGE_BYTES:
                        out.pop(key, None)
                        omitted = True
                cs = compact_diag.get("coverage_summary") or {}
                if "coverage_summary" not in out and isinstance(cs, dict) and cs.get("status_counts"):
                    out["source_summary"] = {"status_counts": cs.get("status_counts")}
                    if _render(visible_now, cut_now) > COMPACT_PAGE_BYTES:
                        out.pop("source_summary", None)
                if omitted:
                    out["diagnostics_omitted"] = True
                    out["diagnostics_hint"] = (
                        "call search_jobs(..., include_details=true) or compact=false "
                        "for source diagnostics"
                    )
                _render(visible_now, cut_now)
                if _wire_bytes(_compact_json(out)) > COMPACT_PAGE_BYTES:
                    _shrink_optional(visible_now, cut_now)

            def _attach_noncompact_diag(visible_now: list[dict[str, Any]], cut_now: bool) -> None:
                """include_details/verbose diagnostics never displace job records."""
                omitted = False
                compacted: list[str] = []
                for key in (
                    "coverage_summary", "unique_jobs_by_channel", "source_coverage",
                    "provider_reports", "coverage",
                ):
                    full_val = full_diag.get(key)
                    if full_val in (None, {}, []):
                        continue
                    out[key] = full_val
                    if _render(visible_now, cut_now) <= RESULT_BUDGET_BYTES:
                        continue
                    fb = compact_diag_fallback.get(key)
                    if fb not in (None, {}, []) and fb != full_val:
                        out[key] = fb
                        if _render(visible_now, cut_now) <= RESULT_BUDGET_BYTES:
                            compacted.append(key)
                            continue
                    if key in ("coverage", "source_coverage", "provider_reports"):
                        out[key] = []
                    else:
                        out.pop(key, None)
                    omitted = True
                if compacted:
                    out["diagnostics_compacted"] = compacted
                if omitted:
                    out["diagnostics_omitted"] = True
                    out["diagnostics_hint"] = (
                        "Full source diagnostics exceeded the response budget and were trimmed; "
                        "job records are complete. Use get_job/fetch_job_description for full detail."
                    )
                _render(visible_now, cut_now)
                if _wire_bytes(_compact_json(out)) > RESULT_BUDGET_BYTES:
                    _shrink_optional(visible_now, cut_now)

            if not rows:
                if page_total == 0 and offset == 0:
                    out["note"] = (
                        "0 matching results after filters — inspect provider diagnostics & skip counts; "
                        "also run browser pass for blocked/browser-only sources."
                        if scope != "new_in_query" else
                        "no new results for this query; see current_query_changes and provider diagnostics"
                    )
                else:
                    out["note"] = "end of results"
                out["has_more"] = False
                out["next_offset"] = None
                out["next_cursor"] = None
                if compact:
                    _attach_compact_diag([], False)
                else:
                    _attach_noncompact_diag([], False)
                return out

            src_map = await db.sources_for_hashes(conn, [r["content_hash"] for r in rows])
            try:
                page_hist = await db.history_summaries(conn, rows)
            except Exception:  # noqa: BLE001
                page_hist = {}
            briefs: list[dict[str, Any]] = []
            for r in rows:
                b = db.brief_from_row(
                    r, r["rank"], bool(r.get("sr_is_new")),
                    [s["source"] for s in src_map.get(r["content_hash"], [])],
                )
                h = page_hist.get(r["id"])
                if h:
                    b["already_applied"] = bool(h.get("prior_application"))
                    b["application_status"] = h.get("application_status") or b.get("application_status")
                    b["application_date"] = h.get("application_date") or b.get("application_date")
                    b["history_kind"] = h.get("history_kind")
                    b["possible_matches_count"] = h.get("possible_count", 0)
                method, _u, _c = tracker_mod._apply_method(r)
                b["apply_method"] = method
                b["description_excerpt_only"] = True
                b["full_description_available"] = True
                briefs.append(b)
            if compact:
                records = [_compact_search_record(b) for b in briefs]
                visible: list[dict[str, Any]] = []
                cut_by_budget = False
                overflow = False
                for rec in records:
                    trial = visible + [rec]
                    wire = _render(trial, False)
                    if wire <= _COMPACT_RESULTS_TARGET_BYTES:
                        visible = trial
                        continue
                    if not visible:
                        minimal = {
                            k: rec.get(k) for k in (
                                "id", "job_id", "title", "company", "location",
                                "match_score", "score_kind", "verdict", "status",
                                "url", "rationale",
                            )
                        }
                        minimal["title"] = _clip_text(minimal.get("title"), 80)
                        minimal["rationale"] = _clip_text(minimal.get("rationale"), 120)
                        wire = _render([minimal], True)
                        if wire > COMPACT_PAGE_BYTES:
                            _shrink_optional([minimal], True)
                            wire = _render([minimal], True)
                        if wire <= COMPACT_PAGE_BYTES:
                            visible = [minimal]
                            out["records_compacted"] = 1
                        else:
                            overflow = True
                        cut_by_budget = True
                    else:
                        cut_by_budget = True
                    break
                if overflow:
                    rec0 = records[0] if records else {}
                    return _overflow_page(
                        str(rec0.get("job_id") or rec0.get("id") or "") or None,
                        "Even the minimal compact record exceeds the page byte budget",
                    )
                if len(visible) < len(records):
                    cut_by_budget = True
                _attach_compact_diag(visible, cut_by_budget)
                return out

            visible: list[dict[str, Any]] = []
            cut_by_budget = False
            overflow = False
            compacted_record = False
            for brief in briefs:
                trial = visible + [brief]
                wire = _render(trial, False)
                if wire <= _RESULT_TARGET_BYTES:
                    visible = trial
                    continue
                if not visible:
                    compacted_brief = _compact_search_record(brief)
                    wire2 = _render([compacted_brief], True)
                    if wire2 > RESULT_BUDGET_BYTES:
                        _shrink_optional([compacted_brief], True)
                        wire2 = _render([compacted_brief], True)
                    if wire2 <= RESULT_BUDGET_BYTES:
                        visible = [compacted_brief]
                        compacted_record = True
                        out["records_compacted"] = 1
                        out["detail_hint"] = (
                            "Detailed record did not fit the page budget; a compact record with its "
                            "job_id/url is returned. Use get_job(include_description=true) or "
                            "fetch_job_description for the full description."
                        )
                    else:
                        overflow = True
                    cut_by_budget = True
                    break
                cut_by_budget = True
                break
            if overflow:
                rec0 = briefs[0] if briefs else {}
                return _overflow_page(
                    str(rec0.get("job_id") or "") or None,
                    "Even the minimal compact record exceeds the page byte budget",
                )
            if len(visible) < len(briefs):
                cut_by_budget = True
            if compacted_record:
                # The detail hint consumes a little budget; keep the record even if
                # optional hints have to be dropped.
                _render(visible, cut_by_budget)
            _attach_noncompact_diag(visible, cut_by_budget)
            return out

    @mcp.tool()
    async def search_jobs(
        query: str | None = None,
        profile: str | None = None,
        search_id: str | None = None,
        offset: int = 0,
        limit: int | None = None,
        response_profile: ResponseProfile = "auto",
        context_window: int | None = None,
        location: str | None = None,
        radius_miles: int | None = None,
        max_days_old: int | None = None,
        work_from_home: bool | None = None,
        min_salary: int | None = None,
        sources: list[str] | None = None,
        limit_per_source: int | None = None,
        location_policy: str | None = None,
        include_training: bool = False,
        drop_mismatch: bool | None = None,
        drop_req_gap: bool | None = None,
        enrich_descriptions: int = 0,
        cursor: str | None = None,
        cv_id: str | None = None,
        role_domain: str | None = None,
        include_details: bool = False,
        compact: bool = True,
    ) -> dict:
        """Run a UK job search OR page an earlier search_id.

        Compact default (<=6 KB/page): concise per-job records with preliminary
        search score/status/<=200-char rationale, explicit total/offset/limit/
        has_more metadata, and `next_cursor` continuation. Preliminary search
        scores are NOT final Candidate Match verdicts. Use get_job /
        fetch_job_description for full descriptions, compact=False for verbose
        rows, and include_details=true for verbose coverage reports.

        To combine multiple queries into one run, pass `search_id` together with
        `query`! To page an existing run without re-searching, pass `search_id`
        with `query=None` and `offset` (or the returned `next_cursor`).

        Pass `cv_id` / `role_domain` on the first query to pin the CV explicitly;
        the pin is stored in the search_id and cannot be silently changed by later
        synonyms (a conflicting explicit cv_id/role_domain is rejected)."""
        cursor_data = _decode_cursor(cursor) if cursor else None
        if cursor and cursor_data is None:
            return _error_payload(
                "invalid_cursor", "cursor is malformed",
                next_action="call search_jobs again without cursor to restart from offset=0",
            )
        order_snapshot: list[str] | None = None
        snapshot_id: str | None = None
        if cursor_data:
            cur_search_id = cursor_data.get("search_id") if isinstance(cursor_data.get("search_id"), str) else None
            if search_id and cur_search_id and search_id != cur_search_id:
                return _error_payload(
                    "incompatible_cursor",
                    f"cursor belongs to search_id {cur_search_id}, not {search_id}",
                    next_action="use the cursor alone, or restart pagination for the requested search_id without cursor",
                    retryable=False,
                )
            if isinstance(cursor_data.get("compact"), bool):
                compact = bool(cursor_data["compact"])
            if search_id is None and cur_search_id:
                search_id = cur_search_id
            if isinstance(cursor_data.get("offset"), int) and cursor_data["offset"] >= 0:
                offset = cursor_data["offset"]
            if isinstance(cursor_data.get("order"), list):
                order_snapshot = [x for x in cursor_data["order"] if isinstance(x, str)]
            if isinstance(cursor_data.get("snap"), str):
                snapshot_id = cursor_data["snap"]
        compact = bool(compact and not include_details)
        # Pagination only (no new query)
        if search_id and not query and not profile:
            if response_profile == "auto" and context_window is None and limit is None:
                response_policy = await _saved_response_policy(search_id)
            else:
                response_policy = _resolve_response_policy(response_profile, context_window, limit)
            response_policy = response_policy or _resolve_response_policy()
            result = await _page_results(
                search_id, response_policy, offset,
                order_snapshot=order_snapshot, snapshot_id=snapshot_id,
                include_details=include_details, compact=compact,
            )
            return _budgeted_result(
                result,
                limit_bytes=COMPACT_PAGE_BYTES if compact else RESULT_BUDGET_BYTES,
            )

        response_policy = _resolve_response_policy(response_profile, context_window, limit)
        # A brand-new search starts a new task: check the two Drive CVs first.
        # Synonyms reuse search_id and pagination returns above, so the check is
        # not repeated on every query/tool call.
        if not search_id:
            await _auto_sync_cvs("search_jobs")
        from .cvmanager import domain_track as _domain_track
        from .cvmanager import normalize_domain as _norm_domain

        pin_query = query or (
            ((settings.search_profiles.get(profile) or {}).get("query") or "") if profile else ""
        )
        existing_search_row = None
        # Pin/verify CV & role domain when merging into an existing search_id.
        if search_id:
            async with db.connect(settings.db_path) as pconn:
                cur = await pconn.execute("SELECT params, stats FROM searches WHERE id=?", (search_id,))
                srow = await cur.fetchone()
            existing_search_row = srow
            if srow:
                try:
                    saved_params = json.loads(srow["params"] or "{}")
                    saved_stats = json.loads(srow["stats"] or "{}")
                except (TypeError, ValueError):
                    saved_params, saved_stats = {}, {}
                pin = saved_stats.get("cv_pinning") or {}
                pinned_cv = pin.get("cv_id") or saved_params.get("cv_id")
                pinned_domain = pin.get("role_domain") or saved_params.get("role_domain")
                if cv_id and pinned_cv and cv_id != pinned_cv:
                    return _error_payload(
                        "cv_pin_conflict",
                        f"search_id {search_id} is pinned to CV {pinned_cv}; refusing to mix evaluations with {cv_id}",
                        next_action="continue this search_id with the pinned CV, or start a NEW search_id for an adjacent role/profile",
                        pinned_cv_id=pinned_cv, pinned_role_domain=pinned_domain,
                        requested_cv_id=cv_id, search_id=search_id,
                    )
                if (
                    role_domain and pinned_domain
                    and _domain_track(_norm_domain(role_domain)) != _domain_track(_norm_domain(pinned_domain))
                ):
                    return _error_payload(
                        "domain_pin_conflict",
                        f"search_id {search_id} is pinned to role_domain={pinned_domain}; refusing {role_domain}",
                        next_action="start a NEW search_id for a different role domain; do not mix rankings",
                        pinned_cv_id=pinned_cv, pinned_role_domain=pinned_domain,
                        requested_role_domain=role_domain, search_id=search_id,
                    )
                cv_id = cv_id or pinned_cv
                role_domain = role_domain or pinned_domain
            else:
                # A brand-new context: may use the caller's explicit search_id but
                # must have an unambiguous, validated CV pin (never a silent fallback).
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}", str(search_id)):
                    return _error_payload(
                        "invalid_search_id",
                        f"search_id {search_id!r} is not a valid context identifier",
                        next_action="use 3-64 letters/digits/_/- characters, e.g. intl_data_20261225",
                    )
                async with db.connect(settings.db_path) as rconn:
                    resolved_cv, resolved_domain, pin_err = await _resolve_cv_pin(
                        rconn, cv_id=cv_id, role_domain=role_domain,
                        query_text=pin_query, require_explicit=False,
                    )
                if pin_err:
                    if isinstance(pin_err, dict):
                        pin_err.setdefault("search_id", search_id)
                    return pin_err
                cv_id, role_domain = resolved_cv, resolved_domain
        else:
            async with db.connect(settings.db_path) as rconn:
                resolved_cv, resolved_domain, pin_err = await _resolve_cv_pin(
                    rconn, cv_id=cv_id, role_domain=role_domain,
                    query_text=pin_query, require_explicit=False,
                )
            if pin_err:
                return pin_err
            cv_id, role_domain = resolved_cv, resolved_domain

        if cv_id:
            async with db.connect(settings.db_path) as vconn:
                doc = await db.get_cv(vconn, cv_id)
            if not doc:
                return _error_payload("unknown_cv_id", f"unknown cv_id {cv_id}",
                                      next_action="call list_cvs() and pass a valid cv_id")
            if (doc.get("doc_type") or "cv") != "cv":
                return _error_payload(
                    "not_a_cv", f"document {doc['filename']} is '{doc.get('doc_type')}', not a CV",
                    next_action="choose a confirmed doc_type='cv' document via list_cvs()",
                )
            if int(doc.get("is_active") if doc.get("is_active") is not None else 1) != 1:
                return _error_payload(
                    "inactive_cv_id",
                    f"CV {doc['filename']} is archived/inactive and cannot be used for a new search/application",
                    next_action="call list_cvs() and use one of the two active canonical CVs",
                )

        params_kwargs: dict[str, Any] = {}
        if profile:
            prof = settings.search_profiles.get(profile)
            if not prof:
                return {"error": f"unknown profile '{profile}' (available: {list(settings.search_profiles)})"}
            params_kwargs.update(prof)
        if query:
            params_kwargs["query"] = query
        if location is not None:
            params_kwargs["location"] = location
        params_kwargs.setdefault("location", settings.default_location)
        params_kwargs["radius_miles"] = radius_miles if radius_miles is not None else params_kwargs.get("radius_miles", settings.default_radius_miles)
        params_kwargs["max_days_old"] = max_days_old if max_days_old is not None else params_kwargs.get("max_days_old", settings.default_max_days_old)
        params_kwargs["work_from_home"] = work_from_home if work_from_home is not None else params_kwargs.get("work_from_home", settings.default_work_from_home)
        if min_salary is not None:
            params_kwargs["min_salary"] = min_salary
        if sources is not None:
            params_kwargs["sources"] = sources
        params_kwargs["limit_per_source"] = limit_per_source or params_kwargs.get("limit_per_source", settings.default_limit_per_source)
        if location_policy is not None:
            params_kwargs["location_policy"] = location_policy
        params_kwargs["exclude_training"] = (not include_training and settings.exclude_training)
        if drop_mismatch is not None:
            params_kwargs["drop_mismatch"] = drop_mismatch
        if drop_req_gap is not None:
            params_kwargs["drop_req_gap"] = drop_req_gap
        params_kwargs.pop("radius", None)
        if cv_id:
            params_kwargs["cv_id"] = cv_id
        if role_domain:
            resolved_domain = _norm_domain(role_domain) or role_domain
            if _domain_track(resolved_domain):
                resolved_domain = _domain_track(resolved_domain)
            params_kwargs["role_domain"] = resolved_domain
        params = SearchParams(**{k: v for k, v in params_kwargs.items() if v is not None})
        if not params.query:
            return {"error": "query or profile is required"}
        result = await _run_search(
            params, response_policy, attach_search_id=search_id,
            offset=offset, order_snapshot=order_snapshot, snapshot_id=snapshot_id,
            include_details=include_details, compact=compact,
        )
        return _budgeted_result(
            result,
            limit_bytes=COMPACT_PAGE_BYTES if compact else RESULT_BUDGET_BYTES,
        ) if isinstance(result, dict) and "resultBudget" in result else result

    @mcp.tool()
    async def get_job(
        job_ids: list[str],
        include_description: bool = False,
        response_profile: ResponseProfile = "auto",
        context_window: int | None = None,
    ) -> dict:
        """Details for selected jobs with adaptive batch sizing."""
        out_jobs = []
        response_policy = _resolve_response_policy(response_profile, context_window, None)
        caps = {
            "compact": {False: 5, True: 2},
            "balanced": {False: 12, True: 5},
            "wide": {False: 30, True: 12},
        }
        max_jobs = caps[response_policy["profile"]][include_description]
        async with db.connect(settings.db_path) as conn:
            for jid in job_ids[:max_jobs]:
                job = await db.get_job(conn, jid)
                resolved_ref: dict[str, Any] | None = None
                if not job:
                    resolved_ref = await db.resolve_job_reference(conn, jid)
                    if resolved_ref and not resolved_ref.get("_ambiguous"):
                        job = resolved_ref
                    elif resolved_ref and resolved_ref.get("_ambiguous"):
                        out_jobs.append({
                            "job_id": jid, "requested_job_id": jid,
                            "error": "ambiguous job reference",
                            "status": "unresolved",
                            "candidate_job_ids": resolved_ref.get("job_ids") or [],
                        })
                        continue
                if not job:
                    out_jobs.append({
                        "job_id": jid, "requested_job_id": jid,
                        "error": "unknown", "status": "unresolved",
                        "next_action": "retry with saved external source_job_id/canonical URL or re-import captured card",
                    })
                    continue
                internal_job_id = str(job.get("id") or jid)
                job["job_id"] = internal_job_id
                if resolved_ref:
                    job["requested_job_id"] = jid
                    job["recovered_by"] = resolved_ref.get("_resolved_by")
                srcs = await db.job_sources(conn, job["content_hash"])
                method, apply_url, cautions = tracker_mod._apply_method(job)
                channels = tracker_mod._apply_channels(job)
                try:
                    extra = json.loads(job.pop("extra") or "{}")
                except (TypeError, ValueError):
                    extra = {}
                job.update({
                    "sources_detail": srcs,
                    "apply_method": method,
                    "apply_url_resolved": apply_url,
                    "apply_cautions": cautions,
                    "channels": channels,
                    "site_playbook": tracker_mod.PLAYBOOKS.get(method, tracker_mod.PLAYBOOKS["website_form"]),
                    "work_mode": extra.get("work_mode"),
                    "office_days_per_week": extra.get("office_days_per_week"),
                    "expenses_paid": extra.get("expenses_paid"),
                    "distance_miles": extra.get("distance_miles"),
                    "distance_type": extra.get("distance_type"),
                    "location_status": extra.get("location_status"),
                    "location_reason": extra.get("location_reason"),
                    "posted_by": extra.get("posted_by"),
                    "posted_by_confidence": extra.get("posted_by_confidence"),
                    "posted_by_reason": extra.get("posted_by_reason"),
                    "salary_source": extra.get("salary_source"),
                    "training_offer": extra.get("training_offer", False),
                    "requirements_status": extra.get("requirements_status") or "unknown",
                    "requirements_unmet": extra.get("requirements_unmet"),
                    "vacancy_closed": extra.get("vacancy_closed"),
                    "closed_checked_at": extra.get("closed_checked_at"),
                    "observed": bool(extra.get("observed")),
                    "observed_at": extra.get("observed_at"),
                    "discovered_via": extra.get("discovered_via"),
                    "provenance": extra.get("provenance"),
                    "external_identity": extra.get("external_identity"),
                    "verification_status": extra.get("verification_status"),
                    "attractiveness_reasons": extra.get("attractiveness_reasons"),
                    "source_page_url": extra.get("source_page_url"),
                    "manual_review_required": bool(extra.get("manual_review_required")),
                    "manual_review_reason": extra.get("manual_review_reason"),
                    "manual_review_url": extra.get("manual_review_url"),
                    "challenge_required_at": extra.get("challenge_required_at"),
                    "first_seen": job.get("first_seen"),
                    "last_seen": job.get("last_seen"),
                    "search_ids": await db.get_job_search_ids(conn, internal_job_id),
                })
                if statement_mod.is_civil_service(job):
                    job["assessment"] = "statement_assessed_civil_service"
                    if include_description:
                        criteria = statement_mod.extract_criteria(job.get("description"))
                        if criteria:
                            job["essential_criteria_from_advert"] = criteria
                if not include_description:
                    job["description"] = (job.get("description") or "")[:400] + ("…" if len(job.get("description") or "") > 400 else "")
                app = await db.application_for_job(conn, internal_job_id)
                if app:
                    job["application"] = {k: app[k] for k in ("id", "status", "submitted_at", "updated_at")}
                try:
                    hist = (await db.history_summaries(conn, [job])).get(jid)
                except Exception:  # noqa: BLE001
                    hist = None
                if hist:
                    job["history"] = _compact_history(hist)
                out_jobs.append(job)
        requested_ids = [str(j) for j in job_ids]
        deferred_ids = requested_ids[max_jobs:]
        selected: list[dict[str, Any]] = []
        remaining_ids: list[str] = list(deferred_ids)
        budget_cut = False

        def _job_key(entry: dict[str, Any]) -> str:
            return str(entry.get("id") or entry.get("job_id") or "")

        def _compose(
            jobs_now: list[dict[str, Any]],
            remaining_now: list[str],
            cut_now: bool,
        ) -> dict[str, Any]:
            metadata = {
                "profile": response_policy["profile"],
                "context_window": context_window,
                "max_jobs": max_jobs,
                "requested_jobs": len(requested_ids),
                "returned_jobs": len(jobs_now),
                "remaining_job_ids": remaining_now,
                "has_more": bool(remaining_now),
                "page_limited_by_budget": bool(cut_now),
                "next_action": (
                    "call get_job(job_ids=remaining_job_ids, include_description=...) for the rest"
                    if remaining_now else None
                ),
            }
            if len(jobs_now) > 1:
                return {"response_policy": metadata, "jobs": jobs_now}
            if not jobs_now:
                return {"response_policy": metadata, "jobs": []}
            single = dict(jobs_now[0])
            single["response_policy"] = metadata
            return single

        for idx, job in enumerate(out_jobs):
            later_ids = [k for k in (_job_key(x) for x in out_jobs[idx + 1:]) if k]
            rem_now = later_ids + deferred_ids
            trial = selected + [job]
            trial_payload = _compose(trial, rem_now, budget_cut)
            if _wire_bytes(_compact_json(trial_payload)) <= _RESULT_TARGET_BYTES:
                selected = trial
                remaining_ids = rem_now
                continue
            budget_cut = True
            if selected:
                remaining_ids = [k for k in (_job_key(x) for x in out_jobs[idx:]) if k] + deferred_ids
                break
            # First job alone exceeds the budget: keep the record with a bounded
            # description excerpt and point to the full stored data.
            desc_full = str(job.get("description") or "")
            fitted = None
            for keep in (6000, 4000, 2500, 1500, 800, 400, 0):
                cand = dict(job)
                if len(desc_full) > keep:
                    cand["description"] = desc_full[:keep] + ("…" if keep else "")
                    cand["description_truncated"] = True
                    cand["full_description_available"] = True
                cand_payload = _compose([cand], rem_now, True)
                if _wire_bytes(_compact_json(cand_payload)) <= RESULT_BUDGET_BYTES:
                    fitted = cand
                    break
            if fitted is None:
                minimal = {
                    k: job.get(k) for k in (
                        "id", "title", "company", "location_text", "url", "apply_url",
                        "source", "work_mode", "requirements_status", "salary_raw",
                        "first_seen", "last_seen",
                    )
                }
                minimal["description"] = desc_full[:400] + ("…" if len(desc_full) > 400 else "")
                minimal["description_truncated"] = len(desc_full) > 400
                minimal["full_description_available"] = True
                fitted = minimal
            selected = [fitted]
            remaining_ids = rem_now
            break
        else:
            remaining_ids = deferred_ids

        payload = _compose(selected, remaining_ids, budget_cut)
        return _budgeted_result(payload, trimmed=budget_cut, details=True)

    @mcp.tool()
    async def manage_blocklist(
        action: str = "list",
        kind: str = "company",
        value: str | None = None,
        reason: str | None = None,
    ) -> dict:
        """Employer/recruiter exclusion memory (action: add | remove | list)."""
        async with db.connect(settings.db_path) as conn:
            if action == "add" and value:
                added = await db.blocklist_add(conn, kind, value, reason)
                await conn.commit()
                return {
                    "ok": True, "added": added,
                    "note": "" if added else "already blocklisted",
                    "blocklist": await db.blocklist_list(conn),
                }
            if action == "remove" and value:
                removed = await db.blocklist_remove(conn, kind, value)
                await conn.commit()
                return {
                    "ok": removed, "removed": removed,
                    "blocklist": await db.blocklist_list(conn),
                }
            return {"blocklist": await db.blocklist_list(conn)}

    @mcp.tool()
    async def fetch_job_description(
        job_ids: list[str],
        cv_id: str | None = None,
        search_id: str | None = None,
    ) -> dict:
        """Fetch FULL job descriptions in small batches (recommended 2-3 IDs per call).

        Uses structured main-content extraction (excluding nav/footer/cookies/similar jobs),
        never overwrites a good description with a cookie stub, enforces a 24s batch budget
        and a per-item timeout so one slow page never discards the rest of the batch.
        Failed items are reported per item and may be retried by passing only their job_ids.
        Re-runs seller, geo/work_mode, and requirements checks.

        Anti-bot protected sources (indeed/totaljobs/glassdoor/cv-library/linkedin and
        configured extra hosts) are processed ONE job per call in the paced, visible
        Edge profile. On the first challenge/403 the call stops that source WITHOUT
        automatic retry, preserves already-fetched descriptions and returns
        status=challenge_required + manual_review_urls + pending_challenge_job_ids;
        ask the user to complete verification (or use the direct link/original ATS)
        and retry only those IDs later."""
        from . import geo as geo_mod
        from . import requirements as req_mod
        from . import seller as seller_mod
        from .browser import (
            ChallengeRequiredError,
            detect_challenge_page,
            get_session,
            is_paced_url,
            source_for_url,
        )

        if not job_ids:
            return _error_payload("empty_ids", "job_ids list is empty",
                                  next_action="pass 2-3 stored job_ids")
        clean_ids: list[str] = []
        for jid in job_ids:
            if jid and jid not in clean_ids:
                clean_ids.append(jid)
        if not clean_ids:
            return _error_payload("empty_ids", "job_ids contained no valid ids",
                                  next_action="pass 2-3 stored job_ids")
        # Reuse the CV pinned in search_id; refuse mixing a conflicting cv_id.
        if search_id:
            async with db.connect(settings.db_path) as pconn:
                cur = await pconn.execute("SELECT params, stats FROM searches WHERE id=?", (search_id,))
                srow = await cur.fetchone()
            if srow:
                try:
                    sp = json.loads(srow["params"] or "{}")
                    ss = json.loads(srow["stats"] or "{}")
                except (TypeError, ValueError):
                    sp, ss = {}, {}
                pin_cv = (ss.get("cv_pinning") or {}).get("cv_id") or sp.get("cv_id")
                if cv_id and pin_cv and cv_id != pin_cv:
                    return _error_payload(
                        "cv_pin_conflict",
                        f"search_id {search_id} is pinned to CV {pin_cv}; refusing {cv_id}",
                        next_action="omit cv_id or pass the pinned CV",
                        pinned_cv_id=pin_cv,
                    )
                cv_id = cv_id or pin_cv
        batch_ids = clean_ids[:10]
        deferred_ids = clean_ids[10:]
        # Keep fast official-ATS jobs batched, but NEVER open more than ONE
        # protected page in a single call: trim at the first paced job and
        # defer everything after it. If the first batch is all fast sources,
        # keep the normal batch of 10; later paced jobs are trimmed next call.
        paced_mode = False
        url_by_id: dict[str, str] = {}
        if batch_ids:
            async with db.connect(settings.db_path) as pconn:
                map_ids = clean_ids[:100]
                marks_p = ",".join("?" * len(map_ids))
                cur_p = await pconn.execute(
                    f"SELECT id, url, apply_url FROM jobs WHERE id IN ({marks_p})",  # noqa: S608
                    map_ids,
                )
                url_by_id = {str(r["id"]): (r["apply_url"] or r["url"] or "") for r in await cur_p.fetchall()}
            first_paced_idx = next(
                (i for i, jid in enumerate(batch_ids)
                 if is_paced_url(settings, url_by_id.get(jid) or "")),
                None,
            )
            if first_paced_idx is not None:
                # Include preceding fast jobs + this one protected job only.
                batch_ids = batch_ids[: first_paced_idx + 1]
                deferred_ids = clean_ids[first_paced_idx + 1:]
                paced_mode = True

        results: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []
        resolved_refs: list[dict[str, Any]] = []
        unresolved_refs: list[dict[str, Any]] = []
        requested_by_internal: dict[str, str] = {}
        resolved_by_map: dict[str, str] = {}
        async with db.connect(settings.db_path) as conn:
            for jid in batch_ids:
                job = await db.get_job(conn, jid)
                if not job:
                    ref_row = await db.resolve_job_reference(conn, jid)
                    if ref_row and not ref_row.get("_ambiguous"):
                        internal = str(ref_row.get("id") or "")
                        if internal:
                            job = ref_row
                            resolved_refs.append({
                                "requested_job_id": jid,
                                "job_id": internal,
                                "resolved_by": ref_row.get("_resolved_by"),
                                "title": ref_row.get("title"),
                                "company": ref_row.get("company"),
                                "external_id": ref_row.get("source_job_id"),
                            })
                            requested_by_internal[internal] = jid
                            resolved_by_map[internal] = str(ref_row.get("_resolved_by") or "")
                    elif ref_row and ref_row.get("_ambiguous"):
                        unresolved_refs.append({
                            "job_id": jid, "requested_job_id": jid,
                            "error": "ambiguous job reference",
                            "status": "unresolved",
                            "candidate_job_ids": ref_row.get("job_ids") or [],
                        })
                        results.append({
                            "job_id": jid, "requested_job_id": jid, "ok": False,
                            "status": "unresolved",
                            "error": {
                                "code": "ambiguous_job_reference",
                                "message": "ambiguous job reference",
                                "retryable": False,
                                "next_action": "pass the exact internal job_id from candidate_job_ids",
                            },
                            "error_message": "ambiguous job reference", "retryable": False,
                            "candidate_job_ids": ref_row.get("job_ids") or [],
                        })
                        continue
                if not job:
                    unresolved_refs.append({
                        "job_id": jid, "requested_job_id": jid,
                        "error": "unknown job_id", "status": "unresolved",
                    })
                    results.append({
                        "job_id": jid, "requested_job_id": jid, "ok": False,
                        "status": "unresolved",
                        "error": {"code": "unknown_job_id", "message": "unknown job_id",
                                  "retryable": False,
                                  "next_action": "retry with the saved external source_job_id or canonical URL, or re-import the captured page card"},
                        "error_message": "unknown job_id", "retryable": False,
                    })
                else:
                    try:
                        job["_extra_parsed"] = json.loads(job.get("extra") or "{}")
                    except (TypeError, ValueError):
                        job["_extra_parsed"] = {}
                    if jid in requested_by_internal.values():
                        job["_requested_job_id"] = requested_by_internal.get(str(job.get("id")))
                        job["_resolved_by"] = resolved_by_map.get(str(job.get("id")))
                    jobs.append(job)
        if jobs:
            paced_mode = any(
                is_paced_url(settings, (j.get("apply_url") or j.get("url") or "")) for j in jobs
            )
        if not jobs:
            return {
                "results": results, "requested": len(clean_ids),
                "attempted": len(results), "succeeded": 0,
                "failed": len(results), "remaining_job_ids": deferred_ids,
                "retryable_job_ids": [], "has_more": bool(deferred_ids),
                "truncated": False, "note": "no valid jobs in batch",
                "job_id_resolution": {
                    "recovered": resolved_refs,
                    "unresolved": unresolved_refs,
                    "unresolved_count": len(unresolved_refs),
                },
            }

        sess = get_session(settings)
        batch_start = time.monotonic()
        batch_budget_s = FETCH_PACED_BATCH_BUDGET_S if paced_mode else FETCH_BATCH_BUDGET_S
        remaining_ids: list[str] = list(deferred_ids)
        retryable_ids: list[str] = []
        challenge_required_ids: list[str] = []
        pending_challenge_job_ids: list[str] = []
        manual_review_urls: list[dict[str, Any]] = []
        succeeded = 0

        async def _process(job: dict[str, Any], eval_res: dict[str, Any]) -> dict[str, Any]:
            jid = job["id"]
            url = job.get("apply_url") or job.get("url")
            raw_payload = eval_res.get("result") if isinstance(eval_res, dict) else eval_res
            if isinstance(raw_payload, dict):
                payload = raw_payload
            elif isinstance(raw_payload, str):
                # Defensive fallback if browser_eval capped a huge JSON payload to a string.
                parsed_str = None
                try:
                    parsed_str = json.loads(raw_payload)
                except (TypeError, ValueError):
                    parsed_str = None
                if isinstance(parsed_str, dict):
                    payload = parsed_str
                else:
                    m_txt = re.search(r'"text"\s*:\s*"((?:\\.|[^"\\])*)"', raw_payload)
                    extracted_txt = raw_payload
                    if m_txt:
                        try:
                            extracted_txt = json.loads('"' + m_txt.group(1) + '"')
                        except (TypeError, ValueError):
                            extracted_txt = m_txt.group(1)
                    payload = {
                        "text": extracted_txt,
                        "body_text_sample": extracted_txt[:1500],
                        "url": eval_res.get("page_url") if isinstance(eval_res, dict) else url,
                        "selector": "capped_string_fallback",
                    }
            else:
                payload = {}
            raw_desc = (payload.get("text") or "").strip()[:8000]
            body_sample = (payload.get("body_text_sample") or "").lower()
            is_stub = req_mod.is_stub_or_cookie_text(raw_desc)
            closed = any(
                marker in body_sample
                for marker in (
                    "no longer accepting", "can no longer apply",
                    "vacancy has been closed", "position has been filled",
                    "closing date has passed", "this job has expired",
                )
            )
            page_url = payload.get("url") or url
            checked_at = now_iso()
            async with db.connect(settings.db_path) as conn:
                old_desc = job.get("description") or ""
                kept_old = is_stub and len(old_desc) > len(raw_desc)
                final_desc = old_desc if kept_old else raw_desc
                cur2 = await conn.execute("SELECT extra FROM jobs WHERE id=?", (jid,))
                row = await cur2.fetchone()
                extra = {}
                try:
                    extra = json.loads(row["extra"] or "{}")
                except (TypeError, ValueError, AttributeError):
                    pass
                selected_cvs, cv_pick = await _pick_cvs(conn, {**job, "description": final_desc}, cv_id=cv_id)
                cv_text = "\n".join((c.get("full_text") or "") for c in selected_cvs)
                reqs = req_mod.extract_requirements(final_desc)
                match = req_mod.match_requirements(reqs, cv_text)
                pb, pb_reason, pb_conf = seller_mod.classify_detailed(
                    job.get("company"), final_desc, extra.get("recruiter"), page_url
                )
                wm = geo_mod.classify_work_mode(job.get("title"), final_desc)
                office_days = geo_mod.extract_office_days(final_desc)
                expenses = geo_mod.has_paid_expenses(final_desc)
                prev_attempts = int(extra.get("description_fetch_attempts") or 0)
                if is_stub or kept_old:
                    extra["description_fetch_attempts"] = prev_attempts + 1
                    extra["last_description_fetch_error"] = "stub/cookie/empty page"
                else:
                    extra["description_fetch_attempts"] = 0
                    extra.pop("last_description_fetch_error", None)
                extra.update({
                    "requirements_status": match["status"],
                    "requirements_unmet": [r["value"] for r in match["unmet"]],
                    "posted_by": pb,
                    "posted_by_reason": pb_reason,
                    "posted_by_confidence": pb_conf,
                    "work_mode": wm or extra.get("work_mode"),
                    "office_days_per_week": office_days if office_days is not None else extra.get("office_days_per_week"),
                    "expenses_paid": expenses if expenses is not None else extra.get("expenses_paid"),
                    "vacancy_closed": closed or False,
                    "closed_checked_at": checked_at,
                    "jd_is_stub": is_stub,
                })
                if not is_stub and not kept_old:
                    for k in (
                        "manual_review_required", "manual_review_reason",
                        "manual_review_url", "challenge_required_at",
                    ):
                        extra.pop(k, None)
                await conn.execute(
                    "UPDATE jobs SET description=?, fetched_at=?, extra=? WHERE id=?",
                    (final_desc, checked_at, json.dumps(extra, ensure_ascii=False), jid),
                )
                await conn.commit()
            return {
                "job_id": jid,
                "ok": True,
                "status": "ok",
                "url": page_url,
                "selector": payload.get("selector"),
                "description_length": len(final_desc),
                "description_preview": final_desc[:400],
                "kept_previous_description": kept_old,
                "jd_is_stub": is_stub,
                "description_fetch_attempts": extra.get("description_fetch_attempts"),
                "requirements_status": match["status"],
                "requirements_unmet": [r["value"] for r in match["unmet"]],
                "posted_by": pb,
                "posted_by_confidence": pb_conf,
                "work_mode": extra.get("work_mode"),
                "office_days_per_week": extra.get("office_days_per_week"),
                "expenses_paid": extra.get("expenses_paid"),
                "vacancy_closed": closed or False,
                "closed_checked_at": checked_at,
                "cv_used": cv_pick,
            }

        async def _mark_job_challenge(jid: str, kind: str, url: str) -> None:
            """Record challenge/manual-review state without consuming JD attempts."""
            try:
                async with db.connect(settings.db_path) as cconn:
                    cur_c = await cconn.execute("SELECT extra FROM jobs WHERE id=?", (jid,))
                    rc = await cur_c.fetchone()
                    ex_c = {}
                    if rc and rc["extra"]:
                        try:
                            ex_c = json.loads(rc["extra"] or "{}")
                        except (TypeError, ValueError):
                            ex_c = {}
                    ex_c["last_description_fetch_error"] = f"challenge_required:{kind}"[:120]
                    ex_c["challenge_required_at"] = now_iso()
                    ex_c["manual_review_required"] = True
                    ex_c["manual_review_reason"] = f"anti-bot challenge/403: {kind}"
                    ex_c["manual_review_url"] = url
                    await cconn.execute(
                        "UPDATE jobs SET extra=? WHERE id=?",
                        (json.dumps(ex_c, ensure_ascii=False), jid),
                    )
                    await cconn.commit()
            except Exception:  # noqa: BLE001 - accounting must never break the batch
                pass

        async def _bump_fetch_attempt(jid: str, reason: str) -> None:
            try:
                async with db.connect(settings.db_path) as bconn:
                    cur_b = await bconn.execute("SELECT extra FROM jobs WHERE id=?", (jid,))
                    rb = await cur_b.fetchone()
                    ex_b = {}
                    if rb and rb["extra"]:
                        try:
                            ex_b = json.loads(rb["extra"] or "{}")
                        except (TypeError, ValueError):
                            ex_b = {}
                    ex_b["description_fetch_attempts"] = int(ex_b.get("description_fetch_attempts") or 0) + 1
                    ex_b["last_description_fetch_error"] = reason[:120]
                    await bconn.execute(
                        "UPDATE jobs SET extra=? WHERE id=?",
                        (json.dumps(ex_b, ensure_ascii=False), jid),
                    )
                    await bconn.commit()
            except Exception:  # noqa: BLE001 - attempt accounting must never break the batch
                pass

        for idx, job in enumerate(jobs):
            elapsed = time.monotonic() - batch_start
            remaining_budget = batch_budget_s - elapsed
            if idx > 0 and remaining_budget <= 1.0:
                remaining_ids = [j["id"] for j in jobs[idx:]] + deferred_ids
                break
            url = job.get("apply_url") or job.get("url")
            if not url:
                results.append({
                    "job_id": job["id"], "ok": False, "status": "no_url",
                    "error": {"code": "no_url", "message": "job has no URL",
                              "retryable": False, "next_action": "use apply URL from stored job"},
                    "error_message": "no URL", "retryable": False,
                })
                continue
            fetch_url = url
            if source_for_url(url, settings) == "glassdoor":
                extra = job.get("_extra_parsed") or {}
                serp = extra.get("source_page_url")
                gd_id = job.get("source_job_id")
                if not gd_id:
                    try:
                        from urllib.parse import parse_qs as _pqs, urlsplit as _urlsplit
                        gd_id = (_pqs(_urlsplit(url).query).get("jl") or [None])[0]
                    except Exception:  # noqa: BLE001
                        gd_id = None
                if serp and gd_id and is_glassdoor_serp_url(serp):
                    # Full JD lives in the SERP detail pane selected by ?jl=;
                    # direct /job-listing/ URLs are Cloudflare-protected.
                    fetch_url = glassdoor_select_job_url(serp, gd_id) or url
            job_paced = is_paced_url(settings, url)
            item_timeout_s = FETCH_PACED_ITEM_TIMEOUT_S if job_paced else FETCH_ITEM_TIMEOUT_S
            timeout_s = min(item_timeout_s, max(2.0, remaining_budget))

            async def _do_fetch(target_url: str = fetch_url) -> dict[str, Any]:
                # Keep the single-argument call contract used by test doubles and
                # existing wrappers; BrowserSession.open returns the challenge
                # payload directly when the protected page is blocked.
                opened = await sess.open(target_url)
                if isinstance(opened, dict) and opened.get("status") == "challenge_required":
                    raise ChallengeRequiredError(opened)
                if isinstance(opened, dict) and opened.get("ok") is False and opened.get("code") == "pacing_blocked":
                    raise ChallengeRequiredError(opened)
                await sess._active().wait_for_timeout(900)
                payload = await sess.evaluate(_EXTRACT_JD_JS) or {}
                open_status = opened.get("http_status") if isinstance(opened, dict) else None
                open_title = opened.get("title") if isinstance(opened, dict) else ""
                text_sample = str(payload.get("text") or payload.get("body_text_sample") or "")
                if detect_challenge_page(open_status, open_title, text_sample):
                    note_fn = getattr(sess, "note_challenge", None)
                    ch = (
                        note_fn(target_url, open_status, open_title, text_sample,
                                action="fetch_job_description")
                        if callable(note_fn) else None
                    )
                    raise ChallengeRequiredError({
                        "status": "challenge_required",
                        "source": source_for_url(target_url, settings),
                        "challenge": ch,
                        "http_status": open_status,
                        "error": "Anti-bot challenge detected while fetching description — automatic retries are disabled.",
                        "next_action": (
                            "Ask the user to complete verification in the visible Edge window, then call "
                            "browser_snapshot/browser_wait and retry only pending_challenge_job_ids once; "
                            "otherwise use manual_review_urls/direct link or resolve the original employer/ATS posting."
                        ),
                    })
                return payload

            try:
                eval_res = await asyncio.wait_for(_do_fetch(), timeout=timeout_s)
            except ChallengeRequiredError as exc:
                blocked = exc.payload
                ch = blocked.get("challenge") if isinstance(blocked.get("challenge"), dict) else {}
                kind = str(ch.get("kind") or "challenge")
                src = source_for_url(url, settings)
                await _mark_job_challenge(job["id"], kind, url)
                # Stop this source on the first challenge: no automatic retry.
                block_map = {
                    k: ch.get(k) for k in (
                        "kind", "http_status", "title", "marker", "url", "detected_at",
                    ) if ch.get(k) is not None
                }
                blocked_item = {
                    "job_id": job["id"], "ok": False, "status": "challenge_required",
                    "url": url, "source": src,
                    "manual_review_url": blocked.get("manual_review_url") or url,
                    "challenge": block_map,
                    "user_action_required": True,
                    "retryable": False,
                    "error": {
                        "code": "challenge_required",
                        "message": blocked.get("error") or "Anti-bot challenge detected",
                        "retryable": False,
                        "next_action": blocked.get("next_action") or (
                            "Complete the verification in the visible Edge window (or use the direct link/"
                            "original source), then retry only pending_challenge_job_ids once."
                        ),
                        "auto_retry": False,
                    },
                    "error_message": f"challenge_required: {kind}",
                }
                if blocked.get("computer_use_required"):
                    blocked_item["computer_use_required"] = True
                    if blocked.get("computer_use"):
                        blocked_item["computer_use"] = blocked.get("computer_use")
                    if blocked.get("next_action"):
                        blocked_item["next_action"] = blocked.get("next_action")
                results.append(blocked_item)
                challenge_required_ids.append(job["id"])
                manual_review_urls.append({"job_id": job["id"], "url": url, "source": src})
                all_remaining_ids = [j["id"] for j in jobs[idx + 1:]] + deferred_ids
                pending_same = [
                    job["id"],
                    *[
                        rid for rid in all_remaining_ids
                        if source_for_url(url_by_id.get(rid, ""), settings) == src
                    ],
                ]
                for pid in pending_same:
                    if pid not in pending_challenge_job_ids:
                        pending_challenge_job_ids.append(pid)
                remaining_ids = [j["id"] for j in jobs[idx + 1:]] + deferred_ids
                break
            except asyncio.TimeoutError:
                retryable_ids.append(job["id"])
                await _bump_fetch_attempt(job["id"], f"timeout after {timeout_s:.1f}s")
                results.append({
                    "job_id": job["id"], "ok": False, "status": "timeout",
                    "error": {
                        "code": "item_timeout",
                        "message": f"item timed out after {timeout_s:.1f}s; later items were still attempted",
                        "retryable": True,
                        "next_action": "retry only this job_id in a later small batch",
                    },
                    "error_message": "timeout", "retryable": True,
                })
                continue
            except Exception as exc:  # noqa: BLE001 - one item never blanks the batch
                retryable_ids.append(job["id"])
                await _bump_fetch_attempt(job["id"], f"{type(exc).__name__}: {str(exc)[:100]}")
                results.append({
                    "job_id": job["id"], "ok": False, "status": "error",
                    "error": {
                        "code": type(exc).__name__,
                        "message": str(exc)[:200],
                        "retryable": True,
                        "next_action": "retry only this job_id; if it repeats, open the URL manually in browser",
                    },
                    "error_message": f"{type(exc).__name__}: {str(exc)[:120]}",
                    "retryable": True,
                })
                continue
            try:
                item = await _process(job, eval_res)
                results.append(item)
                succeeded += 1
            except Exception as exc:  # noqa: BLE001
                retryable_ids.append(job["id"])
                results.append({
                    "job_id": job["id"], "ok": False, "status": "error",
                    "error": {
                        "code": "persist_error", "message": str(exc)[:200],
                        "retryable": True,
                        "next_action": "retry only this job_id",
                    },
                    "error_message": f"persist_error: {str(exc)[:120]}",
                    "retryable": True,
                })

        computer_use_required = any(
            isinstance(r, dict) and r.get("computer_use_required") for r in results
        )
        computer_use = next(
            (r.get("computer_use") for r in results
             if isinstance(r, dict) and r.get("computer_use_required")),
            None,
        )
        for res_item in results:
            if not isinstance(res_item, dict):
                continue
            internal = str(res_item.get("job_id") or "")
            requested = requested_by_internal.get(internal)
            if requested and requested != internal:
                res_item.setdefault("requested_job_id", requested)
                res_item.setdefault("resolved_by", resolved_by_map.get(internal))
        out = {
            "results": results,
            "requested": len(clean_ids),
            "attempted": len(results),
            "succeeded": succeeded,
            "failed": len(results) - succeeded,
            "job_id_resolution": {
                "recovered": resolved_refs,
                "unresolved": unresolved_refs,
                "recovered_count": len(resolved_refs),
                "unresolved_count": len(unresolved_refs),
            },
            "remaining_job_ids": remaining_ids,
            "retryable_job_ids": retryable_ids,
            "challenge_required_job_ids": challenge_required_ids,
            "pending_challenge_job_ids": pending_challenge_job_ids,
            "manual_review_urls": manual_review_urls,
            "user_action_required": bool(challenge_required_ids),
            "auto_retry": False if challenge_required_ids else None,
            "has_more": bool(remaining_ids),
            "truncated": False,
            "page_limited_by_budget": bool(remaining_ids),
            "note": (
                (
                    "Anti-bot challenge/403 stopped this source; automatic retry is disabled. Switch to "
                    "computer-use:computer-use (mcp__node_repl__js, main agent only) and follow "
                    "computer_use.native_edge: native Edge is launched with the Work Researcher profile; "
                    "try up to max_attempts=10 consecutive attempts clicking 'Verify you are human' (fresh "
                    "element index) and wait up to verify_timeout_s=35s after each click for the real jobs "
                    "page ('Additional Verification Required' can be transitional). On success close native "
                    "Edge gracefully (close_hint/CloseMainWindow) and call browser_open(url, "
                    "captcha_verified=true) once to confirm and continue; never exceed 10 attempts or "
                    "auto-loop CAPTCHA; otherwise use manual_review_urls/original source."
                    if computer_use_required else
                    "Anti-bot challenge/403 stopped this source; automatic retry is disabled. Complete "
                    "verification in the visible Edge window (or use manual_review_urls/original source), "
                    "then call browser_snapshot/browser_wait and retry only pending_challenge_job_ids once."
                )
                if challenge_required_ids else (
                    f"Batch budget ({batch_budget_s:.0f}s) reached; call again for remaining_job_ids"
                    if remaining_ids else ("partial: retry retryable_job_ids only" if retryable_ids else "ok")
                )
            ),
        }
        if computer_use_required:
            out["computer_use_required"] = True
            if computer_use:
                out["computer_use"] = computer_use
        return out

    @mcp.tool()
    async def list_stored_jobs(
        query: str | None = None,
        company: str | None = None,
        location: str | None = None,
        source: str | None = None,
        search_id: str | None = None,
        job_id: str | None = None,
        url: str | None = None,
        app_status: str | None = None,
        posted_by: str | None = None,
        requirements_status: str | None = None,
        location_status: str | None = None,
        days_old: int = 30,
        offset: int = 0,
        limit: int = 20,
        cursor: str | None = None,
        compact: bool = True,
    ) -> dict:
        """Search the LOCAL job database without board calls (use INSTEAD of SQL/Bash).

        Default returns concise <=6 KB pages: id/title/company/location/preliminary
        search score/status/url/<=200-char rationale with total/offset/limit/has_more.
        Page through `next_cursor`/`next_offset`. Pass compact=False for full rows
        (descriptions excerpts, provenance, requirements flags), or job_id for one
        vacancy. Use get_job(include_description=true) for the full description."""
        cursor_data = _decode_cursor(cursor) if cursor else None
        if cursor and cursor_data is None:
            return _error_payload(
                "invalid_cursor", "cursor is malformed",
                next_action="repeat list_stored_jobs without cursor",
            )
        if cursor_data:
            if isinstance(cursor_data.get("compact"), bool):
                compact = bool(cursor_data["compact"])
            if isinstance(cursor_data.get("offset"), int) and cursor_data["offset"] >= 0:
                offset = cursor_data["offset"]
            # A cursor is self-contained: restore the exact query scope so that
            # continuation never silently switches to a global/different listing.
            for key in (
                "query", "company", "location", "source", "search_id", "job_id",
                "url", "app_status", "posted_by", "requirements_status",
                "location_status",
            ):
                if key in cursor_data:
                    val = cursor_data.get(key)
                    if key == "search_id":
                        search_id = val if isinstance(val, str) else None
                    elif key == "query":
                        query = val if isinstance(val, str) else None
                    elif key == "company":
                        company = val if isinstance(val, str) else None
                    elif key == "location":
                        location = val if isinstance(val, str) else None
                    elif key == "source":
                        source = val if isinstance(val, str) else None
                    elif key == "job_id":
                        job_id = val if isinstance(val, str) else None
                    elif key == "url":
                        url = val if isinstance(val, str) else None
                    elif key == "app_status":
                        app_status = val if isinstance(val, str) else None
                    elif key == "posted_by":
                        posted_by = val if isinstance(val, str) else None
                    elif key == "requirements_status":
                        requirements_status = val if isinstance(val, str) else None
                    elif key == "location_status":
                        location_status = val if isinstance(val, str) else None
            if isinstance(cursor_data.get("days_old"), int) and cursor_data["days_old"] >= 0:
                days_old = cursor_data["days_old"]
            if isinstance(cursor_data.get("limit"), int) and cursor_data["limit"] >= 1:
                limit = cursor_data["limit"]
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        cursor_scope: dict[str, Any] = {
            k: v for k, v in {
                "search_id": search_id, "query": query, "company": company,
                "location": location, "source": source, "job_id": job_id,
                "url": url, "app_status": app_status, "posted_by": posted_by,
                "requirements_status": requirements_status,
                "location_status": location_status,
            }.items() if v is not None
        }
        if not search_id:
            cursor_scope["days_old"] = int(days_old)
        async with db.connect(settings.db_path) as conn:
            joins = ""
            where = ["1=1"]
            args: list[Any] = []
            if search_id:
                joins = " JOIN search_results sr ON sr.job_id = j.id"
                where.append("sr.search_id = ?")
                args.append(search_id)
            else:
                where.append("j.last_seen >= datetime('now', ?)")
                args.append(f"-{int(days_old)} days")
            if job_id:
                where.append("j.id = ?")
                args.append(job_id)
            if query:
                where.append("(lower(j.title) LIKE ? OR lower(COALESCE(j.description,'')) LIKE ?)")
                q_low = f"%{query.lower()}%"
                args.extend([q_low, q_low])
            if company:
                where.append("lower(COALESCE(j.company,'')) LIKE ?")
                args.append(f"%{company.lower()}%")
            if location:
                where.append("lower(COALESCE(j.location_text,'')) LIKE ?")
                args.append(f"%{location.lower()}%")
            if source:
                where.append("lower(j.source) = ?")
                args.append(source.lower())
            if url:
                u_key = dedup._url_key(url) or url.lower()
                where.append("(lower(COALESCE(j.url,'')) LIKE ? OR lower(COALESCE(j.apply_url,'')) LIKE ?)")
                args.extend([f"%{u_key.split('::')[-1]}%", f"%{u_key.split('::')[-1]}%"])

            sql = (
                "SELECT j.id, j.title, j.company, j.location_text, j.salary_raw, "
                "j.posted_at, j.source, j.source_job_id, j.url, j.apply_url, "
                "j.extra, j.description, "
                "j.first_seen, j.last_seen, "
                "(SELECT MAX(sr2.score) FROM search_results sr2 WHERE sr2.job_id = j.id) AS search_score, "
                "(SELECT a.status FROM applications a WHERE a.job_id=j.id ORDER BY a.updated_at DESC LIMIT 1) AS app_status "
                f"FROM jobs j{joins} WHERE {' AND '.join(where)} "
                + ("ORDER BY sr.rank ASC" if search_id else "ORDER BY j.last_seen DESC")
                + " LIMIT 500"
            )
            cur = await conn.execute(sql, args)
            raw_rows = [dict(r) for r in await cur.fetchall()]
            filtered: list[dict[str, Any]] = []
            hist_input: dict[str, dict[str, Any]] = {}
            for r in raw_rows:
                extra = {}
                try:
                    extra = json.loads(r["extra"] or "{}")
                except (TypeError, ValueError):
                    pass
                pb = extra.get("posted_by")
                rs = extra.get("requirements_status") or "unknown"
                ls = extra.get("location_status")
                ast = r["app_status"]
                if posted_by and (pb or "").lower() != posted_by.lower():
                    continue
                if requirements_status and rs.lower() != requirements_status.lower():
                    continue
                if location_status and (ls or "").lower() != location_status.lower():
                    continue
                if app_status:
                    if app_status.lower() == "none" and ast is not None:
                        continue
                    if app_status.lower() != "none" and (ast or "").lower() != app_status.lower():
                        continue
                desc = (r["description"] or "").strip()
                hist_input[r["id"]] = {
                    "id": r["id"], "title": r["title"], "company": r["company"],
                    "url": r["url"], "apply_url": r["apply_url"],
                    "source": r["source"], "source_job_id": r["source_job_id"],
                    "description": r["description"], "extra": r["extra"],
                }
                filtered.append({
                    "job_id": r["id"],
                    "title": r["title"],
                    "company": r["company"],
                    "location": r["location_text"],
                    "salary": r["salary_raw"],
                    "posted_at": r["posted_at"],
                    "source": r["source"],
                    "url": r["url"],
                    "search_score": r.get("search_score"),
                    "app_status": ast,
                    "posted_by": pb,
                    "posted_by_confidence": extra.get("posted_by_confidence"),
                    "work_mode": extra.get("work_mode"),
                    "location_status": ls,
                    "requirements_status": rs,
                    "requirements_unmet": extra.get("requirements_unmet"),
                    "has_description": len(desc) > 200,
                    "description_excerpt": re.sub(r"\s+", " ", desc)[:200] if desc else None,
                    "description_excerpt_only": True,
                    "first_seen": r["first_seen"],
                    "last_seen": r["last_seen"],
                    "observed": bool(extra.get("observed")),
                    "observed_at": extra.get("observed_at"),
                    "discovered_via": extra.get("discovered_via"),
                    "canonical_url_key": extra.get("canonical_url_key"),
                })
            # History enrichment is only needed for the records returned on this
            # page (not for all 500 candidates scanned by the query).
            candidate_page = filtered[offset:offset + limit]
            try:
                list_hist = await db.history_summaries(
                    conn,
                    [hist_input[it["job_id"]] for it in candidate_page if it["job_id"] in hist_input],
                )
            except Exception:  # noqa: BLE001
                list_hist = {}
            for item in candidate_page:
                h = list_hist.get(item["job_id"])
                if h:
                    item["app_status"] = h.get("application_status") or item.get("app_status")
                    item["history_kind"] = h.get("history_kind")
                    item["prior_application"] = bool(h.get("prior_application"))
                    item["possible_matches_count"] = h.get("possible_count", 0)
            if compact:
                total = len(filtered)
                candidates = [_compact_stored_record(item) for item in candidate_page]
                out: dict[str, Any] = {
                    "jobs": [],
                    "count": 0,
                    "returned": 0,
                    "total": total,
                    "offset": offset,
                    "limit": limit,
                    "has_more": False,
                    "next_offset": None,
                    "next_cursor": None,
                    "truncated": False,
                    "page_limited_by_budget": False,
                    "compact": True,
                    "detail_hint": (
                        "Compact stored records; call get_job(job_ids=[...], include_description=true) "
                        "for full detail or list_stored_jobs(compact=false) for verbose rows."
                    ),
                }

                def _render_stored(visible_jobs: list[dict[str, Any]], cut: bool) -> int:
                    next_off = offset + len(visible_jobs) if offset + len(visible_jobs) < total else None
                    if not visible_jobs and next_off == offset:
                        next_off = (offset + 1) if (out.get("page_error") and offset + 1 < total) else None
                    out["jobs"] = visible_jobs
                    out["count"] = len(visible_jobs)
                    out["returned"] = len(visible_jobs)
                    out["has_more"] = next_off is not None
                    out["next_offset"] = next_off
                    out["next_cursor"] = (
                        _encode_cursor({
                            "offset": next_off, "compact": True,
                            "limit": limit, **cursor_scope,
                        })
                        if next_off is not None else None
                    )
                    out["page_limited_by_budget"] = bool(cut)
                    _, wire = _finish_budgeted(
                        out,
                        trimmed=bool(cut),
                        omitted=["jobs_after_page_budget"] if cut else None,
                        details=True,
                        page={"returned": len(visible_jobs), "total": total, "offset": offset,
                              "hasMore": next_off is not None},
                        limit_bytes=COMPACT_PAGE_BYTES,
                    )
                    return wire

                def _shrink_stored_optional(visible_now: list[dict[str, Any]], cut_now: bool) -> None:
                    while _wire_bytes(_compact_json(out)) > COMPACT_PAGE_BYTES:
                        for key in ("diagnostics_hint", "detail_hint", "diagnostics_omitted"):
                            if key in out:
                                out.pop(key, None)
                                break
                        else:
                            break
                        _render_stored(visible_now, cut_now)

                visible_jobs: list[dict[str, Any]] = []
                cut = False
                overflow = False
                for rec in candidates:
                    trial = visible_jobs + [rec]
                    wire = _render_stored(trial, False)
                    if wire <= COMPACT_PAGE_BYTES:
                        visible_jobs = trial
                        continue
                    if not visible_jobs:
                        minimal = {
                            k: rec.get(k) for k in (
                                "id", "job_id", "title", "company", "location",
                                "match_score", "score_kind", "verdict", "status",
                                "url", "rationale",
                            )
                        }
                        minimal["rationale"] = _clip_text(minimal.get("rationale"), 120)
                        wire = _render_stored([minimal], True)
                        if wire > COMPACT_PAGE_BYTES:
                            _shrink_stored_optional([minimal], True)
                            wire = _render_stored([minimal], True)
                        if wire <= COMPACT_PAGE_BYTES:
                            visible_jobs = [minimal]
                            out["records_compacted"] = 1
                        else:
                            overflow = True
                    cut = True
                    break
                if overflow:
                    rec0 = candidates[0] if candidates else {}
                    skipped_id = str(rec0.get("job_id") or rec0.get("id") or "") or None
                    next_off = offset + 1 if offset + 1 < total else None
                    out["jobs"] = []
                    out["count"] = 0
                    out["returned"] = 0
                    out["has_more"] = next_off is not None
                    out["next_offset"] = next_off
                    out["next_cursor"] = (
                        _encode_cursor({
                            "offset": next_off, "compact": True,
                            "limit": limit, **cursor_scope,
                        })
                        if next_off is not None else None
                    )
                    out["page_limited_by_budget"] = True
                    out["page_error"] = {
                        "code": "page_budget_exceeded",
                        "message": "Even the minimal stored-job record exceeds the page byte budget",
                        "job_id": skipped_id,
                        "next_action": (
                            "call get_job(job_ids=[job_id], include_description=true) for this "
                            "vacancy and continue with next_cursor/next_offset"
                        ),
                    }
                    out["skipped_job_ids"] = [skipped_id] if skipped_id else []
                    for key in ("detail_hint", "diagnostics_hint", "diagnostics_omitted"):
                        out.pop(key, None)
                        _render_stored([], True)
                        if _wire_bytes(_compact_json(out)) <= COMPACT_PAGE_BYTES:
                            break
                    _render_stored([], True)
                    return _budgeted_result(out)
                if len(visible_jobs) < len(candidates):
                    cut = True
                _render_stored(visible_jobs, cut)
                return _budgeted_result(out)
            page, cut_by_budget = _fit_items(candidate_page)
            next_offset = offset + len(page) if offset + len(page) < len(filtered) else None
            return {
                "jobs": page,
                "count": len(page),
                "returned": len(page),
                "total": len(filtered),
                "offset": offset,
                "limit": limit,
                "has_more": next_offset is not None,
                "next_offset": next_offset,
                "next_cursor": (
                    _encode_cursor({
                        "offset": next_offset, "compact": False,
                        "limit": limit, **cursor_scope,
                    })
                    if next_offset is not None else None
                ),
                "truncated": False,
                "page_limited_by_budget": cut_by_budget,
                "compact": False,
            }

    @mcp.tool()
    async def submit_job_observations(
        observations: list[dict] | None = None,
        observation_type: str = "search_cards",
        task_id: str | None = None,
        search_id: str | None = None,
        cv_id: str | None = None,
        role_domain: str | None = None,
        query: str | None = None,
        location_policy: str = "auto",
        source_statuses: dict[str, str] | None = None,
        compact: bool = True,
        offset: int = 0,
        limit: int | None = None,
    ) -> dict:
        """Feed browser-discovered jobs into the SAME unified dedup/screening pipeline.

        Validates each item; one bad row never discards valid rows. `source_statuses`
        records an honest browser pass even with zero findings, e.g.
        {"cv-library": "empty", "glassdoor": "partial"}; allowed statuses are
        ok|empty|partial|blocked|browser_required|error|challenge_required|manual_review.

        Compact default returns <=6 KB pages of concise per-job records (id/title/
        company/location/preliminary score/status/url/<=200-char rationale) with
        explicit total/offset/limit/has_more metadata; pass compact=False for
        verbose per-item merge/conflict details. Use list_stored_jobs(search_id=...)
        or get_job for stored details."""
        from .domain import ObservationIn
        from .textutils import is_salary_estimate_text, parse_salary

        status_map: dict[str, str] = {}
        allowed_statuses = {
            "ok", "empty", "partial", "blocked", "browser_required", "error",
            "challenge_required", "manual_review",
        }
        for raw_src, raw_st in (source_statuses or {}).items():
            src = str(raw_src or "").strip().lower()
            st = str(raw_st or "").strip().lower()
            if not src:
                continue
            if st not in allowed_statuses:
                return _error_payload(
                    "invalid_source_status",
                    f"invalid status {st!r} for source {src!r}",
                    next_action=("use ok|empty|partial|blocked|browser_required|error|"
                                 "challenge_required|manual_review"),
                )
            status_map[src] = st
        valid_cards: list[JobCard] = []
        valid_indices: list[int] = []
        errors: list[dict[str, Any]] = []
        for idx, o in enumerate(observations or []):
            if not isinstance(o, dict):
                errors.append({"index": idx, "error": "observation must be an object"})
                continue
            try:
                obs = ObservationIn(**o)
            except Exception as exc:  # noqa: BLE001
                errors.append({
                    "index": idx,
                    "title": o.get("title"),
                    "source": o.get("source"),
                    "error": str(exc)[:200],
                })
                continue
            if not (obs.title or obs.url):
                errors.append({"index": idx, "error": "observation needs title or url"})
                continue
            sal = parse_salary(obs.salary_raw)
            # Server receipt time is always recorded; a client-claimed
            # observed_at is accepted only when it is not in the future.
            received_at = datetime.now(UTC)
            received_iso = received_at.isoformat(timespec="seconds")
            observed_value = received_iso
            future_claim = False
            if obs.observed_at is not None:
                ro = obs.observed_at
                if ro.tzinfo is None:
                    ro = ro.replace(tzinfo=UTC)
                if ro <= received_at:
                    observed_value = ro.isoformat()
                else:
                    future_claim = True
            discovered_via = (obs.discovered_via or "browser_observation").strip()
            ext_id = dedup.extract_external_identity(
                source=obs.source, source_job_id=obs.source_job_id,
                url=obs.url, title=obs.title, description=obs.description,
            )
            if obs.requisition_id and not ext_id.get("requisition_id"):
                ext_id["requisition_id"] = obs.requisition_id.strip().lower()
            salary_source = obs.salary_source
            if salary_source is None and obs.salary_raw:
                raw_sal_low = obs.salary_raw.strip().lower()
                if is_salary_estimate_text(obs.salary_raw):
                    salary_source = "aggregator_estimate"
                elif re.search(r"\d", obs.salary_raw):
                    salary_source = "advertised"
                elif raw_sal_low not in ("not disclosed", "competitive", "unspecified", "negotiable"):
                    salary_source = None
            extra_obs: dict[str, Any] = {
                "observed": True,
                "discovered_via": discovered_via,
                "observed_at": observed_value,
                "received_at": received_iso,
                "provenance": "browser_or_manual_observation",
                "external_identity": ext_id,
                "canonical_url_key": dedup._url_key(obs.url),
            }
            if future_claim:
                extra_obs["observed_at_future_ignored"] = True
            if salary_source:
                extra_obs["salary_source"] = salary_source
            if obs.requisition_id:
                extra_obs["requisition_id"] = obs.requisition_id.strip()
            if obs.verification_status:
                extra_obs["verification_status"] = obs.verification_status
            if obs.attractiveness_reasons:
                extra_obs["attractiveness_reasons"] = list(obs.attractiveness_reasons)
            source_page_url = obs.source_page_url
            if not source_page_url and obs.source.strip().lower() == "glassdoor":
                try:
                    from .browser import get_session as _get_browser_session
                    _bs = _get_browser_session(settings)
                    if _bs.running and _bs._page is not None:
                        cur_u = _bs._page.url
                        if is_glassdoor_serp_url(cur_u):
                            source_page_url = glassdoor_base_serp_url(cur_u) or None
                except Exception:  # noqa: BLE001
                    source_page_url = None
            if source_page_url:
                spu = str(source_page_url).strip()
                if spu.startswith(("http://", "https://")) and len(spu) <= 600:
                    extra_obs["source_page_url"] = spu
            if obs.work_mode:
                extra_obs["work_mode"] = obs.work_mode
                extra_obs["work_mode_source"] = "observed_payload"
            if obs.rotation_pattern:
                extra_obs["rotation_pattern"] = obs.rotation_pattern
            valid_cards.append(JobCard(
                source=obs.source.strip().lower(),
                source_job_id=obs.source_job_id,
                url=obs.url,
                apply_url=obs.url,
                title=obs.title,
                company=obs.company,
                location_text=obs.location_text,
                salary_raw=obs.salary_raw,
                salary_min=sal[0],
                salary_max=sal[1],
                salary_period=sal[2],
                contract_type=obs.contract_type,
                work_from_home=obs.work_from_home,
                description=obs.description,
                posted_at=obs.posted_at,
                extra=extra_obs,
            ))
            valid_indices.append(idx)

        if not valid_cards and not status_map:
            total_errors = len(errors)
            offset_eff = max(0, int(offset))
            page_limit = max(1, min(int(limit), 100)) if limit is not None else (20 if compact else max(1, total_errors))
            if compact:
                compact_errors = [_compact_observation_record(it, None, None) for it in errors]
                candidates = compact_errors[offset_eff: offset_eff + page_limit]
                out: dict[str, Any] = {
                    "stored": 0,
                    "invalid": len(errors),
                    "duplicates_merged": 0,
                    "search_id": search_id,
                    "items": [],
                    "items_total": total_errors,
                    "items_returned": 0,
                    "items_truncated": False,
                    "total": total_errors,
                    "offset": offset_eff,
                    "limit": page_limit,
                    "has_more": False,
                    "next_offset": None,
                    "has_more_items": False,
                    "truncated": False,
                    "compact": True,
                    "page_limited_by_budget": False,
                }

                def _render_invalid(visible: list[dict[str, Any]], cut: bool) -> int:
                    next_off = offset_eff + len(visible) if offset_eff + len(visible) < total_errors else None
                    if not visible and next_off == offset_eff:
                        next_off = None
                    out["items"] = visible
                    out["items_returned"] = len(visible)
                    out["items_truncated"] = bool(cut or next_off is not None)
                    out["has_more"] = next_off is not None
                    out["next_offset"] = next_off
                    out["has_more_items"] = next_off is not None
                    out["page_limited_by_budget"] = bool(cut)
                    _, wire = _finish_budgeted(
                        out, trimmed=bool(cut),
                        omitted=["items_after_page_budget"] if cut else None,
                        details=True,
                        page={"returned": len(visible), "total": total_errors,
                              "offset": offset_eff, "hasMore": next_off is not None},
                        limit_bytes=COMPACT_PAGE_BYTES,
                    )
                    return wire

                visible: list[dict[str, Any]] = []
                cut = False
                for rec in candidates:
                    trial = visible + [rec]
                    if _render_invalid(trial, False) <= COMPACT_PAGE_BYTES:
                        visible = trial
                        continue
                    if not visible:
                        next_off = offset_eff + 1 if offset_eff + 1 < total_errors else None
                        out["page_error"] = {
                            "code": "page_budget_exceeded",
                            "message": "Even the minimal invalid-observation record exceeds the page byte budget",
                            "index": rec.get("index"),
                            "next_action": "continue with next_offset/offset",
                        }
                        out["has_more"] = next_off is not None
                        out["next_offset"] = next_off
                        out["next_cursor"] = None
                        out["page_limited_by_budget"] = True
                        _render_invalid([], True)
                        return _budgeted_result(out)
                    cut = True
                    break
                if len(visible) < len(candidates):
                    cut = True
                _render_invalid(visible, cut)
                return _budgeted_result(out)
            page = errors[offset_eff: offset_eff + page_limit] if (limit is not None or offset_eff) else errors
            return {
                "stored": 0,
                "invalid": len(errors),
                "duplicates_merged": 0,
                "search_id": search_id,
                "items": page,
                "items_total": total_errors,
                "items_returned": len(page),
                "total": total_errors,
                "offset": offset_eff,
                "limit": page_limit if limit is not None else None,
                "has_more": (offset_eff + len(page)) < total_errors,
                "next_offset": (offset_eff + len(page)) if (offset_eff + len(page)) < total_errors else None,
                "compact": False,
            }

        eff_query = query or ((valid_cards[0].title if valid_cards else None) or "browser observation")
        pinned_cv = None
        pinned_domain = None
        from .cvmanager import domain_track as _domain_track
        from .cvmanager import normalize_domain as _norm_domain
        if search_id:
            async with db.connect(settings.db_path) as pconn:
                cur = await pconn.execute("SELECT params, stats FROM searches WHERE id=?", (search_id,))
                srow = await cur.fetchone()
                if srow:
                    try:
                        sp = json.loads(srow["params"] or "{}")
                        ss = json.loads(srow["stats"] or "{}")
                    except (TypeError, ValueError):
                        sp, ss = {}, {}
                    pin = ss.get("cv_pinning") or {}
                    pinned_cv = pin.get("cv_id") or sp.get("cv_id")
                    pinned_domain = pin.get("role_domain") or sp.get("role_domain")
                    if cv_id and pinned_cv and cv_id != pinned_cv:
                        return _error_payload(
                            "cv_pin_conflict",
                            f"search_id {search_id} is pinned to CV {pinned_cv}; refusing observations with {cv_id}",
                            next_action="use the pinned CV for this search_id, or start a NEW search_id for the other CV track",
                            pinned_cv_id=pinned_cv, pinned_role_domain=pinned_domain,
                            requested_cv_id=cv_id, search_id=search_id,
                        )
                    if (
                        role_domain and pinned_domain
                        and _domain_track(_norm_domain(role_domain)) != _domain_track(_norm_domain(pinned_domain))
                    ):
                        return _error_payload(
                            "domain_pin_conflict",
                            f"search_id {search_id} is pinned to role_domain={pinned_domain}; refusing {role_domain}",
                            next_action="use the pinned role_domain or start a NEW search_id for the other CV track",
                            pinned_cv_id=pinned_cv, pinned_role_domain=pinned_domain,
                            requested_role_domain=role_domain, search_id=search_id,
                        )
                    if cv_id and not pinned_cv:
                        pinned_cv = cv_id
                    if role_domain and not pinned_domain:
                        pinned_domain = _domain_track(_norm_domain(role_domain)) or role_domain
                if srow is None:
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}", str(search_id)):
                        return _error_payload(
                            "invalid_search_id",
                            f"search_id {search_id!r} is not a valid context identifier",
                            next_action="use 3-64 letters/digits/_/- characters",
                        )
                    missing = [k for k, v in (("cv_id", cv_id), ("role_domain", role_domain)) if not v]
                    if missing:
                        async with db.connect(settings.db_path) as cconn:
                            _, _, err = await _resolve_cv_pin(cconn, require_explicit=True)
                        choices = (err or {}).get("cv_choices") or []
                        return _error_payload(
                            "needs_cv_selection",
                            "a NEW browser-observation context requires explicit cv_id and role_domain; "
                            "refusing implicit Engineering Geology fallback",
                            next_action=(
                                "call list_cvs(), then pass cv_id=... and role_domain='engineering_geology'|"
                                "'data_engineering' together with search_id"
                            ),
                            missing_fields=missing, cv_choices=choices, search_id=search_id,
                        )
                    async with db.connect(settings.db_path) as cconn:
                        resolved_cv, resolved_domain, err = await _resolve_cv_pin(
                            cconn, cv_id=cv_id, role_domain=role_domain,
                            query_text=eff_query, require_explicit=True,
                        )
                    if err:
                        if isinstance(err, dict):
                            err.setdefault("search_id", search_id)
                        return err
                    pinned_cv, pinned_domain = resolved_cv, resolved_domain
        else:
            async with db.connect(settings.db_path) as cconn:
                resolved_cv, resolved_domain, err = await _resolve_cv_pin(
                    cconn, cv_id=cv_id, role_domain=role_domain,
                    query_text=eff_query, require_explicit=False,
                )
            if err:
                return err
            pinned_cv, pinned_domain = resolved_cv, resolved_domain
        if pinned_domain:
            pinned_domain = _domain_track(_norm_domain(pinned_domain)) or pinned_domain
        params = SearchParams(
            query=eff_query,
            location=settings.default_location,
            radius_miles=settings.default_radius_miles,
            max_days_old=settings.default_max_days_old,
            location_policy=location_policy,
            exclude_training=settings.exclude_training,
            drop_mismatch=False,
            drop_req_gap=False,
            cv_id=pinned_cv,
            role_domain=pinned_domain,
        )
        per_source_counts: dict[str, int] = {}
        for c in valid_cards:
            per_source_counts[c.source] = per_source_counts.get(c.source, 0) + 1
        all_sources = sorted(set(per_source_counts) | set(status_map))
        src_reports = []
        for src in all_sources:
            cnt = per_source_counts.get(src, 0)
            st = status_map.get(src, "ok" if cnt else "empty")
            if cnt and st == "empty":
                st = "ok"
            src_reports.append({
                "provider": src,
                "ok": st in ("ok", "empty", "partial"),
                "status": st,
                "jobs": cnt,
                "new_jobs": 0,
                "error": None if st in ("ok", "empty") else f"browser pass: {st}",
                "duration_ms": 0,
                "method": "browser",
                "query": eff_query,
                "browser_required": st == "browser_required",
                "browser_fallback": None,
                "observed": True,
                "provenance": "browser_or_manual_observation",
            })

        cov_out = cov_summary_out = channel_out = None
        finding_reconciliation: dict[str, Any] = {}
        async with db.connect(settings.db_path) as conn:
            ev_summary = await _evaluate_and_store_cards(
                conn,
                valid_cards,
                params=params,
                search_id=search_id,
                source_reports=src_reports,
                observation_mode=True,
                cv_id=pinned_cv,
                input_indices=valid_indices,
                finding_context={
                    "method": "manual_import",
                    "query": eff_query,
                },
            )
            # Reconcile any earlier page cards missing from this explicit import
            # input (the pre-import loss case).
            finding_reconciliation = await _reconcile_captured_findings(
                conn, ev_summary["search_id"],
            )
            hist_map: dict[str, dict[str, Any]] = {}
            job_rows_map: dict[str, dict[str, Any]] = {}
            score_map: dict[str, float] = {}
            try:
                seen_jobs: dict[str, dict[str, Any]] = {}
                for detail in ev_summary["per_item"]:
                    jid = detail.get("job_id")
                    if jid and jid not in seen_jobs:
                        jrow = await db.get_job(conn, jid)
                        if jrow:
                            seen_jobs[jid] = jrow
                job_rows_map = dict(seen_jobs)
                hist_map = await db.history_summaries(conn, list(seen_jobs.values()))
                if seen_jobs:
                    sr_rows = await db.get_search_results_for_ids(
                        conn, ev_summary["search_id"], list(seen_jobs),
                    )
                    for sr in sr_rows:
                        if sr.get("score") is not None:
                            score_map[str(sr["id"])] = float(sr["score"])
            except Exception:  # noqa: BLE001
                hist_map = {}
            for src, cnt in per_source_counts.items():
                await db.log_observation(conn, task_id, observation_type, src, cnt, ev_summary["search_id"])
            if status_map:
                cur_s = await conn.execute("SELECT stats FROM searches WHERE id=?", (ev_summary["search_id"],))
                row_s = await cur_s.fetchone()
                saved_stats = json.loads(row_s["stats"] or "{}") if row_s and row_s["stats"] else {}
                channel_out = await _channel_stats(conn, ev_summary["search_id"])
                cov_out, cov_summary_out = _aggregate_source_coverage(
                    saved_stats, channel_out.get("unique_jobs_by_source") or {}
                )
            await conn.commit()

        items: list[dict[str, Any]] = list(errors)
        for orig_idx, detail in zip(valid_indices, ev_summary["per_item"], strict=True):
            d = {
                "index": orig_idx,
                "source": detail.get("source"),
                "external_id": detail.get("external_id"),
                "source_job_id": detail.get("source_job_id"),
                "url": detail.get("url"),
                "job_id": detail.get("job_id"),
                "status": detail.get("status"),
                "match_type": detail.get("match_type"),
                "merge_reason": detail.get("merge_reason"),
                "conflict_reason": detail.get("conflict_reason"),
                "already_applied": detail.get("already_applied"),
                "posted_by": detail.get("posted_by"),
                "work_mode": detail.get("work_mode"),
                "location_status": detail.get("location_status"),
                "requirements_status": detail.get("requirements_status"),
                "skipped_reason": detail.get("skipped_reason"),
                "error": detail.get("error"),
            }
            sims = detail.get("similar_candidates") or []
            if sims:
                d["similar_candidates"] = sims[:3]
            h = hist_map.get(str(detail.get("job_id") or ""))
            if h:
                d["prior_application"] = bool(h.get("prior_application"))
                d["already_applied"] = bool(h.get("prior_application"))
                d["history_kind"] = h.get("history_kind")
                d["history_verdict"] = h.get("verdict")
                d["possible_matches_count"] = h.get("possible_count", 0)
                if h.get("application_status") and not d.get("application_status"):
                    d["application_status"] = h.get("application_status")
            items.append(d)
        items.sort(key=lambda x: x["index"])
        total_items = len(items)
        offset_eff = max(0, int(offset))
        page_limit = (
            max(1, min(int(limit), 100)) if limit is not None
            else (20 if compact else max(1, total_items))
        )
        finding_summary = {
            "capture_ids": [
                m.get("snapshot_id") for m in (ev_summary.get("finding_captures") or [])
                if m.get("snapshot_id")
            ],
            "recovered": int((finding_reconciliation or {}).get("recovered_cards") or 0),
            "recovered_job_ids": list((finding_reconciliation or {}).get("recovered_job_ids") or [])[:20],
            "unresolved": int((finding_reconciliation or {}).get("unresolved_count") or 0),
        }
        if compact:
            out: dict[str, Any] = {
                "search_id": ev_summary["search_id"],
                "stored": len(valid_cards),
                "invalid": len(errors),
                "new_jobs": ev_summary["new_jobs"],
                "duplicates_merged": ev_summary["duplicates_merged"],
                "by_source": per_source_counts,
                "finding_reconciliation": finding_summary,
                "cv_pinning": ev_summary.get("cv_pinning"),
                "items": [],
                "items_total": total_items,
                "items_returned": 0,
                "items_truncated": False,
                "total": total_items,
                "offset": offset_eff,
                "limit": page_limit,
                "has_more": False,
                "next_offset": None,
                "has_more_items": False,
                "truncated": False,
                "page_limited_by_budget": False,
                "compact": True,
                "detail_hint": (
                    "Compact preliminary records; use list_stored_jobs(compact=false, "
                    "search_id=...) or get_job(job_ids=[...], include_description=true) for detail."
                ),
            }
            obs_diag: dict[str, Any] = {}
            if status_map:
                obs_diag = {
                    "source_statuses": status_map,
                    "source_coverage": _lean_source_coverage(cov_out or []),
                    "coverage_summary": cov_summary_out,
                    "unique_jobs_by_channel": channel_out,
                }
            compact_items = [
                _compact_observation_record(
                    it,
                    job_rows_map.get(str(it.get("job_id") or "")),
                    score_map.get(str(it.get("job_id") or "")),
                )
                for it in items
            ]
            candidates = compact_items[offset_eff: offset_eff + page_limit]

            def _render_obs(visible_items: list[dict[str, Any]], cut: bool) -> int:
                next_off = (
                    offset_eff + len(visible_items)
                    if offset_eff + len(visible_items) < total_items else None
                )
                if not visible_items and next_off == offset_eff:
                    next_off = (
                        (offset_eff + 1)
                        if (out.get("page_error") and offset_eff + 1 < total_items) else None
                    )
                out["items"] = visible_items
                out["items_returned"] = len(visible_items)
                out["items_truncated"] = bool(cut)
                out["total"] = total_items
                out["offset"] = offset_eff
                out["limit"] = page_limit
                out["has_more"] = next_off is not None
                out["next_offset"] = next_off
                out["has_more_items"] = next_off is not None
                out["truncated"] = False
                out["page_limited_by_budget"] = bool(cut)
                _, wire = _finish_budgeted(
                    out,
                    trimmed=bool(cut),
                    omitted=["items_after_page_budget"] if cut else None,
                    details=True,
                    page={"returned": len(visible_items), "total": total_items,
                          "offset": offset_eff, "hasMore": next_off is not None},
                    limit_bytes=COMPACT_PAGE_BYTES,
                )
                return wire

            def _shrink_obs_optional(visible_now: list[dict[str, Any]], cut_now: bool) -> None:
                while _wire_bytes(_compact_json(out)) > COMPACT_PAGE_BYTES:
                    removed = False
                    for key in (
                        "diagnostics_hint", "source_summary", "diagnostics_omitted",
                        "source_statuses", "source_coverage", "coverage_summary",
                        "unique_jobs_by_channel", "detail_hint",
                    ):
                        if key in out:
                            out.pop(key, None)
                            removed = True
                            break
                    if not removed:
                        break
                    _render_obs(visible_now, cut_now)

            def _attach_obs_diag(visible_now: list[dict[str, Any]], cut_now: bool) -> None:
                omitted = False
                for key in (
                    "source_statuses", "source_coverage", "coverage_summary",
                    "unique_jobs_by_channel",
                ):
                    val = obs_diag.get(key)
                    if val in (None, {}, []):
                        continue
                    out[key] = val
                    if _render_obs(visible_now, cut_now) > COMPACT_PAGE_BYTES:
                        out.pop(key, None)
                        omitted = True
                if omitted:
                    out["diagnostics_omitted"] = True
                    out["diagnostics_hint"] = (
                        "call list_stored_jobs(search_id=...) or submit_job_observations(compact=false) "
                        "for full observation/source diagnostics"
                    )
                _render_obs(visible_now, cut_now)
                if _wire_bytes(_compact_json(out)) > COMPACT_PAGE_BYTES:
                    _shrink_obs_optional(visible_now, cut_now)

            visible_items: list[dict[str, Any]] = []
            cut_by_budget = False
            overflow = False
            for rec in candidates:
                trial = visible_items + [rec]
                wire = _render_obs(trial, False)
                if wire <= _COMPACT_RESULTS_TARGET_BYTES:
                    visible_items = trial
                    continue
                if not visible_items:
                    minimal = {
                        k: rec.get(k) for k in (
                            "index", "id", "job_id", "title", "company", "location",
                            "match_score", "score_kind", "verdict", "status",
                            "url", "rationale", "error",
                        ) if k in rec
                    }
                    minimal["rationale"] = _clip_text(minimal.get("rationale"), 120)
                    wire = _render_obs([minimal], True)
                    if wire > COMPACT_PAGE_BYTES:
                        _shrink_obs_optional([minimal], True)
                        wire = _render_obs([minimal], True)
                    if wire <= COMPACT_PAGE_BYTES:
                        visible_items = [minimal]
                        out["records_compacted"] = 1
                    else:
                        overflow = True
                cut_by_budget = True
                break
            if overflow:
                rec0 = candidates[0] if candidates else {}
                skipped_id = str(rec0.get("job_id") or rec0.get("id") or "") or None
                next_off = offset_eff + 1 if offset_eff + 1 < total_items else None
                out["items"] = []
                out["items_returned"] = 0
                out["has_more"] = next_off is not None
                out["next_offset"] = next_off
                out["has_more_items"] = next_off is not None
                out["page_limited_by_budget"] = True
                out["page_error"] = {
                    "code": "page_budget_exceeded",
                    "message": "Even the minimal observation record exceeds the page byte budget",
                    "job_id": skipped_id,
                    "next_action": (
                        "call get_job(job_ids=[job_id]) for this vacancy and continue with "
                        "next_offset/offset"
                    ),
                }
                out["skipped_job_ids"] = [skipped_id] if skipped_id else []
                for key in ("detail_hint", "diagnostics_hint", "diagnostics_omitted"):
                    out.pop(key, None)
                    _render_obs([], True)
                    if _wire_bytes(_compact_json(out)) <= COMPACT_PAGE_BYTES:
                        break
                _render_obs([], True)
                return _budgeted_result(out)
            if len(visible_items) < len(candidates):
                cut_by_budget = True
            _attach_obs_diag(visible_items, cut_by_budget)
            return _budgeted_result(out)

        items_for_page = (
            items[offset_eff: offset_eff + page_limit]
            if (offset_eff or limit is not None) else items
        )
        visible_items, cut_by_budget = _fit_items(items_for_page)
        next_off = (
            offset_eff + len(visible_items)
            if offset_eff + len(visible_items) < total_items else None
        )
        out = {
            "search_id": ev_summary["search_id"],
            "stored": len(valid_cards),
            "invalid": len(errors),
            "new_jobs": ev_summary["new_jobs"],
            "duplicates_merged": ev_summary["duplicates_merged"],
            "by_source": per_source_counts,
            "finding_reconciliation": finding_summary,
            "cv_pinning": ev_summary.get("cv_pinning"),
            "items": visible_items,
            "items_total": total_items,
            "items_returned": len(visible_items),
            "items_truncated": cut_by_budget,
            "truncated": cut_by_budget,
            "has_more_items": next_off is not None,
            "total": total_items,
            "offset": offset_eff,
            "limit": page_limit if limit is not None else None,
            "has_more": next_off is not None,
            "next_offset": next_off,
            "compact": False,
        }
        if status_map:
            out["source_statuses"] = status_map
            out["source_coverage"] = cov_out
            out["coverage_summary"] = cov_summary_out
            out["unique_jobs_by_channel"] = channel_out
        if cut_by_budget:
            out["omitted_indexes"] = [it["index"] for it in items_for_page[len(visible_items):]]
            out["note"] = (
                "All observations were stored; per-item summary was capped to stay under "
                "the response budget — query list_stored_jobs(search_id=...) for the rest."
            )
        return out

    # ----------------------------------------------------------------- cv ----
    @mcp.tool()
    async def list_cvs(
        job_id: str | None = None,
        cv_id: str | None = None,
        include_text: bool = False,
        include_non_cv: bool = False,
        include_inactive: bool = False,
    ) -> dict:
        """List indexed documents for the active profile.

        By default returns ONLY active confirmed `doc_type='cv'` documents — with
        the canonical Drive sync configured there are exactly two: Engineering
        Geology and Data Engineering. Pass `cv_id` with `include_text=true` to
        read the FULL text of one CV."""
        await _auto_sync_cvs("list_cvs")
        async with db.connect(settings.db_path) as conn:
            if cv_id:
                doc = await db.get_cv(conn, cv_id)
                if not doc:
                    return {"error": f"unknown cv_id {cv_id}"}
                is_active = int(doc.get("is_active") if doc.get("is_active") is not None else 1) == 1
                if not is_active and not include_inactive:
                    return {
                        "error": f"cv_id {cv_id} is archived/inactive and cannot be selected for new work",
                        "code": "inactive_cv_id",
                        "note": "call list_cvs() to use one of the two active canonical CVs",
                    }
                state = await db.get_cv_sync_state_by_filename(conn, doc["filename"])
                out = {
                    "active_profile": settings.profile_id,
                    "cv": {
                        "id": doc["id"],
                        "filename": doc["filename"],
                        "path": doc["path"],
                        "doc_type": doc.get("doc_type") or "cv",
                        "purpose": doc.get("purpose"),
                        "tags": doc.get("tags"),
                        "language": doc.get("language"),
                        "indexed_at": doc.get("indexed_at"),
                        "text_preview": doc.get("text_preview"),
                        "sha256": doc.get("sha256"),
                        "size": doc.get("size"),
                        "is_active": is_active,
                        "version": (state or {}).get("drive_version") or doc.get("sha256"),
                        "drive_file_id": (state or {}).get("drive_file_id"),
                        "sync_status": (state or {}).get("last_status"),
                    },
                }
                if include_text:
                    out["cv"]["full_text"] = doc.get("full_text") or ""
                return out

            all_docs = await db.list_cvs(
                conn, include_non_cv=True, include_inactive=include_inactive
            )
            cvs_only = [d for d in all_docs if (d.get("doc_type") or "cv") == "cv"]
            non_cv_counts: dict[str, int] = {}
            for d in all_docs:
                dt = d.get("doc_type") or "cv"
                if dt != "cv":
                    non_cv_counts[dt] = non_cv_counts.get(dt, 0) + 1

            recs = []
            if job_id:
                job = await db.get_job(conn, job_id)
                if not job:
                    return {"error": f"unknown job_id {job_id}"}
                recs = await _recommend_cv(conn, job, limit=5)

            return {
                "active_profile": settings.profile_id,
                "cv_dir": str(settings.cv_dir),
                "cvs": all_docs if include_non_cv else cvs_only,
                "cv_count": len(cvs_only),
                "excluded_non_cv_counts": non_cv_counts or None,
                "recommendations_for_job": recs or None,
                "cv_sync": _cv_sync_summary(cv_sync_mem.get("last_result"))
                if (settings.cv_sync or {}).get("enabled") else None,
                "note": "Read one CV completely via list_cvs(cv_id='<id>', include_text=true)",
            }

    @mcp.tool()
    async def sync_cvs(
        force: bool = False,
        doc_type_overrides: dict[str, str] | None = None,
    ) -> dict:
        """Refresh the two CVs from public Google Drive (if configured), reindex
        stale entries and classify doc_type. Existing local-only configurations
        keep the local_manual behaviour. Optionally pass
        `doc_type_overrides={filename_or_id: 'cv'|'cover_letter'|'supporting_statement'|'certificate'|'unknown'}`."""
        drive_result = None
        if (settings.cv_sync or {}).get("enabled") and cv_sync_mod.configured_documents(settings):
            drive_result = await _run_cv_sync("sync_cvs")
        result = await _index_cvs(settings, force=force, doc_type_overrides=doc_type_overrides)
        out = {
            "active_profile": settings.profile_id,
            "cv_dir": str(settings.cv_dir),
            "storage": "google_drive_sync" if drive_result is not None else "local_manual",
            **result,
        }
        if drive_result is not None:
            out["sync"] = _cv_sync_summary(drive_result)
        return out

    # ------------------------------------------------------------- apply ----
    @mcp.tool()
    async def start_application(
        job_id: str,
        cv_id: str | None = None,
        notes: str | None = None,
        user_confirmed: bool = False,
    ) -> dict:
        """Begin applying to a job (requires explicit user_confirmed=true for THIS
        vacancy; refuses double-apply on confirmed applications; allows updating
        `cv_id` on an existing draft without creating a second application)."""
        # A new application stage starts here: verify the two Drive CVs first.
        await _auto_sync_cvs("start_application")
        async with db.connect(settings.db_path) as conn:
            existing_app = await db.application_for_job(conn, job_id)
            if not cv_id and not (existing_app and existing_app.get("status") not in ("withdrawn", "failed")):
                # Inherit the pinned CV of the search context(s) containing this job.
                # If the job sits in contexts for BOTH CV tracks, require an explicit
                # choice instead of silently picking one for application.
                cur_ctx = await conn.execute(
                    """SELECT s.id AS search_id, s.params, s.stats
                       FROM search_results sr JOIN searches s ON s.id = sr.search_id
                       WHERE sr.job_id = ? ORDER BY s.created_at DESC""",
                    (job_id,),
                )
                pinned: dict[str, list[str]] = {}
                for row_ctx in await cur_ctx.fetchall():
                    try:
                        sp = json.loads(row_ctx["params"] or "{}")
                        ss = json.loads(row_ctx["stats"] or "{}")
                    except (TypeError, ValueError):
                        sp, ss = {}, {}
                    pcv = (ss.get("cv_pinning") or {}).get("cv_id") or sp.get("cv_id")
                    if pcv:
                        pinned.setdefault(pcv, []).append(row_ctx["search_id"])
                if len(pinned) == 1:
                    cv_id = next(iter(pinned))
                elif len(pinned) > 1:
                    choices = []
                    cur_cvs = await conn.execute(
                        "SELECT id, filename, purpose FROM cvs WHERE COALESCE(doc_type,'cv')='cv' "
                        "AND COALESCE(is_active,1)=1"
                    )
                    cv_rows = {r["id"]: dict(r) for r in await cur_cvs.fetchall()}
                    for pcv, sids in pinned.items():
                        doc_row = cv_rows.get(pcv) or {}
                        choices.append({
                            "cv_id": pcv, "filename": doc_row.get("filename"),
                            "search_ids": sids,
                        })
                    return {
                        "ok": False,
                        "code": "needs_cv_selection",
                        "error": "this job belongs to search contexts pinned to different CVs; "
                                 "refusing to silently choose a CV for application preparation",
                        "next_action": "pass cv_id explicitly for the chosen professional direction; "
                                       "one canonical job row is reused (no duplicate application)",
                        "cv_choices": choices,
                    }
            result = await tracker_mod.start_application(
                conn, settings, job_id, cv_id, notes, user_confirmed=user_confirmed
            )
            await conn.commit()
        result["active_profile"] = {
            "id": settings.profile_id,
            "display_name": settings.profile_name,
            "instructions": settings.profile_instructions or None,
        }
        return result

    @mcp.tool()
    async def record_application(
        application_id: str,
        status: str | None = None,
        notes: str | None = None,
        evidence: dict | None = None,
        cover_letter: str | None = None,
        cv_id: str | None = None,
        actual_cv_id: str | None = None,
        actual_cv_filename: str | None = None,
        user_confirmed: bool = False,
        confirmation_text: str | None = None,
        confirmation_url: str | None = None,
        confirmed_employer: str | None = None,
        confirmed_job_title: str | None = None,
        confirmed_requisition_id: str | None = None,
        portal_status: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Update an application record safely.

        `status='submitted'` is accepted ONLY when ALL hold:
        - `user_confirmed=true` (explicit user permission for this exact vacancy),
        - `confirmation_text` is an unambiguous positive portal confirmation
          (negative -> failed; missing/ambiguous -> pending_verification),
        - `confirmed_employer` and `confirmed_job_title` match the job row,
        - `actual_cv_id`/`actual_cv_filename` resolve to the real submitted CV
          (planned cv_id is never silently treated as the actual CV),
        - no other submitted application exists for the same job.
        A different employer/title/requisition/CV or a foreign confirmation on
        an already-submitted record is refused; identical repeats return
        idempotent_replay=true without creating a second row or changing
        submitted_at. Uncertain portal results are stored as
        pending_verification (never submitted) and must not be resubmitted."""
        import json as _json

        from . import submission as submission_mod

        def _load_ev(raw) -> dict:
            try:
                v = _json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
                return v if isinstance(v, dict) else {}
            except (TypeError, ValueError):
                return {}

        async with db.connect(settings.db_path) as conn:
            current = await db.get_application(conn, application_id)
            if current is None:
                return {"ok": False, "code": "unknown_application_id",
                        "error": f"unknown application_id {application_id}"}
            hist_submitted = current.get("status") in ("submitted", "interview", "offer")
            for key, cv_value in (("cv_id", cv_id), ("actual_cv_id", actual_cv_id)):
                if not cv_value:
                    continue
                doc = await db.get_cv(conn, cv_value)
                if not doc:
                    return {"ok": False, "code": f"unknown_{key}",
                            "error": f"unknown {key} {cv_value}"}
                if (doc.get("doc_type") or "cv") != "cv":
                    return {"ok": False, "code": "not_a_cv",
                            "error": f"document {doc['filename']} is '{doc.get('doc_type')}', not a CV"}
                is_active = int(doc.get("is_active") if doc.get("is_active") is not None else 1) == 1
                if not is_active and not (key == "actual_cv_id" and hist_submitted):
                    return {"ok": False, "code": "inactive_cv_id",
                            "error": f"{key} {cv_value} ({doc['filename']}) is archived/inactive and cannot be used for a new application"}
                if key == "actual_cv_id" and not actual_cv_filename:
                    actual_cv_filename = doc["filename"]
            job = await db.get_job(conn, current["job_id"])
            if job is None:
                return {"ok": False, "code": "unknown_job",
                        "error": f"unknown job for application {application_id}"}
            status_norm = status.lower().strip() if isinstance(status, str) else status

            # Never silently downgrade an already submitted record.
            if current.get("status") in ("submitted", "interview", "offer") and status_norm in (
                "planned", "applying", "pending_verification", "unknown", "failed"
            ):
                return {
                    "ok": False, "code": "submitted_record_locked",
                    "error": (
                        f"application is already {current.get('status')} (submitted_at="
                        f"{current.get('submitted_at')}); refusing to change it to {status_norm!r}"
                    ),
                    "application": current,
                }

            if status_norm == "submitted":
                if not hist_submitted and actual_cv_id:
                    _actual_doc = await db.get_cv(conn, actual_cv_id)
                    if _actual_doc is not None:
                        _cv_ok, _cv_err = await cv_sync_mod.validate_cv_for_submission(
                            settings, conn, _actual_doc
                        )
                        if not _cv_ok:
                            return {
                                "ok": False,
                                "code": "cv_not_ready",
                                "error": _cv_err,
                            }
                val = await submission_mod.validate_submission(
                    conn, current, job,
                    user_confirmed=user_confirmed,
                    confirmation_text=confirmation_text,
                    confirmation_url=confirmation_url,
                    confirmed_employer=confirmed_employer,
                    confirmed_job_title=confirmed_job_title,
                    confirmed_requisition_id=confirmed_requisition_id,
                    actual_cv_id=actual_cv_id,
                    actual_cv_filename=actual_cv_filename,
                    portal_status=portal_status,
                    allow_inactive=current.get("status") in ("submitted", "interview", "offer"),
                )
                decision = val.get("decision")

                # Existing submitted record: replay / supplemental evidence, never duplicate.
                if current.get("status") in ("submitted", "interview", "offer"):
                    if decision == "refused" and val.get("code") in (
                        "confirmation_employer_mismatch", "confirmation_title_mismatch",
                        "confirmation_requisition_mismatch", "actual_cv_mismatch",
                        "unknown_actual_cv", "unknown_actual_cv_id", "actual_cv_required",
                    ):
                        return {
                            "ok": False, "code": "duplicate_or_foreign_confirmation",
                            "detail_code": val.get("code"),
                            "error": (
                                "application already recorded as submitted with different confirmation "
                                f"details ({val.get('code')}): {val.get('error')} — refusing to alter the record"
                            ),
                            "application": current,
                        }
                    if decision == "submitted":
                        cur_ev = _load_ev(current.get("evidence"))
                        stored = cur_ev.get("submission") if isinstance(cur_ev.get("submission"), dict) else {}
                        conf = val["confirmation"]
                        cv_meta = val["actual_cv"]
                        conflicts: list[str] = []
                        if stored.get("confirmation_text") and stored["confirmation_text"] != conf["text"]:
                            conflicts.append("confirmation_text")
                        if stored.get("employer") and stored["employer"].strip().lower() != conf["employer"].strip().lower():
                            conflicts.append("employer")
                        if stored.get("job_title") and stored["job_title"].strip().lower() != conf["job_title"].strip().lower():
                            conflicts.append("job_title")
                        if stored.get("requisition") and submission_mod._norm_ident(stored["requisition"]) != submission_mod._norm_ident(conf["requisition"]):
                            conflicts.append("requisition")
                        if stored.get("actual_cv_id") and stored["actual_cv_id"] != cv_meta["id"]:
                            conflicts.append("actual_cv_id")
                        if idempotency_key and stored.get("idempotency_key") and idempotency_key != stored.get("idempotency_key"):
                            conflicts.append("idempotency_key")
                        if conflicts:
                            return {
                                "ok": False, "code": "duplicate_or_foreign_confirmation",
                                "error": (
                                    "incoming confirmation differs from the already recorded submission "
                                    f"({', '.join(conflicts)}); refusing duplicate/foreign confirmation"
                                ),
                                "conflicts": conflicts,
                                "application": current,
                            }
                    # replay or supplemental evidence/notes on the same row
                    changed = bool(evidence or notes is not None or cover_letter is not None or cv_id)
                    if changed:
                        updated = await db.update_application(
                            conn, application_id, notes=notes, cover_letter=cover_letter,
                            evidence=evidence, cv_id=cv_id,
                        )
                        await conn.commit()
                    else:
                        updated = current
                    return {
                        "ok": True,
                        "status": current.get("status"),
                        "idempotent_replay": True,
                        "already_recorded": True,
                        "supplemental_update": changed,
                        "application": updated,
                    }

                if decision == "refused":
                    return {
                        "ok": False, "code": val.get("code"),
                        "error": val.get("error"),
                        "application": {
                            "id": current["id"], "job_id": current["job_id"],
                            "status": current["status"], "submitted_at": current.get("submitted_at"),
                        },
                        "actual_cv": val.get("actual_cv"),
                    }
                if decision == "failed":
                    attempt = {
                        "result": "failed",
                        "confirmation_text": (confirmation_text or "")[:600],
                        "confirmation_url": confirmation_url,
                        "portal_status": portal_status,
                        "confirmation_class": val.get("confirmation_class"),
                        "idempotency_key": idempotency_key,
                        "recorded_at": now_iso(),
                    }
                    ev_in = dict(evidence or {})
                    ev_in.update({"submission_attempt": attempt})
                    cv_meta = val.get("actual_cv") or {}
                    try:
                        updated = await db.update_application(
                            conn, application_id, status="failed", notes=notes,
                            cover_letter=cover_letter, evidence=ev_in,
                            cv_id=cv_id,
                            actual_cv_id=cv_meta.get("id"),
                            actual_cv_filename=cv_meta.get("filename"),
                            actual_cv_sha256=cv_meta.get("sha256"),
                            actual_cv_version=cv_meta.get("version"),
                        )
                    except ValueError as exc:
                        return {"ok": False, "code": "invalid_status", "error": str(exc)}
                    await conn.commit()
                    return {
                        "ok": False, "status": "failed", "code": "portal_reported_failure",
                        "error": val.get("error"), "application": updated,
                        "actual_cv": cv_meta or None,
                    }
                if decision == "pending_verification":
                    pending_rec = {
                        "result": "pending_verification",
                        "confirmation_text": (confirmation_text or "")[:600],
                        "confirmation_url": confirmation_url,
                        "portal_status": portal_status,
                        "confirmation_class": val.get("confirmation_class"),
                        "actual_cv": val.get("actual_cv"),
                        "idempotency_key": idempotency_key,
                        "user_confirmed": bool(user_confirmed),
                        "recorded_at": now_iso(),
                    }
                    ev_in = dict(evidence or {})
                    ev_in.update({"submission": pending_rec, "pending_verification": pending_rec})
                    cv_meta = val.get("actual_cv") or {}
                    try:
                        updated = await db.update_application(
                            conn, application_id, status="pending_verification", notes=notes,
                            cover_letter=cover_letter, evidence=ev_in, cv_id=cv_id,
                            actual_cv_id=cv_meta.get("id"),
                            actual_cv_filename=cv_meta.get("filename"),
                            actual_cv_sha256=cv_meta.get("sha256"),
                            actual_cv_version=cv_meta.get("version"),
                        )
                    except ValueError as exc:
                        return {"ok": False, "code": "invalid_status", "error": str(exc)}
                    await conn.commit()
                    return {
                        "ok": False, "status": "pending_verification", "needs_verification": True,
                        "code": "confirmation_not_positive",
                        "error": val.get("error"),
                        "note": (
                            "Local record saved as pending_verification. Do NOT resubmit or mark "
                            "submitted; verify on the portal/confirmation email, then record the "
                            "positive confirmation for the same application_id."
                        ),
                        "application": updated,
                    }

                # decision == submitted -> verify no other submitted record exists for this job.
                cat = await db.find_applications_categorized(conn, job_id=job["id"])
                others = [
                    m for m in (cat.get("confirmed") or []) + (cat.get("evidence") or [])
                    if m.get("id") != application_id
                    and m.get("status") in ("submitted", "interview", "offer")
                ]
                if others:
                    return {
                        "ok": False, "code": "duplicate_application_detected",
                        "error": (
                            f"another submitted application exists for this job ({others[0].get('id')}); "
                            "refusing to create a second submitted record"
                        ),
                        "other_application": {
                            "id": others[0].get("id"), "status": others[0].get("status"),
                            "match_reason": others[0].get("match_reason"),
                        },
                    }
                conf = val["confirmation"]
                cv_meta = val["actual_cv"]
                submission_rec = {
                    "result": "submitted",
                    "user_confirmed": True,
                    "confirmation_text": conf["text"],
                    "confirmed_employer": conf["employer"],
                    "confirmed_job_title": conf["job_title"],
                    "confirmed_requisition_id": conf["requisition"],
                    "confirmation_url": conf["url"],
                    "portal_status": conf["portal_status"],
                    "confirmation_class": val.get("confirmation_class"),
                    "actual_cv_id": cv_meta["id"],
                    "actual_cv_filename": cv_meta["filename"],
                    "actual_cv_sha256": cv_meta.get("sha256"),
                    "actual_cv_version": cv_meta.get("version"),
                    "actual_cv_drive_file_id": cv_meta.get("drive_file_id"),
                    "idempotency_key": idempotency_key,
                    "recorded_at": now_iso(),
                }
                ev_in = dict(evidence or {})
                ev_in.update({
                    "submission": submission_rec,
                    "confirmation_text": conf["text"],
                    "confirmation_url": conf["url"],
                    "confirmed_employer": conf["employer"],
                    "confirmed_job_title": conf["job_title"],
                    "confirmed_requisition_id": conf["requisition"],
                    "idempotency_key": idempotency_key,
                })
                pending_key = None
                cur_ev = _load_ev(current.get("evidence"))
                if isinstance(cur_ev.get("submission"), dict):
                    pending_key = cur_ev["submission"].get("idempotency_key")
                if pending_key and idempotency_key and pending_key != idempotency_key:
                    return {
                        "ok": False, "code": "idempotency_key_conflict",
                        "error": "pending submission used a different idempotency_key; refusing to overwrite",
                    }
                try:
                    updated = await db.update_application(
                        conn, application_id, status="submitted", notes=notes,
                        cover_letter=cover_letter, evidence=ev_in, cv_id=cv_id,
                        actual_cv_id=cv_meta["id"], actual_cv_filename=cv_meta["filename"],
                        actual_cv_sha256=cv_meta.get("sha256"),
                        actual_cv_version=cv_meta.get("version"),
                    )
                except ValueError as exc:
                    return {"ok": False, "code": "invalid_status", "error": str(exc)}
                await conn.commit()
                return {
                    "ok": True, "status": "submitted",
                    "idempotent_replay": False, "already_recorded": False,
                    "application": updated,
                    "actual_cv": cv_meta,
                    "confirmation": conf,
                }

            # Non-submitted statuses (planned/applying/pending_verification/unknown/etc.)
            if status_norm is not None and status_norm not in db.APP_STATUSES:
                return {"ok": False, "code": "invalid_status",
                        "error": f"status must be one of {sorted(db.APP_STATUSES)}"}
            if status_norm in ("pending_verification", "unknown"):
                pending_rec = {
                    "result": status_norm,
                    "confirmation_text": (confirmation_text or "")[:600],
                    "confirmation_url": confirmation_url,
                    "portal_status": portal_status,
                    "idempotency_key": idempotency_key,
                    "recorded_at": now_iso(),
                }
                ev_in = dict(evidence or {})
                ev_in.update({"submission": pending_rec, "pending_verification": pending_rec})
                try:
                    updated = await db.update_application(
                        conn, application_id, status=status_norm, notes=notes,
                        cover_letter=cover_letter, evidence=ev_in, cv_id=cv_id,
                        actual_cv_id=actual_cv_id, actual_cv_filename=actual_cv_filename,
                    )
                except ValueError as exc:
                    return {"ok": False, "code": "invalid_status", "error": str(exc)}
                await conn.commit()
                return {
                    "ok": True, "status": status_norm, "needs_verification": True,
                    "note": "Pending verification recorded (NOT submitted); do not resubmit.",
                    "application": updated,
                }

            current_status = status_norm
            cur_ev = _load_ev(current.get("evidence"))
            same_status = (status is None) or (status_norm == current.get("status"))
            same_evidence = all(cur_ev.get(k) == v for k, v in (evidence or {}).items())
            same_notes = (notes is None) or (notes == current.get("notes"))
            same_cover = (cover_letter is None) or (cover_letter == current.get("cover_letter"))
            same_cvs = (
                (cv_id is None or cv_id == current.get("cv_id"))
                and (actual_cv_id is None or actual_cv_id == current.get("actual_cv_id"))
                and (actual_cv_filename is None or actual_cv_filename == current.get("actual_cv_filename"))
            )
            if same_status and same_evidence and same_notes and same_cover and same_cvs:
                return {
                    "ok": True, "idempotent_replay": True, "already_recorded": False,
                    "application": current,
                }
            try:
                app = await db.update_application(
                    conn, application_id, current_status, notes, cover_letter, evidence,
                    cv_id=cv_id, actual_cv_id=actual_cv_id, actual_cv_filename=actual_cv_filename,
                )
            except ValueError as exc:
                return {"ok": False, "code": "invalid_status", "error": str(exc)}
            await conn.commit()
            return {
                "ok": True, "idempotent_replay": False, "already_recorded": False,
                "application": app,
            }

    @mcp.tool()
    async def list_applications(
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        cursor: str | None = None,
    ) -> dict:
        """Application history (job, company, status, dates) — compact paginated view."""
        cursor_data = _decode_cursor(cursor) if cursor else None
        if cursor and cursor_data is None:
            return _error_payload(
                "invalid_cursor", "cursor is malformed",
                next_action="repeat list_applications without cursor",
            )
        if cursor_data and isinstance(cursor_data.get("offset"), int) and cursor_data["offset"] >= 0:
            offset = cursor_data["offset"]
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        async with db.connect(settings.db_path) as conn:
            all_apps = await db.list_applications(conn, status, 1000)
            compact: list[dict[str, Any]] = []
            for a in all_apps:
                notes = a.get("notes") or ""
                compact.append({
                    "id": a.get("id"),
                    "job_id": a.get("job_id"),
                    "status": a.get("status"),
                    "created_at": a.get("created_at"),
                    "updated_at": a.get("updated_at"),
                    "submitted_at": a.get("submitted_at"),
                    "cv_id": a.get("cv_id"),
                    "actual_cv_id": a.get("actual_cv_id"),
                    "actual_cv_filename": a.get("actual_cv_filename"),
                    "actual_cv_sha256": a.get("actual_cv_sha256"),
                    "actual_cv_version": a.get("actual_cv_version"),
                    "job_title": a.get("job_title"),
                    "company": a.get("company"),
                    "job_url": a.get("job_url"),
                    "notes": notes[:300],
                    "notes_truncated": len(notes) > 300,
                    "has_evidence": bool(a.get("evidence")),
                })
            candidate_page = compact[offset:offset + limit]
            page, cut_by_budget = _fit_items(candidate_page)
            next_offset = offset + len(page) if offset + len(page) < len(compact) else None
            return {
                "applications": page,
                "total": len(compact),
                "returned": len(page),
                "offset": offset,
                "limit": limit,
                "has_more": next_offset is not None,
                "next_offset": next_offset,
                "next_cursor": (
                    _encode_cursor({"offset": next_offset})
                    if next_offset is not None else None
                ),
                "truncated": False,
                "page_limited_by_budget": cut_by_budget,
                "statuses": sorted(db.APP_STATUSES),
            }

    def _history_verdict(cat: dict[str, Any]) -> tuple[str, str | None]:
        summary = db.summarize_history(cat)
        return summary["verdict"], summary["history_kind"]

    def _compact_match(m: dict[str, Any], *, evidence: bool = False) -> dict[str, Any]:
        out = {
            "id": m.get("id"),
            "job_id": m.get("job_id"),
            "status": m.get("status"),
            "submitted_at": m.get("submitted_at"),
            "updated_at": m.get("updated_at"),
            "match_reason": m.get("match_reason"),
            "job_title": m.get("job_title") or m.get("title"),
            "company": m.get("company"),
            "source": m.get("job_source") or m.get("source"),
            "job_url": m.get("job_url") or m.get("url"),
        }
        if evidence:
            out.update({
                "role_title": m.get("role_title"),
                "employer": m.get("employer"),
                "requisition_id": m.get("requisition_id"),
                "evidence_source": m.get("evidence_source"),
                "evidence_text": m.get("evidence_text"),
            })
        return out

    def _compact_history(summary: dict[str, Any]) -> dict[str, Any]:
        return {
            "history_kind": summary.get("history_kind"),
            "verdict": summary.get("verdict"),
            "prior_application": bool(summary.get("prior_application")),
            "application_status": summary.get("application_status"),
            "application_date": summary.get("application_date"),
            "confirmed_matches": [
                _compact_match(m) for m in (summary.get("confirmed_matches") or [])[:3]
            ],
            "evidence_matches": [
                _compact_match(m, evidence=True)
                for m in (summary.get("evidence_matches") or [])[:3]
            ],
            "possible_matches": [
                _compact_match(m) for m in (summary.get("possible_matches") or [])[:2]
            ],
            "possible_matches_count": summary.get("possible_count", 0),
            "vacancy_closed": summary.get("vacancy_closed"),
        }

    async def _check_one(conn, job_id: str | None, url: str | None, title: str | None,
                         company: str | None, source: str | None,
                         source_job_id: str | None) -> dict[str, Any]:
        cat = await db.find_applications_categorized(
            conn, url=url, title=title, company=company,
            source=source, source_job_id=source_job_id, job_id=job_id,
        )
        summary = db.summarize_history(cat)
        confirmed = summary["confirmed_matches"]
        evidence = summary["evidence_matches"]
        possible = summary["possible_matches"]
        return {
            "verdict": summary["verdict"],
            "history_kind": summary["history_kind"],
            "prior_application": bool(summary["prior_application"]),
            "confirmed_matches": [_compact_match(m) for m in confirmed[:5]],
            "evidence_matches": [_compact_match(m, evidence=True) for m in evidence[:5]],
            "possible_matches": [_compact_match(m) for m in possible[:3]],
            # Legacy key kept for backward compatibility (confirmed only!)
            "matches": [_compact_match(m) for m in confirmed[:5]],
            "application_status": summary["application_status"],
            "application_date": summary["application_date"],
            "application_count": len(confirmed) + len(evidence),
            "vacancy_closed": summary["vacancy_closed"],
        }

    @mcp.tool()
    async def check_applied(
        job_id: str | None = None,
        url: str | None = None,
        title: str | None = None,
        company: str | None = None,
        source: str | None = None,
        source_job_id: str | None = None,
        job_ids: list[str] | None = None,
    ) -> dict:
        """Check whether an application already exists using the unified identity rules.

        Separates `confirmed_matches` (same job_id, board ID, requisition ID, or URL),
        `evidence_matches` (verified cross-board prior-application identity from
        migration evidence), and `possible_matches` (fuzzy similarity only).
        Never reports ALREADY APPLIED on fuzzy similarity alone.

        Pass `job_ids=[...]` (up to 100) for one batch call covering all finalists;
        every item gets its own proven verdict or a per-item error."""
        async with db.connect(settings.db_path) as conn:
            if job_ids is not None:
                clean_ids: list[str] = []
                for jid in job_ids:
                    if jid and jid not in clean_ids:
                        clean_ids.append(jid)
                batch = clean_ids[:100]
                remaining = clean_ids[100:]
                results: list[dict[str, Any]] = []
                errors = 0
                unresolved_ids: list[str] = []
                prior_count = 0
                for jid in batch:
                    resolved = await db.resolve_job_reference(conn, jid)
                    recovered_by = None
                    if not resolved:
                        errors += 1
                        unresolved_ids.append(str(jid))
                        results.append({
                            "requested_job_id": jid,
                            "job_id": jid, "error": "unknown job_id",
                            "verdict": "unknown job_id", "history_kind": "error",
                            "status": "unresolved", "unresolved": True,
                            "next_action": (
                                "provide the saved external source_job_id or canonical URL, "
                                "or re-import the card to recover its internal job_id"
                            ),
                        })
                        continue
                    if resolved.get("_ambiguous"):
                        errors += 1
                        unresolved_ids.append(str(jid))
                        results.append({
                            "requested_job_id": jid, "job_id": jid,
                            "error": "ambiguous job reference",
                            "verdict": "ambiguous job reference", "history_kind": "error",
                            "status": "unresolved", "unresolved": True,
                            "candidate_job_ids": resolved.get("job_ids") or [],
                            "next_action": "pass the exact internal job_id from candidate_job_ids",
                        })
                        continue
                    internal_jid = str(resolved.get("id") or "")
                    if internal_jid != str(jid):
                        recovered_by = resolved.get("_resolved_by")
                    job = resolved
                    item = await _check_one(conn, internal_jid, None, None, None, None, None)
                    if item["history_kind"] not in ("none", "possible"):
                        prior_count += 1
                    row = {
                        "requested_job_id": jid,
                        "job_id": internal_jid,
                        "title": job.get("title"),
                        "company": job.get("company"),
                        "url": job.get("url"),
                        "external_id": job.get("source_job_id"),
                        "prior_application": item["history_kind"] not in ("none", "possible"),
                        **item,
                    }
                    if recovered_by:
                        row["recovered_by"] = recovered_by
                        row["job_id_recovered"] = True
                    results.append(row)
                return {
                    "checked": len(batch),
                    "requested": len(clean_ids),
                    "returned": len(results),
                    "complete": not remaining,
                    "remaining_job_ids": remaining,
                    "with_prior_application": prior_count,
                    "errors": errors,
                    "unresolved_count": errors,
                    "unresolved_job_ids": unresolved_ids,
                    "unchecked": len(remaining) + errors,
                    "unchecked_job_ids": remaining + unresolved_ids,
                    "all_checked": (not remaining) and errors == 0,
                    "results": results,
                }
            ref = job_id or source_job_id or url
            resolved = None
            if job_id:
                resolved = await db.resolve_job_reference(
                    conn, job_id, url=url, source=source,
                    source_job_id=source_job_id,
                )
            if job_id and not resolved:
                return {
                    "error": f"unknown job_id {job_id}", "job_id": job_id,
                    "requested_job_id": job_id, "status": "unresolved",
                    "unresolved": True,
                    "next_action": (
                        "retry with the saved external source_job_id or canonical URL; "
                        "the unresolved lookup was not treated as 'no prior application'"
                    ),
                }
            if job_id and resolved and resolved.get("_ambiguous"):
                return {
                    "error": "ambiguous job reference", "job_id": job_id,
                    "requested_job_id": job_id, "status": "unresolved",
                    "unresolved": True,
                    "candidate_job_ids": resolved.get("job_ids") or [],
                    "next_action": "pass the exact internal job_id from candidate_job_ids",
                }
            internal_jid = str(resolved.get("id")) if resolved else job_id
            item = await _check_one(
                conn, internal_jid, url, title, company, source, source_job_id
            )
            if job_id and resolved:
                item["requested_job_id"] = job_id
                item["job_id"] = internal_jid
                item["title"] = resolved.get("title")
                item["company"] = resolved.get("company")
                item["external_id"] = resolved.get("source_job_id")
                if internal_jid != str(job_id):
                    item["recovered_by"] = resolved.get("_resolved_by")
                    item["job_id_recovered"] = True
            return item

    @mcp.tool()
    async def evaluate_jobs(
        job_ids: list[str] | None = None,
        search_id: str | None = None,
        constraints: dict | None = None,
        cv_id: str | None = None,
        limit: int = 12,
        cursor: str | None = None,
        include_details: bool = False,
        assessments: dict | None = None,
        include_matrix: bool = False,
        compact: bool = True,
        offset: int = 0,
        completion_check: bool = False,
        top_n: int = selection_mod.DEFAULT_OWNER_TOP_N,
        include_reserve: bool = False,
        queue_offset: int | None = None,
        queue_limit: int | None = None,
    ) -> dict:
        """Evidence-based Candidate Match + hard-gate screening and ranking.

        MANDATORY WORKFLOW GATE: search_jobs/browser_extract_cards/submit_job_observations
        produce PRELIMINARY search results only. Before presenting any vacancy as
        Ready to Apply or Promising — Verification Required (or applying user
        ranking weights), call this tool with the shortlisted job_ids and search_id.
        User weights (constraints.preferences.user_ranking_weights for
        qualification/financial/career/rotation/visa) are applied only as an
        optional SECONDARY ordering over these evidence-based results; they never
        replace Candidate Match/Opportunity Value and never override a Hard Block.
        Pass completion_check=True with search_id and the shortlisted job_ids to
        verify that every shortlisted job has a CURRENT evaluation for the pinned
        CV/description with a persisted Evidence Matrix; it evaluates nothing and
        returns research_completion.status = complete|needs_evaluation plus the
        exact next_action. Findings left only in the chat report are not evidence.

        Compact default returns <=6 KB pages of concise final Candidate Match
        records (id/title/company/location, candidate_match score with
        score_kind=final_candidate_match, verdict/status, hard_block/unknown
        flags, confidence, url, <=200-char rationale) with explicit
        total/offset/limit/has_more metadata. The complete Evidence Matrix, gates,
        source excerpts and CV quotes stay persisted and are retrievable with
        compact=False or include_matrix=True (or include_details=True); use
        get_job/fetch_job_description for full descriptions.

        Every card carries a Requirement Evidence Matrix built by the calling
        model (DeepSeek semantic pass) and/or the MCP deterministic extractor.
        For promising jobs, read the FULL stored job description, extract the
        essential/preferred requirements and call this tool with
        `assessments={job_id: {"requirements": [ ... ]}}`. Each requirement row:
        `original_text` (VERBATIM quote from the job description or title),
        `normalized`, `category` A/B/C/D, `status` one of VERIFIED_MATCH,
        TRANSFERABLE_MATCH, PARTIAL_MATCH, LEARNABLE_GAP, CONFIRMED_GAP,
        UNKNOWN, HARD_BLOCK, `evidence_quote` (VERBATIM from the chosen CV or
        Permanent Profile for any matched/transferable/partial claim),
        `evidence_source` cv|profile, `rationale`, `compensable` (bool/text).
        Use `not_a_requirement=true` with a verbatim quote/rationale to dismiss
        a duty/bullet that is not a prerequisite. Set `contradictions` for
        conflicts discovered. MCP validates every quote, downgrades unsupported
        claims to UNKNOWN, adds requirements omitted by the semantic pass from
        its deterministic completeness check, deduplicates alternatives (one
        requirement, not all options cumulative) and computes the score itself:
        weight B(core)=5, C(supporting)=3, D(desirable)=1; calibrated shares
        VERIFIED_MATCH=1.0, TRANSFERABLE_MATCH=0.85, PARTIAL_MATCH=0.60,
        concrete LEARNABLE_GAP=0.40, employer-trained=0.85 (up to 0.90 only
        with employer_training_justification), CONFIRMED_GAP/UNKNOWN=0;
        UNKNOWN stays in the denominator without points; potential_match is a
        separate upper bound, never the confirmed score.
        Category A eligibility is a separate gate: confirmed critical
        incompatibility is a Hard Block (excluded regardless of match score);
        unknown critical stays conditional. Insufficient/incomplete descriptions
        return match_status=insufficient_evidence (candidate_match=null), not an
        arbitrary high score. Confidence (high/medium/low) is computed
        independently from description completeness, source reliability,
        evidence coverage, unknown critical conditions, contradictions and
        validation downgrades. Candidate Match bands use the exact unrounded
        score with inclusive lower bounds: Excellent >=90, Good >=80, Realistic
        candidate >=70, Conditional >=60, <60 usually low priority. Legacy
        `recommended`/`recommendations` remain strict compatibility fields and
        must not hide view-eligible jobs from the independent `owner_shortlist`
        (55% CM + 35% confirmed OV + <=10 justified additional potential, 5-10
        unique slots). Details/matrix can be requested with include_matrix=true.
        Responses stay compact; page with next_cursor and paginate the full
        selection queue via research_completion.promising_boundary_queue.

        `constraints` may separate `mandatory`, `preferences` and technical
        `defaults`. Supported keys from mandatory OR preferences are honoured
        (v0.5.4: min_salary/field_min_salary/field_requires_expenses etc. are
        reflected in constraints_used); unsupported keys are listed in
        constraints_split.ignored_preferences instead of silently ignored.
        Technical defaults are not imposed unless the user stated them. Unknown
        or non-GBP salary yields an unknown salary gate, never an invented value.
        MCP classifies semantic/deterministic rows into eligibility, professional,
        employment-condition and service/company/future-duty categories; unknown
        or confirmed-gap employment conditions never lower professional Candidate
        Match. Entry-level/employer-trained core gaps receive a partial credit;
        concrete named tool gaps still count. Certificate Hard Blocks require
        explicit active/before-application timing; before-start/employer-provided/
        unknown timing is never a Hard Block. Pass assessments keyed by job_id
        for up to limit jobs; duplicate job_ids are counted once. Re-evaluating
        without assessments reuses the latest cached semantic result for the same
        job text/CV/profile/engine."""
        from . import evaluation

        if completion_check:
            if not search_id:
                return _error_payload(
                    "search_id_required",
                    "completion_check requires search_id",
                    next_action="call evaluate_jobs(search_id=..., job_ids=[shortlisted...], completion_check=True)",
                )
            eff_queue_offset = (
                int(queue_offset) if queue_offset is not None
                else (int(offset) if offset else 0)
            )
            eff_queue_limit = (
                int(queue_limit) if queue_limit is not None
                else (int(limit) if limit != 12 else 20)
            )
            completion_constraints, _ccmeta = evaluation.normalize_constraints(dict(constraints or {}))
            constraints_hash = _selection_constraints_hash(completion_constraints)
            async with db.connect(settings.db_path) as cconn:
                await _reconcile_captured_findings(cconn, search_id)
                completion = await _research_completion(
                    cconn, search_id, list(job_ids) if job_ids else None,
                    queue_offset=max(0, eff_queue_offset),
                    queue_limit=max(1, min(100, eff_queue_limit)),
                )
                owner_cards = await _load_search_evaluated_cards(
                    cconn, search_id, completion.get("cv_id"), constraints_hash,
                )
                owner_shortlist = selection_mod.build_owner_shortlist(
                    owner_cards, top_n=top_n, include_reserve=include_reserve,
                )
            return {
                "ok": completion.get("status") == "complete",
                "research_completion": completion,
                "owner_shortlist": owner_shortlist,
                "next_action": completion.get("next_action"),
            }

        if cursor:
            cursor_data = _decode_cursor(cursor)
            if not isinstance(cursor_data, dict):
                return _error_payload(
                    "invalid_cursor", "evaluation cursor is malformed",
                    next_action="call evaluate_jobs again without cursor to restart",
                )
            if isinstance(cursor_data.get("compact"), bool):
                compact = bool(cursor_data["compact"])
            eval_id = cursor_data.get("evaluation_id")
            offset = cursor_data.get("offset", 0)
            if not isinstance(eval_id, str) or not isinstance(offset, int) or offset < 0:
                return _error_payload(
                    "invalid_cursor", "evaluation cursor is missing evaluation_id/offset",
                    next_action="call evaluate_jobs again without cursor to restart",
                )
            async with db.connect(settings.db_path) as conn:
                snapshot = await db.get_response_snapshot(conn, eval_id, "evaluation")
                if snapshot is None:
                    return _error_payload(
                        "unknown_evaluation_cursor",
                        f"evaluation snapshot {eval_id} not found",
                        next_action="re-run evaluate_jobs with the job_ids/constraints (stored snapshots are local and may expire)",
                        retryable=False,
                    )
            effective_compact = bool(compact and not (include_details or include_matrix))
            cursor_limit = cursor_data.get("limit")
            page_limit = (
                max(1, min(int(cursor_limit), 20))
                if isinstance(cursor_limit, int) and cursor_limit >= 1
                else max(1, min(int(limit), 20))
            )
            return _budgeted_result(
                _render_evaluation_page(
                    snapshot, offset, eval_id, reused=True, include_details=include_details,
                    compact=effective_compact,
                    page_limit=page_limit if effective_compact else None,
                ),
            )

        await _auto_sync_cvs("evaluate_jobs")
        if not job_ids and not search_id:
            return _error_payload("no_jobs", "pass job_ids and/or search_id",
                                  next_action="call search_jobs first, then evaluate_jobs(job_ids=[...]) or evaluate_jobs(search_id=...)")
        raw_constraints_input = dict(constraints or {})
        constraints, cmeta = evaluation.normalize_constraints(raw_constraints_input)
        limit = max(1, min(int(limit), 20))
        offset = max(0, int(offset))
        effective_compact = bool(compact and not (include_details or include_matrix))
        search_context_map: dict[str, dict[str, Any]] = {}
        pin_cv_id = None
        pin_domain = None
        saved_stats: dict[str, Any] = {}
        async with db.connect(settings.db_path) as conn:
            if search_id:
                cur = await conn.execute("SELECT params, stats FROM searches WHERE id=?", (search_id,))
                srow = await cur.fetchone()
                if not srow:
                    return _error_payload("unknown_search_id", f"unknown search_id {search_id}",
                                          next_action="run search_jobs or use valid search_id")
                try:
                    sp = json.loads(srow["params"] or "{}")
                    saved_stats = json.loads(srow["stats"] or "{}")
                except (TypeError, ValueError):
                    sp, saved_stats = {}, {}
                sp = sp if isinstance(sp, dict) else {}
                pin = saved_stats.get("cv_pinning") or {}
                pin_cv_id = pin.get("cv_id") or sp.get("cv_id")
                pin_domain = pin.get("role_domain") or sp.get("role_domain")
                if cv_id and pin_cv_id and cv_id != pin_cv_id:
                    return _error_payload(
                        "cv_pin_conflict",
                        f"search_id {search_id} is pinned to CV {pin_cv_id}; refusing {cv_id}",
                        next_action=(
                            "use the pinned CV inside this search_id; for an interdisciplinary "
                            "vacancy run a SEPARATE evaluate_jobs(job_ids=[...], cv_id=<other "
                            "active CV>, assessments={... only quotes from that CV}) WITHOUT "
                            "search_id; never change this search pin or merge evidence from two CVs"
                        ),
                        pinned_cv_id=pin_cv_id, pinned_role_domain=pin_domain,
                    )
                # Recover captured page cards missing from import before ranking
                # or auto-selecting search jobs, so no finding silently disappears.
                reconciled = await _reconcile_captured_findings(conn, search_id)
                if reconciled.get("recovered"):
                    saved_stats = {
                        **saved_stats,
                        "last_reconciliation": {
                            "recovered_cards": reconciled.get("recovered_cards"),
                            "recovered_job_ids": reconciled.get("recovered_job_ids"),
                            "unresolved_count": reconciled.get("unresolved_count"),
                            "at": now_iso(),
                        },
                    }
                if not job_ids:
                    # v0.5.14: select from the full-search preliminary queue
                    # (substantive priority over all results), not merely the
                    # first rows in arrival/legacy-rank order.
                    preview = await _research_completion(conn, search_id)
                    queue_ids = [
                        str(x.get("job_id")) for x in
                        ((preview.get("promising_boundary_queue") or {}).get("items") or [])
                        if x.get("job_id")
                    ]
                    fallback_ids: list[str] = []
                    if not queue_ids:
                        cur_fb = await conn.execute(
                            "SELECT job_id FROM search_results WHERE search_id=? ORDER BY rank LIMIT ?",
                            (search_id, limit),
                        )
                        fallback_ids = [str(r["job_id"]) for r in await cur_fb.fetchall()]
                    chosen_ids = list(dict.fromkeys(queue_ids or fallback_ids))[:limit]
                    cur = await conn.execute(
                        f"SELECT job_id, is_new, novelty FROM search_results WHERE search_id=? AND job_id IN ({','.join('?' * len(chosen_ids))})",
                        (search_id, *chosen_ids),
                    ) if chosen_ids else None
                    rows = await cur.fetchall() if cur is not None else []
                    by_selected = {r["job_id"]: r for r in rows}
                    job_ids = chosen_ids
                    for jid in chosen_ids:
                        r = by_selected.get(jid)
                        if r is not None:
                            search_context_map[jid] = {
                                "is_new": bool(r["is_new"]), "novelty": r["novelty"],
                                "seen_before": not bool(r["is_new"]),
                            }
            raw_job_ids = list(job_ids or [])
            unique_requested_ids = list(dict.fromkeys(str(j) for j in raw_job_ids if j))
            duplicates_removed = len([j for j in raw_job_ids if j]) - len(unique_requested_ids)
            truncated_job_ids = unique_requested_ids[limit:]
            requested_clean_ids = unique_requested_ids[:limit]
            if not requested_clean_ids:
                return _error_payload("no_jobs", "no job_ids to evaluate",
                                      next_action="pass stored job_ids")
            # Resolve internal IDs first; a saved external ID or canonical URL is
            # allowed to recover a lost/truncated internal ID, never guessed.
            resolved_clean_ids: list[str] = []
            recovered_refs: list[dict[str, Any]] = []
            unresolved_refs: list[dict[str, Any]] = []
            for requested in requested_clean_ids:
                direct = await db.get_job(conn, requested)
                if direct:
                    if requested not in resolved_clean_ids:
                        resolved_clean_ids.append(requested)
                    continue
                ref_row = await db.resolve_job_reference(conn, requested)
                if ref_row and not ref_row.get("_ambiguous"):
                    internal = str(ref_row.get("id") or "")
                    if internal:
                        recovered_refs.append({
                            "requested_job_id": requested,
                            "job_id": internal,
                            "resolved_by": ref_row.get("_resolved_by"),
                            "title": ref_row.get("title"),
                            "company": ref_row.get("company"),
                            "external_id": ref_row.get("source_job_id"),
                        })
                        if internal not in resolved_clean_ids:
                            resolved_clean_ids.append(internal)
                elif ref_row and ref_row.get("_ambiguous"):
                    unresolved_refs.append({
                        "job_id": requested,
                        "requested_job_id": requested,
                        "error": "ambiguous job reference",
                        "status": "unresolved",
                        "candidate_job_ids": ref_row.get("job_ids") or [],
                        "next_action": "pass the exact internal job_id from candidate_job_ids",
                    })
                else:
                    unresolved_refs.append({
                        "job_id": requested,
                        "requested_job_id": requested,
                        "error": "unknown job_id",
                        "status": "unresolved",
                        "next_action": (
                            "retry with the saved external source_job_id or canonical URL; "
                            "this reference was not evaluated and must not be reported as checked"
                        ),
                    })
            job_id_resolution = {
                "requested": requested_clean_ids,
                "recovered": recovered_refs,
                "unresolved": unresolved_refs,
                "recovered_count": len(recovered_refs),
                "unresolved_count": len(unresolved_refs),
            }
            clean_ids = resolved_clean_ids
            if not clean_ids:
                return _error_payload(
                    "unknown_job_ids",
                    "none of the requested job references could be resolved",
                    next_action="recover the internal job_id by external source ID/canonical URL or re-import the captured card",
                    job_id_resolution=job_id_resolution,
                    errors=unresolved_refs,
                    evaluated=0,
                    unresolved_count=len(unresolved_refs),
                )
            if search_id:
                marks = ",".join("?" * len(clean_ids))
                cur = await conn.execute(
                    f"""SELECT job_id, is_new, novelty FROM search_results
                        WHERE search_id=? AND job_id IN ({marks})""",
                    (search_id, *clean_ids),
                )
                for r in await cur.fetchall():
                    search_context_map[r["job_id"]] = {
                        "is_new": bool(r["is_new"]), "novelty": r["novelty"],
                        "seen_before": not bool(r["is_new"]),
                    }
            chosen_cv_id = cv_id or pin_cv_id or constraints.get("cv_id")
            chosen_domain = pin_domain or constraints.get("role_domain")
            chosen_doc = None
            if chosen_cv_id:
                chosen_doc = await db.get_cv(conn, chosen_cv_id)
                if not chosen_doc:
                    return _error_payload("unknown_cv_id", f"unknown cv_id {chosen_cv_id}",
                                          next_action="call list_cvs() for a valid cv_id")
                if (chosen_doc.get("doc_type") or "cv") != "cv":
                    return _error_payload("not_a_cv", f"{chosen_doc['filename']} is {chosen_doc.get('doc_type')}, not a CV",
                                          next_action="choose a doc_type='cv' document")
                if int(chosen_doc.get("is_active") if chosen_doc.get("is_active") is not None else 1) != 1:
                    return _error_payload(
                        "inactive_cv_id",
                        f"CV {chosen_doc['filename']} is archived/inactive and cannot be used for new work",
                        next_action="start a NEW search/evaluation with one of the two active CVs from list_cvs()",
                    )
                cv_filename = chosen_doc.get("filename")
                cv_text = chosen_doc.get("full_text") or ""
                cv_source = "pinned_search_id" if chosen_cv_id == pin_cv_id and pin_cv_id else "explicit_cv_id"
            else:
                first_job = await db.get_job(conn, clean_ids[0])
                selection_text = (first_job or {}).get("title") or ""
                selected, reason = await _pick_cvs(
                    conn, {"title": selection_text, "description": ""},
                    cv_id=None, role_domain=chosen_domain,
                )
                if not selected:
                    return _error_payload("no_cv_indexed", "no CV indexed in active profile",
                                          next_action="call sync_cvs() or pass cv_id from list_cvs()")
                chosen_doc = selected[0]
                chosen_cv_id = chosen_doc.get("id")
                cv_filename = chosen_doc.get("filename")
                cv_text = chosen_doc.get("full_text") or ""
                cv_source = f"auto_domain:{reason}"

            assessment_map = assessments if isinstance(assessments, dict) else {}
            evaluated: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = list(unresolved_refs)
            for jid in clean_ids:
                job = await db.get_job(conn, jid)
                if not job:
                    errors.append({
                        "job_id": jid, "requested_job_id": jid,
                        "error": "unknown job_id", "status": "unresolved",
                    })
                    continue
                ctx = search_context_map.get(jid)
                evaluated.append(await evaluation.evaluate_job(
                    conn, settings, job, raw_constraints_input, cv_text,
                    cv_id=chosen_cv_id, cv_filename=cv_filename, search_context=ctx,
                    semantic_assessment=assessment_map.get(jid),
                    include_matrix=include_matrix,
                ))
            # Persist final cards for unified cross-batch owner ranking. The
            # evidence evaluation key + current engine protect verified results.
            constraints_hash = _selection_constraints_hash(constraints)
            if search_id and chosen_cv_id:
                for item in evaluated:
                    card_i = item.get("card") or {}
                    jid_i = str(card_i.get("job_id") or "")
                    if not jid_i:
                        continue
                    snap_id_i = (
                        f"evc_{search_id}_{chosen_cv_id}_{constraints_hash[:10]}_{jid_i}"
                    )
                    full_rows_i, full_conditions_i = await _load_full_eval_rows(
                        conn,
                        ((card_i.get("match") or {}).get("evaluation_key"))
                        or (item.get("requirements") or {}).get("evaluation_key"),
                    )
                    await db.save_response_snapshot(
                        conn, "search_evaluated_card", {
                            "search_id": search_id,
                            "job_id": jid_i,
                            "cv_id": chosen_cv_id,
                            "constraints_hash": constraints_hash,
                            "evaluation_key": ((card_i.get("match") or {}).get("evaluation_key")),
                            "stored_at": now_iso(),
                            "card": _shortlist_card_snapshot(
                                card_i,
                                full_matrix_rows=full_rows_i if full_rows_i else None,
                                full_conditions=full_conditions_i if full_conditions_i else None,
                            ),
                        }, snapshot_id=snap_id_i,
                    )
                search_cards_for_top = await _load_search_evaluated_cards(
                    conn, search_id, chosen_cv_id, constraints_hash,
                )
            else:
                search_cards_for_top = [item["card"] for item in evaluated]
            owner_shortlist = selection_mod.build_owner_shortlist(
                search_cards_for_top, top_n=top_n, include_reserve=include_reserve,
            )
            for item in evaluated:
                (item.get("card") or {}).pop("_description_compare_text", None)
            groups = evaluation.rank_and_group(evaluated)
            recommended_cards = evaluation.build_recommendations(groups)
            match_thresholds = dict(getattr(settings, "evaluation", None) or {})
            for th_key in (
                "excellent_match", "strong_match", "strategic_min_match",
                "strategic_min_opportunity", "low_match_threshold",
            ):
                if constraints.get(th_key) is not None:
                    match_thresholds[th_key] = constraints[th_key]
            recommendations_summary = []
            for c in recommended_cards[:20]:
                m = c.get("match") or {}
                rec_salary = c.get("salary_raw")
                recommendations_summary.append({
                    "rank": c.get("recommendation_rank"),
                    "job_id": c.get("job_id"),
                    "title": c.get("title"),
                    "company": c.get("company"),
                    "employer": c.get("company"),
                    "location_text": c.get("location_text"),
                    "work_mode": c.get("work_mode"),
                    "salary": rec_salary,
                    "salary_source": c.get("salary_source"),
                    "salary_annual_min": c.get("salary_annual_min"),
                    "salary_annual_max": c.get("salary_annual_max"),
                    "candidate_match": c.get("candidate_match"),
                    "candidate_match_exact": m.get("candidate_match_exact"),
                    "potential_match": m.get("potential_match"),
                    "match_status": m.get("match_status"),
                    "opportunity_value": c.get("opportunity_value"),
                    "opportunity_confirmed": c.get("opportunity_confirmed", c.get("opportunity_value")),
                    "opportunity_potential": c.get("opportunity_potential"),
                    "opportunity_confidence": c.get("opportunity_confidence"),
                    "practical_group": c.get("practical_group"),
                    "practical_group_reason": c.get("practical_group_reason"),
                    "match_confidence": c.get("match_confidence"),
                    "match_category": c.get("match_category"),
                    "recommendation_tier": c.get("recommendation_tier"),
                    "ranking_score": c.get("ranking_score"),
                    "recommended": c.get("recommended"),
                    "category": c.get("match_category"),
                    "confidence": c.get("match_confidence"),
                    "chosen_cv": c.get("cv_filename"),
                    "cv_id": c.get("cv_id"),
                    "reason": c.get("recommendation_reason"),
                    "ranking_reason": c.get("recommendation_reason"),
                    "matches": (m.get("matches") or [])[:4],
                    "key_confirmed_matches": (m.get("matches") or [])[:4],
                    "missing": (m.get("missing") or [])[:4],
                    "substantive_gaps": (m.get("missing") or [])[:4],
                    "compensable": (m.get("compensable") or [])[:3],
                    "compensability": (m.get("compensable") or [])[:3],
                    "unknown_conditions": (m.get("unknown_conditions") or [])[:4],
                    "unknowns": (m.get("unknown_conditions") or [])[:4],
                    "direct_url": c.get("url"),
                    "url": c.get("url"),
                    "semantic_used": m.get("semantic_used"),
                    "group": c.get("group"),
                })
            priority_cards = []
            for g in groups.values():
                for c in g:
                    m = c.get("match") or {}
                    if m.get("priority_clarification"):
                        priority_cards.append(c)
            priority_cards.sort(key=lambda c: (
                -int((c.get("match") or {}).get("potential_match") or 0),
                -int(c.get("candidate_match") or 0),
                c.get("job_id") or "",
            ))
            priority_clarification = [
                {
                    "job_id": c.get("job_id"), "title": c.get("title"), "company": c.get("company"),
                    "candidate_match": c.get("candidate_match"),
                    "potential_match": (c.get("match") or {}).get("potential_match"),
                    "match_confidence": c.get("match_confidence"),
                    "match_status": (c.get("match") or {}).get("match_status"),
                    "url": c.get("url"),
                    "missing_information": (c.get("match") or {}).get("insufficient_reasons") or (c.get("match") or {}).get("unknown_conditions") or [],
                    "next_step": "fetch/refresh full job description and clarify missing facts before ranking; do not treat potential match as confirmed",
                }
                for c in priority_cards[:20]
            ]
            recommendation_counts: dict[str, int] = {}
            for card in [c for g in groups.values() for c in g]:
                tier = str(card.get("recommendation_tier") or card.get("match_category") or "unknown")
                recommendation_counts[tier] = recommendation_counts.get(tier, 0) + 1
            # Count each unique job_id once; groups are disjoint by construction.
            evaluated_job_ids = [item["card"]["job_id"] for item in evaluated]
            unique_evaluated_ids = list(dict.fromkeys(evaluated_job_ids))
            counts = {k: len(v) for k, v in groups.items()}
            rules = {
                "suitable_now": "ALL applicable hard gates verified_match only",
                "needs_clarification": "no verified_fail, at least one unknown gate + concrete question",
                "excluded": "at least one verified_fail with reason",
                "unknown_stays_unknown": True,
                "match_scoring": (
                    "Evidence-based Candidate Match v0.5.14: B core weight 5, C supporting 3, D desirable 1; "
                    "coverage shares VERIFIED=100%, TRANSFERABLE=85%, PARTIAL=60%, concrete LEARNABLE gap=40%, "
                    "employer-trained skill=85% (up to 90% only with recorded justification), "
                    "CONFIRMED_GAP/UNKNOWN=0; UNKNOWN stays in denominator without points; potential_match is "
                    "a separate explicit upper scenario. Category A is a separate Hard Block/clarification gate. "
                    "Incomplete description => insufficient_evidence/preliminary range. CM bands use exact "
                    "unrounded score: >=90 Excellent, >=80 Good, >=70 Realistic candidate, >=60 conditional on "
                    "specific strengths, <60 usually low priority. Legacy recommended remains strict; independent "
                    "owner_shortlist uses 55% CM + 35% confirmed OV + <=10 evidence-backed additional potential."
                ),
                "owner_ranking": {
                    "weights": dict(selection_mod.TOP_RANK_WEIGHTS),
                    "additional_potential_cap": selection_mod.ADDITIONAL_POTENTIAL_CAP,
                    "view_vs_apply_separate": True,
                    "legacy_recommended_does_not_hide_from_owner_shortlist": True,
                    "duplicate_same_role_family_occupies_one_slot": True,
                },
                "opportunity_weights": dict(selection_mod.OV_FACTOR_WEIGHTS),
                "evidence_validation": True,
                "match_engine_version": MATCH_ENGINE_VERSION,
            }
            cv_info = {
                "cv_id": chosen_cv_id, "filename": cv_filename,
                "purpose": chosen_doc.get("purpose") if chosen_doc else None,
                "role_domain": chosen_domain,
                "pinned": bool(pin_cv_id and chosen_cv_id == pin_cv_id),
                "source": cv_source,
            }
            verdicts: list[dict[str, Any]] = []
            for gname in ("suitable_now", "needs_clarification", "excluded"):
                for card in groups.get(gname) or []:
                    verdicts.append({
                        "job_id": card.get("job_id"),
                        "group": gname,
                        "gates": {g.get("gate"): g.get("status") for g in (card.get("gates") or [])},
                    })
            practical_groups: dict[str, list[dict[str, Any]]] = {
                "recommended": [], "promising_verification_required": [], "not_recommended": [],
            }
            for gname in ("suitable_now", "needs_clarification", "excluded"):
                for card in groups.get(gname) or []:
                    pg = str(card.get("practical_group") or "not_recommended")
                    practical_groups.setdefault(pg, []).append({
                        "job_id": card.get("job_id"),
                        "title": card.get("title"),
                        "company": card.get("company"),
                        "location": card.get("location_text"),
                        "url": card.get("url"),
                        "candidate_match": card.get("candidate_match"),
                        "opportunity_confirmed": card.get("opportunity_confirmed", card.get("opportunity_value")),
                        "opportunity_potential": card.get("opportunity_potential"),
                        "opportunity_confidence": card.get("opportunity_confidence"),
                        "match_category": card.get("match_category"),
                        "recommended": card.get("recommended"),
                        "reason": _clip_text(card.get("practical_group_reason"), 240),
                    })
            practical_group_counts = {k: len(v) for k, v in practical_groups.items()}
            snapshot: dict[str, Any] = {
                "search_id": search_id,
                "cv": cv_info,
                "constraints_used": constraints,
                "constraints_split": {
                    "mandatory": cmeta.get("mandatory") or {},
                    "preferences": cmeta.get("preferences") or {},
                    "defaults": cmeta.get("defaults") or {},
                    "technical_defaults_ignored": cmeta.get("technical_defaults_ignored") or {},
                    "effective_from": cmeta.get("effective_from") or {},
                    "ignored": cmeta.get("ignored") or [],
                    "ignored_preferences": cmeta.get("ignored_preferences") or [],
                    "ignored_defaults_unsupported": cmeta.get("ignored_defaults_unsupported") or [],
                },
                "requested": len(raw_job_ids),
                "unique_requested": len(unique_requested_ids),
                "duplicates_removed": duplicates_removed,
                "truncated_job_ids": truncated_job_ids,
                "job_id_resolution": job_id_resolution,
                "evaluated": len(evaluated),
                "unique_evaluated": len(unique_evaluated_ids),
                "evaluated_job_ids": unique_evaluated_ids,
                "errors": errors,
                "counts": counts,
                "groups": groups,
                "practical_groups": practical_groups,
                "practical_group_counts": practical_group_counts,
                "recommendations": recommendations_summary,
                "owner_shortlist": owner_shortlist,
                "priority_clarification": priority_clarification,
                "assessment_validation": {
                    "provided_job_ids": sorted(assessment_map.keys()),
                    "ignored_job_ids": sorted(k for k in assessment_map if k not in set(clean_ids)),
                },
                "recommendation_counts": recommendation_counts,
                "match_thresholds": match_thresholds,
                "rules": rules,
                "verdicts": verdicts,
            }
            user_weights = constraints.get("user_ranking_weights")
            if user_weights is not None:
                snapshot["user_ranking"] = evaluation.compute_user_ranking(
                    [item["card"] for item in evaluated], user_weights,
                )
            if search_id:
                channel = await _channel_stats(conn, search_id)
                source_coverage_full, coverage_summary = _aggregate_source_coverage(
                    saved_stats, channel.get("unique_jobs_by_source") or {}
                )
                snapshot["coverage_summary"] = coverage_summary
                snapshot["source_coverage"] = source_coverage_full
                snapshot["unique_jobs_by_channel"] = channel
                snapshot["research_completion"] = await _research_completion(
                    conn, search_id, clean_ids, queue_limit=3,
                )
            snap_id = await db.save_response_snapshot(conn, "evaluation", snapshot)
            await conn.commit()
        return _budgeted_result(
            _render_evaluation_page(
                snapshot, offset, snap_id, reused=False, include_details=include_details,
                compact=effective_compact,
                page_limit=limit if effective_compact else None,
            )
        )

    def _render_evaluation_page(
        snapshot: dict[str, Any],
        offset: int,
        snap_id: str | None,
        *,
        reused: bool,
        include_details: bool,
        compact: bool = True,
        page_limit: int | None = None,
    ) -> dict:
        groups_full = snapshot.get("groups") or {}
        flat: list[tuple[str, dict[str, Any]]] = []
        for gname in ("suitable_now", "needs_clarification", "excluded"):
            for card in groups_full.get(gname) or []:
                flat.append((gname, card))
        total = len(flat)

        limit_bytes = COMPACT_PAGE_BYTES if compact else RESULT_BUDGET_BYTES

        def _compact_owner_shortlist(value: Any) -> dict[str, Any]:
            if not isinstance(value, dict):
                return {}
            keep = (
                "rank", "job_id", "employer", "title", "url", "location", "work_mode",
                "salary", "salary_source", "candidate_match", "candidate_match_band",
                "opportunity_confirmed", "opportunity_potential", "additional_potential",
                "owner_rank_score", "provisional", "status_ru", "why_high_ru",
                "main_risk_ru", "question_ru", "chosen_cv",
            )
            top = []
            for item in (value.get("top") or []):
                if not isinstance(item, dict):
                    continue
                row = {k: item.get(k) for k in keep if k in item}
                for k in ("why_high_ru", "main_risk_ru", "question_ru"):
                    if isinstance(row.get(k), str) and len(row[k]) > 150:
                        row[k] = row[k][:149] + "…"
                top.append(row)
            return {
                "top_n": value.get("top_n"),
                "top": top,
                "reserve_count": value.get("reserve_count"),
                "eligible_total": value.get("eligible_total"),
                "weights": value.get("weights"),
                "additional_potential_cap": value.get("additional_potential_cap"),
                "note": value.get("note"),
            }

        def _overflow_eval(compact_mode: bool, record_id: str | None) -> dict[str, Any]:
            """Explicit diagnostic page when even a minimal card cannot fit."""
            nxt = offset + 1 if offset + 1 < total else None
            payload: dict[str, Any] = {
                "search_id": snapshot.get("search_id"),
                "cv": snapshot.get("cv"),
                "constraints_used": snapshot.get("constraints_used") or {},
                "evaluated": snapshot.get("evaluated", total),
                "total": total,
                "total_cards": total,
                "returned": 0,
                "offset": offset,
                "limit": page_limit if page_limit is not None else (12 if compact_mode else None),
                "has_more": nxt is not None,
                "next_offset": nxt,
                "next_cursor": (
                    _encode_cursor({
                        "evaluation_id": snap_id, "offset": nxt,
                        "compact": bool(compact_mode),
                        **({"limit": page_limit} if page_limit is not None else {}),
                    })
                    if nxt is not None and snap_id else None
                ),
                "compact": bool(compact_mode),
                "evaluationRun": {"id": snap_id, "reused": bool(reused)},
                "groups": {"suitable_now": [], "needs_clarification": [], "excluded": []},
                "page_limited_by_budget": True,
                "details_available": True,
                "job_id_resolution": snapshot.get("job_id_resolution") or {},
                "page_error": {
                    "code": "page_budget_exceeded",
                    "message": "Even a minimal evaluation card exceeds the page byte budget",
                    "job_id": record_id,
                    "next_action": (
                        "call get_job(job_ids=[job_id], include_description=true) for this "
                        "vacancy and continue with next_cursor/next_offset"
                    ),
                },
                "skipped_job_ids": [record_id] if record_id else [],
            }
            for key in (
                "rules", "verdicts", "priority_clarification", "recommendations",
                "assessment_validation", "coverage_summary", "source_coverage",
                "unique_jobs_by_channel", "constraints_split", "evaluated_job_ids",
                "match_thresholds", "recommendation_counts", "counts", "errors",
                "detail_hint", "diagnostics_hint", "diagnostics_omitted",
            ):
                payload.pop(key, None)
                _finish_budgeted(
                    payload, trimmed=True, omitted=["page_budget_exceeded"], details=True,
                    page={"returned": 0, "total": total, "offset": offset, "hasMore": nxt is not None},
                    limit_bytes=limit_bytes,
                )
                if _wire_bytes(_compact_json(payload)) <= limit_bytes:
                    break
            _finish_budgeted(
                payload, trimmed=True, omitted=["page_budget_exceeded"], details=True,
                page={"returned": 0, "total": total, "offset": offset, "hasMore": nxt is not None},
                limit_bytes=limit_bytes,
            )
            return payload

        if compact:
            page_limit = max(1, min(int(page_limit or 12), 20))
            out: dict[str, Any] = {
                "search_id": snapshot.get("search_id"),
                "cv": snapshot.get("cv"),
                "constraints_used": snapshot.get("constraints_used") or {},
                "evaluated": snapshot.get("evaluated", total),
                "unique_evaluated": snapshot.get("unique_evaluated", snapshot.get("evaluated", total)),
                "requested": snapshot.get("requested"),
                "unique_requested": snapshot.get("unique_requested"),
                "duplicates_removed": snapshot.get("duplicates_removed", 0),
                "errors": (snapshot.get("errors") or [])[:5],
                "counts": snapshot.get("counts") or {},
                "total": total,
                "total_cards": total,
                "returned": 0,
                "offset": offset,
                "limit": page_limit,
                "has_more": False,
                "next_offset": None,
                "next_cursor": None,
                "truncated": False,
                "page_limited_by_budget": False,
                "compact": True,
                "evaluationRun": {"id": snap_id, "reused": bool(reused)},
                "groups": {"suitable_now": [], "needs_clarification": [], "excluded": []},
                "practical_group_counts": snapshot.get("practical_group_counts") or {},
                "recommendations": [],
                "recommendation_counts": snapshot.get("recommendation_counts") or {},
                "match_thresholds": snapshot.get("match_thresholds") or {},
                "details_available": True,
                "detail_hint": "Full details: compact=false/include_details=true; queue: completion_check.",
            }
            if offset == 0:
                jr = snapshot.get("job_id_resolution") or {}
                if jr.get("recovered_count") or jr.get("unresolved_count"):
                    out["job_id_resolution"] = jr
                if snapshot.get("research_completion"):
                    rc = snapshot["research_completion"]
                    out["research_completion"] = {
                        k: (_clip_text(rc.get(k), 100) if isinstance(rc.get(k), str) else rc.get(k))
                        for k in (
                            "status", "evaluated_current", "focus_total", "scope_jobs",
                            "unevaluated_total", "coverage_status", "full_search_status",
                            "promising_boundary_unverified_count",
                        ) if k in rc
                    }
                    out["research_completion"]["queue_complete"] = bool(
                        (rc.get("selection_summary") or {}).get("queue_complete")
                    )
                if snapshot.get("user_ranking"):
                    ur = snapshot["user_ranking"]
                    out["user_ranking"] = {
                        "weights": ur.get("weights"),
                        "order": (ur.get("order") or [])[:6],
                        "note": ur.get("note"),
                    }
            else:
                # Continuation pages (offset > 0) omit repeated static page-0 metadata
                # so 4-6+ compact evaluation cards fit per 6 KB page.
                for repeat_key in (
                    "detail_hint", "match_thresholds", "constraints_used",
                    "recommendation_counts", "practical_group_counts", "cv",
                ):
                    out.pop(repeat_key, None)
            compact_diag: dict[str, Any] = {}
            if offset == 0 and snapshot.get("search_id"):
                compact_diag = {
                    "source_coverage": _lean_source_coverage(snapshot.get("source_coverage") or []),
                    "coverage_summary": snapshot.get("coverage_summary"),
                    "unique_jobs_by_channel": snapshot.get("unique_jobs_by_channel"),
                }
            if offset == 0:
                for diag_key, diag_val in (
                    ("assessment_validation", snapshot.get("assessment_validation")),
                    ("truncated_job_ids", snapshot.get("truncated_job_ids")),
                ):
                    if diag_val:
                        compact_diag[diag_key] = diag_val

            def _render_compact(visible_records: list[tuple[str, dict[str, Any]]], cut: bool) -> int:
                page_groups: dict[str, list[dict[str, Any]]] = {
                    "suitable_now": [], "needs_clarification": [], "excluded": [],
                }
                for gname, rec in visible_records:
                    page_groups[gname].append(rec)
                nxt = offset + len(visible_records) if offset + len(visible_records) < total else None
                if not visible_records and nxt == offset:
                    nxt = None
                out["groups"] = page_groups
                out["returned"] = len(visible_records)
                out["has_more"] = nxt is not None
                out["next_offset"] = nxt
                out["next_cursor"] = (
                    _encode_cursor({
                        "evaluation_id": snap_id, "offset": nxt,
                        "limit": page_limit, "compact": True,
                    })
                    if nxt is not None and snap_id else None
                )
                recs = [rec for _, rec in visible_records]
                recommended = sorted(
                    (rec for rec in recs if rec.get("recommended")),
                    key=lambda r: (-(float(r.get("ranking_score") or 0)), str(r.get("job_id") or "")),
                )[:3]
                out["recommendations"] = [
                    {
                        "job_id": r.get("job_id"),
                        "title": r.get("title"),
                        "company": r.get("company"),
                        "candidate_match": r.get("match_score"),
                        "opportunity_value": r.get("opportunity_value"),
                        "match_confidence": r.get("match_confidence"),
                        "verdict": r.get("verdict"),
                        "recommended": r.get("recommended"),
                        "url": r.get("url"),
                        "rationale": r.get("rationale"),
                    }
                    for r in recommended
                ]
                out["page_limited_by_budget"] = bool(cut)
                _, wire = _finish_budgeted(
                    out,
                    trimmed=bool(cut),
                    omitted=["groups_after_page_budget"] if cut else None,
                    details=True,
                    page={"returned": len(visible_records), "total": total,
                          "offset": offset, "hasMore": nxt is not None},
                    limit_bytes=COMPACT_PAGE_BYTES,
                )
                return wire

            def _shrink_eval_optional(
                visible_records: list[tuple[str, dict[str, Any]]], cut: bool,
                render_fn: Any, limit: int,
            ) -> None:
                while _wire_bytes(_compact_json(out)) > limit:
                    removed = False
                    for key in (
                        "diagnostics_hint", "source_summary", "diagnostics_omitted",
                        "diagnostics_compacted", "truncated_job_ids", "assessment_validation",
                        "unique_jobs_by_channel", "coverage_summary", "source_coverage",
                        "detail_hint", "user_ranking", "research_completion",
                        "recommendation_counts", "match_thresholds",
                        "constraints_used", "counts", "owner_shortlist",
                    ):
                        if key in out:
                            out.pop(key, None)
                            removed = True
                            break
                    if not removed:
                        break
                    render_fn(visible_records, cut)

            def _attach_eval_diag(visible_records: list[tuple[str, dict[str, Any]]], cut: bool) -> None:
                omitted = False
                for key in (
                    "source_coverage", "coverage_summary", "unique_jobs_by_channel",
                    "assessment_validation", "truncated_job_ids",
                ):
                    val = compact_diag.get(key)
                    if val in (None, {}, []):
                        continue
                    out[key] = val
                    if _render_compact(visible_records, cut) > COMPACT_PAGE_BYTES:
                        out.pop(key, None)
                        omitted = True
                if omitted:
                    out["diagnostics_omitted"] = True
                    out["diagnostics_hint"] = (
                        "call evaluate_jobs(compact=false, ...) or include_details=true "
                        "for full evaluation diagnostics"
                    )
                _render_compact(visible_records, cut)
                if _wire_bytes(_compact_json(out)) > COMPACT_PAGE_BYTES:
                    _shrink_eval_optional(visible_records, cut, _render_compact, COMPACT_PAGE_BYTES)

            if total == 0 or offset >= total:
                out["note"] = "no evaluation cards at this offset" if total else "no jobs evaluated"
                out["has_more"] = False
                out["next_offset"] = None
                out["next_cursor"] = None
                _attach_eval_diag([], False)
                return out

            records = [
                (gname, _compact_evaluation_record(card, gname))
                for gname, card in flat[offset: offset + page_limit]
            ]
            visible_records: list[tuple[str, dict[str, Any]]] = []
            cut = False
            overflow = False
            for item in records:
                trial = visible_records + [item]
                wire = _render_compact(trial, False)
                if wire <= _COMPACT_RESULTS_TARGET_BYTES:
                    visible_records = trial
                    continue
                if not visible_records:
                    minimal = {
                        k: item[1].get(k) for k in (
                            "id", "job_id", "title", "company", "location", "match_score",
                            "score_kind", "verdict", "status", "group", "url",
                            "match_confidence", "hard_block", "hard_block_reasons",
                            "unknown_conditions", "recommended", "rationale",
                        )
                    }
                    minimal["rationale"] = _clip_text(minimal.get("rationale"), 120)
                    wire = _render_compact([(item[0], minimal)], True)
                    if wire > COMPACT_PAGE_BYTES:
                        _shrink_eval_optional([(item[0], minimal)], True, _render_compact, COMPACT_PAGE_BYTES)
                        wire = _render_compact([(item[0], minimal)], True)
                    if wire <= COMPACT_PAGE_BYTES:
                        visible_records = [(item[0], minimal)]
                        out["records_compacted"] = 1
                    else:
                        overflow = True
                cut = True
                break
            if overflow:
                rec0 = records[0][1] if records else {}
                return _overflow_eval(True, str(rec0.get("job_id") or rec0.get("id") or "") or None)
            if len(visible_records) < len(records):
                cut = True
            _attach_eval_diag(visible_records, cut)
            return out

        def _compact_card(card: dict[str, Any], level: int = 1) -> dict[str, Any]:
            c = dict(card)
            c.pop("rank_points_components", None)
            req = dict(c.get("requirements") or {}) if isinstance(c.get("requirements"), dict) else {}
            m = dict(c.get("match") or {}) if isinstance(c.get("match"), dict) else {}
            if level >= 1:
                c["gates"] = [
                    {k: g.get(k) for k in ("gate", "status", "reason", "source", "checked_at") if k in g}
                    for g in (c.get("gates") or []) if isinstance(g, dict)
                ]
                # Keep matrix details bounded in paged card responses; full matrix
                # remains available via include_matrix=True/details and SQLite cache.
                req["evidence_matrix"] = (req.get("evidence_matrix") or [])[:4]
                m["evidence_matrix"] = (m.get("evidence_matrix") or [])[:6]
                for list_key in ("matches", "missing", "compensable", "unknown_conditions", "matches_desirable"):
                    if isinstance(m.get(list_key), list):
                        m[list_key] = m[list_key][:3]
                if isinstance(req.get("categories"), dict):
                    req["categories"] = {k: (v[:3] if isinstance(v, list) else v) for k, v in req["categories"].items()}
            if level >= 2:
                for k in ("posted_by_reason", "salary_evidence", "location_reason", "travel_evidence"):
                    v = c.get(k)
                    if isinstance(v, str) and len(v) > 160:
                        c[k] = v[:160] + "…"
                req.pop("evidence_matrix", None)
                m["evidence_matrix"] = (m.get("evidence_matrix") or [])[:2]
                for k in ("compensable", "reason", "opportunity_factors", "confidence_factors"):
                    v = m.get(k)
                    if isinstance(v, list) and len(v) > 2:
                        m[k] = v[:2]
            if level >= 3:
                heavy = {
                    "match", "requirements", "gates", "verification",
                    "opportunity_factors", "opportunity_components",
                    "opportunity_factor_details", "opportunity_confidence_factors",
                    "salary_components", "rank_reasons",
                    "rank_points_components", "provenance", "practical_group_reason",
                    "description_excerpt",
                }
                small = {k: v for k, v in c.items() if k not in heavy}
                small["gates"] = c.get("gates") or []
                small["match"] = {
                    k: m.get(k) for k in (
                        "match_status", "candidate_match_exact", "potential_match", "confidence",
                        "confidence_reason", "matches", "missing", "unknown_conditions", "hard_block",
                        "hard_block_reasons", "semantic_used", "evidence_matrix",
                    ) if k in m
                }
                small["requirements"] = {
                    "status": req.get("status"), "reason": req.get("reason"),
                    "categories": req.get("categories"),
                    **{k: req.get(k) for k in ("met", "unmet") if k in req},
                }
                c = small
            if req:
                c["requirements"] = req
            if m:
                c["match"] = m
            return c

        eval_diag_full: dict[str, Any] = {
            "research_completion": snapshot.get("research_completion"),
            "owner_shortlist": snapshot.get("owner_shortlist") if include_details else None,
            "user_ranking": snapshot.get("user_ranking"),
            "practical_groups": snapshot.get("practical_groups") or {},
            "recommendations": snapshot.get("recommendations") or [],
            "priority_clarification": snapshot.get("priority_clarification") or [],
            "assessment_validation": snapshot.get("assessment_validation") or {},
            "rules": snapshot.get("rules") or {},
            "verdicts": snapshot.get("verdicts") or [],
            "truncated_job_ids": snapshot.get("truncated_job_ids") or [],
            "job_id_resolution": snapshot.get("job_id_resolution") or {},
            "constraints_split": snapshot.get("constraints_split") or {},
            "evaluated_job_ids": snapshot.get("evaluated_job_ids") or [],
        }
        if snapshot.get("search_id"):
            src_cov = snapshot.get("source_coverage") or []
            eval_diag_full["coverage_summary"] = snapshot.get("coverage_summary")
            eval_diag_full["source_coverage"] = src_cov if include_details else _compact_source_coverage(src_cov)
            eval_diag_full["unique_jobs_by_channel"] = snapshot.get("unique_jobs_by_channel")
        def _compact_recommendation(r: dict[str, Any]) -> dict[str, Any]:
            out_r: dict[str, Any] = {}
            keep = (
                "rank", "job_id", "title", "company", "employer", "location_text",
                "candidate_match", "candidate_match_exact", "potential_match", "match_status",
                "opportunity_value", "opportunity_confirmed", "opportunity_potential",
                "opportunity_confidence", "match_confidence", "match_category",
                "recommendation_tier", "recommended", "practical_group", "ranking_score",
                "category", "confidence", "chosen_cv", "cv_id", "reason", "ranking_reason",
                "matches", "key_confirmed_matches", "missing", "substantive_gaps",
                "compensable", "compensability", "unknown_conditions", "unknowns",
                "direct_url", "url", "salary", "salary_source", "semantic_used", "group",
            )
            for k in keep:
                if k not in r:
                    continue
                v = r.get(k)
                if isinstance(v, str) and len(v) > 140:
                    v = v[:139] + "…"
                elif isinstance(v, list):
                    v = v[:2]
                elif isinstance(v, dict):
                    v = {kk: vv for kk, vv in list(v.items())[:2]}
                out_r[k] = v
            return out_r

        eval_diag_compact: dict[str, Any] = {
            "owner_shortlist": _compact_owner_shortlist(snapshot.get("owner_shortlist") or {}) if include_details else None,
            "practical_groups": {
                k: [{"job_id": x.get("job_id"), "title": x.get("title"),
                     "candidate_match": x.get("candidate_match"),
                     "opportunity_confirmed": x.get("opportunity_confirmed"),
                     "opportunity_potential": x.get("opportunity_potential"),
                     "opportunity_confidence": x.get("opportunity_confidence"),
                     "practical_group": k, "reason": _clip_text(x.get("reason"), 120)}
                    for x in (v or [])[:8]]
                for k, v in (snapshot.get("practical_groups") or {}).items()
            },
            "recommendations": [
                _compact_recommendation(r)
                for r in (snapshot.get("recommendations") or [])[:10]
            ],
            "priority_clarification": (snapshot.get("priority_clarification") or [])[:10],
            "assessment_validation": snapshot.get("assessment_validation") or {},
            "rules": snapshot.get("rules") or {},
            "verdicts": (snapshot.get("verdicts") or [])[:20],
            "truncated_job_ids": (snapshot.get("truncated_job_ids") or [])[:20],
            "job_id_resolution": snapshot.get("job_id_resolution") or {},
            "constraints_split": snapshot.get("constraints_split") or {},
            "evaluated_job_ids": (snapshot.get("evaluated_job_ids") or [])[:30],
        }
        if snapshot.get("search_id"):
            eval_diag_compact["coverage_summary"] = snapshot.get("coverage_summary")
            eval_diag_compact["source_coverage"] = _lean_source_coverage(snapshot.get("source_coverage") or [])
            eval_diag_compact["unique_jobs_by_channel"] = snapshot.get("unique_jobs_by_channel")

        def _build(snapshot_id_val: str | None) -> dict[str, Any]:
            return {
                "search_id": snapshot.get("search_id"),
                "cv": snapshot.get("cv"),
                "constraints_used": snapshot.get("constraints_used") or {},
                "evaluated": snapshot.get("evaluated", total),
                "unique_evaluated": snapshot.get("unique_evaluated", snapshot.get("evaluated", total)),
                "requested": snapshot.get("requested"),
                "unique_requested": snapshot.get("unique_requested"),
                "duplicates_removed": snapshot.get("duplicates_removed", 0),
                "truncated_job_ids": [],
                "errors": (snapshot.get("errors") or [])[:10],
                "counts": snapshot.get("counts") or {},
                "total": total,
                "total_cards": total,
                "returned": 0,
                "offset": offset,
                "limit": page_limit,
                "has_more": False,
                "next_offset": None,
                "next_cursor": None,
                "truncated": False,
                "page_limited_by_budget": False,
                "compact": False,
                "evaluationRun": {"id": snapshot_id_val, "reused": bool(reused)},
                "groups": {"suitable_now": [], "needs_clarification": [], "excluded": []},
                "practical_groups": {},
                "practical_group_counts": snapshot.get("practical_group_counts") or {},
                "recommendations": [],
                "priority_clarification": [],
                "recommendation_counts": snapshot.get("recommendation_counts") or {},
                "job_id_resolution": snapshot.get("job_id_resolution") or {},
                "match_thresholds": snapshot.get("match_thresholds") or {},
                "assessment_validation": {},
                "verdicts": snapshot.get("verdicts") or [],
                "rules": {},
                "constraints_split": snapshot.get("constraints_split") or {},
                "details_available": True,
            }

        out = _build(snap_id)
        if snapshot.get("research_completion"):
            out["research_completion"] = snapshot["research_completion"]
        if snapshot.get("user_ranking"):
            out["user_ranking"] = snapshot["user_ranking"]

        def _render(visible: list[tuple[str, dict[str, Any]]], cut: bool) -> int:
            page_groups: dict[str, list[dict[str, Any]]] = {
                "suitable_now": [], "needs_clarification": [], "excluded": [],
            }
            for gname, card in visible:
                page_groups[gname].append(card)
            nxt = offset + len(visible) if offset + len(visible) < total else None
            if not visible and nxt == offset:
                nxt = None
            out["groups"] = page_groups
            out["returned"] = len(visible)
            out["has_more"] = nxt is not None
            out["next_offset"] = nxt
            out["next_cursor"] = (
                _encode_cursor({
                    "evaluation_id": snap_id, "offset": nxt, "compact": False,
                    **({"limit": page_limit} if page_limit is not None else {}),
                })
                if nxt is not None and snap_id else None
            )
            out["page_limited_by_budget"] = bool(cut)
            _, wire = _finish_budgeted(
                out,
                trimmed=bool(cut),
                omitted=["groups_after_page_budget"] if cut else None,
                details=True,
                page={"returned": len(visible), "total": total, "offset": offset, "hasMore": nxt is not None},
            )
            return wire

        def _shrink_eval_full(visible_now: list[tuple[str, dict[str, Any]]], cut_now: bool) -> None:
            while _wire_bytes(_compact_json(out)) > RESULT_BUDGET_BYTES:
                removed = False
                for key in (
                    "diagnostics_hint", "diagnostics_compacted", "diagnostics_omitted",
                    "truncated_job_ids", "evaluated_job_ids",
                    "unique_jobs_by_channel", "source_coverage", "coverage_summary",
                    "priority_clarification", "assessment_validation",
                    "rules", "recommendations", "owner_shortlist", "details_available",
                ):
                    if key in out:
                        out.pop(key, None)
                        removed = True
                        break
                if not removed:
                    break
                _render(visible_now, cut_now)

        def _attach_eval_full_diag(visible_now: list[tuple[str, dict[str, Any]]], cut_now: bool) -> None:
            omitted = False
            compacted: list[str] = []
            for key in (
                "recommendations", "priority_clarification", "practical_groups", "rules",
                "assessment_validation", "coverage_summary",
                "unique_jobs_by_channel", "source_coverage",
                "evaluated_job_ids", "truncated_job_ids",
                "owner_shortlist",
            ):
                val = eval_diag_full.get(key)
                if val in (None, {}, []):
                    continue
                out[key] = val
                if _render(visible_now, cut_now) <= RESULT_BUDGET_BYTES:
                    continue
                fb = eval_diag_compact.get(key)
                if fb not in (None, {}, []) and fb != val:
                    out[key] = fb
                    if _render(visible_now, cut_now) <= RESULT_BUDGET_BYTES:
                        compacted.append(key)
                        continue
                if key in (
                    "recommendations", "priority_clarification", "verdicts",
                    "evaluated_job_ids", "truncated_job_ids",
                ):
                    out[key] = []
                elif key == "owner_shortlist":
                    out[key] = {**(fb or {}), "top": (fb or {}).get("top", [])[:3]}
                elif key == "practical_groups":
                    out[key] = {}
                elif key == "assessment_validation":
                    out[key] = {}
                elif key == "rules":
                    out[key] = {}
                else:
                    out.pop(key, None)
                omitted = True
            if compacted:
                out["diagnostics_compacted"] = compacted
            if omitted:
                out["diagnostics_omitted"] = True
                out["diagnostics_hint"] = (
                    "Full evaluation diagnostics exceeded the response budget and were trimmed; "
                    "job cards are complete. Use include_details=true on a smaller page or "
                    "get_job/fetch_job_description for full detail."
                )
            _render(visible_now, cut_now)
            if _wire_bytes(_compact_json(out)) > RESULT_BUDGET_BYTES:
                _shrink_eval_full(visible_now, cut_now)

        if total == 0 or offset >= total:
            out["note"] = "no evaluation cards at this offset" if total else "no jobs evaluated"
            out["has_more"] = False
            out["next_offset"] = None
            out["next_cursor"] = None
            _attach_eval_full_diag([], False)
            return out

        visible: list[tuple[str, dict[str, Any]]] = []
        cut = False
        overflow = False
        for pair in flat[offset:]:
            trial = visible + [pair]
            wire = _render(trial, False)
            if wire <= _RESULT_TARGET_BYTES:
                visible = trial
                continue
            if not visible:
                card_compact = pair[1]
                wire2 = wire
                for level in (1, 2, 3):
                    card_compact = _compact_card(pair[1], level)
                    wire2 = _render([(pair[0], card_compact)], True)
                    if wire2 <= RESULT_BUDGET_BYTES:
                        break
                if wire2 > RESULT_BUDGET_BYTES:
                    _shrink_eval_full([(pair[0], card_compact)], True)
                    wire2 = _render([(pair[0], card_compact)], True)
                if wire2 <= RESULT_BUDGET_BYTES:
                    visible = [(pair[0], card_compact)]
                    out["records_compacted"] = 1
                else:
                    overflow = True
                cut = True
                break
            # Keep more records on a full page by compacting the already chosen
            # cards (v0.5.13 contract), while compatibility fields stay in level 3.
            compacted_ok = False
            for lvl in (1, 2, 3):
                trial_compact = [(g, _compact_card(c, lvl)) for g, c in trial]
                if _render(trial_compact, True) <= RESULT_BUDGET_BYTES:
                    visible = trial_compact
                    out["records_compacted"] = len(visible)
                    cut = True
                    compacted_ok = True
                    break
            if compacted_ok:
                continue
            cut = True
            break
        if overflow:
            rec0 = flat[offset][1] if offset < len(flat) else {}
            return _overflow_eval(False, str(rec0.get("job_id") or "") or None)
        if len(visible) < len(flat) - offset:
            cut = True
        final_wire = _render(visible, cut)
        for level in (2, 3):
            if final_wire <= RESULT_BUDGET_BYTES or not visible:
                break
            gname, card = visible[0]
            more = _compact_card(card, level)
            if more == card:
                continue
            visible = [(gname, more)]
            cut = True
            final_wire = _render(visible, cut)
        _attach_eval_full_diag(visible, cut)
        return out

    @mcp.tool()
    async def publish_job_report(
        action: Literal["prepare", "update", "publish", "get", "status"] = "prepare",
        search_ids: list[str] | None = None,
        searches: list[dict] | None = None,
        constraints: dict | None = None,
        top_n: int = 10,
        draft_id: str | None = None,
        report_id: str | None = None,
        title: str | None = None,
        area: str | None = None,
        is_demo: bool = False,
        new_revision: bool = False,
        allow_agencies: bool = False,
        updates: list[dict] | None = None,
        job_ids: list[str] | None = None,
        rank: int | None = None,
        include_descriptions: bool = False,
        include_matrix: bool = False,
        include_registry: bool = False,
        offset: int = 0,
        limit: int = 2,
    ) -> dict:
        """Prepare, enrich and publish one private Job Review PWA report (schema v1.0).

        STANDARD FINAL STEP of every ordinary job-search task (not diagnostics, a single
        evaluate_jobs check, an application check, or when the user said «не публиковать»):
        1) action="prepare" with the EXACT search_ids of all completed searches of this task
           and their evaluation context constraints (use searches=[{search_id, constraints}]
           only for different per-track contexts). Andy/Andrew profile defaults to mandatory
           direct_employer_only unless allow_agencies=true explicitly. The MCP fixes the draft,
           its unified order, coverage from every branch, exclusions from the initial top,
           boundary review and missing fields per job. If the same search set is already
           published it returns the existing confirmed link without a new search/POST.
        2) action="get" (draft_id, job_ids or rank, include_descriptions=true,
           include_matrix=true, paginate with offset/limit) for full cleaned advert text and
           the complete stored Evidence Matrix requirements reference. Read descriptions and
           matrix rows, resolve disputed conditions, then action="update" by job_id in batches:
           summary_ru (2–4 Russian sentences about what the person does, with what and the
           expected result; no requirements list, no CV bio), why_ru (1–2 concrete Russian
           reasons, no template percentages), check_ru (main open question/confirmed risk in
           Russian; start with «Сначала уточнить» when mandatory unknowns or a possible repeat
           application exist), requirements={coverage: complete|partial|unknown, required,
           preferred, unspecified} with EVERY employer requirement translated to Russian and
           split by wording (A/B/C/D categories do NOT decide mandatory status; keep numbers,
           qualifications, negations and alternatives such as «SQL или Python» as ONE item).
           Confirmed clarifications go as clarifications=[{field, value, source_ref}] with a
           real local source reference; company/agency/sector/salary/locations/work_mode/
           office_days may be clarified only with evidence. Never pass rank, CM, OV, job_id,
           external_report_id, server URL or auth — MCP computes them and rejects such input.
           Missing description/stub: keep honest null/partial, never invent duties, salary or
           requirements; such jobs do not become semantic finalists.
        3) action="publish" with draft_id (or search_ids): validates membership, full order,
           ranks, freshness (stale description/CV/profile evaluation is rebuilt before the
           initial publication while saved enrichment is preserved), schema v1 and 2 MiB/100-job
           limits locally, saves the exact request snapshot, then sends ONE HTTPS POST with
           certificate verification and no redirects using the configured publish key. Retries
           reuse the exact same body and external_report_id (bounded; honours Retry-After for
           429/5xx); 409 never auto-generates a new ID; 422 returns field paths. Success is
           reported ONLY after HTTP 201/200 response validation (UUID, https domain, /r/ path,
           job_count). Repeating publish returns the saved link; if an earlier attempt was
           ambiguous, the exact saved body is resent. On failure the report stays local with
           draft_id and a safe reason — never fabricate a URL or homepage link.
        4) Final chat answer after successful publish is short (2–4 lines): «Нашёл N вариантов
           для просмотра. Заявки не отправлял.» + ONE clickable link from the confirmed response
           + optional short coverage note. Do not print all cards in chat unless asked. For
           «объясни № 3» use action="get" with the saved report_id/draft_id and rank=3.
        """
        from . import job_report as job_report_mod

        return await job_report_mod.run_action(
            settings, _research_completion,
            action=action, search_ids=search_ids, searches=searches,
            constraints=constraints, top_n=top_n, draft_id=draft_id,
            report_id=report_id, title=title, area=area, is_demo=is_demo,
            new_revision=new_revision, allow_agencies=allow_agencies,
            updates=updates, job_ids=job_ids, rank=rank,
            include_descriptions=include_descriptions,
            include_matrix=include_matrix, include_registry=include_registry,
            offset=offset, limit=limit,
        )

    @mcp.tool()
    async def check_statement(
        text: str,
        kind: str = "personal_statement",
        word_limit: int | None = None,
        criteria: list[str] | None = None,
        other_text: str | None = None,
        forbidden_terms: list[str] | None = None,
        ai_score: float | None = None,
        ai_score_required: bool = False,
    ) -> dict:
        """Quality gate for STATEMENT-ASSESSED applications (Civil Service / DWP)."""
        forbidden = [t for t in (forbidden_terms or []) if t]
        applicant = settings.applicant or {}
        name = str(applicant.get("full_name") or "")
        name_tokens = [t for t in name.split() if len(t) >= 5]
        for value in (
            name, *name_tokens, applicant.get("email"),
            applicant.get("phone"), applicant.get("home_location"),
            applicant.get("home_postcode"), applicant.get("linkedin"),
        ):
            v = str(value or "").strip()
            if len(v) >= 3 and v not in forbidden:
                forbidden.append(v)
        review = statement_mod.review_statement(
            text, kind=kind, word_limit=word_limit, criteria=criteria,
            other_text=other_text, forbidden_terms=forbidden,
            ai_score=ai_score, ai_score_required=ai_score_required,
        )
        review["next_step"] = (
            "rewrite the flagged parts and re-run check_statement"
            if review["verdict"] != "pass" else "safe to paste into the form"
        )
        return review

    @mcp.tool()
    async def record_sift_feedback(
        application_id: str,
        technical_score: int | None = None,
        personal_statement_score: int | None = None,
        cv_score: int | None = None,
        threshold: int = 4,
        outcome: str | None = None,
        comments: str | None = None,
    ) -> dict:
        """Store a sift panel's scores on an application and turn them into lessons."""
        lessons = statement_mod.lessons_from_scores(
            technical=technical_score,
            personal_statement=personal_statement_score,
            cv=cv_score, threshold=threshold,
        )
        evidence = {
            "sift_feedback": {
                "technical_score": technical_score,
                "technical_band": statement_mod.band_name(technical_score),
                "personal_statement_score": personal_statement_score,
                "personal_statement_band": statement_mod.band_name(personal_statement_score),
                "cv_score": cv_score,
                "threshold": threshold,
                "outcome": outcome,
                "comments": comments,
            },
            "sift_lessons": lessons,
        }
        async with db.connect(settings.db_path) as conn:
            app = await db.get_application(conn, application_id)
            if app is None:
                return {"error": f"unknown application_id {application_id}"}
            note = app.get("notes") or ""
            note = (note + "\n\n" if note else "") + (
                f"SIFT FEEDBACK {outcome or ''}: technical={technical_score}, "
                f"personal_statement={personal_statement_score}, cv={cv_score}, "
                f"threshold={threshold}. {comments or ''}"
            ).strip()
            app = await db.update_application(
                conn, application_id,
                status="rejected" if (outcome or "").lower().startswith("reject") else None,
                notes=note, evidence=evidence,
            )
            await conn.commit()
        return {
            "ok": True, "application_id": application_id,
            "scores": evidence["sift_feedback"], "lessons": lessons,
        }

    @mcp.tool()
    async def make_cover_letter(text: str, name: str = "Cover_Letter") -> dict:
        """Write a cover letter as a DOCX file into `data/cover_letters/` (never
        polluting CV_collection/) and return its path."""
        from docx import Document

        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name)[:50] or "Cover_Letter"
        out_dir = settings.data_dir / "cover_letters"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{safe}.docx"

        def _build():
            doc = Document()
            first = True
            for ln in text.splitlines():
                if ln.strip() and first:
                    doc.add_heading(ln.strip(), level=0)
                    first = False
                elif ln.strip():
                    doc.add_paragraph(ln.strip())
            doc.save(str(out))
            while out.stat().st_size < 9_000:
                doc.add_paragraph("")
                doc.save(str(out))
            return out.stat().st_size

        size = await asyncio.to_thread(_build)
        return {
            "path": str(out), "size_bytes": size,
            "min_board_limit": 8192,
            "note": "saved outside CV_collection; upload with browser_upload as a supporting file",
        }

    # ---------------------------------------------------------- browser ----
    @mcp.tool()
    async def browser_login(url: str) -> dict:
        """Ensure signed in on a job board before applying."""
        account = settings.auth.get("google_account") if settings.auth.get("auto_google_signin", True) else None
        try:
            return await get_session(settings).login_flow(url, account)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_open(url: str, headless: bool | None = None,
                           extract: Literal["jobs", "job"] | None = None,
                           include_snapshot: bool = False,
                           captcha_verified: bool = False) -> dict:
        """Open a URL in the persistent browser.

        Default returns a compact <=3 KB summary (URL, title, HTTP status,
        visible input/button/validation-error counts, and the extraction result
        when extract is requested). Pass include_snapshot=true for the full
        numbered DOM/accessibility snapshot + page text. extract="jobs"/"job"
        extracts structured job cards/detail without browser_eval.
        captcha_verified=true must be used ONLY once after the main agent
        completed the native Edge computer-use verification (max 10 attempts):
        it clears the active challenge block and reopens the persistent
        Work Researcher profile to confirm the real page and continue."""
        try:
            return await get_session(settings).open(
                url, headless, extract=extract, include_snapshot=include_snapshot,
                captcha_verified=captcha_verified,
            )
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "Transient navigation failure on paced source" in msg:
                return {
                    "ok": False, "action": "open", "code": "network_error",
                    "error": msg[:800],
                    "retryable": True,
                    "next_action": (
                        "None of the paced network retries succeeded. Record this source "
                        "status='error' (not blocked/challenge_required), do not reopen in a "
                        "burst, and continue with the browser fallback/original-source link."
                    ),
                }
            if "native Edge verification window" in msg:
                return {
                    "ok": False, "action": "open", "code": "native_edge_still_open",
                    "error": msg[:800], "retryable": True,
                    "next_action": (
                        "Close the native Edge verification window gracefully using "
                        "native_edge.close_hint (CloseMainWindow) or its Close (X) button, wait until "
                        "the Edge window/process exits, then call browser_open(url, captcha_verified=true) "
                        "again; do not force-kill Edge because that may lose the Cloudflare clearance cookie."
                    ),
                }
            return {
                "ok": False, "action": "open", "code": "navigation_failed",
                "error": msg[:800],
            }

    @mcp.tool()
    async def browser_snapshot(
        focus: str | None = None,
        filter_text: str | None = None,
        text_chars: int = 800,
        modal_only: bool = False,
        extract: Literal["jobs", "job"] | None = None,
        evidence_ref: str | None = None,
    ) -> dict:
        """Look at the page: numbered elements + text; extract="jobs" adds
        structured job cards; extract="job" returns one job detail (title,
        employer, location, salary, description, requirements, apply_url,
        source_job_id) in the same pass; elements/text remain as fallback.
        Pass evidence_ref from a compact action response to retrieve its full
        persisted evidence (snapshot, upload/confirmation details)."""
        try:
            if evidence_ref:
                return await get_session(settings).get_evidence(evidence_ref)
            if extract in ("jobs", "job"):
                return await get_session(settings).snapshot(
                    focus, filter_text, text_chars, modal_only, extract=extract,
                )
            return await get_session(settings).snapshot(focus, filter_text, text_chars, modal_only)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_inspect_form(
        limit: int = 60,
        offset: int = 0,
        include_options: bool = True,
        frame_url: str | None = None,
        shadow_host: str | None = None,
        field_ref: str | None = None,
        since_state_token: str | None = None,
    ) -> dict:
        """Inspect form controls in ONE browser round-trip across light DOM,
        nested open Shadow DOM and accessible iframes.

        Returns compact structured JSON (<=8 KB, paginated via limit/offset with
        explicit controls_total/controls_truncated/next_offset) for text/email/
        tel/number inputs, textareas, native selects, custom comboboxes, radios,
        checkboxes, file inputs/dropzones, inline validation errors and submit/
        next/primary buttons. Each control has label, type, name/id/data-test,
        required, current value/checked state, disabled, validation error and a
        frame/shadow-aware actionable locator (`ref` for browser_set/click/upload,
        plus stable selector/shadow_path/frame id). Options include label, value,
        disabled and selected state; option/control truncation is explicit.

        Supports dynamic/dependent fields: call again after changes and pass
        `since_state_token` from the previous response to detect stale state.
        Use frame_url, shadow_host, field_ref and offset/limit for bounded
        targeted reinspection. Inaccessible frames and suspected closed shadow
        roots are reported explicitly. Hidden inputs and password/token/secret
        values are never exposed."""
        try:
            payload = await get_session(settings).inspect_form(
                limit=limit, offset=offset, include_options=include_options,
                frame_url=frame_url, shadow_host=shadow_host, field_ref=field_ref,
                since_state_token=since_state_token,
            )
            # Emit compact JSON text so the <=8 KB budget is measured on the
            # actual MCP wire payload rather than pretty-printed indentation.
            return CallToolResult(content=[TextContent(type="text", text=_compact_json(payload))])
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False, "action": "inspect_form", "code": "inspect_form_failed",
                "error": str(exc)[:800],
            }

    @mcp.tool()
    async def browser_extract_cards(
        limit: int = 25,
        offset: int = 0,
        keyword_filter: str | None = None,
        search_id: str | None = None,
    ) -> dict:
        """Extract deduplicated job listing cards + next-page control in ONE call.

        Traverses light DOM and nested open shadowRoot containers (and accessible
        iframes). Each card has title, company, location, absolute canonical href,
        short snippet, posted date if present, salary {raw, currency, period} when
        explicitly advertised, source_job_id / requisition_id, work_mode
        (remote|hybrid|onsite|offshore), contract_type, source and frame path.
        Missing values stay null. Deduplication uses only strong identifiers or
        exact canonical links; cross-source identity resolution stays in the
        normal MCP dedup pipeline. Returns `pagination` (next_url and/or clickable
        next ref) and obeys limit/offset and a deterministic <=6 KB compact budget;
        truncated pages expose has_more/next_offset/truncated_by_budget.

        Every actually read page is also persisted as a compact metadata-only
        `page_cards` snapshot (no HTML). Pass search_id to link the page to the
        current search immediately; otherwise the snapshot is linked when a card
        from that page is later imported with search_id."""
        try:
            payload = await get_session(settings).extract_cards(
                limit=limit, offset=offset, keyword_filter=keyword_filter,
            )
            capture = await _capture_browser_page_cards(
                payload,
                method="browser_extract_cards",
                search_id=search_id,
                page_url=payload.get("url") if isinstance(payload, dict) else None,
                page_offset=offset,
                allow_empty=True,
            )
            if isinstance(payload, dict) and search_id and capture:
                trial = dict(payload)
                trial["page_capture_id"] = capture["snapshot_id"]
                if len(_compact_json(trial).encode("utf-8")) <= 5900:
                    payload = trial
            return CallToolResult(content=[TextContent(type="text", text=_compact_json(payload))])
        except Exception as exc:  # noqa: BLE001
            await _capture_browser_page_cards(
                {"ok": False, "status": "error", "error": str(exc)[:500]},
                method="browser_extract_cards",
                search_id=search_id,
                page_offset=offset,
                status="error",
                reason=str(exc)[:300],
                cards=[],
                allow_empty=False,
            )
            return {
                "ok": False, "action": "extract_cards", "code": "extract_cards_failed",
                "error": str(exc)[:800],
            }

    @mcp.tool()
    async def browser_form(employer: str | None = None,
                           job_source: str | None = None,
                           autofill: bool = False,
                           fill_values: dict | None = None,
                           remember_answers: bool = False) -> dict:
        """The dominant form with human labels per field + submit buttons.

        When the active candidate has a local permanent profile, also returns
        ``profile_suggestions`` (semantic match per field with value/option or
        ``ask_user``/``unknown``) and ``profile_questions`` for truly unknown
        required fields. Pass the vacancy employer/job_source so employer-specific
        answers and the job-board source are matched; never copy a consent from
        one employer to another.

        autofill=true fills ALL mapped independent fields in ONE browser call
        (verified values returned in ``autofill.results``/``fields_after``) and
        leaves only ask_user/unknown/cv_upload/dynamic fields in
        ``profile_suggestions_remaining``. fill_values={n_or_label: value}
        overrides/adds specific fields. Set remember_answers=true ONLY when
        fill_values contains answers the user just confirmed for previously
        unresolved (ask_user/unknown) questions: the MCP fills them and saves
        each confirmed answer to the local candidate profile's learned_answers
        so identical future questions resolve automatically. Never set it for
        invented values, already-resolved profile facts, file uploads, or
        employer-specific answers without passing employer. Does not submit."""
        try:
            session = get_session(settings)
            data = await session.form()
            profile = profile_mod.load_profile(settings)
            profile_loaded = bool(profile.get("exists") and not profile_mod._is_profile_empty(profile))
            suggestions: list[dict[str, Any]] = []
            questions: list[str] = []
            if profile_loaded:
                suggestions, questions = profile_mod.resolve_form_fields(
                    data.get("fields") or [], profile, settings=settings,
                    employer=employer, job_source=job_source,
                )
                data["profile_loaded"] = True
                data["profile_suggestions"] = suggestions
                data["profile_questions"] = questions
            else:
                data["profile_loaded"] = False
            if not autofill and not fill_values:
                return data

            fields_by_n = {f.get("n"): f for f in (data.get("fields") or [])}
            assignments: dict[Any, dict[str, Any]] = {}
            user_assignments: dict[Any, dict[str, Any]] = {}
            for sg in suggestions:
                if sg.get("status") == "resolved" and sg.get("value") is not None:
                    assignments[sg.get("n")] = {
                        "n": sg.get("n"), "value": sg.get("value"),
                        "field": sg.get("field"), "label": sg.get("label"),
                    }
            for key, value in (fill_values or {}).items():
                target = None
                if isinstance(key, int):
                    target = key if key in fields_by_n else None
                elif str(key).isdigit() and int(key) in fields_by_n:
                    target = int(key)
                else:
                    key_low = str(key).strip().lower()
                    for f in data.get("fields") or []:
                        if key_low and (
                            key_low == str(f.get("label") or "").strip().lower()
                            or key_low == str(f.get("name") or "").strip().lower()
                            or key_low in str(f.get("label") or "").lower()
                        ):
                            target = f.get("n")
                            break
                if target is not None:
                    item = {
                        "n": target, "value": value,
                        "field": (fields_by_n.get(target) or {}).get("name"),
                        "label": (fields_by_n.get(target) or {}).get("label"),
                    }
                    assignments[target] = item
                    user_assignments[target] = item
            result = await session.fill_many(list(assignments.values()))
            learned_summary: dict[str, Any] | None = None
            if remember_answers:
                if profile_loaded:
                    unresolved_ns = {
                        sg.get("n") for sg in suggestions
                        if sg.get("status") in ("ask_user", "unknown")
                    }
                    unresolved_fields = {
                        sg.get("n"): sg.get("field")
                        for sg in suggestions
                        if sg.get("status") in ("ask_user", "unknown") and sg.get("field")
                    }
                else:
                    unresolved_ns = {
                        f.get("n") for f in (data.get("fields") or [])
                        if str(f.get("type") or f.get("tag") or "").lower()
                        not in ("file", "hidden", "submit", "button", "password")
                    }
                    unresolved_fields = {}
                result_by_n = {r.get("n"): r for r in (result.get("results") or [])}
                learn_items: list[dict[str, Any]] = []
                for n, item in user_assignments.items():
                    r = result_by_n.get(n)
                    if not r or r.get("status") != "filled":
                        continue
                    val = r.get("value")
                    if isinstance(val, list):
                        val = val[0] if len(val) == 1 else ", ".join(str(x) for x in val)
                    if val is None:
                        val = item.get("value")
                    learn_items.append({"n": n, "value": val, "label": item.get("label")})
                learned_summary = profile_mod.learn_form_answers(
                    settings, data.get("fields") or [], learn_items,
                    employer=employer, source="user-confirmed", only_ns=unresolved_ns,
                    canonical_fields=unresolved_fields,
                )
                if not fill_values:
                    learned_summary["reason"] = "fill_values is required to learn answers"
                if learned_summary.get("saved_count"):
                    updated_profile = profile_mod.load_profile(settings)
                    _, questions = profile_mod.resolve_form_fields(
                        result.get("fields_after") or [], updated_profile,
                        settings=settings, employer=employer, job_source=job_source,
                    )
            remaining = [
                sg for sg in suggestions
                if sg.get("status") not in ("resolved",) or sg.get("n") not in assignments
            ]
            next_action = (
                "Verify filled values in autofill.results/fields_after; handle remaining "
                "ask_user/unknown/cv_upload fields separately (browser_upload for CV; ask "
                "the user for ask_user answers), then submit/next with browser_click."
            )
            if learned_summary and learned_summary.get("saved_count"):
                next_action += (
                    f" Saved {learned_summary['saved_count']} user-confirmed answer(s) to the "
                    "local profile; identical future questions resolve automatically."
                )
            response = {
                "url": data.get("url"),
                "profile_loaded": profile_loaded,
                "autofill": {
                    "requested": len(assignments),
                    "filled": result.get("filled"),
                    "verified": result.get("verified"),
                    "skipped": result.get("skipped"),
                    "failed": result.get("failed"),
                    "results": result.get("results") or [],
                },
                "fields_after": result.get("fields_after") or [],
                "submit_buttons": result.get("submit_buttons") or data.get("submit_buttons") or [],
                "profile_questions": questions,
                "profile_suggestions_remaining": remaining,
                "next_action": next_action,
            }
            if remember_answers:
                response["learned_answers"] = learned_summary
            return response
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_click(n: int | str, timeout_ms: int | None = None,
                            include_snapshot: bool = False) -> dict:
        """Click element #n (or a CSS selector string) -> compact summary by default
        (URL/title/counts, action outcome, validation errors, submission confirmation
        evidence when explicit). Never treats a click alone as successful submission.
        Pass include_snapshot=true for the fresh numbered snapshot + page text."""
        try:
            return await get_session(settings).click(n, timeout_ms, include_snapshot=include_snapshot)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "Transient navigation failure on paced source" in msg or "chrome-error://" in msg:
                return {
                    "ok": False, "action": "click", "code": "network_error",
                    "error": msg[:800], "retryable": True,
                    "next_action": (
                        "None of the paced network retries succeeded. Record this source "
                        "status='error' (not blocked/challenge_required), preserve already "
                        "fetched findings, do not reopen in a burst, and continue with the "
                        "direct/original-source fallback."
                    ),
                }
            return {"ok": False, "action": "click", "error": msg[:800]}

    @mcp.tool()
    async def browser_set(n: int | str, value: str | list[str] | bool,
                          include_snapshot: bool = False) -> dict:
        """Set element #n (or CSS selector string) for input/select/checkbox/radio:
        compact summary by default; pass include_snapshot=true for the fresh
        numbered snapshot."""
        try:
            return await get_session(settings).set(n, value, include_snapshot=include_snapshot)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "action": "set", "error": str(exc)[:800]}

    @mcp.tool()
    async def browser_type(n: int, text: str, submit: bool = False) -> dict:
        """Type into #n key-by-key -> fresh snapshot."""
        try:
            return await get_session(settings).type_text(n, text, submit)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_upload(n: int | str, file_path: str,
                             include_snapshot: bool = False) -> dict:
        """Attach ONE concrete allowed file to upload control #n (or element/frame ref).

        Default returns a compact summary with the full `upload` verification
        object {confirmed, status, filename, document_filename, evidence,
        message, ...}; never confirms from a filename/old preview alone. Pass
        include_snapshot=true for the fresh numbered snapshot + page text.
        Refuses directories, unsupported/empty/too-large files and files outside
        cv_dir/data_dir; failures preserve diagnosable error + next_action."""
        from pathlib import Path as _Path

        if (settings.cv_sync or {}).get("enabled") and _Path(file_path).name in {
            d["filename"] for d in cv_sync_mod.configured_documents(settings)
        }:
            # Uploading a canonical CV is an application-stage boundary: verify
            # the local copy is current before attaching it.
            await _auto_sync_cvs("browser_upload")
            async with db.connect(settings.db_path) as uconn:
                ok_up, err_up = await cv_sync_mod.validate_cv_upload(settings, uconn, file_path)
            if not ok_up:
                return {
                    "ok": False,
                    "action": "upload",
                    "error": err_up,
                    "code": "cv_not_verified",
                    "next_action": "call sync_cvs() when Google Drive is reachable, then retry the upload once",
                }
        try:
            return await get_session(settings).upload(
                n, file_path, include_snapshot=include_snapshot,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "action": "upload",
                "error": str(exc)[:800],
                "code": "upload_failed",
                "next_action": (
                    "take a fresh snapshot (the DOM/tab/frame may have changed), target the exact "
                    "input[type=file] ref with ONE allowed file from cv_dir/data_dir, retry once; "
                    "if the site needs a native chooser/CAPTCHA/manual step, stop and ask the user"
                ),
            }

    @mcp.tool()
    async def browser_press(key: str) -> dict:
        """Press a page-level key (Enter, Tab, Escape) -> fresh snapshot."""
        try:
            return await get_session(settings).press(key)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_wait(
        seconds: float | None = None,
        text: str | None = None,
        text_gone: str | None = None,
        selector: str | None = None,
        url_contains: str | None = None,
        state: str = "visible",
        timeout_ms: int = 10000,
    ) -> dict:
        """Targeted state wait (text/text_gone/selector/url_contains) -> fresh snapshot.

        Prefer a state wait over arbitrary seconds; never poll in a loop from the agent."""
        try:
            return await get_session(settings).wait(
                seconds, text, text_gone, selector=selector,
                url_contains=url_contains, state=state, timeout_ms=timeout_ms,
            )
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc), "code": "wait_timeout"}

    @mcp.tool()
    async def browser_screenshot(name: str | None = None, full_page: bool = False) -> dict:
        """Save a PNG to data/screenshots."""
        try:
            return await get_session(settings).screenshot(name, full_page)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_eval(js: str, search_id: str | None = None) -> dict:
        """Evaluate JS on the page. Call this tool directly with {"js": "..."} and return compact JSON-serializable values; prefer browser_snapshot(extract="job"|"jobs") and browser_form for structured extraction/filling.

        If the result contains a list/map of job cards (title + href/url/ID,
        including inside jobs/cards/results/items), the compact unique card list
        is also persisted as a page capture linked to search_id when supplied.
        """
        try:
            result = await get_session(settings).evaluate(js)
            try:
                from . import findings as fm
                cards = fm.extract_card_lists_from_eval(
                    (result or {}).get("result") if isinstance(result, dict) else result
                ) if isinstance(result, dict) else []
                if cards:
                    await _capture_browser_page_cards(
                        result,
                        method="browser_eval",
                        search_id=search_id,
                        cards=cards,
                        page_url=(result.get("page_url") if isinstance(result, dict) else None),
                        allow_empty=False,
                    )
            except Exception as exc:  # noqa: BLE001 - persistence never hides eval result
                logger.warning("browser_eval card capture failed: %s", str(exc)[:160])
            return result
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_tabs(action: str = "list", index: int | None = None) -> dict:
        """Tabs: list / select / close."""
        try:
            return await get_session(settings).tabs(action, index)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_close() -> dict:
        """Close the browser (the login profile persists on disk)."""
        return await get_session(settings).close()


async def run_stdio(settings: Settings | None = None) -> None:
    mcp, _ = create_server(settings)
    await mcp.run_stdio_async()
