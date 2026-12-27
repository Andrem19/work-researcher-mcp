"""v0.5.15 finalization tests: confirmed application exclusion, possible repeat
warning (viewable, not confirmed), closed job exclusion, reserve promotion."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v0515_report_publication import (  # noqa: E402
    CV_DATA, _desc_data, _enrich_draft, _payload, _seed_search, _settings,
)

from work_researcher import persistence as db  # noqa: E402


def _job(jid: str, title: str = "Graduate Data Engineer", *, extra: dict | None = None,
         company: str = "Direct Employer Ltd") -> dict:
    return {
        "job_id": jid, "title": title, "rank": 1,
        "company": company,
        "description": _desc_data(title),
        "url": f"https://example.test/jobs/{jid}",
        "salary_raw": "£38,000 per year", "salary_min": 38000,
        "salary_max": 38000, "salary_period": "year",
        "extra": extra or {},
    }


@pytest.mark.asyncio
async def test_confirmed_application_excluded_reserve_promoted_possible_repeat_warned(
    tmp_path: Path,
) -> None:
    s = _settings(tmp_path)
    jobs = [
        _job("job_0_confirmed", "Graduate Data Engineer"),
        _job("job_0_closed", "Data Analyst", extra={"vacancy_closed": True},
             company="Closed Analytics Ltd"),
        {**_job("job_1_possible", "Graduate Data Engineer 2"),
         "source": "totaljobs", "source_job_id": "tj-998877",
         "url": "https://otherjobs.test/vacancy/tj-998877"},
        _job("job_2_data", "Data Engineer", company="Northern Data Works Ltd"),
        _job("job_3_data", "BI Analyst", company="Coastal Analytics Ltd"),
        _job("job_4_data", "ETL Developer", company="Lakeside Software Ltd"),
        _job("job_5_data", "Reporting Analyst", company="Fylde Metrics Ltd"),
        _job("job_6_data", "Database Developer", company="Ribble Systems Ltd"),
    ]
    mcp = await _seed_search(s, search_id="sch_hist", cv_id="cv_data", cv_text=CV_DATA,
                             role_domain="data_engineering", query="Data Engineer", jobs=jobs)
    async with db.connect(s.db_path) as conn:
        now = "2026-12-20T10:00:00+00:00"
        await conn.execute(
            """INSERT INTO applications
               (id, job_id, cv_id, status, created_at, updated_at, submitted_at, notes, evidence)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("app_hist_confirmed", "job_0_confirmed", "cv_data", "submitted",
             now, now, now, "already submitted", "{}"),
        )
        await conn.commit()

    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_hist"], "top_n": 10,
    }))
    assert prep["ok"], prep
    # 8 evaluated jobs; closed + confirmed excluded; 6 eligible -> top_n 10 takes all 6.
    assert "job_0_confirmed" not in prep["order"]
    assert "job_0_closed" not in prep["order"]
    assert "job_1_possible" in prep["order"]
    assert len(prep["order"]) == 6

    # Registry reasons/evidence for both final-stage exclusions.
    conn = __import__("sqlite3").connect(s.db_path)
    draft = json.loads(conn.execute(
        "SELECT payload FROM job_report_drafts WHERE draft_id=?", (prep["draft_id"],),
    ).fetchone()[0])
    ex_closed = next(r for r in draft["registry"] if r["job_id"] == "job_0_closed")
    assert ex_closed["disposition"] in ("excluded", "excluded_from_final")
    assert "закрыт" in ex_closed["reason"].lower() or "vacancy" in ex_closed["reason"].lower()
    assert ex_closed["evidence"]
    ex_conf = next(r for r in draft["registry"] if r["job_id"] == "job_0_confirmed")
    assert ex_conf["disposition"] in ("excluded", "excluded_from_final")
    assert "заявк" in ex_conf["reason"].lower()
    assert any("app_hist_confirmed" in json.dumps(e, ensure_ascii=False) for e in ex_conf["evidence"])
    assert prep["exclusions_from_initial_top"], prep["exclusions_from_initial_top"]
    assert any(x["job_id"] in ("job_0_confirmed", "job_0_closed")
               for x in prep["exclusions_from_initial_top"])

    # Possible repeat is viewable and carries an explicit non-confirmed warning.
    brief = next(j for j in prep["jobs"] if j["job_id"] == "job_1_possible")
    assert brief["possible_repeat"] is True
    assert "не подтверждена" in brief["history_warning_ru"]
    assert brief["must_confirm"] is True
    detail = _payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": prep["draft_id"], "job_ids": ["job_1_possible"],
        "include_descriptions": True, "include_matrix": True,
    }))
    j = detail["jobs"][0]
    assert j["possible_repeat"] is True
    assert j["history"]["possible_count"] >= 1
    assert j["history"]["confirmed_count"] == 0
    assert j["fields"].get("check_ru", "").lower().startswith("сначала уточнить")
    assert "подтверждённая заявка" not in " ".join(
        str(m.get("match_reason") or "") for m in j["history"]["possible_matches"]
    )
    # Enrich and publish: the warning text survives and the job is in the report.
    upd = await _enrich_draft(mcp, prep["draft_id"])
    assert upd.get("status") == "ready", upd
    detail2 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": prep["draft_id"], "job_ids": ["job_1_possible"],
    }))
    assert detail2["jobs"][0]["possible_repeat"] is True
    # Reserve promotion: confirm an initial-top eligible job was removed and a
    # later reserve filled the requested top 5.
    prep5 = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_hist"], "top_n": 5, "new_revision": True,
    }))
    assert prep5["ok"] and prep5["count"] == 5
    assert "job_0_confirmed" not in prep5["order"] and "job_0_closed" not in prep5["order"]
    assert any(x["job_id"] in ("job_0_confirmed", "job_0_closed")
               for x in prep5["exclusions_from_initial_top"])
    # At least one job outside the initial top entered the final top 5.
    conn2 = json.loads(conn.execute(
        "SELECT payload FROM job_report_drafts WHERE draft_id=?", (prep5["draft_id"],),
    ).fetchone()[0])
    entered = [
        js for js in conn2["jobs"].values()
        if (js.get("provenance") or {}).get("entered_from_position")
    ]
    assert entered, "reserve/near-boundary candidate should enter after exclusions"
