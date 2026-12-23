"""v0.3.1 identity & application-history regressions (card 02)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import pytest

from work_researcher import dedup, tracker
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.domain import JobCard
from work_researcher.server import create_server


@asynccontextmanager
async def _tmp_db(tmp_path: Path):
    path = tmp_path / "test.db"
    async with db.connect(path) as conn:
        yield conn, path


def _card(source: str, url: str, title: str, company: str, **kw) -> JobCard:
    return JobCard(source=source, url=url, title=title, company=company, **kw)


async def _store(conn, cards: list[JobCard]) -> list[str]:
    decs, rmap, _ = dedup.resolution_map_detailed(cards, await dedup.load_pool(conn))
    hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
    return [hm[d["card_hash"]][0] for d in decs]


# ----------------------------------------------------------------- identity ----

async def test_groundtech_and_ige_distinct_and_only_groundtech_has_history(tmp_path: Path) -> None:
    gt = _card(
        "indeed", "https://uk.indeed.com/viewjob?jk=265f863fd3502c64",
        "Graduate Geo-Environmental Engineer", "Groundtech Consulting",
        location_text="Leigh, Greater Manchester", description="Phase 1 desk studies in Leigh.",
    )
    ige = _card(
        "indeed", "https://uk.indeed.com/viewjob?jk=b47eeb76b671876c",
        "Graduate Geo-Environmental Engineer", "IGE Consulting",
        location_text="Manchester", description="Geo-environmental role in Manchester.",
    )
    decs, _, merged = dedup.resolution_map_detailed([gt, ige], [])
    assert merged == 0
    assert decs[0]["canonical_hash"] != decs[1]["canonical_hash"]

    async with _tmp_db(tmp_path) as (conn, _):
        gt_id, ige_id = await _store(conn, [gt, ige])
        app_id = await db.create_application(conn, gt_id, None, None)
        await db.update_application(conn, app_id, status="submitted")

        gt_cat = await db.find_applications_categorized(
            conn, url=gt.url, title=gt.title, company=gt.company, source="indeed"
        )
        assert [m["id"] for m in gt_cat["confirmed"]] == [app_id]
        assert gt_cat["evidence"] == []

        ige_cat = await db.find_applications_categorized(
            conn, url=ige.url, title=ige.title, company=ige.company, source="indeed"
        )
        assert ige_cat["confirmed"] == []
        assert ige_cat["evidence"] == []

        # Groundtech's stored source URL must never be IGE's URL
        srcs = await db.job_sources(conn, decs[0]["canonical_hash"])
        assert all("b47eeb76b671876c" not in (s.get("source_url") or "") for s in srcs)


async def test_looped_energy_never_matches_other_applications(tmp_path: Path) -> None:
    other = _card(
        "indeed", "https://uk.indeed.com/viewjob?jk=265f863fd3502c64",
        "Graduate Geo-Environmental Engineer", "Groundtech Consulting",
    )
    looped = _card(
        "indeed", "https://uk.indeed.com/viewjob?jk=e42afb5673c650d4",
        "Junior Digital Systems & Lab Integration Engineer", "Looped Energy Communities",
    )
    async with _tmp_db(tmp_path) as (conn, _):
        other_id, looped_id = await _store(conn, [other, looped])
        app = await db.create_application(conn, other_id, None, None)
        await db.update_application(conn, app, status="submitted")
        await conn.commit()
        cat = await db.find_applications_categorized(
            conn, url=looped.url, title=looped.title, company=looped.company, source="indeed"
        )
        assert cat["confirmed"] == [] and cat["evidence"] == []
        # Batch check for the Looped job: not prior.
        settings = _settings(tmp_path)
        settings.db_path = tmp_path / "test.db"
        mcp, _ = create_server(settings)
        res = await mcp.call_tool("check_applied", {"job_ids": [looped_id]})
        payload = _payload(res)
        assert payload["results"][0]["prior_application"] is False
        assert payload["results"][0]["history_kind"] in ("none", "possible")


async def test_tetra_tech_req_ids_and_jk_vjk_identity() -> None:
    general = _card(
        "adzuna", "https://www.adzuna.co.uk/jobs/details/5953421678",
        "Engineering Geologist", "Tetra Tech",
    )
    g57118 = _card(
        "linkedin", "https://tetratech.referrals.selectminds.com/tetra-tech-europe/jobs/graduate-engineering-geologist-57118",
        "Graduate Engineering Geologist", "Tetra Tech (Coffey Geotechnics)",
        description="Job Number: 78400001918. Graduate Engineering Geologist start 2027.",
    )
    g57117 = _card(
        "linkedin", "https://tetratech.referrals.selectminds.com/tetra-tech-europe/jobs/graduate-geotechnical-engineer-57117",
        "Graduate Geotechnical Engineer", "Tetra Tech",
    )
    decs, _, merged = dedup.resolution_map_detailed([general, g57118, g57117], [])
    assert merged == 0
    assert len({d["canonical_hash"] for d in decs}) == 3

    # Same Indeed identity via jk/vjk + tracking = one object
    a = _card("indeed", "https://uk.indeed.com/viewjob?jk=e42afb5673c650d4&utm_source=x&from=web",
              "Junior Digital Systems & Lab Integration Engineer", "Looped Energy Communities")
    b = _card("indeed", "https://uk.indeed.com/jobs?q=eng&vjk=e42afb5673c650d4&fbclid=abc",
              "Junior Digital Systems & Lab Integration Engineer", "Looped Energy Communities")
    decs2, _, merged2 = dedup.resolution_map_detailed([a, b], [])
    assert merged2 == 1
    assert decs2[0]["canonical_hash"] == decs2[1]["canonical_hash"]

    # Different meaningful IDs stay different
    c = _card("indeed", "https://uk.indeed.com/viewjob?jk=aaaa1111bbbb2222",
              "Data Engineer", "Acme Corp", location_text="Manchester", salary_min=35000.0)
    d = _card("indeed", "https://uk.indeed.com/viewjob?jk=cccc3333dddd4444",
              "Data Engineer", "Acme Corp", location_text="Manchester", salary_min=35000.0)
    decs3, _, merged3 = dedup.resolution_map_detailed([c, d], [])
    assert merged3 == 0 and decs3[0]["canonical_hash"] != decs3[1]["canonical_hash"]

    # SelectMinds/Taleo cross-board link ONLY on same requisition ID
    sm = _card(
        "linkedin", "https://tetratech.referrals.selectminds.com/tetra-tech-europe/jobs/graduate-engineering-geologist-57118",
        "Graduate Engineering Geologist", "Tetra Tech",
    )
    taleo_same = _card(
        "linkedin", "https://tetratech.taleo.net/careersection/flow.jsf?requisitionid=57118",
        "Graduate Engineering Geologist", "Tetra Tech",
    )
    taleo_other = _card(
        "linkedin", "https://tetratech.taleo.net/careersection/flow.jsf?requisitionid=78400001918",
        "Graduate Engineering Geologist", "Tetra Tech",
    )
    decs4, _, merged4 = dedup.resolution_map_detailed([sm, taleo_same], [])
    assert merged4 == 1
    decs5, _, merged5 = dedup.resolution_map_detailed([sm, taleo_other], [])
    assert merged5 == 0, "different requisition IDs must not merge by fuzzy similarity"


# ----------------------------------------------------- evidence-based history ----

async def _seed_agency_prior_with_identity(conn) -> tuple[str, str]:
    agency_job = _card(
        "adzuna", "https://www.adzuna.co.uk/jobs/details/9990001111",
        "Geotechnical Engineer (Ground Investigation)", "Recruiter Example Ltd",
        description="Agency advert for a client ground investigation role.",
    )
    prior_job_id = (await _store(conn, [agency_job]))[0]
    app_id = await db.create_application(conn, prior_job_id, None, None)
    await db.update_application(
        conn, app_id, status="submitted",
        evidence={
            "confirmation_text": "Your application for the role of Ground Investigation Engineers has now been submitted.",
            "vacancy_ref": "1242904 (direct, Structural Soils / RSK Group)",
            "vacancy_url": "https://soils.current-vacancies.com/Jobs/Advert/4342861?cid=1877",
        },
    )
    await db.upsert_application_identity(
        conn, app_id,
        employer_display="Structural Soils Ltd",
        role_title_display="Ground Investigation Engineers",
        requisition_id="1242904",
        external_url_key=dedup._url_key("https://soils.current-vacancies.com/Jobs/Advert/4342861?cid=1877"),
        evidence_source="fixture evidence: confirmation_text + vacancy_ref",
        evidence_text="submitted confirmation for Ground Investigation Engineers, ref 1242904",
    )
    new_job = _card(
        "indeed", "https://uk.indeed.com/viewjob?jk=75ae33a1bdf1272a",
        "Ground Investigation Engineers", "Structural Soils Ltd",
        location_text="United Kingdom",
        description="Structural Soils, part of RSK Group, recruiting experienced Ground Investigation Engineers UK-wide.",
    )
    new_job_id = (await _store(conn, [new_job]))[0]
    await conn.commit()
    return app_id, new_job_id


async def test_structural_soils_evidence_match_prevents_duplicate(tmp_path: Path) -> None:
    async with _tmp_db(tmp_path) as (conn, _):
        app_id, new_job_id = await _seed_agency_prior_with_identity(conn)
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        before = (await cur.fetchone())[0]

        cat = await db.find_applications_categorized(conn, job_id=new_job_id)
        assert len(cat["evidence"]) == 1
        ev = cat["evidence"][0]
        assert ev["id"] == app_id
        assert ev["match_reason"] == "prior_application_employer_role"
        assert ev["requisition_id"] == "1242904"
        assert ev["status"] == "submitted"

        # A same-title job at a DIFFERENT employer must not match.
        unrelated = _card(
            "indeed", "https://uk.indeed.com/viewjob?jk=9999aaaa8888bbbb",
            "Ground Investigation Engineers", "Different Consultancy Ltd",
        )
        unrelated_id = (await _store(conn, [unrelated]))[0]
        cat_un = await db.find_applications_categorized(conn, job_id=unrelated_id)
        assert cat_un["evidence"] == []

        # Same employer but clearly different seniority/role must not match.
        grad = _card(
            "indeed", "https://uk.indeed.com/viewjob?jk=7777aaaa6666bbbb",
            "Graduate Ground Investigation Engineer", "Structural Soils Ltd",
        )
        grad_id = (await _store(conn, [grad]))[0]
        cat_grad = await db.find_applications_categorized(conn, job_id=grad_id)
        assert cat_grad["evidence"] == []
        await conn.commit()

        settings = _settings(tmp_path)
        settings.db_path = tmp_path / "test.db"
        mcp, _ = create_server(settings)
        payload = _payload(await mcp.call_tool("check_applied", {"job_ids": [new_job_id, unrelated_id, "job_missing"]}))
        assert payload["checked"] == 3 and payload["complete"] is True
        assert payload["with_prior_application"] == 1
        by_id = {r["job_id"]: r for r in payload["results"]}
        assert by_id[new_job_id]["prior_application"] is True
        assert "PRIOR APPLICATION ON RECORD" in by_id[new_job_id]["verdict"]
        assert by_id[new_job_id]["evidence_matches"][0]["requisition_id"] == "1242904"
        assert by_id[unrelated_id]["prior_application"] is False
        assert by_id[unrelated_id]["verdict"] == "no prior application"
        assert by_id["job_missing"]["error"] == "unknown job_id"

        # start_application must refuse a cross-row duplicate
        refusal = await tracker.start_application(conn, settings, new_job_id)
        assert refusal["ok"] is False and refusal["already_exists"] is True
        assert refusal["prior_application"]["id"] == app_id
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        after = (await cur.fetchone())[0]
        assert after == before


async def test_status_distinction_and_vacancy_closed_separate(tmp_path: Path) -> None:
    async with _tmp_db(tmp_path) as (conn, _):
        jobs = [
            _card("reed", "https://www.reed.co.uk/jobs/a/57707000", "Role Submitted", "Employer One"),
            _card("reed", "https://www.reed.co.uk/jobs/a/57707001", "Role Draft", "Employer Two"),
            _card("reed", "https://www.reed.co.uk/jobs/a/57707002", "Role Failed", "Employer Three"),
        ]
        ids = await _store(conn, jobs)
        apps = []
        for jid, status in zip(ids, ["submitted", "planned", "failed"], strict=True):
            aid = await db.create_application(conn, jid, None, None)
            await db.update_application(conn, aid, status=status)
            apps.append(aid)

        # Mark first job closed — this is vacancy state, separate from app status.
        row = await db.get_job(conn, ids[0])
        extra = json.loads(row["extra"] or "{}")
        extra["vacancy_closed"] = True
        await conn.execute("UPDATE jobs SET extra=? WHERE id=?", (json.dumps(extra), ids[0]))
        await conn.commit()

        settings = _settings(tmp_path)
        settings.db_path = tmp_path / "test.db"
        mcp, _ = create_server(settings)
        payload = _payload(await mcp.call_tool("check_applied", {"job_ids": ids}))
        by_id = {r["job_id"]: r for r in payload["results"]}
        assert "ALREADY APPLIED" in by_id[ids[0]]["verdict"]
        assert by_id[ids[0]]["application_status"] == "submitted"
        assert by_id[ids[0]]["vacancy_closed"] is True
        assert by_id[ids[1]]["application_status"] == "planned"
        assert "in progress" in by_id[ids[1]]["verdict"]
        assert by_id[ids[2]]["application_status"] == "failed"
        assert "prior attempt" in by_id[ids[2]]["verdict"]


# ------------------------------------------------------------ import idempotent ----

async def test_observation_reimport_is_idempotent(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.db_path = tmp_path / "obs.db"
    mcp, _ = create_server(settings)
    obs = {
        "source": "indeed",
        "url": "https://uk.indeed.com/viewjob?jk=e42afb5673c650d4&utm_source=abc",
        "title": "Junior Digital Systems & Lab Integration Engineer",
        "company": "Looped Energy Communities",
        "location_text": "Manchester",
        "description": "Hybrid role with lab integration and testing responsibilities.",
    }
    first = _payload(await mcp.call_tool("submit_job_observations", {"observations": [obs], "query": "Digital Systems Engineer"}))
    second = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{**obs, "url": "https://uk.indeed.com/jobs?vjk=e42afb5673c650d4&fbclid=x"}],
        "query": "Digital Systems Engineer",
        "search_id": first["search_id"],
    }))
    assert first["search_id"] == second["search_id"]
    assert first["items"][0]["job_id"] == second["items"][0]["job_id"]
    assert second["new_jobs"] == 0
    async with db.connect(settings.db_path) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM jobs")
        assert (await cur.fetchone())[0] == 1
        cur = await conn.execute("SELECT COUNT(*) FROM applications")
        assert (await cur.fetchone())[0] == 0


# ------------------------------------------------------------------ helpers ----

def _settings(tmp_path: Path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg_file)
    settings.data_dir = tmp_path / "data"
    settings.cv_dir = tmp_path / "cvs"
    settings.db_path = settings.data_dir / "test.db"
    return settings


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, tuple):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw
