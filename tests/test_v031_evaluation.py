"""v0.3.1 strict hard-gate evaluation, CV pinning and ranking tests (card 05)."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import cvmanager, dedup, evaluation
from work_researcher import persistence as db
from work_researcher import server as server_mod
from work_researcher.config import load_settings
from work_researcher.domain import JobCard
from work_researcher.server import create_server

FIX = Path(__file__).parent / "fixtures"


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\nhome_postcode = "FY2 9JF"\n'
        'daily_commute_miles = 25\noccasional_commute_miles = 50\nmax_commute_miles = 40\n'
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, tuple):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _evaluate_all(mcp, args: dict) -> dict:
    """Traverse resultBudget pages, returning the merged legacy-shaped result."""
    args = {"compact": False, **args}
    page = _payload(await mcp.call_tool("evaluate_jobs", args))
    merged = dict(page)
    merged["groups"] = {k: list(v) for k, v in (page.get("groups") or {}).items()}
    pages = 1
    while page.get("has_more"):
        page = _payload(await mcp.call_tool("evaluate_jobs", {"cursor": page["next_cursor"]}))
        assert page.get("evaluationRun", {}).get("reused") is True
        for k, v in (page.get("groups") or {}).items():
            merged["groups"][k].extend(v)
        pages += 1
        assert pages < 20
    merged["pages"] = pages
    return merged


def _to_card(j: dict, *, now_iso: str) -> JobCard:
    extra = dict(j.get("extra") or {})
    if extra.get("vacancy_closed") is False:
        extra["closed_checked_at"] = now_iso  # keep freshness realistic for tests
    return JobCard(
        source=j.get("source") or "reed",
        source_job_id=j.get("source_job_id"),
        url=j.get("url"),
        apply_url=j.get("apply_url") or j.get("url"),
        title=j.get("title"),
        company=j.get("company"),
        location_text=j.get("location_text"),
        salary_raw=j.get("salary_raw"),
        salary_min=j.get("salary_min"),
        salary_max=j.get("salary_max"),
        salary_period=j.get("salary_period"),
        description=j.get("description"),
        extra=extra,
    )


async def _seed_fixture(conn, fixture: dict, *, now_iso: str) -> dict[str, str]:
    cards = []
    keys = []
    for j in fixture["jobs"]:
        keys.append(j["key"])
        cards.append(_to_card(j, now_iso=now_iso))
    decs, rmap, _ = dedup.resolution_map_detailed(cards, await dedup.load_pool(conn))
    hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
    out = {}
    for key, card, d in zip(keys, cards, decs, strict=True):
        out[key] = hm[d["card_hash"]][0]
    await conn.commit()
    return out


GEOLOGY_CONSTRAINTS = {
    "entry_level": True,
    "direct_employer_only": True,
    "home_location": "Blackpool",
    "home_lat": 53.8175,
    "home_lon": -3.0357,
    "daily_commute_miles": 25,
    "occasional_commute_miles": 50,
    "max_office_days_far": 2,
    "field_min_salary": 35000,
    "field_strict_gt": True,
    "field_requires_expenses": True,
    "available_from": "2026-12-23",
    "max_start_months": 3,
}

IT_CONSTRAINTS = {
    "entry_level": True,
    "direct_employer_only": True,
    "home_location": "Blackpool",
    "home_lat": 53.8175,
    "home_lon": -3.0357,
    "daily_commute_miles": 25,
    "occasional_commute_miles": 50,
    "max_office_days_far": 2,
    "min_salary": 35000,
    "salary_strict_gt": False,
}


async def test_cv_picker_geoscience_never_picks_data_analytics(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    fx = json.loads((FIX / "cv_selection_geoscience.json").read_text(encoding="utf-8"))
    async with db.connect(s.db_path) as conn:
        for cv in fx["cvs"]:
            await db.upsert_cv(conn, {
                "id": cv["id"], "filename": cv["filename"],
                "path": str(tmp_path / cv["filename"]),
                "full_text": cv["full_text"], "tags": str(cv["tags"]),
                "doc_type": "cv", "purpose": cv["purpose"],
            })
        await conn.commit()
        selected, reason = await cvmanager.pick_cvs_for_query(conn, "geoscience")
        assert [c["id"] for c in selected] == ["cv_geo"], (reason, selected)
        selected2, _ = await cvmanager.pick_cvs_for_query(conn, "geology and geotechnical")
        assert [c["id"] for c in selected2] == ["cv_geo"]
        selected3, _ = await cvmanager.pick_cvs_for_query(conn, "data analyst", role_domain="data_analytics")
        assert [c["id"] for c in selected3] == ["cv_data"]
        selected4, _ = await cvmanager.pick_cvs_for_query(conn, "anything", cv_id="cv_geo")
        assert [c["id"] for c in selected4] == ["cv_geo"]


async def test_search_id_cv_pinning_rejects_synonym_switch(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    fx = json.loads((FIX / "cv_selection_geoscience.json").read_text(encoding="utf-8"))
    async with db.connect(s.db_path) as conn:
        for cv in fx["cvs"]:
            await db.upsert_cv(conn, {
                "id": cv["id"], "filename": cv["filename"],
                "path": str(tmp_path / cv["filename"]),
                "full_text": cv["full_text"], "tags": str(cv["tags"]),
                "doc_type": "cv", "purpose": cv["purpose"],
            })
        await db.upsert_cv(conn, {
            "id": "cv_data_eng", "filename": "Candidate_CV_Data_Engineering.docx",
            "path": str(tmp_path / "Candidate_CV_Data_Engineering.docx"),
            "full_text": "Data Engineer. BSc Computer Science. Python SQL ETL pipelines Airflow dbt.",
            "tags": "['data_engineering']", "doc_type": "cv", "purpose": "data_engineering",
        })
        await conn.commit()

    async def fake_run_search(_settings, params, prior_reports=None):
        return {}, []

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)
    first = _payload(await mcp.call_tool("search_jobs", {
        "query": "geoscience", "location": "UK", "limit_per_source": 5, "context_window": 1000000,
    }))
    sid = first["search_id"]
    pin = first["cv_pinning"]
    assert pin["cv_id"] == "cv_geo" and pin["filename"] == "Candidate_CV_Engineering_Geology.docx"
    assert pin["role_domain"] == "engineering_geology" and pin["pinned_for_search_id"] is True

    # Synonym merge keeps the pinned CV, never switches to Data Analytics on keyword hit.
    second = _payload(await mcp.call_tool("search_jobs", {
        "search_id": sid, "query": "geoscience data geology", "location": "UK",
        "limit_per_source": 5, "context_window": 1000000,
    }))
    assert second["cv_pinning"]["cv_id"] == "cv_geo"
    assert second["cv_used"].startswith("pinned:")

    # Explicit conflict inside same search_id is refused.
    conflict = _payload(await mcp.call_tool("search_jobs", {
        "search_id": sid, "query": "another query", "cv_id": "cv_data", "location": "UK",
    }))
    assert conflict["code"] == "cv_pin_conflict"
    assert conflict["pinned_cv_id"] == "cv_geo"
    conflict2 = _payload(await mcp.call_tool("search_jobs", {
        "search_id": sid, "query": "another query", "role_domain": "data_analytics", "location": "UK",
    }))
    assert conflict2["code"] == "domain_pin_conflict"

    # Separate search_id for the adjacent data role is allowed and uses its own CV.
    data = _payload(await mcp.call_tool("search_jobs", {
        "query": "Data Engineer", "location": "UK", "limit_per_source": 5, "context_window": 1000000,
        "role_domain": "data_engineering",
    }))
    assert data["search_id"] != sid
    assert data["cv_pinning"]["cv_id"] == "cv_data_eng"

    # Browser observation attached to the pinned search cannot change CV.
    obs = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": sid, "query": "geoscience data geology",
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=abcd1234abcd1234",
            "title": "Graduate Geologist", "company": "Example Geoscience Ltd",
            "description": "Graduate geology role with ground investigation.", "location_text": "Blackpool",
        }],
    }))
    assert obs["cv_pinning"]["cv_id"] == "cv_geo"


async def test_geology_fixture_gates_and_groups(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    from work_researcher.textutils import now_iso

    fx = json.loads((FIX / "card05_geology_cases.json").read_text(encoding="utf-8"))
    async with db.connect(s.db_path) as conn:
        ids = await _seed_fixture(conn, fx, now_iso=now_iso())
        # Prior Structural-Soils-like application on the ground investigation job.
        app_id = await db.create_application(conn, ids["soils_ground_investigation"], None, None)
        await db.update_application(conn, app_id, status="submitted")
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": fx["cv"], "tags": "['engineering_geology','geology']",
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()

    mcp, _ = create_server(s)
    out = await _evaluate_all(mcp, {
        "job_ids": list(ids.values()),
        "constraints": GEOLOGY_CONSTRAINTS,
        "cv_id": "cv_geo",
        "limit": 20,
    })
    assert out["evaluated"] == len(ids) == 8
    groups = out["groups"]
    all_cards = {c["job_id"]: c for grp in groups.values() for c in grp}
    by_key = {k: all_cards[jid] for k, jid in ids.items()}

    def gate(card, name):
        return next((g for g in card["gates"] if g["gate"] == name), None)

    # 1. Fully verified early-career geoscientist -> suitable_now only.
    env = by_key["environmental_geoscientist"]
    assert env["group"] == "suitable_now", env["gates"]
    assert all(g["status"] == "verified_match" for g in env["gates"])
    assert gate(env, "requirements")["status"] == "verified_match"
    assert gate(env, "entry_level")["status"] == "verified_match"
    assert gate(env, "direct_employer")["status"] == "verified_match"
    assert gate(env, "location_commute")["status"] == "verified_match"
    assert env["work_mode"] == "hybrid" and env["office_days_per_week"] == 2

    # 2. Office-based role with optional remote -> hybrid + office days unknown.
    survey = by_key["survey_processor"]
    assert survey["group"] == "needs_clarification", survey["excluded_reasons"]
    assert survey["work_mode"] == "hybrid"
    loc_gate = gate(survey, "location_commute")
    assert loc_gate["status"] == "unknown" and "office days" in loc_gate["reason"].lower()
    assert survey["questions"]

    # 3. Field ground investigation with prior application + range £30-40k + 3y exp
    # -> excluded by prior application/entry level; the £30-40k range straddles
    # the strict >£35k threshold so field_salary needs clarification, not a false fail.
    soils = by_key["soils_ground_investigation"]
    assert soils["group"] == "excluded"
    assert gate(soils, "already_applied")["status"] == "verified_fail"
    assert gate(soils, "field_salary")["status"] == "unknown"
    assert gate(soils, "entry_level")["status"] == "verified_fail"

    # 4. Graduate design 2027: £29,500, on-site far away, Sep 2027 start -> excluded with both reasons.
    grad = by_key["graduate_design_2027"]
    assert grad["group"] == "excluded"
    assert grad["salary_annual_min"] == 29500 and grad["salary_source"] == "advertised"
    assert gate(grad, "location_commute")["status"] == "verified_fail"
    assert gate(grad, "start_date")["status"] == "verified_fail"
    assert grad["start_date"] and grad["start_date"].startswith("2027-09")
    assert grad["application_deadline"] == "2027-01-14"

    # 5. Far hybrid with unknown office days -> clarify (not suitable/fail).
    land = by_key["land_quality_consultant"]
    assert land["group"] == "needs_clarification"
    assert land["work_mode"] == "hybrid"
    assert gate(land, "location_commute")["status"] == "unknown"
    assert land["salary_source"] == "aggregator_estimate"

    # 6. Field technician with aggregator estimate -> estimate never proves >£35k.
    field_tech = by_key["geophysical_field_technician"]
    assert field_tech["group"] == "needs_clarification"
    assert field_tech["work_mode"] == "field"
    fs = gate(field_tech, "field_salary")
    assert fs["status"] == "unknown" and "estimate" in fs["reason"].lower()
    assert gate(field_tech, "field_expenses")["status"] == "unknown"

    # 7. Nationwide travel + estimate -> still not proven >£35k.
    sec = by_key["section_engineer"]
    assert sec["group"] == "needs_clarification"
    assert sec["work_mode"] == "field"
    sfs = gate(sec, "field_salary")
    assert sfs["status"] == "unknown" and "estimate" in sfs["reason"].lower()

    # 8. Advertised £35,000 does not pass strict > £35,000 field clause -> excluded.
    proj = by_key["project_engineer_geologist"]
    assert proj["group"] == "excluded"
    pfs = gate(proj, "field_salary")
    assert pfs["status"] == "verified_fail" and "below required" in pfs["reason"].lower()
    assert proj["salary_annual_min"] == 35000 and proj["salary_source"] == "advertised"

    # Global invariants: no fail/unknown in suitable_now; every card has evidence fields.
    assert len(groups["suitable_now"]) == 1
    for card in groups["suitable_now"]:
        assert all(g["status"] == "verified_match" for g in card["gates"])
    for card in all_cards.values():
        assert card["gates"] and all(g.get("source") and g.get("checked_at") for g in card["gates"])
        for key in ("title", "company", "url", "location_text", "salary_source", "requirements",
                    "history_status", "gates", "group"):
            assert key in card
    for card in groups["needs_clarification"]:
        assert card["questions"] and all(g["status"] != "verified_fail" for g in card["gates"])
    for card in groups["excluded"]:
        assert card["excluded_reasons"] and any(g["status"] == "verified_fail" for g in card["gates"])
    assert out["cv"]["cv_id"] == "cv_geo" and out["cv"]["pinned"] is False


async def test_it_fixture_wrong_cv_agency_modes_and_experience(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    from work_researcher.textutils import now_iso

    fx = json.loads((FIX / "card05_it_cases.json").read_text(encoding="utf-8"))
    async with db.connect(s.db_path) as conn:
        ids = await _seed_fixture(conn, fx, now_iso=now_iso())
        await db.upsert_cv(conn, {
            "id": "cv_it_soft", "filename": "Candidate_CV_Software_Engineering.docx",
            "path": str(tmp_path / "Candidate_CV_Software_Engineering.docx"),
            "full_text": fx["cvs"]["software"], "tags": "['software_engineering']",
            "doc_type": "cv", "purpose": "software_engineering",
        })
        await db.upsert_cv(conn, {
            "id": "cv_it_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": fx["cvs"]["geology"], "tags": "['engineering_geology']",
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()

    mcp, _ = create_server(s)
    out = await _evaluate_all(mcp, {
        "job_ids": list(ids.values()),
        "constraints": IT_CONSTRAINTS,
        "cv_id": "cv_it_soft",
        "limit": 20,
    })
    assert out["cv"]["cv_id"] == "cv_it_soft"
    cards = {c["job_id"]: c for grp in out["groups"].values() for c in grp}
    by = {k: cards[jid] for k, jid in ids.items()}

    def gate(card, name):
        return next((g for g in card["gates"] if g["gate"] == name), None)

    remote = by["remote_junior_python"]
    assert remote["group"] == "suitable_now", remote["gates"]
    assert remote["work_mode"] == "remote"
    assert gate(remote, "direct_employer")["status"] == "verified_match"
    assert gate(remote, "requirements")["status"] == "verified_match"
    assert gate(remote, "entry_level")["status"] == "verified_match"
    assert gate(remote, "salary")["status"] == "verified_match"

    # Wrong CV (geology CV for software job) cannot be suitable_now.
    wrong = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "job_ids": [ids["remote_msc_wrong_cv"]], "constraints": IT_CONSTRAINTS,
        "cv_id": "cv_it_geo", "limit": 5,
    }))
    wrong_cards = [c for grp in wrong["groups"].values() for c in grp]
    assert wrong_cards and wrong_cards[0]["group"] != "suitable_now"
    assert wrong_cards[0]["requirements_status"] != "verified_match"

    # Agency posting excluded when direct employers only.
    agency = by["agency_developer"]
    assert agency["group"] == "excluded"
    assert gate(agency, "direct_employer")["status"] == "verified_fail"

    # On-site far away -> location fail excluded.
    onsite = by["onsite_far_developer"]
    assert onsite["group"] == "excluded"
    assert onsite["work_mode"] == "on_site"
    assert gate(onsite, "location_commute")["status"] == "verified_fail"

    # Hybrid without office days -> clarify; hybrid with 2 days -> verified match.
    hun = by["hybrid_unknown_days"]
    assert hun["group"] == "needs_clarification" and hun["work_mode"] == "hybrid"
    assert gate(hun, "location_commute")["status"] == "unknown"
    h2 = by["hybrid_2days"]
    assert h2["work_mode"] == "hybrid" and h2["office_days_per_week"] == 2
    assert gate(h2, "location_commute")["status"] == "verified_match"
    assert h2["group"] == "suitable_now", h2["gates"]

    # Senior/5+ years experience fails low entry threshold.
    senior = by["senior_experience_developer"]
    assert senior["group"] == "excluded"
    eg = gate(senior, "entry_level")
    assert eg["status"] == "verified_fail" and ("senior" in eg["reason"].lower() or "years" in eg["reason"].lower())

    # No hard-fail in suitable_now for IT group too.
    for card in out["groups"]["suitable_now"]:
        assert all(g["status"] == "verified_match" for g in card["gates"])


async def test_evaluate_jobs_uses_pinned_cv_and_seen_before(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology. Ground investigation. Full UK driving licence.",
            "tags": "['engineering_geology']", "doc_type": "cv", "purpose": "engineering_geology",
        })
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Candidate_CV_Data_Analytics.docx",
            "path": str(tmp_path / "Candidate_CV_Data_Analytics.docx"),
            "full_text": "Data Analyst. SQL Power BI Python dashboards.",
            "tags": "['data_analytics']", "doc_type": "cv", "purpose": "data_analytics",
        })
        await conn.commit()
    from work_researcher.domain import ProviderReport, JobCard

    async def fake_run_search(_settings, params, prior_reports=None):
        card = JobCard(
            source="reed", source_job_id="57799999",
            url="https://www.reed.co.uk/jobs/graduate-geologist/57799999",
            title="Graduate Geologist", company="Example Geoscience Ltd",
            location_text="Blackpool", description="Entry level graduate geology role. " * 15,
            extra={"vacancy_closed": False, "closed_checked_at": "2026-12-23T22:45:00+00:00"},
        )
        return {"reed": [card]}, [ProviderReport(provider="reed", ok=True, status="ok", jobs=1, method="html", query=params.get("query"))]

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)
    first = _payload(await mcp.call_tool("search_jobs", {
        "query": "geoscience", "location": "Blackpool", "limit_per_source": 5,
        "context_window": 1000000, "cv_id": "cv_geo",
    }))
    sid1 = first["search_id"]
    job_id = first["results"][0]["job_id"]
    assert first["cv_pinning"]["cv_id"] == "cv_geo"

    ev1 = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "search_id": sid1, "constraints": {"ignore_location": True},
    }))
    cards1 = [c for grp in ev1["groups"].values() for c in grp]
    assert cards1 and cards1[0]["cv_id"] == "cv_geo"
    assert cards1[0]["is_new_in_search"] is True and cards1[0]["seen_before"] is False
    assert ev1["cv"]["source"] == "pinned_search_id" and ev1["cv"]["pinned"] is True
    assert "coverage_summary" in ev1 and "source_coverage" in ev1

    # A second search finds the same job again: it must be seen_before, not new.
    second = _payload(await mcp.call_tool("search_jobs", {
        "query": "geology", "location": "Blackpool", "limit_per_source": 5,
        "context_window": 1000000,
    }))
    sid2 = second["search_id"]
    assert second["results"][0]["job_id"] == job_id
    assert second["results"][0]["is_new"] is False
    ev2 = _payload(await mcp.call_tool("evaluate_jobs", {
        "compact": False,
        "search_id": sid2, "constraints": {"ignore_location": True},
    }))
    cards2 = [c for grp in ev2["groups"].values() for c in grp]
    assert cards2[0]["seen_before"] is True and cards2[0]["is_new_in_search"] is False

    conflict = _payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": sid2, "constraints": {"ignore_location": True}, "cv_id": "cv_data",
    }))
    assert conflict["code"] == "cv_pin_conflict" and conflict["pinned_cv_id"] == "cv_geo"


async def test_search_state_resumes_in_new_server_connection(tmp_path: Path, monkeypatch) -> None:
    """Compaction/new MCP connection: search_id, pinned CV and coverage persist."""
    s = _settings(tmp_path)
    async with db.connect(s.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology. Ground investigation.", "tags": "['engineering_geology']",
            "doc_type": "cv", "purpose": "engineering_geology",
        })
        await db.upsert_cv(conn, {
            "id": "cv_data", "filename": "Candidate_CV_Data_Analytics.docx",
            "path": str(tmp_path / "Candidate_CV_Data_Analytics.docx"),
            "full_text": "Data Analyst. SQL Power BI Python.", "tags": "['data_analytics']",
            "doc_type": "cv", "purpose": "data_analytics",
        })
        await conn.commit()
    from work_researcher.domain import JobCard, ProviderReport

    async def fake_run_search(_settings, params, prior_reports=None):
        card = JobCard(
            source="reed", source_job_id="57799998",
            url="https://www.reed.co.uk/jobs/graduate-geologist/57799998",
            title="Graduate Geologist", company="Example Geoscience Ltd",
            location_text="Blackpool", description="Entry level graduate geology role. " * 15,
            extra={"vacancy_closed": False, "closed_checked_at": "2026-12-23T22:45:00+00:00"},
        )
        return {"reed": [card]}, [ProviderReport(
            provider="reed", ok=True, status="ok", jobs=1, method="html",
            query=params.get("query"),
        )]

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp1, _ = create_server(s)
    first = _payload(await mcp1.call_tool("search_jobs", {
        "query": "geoscience", "location": "Blackpool", "limit_per_source": 5,
        "context_window": 1000000, "cv_id": "cv_geo",
    }))
    sid = first["search_id"]
    job_id = first["results"][0]["job_id"]
    assert first["cv_pinning"]["cv_id"] == "cv_geo"

    # New server instance on the same DB = fresh connection after compaction.
    mcp2, _ = create_server(s)
    resumed = _payload(await mcp2.call_tool("search_jobs", {
        "search_id": sid, "query": "geology", "location": "Blackpool",
        "limit_per_source": 5, "context_window": 1000000,
    }))
    assert resumed["search_id"] == sid
    assert resumed["cv_pinning"]["cv_id"] == "cv_geo"
    assert resumed["cv_used"].startswith("pinned:")
    assert "source_coverage" in resumed and resumed["source_coverage"]

    # State remains pinned in the new connection: conflicting CV is refused.
    conflict = _payload(await mcp2.call_tool("search_jobs", {
        "search_id": sid, "query": "another query", "cv_id": "cv_data", "location": "UK",
    }))
    assert conflict["code"] == "cv_pin_conflict"
    assert conflict["pinned_cv_id"] == "cv_geo"

    stored = _payload(await mcp2.call_tool("list_stored_jobs", {"search_id": sid}))
    assert stored["total"] >= 1 and any(j["job_id"] == job_id for j in stored["jobs"])
    ev = _payload(await mcp2.call_tool("evaluate_jobs", {
        "compact": False,
        "search_id": sid, "constraints": {"ignore_location": True},
    }))
    assert ev["cv"]["cv_id"] == "cv_geo" and ev["cv"]["source"] == "pinned_search_id"
    assert "coverage_summary" in ev and "source_coverage" in ev
    obs = _payload(await mcp2.call_tool("submit_job_observations", {
        "search_id": sid, "query": "geology",
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=abcd1234abcd1234",
            "title": "Graduate Geologist", "company": "Example Geoscience Ltd",
            "description": "Graduate geology role.", "location_text": "Blackpool",
        }],
    }))
    assert obs["search_id"] == sid and obs["cv_pinning"]["cv_id"] == "cv_geo"
