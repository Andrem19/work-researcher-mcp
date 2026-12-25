"""Stage 2 card 05 remediation: estimate abbreviation, placeholder salary, duplicate snapshot IDs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard
from work_researcher.evaluation import _extract_salary
from work_researcher.server import _encode_cursor, create_server
from work_researcher.textutils import job_hash, now_iso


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
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"
    return s


async def _insert_job(conn, jid: str, chash: str, *, title: str, company: str,
                      salary_raw: str = "Pay not provided", salary_min: float | None = None,
                      salary_max: float | None = None, extra: dict | None = None) -> None:
    await conn.execute(
        """INSERT INTO jobs (id, content_hash, first_seen, last_seen, source, source_job_id,
               url, apply_url, title, company, location_text, salary_raw, salary_min,
               salary_max, salary_period, contract_type, work_from_home, description,
               posted_at, fetched_at, latitude, longitude, extra)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            jid, chash, now_iso(), now_iso(), "indeed", chash[:8],
            f"https://example.test/jobs/{jid}", f"https://example.test/jobs/{jid}",
            title, company, "Warrington WA5", salary_raw, salary_min, salary_max,
            "year", None, None, "Job description.", now_iso(), now_iso(), 53.39, -2.59,
            json.dumps(extra or {}, ensure_ascii=False),
        ),
    )


async def test_glassdoor_est_abbreviation_is_aggregator_estimate(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    mcp, _ = create_server(settings)
    res = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "glassdoor",
            "url": "https://www.glassdoor.co.uk/job-listing/core-logging-geologist-natural-power",
            "title": "Core Logging Geologist",
            "company": "Natural Power",
            "location": "United Kingdom",
            "salary": "£40k - £45k (Glassdoor Est.)",
            "description": ("Permanent field-based core logging geologist role; UK-wide travel "
                            "required with overnight stays; full driving licence."),
        }],
        "query": "geology",
    }))
    assert res["stored"] == 1 and res["invalid"] == 0
    jid = res["items"][0]["job_id"]
    job = _payload(await mcp.call_tool("get_job", {"job_ids": [jid]}))
    assert job["salary_source"] == "aggregator_estimate"

    parsed = _extract_salary(
        {"salary_raw": "£40k - £45k (Glassdoor Est.)", "salary_min": 40000.0,
         "salary_max": 45000.0, "salary_period": "year",
         "extra": json.dumps({"salary_source": "advertised"})},
        "",
    )
    assert parsed["source"] == "aggregator_estimate"

    async with db.connect(settings.db_path) as conn:
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": "/tmp/Candidate_CV_Engineering_Geology.docx",
            "full_text": "BSc Geology. Full clean UK driving licence. Field-based logging.",
            "tags": "['geology']", "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()
    ev = _payload(await mcp.call_tool("evaluate_jobs", {
        "cv_id": "cv_geo",
        "job_ids": [jid],
        "constraints": {"mandatory": {
            "field_min_salary": 35000, "field_strict_gt": True,
            "field_requires_expenses": True,
        }},
        "compact": False,
    }))
    cards = [c for grp in (ev.get("groups") or {}).values() for c in grp]
    assert len(cards) == 1, ev
    gates = {g["gate"]: g for g in cards[0]["gates"]}
    assert gates["field_salary"]["status"] == "unknown"


async def test_placeholder_salary_raw_upgraded_even_with_existing_numeric_range(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    chash = job_hash("Geotechnical Engineer", "Igne Group Ltd", "Warrington WA5", 35000.0)
    jid = f"job_{chash[:16]}"
    async with db.connect(settings.db_path) as conn:
        await _insert_job(
            conn, jid, chash, title="Geotechnical Engineer", company="Igne Group Ltd",
            salary_raw="Pay not provided", salary_min=35000.0, salary_max=40000.0,
            extra={"salary_source": "employer", "work_mode": "field"},
        )
        card = JobCard(
            source="cv-library",
            url="https://www.cv-library.co.uk/job/225925283/geotechnical-engineer",
            title="Geotechnical Engineer",
            company="Igne Group Ltd",
            location_text="Warrington WA5",
            salary_raw="£35,000 - £40,000 per annum",
            salary_min=35000.0,
            salary_max=40000.0,
            salary_period="year",
            description="Travel required. £35,000 - £40,000 per annum depending on experience.",
            extra={"salary_source": "advertised"},
        )
        await db.upsert_jobs(conn, [card])
        await conn.commit()
    con = sqlite3.connect(settings.db_path)
    row = con.execute("SELECT salary_raw, salary_min, salary_max, extra FROM jobs WHERE id=?", (jid,)).fetchone()
    con.close()
    assert row[0] == "£35,000 - £40,000 per annum"
    assert row[1] == 35000.0 and row[2] == 40000.0
    assert json.loads(row[3])["salary_source"] == "advertised"


async def test_duplicate_snapshot_order_ids_are_deduplicated(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    j1, j2 = "job_1111111111111111", "job_2222222222222222"
    sid = "sch_dup"
    async with db.connect(settings.db_path) as conn:
        await _insert_job(conn, j1, "1111111111111111", title="Geologist One",
                          company="Geo One Ltd")
        await _insert_job(conn, j2, "2222222222222222", title="Geologist Two",
                          company="Geo Two Ltd")
        await conn.execute(
            "INSERT INTO searches (id, created_at, query, params, stats) VALUES (?,?,?,?,?)",
            (sid, now_iso(), "geologist", json.dumps({"query": "geologist", "location": "UK"}),
             json.dumps({"providers": {}, "coverage": []})),
        )
        await db.add_search_results(conn, sid, [
            (j1, 60.0, 1, 0, "seen_before"),
            (j2, 50.0, 2, 0, "seen_before"),
        ])
        await conn.execute(
            "INSERT INTO response_snapshots (id, kind, payload, created_at) VALUES (?,?,?,?)",
            ("snap_dup", "search_order", json.dumps({
                "search_id": sid, "order": [j1, j1, j2],
                "scope": "search_page", "overall_total": 2,
            }), now_iso()),
        )
        await conn.commit()
    mcp, _ = create_server(settings)
    cursor = _encode_cursor({"search_id": sid, "offset": 0, "snap": "snap_dup"})
    out = _payload(await mcp.call_tool("search_jobs", {"cursor": cursor}))
    assert [r["job_id"] for r in out["results"]] == [j1, j2]
    assert out["returned"] == 2
    assert out["page_total"] == 2
    assert out["has_more"] is False
