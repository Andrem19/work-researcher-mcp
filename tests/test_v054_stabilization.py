"""v0.5.4 stabilization regressions: Candidate Match accuracy, constraints,
offshore work mode, currency, semantic cache reuse and compact pagination."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import dedup, evaluation, evidence_match as em, geo, persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, ObservationIn, SearchParams
from work_researcher.server import create_server

CV_TEXT = (
    "Test Candidate\n"
    "BSc in Geology - Test University (2016)\n"
    "PROFILE\n"
    "Python, SQL, PostgreSQL, Excel, Git. Full UK driving licence. "
    "Unrestricted right to work in the UK. English - working proficiency (B2). "
    "Available for UK and international assignments, offshore and rotational work schedules. "
    "Willing to undertake OPITO BOSIET, offshore medical and other industry training as required.\n"
    "EXPERIENCE | Geotechnical Data Engineer | Test Data Ltd\n"
    "Built Python/SQL data pipelines, validation and Excel reports. "
    "8 years ground investigation, borehole logging, soil sampling and technical reporting.\n"
)
FILLER = (
    " The role sits within a supportive professional team delivering projects across the region "
    "with clear processes, documented records and reliable delivery for clients and stakeholders."
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\ndaily_commute_miles = 25\n'
        'occasional_commute_miles = 50\nright_to_work = "Yes, I have the right to work in the UK"\n'
        '[search]\ndefault_location = "UK"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "v054.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _raw_bytes(res) -> int:
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    return len(raw.encode("utf-8"))


async def _seed_job(conn, jid: str, desc: str, *, title: str = "Data Engineer",
                    salary_raw: str | None = "£40,000 per year",
                    salary_min: float | None = 40000.0,
                    location_text: str = "Blackpool", extra: dict | None = None,
                    url: str | None = None) -> dict:
    ex = {
        "latitude": 53.8175, "longitude": -3.0357,
        "vacancy_closed": False, "closed_checked_at": "2026-12-25T10:00:00+00:00",
        "salary_source": "employer" if salary_raw else "unknown",
    }
    if extra:
        ex.update(extra)
    now = "2026-12-25T10:00:00+00:00"
    await conn.execute(
        """INSERT OR REPLACE INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, work_from_home, description, posted_at, fetched_at,
               latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, jid[-16:], now, now, "reed", jid, url or f"https://example.test/jobs/{jid}",
            url or f"https://example.test/jobs/{jid}", title, "Test Employer Ltd",
            location_text, salary_raw, salary_min, None, "year", None, desc, now, now,
            ex["latitude"], ex["longitude"], json.dumps(ex),
        ),
    )
    await conn.commit()
    return dict(await (await conn.execute("SELECT * FROM jobs WHERE id=?", (jid,))).fetchone())


async def _seed_cv(conn) -> None:
    await db.upsert_cv(conn, {
        "id": "cv_test", "filename": "Test_Candidate_CV.docx",
        "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
        "doc_type": "cv", "purpose": "data_engineering",
    })
    await conn.commit()


async def test_constraints_from_preferences_applied_and_unknown_salary_not_invented(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    base_desc = (
        "Essential: Python programming is required. SQL and PostgreSQL experience is required. "
        "Data pipelines and validation experience is required. " + FILLER + FILLER
    )
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_test", "filename": "Test_Candidate_CV.docx",
            "path": "cvs/Test_Candidate_CV.docx", "full_text": CV_TEXT,
            "doc_type": "cv", "purpose": "data_engineering",
        })
        j_low = await _seed_job(conn, "job_low", base_desc, salary_raw="£35,000 per year", salary_min=35000.0)
        j_cur = await _seed_job(conn, "job_usd", base_desc + " International offshore rotation.",
                                salary_raw="USD 90,000 per year", salary_min=90000.0,
                                extra={"work_mode": "offshore", "work_mode_source": "observed_payload"})
        j_unknown = await _seed_job(conn, "job_unknown", base_desc, salary_raw=None, salary_min=None)
        await conn.commit()

    mcp, _ = create_server(s)
    prefs = {
        "mandatory": {},
        "preferences": {
            "min_salary": 40000, "field_min_salary": 45000,
            "field_requires_expenses": True, "unsupported_pref": 1,
        },
    }
    out0 = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_low", "job_usd", "job_unknown"], "cv_id": "cv_test",
        "constraints": {"preferences": prefs["preferences"]}, "limit": 3,
        "compact": False,
    }))
    cards = {c["job_id"]: c for g in out0["groups"].values() for c in g}
    cursor = out0.get("next_cursor")
    while cursor:
        page = _payload(await mcp.call_tool("evaluate_jobs", {"cursor": cursor}))
        cards.update({c["job_id"]: c for g in page["groups"].values() for c in g})
        cursor = page.get("next_cursor")
    assert set(cards) == {"job_low", "job_usd", "job_unknown"}
    assert out0["constraints_used"]["min_salary"] == 40000
    assert out0["constraints_used"]["field_min_salary"] == 45000
    assert out0["constraints_used"]["field_requires_expenses"] is True
    assert out0["constraints_split"]["ignored_preferences"] == ["unsupported_pref"]
    assert "min_salary" in (out0["constraints_split"]["effective_from"] or {})
    gates = {jid: {g["gate"]: g for g in c["gates"]} for jid, c in cards.items()}
    assert gates["job_low"]["salary"]["status"] == "verified_fail"
    assert gates["job_usd"]["salary"]["status"] == "unknown"
    assert "USD" in gates["job_usd"]["salary"]["reason"] and "not GBP" in gates["job_usd"]["salary"]["reason"]
    assert gates["job_unknown"]["salary"]["status"] == "unknown"
    assert "not stated" in gates["job_unknown"]["salary"]["reason"].lower()
    # Salary constraints never change the professional Candidate Match itself.
    scores = {cards[j]["candidate_match"] for j in ("job_low", "job_usd", "job_unknown")}
    assert len(scores) == 1

    # Snapshot pagination preserves constraints_used and split metadata.
    first = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_low", "job_usd", "job_unknown"], "cv_id": "cv_test",
        "constraints": {"preferences": prefs["preferences"]}, "limit": 3, "compact": False,
    }))
    assert first["has_more"] is True and first["next_cursor"]
    assert first["constraints_used"]["min_salary"] == 40000
    second = _payload(await mcp.call_tool("evaluate_jobs", {"cursor": first["next_cursor"]}))
    assert second["constraints_used"] == first["constraints_used"]
    assert second["evaluationRun"]["reused"] is True


def test_offshore_work_mode_rotation_and_classification() -> None:
    ob = ObservationIn(source="reed", title="Offshore Geologist", work_mode="offshore",
                       rotation_pattern="rotation")
    assert ob.work_mode == "offshore" and ob.rotation_pattern == "rotation"
    assert ObservationIn(source="reed", title="Field Geologist", work_mode="onshore field").work_mode == "field"
    assert ObservationIn(source="reed", title="FIFO Geologist", work_mode="offshore",
                         rotation_pattern="fly-in-fly-out").rotation_pattern == "fifo"
    assert ObservationIn(source="reed", title="Local", work_mode="field",
                         rotation_pattern="residential").rotation_pattern == "residential"
    assert geo.classify_work_mode(
        "Offshore Geologist", "Work offshore on a 3 weeks on / 3 weeks off rotation aboard survey vessels."
    ) == "offshore"
    assert geo.classify_rotation_pattern("Offshore Geologist", "Three weeks on / three weeks off rotation") == "rotation"
    assert geo.classify_rotation_pattern("Technician", "FIFO 28/28 rotation") == "fifo"
    assert geo.classify_rotation_pattern("Geologist", "Residential role, live locally, no rotation") == "residential"
    assert geo.classify_work_mode(
        "Geotechnical Engineer - Offshore Wind", "Hybrid working, 2 days per week in the office. Offshore wind foundation design."
    ) == "hybrid"


async def test_offshore_observation_roundtrip_and_no_blackpool_commute(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
    mcp, _ = create_server(s)
    desc = (
        "Offshore Geologist vacancy. Work offshore on a 3 weeks on / 3 weeks off rotation aboard survey vessels; "
        "seabed geotechnical investigation and offshore reporting. Essential: BSc in Geology and full UK driving licence. "
        "Previous offshore experience desirable. " + FILLER + FILLER
    )
    res = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "reed", "url": "https://www.reed.co.uk/jobs/offshore-geologist/99887766",
            "title": "Offshore Geologist", "company": "North Sea Geo Ltd",
            "location_text": "Aberdeen, UK", "work_mode": "offshore", "rotation_pattern": "rotation",
            "description": desc,
        }],
        "query": "Offshore Geologist", "compact": False,
    }))
    job_id = next(it["job_id"] for it in res["items"] if it.get("job_id"))
    stored = _payload(await mcp.call_tool("get_job", {"job_ids": [job_id], "include_description": True}))
    job = stored.get("jobs", [stored])[0] if isinstance(stored, dict) and "jobs" in stored else stored
    # Persisted observed work mode / rotation pattern survive in extra.
    import sqlite3
    con = sqlite3.connect(s.db_path); con.row_factory = sqlite3.Row
    extra = json.loads(con.execute("SELECT extra FROM jobs WHERE id=?", (job_id,)).fetchone()["extra"])
    con.close()
    assert extra["work_mode"] == "offshore" and extra["rotation_pattern"] == "rotation"

    ev = await mcp.call_tool("evaluate_jobs", {
        "job_ids": [job_id], "cv_id": "cv_test", "compact": False,
        "assessments": {job_id: {"requirements": [
            {"original_text": "BSc in Geology", "normalized": "BSc in Geology", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "BSc in Geology", "evidence_source": "cv",
             "rationale": "CV confirms BSc Geology."},
        ]}},
    })
    card = list(_payload(ev).values())[0] if False else next(
        c for g in _payload(ev)["groups"].values() for c in g
    )
    assert card["work_mode"] == "offshore"
    assert card["rotation_pattern"] == "rotation"
    loc = next(g for g in card["gates"] if g["gate"] == "location_commute")
    assert loc["status"] == "verified_match"
    assert "offshore" in loc["reason"].lower()


def test_requirement_classification_categories_and_mwd_deterministic_cleanup() -> None:
    cases = [
        ("Requisition 210390 (experience level entry)", "service_info", "excluded"),
        ("This is the entry level position for the LWD/MWD job family", "service_info", "excluded"),
        ("About the company: a global energy services provider", "company_description", "excluded"),
        ("Responsibilities are to learn the job role for the LWD service line", "future_duty", "excluded"),
        ("Willing to work offshore on rotational schedule", "employment_condition", "condition"),
        ("Certification: BOSIET", "core_competency", "professional"),
        ("Essential: BSc in Geology", "eligibility", "eligibility"),
        ("Preferred: Master's degree in Geology", "preferred", "professional"),
        ("Desirable: experience with GIS", "desirable", "professional"),
    ]
    for text, rtype, dim in cases:
        got = em.classify_requirement_item(
            text, category=("A" if "BSc in Geology" in text else "D" if "Preferred" in text or "Desirable" in text else "B"),
            status="UNKNOWN",
        )
        if "Certification: BOSIET" in text:
            assert got["certificate_timing"] in ("unknown", "trainable_or_obtainable")
            assert got["requirement_type"] in ("core_competency", "employer_trained_skill")
        else:
            assert got["requirement_type"] == rtype, (text, got)
            assert got["dimension"] == dim, (text, got)
    trained = em.classify_requirement_item(
        "Full training provided for structural analysis", normalized="Structural analysis",
        category="B", status="LEARNABLE_GAP",
    )
    assert trained["requirement_type"] == "employer_trained_skill" and trained["employer_trained"] is True

    desc = (
        "Under strict supervision, provides on-site supervision of the Measurement-While-Drilling (MWD) process, "
        "including tool preparations, data acquisition, log generation and Quality Control (QC) and delivery of services. "
        "Responsibilities are to learn the job role for the LWD service line. Serves as third person in a subordinate role. "
        "Performs assignments requiring knowledge and application of basic engineering and measurement while drilling principles. "
        "Maintains equipment inventory, computer database for ongoing jobs, job ticket, daily reporting and end-of-well reports. "
        "Qualifications: high school diploma or equivalent and no previous experience; Bachelor's degree in a STEM discipline preferred; "
        "must possess relevant on and offshore safety certificates; ability to read and interpret formation well logs and directional survey information. "
        "This is the entry level position for the LWD/MWD job family and a field position. Requisition 210390 (experience level entry)."
    )
    profile = em.build_competence_profile(
        {"right_to_work": "Yes, I have the right to work in the UK"},
        {"id": "cv_test", "filename": "cv.docx"}, CV_TEXT,
    )
    rows = em._extract_deterministic_rows(desc, "Associate Field Professional - MWD", CV_TEXT, profile,
                                          location_text="Nisku, Alberta, Canada")
    norms = [r["normalized"] for r in rows]
    assert norms and len(norms) == len({em.norm_key(n) for n in norms})
    assert not any("Related requirement" in n for n in norms)
    assert not any("requisition" in n.lower() or "entry level position" in n.lower() for n in norms)
    assert not any(n.lower().startswith("capability:") for n in norms)  # no duplicate capability rows
    assert sum(1 for n in norms if "high school" in n.lower()) == 1
    assert any("safety certificates" in n.lower() for n in norms)
    assert any("formation well logs" in n.lower() for n in norms)
    sc = em._score_rows(rows, em._description_info(desc, "Associate Field Professional - MWD",
                                                   "", "reed", True))
    assert sc["hard_block"] is False and sc["match_status"] == "evaluated"


async def test_semantic_hybrid_conditions_exclusions_duplicates_and_certificate_timing(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Essential: Python programming is required. SQL experience is required. "
        "Willing to work offshore on rotational schedule. Requisition 98765 (experience level entry). "
        "Must possess BOSIET before start; active DV clearance is not required. " + FILLER + FILLER
    )
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
        job = await _seed_job(conn, "job_sem", desc)
    base_rows = [
        {"original_text": "Python programming is required", "normalized": "Python", "category": "B",
         "status": "VERIFIED_MATCH", "evidence_quote": "Python", "evidence_source": "cv",
         "rationale": "CV lists Python."},
        {"original_text": "SQL experience is required", "normalized": "Python programming", "category": "B",
         "status": "VERIFIED_MATCH", "evidence_quote": "SQL", "evidence_source": "cv",
         "rationale": "CV lists SQL."},
        {"original_text": "Requisition 98765 (experience level entry)",
         "normalized": "Requisition 98765 (experience level entry)", "category": "B",
         "status": "UNKNOWN", "rationale": "Metadata row that must be excluded."},
        {"original_text": "Willing to work offshore on rotational schedule",
         "normalized": "Willing to work offshore on rotational schedule", "category": "B",
         "status": "UNKNOWN", "rationale": "Rotation condition unknown; not a professional gap."},
        {"original_text": "Must possess BOSIET before start", "normalized": "BOSIET safety certificate",
         "category": "A", "status": "HARD_BLOCK", "rationale": "Certificate not yet held; training can be arranged."},
    ]
    mcp, _ = create_server(s)
    res = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_sem"], "cv_id": "cv_test", "compact": False,
        "assessments": {"job_sem": {"requirements": base_rows}},
    }))
    card = next(c for g in res["groups"].values() for c in g)
    m = card["match"]
    norms = [r["requirement"] for r in m["evidence_matrix"]]
    assert not any("Requisition" in n for n in norms)
    assert not any("Willing to work offshore" in n for n in norms)
    assert m["hard_block"] is False
    # Duplicate Python concept rows were merged; one row remains.
    assert sum(1 for n in norms if "Python" in n) == 1
    assert any("Python" in n for n in norms)
    assert m["classification_summary"].get("service_info", 0) >= 1
    assert any(c["requirement_type"] == "employment_condition" for c in m.get("conditions") or [])
    # BOSIET before-start timing was downgraded from Hard Block (not a Hard Block).
    assert not any("BOSIET" in x for x in m.get("hard_block_reasons") or [])
    bosiet_rows = [r for r in m["evidence_matrix"] if "BOSIET" in r["requirement"]]
    assert bosiet_rows and all(r["status"] != "HARD_BLOCK" for r in bosiet_rows)
    assert m["semantic_assessment"]["downgraded"] >= 1

    # Active clearance before application may still Hard Block.
    v = em.validate_semantic_assessment(
        {"requirements": [{
            "original_text": "Essential: Python programming is required",
            "normalized": "Python", "category": "B", "status": "VERIFIED_MATCH",
            "evidence_quote": "Python", "evidence_source": "cv", "rationale": "Python.",
        }]},
        desc=desc, title="Data Engineer", cv_text=CV_TEXT,
        profile=em.build_competence_profile({"right_to_work": "Yes, I have the right to work in the UK"},
                                            {"id": "cv_test", "filename": "cv.docx"}, CV_TEXT),
    )
    assert v["rows"]


async def test_semantic_result_reused_when_reevaluated_without_assessments(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    desc = (
        "Essential: Python programming is required. SQL and PostgreSQL experience is required. "
        "Data pipeline development and validation experience is required. " + FILLER + FILLER
    )
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
        await _seed_job(conn, "job_cache_sem", desc)
    mcp, _ = create_server(s)
    sem = {"job_cache_sem": {"requirements": [
        {"original_text": "Python programming is required", "normalized": "Python", "category": "B",
         "status": "VERIFIED_MATCH", "evidence_quote": "Python", "evidence_source": "cv",
         "rationale": "CV lists Python."},
        {"original_text": "SQL and PostgreSQL experience is required", "normalized": "SQL/PostgreSQL",
         "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": "SQL/PostgreSQL",
         "evidence_source": "cv", "rationale": "CV lists SQL/PostgreSQL."},
    ]}}
    first = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_cache_sem"], "cv_id": "cv_test", "assessments": sem, "compact": False,
    }))
    c1 = next(c for g in first["groups"].values() for c in g)
    second = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ["job_cache_sem"], "cv_id": "cv_test", "compact": False,
    }))
    c2 = next(c for g in second["groups"].values() for c in g)
    assert c2["candidate_match"] == c1["candidate_match"]
    assert c2["match"]["semantic_used"] is True
    assert c2["match"]["semantic_assessment"].get("reused_from_cache") is True
    assert c2["match"]["cached"] is True


async def test_compact_pagination_large_diagnostics_and_cursors_never_stall(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    cards = []
    for i in range(21):
        cards.append(JobCard(
            source="reed" if i % 2 == 0 else "adzuna",
            source_job_id=f"9100{i:04d}",
            url=(f"https://www.reed.co.uk/jobs/offshore-geologist-{i}/9100{i:04d}"
                 if i % 2 == 0 else f"https://www.adzuna.co.uk/jobs/details/{9100 + i}"),
            title=f"Offshore Geologist {i}", company=f"World Geotech {i} Ltd",
            location_text="Aberdeen, UK", salary_raw="£38,000 per year",
            salary_min=38000, salary_max=38000, salary_period="year",
            description=("Offshore seabed geotechnical investigation, logging and reporting. " * 12),
            extra={"posted_by": "employer", "salary_source": "employer"},
        ))
    huge_providers = {
        f"provider_{i}": {
            "provider": f"provider_{i}", "ok": False, "status": "blocked", "jobs": 0,
            "error": "x" * 900, "browser_fallback": "browser_open https://example.test/" + ("y" * 300),
        }
        for i in range(12)
    }
    huge_coverage = [
        {"query": f"query {i}", "url": "https://example.test/" + ("z" * 250),
         "provider": f"provider_{i}", "status": "blocked"}
        for i in range(15)
    ]
    stats = {"providers": huge_providers, "coverage": huge_coverage}
    async with db.connect(s.db_path) as conn:
        decs, rmap, _ = dedup.resolution_map_detailed(cards, [])
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        ids = [hm[d["card_hash"]][0] for d in decs]
        sid = "sch_v054_pagination"
        await db.create_search(conn, sid, SearchParams(query="Offshore Geologist", location="UK"), stats)
        await db.add_search_results(conn, sid, [
            (jid, 90.0 - rank * 0.5, rank, rank <= 10, "new" if rank <= 10 else "seen_before")
            for rank, jid in enumerate(ids, 1)
        ])
        await _seed_cv(conn)
        await conn.commit()

    mcp, _ = create_server(s)

    async def collect(tool: str, base: dict, key: str, *, cursor_only: bool = False) -> tuple[list[dict], int]:
        seen: list[dict] = []
        cursor = None
        next_offset = None
        pages = 0
        total = None
        while True:
            if cursor:
                args = {"cursor": cursor}
            else:
                args = dict(base)
                if next_offset is not None and not cursor_only:
                    args["offset"] = next_offset
            res = await mcp.call_tool(tool, args)
            raw = _raw_bytes(res)
            assert raw <= 6144, (tool, raw)
            page = _payload(res)
            assert page["returned"] == len(page.get(key) or [])
            if total is None:
                total = page["total"]
            assert page["total"] == total
            seen.extend(page.get(key) or [])
            pages += 1
            assert page["has_more"] == (page.get("next_offset") is not None)
            if not page["has_more"]:
                break
            assert page["next_offset"] is not None and page["next_offset"] > page["offset"]
            cursor = page.get("next_cursor")
            assert cursor
            next_offset = page["next_offset"]
            assert pages < 50
        return seen, pages

    search_rows, search_pages = await collect("search_jobs", {"search_id": sid}, "results")
    assert search_pages >= 2
    assert len(search_rows) == len({r["job_id"] for r in search_rows}) == 21

    # list_stored_jobs cursors are self-contained: cursor-only continuation keeps search scope.
    stored_rows, stored_pages = await collect(
        "list_stored_jobs", {"search_id": sid, "limit": 100}, "jobs", cursor_only=True,
    )
    assert stored_pages >= 2
    assert len(stored_rows) == len({r["job_id"] for r in stored_rows}) == 21

    eval_rows: list[dict] = []
    cursor = None
    pages = 0
    while True:
        args = ({"job_ids": ids[:12], "cv_id": "cv_test", "limit": 12}
                if cursor is None else {"cursor": cursor})
        res = await mcp.call_tool("evaluate_jobs", args)
        assert _raw_bytes(res) <= 6144
        page = _payload(res)
        cards_page = [c for g in page["groups"].values() for c in g]
        assert page["returned"] == len(cards_page) >= 1
        if pages:
            assert page["evaluationRun"]["reused"] is True
        eval_rows.extend(cards_page)
        pages += 1
        assert page["has_more"] == (page.get("next_offset") is not None)
        if not page["has_more"]:
            break
        assert page["next_offset"] > page["offset"]
        cursor = page["next_cursor"]
        assert cursor
        assert pages < 20
    assert pages >= 2
    assert len(eval_rows) == len({r["job_id"] for r in eval_rows}) == 12


async def test_opportunity_confirmed_vs_potential_and_foreign_currency(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    strong_desc = (
        "Graduate Software Developer for geology and subsurface data platforms: remote early-career role "
        "with dedicated mentor, structured training and career progression, flexible ways of working, "
        "real ownership of solutions and modern AI/cloud technologies for global energy industry SaaS products. "
        "Salary not stated. " + FILLER + FILLER
    )
    async with db.connect(s.db_path) as conn:
        await _seed_cv(conn)
        strong = await _seed_job(conn, "job_opp_strong", strong_desc, title="Graduate Software Developer",
                                 salary_raw="not stated on LinkedIn", salary_min=None,
                                 extra={"work_mode": "remote", "work_mode_source": "observed_payload"})
        usd = await _seed_job(conn, "job_opp_usd",
                              "Data Engineer role. Essential: Python and SQL. " + FILLER + FILLER,
                              salary_raw="USD 120,000 per year", salary_min=120000.0)
    async with db.connect(s.db_path) as conn:
        ev_s = await evaluation.evaluate_job(conn, s, strong, {}, CV_TEXT, cv_id="cv_test",
                                             cv_filename="Test_Candidate_CV.docx")
        ev_u = await evaluation.evaluate_job(conn, s, usd, {"min_salary": 30000}, CV_TEXT,
                                             cv_id="cv_test", cv_filename="Test_Candidate_CV.docx")
    cs, cu = ev_s["card"], ev_u["card"]
    assert cs["opportunity_value"] >= 85  # explicit growth/training/remote/domain synergy, despite unknown salary
    assert cs["opportunity_potential"] >= cs["opportunity_confirmed"] == cs["opportunity_value"]
    assert any("salary not stated" in f for f in cs["match"]["opportunity_factors"])
    assert cu["salary_currency"] == "USD"
    gate = next(g for g in cu["gates"] if g["gate"] == "salary")
    assert gate["status"] == "unknown" and "USD" in gate["reason"]
    assert cu["opportunity_potential"] >= cu["opportunity_value"]
    sal = evaluation._extract_salary(
        {"salary_raw": "CAD 95,000 per year", "salary_min": None, "salary_max": None,
         "salary_period": None, "extra": "{}", "location_text": "Toronto, Canada"},
        "Salary: CAD 95,000 per year.",
    )
    assert sal["currency"] == "CAD" and sal["annual_min"] == 95000
