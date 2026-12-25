"""Stage 2 card 01: accumulated search/evaluation replay with final response budget.

Anonymized synthetic replay: 134 API results + 24 observations (4 already present)
= 154 unique records, 11 recorded queries, 14+3 evaluated jobs, tiny groups and
long Unicode fields. Runs through a real stdio MCP subprocess against a temp DB.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from work_researcher import dedup, evaluation
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard, SearchParams

ROOT = Path(__file__).resolve().parents[1]
API_N = 134
OBS_N = 24
DUP_OBS = 4
TOTAL_UNIQUE = API_N + OBS_N - DUP_OBS
LONG_UNICODE = "Геолог-исследователь " + ("данные 🧪 скважины — " * 28)


class StdioClient:
    def __init__(self, env: dict[str, str], stderr_path: Path):
        self._stderr = open(stderr_path, "w", encoding="utf-8")
        self.p = subprocess.Popen(
            [
                sys.executable, "-c",
                "import sys; from work_researcher.cli import main; "
                "sys.argv=['work-researcher','serve','--transport','stdio']; raise SystemExit(main())",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
            cwd=str(ROOT),
        )
        self._q: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(
            target=self._read, args=(self.p.stdout, self._q), daemon=True
        )
        self._reader.start()
        self.next_id = 0

    @staticmethod
    def _read(stream, q):
        try:
            for line in stream:
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(None)

    def request(self, method: str, params: dict | None = None, timeout: float = 30.0) -> tuple[str, dict]:
        self.next_id += 1
        rid = self.next_id
        assert self.p.stdin is not None
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no response for {method}")
            try:
                line = self._q.get(timeout=left)
            except queue.Empty as exc:
                raise TimeoutError(f"no response for {method}") from exc
            if line is None:
                raise RuntimeError(f"server closed stdout during {method}")
            line = line.rstrip("\r\n")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == rid:
                return line, msg

    def call_tool(self, name: str, arguments: dict) -> tuple[dict, int, int]:
        line, msg = self.request("tools/call", {"name": name, "arguments": arguments})
        result = msg["result"]
        text = result["content"][0]["text"]
        return json.loads(text), len(line.encode("utf-8")), len(text.encode("utf-8"))

    def close(self) -> None:
        try:
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            try:
                self.p.kill()
            except Exception:
                pass
        try:
            self._stderr.close()
        except Exception:
            pass


async def _seed_replay(tmp_path: Path) -> tuple[object, str, list[str], dict[str, str]]:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'daily_commute_miles = 25\noccasional_commute_miles = 50\n'
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    cards: list[JobCard] = []
    for i in range(API_N):
        tok = hashlib.sha1(f"api-{i}".encode()).hexdigest()[:10]
        title = LONG_UNICODE if i in (0, 1) else f"Graduate Geologist {tok}"
        company = ("ООО «ГеоИнвест» 🏔️ " + ("Северная скважина " * 10)) if i == 0 else f"Employer {tok} Ltd"
        cards.append(JobCard(
            source="reed" if i % 2 == 0 else "adzuna",
            source_job_id=f"7000{i:04d}",
            url=f"https://www.reed.co.uk/jobs/graduate-geologist-{i}/7000{i:04d}" if i % 2 == 0
            else f"https://www.adzuna.co.uk/jobs/details/{7000 + i}",
            title=title,
            company=company,
            location_text="Blackpool",
            salary_raw="£35,000 - £40,000 per year",
            salary_min=35000, salary_max=40000, salary_period="year",
            description=f"Ground investigation graduate role {tok}. " + ("Details. " * 30) + (LONG_UNICODE if i == 1 else ""),
            extra={"posted_by": "employer", "salary_source": "employer"},
        ))
    for j in range(OBS_N - DUP_OBS):
        hexid = f"{0xa000000000000000 + j:016x}"
        otok = hashlib.sha1(f"obs-{j}".encode()).hexdigest()[:10]
        cards.append(JobCard(
            source="indeed", source_job_id=hexid,
            url=f"https://uk.indeed.com/viewjob?jk={hexid}",
            title=f"Observed Graduate Geologist {otok}",
            company=f"Observed Employer {otok} Ltd",
            location_text="Preston",
            salary_raw="£36,000 per year",
            description="Observed browser job description with ground investigation and logging. " * 12,
            extra={"posted_by": "employer", "observed": True,
                   "observed_at": "2026-12-24T00:00:00+00:00",
                   "discovered_via": "browser_observation"},
        ))
    async with db.connect(settings.db_path) as conn:
        decs, rmap, _ = dedup.resolution_map_detailed(cards, [])
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        ids = [hm[d["card_hash"]][0] for d in decs]
        assert len(set(ids)) == TOTAL_UNIQUE, (len(ids), len(set(ids)))
        # Mark 4 existing API records as observed too: 24 browser observations total.
        for idx in range(DUP_OBS):
            jid = ids[idx]
            cur = await conn.execute("SELECT extra FROM jobs WHERE id=?", (jid,))
            extra = json.loads((await cur.fetchone())[0] or "{}")
            extra.update({"observed": True, "observed_at": "2026-12-24T00:00:00+00:00",
                          "discovered_via": "browser_observation"})
            await conn.execute("UPDATE jobs SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), jid))
        sid = "sch_stage2_replay"
        coverage = []
        for qi in range(11):
            rep = [
                {"provider": "reed", "ok": True, "status": "ok", "jobs": 8 + qi, "new_jobs": 2,
                 "method": "html", "query": f"query-{qi}", "error": None},
                {"provider": "adzuna", "ok": True, "status": "ok", "jobs": 5, "new_jobs": 1,
                 "method": "api", "query": f"query-{qi}", "error": None},
                {"provider": "totaljobs", "ok": False, "status": "blocked", "jobs": 0,
                 "new_jobs": 0, "method": "html", "query": f"query-{qi}",
                 "error": "Akamai challenge", "browser_fallback": "browser_open totaljobs.com"},
                {"provider": "findajob", "ok": True, "status": "browser_required", "jobs": 0,
                 "new_jobs": 0, "method": "http", "query": f"query-{qi}",
                 "browser_required": True, "browser_fallback": "GOV.UK Work Hub browser pass"},
            ]
            coverage.append({
                "query": f"query-{qi}", "source_type": "http", "method": "http",
                "at": "2026-12-23T22:00:00+00:00", "cards": 12, "new_jobs": 3, "reports": rep,
            })
        stats = {
            "providers": {r["provider"]: r for r in coverage[0]["reports"]},
            "coverage": coverage,
            "duplicates_merged": 12, "blocked_skipped": 5, "training_skipped": 2,
            "location_skipped": 7, "req_skipped": 1,
            "cv_used": "explicit:cv_geo",
            "cv_pinning": {
                "cv_id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
                "purpose": "engineering_geology", "role_domain": "engineering_geology",
                "pinned_for_search_id": True,
            },
            "response_policy": {"profile": "wide", "context_window": 1000000, "page_limit": 50},
        }
        await db.create_search(conn, sid, SearchParams(query="Graduate Geologist", location="UK"), stats)
        await db.add_search_results(conn, sid, [
            (jid, 90.0 - rank * 0.1, rank, rank <= 10, "new" if rank <= 10 else "seen_before")
            for rank, jid in enumerate(ids, 1)
        ])
        await db.upsert_cv(conn, {
            "id": "cv_geo", "filename": "Candidate_CV_Engineering_Geology.docx",
            "path": str(tmp_path / "cvs" / "Candidate_CV_Engineering_Geology.docx"),
            "full_text": "BSc Geology. Ground investigation, borehole logging, site investigation.",
            "tags": "['engineering_geology','geology']", "doc_type": "cv",
            "purpose": "engineering_geology",
        })
        await conn.commit()
    eval_ids = ids[:17]
    return settings, sid, ids, {"cv_geo": "cv_geo", "eval_ids": eval_ids}


async def test_real_stdio_accumulated_replay_is_budgeted_and_recoverable(tmp_path: Path) -> None:
    settings, sid, all_ids, meta = await _seed_replay(tmp_path)
    env = os.environ.copy()
    env["WORK_RESEARCHER_CONFIG"] = str(settings.config_path)
    env["WORK_RESEARCHER_PROFILE"] = ""
    client = StdioClient(env, tmp_path / "server-stderr.log")
    try:
        client.request("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "card01-regression", "version": "1.0"},
        })
        assert client.p.stdin is not None
        client.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
        client.p.stdin.flush()

        # Search: 154 unique records across pages, every page valid JSON <= 40 KB.
        seen: list[str] = []
        cursor = None
        pages = 0
        max_line = 0
        while True:
            args = {"search_id": sid, "compact": False}
            if cursor:
                args = {"cursor": cursor}
            out, line_bytes, _content_bytes = client.call_tool("search_jobs", args)
            pages += 1
            max_line = max(max_line, line_bytes)
            assert line_bytes <= 40_000, f"search page {pages} line={line_bytes}"
            assert out["truncated"] is False
            marker = out.get("resultBudget")
            assert isinstance(marker, dict), "missing resultBudget marker"
            assert marker["limitBytes"] == 40_000
            assert marker["wireBytes"] <= 40_000
            assert marker["truncated"] is False
            assert out["total"] == TOTAL_UNIQUE
            assert out["returned"] == len(out["results"])
            assert out["has_more"] == (out["next_offset"] is not None)
            seen.extend(r["job_id"] for r in out["results"])
            if not out["has_more"]:
                break
            cursor = out["next_cursor"]
            assert cursor
            assert pages < 30
        assert pages >= 2
        assert len(seen) == len(set(seen)) == TOTAL_UNIQUE
        assert set(seen) == set(all_ids)
        assert max_line <= 40_000
        stored = await db_count_snapshots(settings.db_path)
        assert stored["search_order"] >= 1

        # Evaluation: 14 + 3 unique IDs, paged via cursor, snapshot reused.
        for batch in (meta["eval_ids"][:14], meta["eval_ids"][14:]):
            cards_by_id: dict[str, dict] = {}
            verdicts: dict[str, dict] = {}
            page_cursor = None
            first = True
            while True:
                args = {"job_ids": batch, "constraints": {"ignore_location": True},
                        "cv_id": "cv_geo", "limit": 20, "compact": False}
                if not first:
                    args = {"cursor": page_cursor}
                out, line_bytes, _ = client.call_tool("evaluate_jobs", args)
                first = False
                assert line_bytes <= 40_000, f"evaluate line={line_bytes}"
                marker = out.get("resultBudget")
                assert isinstance(marker, dict), "missing evaluation resultBudget"
                assert marker["limitBytes"] == 40_000
                assert marker["wireBytes"] <= 40_000
                assert marker["truncated"] is False
                assert out["evaluated"] == len(batch)
                assert out["returned"] == sum(len(v) for v in out["groups"].values())
                assert out["total_cards"] == len(batch)
                for v in out.get("verdicts") or []:
                    verdicts[v["job_id"]] = v
                for grp, cards in out["groups"].items():
                    for c in cards:
                        assert c["job_id"] not in cards_by_id
                        assert c["group"] == grp
                        cards_by_id[c["job_id"]] = c
                if out["has_more"]:
                    assert out["evaluationRun"]["reused"] is False if page_cursor is None else True
                    page_cursor = out["next_cursor"]
                    assert page_cursor
                else:
                    break
            assert set(cards_by_id) == set(batch), (len(cards_by_id), len(batch))
            assert set(verdicts) == set(batch)
            for jid, card in cards_by_id.items():
                assert verdicts[jid]["group"] == card["group"]
                assert set(verdicts[jid]["gates"]) == {g["gate"] for g in card["gates"]}
                assert card.get("gates") and all(g.get("source") and g.get("checked_at") for g in card["gates"])
            # Long Unicode fields survive the budgeted delivery intact.
            if meta["eval_ids"][0] in cards_by_id:
                c0 = cards_by_id[meta["eval_ids"][0]]
                assert c0["title"] == LONG_UNICODE
                assert c0["company"] == "ООО «ГеоИнвест» 🏔️ " + ("Северная скважина " * 10)
            if meta["eval_ids"][1] in cards_by_id:
                assert cards_by_id[meta["eval_ids"][1]]["title"] == LONG_UNICODE
        snap = await db_count_snapshots(settings.db_path)
        assert snap["evaluation"] >= 2
    finally:
        client.close()


async def db_count_snapshots(db_path: Path) -> dict[str, int]:
    async with db.connect(db_path) as conn:
        cur = await conn.execute("SELECT kind, COUNT(*) AS c FROM response_snapshots GROUP BY kind")
        return {r["kind"]: int(r["c"]) for r in await cur.fetchall()}


async def test_synonym_delta_and_sort_change_do_not_repeat_or_skip(tmp_path: Path, monkeypatch) -> None:
    from work_researcher import server as server_mod

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    calls = {"n": 0}

    def card(source: str, sid_num: int, title: str, company: str) -> JobCard:
        return JobCard(
            source=source, source_job_id=str(sid_num),
            url=f"https://www.reed.co.uk/jobs/{title.lower().replace(' ', '-')}/{sid_num}",
            title=title, company=company, location_text="Blackpool",
            description="Graduate geology role with ground investigation. " * 8,
        )

    first_cards = [
        card("reed", 900000 + i, f"Graduate Geologist {i}", f"Employer {i} Ltd")
        for i in range(12)
    ]
    new_card = card("reed", 999999, "Synonym Geologist", "New Employer Ltd")

    async def fake_run_search(_settings, params, prior_reports=None):
        calls["n"] += 1
        if calls["n"] == 1:
            cards = first_cards
        elif calls["n"] == 2:
            cards = [new_card]
        else:
            cards = []
        return {"reed": cards}, []

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = server_mod.create_server(s)
    first = await mcp.call_tool("search_jobs", {
        "query": "Geologist", "location": "UK", "limit_per_source": 5, "limit": 4,
    })
    page = json.loads(first.content[0].text) if hasattr(first, "content") else first
    page = json.loads(first.content[0].text) if hasattr(first, "content") else first
    sid = page["search_id"]
    # Force page one small so a cursor exists.
    tiny = await mcp.call_tool("search_jobs", {"search_id": sid, "limit": 2})
    tiny_page = json.loads(tiny.content[0].text)
    assert tiny_page["has_more"] and tiny_page["next_cursor"]
    cursor = tiny_page["next_cursor"]
    seen = [r["job_id"] for r in tiny_page["results"]]

    # Simulate a re-rank/sort change between pages; the old cursor must not skip.
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "UPDATE search_results SET rank = rank + 1 WHERE search_id=? AND rank <= 2",
            (sid,),
        )
        await conn.commit()
    p2 = await mcp.call_tool("search_jobs", {"cursor": cursor})
    page2 = json.loads(p2.content[0].text)
    assert page2["offset"] == len(seen)
    seen.extend(r["job_id"] for r in page2["results"])
    while page2["has_more"]:
        cursor = page2["next_cursor"]
        p = await mcp.call_tool("search_jobs", {"cursor": cursor})
        page2 = json.loads(p.content[0].text)
        seen.extend(r["job_id"] for r in page2["results"])
    assert len(seen) == 12 and len(set(seen)) == 12

    # Adding a synonym returns only the delta (new job), never page 1 again.
    syn = await mcp.call_tool("search_jobs", {
        "search_id": sid, "query": "Graduated Geologist synonym", "location": "UK",
    })
    syn_page = json.loads(syn.content[0].text)
    assert syn_page["results_scope"] == "new_in_query"
    assert [r["title"] for r in syn_page["results"]] == ["Synonym Geologist"]
    assert syn_page["total"] == 13
    assert syn_page["delta_total"] == 1
    assert syn_page["returned"] == 1
    assert syn_page["resultBudget"]["truncated"] is False
    assert syn_page["current_query_changes"]["new_jobs"] == 1
    assert syn_page["resultBudget"]["wireBytes"] <= 40_000


def test_config_env_override_is_not_stale_in_module_cache(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "isolated.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Isolated"\nhome_location = "Blackpool"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("WORK_RESEARCHER_CONFIG", str(cfg))
    settings = load_settings()
    assert settings.config_path == cfg
    assert settings.db_path == tmp_path / "data" / "work_researcher.db"
    assert settings.db_path != ROOT / "data" / "work_researcher.db"
