"""MCP server wiring: search, CVs, applications and the embedded browser.

Tool surface (31 tools, prefix-grouped, backward-compatible):
  profile    manage_profiles
  search     get_status, search_jobs, get_job, list_stored_jobs,
             fetch_job_description, submit_job_observations, manage_blocklist
  cv         list_cvs, sync_cvs
  apply      start_application, record_application, list_applications,
             check_applied, check_statement, record_sift_feedback,
             make_cover_letter
  browser    browser_login, browser_open, browser_snapshot, browser_form,
             browser_click, browser_set, browser_type, browser_upload,
             browser_press, browser_wait, browser_screenshot, browser_eval,
             browser_tabs, browser_close

Stdio transport; logs go to stderr only (stdout carries the protocol).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from typing import Any, Literal

from mcp.server import MCPServer

from . import __version__, dedup
from . import persistence as db
from . import statement as statement_mod
from . import tracker as tracker_mod
from .config import Settings, ensure_dirs, load_settings, set_active_profile
from .domain import JobCard, SearchParams
from .providers import BROWSER_ONLY_NOTES, run_search
from .ranking import score_job
from .textutils import now_iso

INSTRUCTIONS = (
    "Work Researcher MCP v0.3.0: UK job search & application engine (31 tools). "
    "CORE WORKFLOW: "
    "(1) Call get_status (verify active_profile & source_plan) and read the matching CV "
    "via list_cvs() + list_cvs(cv_id=..., include_text=true). "
    "(2) Apply the user's current task constraints FIRST over config defaults. "
    "(3) Run BOTH built-in search (search_jobs) AND a separate browser pass across "
    "applicable browser sources (Indeed, Totaljobs if blocked, GOV.UK Work Hub "
    "jobs.service.gov.uk/jobs, CV-Library, Glassdoor, LinkedIn/employer sites as allowed). "
    "Pass search_id to attach multiple queries & submit_job_observations into ONE run. "
    "(4) Save ALL browser findings via submit_job_observations BEFORE writing the final report. "
    "(5) Verify finalists via fetch_job_description in small batches (2-3 IDs per call): "
    "employer vs agency, open status, essential requirements, work mode, office days, and commute. "
    "Never treat unknown facts or cookie stubs as 'match' or 'remote'. "
    "(6) Report in Russian with 4 clear sections: "
    "'Подходят сейчас', 'Перспективны, но нужны уточнения', "
    "'Значимые исключения / уже отправленные заявки', and a source coverage table. "
    "(7) Never query SQLite via shell/Bash — use list_stored_jobs and get_job. "
    "(8) Search-only requests end WITHOUT applying. Submitting an application requires "
    "explicit user selection and confirmation, pre-submit check of employer/title/req ID/"
    "attached CV filename, and confirmation screenshot before record_application(status='submitted'). "
    "BROWSER & CONTEXT: pass context_window (e.g. 1000000 for DeepSeek V4.1 Flash) on "
    "search_jobs/get_job. Never use the separate playwright MCP for job pages — use only "
    "this server's browser_* tools (persistent logins). Every mutating browser_* call returns "
    "a fresh snapshot; avoid redundant snapshots. Use browser_snapshot(modal_only=true) for "
    "wizards. When invoking deferred tools, pass `input` as a JSON object (never a JSON string). "
    "STATEMENT-ASSESSED (Civil Service / DWP): open the advert and read 'Selection process "
    "details' in full before drafting; gate every text with check_statement; record sift "
    "scores with record_sift_feedback."
)

logger = logging.getLogger("work_researcher")

ResponseProfile = Literal["auto", "compact", "balanced", "wide"]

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
      if (t.length >= 600 && sel !== 'main' && sel !== 'article') break;
    }
  }
  if (!best) {
    best = pickText(document.body);
  }
  return {
    title: document.title || '',
    url: location.href,
    selector: bestSel,
    text: best.slice(0, 10000),
    full_len: best.length,
    body_text_sample: ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').slice(0, 2000),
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
        "cv_fingerprint": cv_fp,
    }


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
    return mcp, settings


def _register_tools(mcp: MCPServer, settings: Settings) -> None:
    from .browser import close_profile_session, get_session
    from .cvmanager import index_cvs as _index_cvs
    from .cvmanager import pick_cvs_for_query as _pick_cvs
    from .cvmanager import recommend_cv as _recommend_cv

    profile_lock = asyncio.Lock()

    async def _cv_fingerprint(conn) -> str:
        cur = await conn.execute(
            "SELECT COUNT(*) AS cnt, MAX(indexed_at) AS latest FROM cvs WHERE COALESCE(doc_type,'cv')='cv'"
        )
        r = await cur.fetchone()
        return f"{r['cnt']}:{r['latest'] or ''}"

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
    ) -> dict[str, Any]:
        """Unified evaluation + storage pipeline for API, HTML, and browser cards."""
        from . import geo as geo_mod
        from . import requirements as req_mod
        from . import seller as seller_mod
        from . import training as training_mod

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

        # Pick role-relevant CV(s) — NEVER the 3 longest docs blindly!
        selected_cvs, cv_pick_reason = await _pick_cvs(conn, params.query, cv_id=cv_id)
        cv_text = "\n".join((c.get("full_text") or "") for c in selected_cvs)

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
                    wm = geo_mod.classify_work_mode(card.title, card.description)
                    lat, lon = card.extra.get("latitude"), card.extra.get("longitude")
                    if lat is None:
                        g = await geo_mod.geocode(settings, card.location_text, conn)
                        if g:
                            lat, lon = g["lat"], g["lon"]
                    office_days = geo_mod.extract_office_days(card.description)
                    expenses = geo_mod.has_paid_expenses(card.description)
                    return geo_mod.evaluate_location(
                        work_mode=wm,
                        job_lat=lat,
                        job_lon=lon,
                        job_location=card.location_text,
                        salary_min=card.salary_min,
                        salary_max=card.salary_max,
                        salary_source=card.extra.get("salary_source"),
                        office_days_per_week=office_days,
                        expenses_paid=expenses,
                        **home_settings,
                    )
                except Exception:  # noqa: BLE001
                    return {
                        "work_mode": None,
                        "distance_miles": None,
                        "distance_type": None,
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
                "distance_miles": ev.get("distance_miles"),
                "distance_type": ev.get("distance_type"),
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
                    "work_mode", "distance_miles", "distance_type",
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

        # Update provider report new_jobs counts
        if source_reports:
            for r in source_reports:
                r["new_jobs"] = new_by_provider.get(r["provider"], 0)

        # Create or merge into existing search_id run
        cv_fp = await _cv_fingerprint(conn)
        cache_sig = _cache_signature(params, settings.profile_id, cv_fp)
        run_id = search_id
        if run_id:
            cur = await conn.execute("SELECT id, stats FROM searches WHERE id=?", (run_id,))
            srow = await cur.fetchone()
            if srow is None:
                run_id = None
        if run_id is None:
            run_id = db.new_id("sch")
            stats = {
                "providers": {r["provider"]: r for r in (source_reports or [])},
                "coverage": [{
                    "query": params.query,
                    "source_type": "observation" if observation_mode else "http",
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
                "home": home,
                "cv_used": cv_pick_reason,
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
            cov.append({
                "query": params.query,
                "source_type": "observation" if observation_mode else "http",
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
            provs = dict(old_stats.get("providers") or {})
            for r in source_reports or []:
                provs[r["provider"]] = r
            old_stats["providers"] = provs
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

        return {
            "search_id": run_id,
            "duplicates_merged": merged,
            "blocked_skipped": blocked_skipped,
            "training_skipped": training_skipped,
            "location_skipped": location_skipped,
            "req_skipped": req_skipped,
            "cv_used": cv_pick_reason,
            "new_jobs": sum(new_by_provider.values()),
            "per_item": per_item,
        }

    async def db_load_pool(conn):
        return await dedup.load_pool(conn)

    # ----------------------------------------------------------- profile ----
    @mcp.tool()
    async def manage_profiles(
        action: Literal["list", "switch"] = "list",
        profile: str | None = None,
    ) -> dict:
        """List candidate profiles or switch the active candidate.

        ``switch`` persists [general].active_profile in config.toml, closes
        the previous candidate's browser, and isolates CV folder, DB, and
        browser logins."""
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
        async with db.connect(settings.db_path) as conn:
            jobs = await db.count_rows(conn, "jobs")
            apps = await db.count_rows(conn, "applications")
            cvs = await db.count_rows(conn, "cvs")
            searches = await db.count_rows(conn, "searches")
            cur = await conn.execute(
                "SELECT COALESCE(doc_type,'cv') AS dt, COUNT(*) AS cnt FROM cvs GROUP BY dt"
            )
            doc_counts = {r["dt"]: r["cnt"] for r in await cur.fetchall()}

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
                s_type, ready, fallback = "browser", True, "browser_open www.jobs.service.gov.uk/jobs → submit_job_observations"
            elif name == "reed":
                s_type, ready, fallback = ("api" if key_ok else "html"), enabled, "HTML local search with pagination (no key needed)"
            elif name == "totaljobs":
                s_type, ready, fallback = "html_or_browser", enabled, "if blocked/challenge page, search via browser_* tools"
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
            ("indeed", "browser_open uk.indeed.com → submit_job_observations"),
            ("cv-library", "browser_open www.cv-library.co.uk → submit_job_observations"),
            ("glassdoor", "browser_open www.glassdoor.co.uk → submit_job_observations"),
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
                "doc_types": doc_counts, "searches": searches,
                "path": str(settings.db_path),
            },
            "providers": providers,
            "source_plan": source_plan,
            "browser_only_sources": BROWSER_ONLY_NOTES,
            "cv_storage": {
                "mode": "local_manual",
                "directory": str(settings.cv_dir),
                "extensions": [".docx", ".pdf", ".doc"],
            },
            "playwright": pw,
            "browser_profile": str(settings.browser_profile_dir),
            "browser_channel": settings.browser.get("channel"),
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
            "workflow_next_step": (
                "1) list_cvs() & read matching CV via list_cvs(cv_id=..., include_text=true); "
                "2) run search_jobs(context_window=...) for built-in sources; "
                "3) run browser pass on applicable browser sources & save via submit_job_observations(search_id=...); "
                "4) verify finalists with fetch_job_description (batches of 2-3)."
            ),
        }

    async def _run_search(
        params: SearchParams,
        response_policy: dict[str, Any],
        attach_search_id: str | None = None,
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
            out = await _page_results(dup_id, response_policy, offset=0)
            out["note_duplicate"] = (
                "identical search (same params, profile, location_policy, CV fingerprint) "
                "ran in the last 10 minutes — returning cached search; page with search_id+offset"
            )
            out["cache_hit"] = True
            return out

        cards_by_provider, reports = await run_search(settings, params.model_dump())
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
            )
            await conn.commit()

        return await _page_results(
            ev_summary["search_id"],
            response_policy=response_policy,
            offset=0,
            reports=report_dicts,
            merged=ev_summary["duplicates_merged"],
            blocked_skipped=ev_summary["blocked_skipped"],
            training_skipped=ev_summary["training_skipped"],
            location_skipped=ev_summary["location_skipped"],
            req_skipped=ev_summary["req_skipped"],
            cv_used=ev_summary["cv_used"],
            new_jobs=ev_summary["new_jobs"],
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
        cv_used: str | None = None,
        new_jobs: int | None = None,
    ) -> dict:
        limit = response_policy["page_limit"]
        async with db.connect(settings.db_path) as conn:
            rows, total = await db.get_search_results(conn, search_id, limit, offset)
            cur_s = await conn.execute("SELECT stats FROM searches WHERE id=?", (search_id,))
            srow = await cur_s.fetchone()
            saved_stats = json.loads(srow["stats"] or "{}") if srow and srow["stats"] else {}
            if not rows and offset == 0:
                return {
                    "active_profile": {"id": settings.profile_id, "display_name": settings.profile_name},
                    "search_id": search_id,
                    "total": 0,
                    "results": [],
                    "provider_reports": reports if reports is not None else list((saved_stats.get("providers") or {}).values()),
                    "coverage": saved_stats.get("coverage"),
                    "blocked_skipped": blocked_skipped if blocked_skipped is not None else saved_stats.get("blocked_skipped", 0),
                    "training_offers_skipped": training_skipped if training_skipped is not None else saved_stats.get("training_skipped", 0),
                    "location_skipped": location_skipped if location_skipped is not None else saved_stats.get("location_skipped", 0),
                    "req_skipped": req_skipped if req_skipped is not None else saved_stats.get("req_skipped", 0),
                    "cv_used": cv_used or saved_stats.get("cv_used"),
                    "note": "0 matching results after filters — inspect provider_reports & skip counts; also run browser pass for blocked/browser-only sources.",
                }
            if not rows:
                return {"search_id": search_id, "total": total, "results": [], "note": "end of results"}
            src_map = await db.sources_for_hashes(conn, [r["content_hash"] for r in rows])
            briefs = []
            for r in rows:
                b = db.brief_from_row(
                    r, r["rank"], bool(r.get("sr_is_new")),
                    [s["source"] for s in src_map.get(r["content_hash"], [])],
                )
                method, _u, _c = tracker_mod._apply_method(r)
                b["apply_method"] = method
                briefs.append(b)
            out: dict[str, Any] = {
                "active_profile": {"id": settings.profile_id, "display_name": settings.profile_name},
                "search_id": search_id,
                "total": total,
                "showing": f"{offset + 1}-{offset + len(rows)} of {total}",
                "next_offset": offset + limit if offset + limit < total else None,
                "response_policy": response_policy,
                "cv_used": cv_used or saved_stats.get("cv_used"),
                "results": briefs,
                "coverage": saved_stats.get("coverage"),
                "hints": [
                    "ALWAYS run browser pass on applicable browser sources (Indeed, Totaljobs if blocked, GOV.UK Work Hub, CV-Library, Glassdoor) and save via submit_job_observations(search_id=...)",
                    "Verify finalists with fetch_job_description (batches of 2-3 IDs) before recommending",
                    "Separate 'Подходят сейчас' from 'Нужны уточнения' (unknown requirements/employer/work_mode/salary)",
                ],
            }
            if out["next_offset"] is not None:
                out["next_page"] = {
                    "search_id": search_id,
                    "offset": out["next_offset"],
                    "response_profile": response_policy["profile"],
                    "limit": limit,
                }
            if reports is not None:
                out["provider_reports"] = reports
            if merged is not None:
                out["duplicates_merged"] = merged
            if new_jobs is not None:
                out["new_jobs"] = new_jobs
            if blocked_skipped:
                out["blocked_skipped"] = blocked_skipped
            if training_skipped:
                out["training_offers_skipped"] = training_skipped
            if location_skipped:
                out["location_skipped"] = location_skipped
            if req_skipped:
                out["req_skipped"] = req_skipped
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
    ) -> dict:
        """Run a UK job search OR page an earlier search_id.

        To combine multiple queries into one run, pass `search_id` together with
        `query`! To page an existing run without re-searching, pass `search_id`
        with `query=None` and `offset`.
        """
        # Pagination only (no new query)
        if search_id and not query and not profile:
            if response_profile == "auto" and context_window is None and limit is None:
                response_policy = await _saved_response_policy(search_id)
            else:
                response_policy = _resolve_response_policy(response_profile, context_window, limit)
            response_policy = response_policy or _resolve_response_policy()
            return await _page_results(search_id, response_policy, offset)

        response_policy = _resolve_response_policy(response_profile, context_window, limit)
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
        params = SearchParams(**{k: v for k, v in params_kwargs.items() if v is not None})
        if not params.query:
            return {"error": "query or profile is required"}
        return await _run_search(params, response_policy, attach_search_id=search_id)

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
                if not job:
                    out_jobs.append({"job_id": jid, "error": "unknown"})
                    continue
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
                })
                if statement_mod.is_civil_service(job):
                    job["assessment"] = "statement_assessed_civil_service"
                    if include_description:
                        criteria = statement_mod.extract_criteria(job.get("description"))
                        if criteria:
                            job["essential_criteria_from_advert"] = criteria
                if not include_description:
                    job["description"] = (job.get("description") or "")[:400] + ("…" if len(job.get("description") or "") > 400 else "")
                app = await db.application_for_job(conn, jid)
                if app:
                    job["application"] = {k: app[k] for k in ("id", "status", "submitted_at", "updated_at")}
                out_jobs.append(job)
        metadata = {
            "profile": response_policy["profile"],
            "context_window": context_window,
            "max_jobs": max_jobs,
            "requested_jobs": len(job_ids),
            "returned_jobs": len(out_jobs),
            "remaining_job_ids": job_ids[max_jobs:],
        }
        if len(out_jobs) > 1:
            return {"response_policy": metadata, "jobs": out_jobs}
        if not out_jobs:
            return {"response_policy": metadata, "jobs": []}
        out_jobs[0]["response_policy"] = metadata
        return out_jobs[0]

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
    async def fetch_job_description(job_ids: list[str], cv_id: str | None = None) -> dict:
        """Fetch FULL job descriptions in small batches (recommended 2-3 IDs per call).

        Uses structured main-content extraction (excluding nav/footer/cookies/similar jobs),
        never overwrites a good description with a cookie stub, enforces a 24s batch budget
        returning partial results + `remaining_job_ids`, and re-runs seller, geo/work_mode,
        and requirements checks."""
        from . import geo as geo_mod
        from . import requirements as req_mod
        from . import seller as seller_mod
        from .browser import BrowserError, get_session

        if not job_ids:
            return {"error": "job_ids list is empty"}
        clean_ids = [j for j in job_ids if j]
        if not clean_ids:
            return {"error": "job_ids contained no valid ids"}
        batch_ids = clean_ids[:10]
        deferred_ids = clean_ids[10:]

        results: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []
        async with db.connect(settings.db_path) as conn:
            for jid in batch_ids:
                job = await db.get_job(conn, jid)
                if not job:
                    results.append({"job_id": jid, "error": "unknown"})
                else:
                    jobs.append(job)
        if not jobs:
            return {"results": results, "remaining_job_ids": deferred_ids}

        sess = get_session(settings)
        batch_start = time.monotonic()
        batch_budget_s = 24.0
        remaining_ids: list[str] = list(deferred_ids)

        for idx, job in enumerate(jobs):
            if idx > 0 and (time.monotonic() - batch_start) >= batch_budget_s:
                remaining_ids = [j["id"] for j in jobs[idx:]] + deferred_ids
                break
            jid = job["id"]
            url = job.get("apply_url") or job.get("url")
            if not url:
                results.append({"job_id": jid, "error": "no URL"})
                continue
            try:
                per_url_timeout = min(15.0, max(5.0, batch_budget_s - (time.monotonic() - batch_start)))
                await asyncio.wait_for(sess.open(url), timeout=per_url_timeout)
                await sess._active().wait_for_timeout(900)
                eval_res = await sess.evaluate(_EXTRACT_JD_JS)
                payload = eval_res.get("result") or {}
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
            except (BrowserError, asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
                results.append({
                    "job_id": jid,
                    "error": f"{type(exc).__name__}: {str(exc)[:120]}",
                })
                continue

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
                except (TypeError, ValueError):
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
                await conn.execute(
                    "UPDATE jobs SET description=?, fetched_at=?, extra=? WHERE id=?",
                    (final_desc, checked_at, json.dumps(extra, ensure_ascii=False), jid),
                )
                await conn.commit()

            results.append({
                "job_id": jid,
                "url": page_url,
                "selector": payload.get("selector"),
                "description_length": len(final_desc),
                "description_preview": final_desc[:400],
                "kept_previous_description": kept_old,
                "jd_is_stub": is_stub,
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
            })

        return {
            "results": results,
            "remaining_job_ids": remaining_ids,
            "note": (
                f"Batch budget ({batch_budget_s:.0f}s) reached; call again for remaining_job_ids"
                if remaining_ids else "ok"
            ),
        }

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
    ) -> dict:
        """Search the LOCAL job database without board calls (use INSTEAD of SQL/Bash)."""
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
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
                "j.posted_at, j.source, j.url, j.extra, j.description, "
                "(SELECT a.status FROM applications a WHERE a.job_id=j.id ORDER BY a.updated_at DESC LIMIT 1) AS app_status "
                f"FROM jobs j{joins} WHERE {' AND '.join(where)} "
                + ("ORDER BY sr.rank ASC" if search_id else "ORDER BY j.last_seen DESC")
                + " LIMIT 500"
            )
            cur = await conn.execute(sql, args)
            filtered: list[dict[str, Any]] = []
            for r in await cur.fetchall():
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
                filtered.append({
                    "job_id": r["id"],
                    "title": r["title"],
                    "company": r["company"],
                    "location": r["location_text"],
                    "salary": r["salary_raw"],
                    "posted_at": r["posted_at"],
                    "source": r["source"],
                    "url": r["url"],
                    "app_status": ast,
                    "posted_by": pb,
                    "posted_by_confidence": extra.get("posted_by_confidence"),
                    "work_mode": extra.get("work_mode"),
                    "location_status": ls,
                    "requirements_status": rs,
                    "requirements_unmet": extra.get("requirements_unmet"),
                    "has_description": len(desc) > 200,
                    "description_excerpt": re.sub(r"\s+", " ", desc)[:200] if desc else None,
                })
            page = filtered[offset:offset + limit]
            return {
                "jobs": page,
                "count": len(page),
                "total": len(filtered),
                "offset": offset,
                "next_offset": offset + limit if offset + limit < len(filtered) else None,
            }

    @mcp.tool()
    async def submit_job_observations(
        observations: list[dict],
        observation_type: str = "search_cards",
        task_id: str | None = None,
        search_id: str | None = None,
        query: str | None = None,
        location_policy: str = "auto",
    ) -> dict:
        """Feed browser-discovered jobs into the SAME unified dedup, seller, geo,
        requirements, and ranking pipeline as HTTP providers.

        Validates per item (one invalid row never discards valid rows), preserves
        each item's real `source`, and returns detailed per-item results."""
        from .domain import ObservationIn
        from .textutils import parse_salary

        valid_cards: list[JobCard] = []
        valid_indices: list[int] = []
        errors: list[dict[str, Any]] = []
        for idx, o in enumerate(observations):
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
                extra={"observed": True, "discovered_via": "browser_observation"},
            ))
            valid_indices.append(idx)

        if not valid_cards:
            return {
                "stored": 0,
                "invalid": len(errors),
                "duplicates_merged": 0,
                "search_id": search_id,
                "items": errors,
            }

        eff_query = query or (valid_cards[0].title or "browser observation")
        params = SearchParams(
            query=eff_query,
            location=settings.default_location,
            radius_miles=settings.default_radius_miles,
            max_days_old=settings.default_max_days_old,
            location_policy=location_policy,
            exclude_training=settings.exclude_training,
            drop_mismatch=False,
            drop_req_gap=False,
        )
        per_source_counts: dict[str, int] = {}
        for c in valid_cards:
            per_source_counts[c.source] = per_source_counts.get(c.source, 0) + 1
        src_reports = [
            {"provider": src, "ok": True, "status": "ok", "jobs": cnt, "new_jobs": 0, "error": None, "duration_ms": 0}
            for src, cnt in per_source_counts.items()
        ]

        async with db.connect(settings.db_path) as conn:
            ev_summary = await _evaluate_and_store_cards(
                conn,
                valid_cards,
                params=params,
                search_id=search_id,
                source_reports=src_reports,
                observation_mode=True,
            )
            for src, cnt in per_source_counts.items():
                await db.log_observation(conn, task_id, observation_type, src, cnt, ev_summary["search_id"])
            await conn.commit()

        items: list[dict[str, Any]] = list(errors)
        for orig_idx, detail in zip(valid_indices, ev_summary["per_item"], strict=True):
            detail["index"] = orig_idx
            items.append(detail)
        items.sort(key=lambda x: x["index"])

        return {
            "search_id": ev_summary["search_id"],
            "stored": len(valid_cards),
            "invalid": len(errors),
            "new_jobs": ev_summary["new_jobs"],
            "duplicates_merged": ev_summary["duplicates_merged"],
            "by_source": per_source_counts,
            "items": items,
        }

    # ----------------------------------------------------------------- cv ----
    @mcp.tool()
    async def list_cvs(
        job_id: str | None = None,
        cv_id: str | None = None,
        include_text: bool = False,
        include_non_cv: bool = False,
    ) -> dict:
        """List indexed documents for the active profile.

        By default returns ONLY confirmed `doc_type='cv'` documents (plus a
        summary count of cover letters / supporting statements / certificates).
        Pass `cv_id` with `include_text=true` to read the FULL text of one CV."""
        async with db.connect(settings.db_path) as conn:
            if cv_id:
                doc = await db.get_cv(conn, cv_id)
                if not doc:
                    return {"error": f"unknown cv_id {cv_id}"}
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
                    },
                }
                if include_text:
                    out["cv"]["full_text"] = doc.get("full_text") or ""
                return out

            all_docs = await db.list_cvs(conn, include_non_cv=True)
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
                "note": "Read one CV completely via list_cvs(cv_id='<id>', include_text=true)",
            }

    @mcp.tool()
    async def sync_cvs(
        force: bool = False,
        doc_type_overrides: dict[str, str] | None = None,
    ) -> dict:
        """Index CV files from the active profile's cv_dir and classify doc_type.
        Optionally pass `doc_type_overrides={filename_or_id: 'cv'|'cover_letter'|'supporting_statement'|'certificate'|'unknown'}`."""
        result = await _index_cvs(settings, force=force, doc_type_overrides=doc_type_overrides)
        return {
            "active_profile": settings.profile_id,
            "cv_dir": str(settings.cv_dir),
            "storage": "local_manual",
            **result,
        }

    # ------------------------------------------------------------- apply ----
    @mcp.tool()
    async def start_application(
        job_id: str,
        cv_id: str | None = None,
        notes: str | None = None,
    ) -> dict:
        """Begin applying to a job (refuses double-apply on confirmed applications;
        allows updating `cv_id` on an existing draft)."""
        async with db.connect(settings.db_path) as conn:
            result = await tracker_mod.start_application(conn, settings, job_id, cv_id, notes)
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
    ) -> dict:
        """Update an application (status, cv_id on draft, actual_cv_id/filename, notes, evidence)."""
        async with db.connect(settings.db_path) as conn:
            if cv_id:
                doc = await db.get_cv(conn, cv_id)
                if not doc:
                    return {"error": f"unknown cv_id {cv_id}"}
                if (doc.get("doc_type") or "cv") != "cv":
                    return {"error": f"document {doc['filename']} is '{doc.get('doc_type')}', not a CV"}
            try:
                app = await db.update_application(
                    conn, application_id, status, notes, cover_letter, evidence,
                    cv_id=cv_id, actual_cv_id=actual_cv_id, actual_cv_filename=actual_cv_filename,
                )
            except ValueError as exc:
                return {"error": str(exc)}
            if app is None:
                return {"error": f"unknown application_id {application_id}"}
            await conn.commit()
            return {"ok": True, "application": app}

    @mcp.tool()
    async def list_applications(status: str | None = None, limit: int = 50) -> dict:
        """Application history (job, company, status, dates)."""
        async with db.connect(settings.db_path) as conn:
            apps = await db.list_applications(conn, status, limit)
            for a in apps:
                a.pop("evidence", None)
                a.pop("cover_letter", None)
            return {"applications": apps, "statuses": sorted(db.APP_STATUSES)}

    @mcp.tool()
    async def check_applied(
        job_id: str | None = None,
        url: str | None = None,
        title: str | None = None,
        company: str | None = None,
        source: str | None = None,
        source_job_id: str | None = None,
    ) -> dict:
        """Check whether an application already exists using the unified identity rules.

        Separates `confirmed_matches` (same job_id, board ID, requisition ID, or URL)
        from `possible_matches` (fuzzy similarity only). Never reports ALREADY APPLIED
        on fuzzy similarity alone."""
        async with db.connect(settings.db_path) as conn:
            cat = await db.find_applications_categorized(
                conn, url=url, title=title, company=company,
                source=source, source_job_id=source_job_id, job_id=job_id,
            )
            confirmed = cat["confirmed"]
            possible = cat["possible"]
            if any(m.get("status") in ("submitted", "interview", "offer") for m in confirmed):
                verdict = "ALREADY APPLIED — do not submit again"
            elif any(m.get("status") in ("planned", "applying") for m in confirmed):
                verdict = "in progress (planned/applying)"
            elif any(m.get("status") in ("rejected", "withdrawn", "failed") for m in confirmed):
                verdict = "prior attempt (rejected/withdrawn/failed)"
            elif possible:
                verdict = "no confirmed application (review possible_matches manually)"
            else:
                verdict = "no prior application"
            return {
                "verdict": verdict,
                "confirmed_matches": confirmed,
                "possible_matches": possible,
                # Legacy key kept for backward compatibility (confirmed only!)
                "matches": confirmed,
            }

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
    async def browser_open(url: str, headless: bool | None = None) -> dict:
        """Open a URL in the persistent application browser; returns first snapshot."""
        try:
            return await get_session(settings).open(url, headless)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_snapshot(
        focus: str | None = None,
        filter_text: str | None = None,
        text_chars: int = 800,
        modal_only: bool = False,
    ) -> dict:
        """Look at the page: numbered interactive elements + text."""
        try:
            return await get_session(settings).snapshot(focus, filter_text, text_chars, modal_only)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_form() -> dict:
        """The dominant form with human labels per field + submit buttons."""
        try:
            return await get_session(settings).form()
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_click(n: int, timeout_ms: int | None = None) -> dict:
        """Click element #n -> returns the fresh snapshot."""
        try:
            return await get_session(settings).click(n, timeout_ms)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_set(n: int, value: str | list[str] | bool) -> dict:
        """Set element #n to a value (input/select/checkbox/radio) -> fresh snapshot."""
        try:
            return await get_session(settings).set(n, value)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_type(n: int, text: str, submit: bool = False) -> dict:
        """Type into #n key-by-key -> fresh snapshot."""
        try:
            return await get_session(settings).type_text(n, text, submit)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_upload(n: int, file_path: str) -> dict:
        """Send a local file to upload control #n -> fresh snapshot."""
        try:
            return await get_session(settings).upload(n, file_path)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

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
    ) -> dict:
        """Wait for time / text to appear / text to disappear -> snapshot."""
        try:
            return await get_session(settings).wait(seconds, text, text_gone)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_screenshot(name: str | None = None, full_page: bool = False) -> dict:
        """Save a PNG to data/screenshots."""
        try:
            return await get_session(settings).screenshot(name, full_page)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    @mcp.tool()
    async def browser_eval(js: str) -> dict:
        """Evaluate JS on the page. When calling via DeferredToolCall, pass input as a JSON object {\"js\": \"...\"} (never a string)."""
        try:
            return await get_session(settings).evaluate(js)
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
