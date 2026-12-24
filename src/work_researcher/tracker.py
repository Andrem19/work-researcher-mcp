"""Application tracker: plans, guards against double applications, history."""

from __future__ import annotations

import aiosqlite

from . import applicant_profile as profile_mod
from . import persistence as db
from . import statement as statement_mod
from .config import Settings
from .domain import ApplyPlan

PLAYBOOKS: dict[str, str] = {
    "indeed": (
        "Indeed UK: log in once via browser_open('https://uk.indeed.com') + manual "
        "sign-in (profile persists). 'Easy Apply' = in-page modal (CV upload once, "
        "screening questions); other jobs redirect to the employer site — follow "
        "the redirect. Cap ~10 applications/day; pause and ask the user on "
        "captchas/verification."
    ),
    "reed": (
        "Reed: job page → 'Apply now' → an 'Application questions' WIZARD "
        "(modal, up to ~19 questions for apprenticeships). USE "
        "browser_snapshot(modal_only=true) — it shows ONLY the active "
        "wizard's question + controls (hidden templates excluded) — then "
        "browser_set/browser_click by number. NEVER close the wizard (its X "
        "button loses progress and restarts from Q1) and NEVER click unnamed "
        "buttons. Read ALL personal answers strictly from the active "
        "candidate profile's `applicant` block in config.toml — NEVER guess "
        "degree class, right-to-work documents, education status, dates, or "
        "salary expectations. If a field is blank or conflicts with the CV "
        "(e.g. still_in_education=false while CV shows ongoing degree), ask "
        "the user in ONE consolidated message before submitting. For required "
        "multi-selects with no visible none-option, scroll the list first. "
        "After the wizard: verify the attached CV filename (replacing any "
        "stale board-saved CV!) before clicking 'Submit application'."
    ),
    "totaljobs": (
        "Totaljobs (and Jobsite): job page → 'Apply now' → CV upload + cover "
        "letter field + screening questions → 'Submit application'. "
        "SUPPORTING FILES must be LARGER than 8KB — generate cover letters "
        "with make_cover_letter (DOCX, auto-padded). Uploads go through "
        "browser_upload directly on the hidden input[type=file] element "
        "(no native chooser needed). CAUTION: the browser profile may keep "
        "STALE TABS from previous sessions (old confirmation pages) — always "
        "verify you are on the CURRENT job page (check the URL) before "
        "concluding anything. Board apply redirects may lead to gov.uk "
        "'Find an apprenticeship' — if it says 'no longer accepting', the "
        "vacancy is CLOSED: mark the application failed and tell the user. "
        "My applications: https://www.totaljobs.com/profile (not /applications)."
    ),
    "cv-library": (
        "CV-Library: job page → 'Apply for job' → account CV or upload → quick "
        "questions → 'Submit application'."
    ),
    "linkedin": (
        "LinkedIn: ToS restrict automated applying. Use the logged-in session, "
        "slow pace, 'Easy Apply' modal (CV + questions). Prefer surfacing jobs "
        "to the user over bulk applying."
    ),
    "earthworks": (
        "Earthworks jobpost pages link to the employer/agency instructions — "
        "usually an email address or external portal; follow the page text."
    ),
    "findajob": (
        "GOV.UK Work Hub (jobs.service.gov.uk): the 'Apply for this job' "
        "button opens a 'Before you apply' page → click 'Continue to the "
        "employer's website' — Work Hub does NOT host its own application "
        "form; it redirects to the employer's external site (NHS Jobs, "
        "council portals, etc.). Sign in via GOV.UK One Login (email + "
        "confirmation code, NOT Google SSO) — needed to reach the apply "
        "button. On the employer site: upload CV, fill form, submit."
    ),
    "website_form": (
        "Employer career sites (Workday/SmartRecruiters/Eploy/SuccessFactors/Greenhouse/iCIMS): "
        "browser_open(url) → browser_form(employer=..., job_source=...) → use profile_suggestions "
        "with browser_set per field (never invent ask_user/unknown values) → upload CV → "
        "next/submit → confirm → browser_screenshot. Workday flows are multi-page: "
        "expect 2-4 form pages."
    ),
    # Civil Service / DWP: the application is graded on written statements, so
    # the mechanics below are only half the job — the assessment protocol from
    # statement.py rides along in the plan as `assessment_protocol`.
    "civil_service_form": statement_mod.CSJ_PLAYBOOK,
}


def _apply_channels(job: dict) -> dict[str, str | None]:
    """Distinguish where a job was discovered, posted, and where to apply."""
    discovered = (job.get("source") or "").lower() or None
    apply_url = (job.get("apply_url") or job.get("url") or "").lower()
    if "taleo.net" in apply_url:
        apply_on = "taleo"
    elif "oraclecloud.com" in apply_url:
        apply_on = "oracle_cloud"
    elif "myworkdayjobs.com" in apply_url:
        apply_on = "workday"
    elif "selectminds.com" in apply_url:
        apply_on = "selectminds"
    elif "successfactors." in apply_url:
        apply_on = "successfactors"
    elif "greenhouse.io" in apply_url:
        apply_on = "greenhouse"
    elif "lever.co" in apply_url:
        apply_on = "lever"
    elif "jobs.nhs.uk" in apply_url:
        apply_on = "nhs_jobs"
    elif "civilservicejobs.service.gov.uk" in apply_url or "cshr.tal.net" in apply_url:
        apply_on = "civil_service_jobs"
    elif "reed.co.uk" in apply_url:
        apply_on = "reed"
    elif "totaljobs.com" in apply_url or "jobsite.co.uk" in apply_url:
        apply_on = "totaljobs"
    elif "indeed." in apply_url:
        apply_on = "indeed"
    elif "linkedin." in apply_url:
        apply_on = "linkedin"
    elif "cv-library." in apply_url:
        apply_on = "cv-library"
    elif "earthworks-jobs." in apply_url:
        apply_on = "earthworks"
    elif "jobs.service.gov.uk" in apply_url:
        apply_on = "findajob"
    else:
        apply_on = "employer_site"
    return {
        "discovered_on": discovered,
        "posted_on": discovered,
        "apply_on": apply_on,
    }


def _apply_method(job: dict) -> tuple[str, str | None, list[str]]:
    """Select apply method matching PLAYBOOKS keys based on real apply URL domain."""
    url = (job.get("apply_url") or job.get("url") or "").lower()
    source = (job.get("source") or "").lower()
    resolved_url = job.get("apply_url") or job.get("url")
    if statement_mod.is_civil_service(job):
        return (
            "civil_service_form",
            resolved_url,
            [
                "STATEMENT-ASSESSED: read 'Selection process details' in the "
                "advert BEFORE writing — the initial sift usually runs on the "
                "technical statement alone (DWP 2026-08-30: 4/7 there, "
                "personal statement 3/7 = rejection)",
                "Name-blind form, no CV upload: employment history, personal "
                "statement and technical statement are TYPED; run "
                "check_statement on each text before submitting",
            ],
        )
    # External ATS URLs override board discovery source (e.g. LinkedIn -> Oracle/Taleo)
    if any(h in url for h in ("taleo.net", "oraclecloud.com", "myworkdayjobs.com",
                              "selectminds.com", "successfactors.", "greenhouse.io",
                              "lever.co", "smartrecruiters.com", "icims.com", "jobs.nhs.uk")):
        return (
            "website_form",
            resolved_url,
            ["External employer ATS — apply on the employer portal, NOT Easy Apply."],
        )
    if "indeed." in url or (source == "indeed" and not url):
        return (
            "indeed",
            resolved_url,
            [
                "Indeed blocks bots aggressively; prefer a logged-in browser profile",
                "Easy Apply jobs complete in-page; others redirect to the employer site",
            ],
        )
    if "linkedin." in url or (source == "linkedin" and not url):
        return (
            "linkedin",
            resolved_url,
            ["LinkedIn ToS restrict automation — surface to user or slow manual flow"],
        )
    if "reed.co.uk" in url or (source == "reed" and "adzuna." not in url):
        return (
            "reed",
            resolved_url,
            ["Verify attached CV filename in Reed profile/modal BEFORE submitting."],
        )
    if "totaljobs.com" in url or "jobsite.co.uk" in url or (source == "totaljobs" and "adzuna." not in url):
        return (
            "totaljobs",
            resolved_url,
            ["Verify attached CV filename; supporting files must exceed 8KB."],
        )
    if "cv-library." in url or (source in ("cv-library", "cvlibrary") and "adzuna." not in url):
        return (
            "cv-library",
            resolved_url,
            ["Log into CV-Library in browser profile; swap CV if needed."],
        )
    if "earthworks-jobs." in url or source == "earthworks":
        return (
            "earthworks",
            resolved_url,
            ["Earthworks posts link to the employer/agency instructions — read the page"],
        )
    if "jobs.service.gov.uk" in url or source == "findajob":
        return (
            "findajob",
            resolved_url,
            [
                "GOV.UK Work Hub redirects to the employer's website — "
                "click 'Continue to the employer's website' on the 'Before "
                "you apply' page",
                "GOV.UK One Login (email + code, NOT Google SSO) may be required",
                "Work Hub hosts non-Civil-Service employers too — check the actual employer",
            ],
        )
    return ("website_form", resolved_url, [])


def _protocol_steps(job: dict, apply_url: str | None,
                    criteria: list[str]) -> list[str]:
    """Mandatory pre-writing steps for statement-assessed (CSJ/DWP) vacancies."""
    where = apply_url or job.get("url") or "the vacancy page"
    steps = [
        "STATEMENT-ASSESSED VACANCY — BEFORE any writing: open "
        f"{where} and read 'Selection process details' IN FULL. Record: which "
        "statement the initial sift uses, the pass mark, what the full sift "
        "scores, and the interview stages. Writing from a search snippet is "
        "the 2026-08-30 failure that scored personal statement 3/7.",
        "Copy the advert's essential criteria VERBATIM into your notes (the "
        "form grades against those exact lines) and read the AI guidance "
        "linked from the advert.",
        "Collect the form's word limits (the page shows a live counter) and "
        "draft: personal statement filled to >=90% of the limit, one block "
        "per criterion with quantified outcomes; technical statement as "
        "quantified STARs covering design/build/test/document/integrate/"
        "operate — a DIFFERENT example from the personal statement.",
        "HUMANISE EVERY TEXT: the personal statement, technical statement, "
        "employment history and any cover letter / free-text answer must read "
        "as written by the candidate — plain phrasing, varied sentence "
        "length, concrete detail, no stock AI filler.",
        "Gate every text with check_statement(...) (pass kind, word_limit, "
        "criteria and the sibling text) and fix all blocks and warnings — do "
        "not submit while the verdict is not 'pass'. Record the final word "
        "counts and reviewer notes in record_application evidence.",
    ]
    if criteria:
        steps.insert(1, "Criteria extracted from the stored description "
                        f"({len(criteria)}): " + " | ".join(criteria[:6]))
    return steps


async def start_application(conn: aiosqlite.Connection, settings: Settings,
                            job_id: str, cv_id: str | None = None,
                            notes: str | None = None,
                            user_confirmed: bool = False) -> dict:
    """Create (or return the existing) application with a full apply plan.

    Never creates a second application for a job that already has one in a
    non-withdrawn state — this is the memory that prevents re-applying to a
    vacancy submitted days or weeks ago, even when it is re-found on another
    board (dedup keeps one canonical job row).
    """
    job = await db.get_job(conn, job_id)
    if job is None:
        return {"ok": False, "error": f"unknown job_id {job_id}"}
    existing = await db.application_for_job(conn, job_id)
    cautions: list[str] = []
    if existing and existing.get("status") not in ("withdrawn", "failed"):
        # Allow swapping cv_id on an existing draft (planned/applying) without
        # creating a second application row.
        if cv_id and existing.get("status") in ("planned", "applying"):
            chosen_swap = await db.get_cv(conn, cv_id)
            if not chosen_swap:
                return {"ok": False, "error": f"unknown cv_id {cv_id}"}
            if (chosen_swap.get("doc_type") or "cv") != "cv":
                return {"ok": False, "error": f"document {chosen_swap['filename']} is classified as '{chosen_swap.get('doc_type')}', not a CV"}
            if int(chosen_swap.get("is_active") if chosen_swap.get("is_active") is not None else 1) != 1:
                return {"ok": False, "code": "cv_not_ready",
                        "error": f"CV {chosen_swap['filename']} is archived/inactive and cannot be selected for a new application"}
            from . import cv_sync as cv_sync_mod
            cv_ok, cv_err = await cv_sync_mod.validate_cv_for_submission(settings, conn, chosen_swap)
            if not cv_ok:
                return {"ok": False, "code": "cv_not_ready", "error": cv_err}
            updated = await db.update_application(
                conn, existing["id"], cv_id=chosen_swap["id"]
            )
            return {
                "ok": True, "already_exists": True, "cv_updated": True,
                "application_id": existing["id"],
                "existing_status": existing["status"],
                "cv": {"id": chosen_swap["id"], "filename": chosen_swap["filename"], "path": chosen_swap["path"]},
                "application": updated,
            }
        return {
            "ok": True, "already_exists": True, "application_id": existing["id"],
            "existing_status": existing["status"],
            "cautions": [
                f"An application for this job already exists "
                f"(status={existing['status']}, updated {existing['updated_at']}). "
                "Do NOT submit again; ask the user if they want to withdraw/re-apply."
            ],
            "application": existing,
        }

    # Cross-row history guard: the same vacancy may already have an application
    # on another board/agency row (same canonical URL/ID or verified evidence
    # identity stored by migration). Never offer/start a duplicate silently.
    cat = await db.find_applications_categorized(
        conn, url=job.get("apply_url") or job.get("url"), title=job.get("title"),
        company=job.get("company"), source=job.get("source"),
        source_job_id=job.get("source_job_id"), job_id=None,
    )
    prior_matches = [
        m for m in (cat.get("confirmed") or []) + (cat.get("evidence") or [])
        if m.get("id") != (existing or {}).get("id")
        and m.get("id") is not None
    ]
    blocking = [m for m in prior_matches if m.get("status") not in ("withdrawn", "failed")]
    if blocking:
        first = blocking[0]
        return {
            "ok": False,
            "already_exists": True,
            "prior_application": {
                "id": first.get("id"),
                "job_id": first.get("job_id"),
                "status": first.get("status"),
                "submitted_at": first.get("submitted_at"),
                "match_reason": first.get("match_reason"),
                "evidence_source": first.get("evidence_source"),
                "verdict": "prior application on record — do not submit again without explicit user confirmation",
            },
            "prior_matches": [{
                "id": m.get("id"), "job_id": m.get("job_id"), "status": m.get("status"),
                "match_reason": m.get("match_reason"), "evidence_source": m.get("evidence_source"),
            } for m in blocking[:5]],
            "error": (
                "A prior application for this vacancy exists on another record "
                f"({first.get('id')}, status={first.get('status')}, "
                f"match={first.get('match_reason')}) — do NOT submit again; "
                "confirm with the user whether this is truly a different vacancy."
            ),
        }
    if prior_matches:
        cautions.append(
            "Earlier failed/withdrawn attempt(s) exist for a matching vacancy: "
            + ", ".join(f"{m.get('id')} ({m.get('status')})" for m in prior_matches[:3])
        )
    from .cvmanager import recommend_cv

    import json as _json
    import re as _re

    extra = {}
    try:
        extra = _json.loads(job.get("extra") or "{}")
    except (TypeError, ValueError):
        pass
    await db.ensure_seed_blocklist(conn, settings)
    companies, keywords = await db.load_blocked_norms(conn)
    hit = db.is_blocked(job.get("company"),
                        f"{job.get('title')} {job.get('description') or ''}",
                        companies, keywords)
    if hit:
        return {"ok": False, "blocked": True,
                "error": f"{job.get('company')} is on the blocklist ({hit}) — "
                         "remove it via manage_blocklist if the user changed "
                         "their mind"}
    if extra.get("training_offer"):
        return {"ok": False, "training_offer": True,
                "error": "this listing is a paid training/course ad "
                         f"({extra.get('training_reason')}) — not a real job; "
                         "do not apply"}
    if user_confirmed is not True:
        return {
            "ok": False,
            "needs_user_permission": True,
            "error": (
                "Explicit user permission for THIS specific vacancy is required before an "
                "application draft can be created. Ask the user to select and approve this "
                "exact role, then call start_application(user_confirmed=true)."
            ),
            "job": {
                "id": job.get("id"), "title": job.get("title"),
                "company": job.get("company"),
                "url": job.get("apply_url") or job.get("url"),
                "location_text": job.get("location_text"),
                "posted_at": job.get("posted_at"),
            },
            "history_preflight": {
                "confirmed": [
                    {"id": m.get("id"), "status": m.get("status"), "match_reason": m.get("match_reason")}
                    for m in (cat.get("confirmed") or [])[:3]
                ],
                "evidence": [
                    {"id": m.get("id"), "status": m.get("status"), "match_reason": m.get("match_reason")}
                    for m in (cat.get("evidence") or [])[:3]
                ],
                "possible_matches": len(cat.get("possible") or []),
            },
            "next_action": "Ask the user to confirm this specific job; then call start_application with user_confirmed=true and the chosen cv_id.",
        }
    loc_status = extra.get("location_status")
    if loc_status == "mismatch":
        cautions.append(
            f"LOCATION MISMATCH: {extra.get('location_reason')} — only proceed if "
            "the user explicitly confirmed they want to apply to this far-away "
            "non-remote job"
        )
    elif loc_status == "caution":
        cautions.append(f"Location caution: {extra.get('location_reason')}")
    recs = await recommend_cv(conn, job, limit=3)
    chosen = None
    if cv_id:
        chosen = await db.get_cv(conn, cv_id)
        if not chosen:
            return {"ok": False, "error": f"unknown cv_id {cv_id}"}
        if (chosen.get("doc_type") or "cv") != "cv":
            return {
                "ok": False,
                "error": f"document {chosen['filename']} is classified as "
                         f"'{chosen.get('doc_type')}', not a CV. Pick a CV via list_cvs.",
            }
        if int(chosen.get("is_active") if chosen.get("is_active") is not None else 1) != 1:
            return {
                "ok": False,
                "code": "cv_not_ready",
                "error": f"CV {chosen['filename']} is archived/inactive and cannot be selected for a new application. "
                         "Use the two active CVs from list_cvs.",
            }
    elif recs and recs[0]["score"] > 0:
        chosen = await db.get_cv(conn, recs[0]["cv_id"])

    if chosen is not None:
        from . import cv_sync as cv_sync_mod
        cv_ok, cv_err = await cv_sync_mod.validate_cv_for_submission(settings, conn, chosen)
        if not cv_ok:
            return {
                "ok": False,
                "code": "cv_not_ready",
                "error": cv_err,
                "cv": {"id": chosen.get("id"), "filename": chosen.get("filename")},
            }
    elif (settings.cv_sync or {}).get("enabled"):
        return {
            "ok": False,
            "code": "cv_not_ready",
            "error": (
                "No verified active CV is available for this application — restore the "
                "Google Drive CVs with sync_cvs() before starting an application."
            ),
        }

    # Surface applicant profile conflicts & unconfirmed essentials instead of guessing.
    questions_for_user: list[str] = []
    profile_data = profile_mod.load_profile(settings)
    profile_active = bool(profile_data.get("exists")) and not profile_mod._is_profile_empty(profile_data)
    plan_applicant: dict = dict(settings.applicant)
    profile_payload: dict | None = None
    if profile_active:
        profile_values, _profile_meta = profile_mod.resolved_values(profile_data, settings=settings)
        plan_applicant.update(profile_mod.flattened_application_values(profile_data, settings=settings))
        # Effective education status comes from the permanent profile (e.g. an
        # in-progress Master's no longer contradicts the legacy config flag).
        if profile_values.get("still_in_education") is not None:
            plan_applicant["still_in_education"] = bool(profile_values.get("still_in_education"))
        profile_payload = profile_mod.plan_profile_payload(
            profile_data, settings, employer=job.get("company")
        )
        salary_entry = (profile_data.get("sections", {}).get("application_specific") or {}).get("salary_expectation")
        salary_val = profile_mod._entry_value(salary_entry) if salary_entry is not None else None
        salary_ask = isinstance(salary_entry, dict) and bool(salary_entry.get("ask_user"))
        if salary_val not in (None, "") and not salary_ask:
            pass
        else:
            questions_for_user.append(
                "Salary expectation is application-specific / variable — ask the user before answering this screening question; do not invent it."
            )
        if not profile_values.get("notice_period"):
            questions_for_user.append(
                "Notice period is not confirmed in the permanent profile — ask the user before answering this screening question."
            )
        desc_low = (job.get("description") or "").lower()
        if _re.search(
            r"\b(willing to travel|travel required|travel across|nationwide travel|"
            r"travel expectations?|flexible (?:on|with) travel|travel percentage)\b",
            desc_low,
        ):
            if profile_values.get("max_travel_percentage") in (None, ""):
                questions_for_user.append(
                    "Travel expectations: the advert mentions travel; confirm the expected travel percentage with the user (the permanent profile has no travel percentage)."
                )
            else:
                cautions.append(
                    f"Permanent profile answers travel up to {profile_values.get('max_travel_percentage')}% "
                    "for application forms only; it does not change search salary/expense/location criteria."
                )
    else:
        if chosen and settings.applicant.get("still_in_education") is False:
            cv_txt = (chosen.get("full_text") or "").lower()
            if _re.search(r"\b(msc|bsc|m\.sc|b\.sc|master'?s|university)\b.{0,80}\b(present|current|expected|in progress|2026\s*[–-]\s*2027|2026\s*[–-]\s*present)\b", cv_txt):
                msg = (
                    "CONFLICT: config applicant.still_in_education is False, "
                    "but the selected CV indicates an ongoing degree (in progress / present). "
                    "Confirm education status before answering screening forms."
                )
                cautions.append(msg)
                questions_for_user.append(msg)

        for field_key, label in (
            ("right_to_work_docs", "Right-to-work document type"),
            ("salary_expectation", "Salary expectation"),
            ("notice_period", "Notice period"),
        ):
            if not settings.applicant.get(field_key):
                questions_for_user.append(
                    f"{label} is not set in config.toml — ask the user before answering this screening question; do not invent it."
                )
        desc_low = (job.get("description") or "").lower()
        if _re.search(
            r"\b(willing to travel|travel required|travel across|nationwide travel|"
            r"travel expectations?|flexible (?:on|with) travel|travel percentage)\b",
            desc_low,
        ):
            travel_q = (
                "Travel expectations: the advert mentions travel/willingness to travel — "
                "confirm the expected travel percentage or overnight frequency with the user; "
                "never infer a percentage from 'willing to travel' or employer preferences."
            )
            questions_for_user.append(travel_q)
        questions_for_user.append(
            "Do not invent right-to-work, education, experience, notice-period, salary or equal-opportunities/demographic answers: use only confirmed profile values or ask the user in ONE consolidated message."
        )

    app_id = await db.create_application(conn, job_id,
                                         (chosen or {}).get("id") if chosen else cv_id,
                                         notes)
    method, apply_url, method_cautions = _apply_method(job)
    channels = _apply_channels(job)
    steps = [
        "VERIFY THE VACANCY IS LIVE: open the job URL; if the page says "
        "'no longer accepting' / 'closed' → mark this application failed "
        "and inform the user (boards keep stale ads for days)",
        f"Open {apply_url} with browser_open (headed mode keeps logins)",
        "Check the browser tab URL matches THIS job — stale tabs from "
        "previous sessions may be open; use browser_tabs to switch",
        "Sign in / create the account if the board requires it (persist in the profile)",
        f"Upload CV: {(chosen or {}).get('path') or 'pick via list_cvs'}",
        "Fill the form using ONLY verified applicant profile values — ask the user in one message for any missing/conflicting fact instead of guessing",
        "PRE-SUBMIT CHECK: confirm employer, job title, requisition ID, attached CV filename (accounting for truncation / DOCX→PDF conversion), and review the summary screen before final Submit",
        "Write a short tailored cover letter referencing the job's key requirements (if requested)",
        "Screenshot the confirmation page (browser_screenshot)",
        "Call record_application with status='submitted', user_confirmed=true, confirmation_text/URL, confirmed_employer, confirmed_job_title, confirmed_requisition_id if shown, actual_cv_id/actual_cv_filename, idempotency_key and evidence. If the confirmation is ambiguous/timeout -> record status pending_verification; NEVER resubmit or mark submitted.",
    ]
    protocol = statement_mod.protocol_for(job)
    criteria = statement_mod.extract_criteria(job.get("description")) if protocol else []
    if protocol:
        steps = _protocol_steps(job, apply_url, criteria) + steps
    chosen_state = (
        await db.get_cv_sync_state_by_filename(conn, chosen["filename"]) if chosen else None
    )
    plan = ApplyPlan(
        application_id=app_id,
        job={k: job.get(k) for k in
             ("id", "title", "company", "location_text", "url", "apply_url",
              "salary_raw", "posted_at", "source", "contract_type", "description")},
        cv={"id": chosen["id"], "filename": chosen["filename"],
            "path": chosen["path"], "tags": chosen.get("tags"),
            "doc_type": chosen.get("doc_type") or "cv",
            "purpose": chosen.get("purpose"),
            "sha256": chosen.get("sha256"),
            "version": (chosen_state or {}).get("drive_version") or chosen.get("sha256"),
            "drive_file_id": (chosen_state or {}).get("drive_file_id")}
        if chosen else None,
        cv_alternatives=[r for r in recs if not chosen or r["cv_id"] != chosen.get("id")],
        apply_url=apply_url,
        apply_method=method,
        applicant=({k: v for k, v in plan_applicant.items() if v not in (None, "")}
                   if profile_active else {k: v for k, v in settings.applicant.items() if v}),
        steps=steps,
        cautions=cautions + method_cautions,
    )
    result = {"ok": True, "already_exists": False,
              "plan": plan.model_dump(mode="json")}
    result["plan"]["applicant_profile"] = profile_payload
    result["plan"]["profile_loaded"] = bool(profile_active)
    result["plan"]["playbook"] = PLAYBOOKS.get(method, PLAYBOOKS["website_form"])
    result["plan"]["channels"] = channels
    result["plan"]["questions_for_user"] = questions_for_user
    result["plan"]["planned_cv"] = result["plan"].get("cv")
    result["plan"]["history_check"] = {
        "confirmed": [
            {"id": m.get("id"), "job_id": m.get("job_id"), "status": m.get("status"),
             "match_reason": m.get("match_reason")}
            for m in (cat.get("confirmed") or [])[:5]
        ],
        "evidence": [
            {"id": m.get("id"), "job_id": m.get("job_id"), "status": m.get("status"),
             "match_reason": m.get("match_reason")}
            for m in (cat.get("evidence") or [])[:5]
        ],
        "possible_count": len(cat.get("possible") or []),
    }
    if protocol:
        result["plan"]["assessment_protocol"] = protocol
        result["plan"]["statement_plan"] = statement_mod.statement_plan(
            criteria=criteria)
    result["plan"]["location"] = {
        k: extra.get(k) for k in ("work_mode", "distance_miles", "distance_type",
                                  "office_days_per_week", "expenses_paid",
                                  "location_status", "location_reason")
    }
    return result
