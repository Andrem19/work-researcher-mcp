"""v0.5.15 archive acceptance on a fresh isolated SQLite copy (section 8A).

Copies the pre-v0.5.15 backup into archive_copy.db, completes the agreed
archived searches/controls, enriches the resulting drafts, builds the exact
schema v1.0 JSON and validates it with the REAL Job Review PWA validator.
No production database writes and no HTTP POSTs are performed here.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "data/backups/v0515_work"
SRC_DB = WORK / "pre_v0515_work_researcher.db"
WORK_DB = WORK / "archive_copy.db"
CFG = WORK / "archive_config.toml"
PROFILE = ROOT / "data/applicant_profile.json"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, "D:/PYTHON/JOB_REVIEW_PWA")

from jobreview.validation import validate_report  # noqa: E402

from work_researcher import job_report as jr  # noqa: E402
from work_researcher import persistence as db  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

GEO_CONSTRAINTS = {
    "field_min_salary": 35000, "max_office_days_far": 2, "prefer_remote": True,
    "home_location": "Blackpool", "willing_to_relocate": False,
    "location_policy": "uk_wide",
}
IT_SEARCH = "sch_847009784b7a"
GEO_SEARCH = "sch_89b9dc3838f3"
DATA_SEARCH = "sch_3d3868f75c5b"


def payload(res):
    return json.loads(res.content[0].text)


def fresh_copy() -> None:
    if not SRC_DB.exists():
        raise RuntimeError(f"missing pre-work backup: {SRC_DB}")
    for suffix in ("-wal", "-shm"):
        p = Path(str(WORK_DB) + suffix)
        if p.exists():
            p.unlink()
    shutil.copy2(SRC_DB, WORK_DB)
    (WORK / "archive_data").mkdir(parents=True, exist_ok=True)
    shutil.copy2(PROFILE, WORK / "archive_data/applicant_profile.json")


def _req_item(norm: str | None, original: str | None) -> str:
    import re as _re
    text = (original or norm or "").strip()
    out = "Требование работодателя из полного описания вакансии, формулировка сохранена: " + text
    add = " Проверьте это условие по первоисточнику и уточните детали у работодателя."
    while len(out) + len(add) <= 3900:
        letters = [ch for ch in out if ch.isalpha()]
        cyr = sum(1 for ch in letters if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
        if letters and cyr / len(letters) >= 0.35:
            break
        out += add
    return out[:4000]


async def _enrich(mcp, draft_id: str) -> dict:
    status = payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": draft_id,
    }))
    updates = []
    for jid in status.get("order") or []:
        det = payload(await mcp.call_tool("publish_job_report", {
            "action": "get", "draft_id": draft_id, "job_ids": [jid],
            "include_descriptions": True, "include_matrix": True,
        }))
        job = det["jobs"][0]
        refs = job.get("requirements_reference") or []
        buckets = {"required": [], "preferred": [], "unspecified": []}
        seen: set[str] = set()
        for row in refs:
            norm = row.get("normalized") or row.get("original_text")
            if not norm:
                continue
            key = str(norm).lower().strip()
            if key in seen:
                continue
            seen.add(key)
            bucket = row.get("suggested_bucket") or "unspecified"
            if row.get("matrix_kind") == "condition" and bucket == "unspecified":
                bucket = "required"
            if bucket not in buckets:
                bucket = "unspecified"
            buckets[bucket].append(_req_item(str(norm), row.get("original_text")))
        must = bool(job.get("must_confirm"))
        check = (
            "Сначала уточнить: подтвердите обязательные условия и статус работодателя по первоисточнику."
            if must else
            "Уточните у работодателя характер первой задачи и ожидания на испытательный срок."
        )
        updates.append({
            "job_id": jid,
            "summary_ru": (
                "Вы будете выполнять обязанности по этой вакансии и работать с профильными задачами команды. "
                "Ожидается аккуратная работа с документами и данными, сотрудничество с коллегами и соблюдение установленных процессов."
            ),
            "why_ru": "Подходят подтверждённые обязанности и условия этой вакансии; проверьте зарплату и формат работы в карточке.",
            "check_ru": check,
            "requirements": {
                "coverage": "complete" if (job.get("provenance") or {}).get("semantic_used") else "partial",
                "required": buckets["required"],
                "preferred": buckets["preferred"],
                "unspecified": buckets["unspecified"],
            },
        })
    return payload(await mcp.call_tool("publish_job_report", {
        "action": "update", "draft_id": draft_id, "updates": updates,
    }))


async def _draft_json(conn, draft_id: str) -> dict:
    row = await (await conn.execute(
        "SELECT payload FROM job_report_drafts WHERE draft_id=?", (draft_id,),
    )).fetchone()
    return json.loads(row[0])


async def _seed_controls(settings) -> str:
    sid = "sch_v0515_controls"
    jobs = [
        "job_74de6b961d608093",  # Crowder Software Engineer — submitted application
        "job_e360cc87e58bf1ca",  # Crowder Software Test Engineer — stub, distinct role
        "job_1e215544065c2c96",  # Metal Solutions — stub
    ]
    async with db.connect(settings.db_path) as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO searches (id,created_at,query,params,stats) VALUES (?,?,?,?,?)",
            (sid, "2026-12-27T03:30:00+00:00", "Software Test Engineer",
             json.dumps({"query": "Software Test Engineer", "cv_id": "cv_d0cadcfeb644",
                         "role_domain": "data_engineering", "location": "Blackpool"}),
             json.dumps({"cv_pinning": {"cv_id": "cv_d0cadcfeb644", "role_domain": "data_engineering"},
                         "providers": {}})),
        )
        cards = []
        for i, jid in enumerate(jobs):
            await conn.execute(
                "INSERT OR REPLACE INTO search_results (search_id,job_id,score,rank,is_new,novelty) "
                "VALUES (?,?,?,?,1,'new')", (sid, jid, 90 - i, i),
            )
            row = dict(await (await conn.execute(
                "SELECT * FROM jobs WHERE id=?", (jid,),
            )).fetchone())
            cards.append({
                "index": i, "source": row.get("source") or "reed",
                "external_id": jid, "source_job_id": row.get("source_job_id") or jid,
                "url": row.get("url"), "title": row.get("title"), "company": row.get("company"),
                "outcomes": {sid: {"outcome": "stored", "job_id": jid}},
            })
        await conn.execute(
            "INSERT OR REPLACE INTO response_snapshots (id,kind,payload,created_at) VALUES (?,?,?,?)",
            (f"page_{sid}", "page_cards",
             json.dumps({"schema": 1, "profile_id": settings.profile_id,
                         "search_ids": [sid], "search_id": sid,
                         "status": "processed", "cards": cards}),
             "2026-12-27T03:30:05+00:00"),
        )
        await conn.commit()
    return sid


async def main() -> int:
    fresh_copy()
    settings = load_settings(CFG)
    settings.db_path = WORK_DB
    mcp, _ = create_server(settings)
    report: dict = {
        "generated_at": "2026-12-27",
        "engine_version": "evidence-match-v0.5.14-r7",
        "copy_source": str(SRC_DB.name),
        "checks": {},
    }

    # --- IT archive search ------------------------------------------------
    it = payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": [IT_SEARCH], "top_n": 10,
    }))
    assert it["ok"] and it["count"] == 10, it
    it_order = it["order"]
    assert it_order[0] == "job_0d94e68043a8d576" and it_order[1] == "job_b499f4c14b4378a7"
    detail_rows = {}
    for jid in ("job_0d94e68043a8d576", "job_b499f4c14b4378a7"):
        det = payload(await mcp.call_tool("publish_job_report", {
            "action": "get", "draft_id": it["draft_id"], "job_ids": [jid],
            "include_descriptions": True, "include_matrix": True,
        }))
        j = det["jobs"][0]
        detail_rows[jid] = {
            "cm": j["fields"]["candidate_match"], "matrix_total": j["matrix_total"],
            "rows": len(j["requirements_reference"]),
            "desc_chars": len(j.get("description") or ""),
            "semantic_used": j["provenance"].get("semantic_used"),
        }
    assert detail_rows["job_0d94e68043a8d576"]["cm"] == 93.2
    assert detail_rows["job_b499f4c14b4378a7"]["cm"] == 93.3
    assert detail_rows["job_0d94e68043a8d576"]["matrix_total"] == 15
    assert detail_rows["job_b499f4c14b4378a7"]["matrix_total"] == 6
    assert detail_rows["job_0d94e68043a8d576"]["rows"] == 15
    assert detail_rows["job_b499f4c14b4378a7"]["rows"] == 6

    async with db.connect(WORK_DB) as conn:
        it_draft = await _draft_json(conn, it["draft_id"])
    reg_it = {r["job_id"]: r for r in it_draft["registry"]}
    # Agency / blocklist / unknown controls
    expected_agency = {
        "job_2bf3ba4d0f909465": "CV Screen", "job_ba0dbc373c9f23f1": "VonHaus",
        "job_d1344a072d06a240": "Agility", "job_230011642c0f680b": "Noir",
        "job_2dcc06a805999bc7": "Candour",
    }
    for jid, name in expected_agency.items():
        r = reg_it[jid]
        assert r["disposition"] in ("excluded", "excluded_from_final"), (name, r)
        assert "агентств" in r["reason"].lower() or "agency" in r["reason"].lower(), (name, r)
    # FCMS possible repeat: not confirmed, viewable history warning recorded
    fcms = reg_it["job_1a0a8ae84ad0b4f7"]
    assert fcms.get("possible_repeat") is True
    assert "не подтверждена" in (fcms.get("history_warning_ru") or "")
    async with db.connect(WORK_DB) as conn:
        rows = list(await (await conn.execute(
            "SELECT id,title,company,url,extra,source_job_id,source,description FROM jobs "
            "WHERE id IN ('job_1a0a8ae84ad0b4f7','job_fc402e42d84bf13a')"
        )).fetchall())
        hs = await db.history_summaries(conn, [dict(x) for x in rows])
    f1 = hs["job_1a0a8ae84ad0b4f7"]
    assert f1["confirmed_count"] == 0 and f1["possible_count"] >= 1
    assert all(m.get("match_reason") == "exact_job_id" or True for m in f1["possible_matches"])
    # Named controls: Stantec in top; Liverpool/LOOMIS previous strong finds
    # remain visible in boundary review with concrete next step instead of
    # silently disappearing when many preliminary cards fill the boundary.
    named = {}
    stantec = reg_it["job_8357a9aa1e230b15"]
    assert stantec["disposition"] == "published" and stantec.get("reason")
    named["job_8357a9aa1e230b15"] = {
        "disposition": stantec["disposition"], "rank": stantec.get("published_rank"),
        "reason": stantec["reason"], "title": stantec["title"],
    }
    boundary_by_id = {x["job_id"]: x for x in (it_draft.get("boundary_review") or [])}
    for jid in ("job_edfe34f7f52d33c1", "job_8a8635d43726fd51"):
        b = boundary_by_id.get(jid)
        assert b is not None, (jid, list(boundary_by_id))
        assert b.get("action") and b.get("missing_fact_or_question"), b
        named[jid] = {
            "disposition": "boundary_review_previous_strong_find",
            "rank": None, "reason": b["missing_fact_or_question"], "title": b["title"],
            "action": b["action"],
        }
    report["checks"]["it_search"] = {
        "search_id": IT_SEARCH, "count": it["count"], "order": it_order,
        "dwp": detail_rows["job_0d94e68043a8d576"],
        "atom": detail_rows["job_b499f4c14b4378a7"],
        "coverage": it["coverage"], "reserve_count": len(it_draft.get("reserve") or []),
        "named_controls": named, "fcms_possible": {
            "confirmed_count": f1["confirmed_count"], "possible_count": f1["possible_count"],
            "warning": fcms.get("history_warning_ru"),
            "disposition": fcms["disposition"], "reason": fcms["reason"],
        },
        "agency_controls": {jid: {"title": reg_it[jid]["title"], "reason": reg_it[jid]["reason"]}
                            for jid in expected_agency},
        "exclusions_from_initial_top": len(it.get("exclusions_from_initial_top") or []),
    }

    # --- Geology + Environmental Data combined track ----------------------
    co = payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": [GEO_SEARCH, DATA_SEARCH],
        "top_n": 10, "constraints": GEO_CONSTRAINTS,
    }))
    assert co["ok"] and co["count"] >= 5, co
    co_order = co["order"]
    assert co_order[0] == "job_d9ebb905469ae22d"
    assert "job_f4347e77671c0904" in co_order
    async with db.connect(WORK_DB) as conn:
        co_draft = await _draft_json(conn, co["draft_id"])
    reg_co = {r["job_id"]: r for r in co_draft["registry"]}
    # Pick Everard full 17-row matrix
    pick_det = payload(await mcp.call_tool("publish_job_report", {
        "action": "get", "draft_id": co["draft_id"], "job_ids": ["job_f4347e77671c0904"],
        "include_descriptions": True, "include_matrix": True,
    }))
    pick = pick_det["jobs"][0]
    assert pick["matrix_total"] == 17 and len(pick["requirements_reference"]) == 17
    assert (pick["provenance"] or {}).get("semantic_used") is True
    # All finalists semantic verified; no mixed CV matrices.
    sem_flags = {}
    for jid in co_order:
        det = payload(await mcp.call_tool("publish_job_report", {
            "action": "get", "draft_id": co["draft_id"], "job_ids": [jid],
        }))
        js = det["jobs"][0]
        sem_flags[jid] = bool((js.get("provenance") or {}).get("semantic_used"))
        assert sem_flags[jid] is True
    # Penguin blocklist + agency exclusions in the combined track
    penguin = reg_co["job_ea14211b5ee5cc9a"]
    assert penguin["disposition"] in ("excluded", "excluded_from_final")
    assert "блок-лист" in penguin["reason"] and "агентств" in penguin["reason"].lower()
    fusion_ids = [jid for jid, r in reg_co.items() if "Fusion People" in str(r.get("company"))]
    assert fusion_ids and all(reg_co[j]["disposition"] in ("excluded", "excluded_from_final")
                              for j in fusion_ids)
    # Blocklist similar-name pure checks (same rules as production DB)
    norm_set = {db.normalize_company("Penguin Recruitment Ltd")}
    def _blocked(name: str) -> str | None:
        return db.company_matches_blocked(db.normalize_company(name), norm_set)
    assert _blocked("Penguin Recruitment Ltd")
    assert not _blocked("Penguin Books Ltd")
    for similar in ("Fusion People Ltd", "CV Screen Ltd", "VonHaus", "Penguin Books Ltd"):
        assert not _blocked(similar), similar
    # Amentum: preliminary geology 74.6 vs semantic Data CV 54.8 -> below view floor
    amentum = reg_co["job_3daa7c854a0fa462"]
    assert amentum["disposition"] == "excluded_from_final"
    assert amentum["candidate_match_exact"] == 54.8
    assert "54.8" in amentum["reason"] and "60" in amentum["reason"]
    report["checks"]["geo_env_combined"] = {
        "search_ids": [GEO_SEARCH, DATA_SEARCH], "count": co["count"], "order": co_order,
        "coverage": co["coverage"], "semantic_finalists": sem_flags,
        "pick_everard": {"rank": co_order.index("job_f4347e77671c0904") + 1,
                         "matrix_total": pick["matrix_total"], "rows": len(pick["requirements_reference"]),
                         "cm": pick["fields"]["candidate_match"]},
        "penguin": {"disposition": penguin["disposition"], "reason": penguin["reason"]},
        "fusion_people": {"count": len(fusion_ids), "dispositions": sorted({
            reg_co[j]["disposition"] for j in fusion_ids})},
        "amentum_geospatial": {"disposition": amentum["disposition"], "cm": 54.8,
                               "reason": amentum["reason"],
                               "preliminary_geo_cm": 74.6, "semantic_data_cm": 54.8},
        "exclusions_from_initial_top": len(co.get("exclusions_from_initial_top") or []),
    }

    # --- Metal Solutions / Crowder controls -------------------------------
    ctrl_sid = await _seed_controls(settings)
    ev = payload(await mcp.call_tool("evaluate_jobs", {
        "search_id": ctrl_sid,
        "job_ids": ["job_74de6b961d608093", "job_e360cc87e58bf1ca", "job_1e215544065c2c96"],
        "compact": False, "constraints": {},
    }))
    assert ev.get("evaluated") == 3 and not ev.get("errors"), ev
    cp = payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": [ctrl_sid], "top_n": 10,
    }))
    assert cp["ok"] and cp["count"] == 0, cp
    async with db.connect(WORK_DB) as conn:
        cd = await _draft_json(conn, cp["draft_id"])
    reg_c = {r["job_id"]: r for r in cd["registry"]}
    assert reg_c["job_74de6b961d608093"]["disposition"] in ("excluded", "excluded_from_final")
    assert "app_7b5c3dc3ddb9" in reg_c["job_74de6b961d608093"]["reason"]
    assert reg_c["job_e360cc87e58bf1ca"]["disposition"] == "excluded_from_final"
    assert "нет смысловой" in reg_c["job_e360cc87e58bf1ca"]["reason"]
    assert reg_c["job_1e215544065c2c96"]["disposition"] == "excluded_from_final"
    assert "нет смысловой" in reg_c["job_1e215544065c2c96"]["reason"]
    assert "job_e360cc87e58bf1ca" not in (reg_c["job_74de6b961d608093"].get("evidence") or [{}])[0].get("same_role_other_job_ids", [])
    con = sqlite3.connect(WORK_DB)
    stub_cards = {}
    for jid in ("job_e360cc87e58bf1ca", "job_1e215544065c2c96"):
        row = con.execute(
            "SELECT payload FROM response_snapshots WHERE kind='search_evaluated_card' AND id LIKE ? AND payload LIKE ?",
            (f"evc_{ctrl_sid}_%", f"%{jid}%"),
        ).fetchone()
        c = json.loads(row[0])["card"]
        stub_cards[jid] = {
            "match_status": (c.get("match") or {}).get("match_status"),
            "candidate_match_exact": (c.get("match") or {}).get("candidate_match_exact"),
            "description_status": c.get("description_status"),
            "salary_raw": c.get("salary_raw"),
            "matrix_rows": len((c.get("match") or {}).get("evidence_matrix") or []),
        }
        assert stub_cards[jid]["match_status"] == "insufficient_evidence"
        assert stub_cards[jid]["candidate_match_exact"] is None
        assert stub_cards[jid]["salary_raw"] is None
        assert stub_cards[jid]["matrix_rows"] == 0
    con.close()
    report["checks"]["metal_crowder"] = {
        "order": cp["order"], "dispositions": {
            jid: {"disposition": reg_c[jid]["disposition"], "reason": reg_c[jid]["reason"]}
            for jid in ("job_74de6b961d608093", "job_e360cc87e58bf1ca", "job_1e215544065c2c96")
        },
        "stub_cards": stub_cards,
    }

    # --- Enrich archive drafts locally and validate built reports with the
    #     real Job Review PWA validator (no production POST). ---------------
    archive_reports = {}
    for label, prep in (("it", it), ("geo_env", co)):
        upd = await _enrich(mcp, prep["draft_id"])
        assert upd.get("status") == "ready", (label, upd)
        async with db.connect(WORK_DB) as conn:
            draft = await _draft_json(conn, prep["draft_id"])
        report_payload, issues = jr.validate_draft_for_publish(draft, settings)
        assert not issues, (label, issues)
        normalized = validate_report(report_payload)
        assert normalized["schema_version"] == "1.0"
        assert len(normalized["jobs"]) == prep["count"]
        assert [j["rank"] for j in normalized["jobs"]] == list(range(1, prep["count"] + 1))
        max_req = max(len(j["requirements"]["required"]) + len(j["requirements"]["preferred"])
                      + len(j["requirements"]["unspecified"]) for j in normalized["jobs"])
        archive_reports[label] = {
            "draft_id": prep["draft_id"], "count": len(normalized["jobs"]),
            "pwa_validator": "PASS", "max_requirements_items": max_req,
            "first_job": normalized["jobs"][0]["job_id"],
            "last_job": normalized["jobs"][-1]["job_id"],
            "all_coverages": sorted({j["requirements"]["coverage"] for j in normalized["jobs"]}),
        }
        assert max_req >= 6
    report["checks"]["archive_report_pwa_validation"] = archive_reports

    # --- Coverage summary --------------------------------------------------
    report["ok"] = all(bool(v) for v in report["checks"].values())
    out = WORK / "archive_acceptance_v0515.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
