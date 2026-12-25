"""Stage 2 card 03: explainable evaluation boundaries, travel, dates, ranking.

Covers the exact acceptance scenarios for geology and IT positive/negative
examples, boundary salaries, estimate neutrality, specified/unspecified dates,
far hybrid office-days, mandatory vs desirable requirements, paid expenses,
conflicting-data recheck, unique job_id counting, and deterministic ranking.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.server import create_server
from work_researcher.textutils import now_iso

ROOT = Path(__file__).resolve().parents[1]


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\n'
        'daily_commute_miles = 25\noccasional_commute_miles = 50\n'
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


GEO_CV = (
    "Candidate CV - Engineering Geology. BSc Geology (UK NARIC RQF Level 6). "
    "Full UK driving licence and own vehicle. Unrestricted right to work in the UK. "
    "Work Experience: Geologist / Site Manager, DYL Geotechnical, United Kingdom, "
    "Jun 2026-present: lead ground investigation site operations across the UK including "
    "boreholes, trial pits, groundwater monitoring, logging to BS 5930, sampling and "
    "factual reports. Previous five years ground investigation and geotechnical site "
    "experience in Ukraine: logging, trial pits, contaminated land, slope stability. "
    "Skills: ground investigation, site investigation, borehole logging, soil and rock "
    "description, groundwater and ground gas monitoring, environmental monitoring, "
    "factual reporting, health and safety, CSCS card."
)
SW_CV = (
    "Candidate CV - Software Engineering. BSc Computer Science. MSc Computer Science. "
    "Work Experience: Software Engineer, project work building Python REST APIs, SQL "
    "databases, automated tests with pytest, Git and CI/CD. Skills: Python, SQL, Git, "
    "Django, FastAPI, JavaScript, unit testing, data structures and algorithms. "
    "Based in Blackpool, UK. Full UK right to work."
)
SW_CV_2Y = (
    "Candidate CV - Software Engineering. BSc Computer Science. 2 years software "
    "engineering experience building Python REST APIs, SQL databases, automated tests "
    "with pytest, Git and CI/CD. Based in Blackpool, UK."
)
SW_CV_5Y = (
    "Candidate CV - Software Engineering. BSc Computer Science. MSc Computer Science. "
    "5 years software engineering experience building Python REST APIs, SQL databases, "
    "automated tests with pytest, Git and CI/CD. Based in Blackpool, UK."
)
GEO_CV_1Y = (
    "Candidate CV - Engineering Geology. BSc Geology (UK NARIC). Full UK driving licence. "
    "1 year ground investigation experience in the United Kingdom: logging, trial pits, "
    "factual reports."
)
GEO_CV_NO_UK = (
    "Candidate CV - Engineering Geology. BSc Geology. Full driving licence. "
    "5 years ground investigation experience in Ukraine: logging, trial pits, factual reports."
)

_FILLER = (
    " You will work with a supportive team on varied projects and receive structured "
    "mentoring to develop your career in a professional consultancy environment."
)


async def _seed_cv(conn, cid: str, filename: str, text: str, purpose: str = "engineering_geology") -> None:
    await db.upsert_cv(conn, {
        "id": cid, "filename": filename, "path": f"/tmp/{filename}",
        "full_text": text, "tags": f"['{purpose}']", "doc_type": "cv", "purpose": purpose,
    })


async def _add_job(
    conn,
    key: str,
    *,
    title: str,
    company: str,
    description: str,
    url: str | None = None,
    salary_raw: str | None = "£36,000 per year",
    salary_min: float | None = 36000.0,
    salary_max: float | None = None,
    salary_period: str | None = "year",
    extra: dict | None = None,
    lat: float = 53.48,
    lon: float = -2.24,
    source: str = "reed",
) -> str:
    jid = f"job_{key}"
    chash = (key * 16)[:16]
    ex = {
        "latitude": lat, "longitude": lon,
        "vacancy_closed": False, "closed_checked_at": now_iso(),
        "salary_source": "employer",
    }
    if extra:
        ex.update(extra)
    await conn.execute(
        """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, contract_type, work_from_home, description,
               posted_at, fetched_at, latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, chash, now_iso(), now_iso(), source, key,
            url or f"https://careers.{key}-geo.co.uk/jobs/{key}", url or f"https://careers.{key}-geo.co.uk/jobs/{key}",
            title, company, "Manchester, Greater Manchester", salary_raw, salary_min,
            salary_max, salary_period, None, None, description + _FILLER,
            now_iso(), now_iso(), lat, lon, json.dumps(ex),
        ),
    )
    return jid


async def _evaluate_all(mcp, args: dict) -> dict:
    args = {"compact": False, **args}
    page = _payload(await mcp.call_tool("evaluate_jobs", args))
    merged = dict(page)
    merged["groups"] = {k: list(v) for k, v in (page.get("groups") or {}).items()}
    while page.get("has_more"):
        page = _payload(await mcp.call_tool("evaluate_jobs", {"cursor": page["next_cursor"]}))
        for k, v in (page.get("groups") or {}).items():
            merged["groups"][k].extend(v)
    return merged


def _cards(out: dict) -> dict[str, dict]:
    return {c["job_id"]: c for grp in out["groups"].values() for c in grp}


def _gate(card: dict, name: str) -> dict | None:
    return next((g for g in card["gates"] if g["gate"] == name), None)


GEO_MANDATORY = {
    "entry_level": True,
    "direct_employer_only": True,
    "home_location": "Blackpool",
    "home_lat": 53.8175,
    "home_lon": -3.0357,
    "field_min_salary": 35000,
    "field_strict_gt": True,
    "field_requires_expenses": True,
}
GEO_CONSTRAINTS = {
    "mandatory": dict(GEO_MANDATORY),
    "preferences": {"max_office_days_far": 2},
    "defaults": {
        "daily_commute_miles": 25, "occasional_commute_miles": 50,
        "available_from": "2026-12-23", "max_start_months": 3,
    },
}


async def test_constraints_layers_far_hybrid_and_no_auto_defaults(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn, "cv_geo", "Candidate_CV_Engineering_Geology.docx", GEO_CV)
        far_hybrid = await _add_job(
            conn, "farhybrid",
            title="Environmental Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as an Environmental Geologist. "
                "You will support ground investigation, groundwater monitoring, logging and "
                "factual reporting across contaminated land projects. Our hybrid approach "
                "gives 2 days per week in the office, with the rest homeworking. Essential "
                "requirements: BSc Hons in Geology or Geoscience; practical understanding "
                "of ground investigation and field data collection; full clean UK driving "
                "licence. This is a supportive early-career team with training provided. "
                "Salary £36,000 per year. Start date 5 January 2027."
            ),
            lat=51.5074, lon=-0.1278, salary_raw="£36,000 per year", salary_min=36000.0,
        )
        near_onsite = await _add_job(
            conn, "nearonsite",
            title="Graduate Geologist", company="Pennine Ground Ltd",
            description=(
                "Join our team at Pennine Ground as a Graduate Geologist. This is an "
                "office-based role five days per week in Manchester supporting ground "
                "investigation planning, logging review and factual reporting for "
                "contaminated land and geotechnical projects. Essential requirements: "
                "BSc in Geology; full UK driving licence. Entry-level candidates welcome; "
                "training provided. Salary £36,000 per year."
            ),
            lat=53.4808, lon=-2.2426, salary_raw="£36,000 per year", salary_min=36000.0,
        )
        no_date = await _add_job(
            conn, "nodate",
            title="Graduate Geologist", company="Lancashire Geo Ltd",
            description=(
                "Join our team at Lancashire Geo as a Graduate Geologist. This is an "
                "office-based role five days per week in Manchester supporting ground "
                "investigation planning, factual reporting and contaminated land projects. "
                "Essential requirements: BSc in Geology; full UK driving licence. "
                "Entry-level candidates welcome; training provided. Salary £36,000 per year."
            ),
            lat=53.4808, lon=-2.2426, salary_raw="£36,000 per year", salary_min=36000.0,
        )
        await conn.commit()

    mcp, _ = create_server(s)
    out = await _evaluate_all(mcp, {
        "job_ids": [far_hybrid, near_onsite, no_date],
        "constraints": GEO_CONSTRAINTS, "cv_id": "cv_geo", "limit": 10,
    })
    cards = _cards(out)
    # Defaults layer was separated and never imposed as hard limits.
    assert out["constraints_split"]["mandatory"]["entry_level"] is True
    assert out["constraints_split"]["preferences"]["max_office_days_far"] == 2
    ignored = out["constraints_split"]["technical_defaults_ignored"]
    assert ignored["daily_commute_miles"] == 25
    assert ignored["max_start_months"] == 3

    # 1) Far hybrid with explicit 2 office days and a 2027 start is suitable_now:
    # no automatic 50-mile cap and no automatic 3-month start clarification/fail.
    far_card = cards[far_hybrid]
    assert far_card["group"] == "suitable_now", far_card["gates"]
    assert all(g["status"] == "verified_match" for g in far_card["gates"])
    loc = _gate(far_card, "location_commute")
    assert loc["status"] == "verified_match"
    assert "office days" in loc["reason"] or "office day" in loc["reason"]
    assert _gate(far_card, "start_date") is None  # start 2027 not auto-gated
    assert _gate(far_card, "salary") is None
    assert far_card["work_mode"] == "hybrid" and far_card["office_days_per_week"] == 2

    # 2) On-site ~44 mi (near-ish, >25 but <=fallback 50) is NOT auto-failed by a 25-mile default.
    near_card = cards[near_onsite]
    assert near_card["group"] == "suitable_now", near_card["gates"]
    assert _gate(near_card, "location_commute")["status"] == "verified_match"

    # 3) Missing start date with only technical defaults never creates a start_date gate/question.
    nd = cards[no_date]
    assert nd["group"] == "suitable_now", nd["gates"]
    assert _gate(nd, "start_date") is None
    assert all("start date" not in q.lower() for q in nd["questions"])


async def test_field_salary_boundaries_estimates_and_expenses(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    base_desc = (
        "Join our team at GeoField Services Ltd as a Field Geologist. This is primarily "
        "field-based at project sites across the UK with nationwide travel required and "
        "overnight stays. You will supervise ground investigations, log soils and rock, "
        "and prepare factual reports. Essential requirements: BSc in Geology; full UK "
        "driving licence; previous UK ground investigation site experience is essential. "
        "Paid travel expenses and subsistence are provided. This is an entry-level role "
        "with training provided."
    )
    variants = {
        "fix35": ("£35,000 per year", 35000.0, 35000.0, {}),
        "max34": ("£30,000 - £34,000 per year", 30000.0, 34000.0, {}),
        "r3439": ("£34,000 - £39,000 per year", 34000.0, 39000.0, {}),
        "r3540": ("£35,000 - £40,000 per year", 35000.0, 40000.0, {}),
        "r3640": ("£36,000 - £40,000 per year", 36000.0, 40000.0, {}),
        "fix36": ("£36,000 per year", 36000.0, None, {}),
        "est_hi": ("£50,000 per year (Adzuna estimate)", 50000.0, None, {"salary_source": "aggregator_estimate"}),
        "est_lo": ("£22,000 per year (Adzuna estimate)", 22000.0, None, {"salary_source": "aggregator_estimate"}),
    }
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn, "cv_geo", "Candidate_CV_Engineering_Geology.docx", GEO_CV)
        ids = {}
        for key, (raw, smin, smax, extra) in variants.items():
            ids[key] = await _add_job(
                conn, key, title="Field Geologist", company="GeoField Services Ltd",
                description=base_desc, salary_raw=raw, salary_min=smin, salary_max=smax,
                extra=extra,
            )
        # Expenses checked separately: conditional and explicit exclusion.
        ids["exp_cond"] = await _add_job(
            conn, "expcond", title="Field Geologist", company="GeoField Services Ltd",
            description=base_desc.replace(
                "Paid travel expenses and subsistence are provided.",
                "Travel expenses and subsistence may be available depending on project.",
            ),
            salary_raw="£36,000 per year", salary_min=36000.0,
        )
        ids["exp_none"] = await _add_job(
            conn, "expnone", title="Field Geologist", company="GeoField Services Ltd",
            description=base_desc.replace(
                "Paid travel expenses and subsistence are provided.",
                "No travel expenses are paid.",
            ),
            salary_raw="£36,000 per year", salary_min=36000.0,
        )
        await conn.commit()

    mcp, _ = create_server(s)
    out = await _evaluate_all(mcp, {
        "job_ids": list(ids.values()), "constraints": GEO_CONSTRAINTS,
        "cv_id": "cv_geo", "limit": 20,
    })
    cards = {k: _cards(out)[jid] for k, jid in ids.items()}

    # Fixed exactly £35k and max £34k fail the strict >£35k field condition.
    for key in ("fix35", "max34"):
        card = cards[key]
        assert card["group"] == "excluded", card["gates"]
        fs = _gate(card, "field_salary")
        assert fs["status"] == "verified_fail"
        assert card["excluded_reasons"]

    # Ranges £34–39k and £35–40k straddle the boundary -> clarify, neither pass nor fail.
    for key in ("r3439", "r3540"):
        card = cards[key]
        assert card["group"] == "needs_clarification", card["gates"]
        fs = _gate(card, "field_salary")
        assert fs["status"] == "unknown" and "straddle" in fs["reason"].lower()
        assert card["questions"] and card["decisive_unknowns"]

    # Guaranteed minimum above £35k passes by salary; paid expenses are separate and verified.
    for key in ("r3640", "fix36"):
        card = cards[key]
        assert card["group"] == "suitable_now", card["gates"]
        assert _gate(card, "field_salary")["status"] == "verified_match"
        assert _gate(card, "field_expenses")["status"] == "verified_match"
        assert card["travel_basis"] == "permanent" and card["expenses_paid"] is True

    # Aggregator estimates neither prove match nor fail, above or below the threshold.
    for key in ("est_hi", "est_lo"):
        card = cards[key]
        assert card["group"] == "needs_clarification", card["gates"]
        fs = _gate(card, "field_salary")
        assert fs["status"] == "unknown"
        assert "estimate" in fs["reason"].lower()
        assert card["salary_source"] == "aggregator_estimate"
        assert _gate(card, "field_expenses")["status"] == "verified_match"

    # Paid expenses are checked separately from salary.
    cond = cards["exp_cond"]
    assert cond["group"] == "needs_clarification", cond["gates"]
    assert _gate(cond, "field_salary")["status"] == "verified_match"
    assert _gate(cond, "field_expenses")["status"] == "unknown"
    assert cond["expenses_paid"] is None

    none = cards["exp_none"]
    assert none["group"] == "excluded", none["gates"]
    assert _gate(none, "field_salary")["status"] == "verified_match"
    assert _gate(none, "field_expenses")["status"] == "verified_fail"
    assert "expenses" in " ".join(none["excluded_reasons"]).lower()


async def test_travel_possible_vs_permanent_and_hybrid_office_frequency(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn, "cv_geo", "Candidate_CV_Engineering_Geology.docx", GEO_CV)
        perm_low = await _add_job(
            conn, "permlow", title="Field Geologist", company="GeoField Services Ltd",
            description=(
                "Join our team at GeoField Services as a Field Geologist. The role is "
                "primarily field-based with nationwide travel and overnight stays. "
                "Essential requirements: BSc in Geology; full UK driving licence. "
                "Entry-level candidates welcome; paid travel expenses provided. "
                "Salary £28,000 per year."
            ),
            salary_raw="£28,000 per year", salary_min=28000.0,
        )
        possible_low = await _add_job(
            conn, "possiblelow", title="Graduate Engineering Geologist",
            company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Engineering Geologist. "
                "This is a hybrid role with 2 days per week in the Manchester office and "
                "home working otherwise. You will occasionally travel to sites for fieldwork "
                "(willingness to travel to sites occasionally) and support ground "
                "investigation reporting. Essential requirements: BSc in Geology; full UK "
                "driving licence. Entry-level candidates welcome; training provided. "
                "Salary £28,000 per year."
            ),
            salary_raw="£28,000 per year", salary_min=28000.0,
        )
        far_unknown = await _add_job(
            conn, "farunk", title="Environmental Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as an Environmental Geologist in "
                "London. This is a hybrid role combining home working with time in the "
                "office; the exact office frequency will be discussed at interview. "
                "Benefits include a work-from-home allowance. Essential requirements: BSc "
                "in Geology; full UK driving licence. Entry-level candidates welcome; "
                "training provided. Salary £38,000 per year."
            ),
            lat=51.5074, lon=-0.1278, salary_raw="£38,000 per year", salary_min=38000.0,
        )
        far_2days = await _add_job(
            conn, "far2days", title="Environmental Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as an Environmental Geologist in "
                "London. This is a hybrid role: 2 days per week in the office and 3 days "
                "home working. Essential requirements: BSc in Geology; full UK driving "
                "licence. Entry-level candidates welcome; training provided. Salary £38,000 "
                "per year."
            ),
            lat=51.5074, lon=-0.1278, salary_raw="£38,000 per year", salary_min=38000.0,
        )
        far_3days = await _add_job(
            conn, "far3days", title="Environmental Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as an Environmental Geologist in "
                "London. This is a hybrid role: 3 days per week in the office and 2 days "
                "home working. Essential requirements: BSc in Geology; full UK driving "
                "licence. Entry-level candidates welcome; training provided. Salary £38,000 "
                "per year."
            ),
            lat=51.5074, lon=-0.1278, salary_raw="£38,000 per year", salary_min=38000.0,
        )
        await conn.commit()

    mcp, _ = create_server(s)
    out = await _evaluate_all(mcp, {
        "job_ids": [perm_low, possible_low, far_unknown, far_2days, far_3days],
        "constraints": GEO_CONSTRAINTS, "cv_id": "cv_geo", "limit": 20,
    })
    cards = {k: _cards(out)[jid] for k, jid in {
        "perm_low": perm_low, "possible_low": possible_low,
        "far_unknown": far_unknown, "far_2days": far_2days, "far_3days": far_3days,
    }.items()}

    # Permanent field travel with £28k fails the strict >£35k field condition.
    p = cards["perm_low"]
    assert p["travel_basis"] == "permanent"
    assert p["group"] == "excluded" and _gate(p, "field_salary")["status"] == "verified_fail"

    # Occasional/possible trips are not a permanent field role; low salary is not field-failed.
    pos = cards["possible_low"]
    assert pos["travel_basis"] == "possible"
    assert _gate(pos, "field_salary") is None  # field salary clause does not apply
    assert pos["group"] == "suitable_now", pos["gates"]

    # Far hybrid + WFH benefit with no office days: NOT proven 1-2 days -> clarify, not match.
    unk = cards["far_unknown"]
    assert unk["work_mode"] == "hybrid" and unk["office_days_per_week"] is None
    assert _gate(unk, "location_commute")["status"] == "unknown"
    assert "office days" in _gate(unk, "location_commute")["reason"].lower()
    assert unk["group"] == "needs_clarification"

    # Far hybrid with explicit 2 days/week matches the user's far-commute criterion.
    h2 = cards["far_2days"]
    assert h2["group"] == "suitable_now", h2["gates"]
    assert _gate(h2, "location_commute")["status"] == "verified_match"

    # Far hybrid with 3 office days exceeds accepted 1-2 days -> excluded.
    h3 = cards["far_3days"]
    assert h3["group"] == "excluded"
    assert _gate(h3, "location_commute")["status"] == "verified_fail"
    assert "exceeding" in _gate(h3, "location_commute")["reason"].lower()


async def test_dates_requirements_positive_negative_geology_and_it(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn, "cv_geo", "Candidate_CV_Engineering_Geology.docx", GEO_CV)
        await _seed_cv(conn, "cv_geo_1y", "Candidate_CV_Junior_Geology.docx", GEO_CV_1Y)
        await _seed_cv(conn, "cv_geo_nouk", "Candidate_CV_Ukraine_Geology.docx", GEO_CV_NO_UK)
        await _seed_cv(conn, "cv_sw", "Candidate_CV_Software_Engineering.docx", SW_CV, "software_engineering")
        await _seed_cv(conn, "cv_sw2", "Candidate_CV_Software_2y.docx", SW_CV_2Y, "software_engineering")
        await _seed_cv(conn, "cv_sw5", "Candidate_CV_Software_5y.docx", SW_CV_5Y, "software_engineering")

        good_geo = await _add_job(
            conn, "goodgeo", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. This is an "
                "office-based role five days per week supporting ground investigation "
                "planning, logging review and factual reporting. Essential requirements: "
                "BSc in Geology or Geoscience; full UK driving licence. Entry-level "
                "candidates welcome; training provided. Salary £36,000 per year."
            ),
        )
        bad_geo_degree = await _add_job(
            conn, "badgeodeg", title="Graduate Environmental Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Environmental "
                "Geologist. Office-based role in Manchester supporting contaminated land "
                "projects and reporting. Essential requirements: BSc in Computer Science or "
                "equivalent technical computing degree; full UK driving licence. "
                "Entry-level candidates welcome; training provided. Salary £36,000 per year."
            ),
        )
        desirable_geo = await _add_job(
            conn, "desgeo", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. Office-based "
                "role supporting ground investigation reporting. Essential requirements: BSc "
                "in Geology; full UK driving licence. MSc in Geology is desirable but not "
                "required. 2+ years of experience is preferred. Entry-level candidates "
                "welcome; training provided. Salary £36,000 per year."
            ),
        )
        geo_2y = await _add_job(
            conn, "geo2y", title="Assistant Geologist", company="Pennine Ground Ltd",
            description=(
                "Join our team at Pennine Ground as an Assistant Geologist. Office-based "
                "role supporting ground investigation planning and factual reporting. "
                "Requirements: BSc in Geology; 2+ years of relevant experience; full UK "
                "driving licence. Salary £36,000 per year."
            ),
        )
        geo_uki = await _add_job(
            conn, "geouki", title="Assistant Geologist", company="Pennine Ground Ltd",
            description=(
                "Join our team at Pennine Ground as an Assistant Geologist. Office-based "
                "role supporting ground investigation planning and factual reporting. "
                "Essential requirements: BSc in Geology; previous UK ground investigation "
                "site experience is essential. Entry-level candidates welcome. Salary "
                "£36,000 per year."
            ),
        )
        geo_start_bad = await _add_job(
            conn, "geostartbad", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. Office-based "
                "role supporting ground investigation reporting. Essential requirements: BSc "
                "in Geology; full UK driving licence. Entry-level candidates welcome; "
                "training provided. Salary £36,000 per year. Start date September 2027."
            ),
        )
        geo_start_ok = await _add_job(
            conn, "geostartok", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. Office-based "
                "role supporting ground investigation reporting. Essential requirements: BSc "
                "in Geology; full UK driving licence. Entry-level candidates welcome; "
                "training provided. Salary £36,000 per year. Start date 2 February 2027."
            ),
        )
        good_it = await _add_job(
            conn, "goodit", title="Junior Python Developer (Remote)", company="SoftwareCo Ltd",
            description=(
                "Fully remote UK role. We are hiring an entry-level junior Python Developer "
                "to build REST APIs, data pipelines and automated tests with Python, SQL and "
                "Git. No prior commercial experience required; recent graduates welcome. "
                "Essential requirements: BSc in Computer Science or equivalent; Python; SQL; "
                "Git. Full UK right to work required. Salary £36,000 per year."
            ),
            salary_raw="£36,000 per year", salary_min=36000.0,
            lat=51.5, lon=-0.12,
        )
        bad_it_degree = await _add_job(
            conn, "baditdeg", title="Junior Software Engineer (Remote)", company="SoftwareCo Ltd",
            description=(
                "Fully remote UK role. Entry-level Junior Software Engineer building REST "
                "APIs with Python and SQL. No prior commercial experience required; recent "
                "graduates welcome. Essential requirements: BSc in Computer Science or "
                "equivalent technical computing degree; Python; SQL. Salary £36,000 per year."
            ),
            salary_raw="£36,000 per year", salary_min=36000.0,
            lat=51.5, lon=-0.12,
        )
        it_2y = await _add_job(
            conn, "it2y", title="Software Engineer (Remote)", company="SoftwareCo Ltd",
            description=(
                "Fully remote UK role. Software Engineer building REST APIs, data pipelines "
                "and automated tests with Python and SQL. Requirements: BSc in Computer "
                "Science; 2+ years of relevant experience; Python; SQL. Salary £38,000 per year."
            ),
            salary_raw="£38,000 per year", salary_min=38000.0,
            lat=51.5, lon=-0.12,
        )
        it_5y = await _add_job(
            conn, "it5y", title="Software Engineer (Remote)", company="SoftwareCo Ltd",
            description=(
                "Fully remote UK role. Software Engineer building REST APIs, data pipelines "
                "and automated tests with Python and SQL. Requirements: BSc in Computer "
                "Science; 5+ years of relevant experience in software engineering; Python; "
                "SQL. Not a senior role; salary £40,000 per year."
            ),
            salary_raw="£40,000 per year", salary_min=40000.0,
            lat=51.5, lon=-0.12,
        )
        await conn.commit()

    mcp, _ = create_server(s)
    geo_constraints = dict(GEO_CONSTRAINTS)
    geo_constraints["mandatory"] = dict(GEO_MANDATORY)
    geo_constraints["mandatory"].pop("field_min_salary")
    geo_constraints["mandatory"].pop("field_strict_gt")
    geo_constraints["mandatory"].pop("field_requires_expenses")

    # ---- Geology positive/negative
    out = await _evaluate_all(mcp, {
        "job_ids": [good_geo, bad_geo_degree, desirable_geo, geo_2y, geo_uki, geo_start_bad, geo_start_ok],
        "constraints": geo_constraints, "cv_id": "cv_geo", "limit": 20,
    })
    cards = _cards(out)
    assert cards[good_geo]["group"] == "suitable_now", cards[good_geo]["gates"]
    assert _gate(cards[good_geo], "requirements")["status"] == "verified_match"

    bad_deg = cards[bad_geo_degree]
    # "or equivalent technical computing degree" is an alternative route, so
    # this is a compensable substantial gap (v0.5.1), not an automatic Hard Block.
    assert bad_deg["group"] == "needs_clarification"
    assert bad_deg["hard_block"] is False
    assert _gate(bad_deg, "requirements")["status"] == "unknown"
    assert "computer science" in _gate(bad_deg, "requirements")["reason"].lower()
    assert bad_deg["candidate_match"] < 100

    des = cards[desirable_geo]
    assert des["group"] == "suitable_now", des["gates"]
    assert _gate(des, "requirements")["status"] == "verified_match"
    assert any("MSc in Geology" in v for v in des["requirements"]["desirable"])
    assert des["entry_level"] if "entry_level" in des else True

    # 2 years required + CV 5 years -> verified match (not auto clarify).
    two = cards[geo_2y]
    assert two["group"] == "suitable_now", two["gates"]
    assert _gate(two, "requirements")["status"] == "verified_match"
    assert _gate(two, "entry_level")["status"] == "verified_match"

    # Right-to-work phrase ignored (not invented as CV requirement) and shown as providing example.
    sw_out = await _evaluate_all(mcp, {
        "job_ids": [good_it, bad_it_degree, it_2y, it_5y],
        "constraints": {
            "mandatory": {
                "entry_level": True, "direct_employer_only": True,
                "home_location": "Blackpool", "home_lat": 53.8175, "home_lon": -3.0357,
            },
            "preferences": {},
            "defaults": {},
        },
        "cv_id": "cv_sw", "limit": 20,
    })
    it_cards = _cards(sw_out)
    assert it_cards[good_it]["group"] == "suitable_now", it_cards[good_it]["gates"]
    assert _gate(it_cards[good_it], "requirements")["status"] == "verified_match"
    assert "right to work" not in " ".join(it_cards[good_it]["requirements"].get("unmet") or []).lower()

    # IT wrong CV (geology CV for mandatory BSc Computer Science) -> requirements fail.
    bad_it = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [bad_it_degree], "constraints": {
            "mandatory": {"entry_level": True, "direct_employer_only": True},
        }, "cv_id": "cv_geo", "limit": 5,
    }))
    bad_it_card = _cards(bad_it)[bad_it_degree]
    # Wrong-track CV: not suitable and lower match, but a degree with an
    # "equivalent" alternative is a compensable gap, not a hard block.
    assert bad_it_card["group"] != "suitable_now"
    assert bad_it_card["hard_block"] is False
    assert _gate(bad_it_card, "requirements")["status"] != "verified_match"

    # Geology CV without UK experience vs essential UK experience -> substantial
    # compensable gap (industry/regional experience is not a legal Hard Block).
    nouk = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [geo_uki], "constraints": geo_constraints,
        "cv_id": "cv_geo_nouk", "limit": 5,
    }))
    nouk_card = _cards(nouk)[geo_uki]
    assert nouk_card["group"] == "needs_clarification"
    assert nouk_card["hard_block"] is False
    assert _gate(nouk_card, "requirements")["status"] == "unknown"
    assert "uk" in _gate(nouk_card, "requirements")["reason"].lower()

    # Geology junior CV with 1 year < required 2 years -> compensable experience
    # shortfall (lower Candidate Match), NOT automatic exclusion.
    one = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [geo_2y], "constraints": geo_constraints,
        "cv_id": "cv_geo_1y", "limit": 5,
    }))
    one_card = _cards(one)[geo_2y]
    assert one_card["group"] == "needs_clarification"
    assert one_card["hard_block"] is False
    assert _gate(one_card, "requirements")["status"] == "unknown"
    assert "2+ years" in _gate(one_card, "requirements")["reason"]
    assert one_card["candidate_match"] < 100

    # IT experience: 5+ years vs 2-year CV -> compensable gap, not excluded;
    # 2 years vs 5-year CV -> suitable.
    it2_cv = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [it_2y, it_5y], "constraints": {
            "mandatory": {"direct_employer_only": True, "home_location": "Blackpool"},
        }, "cv_id": "cv_sw2", "limit": 5,
    }))
    cards2 = _cards(it2_cv)
    assert cards2[it_5y]["group"] == "needs_clarification"
    assert cards2[it_5y]["hard_block"] is False
    assert _gate(cards2[it_5y], "requirements")["status"] == "unknown"
    assert cards2[it_2y]["group"] == "suitable_now", cards2[it_2y]["gates"]
    it5_cv = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [it_5y], "constraints": {
            "mandatory": {"direct_employer_only": True, "home_location": "Blackpool"},
        }, "cv_id": "cv_sw5", "limit": 5,
    }))
    assert _cards(it5_cv)[it_5y]["group"] == "suitable_now", _cards(it5_cv)[it_5y]["gates"]

    # Availability date gate applies ONLY when explicitly mandatory.
    start_bad = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [geo_start_bad, geo_start_ok],
        "constraints": {
            "mandatory": {
                **geo_constraints["mandatory"],
                "available_from": "2026-12-23", "max_start_months": 3,
            },
        },
        "cv_id": "cv_geo", "limit": 5,
    }))
    sc = _cards(start_bad)
    assert sc[geo_start_bad]["group"] == "excluded"
    assert _gate(sc[geo_start_bad], "start_date")["status"] == "verified_fail"
    assert sc[geo_start_ok]["group"] == "suitable_now", sc[geo_start_ok]["gates"]
    assert _gate(sc[geo_start_ok], "start_date")["status"] == "verified_match"


async def test_conflicts_unique_counts_and_ranking(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Join our team at NorthWest Geoscience as a Graduate Geologist. This is a fully "
        "remote UK role supporting ground investigation reporting and contaminated land "
        "projects. Essential requirements: BSc in Geology; full UK driving licence. "
        "Entry-level candidates welcome; training provided. Salary £36,000 per year."
    )
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn, "cv_geo", "Candidate_CV_Engineering_Geology.docx", GEO_CV)
        # Conflicting stored work mode: stored remote vs on-site advert.
        conflict_mode = await _add_job(
            conn, "conflictmode", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. "
                "On-site five days per week in our London office; no remote working. "
                "Essential requirements: BSc in Geology; full UK driving licence. "
                "Entry-level candidates welcome; training provided. Salary £36,000 per year."
            ),
            extra={"work_mode": "remote", "work_mode_source": "observed_payload"},
            lat=51.5074, lon=-0.1278,
        )
        # Conflicting salary source: provider estimate vs advert stated salary.
        conflict_salary = await _add_job(
            conn, "conflictsalary", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. Fully "
                "remote UK role supporting ground investigation reporting. Essential "
                "requirements: BSc in Geology; full UK driving licence. Entry-level "
                "candidates welcome; training provided. Advertised salary is £36,000 per "
                "year."
            ),
            salary_raw="£50,000 per year (Adzuna estimate)", salary_min=50000.0,
            extra={"salary_source": "aggregator_estimate"},
            lat=51.5074, lon=-0.1278,
        )
        # Closed advert with conflicting stored mode stays excluded (never back to top).
        closed_conflict = await _add_job(
            conn, "closedconflict", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=(
                "Join our team at NorthWest Geoscience as a Graduate Geologist. Fully remote "
                "role supporting reporting. No longer accepting applications. Essential "
                "requirements: BSc in Geology; full UK driving licence. Salary £36,000 per year."
            ),
            extra={"work_mode": "on_site"},
            lat=51.5074, lon=-0.1278,
        )
        # Three positive remote roles for ranking/unique counting.
        rank_a = await _add_job(
            conn, "ranka", title="Graduate Geologist", company="NorthWest Geoscience Ltd",
            description=desc.replace("£36,000", "£42,000"), salary_raw="£42,000 per year",
            salary_min=42000.0, lat=51.5, lon=-0.12,
        )
        rank_b = await _add_job(
            conn, "rankb", title="Graduate Geologist", company="Pennine Ground Ltd",
            description=desc.replace("£36,000", "£37,000"), salary_raw="£37,000 per year",
            salary_min=37000.0, lat=51.5, lon=-0.12,
        )
        rank_est = await _add_job(
            conn, "rankest", title="Graduate Geologist", company="Lancashire Geo Ltd",
            description=desc.replace("Salary £36,000 per year.", "Salary estimate provided by the board."),
            salary_raw="£90,000 per year (Adzuna estimate)", salary_min=90000.0,
            extra={"salary_source": "aggregator_estimate"},
            lat=51.5, lon=-0.12,
        )
        await conn.commit()

    mcp, _ = create_server(s)
    constraints = {
        "mandatory": {
            "entry_level": True, "direct_employer_only": True,
            "home_location": "Blackpool", "home_lat": 53.8175, "home_lon": -3.0357,
        },
        "preferences": {"max_office_days_far": 2},
        "defaults": {},
    }

    # ---- Conflicting data requires recheck; closed stays excluded.
    out = await _evaluate_all(mcp, {
        "job_ids": [conflict_mode, conflict_salary, closed_conflict],
        "constraints": constraints, "cv_id": "cv_geo", "limit": 10,
    })
    cards = _cards(out)
    cm = cards[conflict_mode]
    assert cm["group"] == "needs_clarification", cm["gates"]
    assert cm["recheck_required"] is True
    assert _gate(cm, "data_conflict")["status"] == "unknown"
    kinds = {c["kind"] for c in cm["data_conflicts"]}
    assert "work_mode" in kinds
    assert cm["previous_basis"]["work_mode"] == "remote"
    assert cm["data_conflicts"][0]["recomputed_from_description"] == "on_site"

    cs = cards[conflict_salary]
    assert cs["group"] == "needs_clarification", cs["gates"]
    assert cs["recheck_required"] is True
    assert cs["salary_conflict"] and cs["salary_conflict"]["kind"] == "salary_source"
    assert _gate(cs, "data_conflict")["status"] == "unknown"
    assert cs["salary_source"] == "aggregator_estimate"

    cc = cards[closed_conflict]
    assert cc["group"] == "excluded"
    assert _gate(cc, "vacancy_open")["status"] == "verified_fail"
    assert _gate(cc, "data_conflict")["status"] == "unknown"

    # ---- Unique counts and ranking: advertised income > estimate; duplicates counted once.
    ranked = await _evaluate_all(mcp, {
        "job_ids": [rank_a, rank_b, rank_est, rank_a, rank_a],
        "constraints": constraints, "cv_id": "cv_geo", "limit": 10,
    })
    assert ranked["requested"] == 5
    assert ranked["unique_requested"] == 3
    assert ranked["duplicates_removed"] == 2
    assert ranked["evaluated"] == 3 and ranked["unique_evaluated"] == 3
    assert sum(ranked["counts"].values()) == 3 == len(ranked["evaluated_job_ids"])
    order = [c["job_id"] for c in ranked["groups"]["suitable_now"]]
    assert order == [rank_a, rank_b, rank_est], [(c["job_id"], c["rank_basis"]) for c in ranked["groups"]["suitable_now"]]
    assert ranked["groups"]["suitable_now"][0]["rank_basis"]["advertised_annual_min"] == 42000
    assert ranked["groups"]["suitable_now"][2]["rank_basis"]["salary_source"] == "aggregator_estimate"
    assert ranked["groups"]["suitable_now"][2]["rank_basis"]["advertised_annual_min"] == 0
    assert all(g["status"] == "verified_match" for g in ranked["groups"]["suitable_now"][0]["gates"])

    # Unknown id produces per-item error and still counts unique successfully evaluated only once.
    one = await _evaluate_all(mcp, {
        "job_ids": [rank_a, "job_missing", rank_a],
        "constraints": constraints, "cv_id": "cv_geo", "limit": 10,
    })
    assert one["requested"] == 3 and one["unique_requested"] == 2
    assert one["duplicates_removed"] == 1
    assert one["evaluated"] == 1 and one["unique_evaluated"] == 1
    assert any(e.get("job_id") == "job_missing" for e in one["errors"])
    assert sum(one["counts"].values()) == 1
