"""v0.5.5 pagination/budget regressions: no empty stalling pages, records
win over diagnostics, cursors advance, and responses stay within budget."""
from __future__ import annotations

import json
from pathlib import Path

from work_researcher import dedup
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, SearchParams
from work_researcher.server import create_server

BUDGET = 40_000
COMPACT = 6_144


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
    s.db_path = s.data_dir / "v055.db"
    return s


def _raw(res) -> tuple[dict, int]:
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    return json.loads(raw), len(raw.encode("utf-8"))


async def _seed_cv(conn) -> None:
    await db.upsert_cv(conn, {
        "id": "cv_v055", "filename": "Test_Candidate_CV.docx",
        "path": "cvs/Test_Candidate_CV.docx",
        "full_text": (
            "Test Candidate\nBSc in Geology - Test University (2016)\n"
            "Python, SQL, PostgreSQL, Excel. English - working proficiency (B2).\n"
            "EXPERIENCE | Geotechnical Data Engineer | Test Data Ltd\n"
            "Built Python/SQL data pipelines and 8 years ground investigation.\n"
        ),
        "doc_type": "cv", "purpose": "engineering_geology",
    })
    await conn.commit()


async def _seed_search(s: Path, *, n: int = 12, sid: str = "sch_v055") -> list[str]:
    desc = (
        "Graduate engineering geologist role. Offshore seabed geotechnical investigation, "
        "borehole logging, soil sampling and technical reporting. Travel offshore on rotation. "
        "Essential: BSc in Geology, full UK driving licence and ability to work in a team. "
        + "Detailed project description and responsibilities for clients and stakeholders. " * 12
    )
    cards = [
        JobCard(
            source="reed" if i % 2 == 0 else "adzuna",
            source_job_id=f"95{i:05d}",
            url=(f"https://www.reed.co.uk/jobs/graduate-geologist-{i}/95{i:05d}"
                 if i % 2 == 0 else f"https://www.adzuna.co.uk/jobs/details/95{i:05d}"),
            title=f"Graduate Geologist {i}",
            company=f"World Geotech {i} Ltd",
            location_text="Aberdeen, UK",
            salary_raw="£38,000 per year", salary_min=38000, salary_max=38000,
            salary_period="year", description=desc,
            extra={"posted_by": "employer", "salary_source": "employer"},
        )
        for i in range(n)
    ]
    huge_providers = {
        f"provider_{i}": {
            "provider": f"provider_{i}", "ok": False, "status": "blocked", "jobs": 0,
            "error": "x" * 900,
            "browser_fallback": "browser_open https://example.test/" + ("y" * 300),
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
        await db.create_search(conn, sid, SearchParams(query="Graduate Geologist", location="UK"), stats)
        await db.add_search_results(conn, sid, [
            (jid, 95.0 - rank * 0.5, rank, rank <= 8, "new" if rank <= 8 else "seen_before")
            for rank, jid in enumerate(ids, 1)
        ])
        await _seed_cv(conn)
        await conn.commit()
    return ids


async def test_search_include_details_huge_diagnostics_returns_records_and_advances(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    ids = await _seed_search(s, n=12)
    mcp, _ = create_server(s)

    # The exact failing control-session pattern: include_details=true,
    # context_window=30000 (compact profile, limit=4, verbose diagnostics).
    first, raw = _raw(await mcp.call_tool("search_jobs", {
        "search_id": "sch_v055", "offset": 0, "context_window": 30000,
        "include_details": True,
    }))
    assert raw <= BUDGET
    assert first["returned"] >= 1 and len(first["results"]) == first["returned"]
    assert first["total"] == first["overall_total"] == first["scope_total"] == 12
    assert first["has_more"] is True and first["next_offset"] > first["offset"]
    assert first["next_cursor"]

    # Walk with include_details=true / verbose and prove completeness/no duplicates.
    seen: list[str] = []
    cursor = first["next_cursor"]
    pages = 1
    while cursor:
        page, raw = _raw(await mcp.call_tool("search_jobs", {"cursor": cursor}))
        assert raw <= BUDGET, raw
        assert page["returned"] >= 1 and len(page["results"]) == page["returned"]
        assert page["next_offset"] is None or page["next_offset"] > page["offset"]
        seen.extend(r["job_id"] for r in page["results"])
        cursor = page.get("next_cursor")
        pages += 1
        assert pages < 30
    seen = list(dict.fromkeys([r["job_id"] for r in first["results"]] + seen))
    assert set(seen) == set(ids) and len(seen) == len(ids)

    # Compact mode stays <=6 KB and covers every record.
    seen_compact: list[str] = []
    cursor = None
    pages = 0
    while True:
        args = {"cursor": cursor} if cursor else {"search_id": "sch_v055", "limit": 50}
        page, raw = _raw(await mcp.call_tool("search_jobs", args))
        assert raw <= COMPACT, raw
        assert page["returned"] >= 1
        if page["has_more"]:
            assert page["next_offset"] > page["offset"] and page["next_cursor"]
        seen_compact.extend(r["job_id"] for r in page["results"])
        cursor = page.get("next_cursor")
        pages += 1
        if not page["has_more"]:
            break
        assert pages < 50
    assert len(seen_compact) == len(set(seen_compact)) == len(ids)

    # compact=false non-compact path must not return an empty budget page either.
    page, raw = _raw(await mcp.call_tool("search_jobs", {
        "search_id": "sch_v055", "offset": 0, "compact": False, "context_window": 30000,
    }))
    assert raw <= BUDGET
    assert page["returned"] >= 1 and page["next_offset"] > page["offset"]


async def test_search_incompatible_and_invalid_cursors_are_explicit(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    await _seed_search(s, n=6, sid="sch_a")
    await _seed_search(s, n=6, sid="sch_b")
    mcp, _ = create_server(s)
    first, _ = _raw(await mcp.call_tool("search_jobs", {"search_id": "sch_a", "limit": 2}))
    cursor = first["next_cursor"]
    assert cursor
    bad, _ = _raw(await mcp.call_tool("search_jobs", {"search_id": "sch_b", "cursor": cursor}))
    assert bad["code"] == "incompatible_cursor"
    bad2, _ = _raw(await mcp.call_tool("search_jobs", {"cursor": "not-a-cursor"}))
    assert bad2["code"] == "invalid_cursor"


async def test_evaluate_jobs_include_details_and_matrix_stay_budgeted(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    ids = await _seed_search(s, n=10, sid="sch_eval")
    mcp, _ = create_server(s)
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        if cursor:
            args = {"cursor": cursor}
        else:
            args = {
                "job_ids": ids, "cv_id": "cv_v055", "search_id": "sch_eval",
                "limit": 10, "compact": False, "include_details": True,
            }
        page, raw = _raw(await mcp.call_tool("evaluate_jobs", args))
        assert raw <= BUDGET, raw
        cards = [c for g in page["groups"].values() for c in g]
        assert page["returned"] >= 1 and len(cards) == page["returned"]
        if page["has_more"]:
            assert page["next_offset"] > page["offset"] and page["next_cursor"]
        seen.extend(c["job_id"] for c in cards)
        cursor = page.get("next_cursor")
        pages += 1
        if not page["has_more"]:
            break
        assert pages < 50
    assert len(seen) == len(set(seen)) == len(ids)

    # Compact evaluation pages stay <=6 KB.
    page, raw = _raw(await mcp.call_tool("evaluate_jobs", {
        "job_ids": ids, "cv_id": "cv_v055", "limit": 12, "compact": True,
    }))
    assert raw <= COMPACT and page["returned"] >= 1
    assert page["has_more"] is True and page["next_offset"] > page["offset"]


async def test_list_stored_jobs_compact_budget_and_forward_cursor(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    ids = await _seed_search(s, n=30, sid="sch_list")
    mcp, _ = create_server(s)
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        args = {"cursor": cursor} if cursor else {"search_id": "sch_list", "limit": 100}
        page, raw = _raw(await mcp.call_tool("list_stored_jobs", args))
        assert raw <= COMPACT, raw
        assert page["returned"] >= 1
        if page["has_more"]:
            assert page["next_offset"] > page["offset"] and page["next_cursor"]
        seen.extend(j["job_id"] for j in page["jobs"])
        cursor = page.get("next_cursor")
        pages += 1
        if not page["has_more"]:
            break
        assert pages < 60
    assert len(seen) == len(set(seen)) == len(ids)


async def test_get_job_wide_budget_packs_batches_and_preserves_single_description(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    ids = await _seed_search(s, n=10, sid="sch_getjob")
    async with db.connect(s.db_path) as conn:
        for jid in ids:
            await conn.execute(
                "UPDATE jobs SET description=? WHERE id=?",
                ("Job description text. " * 400, jid),  # 8000 chars
            )
        await conn.commit()
    mcp, _ = create_server(s)
    first, raw = _raw(await mcp.call_tool("get_job", {
        "job_ids": ids, "include_description": True, "response_profile": "wide",
    }))
    assert raw <= BUDGET
    meta = first.get("response_policy") or {}
    returned = first.get("jobs") or [first]
    assert len(returned) >= 1 and meta.get("returned_jobs") == len(returned)
    remaining = meta.get("remaining_job_ids") or []
    assert remaining and meta.get("has_more") is True
    collected = [j["id"] for j in returned]
    guard = 0
    while remaining:
        nxt, raw = _raw(await mcp.call_tool("get_job", {
            "job_ids": remaining, "include_description": True, "response_profile": "wide",
        }))
        assert raw <= BUDGET
        nxt_meta = nxt.get("response_policy") or {}
        nxt_jobs = nxt.get("jobs") or [nxt]
        collected.extend(j["id"] for j in nxt_jobs)
        remaining = nxt_meta.get("remaining_job_ids") or []
        guard += 1
        assert guard < 20
    assert len(collected) == len(set(collected)) == len(ids)

    # A single job keeps its full 8000-char description.
    one, raw = _raw(await mcp.call_tool("get_job", {
        "job_ids": [ids[0]], "include_description": True,
    }))
    assert raw <= BUDGET
    job = one.get("jobs", [one])[0] if "jobs" in one else one
    assert len(job.get("description") or "") == 8800
    assert not job.get("description_truncated")
