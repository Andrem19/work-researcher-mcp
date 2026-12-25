"""Stage 3 card 02: compact paginated job pipeline responses.

Covers <=6 KB pages, explicit total/offset/limit/has_more metadata, stable
pagination without duplicates/omissions, compact=False full-detail opt-out,
and full-vs-compact equivalence for scores, verdicts, hard blocks, unknowns
and Evidence Matrix retrieval.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from work_researcher import dedup
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, SearchParams
from work_researcher.server import create_server

MAX_6KB = 6144
GEO_CV = (
    "Candidate CV - Engineering Geology. BSc Geology. Full UK driving licence. "
    "Ground investigation, borehole logging, trial pits, factual reporting."
)


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\n'
        '[search]\ndefault_location = "UK"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    s.db_path = s.data_dir / "test.db"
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


async def _seed_search_run(settings, *, n: int = 28):
    cards = []
    for i in range(n):
        cards.append(JobCard(
            source="reed" if i % 2 == 0 else "adzuna",
            source_job_id=f"9000{i:04d}",
            url=(f"https://www.reed.co.uk/jobs/graduate-geologist-{i}/9000{i:04d}"
                 if i % 2 == 0 else f"https://www.adzuna.co.uk/jobs/details/{9000 + i}"),
            title=f"Graduate Geologist {i}",
            company=f"Compact Employer {i} Ltd",
            location_text="Blackpool",
            salary_raw="£36,000 per year",
            salary_min=36000, salary_max=36000, salary_period="year",
            description=(
                f"Ground investigation and borehole logging role {i}. "
                + ("Detailed duties and reporting across UK sites. " * 14)
            ),
            extra={"posted_by": "employer", "salary_source": "employer",
                   "requirements_status": "match" if i % 3 else "unknown"},
        ))
    async with db.connect(settings.db_path) as conn:
        decs, rmap, _ = dedup.resolution_map_detailed(cards, [])
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        ids = [hm[d["card_hash"]][0] for d in decs]
        assert len(set(ids)) == n
        sid = "sch_stage3_compact"
        await db.create_search(
            conn, sid, SearchParams(query="Geologist", location="UK"),
            {"providers": {}, "coverage": []},
        )
        await db.add_search_results(conn, sid, [
            (jid, 90.0 - rank * 0.5, rank, rank <= 10, "new" if rank <= 10 else "seen_before")
            for rank, jid in enumerate(ids, 1)
        ])
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(settings.cv_dir / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": GEO_CV, "tags": "['engineering_geology']", "doc_type": "cv",
            "purpose": "engineering_geology",
        })
        await conn.commit()
    return sid, ids


async def _collect_pages(mcp, tool: str, base_args: dict, *, key: str,
                         max_pages: int = 60, max_bytes: int = MAX_6KB) -> tuple[list[dict], list[dict]]:
    seen: list[dict] = []
    pages_info: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        args = dict(base_args)
        if cursor:
            args = {"cursor": cursor}
        res = await mcp.call_tool(tool, args)
        raw_bytes = _raw_bytes(res)
        assert raw_bytes <= max_bytes, (tool, raw_bytes, res.content[0].text[:200])
        page = _payload(res)
        assert {"total", "offset", "limit", "has_more"} <= set(page.keys()), page.keys()
        assert page["has_more"] == (page.get("next_offset") is not None)
        items = page.get(key) or []
        assert page["returned"] == len(items)
        pages_info.append({
            "total": page["total"], "offset": page["offset"], "limit": page["limit"],
            "has_more": page["has_more"], "returned": page["returned"],
        })
        seen.extend(items)
        if not page["has_more"]:
            break
        cursor = page.get("next_cursor")
        assert cursor, page
    else:
        raise AssertionError(f"{tool} exceeded {max_pages} pages")
    return seen, pages_info


async def test_compact_search_and_list_stored_match_full_and_stay_under_6kb(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    sid, ids = await _seed_search_run(settings)
    mcp, _ = create_server(settings)

    compact_results, compact_pages = await _collect_pages(
        mcp, "search_jobs", {"search_id": sid}, key="results",
    )
    full_results, full_pages = await _collect_pages(
        mcp, "search_jobs", {"search_id": sid, "compact": False, "limit": 50, "context_window": 1000000},
        key="results", max_bytes=40_000,
    )
    assert len(compact_pages) >= 2 and len(full_pages) >= 1
    assert [r["job_id"] for r in compact_results] == [r["job_id"] for r in full_results]
    assert set(r["job_id"] for r in compact_results) == set(ids)
    assert len(compact_results) == len(set(r["job_id"] for r in compact_results)) == len(ids)
    for c, f in zip(compact_results, full_results, strict=True):
        for key in ("id", "job_id", "title", "company", "location", "match_score",
                    "verdict", "status", "url", "rationale"):
            assert key in c, (key, c)
        assert c["id"] == c["job_id"] == f["job_id"]
        assert c["title"] == f["title"] and c["company"] == f["company"]
        assert c["location"] == f["location_text"]
        assert c["url"] == f["url"]
        assert c["match_score"] == f["score"] and c["score_kind"] == "preliminary"
        expected_status = (
            "already_applied" if f.get("already_applied")
            else (f.get("application_status") or f.get("novelty"))
        )
        assert c["status"] == expected_status
        assert c["verdict"] == "preliminary"
        assert len(c["rationale"]) <= 200
    assert compact_pages[0]["total"] == len(ids)
    assert compact_pages[-1]["has_more"] is False
    assert compact_pages[1]["offset"] == compact_pages[0]["returned"]

    compact_jobs, compact_job_pages = await _collect_pages(
        mcp, "list_stored_jobs", {"search_id": sid, "limit": 100}, key="jobs",
    )
    full_jobs, full_job_pages = await _collect_pages(
        mcp, "list_stored_jobs", {"search_id": sid, "limit": 100, "compact": False}, key="jobs",
        max_bytes=40_000,
    )
    assert len(compact_job_pages) >= 1 and len(full_job_pages) == 1
    assert [j["job_id"] for j in compact_jobs] == [j["job_id"] for j in full_jobs]
    assert set(j["job_id"] for j in compact_jobs) == set(ids)
    assert len(compact_jobs) == len(set(j["job_id"] for j in compact_jobs)) == len(ids)
    for c, f in zip(compact_jobs, full_jobs, strict=True):
        for key in ("id", "job_id", "title", "company", "location", "match_score",
                    "verdict", "status", "url", "rationale"):
            assert key in c, (key, c)
        assert c["title"] == f["title"] and c["company"] == f["company"]
        assert c["location"] == f["location"]
        assert c["match_score"] == f["search_score"]
        assert c["score_kind"] == "preliminary"
        assert len(c["rationale"]) <= 200
    assert compact_job_pages[-1]["has_more"] is False

    # Full detail remains available through get_job without compact truncation.
    job = _payload(await mcp.call_tool("get_job", {
        "job_ids": [ids[0]], "include_description": True,
    }))
    assert "Ground investigation" in (job.get("description") or "")
    assert len(job.get("description") or "") > 200


async def _seed_eval_jobs(settings) -> tuple[list[str], dict[str, dict[str, Any]]]:
    specs = [
        ("good1", "Graduate Engineering Geologist",
         "Essential requirements: BSc Geology, full UK driving licence. "
         "Ground investigation, borehole logging and factual reporting. Salary £36,000 per year."),
        ("good2", "Graduate Geologist",
         "Essential requirements: BSc Geology, full UK driving licence. "
         "Ground investigation and factual reporting. Salary £36,000 per year."),
        ("good3", "Field Geologist",
         "Ground investigation and borehole logging role. Salary £37,000 per year."),
        ("hard", "Senior Field Geologist",
         "Must hold existing active DV security clearance. Ground investigation and logging. "
         "Salary £80,000 per year."),
        ("unknown", "Graduate Geologist",
         "Right to work in Ireland is required. Ground investigation and logging."),
        ("incomplete", "Geologist", "Geologist role."),
    ]
    cards = []
    filler = (
        " You will work with a supportive professional team delivering ground investigation, "
        "logging and factual reporting across UK sites, with structured mentoring and career "
        "development opportunities in a growing geotechnical consultancy."
    )
    for key, title, desc in specs:
        if key != "incomplete":
            desc = desc + filler * 2
        cards.append(JobCard(
            source="reed", source_job_id=f"EV-{key}", url=f"https://example.test/jobs/{key}",
            title=title, company=f"{key.title()} Geo Ltd", location_text="Blackpool",
            salary_raw="£36,000 per year" if key != "hard" else "£80,000 per year",
            salary_min=36000 if key != "hard" else 80000, salary_period="year",
            description=desc,
            extra={"posted_by": "employer", "salary_source": "employer"},
        ))
    async with db.connect(settings.db_path) as conn:
        decs, rmap, _ = dedup.resolution_map_detailed(cards, [])
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        by_key = {key: hm[d["card_hash"]][0] for (key, _, _), d in zip(specs, decs, strict=True)}
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(settings.cv_dir / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": GEO_CV, "tags": "['engineering_geology']", "doc_type": "cv",
            "purpose": "engineering_geology",
        })
        await conn.commit()
    assessments = {
        by_key["good1"]: {"requirements": [
            {"original_text": "BSc Geology", "normalized": "BSc Geology", "category": "B",
             "status": "VERIFIED_MATCH", "evidence_quote": "BSc Geology",
             "evidence_source": "cv", "rationale": "CV confirms BSc Geology."},
            {"original_text": "full UK driving licence", "normalized": "full UK driving licence",
             "category": "A", "status": "VERIFIED_MATCH", "evidence_quote": "Full UK driving licence",
             "evidence_source": "cv", "rationale": "CV confirms full UK driving licence."},
            {"original_text": "Ground investigation", "normalized": "ground investigation",
             "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": "Ground investigation",
             "evidence_source": "cv", "rationale": "CV confirms ground investigation."},
        ]},
        by_key["hard"]: {"requirements": [
            {"original_text": "Must hold existing active DV security clearance",
             "normalized": "DV security clearance", "category": "A", "status": "HARD_BLOCK",
             "rationale": "Active DV clearance is required and not held in CV/profile.",
             "compensable": False},
            {"original_text": "Ground investigation", "normalized": "ground investigation",
             "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": "Ground investigation",
             "evidence_source": "cv", "rationale": "CV confirms ground investigation."},
        ]},
        by_key["unknown"]: {"requirements": [
            {"original_text": "Right to work in Ireland is required",
             "normalized": "Right to work in Ireland", "category": "A", "status": "UNKNOWN",
             "rationale": "Advert needs work authorization in Ireland; CV only confirms UK.", "compensable": True},
            {"original_text": "Ground investigation", "normalized": "ground investigation",
             "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": "Ground investigation",
             "evidence_source": "cv", "rationale": "CV confirms ground investigation."},
        ]},
    }
    return list(by_key.values()), assessments


async def test_compact_evaluate_matches_full_verdicts_and_preserves_evidence(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    ids, assessments = await _seed_eval_jobs(settings)
    mcp, _ = create_server(settings)
    base = {
        "job_ids": ids, "cv_id": "cv_geo", "constraints": {"ignore_location": True},
        "assessments": assessments, "limit": 20,
    }

    def flatten_groups(page: dict) -> list[dict]:
        return [c for grp in (page.get("groups") or {}).values() for c in grp]

    compact_cards: list[dict] = []
    cursor = None
    pages_info: list[dict] = []
    for _ in range(20):
        args = dict(base) if cursor is None else {"cursor": cursor}
        res = await mcp.call_tool("evaluate_jobs", args)
        assert _raw_bytes(res) <= MAX_6KB, _raw_bytes(res)
        page = _payload(res)
        assert {"total", "offset", "limit", "has_more"} <= set(page.keys())
        assert page["has_more"] == (page.get("next_offset") is not None)
        cards = flatten_groups(page)
        assert page["returned"] == len(cards)
        compact_cards.extend(cards)
        pages_info.append(page)
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
        assert cursor
    else:
        raise AssertionError("evaluate_jobs compact pagination did not finish")
    by_id = {c["job_id"]: c for c in compact_cards}
    assert set(by_id) == set(ids)
    assert len(compact_cards) == len(ids)
    assert pages_info[0]["total"] == len(ids)
    assert pages_info[-1]["has_more"] is False
    for c in compact_cards:
        for key in ("id", "job_id", "title", "company", "location", "match_score",
                    "verdict", "status", "url", "rationale", "hard_block",
                    "unknown_conditions", "match_confidence", "recommended"):
            assert key in c, (key, c)
        assert c["score_kind"] == "final_candidate_match"
        assert len(c["rationale"]) <= 200
    hard_id = next(i for i in ids if any(c["job_id"] == i and c["hard_block"] for c in compact_cards))
    unknown_id = next(i for i in ids if any(c["job_id"] == i and c["unknown_conditions"] for c in compact_cards))
    good_candidates = [
        c for c in compact_cards
        if c["job_id"] not in (hard_id, unknown_id) and c["match_score"] is not None
    ]
    assert good_candidates, "expected at least one scored final evaluation"
    unknown_card = by_id[unknown_id]
    assert unknown_card["hard_block"] is False and unknown_card["unknown_conditions"]
    assert by_id[hard_id]["hard_block"] is True and by_id[hard_id]["group"] == "excluded"

    # Full legacy view (compact=False) must expose the same IDs, scores and flags
    # plus the full evidence matrix / gates / verdicts.
    full_cards: list[dict] = []
    cursor = None
    full_pages: list[dict] = []
    for _ in range(30):
        args = {"compact": False, **base} if cursor is None else {"cursor": cursor}
        res = await mcp.call_tool("evaluate_jobs", args)
        page = _payload(res)
        if cursor is None:
            assert page["compact"] is False
        full_cards.extend(flatten_groups(page))
        full_pages.append(page)
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
        assert cursor
    else:
        raise AssertionError("evaluate_jobs full pagination did not finish")
    full_by_id = {c["job_id"]: c for c in full_cards}
    assert set(full_by_id) == set(by_id) == set(ids)
    full_verdicts = {v["job_id"]: v for v in (full_pages[0].get("verdicts") or [])}
    assert set(full_verdicts) == set(ids)
    matrix_count = 0
    for jid, full_card in full_by_id.items():
        card = by_id[jid]
        assert card["match_score"] == full_card["candidate_match"]
        assert card["group"] == full_card["group"] == full_verdicts[jid]["group"]
        assert card["hard_block"] == bool(full_card.get("hard_block") or (full_card.get("match") or {}).get("hard_block"))
        assert card["match_confidence"] == full_card.get("match_confidence")
        assert card["recommended"] == bool(full_card.get("recommended"))
        assert card["verdict"] == (
            full_card.get("match_category") or full_card.get("recommendation_tier")
            or (full_card.get("match") or {}).get("match_status")
        )
        matrix = (full_card.get("match") or {}).get("evidence_matrix") or []
        if matrix:
            matrix_count += 1
        full_unknown = [
            str(x)[:119] + "…" if len(str(x)) > 120 else str(x)
            for x in ((full_card.get("match") or {}).get("unknown_conditions") or [])[:3]
        ]
        assert card["unknown_conditions"] == full_unknown
        full_hb = [
            str(x)[:119] + "…" if len(str(x)) > 120 else str(x)
            for x in ((full_card.get("hard_block_reasons") or (full_card.get("match") or {}).get("hard_block_reasons") or [])[:2])
        ]
        assert card["hard_block_reasons"] == full_hb
    assert matrix_count >= 1, "full evaluation must preserve retrievable Evidence Matrix rows"
    assert full_pages[0].get("verdicts"), "full evaluation must still expose verdicts"
    assert any(r.get("job_id") for r in (full_pages[0].get("recommendations") or []))

    # Full job retrieval is unchanged.
    job = _payload(await mcp.call_tool("get_job", {
        "job_ids": [good_candidates[0]["job_id"]], "include_description": True,
    }))
    assert "Ground investigation" in (job.get("description") or "")


def _observation_set() -> list[dict]:
    obs = []
    for i in range(23):
        obs.append({
            "source": "indeed",
            "url": f"https://uk.indeed.com/viewjob?jk={0x1000000000000000 + i:016x}",
            "title": f"Observed Geologist {i}",
            "company": f"Observed Company {i} Ltd",
            "location_text": "Blackpool",
            "salary_raw": "£35,000 per year",
            "description": f"Graduate geology role {i} with ground investigation and logging. " * 6,
        })
    obs.append({"source": "indeed", "title": "Bad Row Missing URL/Description", "unknown_field": "x"})
    obs.append({"title": "Bad Row Missing Source"})
    return obs


async def test_compact_observations_paginate_without_loss_and_full_opt_out(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    mcp, _ = create_server(settings)
    observations = _observation_set()

    # First compact page exposes explicit pagination metadata and <=6 KB budget.
    first_res = await mcp.call_tool("submit_job_observations", {
        "observations": observations, "query": "Geologist", "limit": 8, "offset": 0,
    })
    assert _raw_bytes(first_res) <= MAX_6KB, _raw_bytes(first_res)
    first = _payload(first_res)
    assert first["stored"] == 23 and first["invalid"] == 2
    assert first["total"] == first["items_total"] == 25
    assert first["offset"] == 0 and first["limit"] == 8
    assert 1 <= len(first["items"]) <= 8
    assert first["has_more"] is True and first["next_offset"] == len(first["items"])
    assert first["compact"] is True
    for item in first["items"]:
        assert "status" in item and "verdict" in item
        if item.get("job_id"):
            for key in ("id", "job_id", "title", "company", "location", "match_score",
                        "verdict", "status", "url", "rationale"):
                assert key in item, (key, item)
            assert item["score_kind"] == "preliminary"
            assert len(item["rationale"]) <= 200

    # Continue by offset with the same observation batch (idempotent dedup); collect
    # stable item indices and all valid job IDs without omissions/duplicates.
    collected: dict[int, dict] = {it["index"]: it for it in first["items"]}
    offset = first["next_offset"]
    pages = 1
    while True:
        res = await mcp.call_tool("submit_job_observations", {
            "observations": observations, "query": "Geologist", "limit": 8, "offset": offset,
        })
        assert _raw_bytes(res) <= MAX_6KB
        page = _payload(res)
        assert page["total"] == 25 and page["offset"] == offset and page["limit"] == 8
        assert 1 <= len(page["items"]) <= 8
        for it in page["items"]:
            assert it["index"] not in collected
            collected[it["index"]] = it
        pages += 1
        if not page["has_more"]:
            assert page["has_more"] is False
            break
        offset = page["next_offset"]
        assert offset is not None and pages < 10
    assert set(collected) == set(range(25))
    compact_valid_ids = {it["job_id"] for it in collected.values() if it.get("job_id")}
    assert len(compact_valid_ids) == 23

    # Separate DB/server: legacy full observation response still returns every item
    # with detailed merge/conflict fields (no data loss when compact=False).
    full_dir = tmp_path / "full"
    full_dir.mkdir(parents=True, exist_ok=True)
    settings2 = _settings(full_dir)
    mcp2, _ = create_server(settings2)
    full = _payload(await mcp2.call_tool("submit_job_observations", {
        "observations": observations, "query": "Geologist", "compact": False,
    }))
    assert full["stored"] == 23 and full["invalid"] == 2
    assert len(full["items"]) == 25 and full["has_more"] is False
    full_valid_ids = {it["job_id"] for it in full["items"] if it.get("job_id")}
    assert full_valid_ids == compact_valid_ids
    assert all("match_type" in it and "merge_reason" in it for it in full["items"] if it.get("job_id"))
    assert any(it.get("error") for it in full["items"] if not it.get("job_id"))
