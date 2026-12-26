"""v0.5.14 historical acceptance replay on an isolated SQLite copy.

Reproduces the two 26.12.2026 searches, evaluates the complete preliminary
deep-review queue plus the old focus cards and stored control jobs with the
fixed engine, and records old vs fixed vs threshold-only comparison data.

No production DB writes: the source backup is copied to a working DB and the
MCP server is pointed at that copy with automatic CV sync disabled.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from work_researcher import evaluation, selection  # noqa: E402
from work_researcher.config import load_settings  # noqa: E402
from work_researcher.evidence_match import ENGINE_VERSION  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

DEFAULT_SOURCE = ROOT / "data/backups/pre_v0514_20261226-220124/work_researcher.db"
DEFAULT_WORK = ROOT / "data/backups/v0514_analysis/history_replay_work.db"
DEFAULT_OUT = ROOT / "data/backups/v0514_analysis/historical_acceptance.json"
BASELINE = ROOT / "data/backups/v0514_baseline_results.json"
SEARCHES = ("sch_28e745134a4b", "sch_077867670750")
CV_BY_SEARCH = {
    "sch_28e745134a4b": "cv_d0cadcfeb644",
    "sch_077867670750": "cv_81b64b72e573",
}
# Mandatory control IDs (public job records from the saved datasets), grouped
# by the CV/role domain of their original search so an off-domain evaluation
# (e.g. a DevOps advert under the geology query) is never used to contaminate
# the other search's owner ranking.
DATA_CONTROL_IDS = [
    "job_8357a9aa1e230b15", "job_940ef066d0796221", "job_90ca2f7187a78223",
    "job_d1a759309474d330", "job_b499f4c14b4378a7", "job_1e215544065c2c96",
    "job_e360cc87e58bf1ca", "job_74de6b961d608093", "job_edfe34f7f52d33c1",
    "job_e2b236c64d39844f", "job_f9a81cf3642bfe0c", "job_0d94e68043a8d576",
    "job_64a38a25fc24a765", "job_ee7f959b39596401", "job_7ffe8fbbaabdbe50",
    "job_39764913107a4483", "job_443692421d1d29b3",
]
GEO_CONTROL_IDS = [
    "job_36c4e6e786d078e8", "job_d7a944e2c97f006c", "job_d9ebb905469ae22d",
    "job_95241a83fbf92360", "job_a06d4cc85913ac75", "job_5011946dc9cac99b",
    "job_7fc09f283dc492ad", "job_0e32de08e8e6314d", "job_1f842bb287c12cbc",
    "job_97ce8dfeb00169d8", "job_481518acacc52491", "job_9e59d744855e2227",
]
CONTROL_IDS_BY_SEARCH = {
    "sch_28e745134a4b": DATA_CONTROL_IDS,
    "sch_077867670750": GEO_CONTROL_IDS,
}
CONTROL_IDS = DATA_CONTROL_IDS + GEO_CONTROL_IDS


def payload(res):
    return json.loads(res.content[0].text)


def fresh_copy(source: Path, work: Path) -> None:
    work.parent.mkdir(parents=True, exist_ok=True)
    if work.exists():
        work.unlink()
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(work))
    src.backup(dst)
    dst.close()
    src.close()


def read_sqlite(path: Path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def original_constraints(source: Path, search_id: str) -> dict:
    con = read_sqlite(source)
    best = None
    for row in con.execute(
        "SELECT created_at,payload FROM response_snapshots WHERE kind='evaluation' ORDER BY created_at",
    ):
        try:
            d = json.loads(row["payload"])
        except Exception:
            continue
        if d.get("search_id") != search_id:
            continue
        cu = d.get("constraints_used")
        if isinstance(cu, dict) and cu:
            best = cu
    con.close()
    if not best:
        raise RuntimeError(f"no original constraints found for {search_id}")
    defaults = {"daily_commute_miles", "occasional_commute_miles", "max_office_days_far"}
    out = {"mandatory": {}, "preferences": {}, "defaults": {}}
    for k, v in best.items():
        if k == "prefer_remote":
            out["preferences"][k] = v
        elif k in defaults:
            out["mandatory"][k] = v
        else:
            out["mandatory"][k] = v
    return out


def load_saved_assessments() -> dict[tuple[str, str], dict]:
    out: dict[tuple[str, str], dict] = {}
    paths = sorted(
        glob.glob(str(ROOT / "data/backups/plan_*.json")),
        key=lambda p: Path(p).stat().st_mtime,
    )
    for path in paths:
        try:
            calls = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(calls, list):
            calls = [calls]
        for call in calls:
            if not isinstance(call, dict):
                continue
            args = call.get("arguments") or {}
            ass = args.get("assessments") if isinstance(args, dict) else None
            sid = str(args.get("search_id") or "")
            if isinstance(ass, dict):
                for jid, val in ass.items():
                    if isinstance(val, dict):
                        out[(sid, jid)] = val
    return out


def load_old_cards(source: Path) -> dict[str, dict]:
    con = read_sqlite(source)
    found: dict[str, dict] = {}
    for row in con.execute(
        "SELECT created_at,payload FROM response_snapshots WHERE kind='evaluation' ORDER BY created_at",
    ):
        try:
            d = json.loads(row["payload"])
        except Exception:
            continue
        for g in (d.get("groups") or {}).values():
            for c in g:
                jid = c.get("job_id")
                eng = str((c.get("match") or {}).get("match_engine_version")
                          or c.get("match_engine_version") or "")
                if not jid or eng.startswith("evidence-match-v0.5.14"):
                    continue
                m = c.get("match") or {}
                found[jid] = {
                    "at": row["created_at"], "engine": eng, "search_id": d.get("search_id"),
                    "job_id": jid, "title": c.get("title"), "company": c.get("company"),
                    "cv_id": c.get("cv_id"), "cm": c.get("candidate_match"),
                    "cm_exact": c.get("candidate_match_exact"),
                    "ov": c.get("opportunity_value"), "potential": c.get("opportunity_potential"),
                    "status": c.get("match_status"), "group": c.get("group"),
                    "category": c.get("match_category"), "recommended": c.get("recommended"),
                    "confidence": c.get("match_confidence"),
                    "hard_block": c.get("hard_block"),
                    "uncompensable_gaps": m.get("uncompensable_gaps") or [],
                    "semantic_used": m.get("semantic_used"),
                    "reason": c.get("recommendation_reason"),
                    "gates": {g0.get("gate"): g0.get("status") for g0 in c.get("gates") or []},
                }
    con.close()
    return found


def old_variant_category(card: dict, *, variant: bool) -> tuple[str, bool, str]:
    """Demonstration-only threshold lowering on v0.5.13 evaluated focus cards:
    Strong 85, Strategic 75 @ OV 75; all remaining thresholds/logic unchanged."""
    if card.get("hard_block"):
        return "hard_block", False, "Hard Block"
    status = str(card.get("status") or "")
    if status != "evaluated":
        return status or "insufficient_evidence", False, f"not evaluated final ({status})"
    confidence = str(card.get("confidence") or "low")
    if confidence == "low":
        return "low", False, "confidence Low"
    if card.get("uncompensable_gaps"):
        return "low", False, "confirmed core gap"
    cm = card.get("cm_exact")
    ov = card.get("ov")
    if cm is None or ov is None:
        return "insufficient_evidence", False, "missing score"
    if variant:
        excellent, strong, strat_min, strat_opp = 95.0, 85.0, 75.0, 75.0
    else:
        excellent, strong, strat_min, strat_opp = 95.0, 90.0, 80.0, 85.0
    if cm >= excellent:
        return "excellent", True, "Excellent Match"
    if cm >= strong:
        return "strong", True, "Strong Match"
    if cm >= strat_min and ov >= strat_opp:
        return "strategic", True, "Strategic Opportunity"
    return "low", False, "below threshold"


def new_card_summary(card: dict) -> dict:
    m = card.get("match") or {}
    ready, status_ru, question = selection.readiness_for_card(card)
    return {
        "job_id": card.get("job_id"), "title": card.get("title"),
        "company": card.get("company"), "location": card.get("location_text"),
        "source": card.get("source"), "url": card.get("url"),
        "salary": card.get("salary_raw"), "salary_source": card.get("salary_source"),
        "salary_annual_min": card.get("salary_annual_min"),
        "salary_annual_max": card.get("salary_annual_max"),
        "base_salary_confirmed": card.get("base_salary_confirmed"),
        "location_options": card.get("location_options"),
        "work_mode": card.get("work_mode"),
        "cm": card.get("candidate_match"), "cm_exact": card.get("candidate_match_exact"),
        "cm_band": card.get("candidate_match_band"),
        "ov": card.get("opportunity_value"), "ov_confirmed": card.get("opportunity_confirmed"),
        "ov_potential": card.get("opportunity_potential"),
        "ov_confidence": card.get("opportunity_confidence"),
        "ranking_score": card.get("ranking_score"),
        "match_category": card.get("match_category"), "recommended": card.get("recommended"),
        "view_eligible": card.get("view_eligible"), "ready_to_apply": ready,
        "status_ru": status_ru, "question_ru": question,
        "semantic_used": m.get("semantic_used"), "confidence": m.get("confidence"),
        "description_status": card.get("description_status"),
        "hard_block": card.get("hard_block"), "group": card.get("group"),
        "classification_contradiction": card.get("classification_contradiction"),
        "recommendation_reason": card.get("recommendation_reason"),
        "excluded_reasons": card.get("excluded_reasons"),
        "unknowns": (card.get("unknowns") or [])[:4],
        "gates": {g.get("gate"): g.get("status") for g in card.get("gates") or []},
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=str(DEFAULT_SOURCE))
    ap.add_argument("--work", default=str(DEFAULT_WORK))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    source, work, out_path = Path(args.source), Path(args.work), Path(args.out)
    if source.resolve() == work.resolve():
        raise RuntimeError("work DB must be an isolated copy, not the source backup")
    fresh_copy(source, work)

    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    old_cards = load_old_cards(source)
    saved_assessments = load_saved_assessments()
    constraints_by_search = {sid: original_constraints(source, sid) for sid in SEARCHES}

    settings = load_settings(ROOT / "config.toml")
    settings.db_path = work.resolve()
    try:
        settings.cv_sync = {**dict(settings.cv_sync or {}), "enabled": False}
    except Exception:
        pass
    mcp, _ = create_server(settings)

    con = read_sqlite(work)
    membership = {
        sid: {str(r["job_id"]) for r in con.execute(
            "SELECT job_id FROM search_results WHERE search_id=?", (sid,),
        )}
        for sid in SEARCHES
    }
    con.close()

    # 1) Initial full-search completion + queue pages before any new evaluation.
    initial_queue: dict[str, list[str]] = {sid: [] for sid in SEARCHES}
    initial_completion: dict[str, dict] = {}
    for sid in SEARCHES:
        pages = []
        offset = 0
        while True:
            out = payload(await mcp.call_tool("evaluate_jobs", {
                "search_id": sid, "completion_check": True,
                "queue_offset": offset, "queue_limit": 20,
            }))
            rc = out.get("research_completion") or {}
            q = rc.get("promising_boundary_queue") or {}
            pages.append({
                "offset": q.get("offset"), "limit": q.get("limit"),
                "returned": q.get("returned"), "total": q.get("total"),
                "has_more": q.get("has_more"), "next_offset": q.get("next_offset"),
                "next_action": q.get("next_action"),
            })
            for item in q.get("items") or []:
                if item.get("job_id") and item["job_id"] not in initial_queue[sid]:
                    initial_queue[sid].append(item["job_id"])
            if not q.get("has_more") or q.get("next_offset") is None:
                break
            offset = int(q.get("next_offset"))
        initial_completion[sid] = {
            "status": rc.get("status"), "full_search_status": rc.get("full_search_status"),
            "stored_jobs": rc.get("stored_jobs"),
            "search_stored_jobs": rc.get("search_stored_jobs"),
            "raw_cards_total": rc.get("raw_cards_total"),
            "all_findings_accounted": rc.get("all_findings_accounted"),
            "raw_findings_pending": rc.get("raw_findings_pending"),
            "raw_findings_unresolved": rc.get("raw_findings_unresolved"),
            "promising_boundary_unverified_count": rc.get("promising_boundary_unverified_count"),
            "unavailable_pages_count": rc.get("unavailable_pages_count"),
            "selection_summary": rc.get("selection_summary"),
            "coverage_breakdown": (rc.get("research_coverage") or {}).get("coverage_breakdown"),
            "candidate_triage": (rc.get("research_coverage") or {}).get("candidate_triage"),
            "queue_pages": pages,
            "queue_ids": list(initial_queue[sid]),
            "next_action": rc.get("next_action"),
        }
        print(f"[{sid}] initial queue={len(initial_queue[sid])} "
              f"summary={rc.get('selection_summary')}", flush=True)

    # 2) Deep-evaluate old focus cards + complete queue + controls in this search.
    results: dict[str, dict] = {}
    for sid in SEARCHES:
        constraints = constraints_by_search[sid]
        focus_old = [c["job_id"] for c in (baseline.get(sid) or {}).get("focus_cards") or []]
        controls_here = [
            j for j in CONTROL_IDS_BY_SEARCH.get(sid, []) if j in membership.get(sid, set())
        ]
        target_ids = list(dict.fromkeys(
            focus_old + list(initial_queue.get(sid) or []) + controls_here
        ))
        print(f"[{sid}] evaluating {len(target_ids)} jobs "
              f"(old focus {len(focus_old)}, queue {len(initial_queue.get(sid) or [])}, "
              f"controls {len(controls_here)})", flush=True)
        call_errors = []
        chunk_size = 20
        for start in range(0, len(target_ids), chunk_size):
            chunk = target_ids[start:start + chunk_size]
            assessments = {
                jid: saved_assessments[(sid, jid)]
                for jid in chunk if (sid, jid) in saved_assessments
            }
            tool_args = {
                "search_id": sid, "job_ids": chunk, "constraints": constraints,
                "limit": chunk_size, "compact": True,
            }
            if assessments:
                tool_args["assessments"] = assessments
            out = payload(await mcp.call_tool("evaluate_jobs", tool_args))
            if out.get("error"):
                call_errors.append({"chunk": chunk, "error": out.get("error")})
            elif out.get("errors"):
                for e in out.get("errors") or []:
                    if isinstance(e, dict) and e.get("status") == "unresolved":
                        call_errors.append({"chunk": chunk, "item": e})
            print(f"[{sid}] chunk {start // chunk_size + 1}: evaluated="
                  f"{out.get('unique_evaluated')} requested={out.get('unique_requested')} "
                  f"truncated={len(out.get('truncated_job_ids') or [])}", flush=True)

        # Final completion / owner shortlist with the same constraints.
        final_out = payload(await mcp.call_tool("evaluate_jobs", {
            "search_id": sid, "completion_check": True, "constraints": constraints,
            "top_n": 10, "include_reserve": True, "queue_offset": 0, "queue_limit": 100,
        }))
        rc_final = final_out.get("research_completion") or {}
        osl = final_out.get("owner_shortlist") or {}

        # Read new evaluated cards from isolated DB snapshots.
        from work_researcher.server import _selection_constraints_hash
        normalized, _ = evaluation.normalize_constraints(constraints)
        chash = _selection_constraints_hash(normalized)
        con_w = sqlite3.connect(str(work))
        con_w.row_factory = sqlite3.Row
        new_cards: dict[str, dict] = {}
        prefix = f"evc_{sid}_{CV_BY_SEARCH[sid]}_"
        for row in con_w.execute(
            "SELECT id,created_at,payload FROM response_snapshots "
            "WHERE kind='search_evaluated_card' AND id LIKE ?", (prefix + "%",),
        ):
            try:
                pl = json.loads(row["payload"])
            except Exception:
                continue
            if pl.get("constraints_hash") != chash:
                continue
            card = pl.get("card")
            if isinstance(card, dict) and card.get("job_id"):
                prev = new_cards.get(card["job_id"])
                if prev is None or str(row["created_at"]) >= str(prev.get("_created_at") or ""):
                    new_cards[card["job_id"]] = {**card, "_created_at": row["created_at"]}
        con_w.close()
        for c in new_cards.values():
            c.pop("_created_at", None)

        top_ids = [e["job_id"] for e in osl.get("top") or []]
        old_focus_records = []
        for c in (baseline.get(sid) or {}).get("focus_cards") or []:
            o = old_cards.get(c["job_id"]) or {}
            ev0 = next(iter((c.get("evaluations") or {}).values()), {})
            rec = {
                "job_id": c["job_id"], "title": c["title"], "company": c["company"],
                "location": c.get("location"), "old": o or {
                    "job_id": c["job_id"], "title": c["title"], "company": c["company"],
                    "cm": ev0.get("cm"), "cm_exact": ev0.get("cm_exact"),
                    "status": ev0.get("status"),
                },
                "new": new_card_summary(new_cards[c["job_id"]]) if c["job_id"] in new_cards else None,
                "in_new_top10": c["job_id"] in top_ids,
            }
            old_focus_records.append(rec)
        old_for_search = {
            jid: c for jid, c in old_cards.items()
            if c.get("search_id") == sid or jid in set(focus_old)
        }
        old_eval_records = []
        for jid, o in old_for_search.items():
            cat_old, rec_old, why_old = old_variant_category(o, variant=False)
            cat_var, rec_var, why_var = old_variant_category(o, variant=True)
            old_eval_records.append({
                "job_id": jid, "title": o.get("title"), "company": o.get("company"),
                "cm_exact": o.get("cm_exact"), "ov": o.get("ov"), "status": o.get("status"),
                "confidence": o.get("confidence"), "old_category": o.get("category"),
                "old_recommended": o.get("recommended"),
                "old_variant_category": cat_old, "old_variant_recommended": rec_old,
                "old_variant_reason": why_old,
                "lowered_category": cat_var, "lowered_recommended": rec_var,
                "lowered_reason": why_var,
                "semantic_used_old": o.get("semantic_used"),
            })
        old_variant_top = sorted(
            [r for r in old_eval_records if r["lowered_recommended"]],
            key=lambda r: (-(0.5 * float(r["cm_exact"] or 0) + 0.5 * float(r["ov"] or 0)), r["job_id"]),
        )
        results[sid] = {
            "constraints": constraints_by_search[sid],
            "cv_id": CV_BY_SEARCH[sid],
            "baseline": baseline.get(sid),
            "initial_completion": initial_completion[sid],
            "target_evaluated_ids": target_ids,
            "new_evaluated_count": len(new_cards),
            "call_errors": call_errors,
            "final_completion": {
                "status": rc_final.get("status"),
                "full_search_status": rc_final.get("full_search_status"),
                "selection_summary": rc_final.get("selection_summary"),
                "promising_boundary_unverified_count": rc_final.get("promising_boundary_unverified_count"),
                "promising_boundary_queue": rc_final.get("promising_boundary_queue"),
                "coverage_breakdown": (rc_final.get("research_coverage") or {}).get("coverage_breakdown"),
                "candidate_triage": (rc_final.get("research_coverage") or {}).get("candidate_triage"),
                "next_action": rc_final.get("next_action"),
            },
            "old_focus": old_focus_records,
            "old_eval_records": old_eval_records,
            "old_variant_top": old_variant_top[:15],
            "new_cards": {jid: new_card_summary(c) for jid, c in new_cards.items()},
            "owner_shortlist": osl,
            "new_top10": top_ids,
            "new_reserve_count": osl.get("reserve_count"),
        }
        print(f"[{sid}] new evaluated={len(new_cards)} top10={top_ids} "
              f"final_status={rc_final.get('status')} queue_remaining="
              f"{(rc_final.get('selection_summary') or {}).get('queue_total')}", flush=True)

    payload_out = {
        "generated_at": datetime.now(tz=UTC).isoformat(),
        "engine_version": ENGINE_VERSION,
        "source_db": str(source),
        "work_db": str(work),
        "searches": results,
        "old_cards_total": len(old_cards),
    }
    out_path.write_text(json.dumps(payload_out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"WROTE {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    asyncio.run(main())
