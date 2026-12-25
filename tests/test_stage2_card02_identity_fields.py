"""Stage 2 card 02: identity separation, field preservation and safe migration.

Covers:
- canonical equivalents location/salary/work_mode and unknown-field validation;
- conflicting company / level / significant ID prevents similarity merges;
- legacy polluted URL links are checked against conflicts;
- description/payload field preservation and re-import idempotency;
- dry-run, consistent backup, restore, rollback, idempotent second dry-run;
- unified confirmed/evidence/possible/none history status across MCP tools.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from work_researcher import dedup
from work_researcher import persistence as db
from work_researcher.config import load_settings
from work_researcher.server import create_server
from work_researcher.textutils import job_hash

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import migrate_stage2_card02 as migrate  # noqa: E402


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


def _settings(tmp_path: Path, *, db_name: str = "test.db"):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\nmax_commute_miles = 50\n'
        '[search]\ndefault_location = "UK"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    settings.data_dir = tmp_path / "data"
    settings.cv_dir = tmp_path / "cvs"
    settings.db_path = tmp_path / db_name
    return settings


async def _insert_job(conn, **kw) -> None:
    cols = (
        "id", "content_hash", "first_seen", "last_seen", "source", "source_job_id",
        "url", "apply_url", "title", "company", "location_text", "salary_raw",
        "salary_min", "salary_max", "salary_period", "contract_type",
        "work_from_home", "description", "posted_at", "fetched_at", "latitude",
        "longitude", "extra",
    )
    vals = []
    for c in cols:
        v = kw.get(c)
        if c == "extra" and isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        vals.append(v)
    await conn.execute(
        f"INSERT INTO jobs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals
    )


async def _insert_sources(conn, content_hash: str, source: str, url: str,
                    source_job_id: str | None = None, discovered_via: str = "http_provider",
                    first_seen: str = "2026-12-24T00:12:00+00:00",
                    last_seen: str = "2026-12-24T00:12:00+00:00") -> None:
    uk = dedup._url_key(url)
    await conn.execute(
        """INSERT OR REPLACE INTO job_sources (content_hash, source, source_url, first_seen, last_seen)
           VALUES (?,?,?,?,?)""",
        (content_hash, source, url, first_seen, last_seen),
    )
    await conn.execute(
        """INSERT OR REPLACE INTO job_source_urls
               (content_hash, source, source_url_key, source_url, source_job_id,
                discovered_via, first_seen, last_seen)
           VALUES (?,?,?,?,?,?,?,?)""",
        (content_hash, source, uk, url, source_job_id, discovered_via, first_seen, last_seen),
    )


async def _insert_app(conn, **kw) -> None:
    cols = (
        "id", "job_id", "cv_id", "status", "created_at", "updated_at",
        "submitted_at", "notes", "evidence", "actual_cv_id", "actual_cv_filename",
    )
    vals = []
    for c in cols:
        v = kw.get(c)
        if c == "evidence" and isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False)
        vals.append(v)
    await conn.execute(
        f"INSERT INTO applications ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals
    )


async def _seed_polluted_copy(db_path: Path) -> None:
    """Synthetic polluted copy reproducing the exact Stage-2 named records."""
    async with db.connect(db_path) as conn:
        for place, lat, lon, name in (
            ("fy2 9jf", 53.850923, -3.048292, "Blackpool"),
            ("manchester, greater manchester", 53.47894, -2.245278, "Manchester"),
            ("queensferry ch5 2tb (near chester), hybrid", 53.208711, -3.020318, "Flintshire"),
            ("stanley, liverpool", 53.408258, -2.916292, "Liverpool"),
        ):
            await conn.execute(
                "INSERT OR REPLACE INTO locations (place, lat, lon, resolved_name) VALUES (?,?,?,?)",
                (place, lat, lon, name),
            )
        await conn.execute(
            """INSERT INTO cvs (id, filename, path, sha256, size, full_text, tags,
                                language, name_guess, doc_type, purpose, indexed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("cv_geo", "Candidate_CV_Engineering_Geology.docx",
             str(db_path.parent / "cvs" / "Candidate_CV_Engineering_Geology.docx"),
             "sha-cv", 100,
             "BSc Geology. Full clean UK driving licence. Ground investigation, "
             "BS 5930, Eurocode 7, desk studies, factual and interpretive reports, "
             "supervision of drilling and trial pits, contaminated land.",
             "['geology']", "en", "Candidate", "cv", "engineering_geology",
             "2026-12-23T00:00:00+00:00"),
        )
        await conn.execute(
            "INSERT INTO searches (id, created_at, query, params, stats) VALUES (?,?,?,?,?)",
            ("sch_test", "2026-12-24T00:00:00+00:00", "geology",
             json.dumps({"query": "geology", "location": "UK", "cv_id": "cv_geo"}),
             json.dumps({"cv_pinning": {"cv_id": "cv_geo"}})),
        )
        # ---- Hardgate polluted by IGE Graduate card
        await _insert_job(
            conn,
            id="job_b5bcbfec43dbf4aa", content_hash="b5bcbfec43dbf4aa",
            first_seen="2026-12-24T00:12:53+00:00", last_seen="2026-12-24T00:21:49+00:00",
            source="adzuna", source_job_id="5981031130",
            url="https://www.adzuna.co.uk/jobs/details/5981031130?utm_medium=api&utm_source=41d7a581",
            apply_url="https://www.adzuna.co.uk/jobs/details/5981031130?utm_medium=api&utm_source=41d7a581",
            title="Graduate Geo-Environmental Engineer", company="Hardgate Consulting",
            location_text="Stanley, Liverpool", salary_raw="£28,000 - £36,000 per year",
            salary_min=28000.0, salary_max=36000.0, salary_period="year",
            contract_type="full_time", description=migrate.IGE_GRAD_DESC,
            posted_at="2026-11-27T18:55:37+00:00", fetched_at="2026-12-24T00:21:49+00:00",
            extra={
                "category": "Graduate Jobs", "salary_source": "employer",
                "salary_is_predicted": False, "latitude": 53.408258, "longitude": -2.916292,
                "work_mode": "field", "distance_miles": 31, "distance_type": "straight_line",
                "location_status": "caution", "location_reason": "field role (? mi, None)",
                "posted_by": "unknown", "posted_by_reason": "no agency signals for 'IGE Consulting'",
                "posted_by_confidence": "unverified", "requirements_status": "match",
                "requirements_unmet": [], "observed": True,
                "observed_at": "2026-12-24T00:30:00+00:00",
                "discovered_via": "browser_observation",
                "external_identity": {"host_family": "indeed", "id_kind": "indeed_jk",
                                      "external_id": migrate.IGE_GRAD_JK,
                                      "identity_key": f"indeed::indeed_jk={migrate.IGE_GRAD_JK}"},
                "canonical_url_key": f"https://uk.indeed.com::jk={migrate.IGE_GRAD_JK}",
            },
        )
        await _insert_sources(
            conn, "b5bcbfec43dbf4aa", "adzuna",
            "https://www.adzuna.co.uk/jobs/details/5981031130?utm_medium=api&utm_source=41d7a581",
            "5981031130", first_seen="2026-12-24T00:12:53+00:00",
            last_seen="2026-12-24T00:12:53+00:00",
        )
        await _insert_sources(
            conn, "b5bcbfec43dbf4aa", "indeed",
            f"https://uk.indeed.com/viewjob?jk={migrate.IGE_GRAD_JK}",
            None, discovered_via="browser_observation",
            first_seen="2026-12-24T00:21:49+00:00", last_seen="2026-12-24T00:21:49+00:00",
        )
        # ---- AECOM Senior polluted by Engineering Geologist card (legacy wrong URL)
        await _insert_job(
            conn,
            id="job_3b57586078e515d3", content_hash="3b57586078e515d3",
            first_seen="2026-12-06T18:57:38+00:00", last_seen="2026-12-24T00:21:49+00:00",
            source="adzuna", source_job_id="5980292942",
            url="https://www.adzuna.co.uk/jobs/details/5980292942?utm_medium=api&utm_source=41d7a581",
            apply_url="https://www.adzuna.co.uk/jobs/details/5980292942?utm_medium=api&utm_source=41d7a581",
            title="Senior Engineering Geologist", company="AECOM",
            location_text="Manchester, Greater Manchester",
            salary_raw="£38828.87 - £38828.87 per year",
            salary_min=38828.87, salary_max=38828.87, salary_period="year",
            description=migrate.AECOM_EG_DESC,
            posted_at="2026-11-27T03:58:46+00:00", fetched_at="2026-12-24T00:21:49+00:00",
            extra={
                "category": "Engineering Jobs", "work_mode": "hybrid",
                "distance_miles": 42, "distance_type": "straight_line",
                "latitude": 53.480701, "longitude": -2.23438,
                "location_status": "unknown",
                "location_reason": "could not geocode job location — verify manually",
                "posted_by": "unknown", "posted_by_confidence": "unverified",
                "salary_source": "aggregator_estimate", "salary_is_predicted": True,
                "requirements_status": "gap", "requirements_unmet": ["CGeol", "CEng"],
                "observed": True, "observed_at": "2026-12-24T00:30:00+00:00",
                "discovered_via": "browser_observation",
                "external_identity": {"host_family": "indeed", "id_kind": "indeed_jk",
                                      "external_id": migrate.AECOM_JK},
                "canonical_url_key": f"https://uk.indeed.com::jk={migrate.AECOM_JK}",
            },
        )
        await _insert_sources(
            conn, "3b57586078e515d3", "adzuna",
            "https://www.adzuna.co.uk/jobs/details/5980292942?utm_medium=api&utm_source=41d7a581",
            "5980292942", first_seen="2026-12-06T18:57:38+00:00",
            last_seen="2026-12-24T00:12:24+00:00",
        )
        await _insert_sources(
            conn, "3b57586078e515d3", "indeed",
            f"https://uk.indeed.com/viewjob?jk={migrate.AECOM_JK}",
            None, discovered_via="legacy_migration",
            first_seen="2026-12-23T14:13:43+00:00", last_seen="2026-12-24T00:21:49+00:00",
        )
        # legacy source row on same (source=adzuna) replaced source_url; put back the 2944 legacy row in jsu
        await conn.execute(
            """INSERT OR REPLACE INTO job_source_urls
                   (content_hash, source, source_url_key, source_url, source_job_id,
                    discovered_via, first_seen, last_seen)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("3b57586078e515d3", "adzuna",
             dedup._url_key("https://www.adzuna.co.uk/jobs/details/5980292944?utm_medium=api&utm_source=41d7a581"),
             "https://www.adzuna.co.uk/jobs/details/5980292944?utm_medium=api&utm_source=41d7a581",
             None, "legacy_migration", "2026-12-06T18:57:38+00:00", "2026-12-23T14:23:29+00:00"),
        )
        await conn.execute(
            "UPDATE job_sources SET source_url=? WHERE content_hash=? AND source='adzuna'",
            ("https://www.adzuna.co.uk/jobs/details/5980292944?utm_medium=api&utm_source=41d7a581",
             "3b57586078e515d3"),
        )
        await _insert_sources(
            conn, "3b57586078e515d3", "linkedin",
            "https://www.linkedin.com/jobs/view/4494955874",
            None, discovered_via="legacy_migration",
            first_seen="2026-12-23T14:46:13+00:00", last_seen="2026-12-23T14:46:13+00:00",
        )
        # ---- Tetra Tech duplicate rows (old row has the prior application)
        await _insert_job(
            conn,
            id="job_1f842bb287c12cbc", content_hash="1f842bb287c12cbc",
            first_seen="2026-11-10T12:04:31+00:00", last_seen="2026-12-23T14:46:13+00:00",
            source="adzuna", source_job_id="5953421678",
            url="https://www.adzuna.co.uk/jobs/details/5953421678?utm_medium=api&utm_source=41d7a581",
            apply_url="https://www.adzuna.co.uk/jobs/details/5953421678?utm_medium=api&utm_source=41d7a581",
            title="Engineering Geologist", company="Tetra Tech",
            location_text="Manchester, Greater Manchester",
            salary_raw="£41593.43 - £41593.43 per year",
            salary_min=41593.43, salary_max=41593.43, salary_period="year",
            description="Launch your career with one of the UK's leading ground engineering consultancies. "
                        "Join Coffey Geotechnics, a Tetra Tech company, and work alongside industry-leading "
                        "specialists delivering innovative engineering geology and geotechnical solutions.",
            posted_at="2026-11-04T20:36:06+00:00", fetched_at="2026-12-23T14:46:13+00:00",
            extra={"category": "Engineering Jobs", "distance_miles": 42,
                   "location_status": "ok", "posted_by": "employer",
                   "requirements_status": "match", "requirements_unmet": [], "observed": True},
        )
        await _insert_sources(
            conn, "1f842bb287c12cbc", "adzuna",
            "https://www.adzuna.co.uk/jobs/details/5990058914?utm_medium=api&utm_source=41d7a581",
            "5990058914", discovered_via="legacy_migration",
            first_seen="2026-11-10T12:04:31+00:00", last_seen="2026-12-23T14:23:29+00:00",
        )
        await _insert_job(
            conn,
            id="job_3946b1b3df746856", content_hash="3946b1b3df746856",
            first_seen="2026-12-24T00:12:13+00:00", last_seen="2026-12-24T00:12:53+00:00",
            source="adzuna", source_job_id="5990058914",
            url="https://www.adzuna.co.uk/jobs/details/5990058914?utm_medium=api&utm_source=41d7a581",
            apply_url="https://www.adzuna.co.uk/jobs/details/5990058914?utm_medium=api&utm_source=41d7a581",
            title="Engineering Geologist", company="Tetra Tech",
            location_text="Manchester, Greater Manchester",
            salary_raw="£41,593 per year (Adzuna estimate)",
            salary_min=41593.43, salary_max=41593.43, salary_period="year",
            description="What? Where? Search Advanced Back to last search Engineering Geologist Tetra Tech Manchester "
                        "Salary Estimate: £41,593 per year? Apply for this job",
            posted_at="2026-12-04T23:49:16+00:00", fetched_at="2026-12-24T00:23:00+00:00",
            extra={"category": "Engineering Jobs", "salary_source": "aggregator_estimate",
                   "salary_is_predicted": True, "vacancy_closed": False,
                   "closed_checked_at": "2026-12-24T00:23:00+00:00", "location_status": "unknown"},
        )
        await _insert_sources(
            conn, "3946b1b3df746856", "adzuna",
            "https://www.adzuna.co.uk/jobs/details/5990058914?utm_medium=api&utm_source=41d7a581",
            "5990058914", discovered_via="http_provider",
            first_seen="2026-12-24T00:12:13+00:00", last_seen="2026-12-24T00:12:53+00:00",
        )
        await _insert_app(
            conn, id="app_bc2248eedab9", job_id="job_1f842bb287c12cbc", cv_id=None,
            status="submitted", created_at="2026-12-06T15:07:34+00:00",
            updated_at="2026-12-06T15:16:13+00:00", submitted_at="2026-12-06T15:16:13+00:00",
            notes="Submitted on Tetra Tech Taleo (Job Number: 78400001831, Coffey Geotechnics, Manchester).",
            evidence={"job_number": "78400001831", "actual_cv_filename": "Candidate_CV_Engineering_Geology.docx"},
        )
        # ---- Groundsolve: dropped location/salary/work_mode, prior application present
        await _insert_job(
            conn,
            id="job_ced36f5dc1a1c581", content_hash="ced36f5dc1a1c581",
            first_seen="2026-12-24T00:22:00+00:00", last_seen="2026-12-24T00:22:00+00:00",
            source="indeed", url="https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
            apply_url="https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
            title="Geotechnical Site Engineer", company="Groundsolve Ltd",
            location_text=None, salary_raw=None, salary_min=None, salary_max=None,
            description=(
                "Geotechnical Site Engineer; £34,000–£39,000 per year; full-time, permanent; "
                "primarily field-based at project sites across the UK. Supervise borehole and "
                "trial-pit investigations, coordinate crews and plant; log soils and rock in "
                "accordance with BS 5930. Requirements: practical ground investigation experience; "
                "relevant qualification in geology, engineering geology, geotechnical engineering "
                "or civil engineering; full UK driving licence. Benefits: company vehicle, laptop "
                "and phone, plus fuel and expenses cards; flexible and hybrid working options; "
                "willingness to travel 75% (preferred)."
            ),
            fetched_at="2026-12-24T00:22:00+00:00",
            extra={
                "observed": True, "discovered_via": "browser_observation",
                "observed_at": "2026-12-24T00:32:00+00:00",
                "provenance": "browser_or_manual_observation",
                "external_identity": {"host_family": "indeed", "external_id": "307de06cf1ec1109"},
                "canonical_url_key": "https://uk.indeed.com::jk=307de06cf1ec1109",
                "work_mode": "hybrid", "expenses_paid": True,
                "location_status": "unknown",
                "location_reason": "could not geocode job location — verify manually",
                "posted_by": "unknown", "requirements_status": "match", "requirements_unmet": [],
            },
        )
        await _insert_sources(
            conn, "ced36f5dc1a1c581", "indeed",
            "https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
            None, discovered_via="browser_observation",
            first_seen="2026-12-24T00:22:00+00:00", last_seen="2026-12-24T00:22:00+00:00",
        )
        await _insert_app(
            conn, id="app_6c6912a635bb", job_id="job_ced36f5dc1a1c581", cv_id="cv_geo",
            status="submitted", created_at="2026-12-24T00:34:17+00:00",
            updated_at="2026-12-24T00:38:30+00:00", submitted_at="2026-12-24T00:38:30+00:00",
            notes="User explicitly approved Groundsolve Ltd — Geotechnical Site Engineer.",
            evidence={"portal_title": "Your application has been submitted | Indeed",
                      "screenshot": "groundsolve_submitted.png"},
            actual_cv_id="cv_geo",
            actual_cv_filename="Candidate_CV_Engineering_Geology.pdf",
        )
        # ---- IGE 3 Years+ dropped fields
        await _insert_job(
            conn,
            id="job_4430ddf25419418a", content_hash="4430ddf25419418a",
            first_seen="2026-12-24T00:21:49+00:00", last_seen="2026-12-24T00:21:49+00:00",
            source="indeed", url="https://uk.indeed.com/viewjob?jk=f9d6ccfcd5a2d833",
            apply_url="https://uk.indeed.com/viewjob?jk=f9d6ccfcd5a2d833",
            title="Geo-Environmental Engineer - 3 Years+", company="IGE Consulting",
            location_text=None, salary_raw=None, salary_min=None, salary_max=None,
            description=(
                "Experienced professional within the geo-environmental industry; organising and managing, "
                "and assisting in designing, ground investigations utilising intrusive techniques for "
                "contaminated land and geotechnical purposes; authoring technical reports including "
                "environmental risk assessments, remedial recommendations, foundation recommendations "
                "and coal mining risk assessments. Minimum qualifications include a full clean driving "
                "licence and based within easily commutable distance to Manchester City Centre. "
                "£33,000-£40,000 per year, full-time, flexitime, work from home."
            ),
            fetched_at="2026-12-24T00:21:49+00:00",
            extra={
                "observed": True, "discovered_via": "browser_observation",
                "observed_at": "2026-12-24T00:30:00+00:00",
                "external_identity": {"host_family": "indeed", "external_id": "f9d6ccfcd5a2d833"},
                "work_mode": "remote", "location_status": "ok",
                "location_reason": "remote — distance irrelevant",
                "posted_by": "unknown", "requirements_status": "match", "requirements_unmet": [],
            },
        )
        await _insert_sources(
            conn, "4430ddf25419418a", "indeed",
            "https://uk.indeed.com/viewjob?jk=f9d6ccfcd5a2d833",
            None, discovered_via="browser_observation",
            first_seen="2026-12-24T00:21:49+00:00", last_seen="2026-12-24T00:21:49+00:00",
        )
        # ---- another observed row with an impossible future observed_at
        await _insert_job(
            conn,
            id="job_ffffffffffffffff", content_hash="ffffffffffffffff",
            first_seen="2026-12-23T10:00:00+00:00", last_seen="2026-12-24T00:22:00+00:00",
            source="indeed", url="https://uk.indeed.com/viewjob?jk=otherjob12345",
            title="Geologist", company="Example Ltd", location_text="Blackpool",
            salary_raw="£30,000 a year", salary_min=30000.0, salary_period="year",
            description="Graduate geologist role.",
            extra={"observed": True, "discovered_via": "browser_observation",
                   "observed_at": "2026-12-24T00:40:00+00:00", "location_status": "ok"},
        )
        for jid in ("job_b5bcbfec43dbf4aa", "job_3b57586078e515d3",
                    "job_ced36f5dc1a1c581", "job_4430ddf25419418a"):
            await db.add_search_results(conn, "sch_test", [(jid, 50.0, 1, 0, "seen_before")])
        await db.add_search_results(conn, "sch_test", [("job_3946b1b3df746856", 52.8, 11, 1, "new")])
        await conn.commit()


async def test_observation_aliases_validation_and_preservation(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    mcp, _ = create_server(settings)
    obs = {
        "source": "indeed",
        "url": "https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
        "title": "Geotechnical Site Engineer",
        "company": "Groundsolve Ltd",
        "location": "Queensferry, Flintshire CH5 2TB",
        "salary": "£34,000 - £39,000 a year",
        "description": "Primarily field-based at project sites across the UK; BS 5930 logging; "
                       "company vehicle and fuel and expenses cards; full UK driving licence.",
        "observed_at": "2099-01-01T00:00:00+00:00",
        "discovered_via": "browser_observation",
        "work_mode": "field",
    }
    res = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [obs], "query": "geology",
    }))
    assert res["stored"] == 1 and res["invalid"] == 0
    jid = res["items"][0]["job_id"]
    assert res["items"][0]["history_kind"] == "none"
    job = _payload(await mcp.call_tool("get_job", {"job_ids": [jid]}))
    assert job["location_text"] == "Queensferry, Flintshire CH5 2TB"
    assert job["salary_raw"] == "£34,000 - £39,000 a year"
    assert job["salary_min"] == 34000.0 and job["salary_max"] == 39000.0
    assert job["salary_period"] == "year"
    assert job["work_mode"] == "field"
    assert job["salary_source"] == "advertised"
    assert job["history"]["history_kind"] == "none"
    assert job["observed_at"] is not None and job["observed_at"] < "2099-01-01T00:00:00+00:00"
    con = sqlite3.connect(settings.db_path)
    extra = json.loads(con.execute("SELECT extra FROM jobs WHERE id=?", (jid,)).fetchone()[0])
    con.close()
    now_iso = datetime.now(tz=UTC).isoformat(timespec="seconds")
    assert extra["observed_at"] <= now_iso
    assert extra["received_at"] == extra["observed_at"]
    assert extra.get("observed_at_future_ignored") is True
    assert extra["work_mode_source"] == "observed_payload"

    # Unknown field is rejected per row, valid rows still stored.
    second = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [
            {"source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=validsingle1",
             "title": "Graduate Geologist", "company": "Valid Co",
             "location_text": "Blackpool", "salary_raw": "£30,000 a year",
             "description": "Graduate role."},
            {"source": "indeed", "title": "Bad", "unknown_field": "x"},
        ],
        "query": "geology",
    }))
    assert second["invalid"] == 1 and second["stored"] == 1
    assert any("unknown_field" in str(i.get("error", "")) for i in second["items"])

    # Conflicting aliases are rejected rather than silently choosing one.
    conflict = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{"source": "indeed", "title": "X", "location": "Preston",
                          "location_text": "Leeds"}],
        "query": "geology",
    }))
    assert conflict["invalid"] == 1 and conflict["stored"] == 0

    # Re-import a sparse stub and an estimate: reliable fields and observed work_mode survive.
    stub = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
            "title": "Geotechnical Site Engineer", "company": "Groundsolve Ltd",
            "description": "short",
        }],
        "query": "geology",
    }))
    assert stub["items"][0]["job_id"] == jid
    est = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
            "title": "Geotechnical Site Engineer", "company": "Groundsolve Ltd",
            "salary": "£28,000 a year (Indeed estimate)", "salary_source": "estimate",
            "location": "Preston", "work_mode": "hybrid",
            "description": "Primarily field-based role with a much longer description that must not "
                           "replace the original verified text because the salary is only an estimate.",
        }],
        "query": "geology",
    }))
    assert est["items"][0]["job_id"] == jid
    job2 = _payload(await mcp.call_tool("get_job", {"job_ids": [jid]}))
    assert job2["location_text"] == "Queensferry, Flintshire CH5 2TB"
    assert job2["salary_raw"] == "£34,000 - £39,000 a year"
    assert job2["salary_min"] == 34000.0 and job2["salary_max"] == 39000.0
    assert job2["salary_source"] == "advertised"
    assert "short" not in (job2.get("description") or "")
    con = sqlite3.connect(settings.db_path)
    extra2 = json.loads(con.execute("SELECT extra FROM jobs WHERE id=?", (jid,)).fetchone()[0])
    con.close()
    assert extra2["work_mode"] == "field"
    assert extra2["work_mode_source"] == "observed_payload"

    # A placeholder salary may be replaced later by a real advertised salary.
    ph = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=placeholder1",
            "title": "Graduate Geologist", "company": "Placeholder Co",
            "location": "Blackpool", "salary": "Not disclosed",
            "description": "Graduate geology role.",
        }],
        "query": "geology",
    }))
    ph_id = ph["items"][0]["job_id"]
    real = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=placeholder1",
            "title": "Graduate Geologist", "company": "Placeholder Co",
            "location": "Blackpool", "salary": "£31,000 - £35,000 a year",
            "description": "Graduate geology role.",
        }],
        "query": "geology",
    }))
    assert real["items"][0]["job_id"] == ph_id
    ph_job = _payload(await mcp.call_tool("get_job", {"job_ids": [ph_id]}))
    assert ph_job["salary_raw"] == "£31,000 - £35,000 a year"
    assert ph_job["salary_min"] == 31000.0 and ph_job["salary_max"] == 35000.0
    assert ph_job["salary_source"] == "advertised"


async def test_conflicts_prevent_similarity_and_polluted_url_merges(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    mcp, _ = create_server(settings)

    async def submit(observations):
        return _payload(await mcp.call_tool("submit_job_observations", {
            "observations": observations, "query": "geo environmental engineer",
        }))

    # 1) IGE vs Hardgate: same title, different company/location -> separate rows.
    hardgate = {
        "source": "adzuna", "url": "https://www.adzuna.co.uk/jobs/details/5981031130",
        "title": "Graduate Geo-Environmental Engineer", "company": "Hardgate Consulting",
        "location": "Stanley, Liverpool", "salary": "£28,000 - £36,000 a year",
        "description": "Our award-winning multi-disciplinary engineering consultancy client is seeking "
                       "a Graduate Geo-Environmental Engineer.",
    }
    ige_grad = {
        "source": "indeed", "url": f"https://uk.indeed.com/viewjob?jk={migrate.IGE_GRAD_JK}",
        "title": migrate.IGE_GRAD_TITLE, "company": "IGE Consulting",
        "location": "Manchester M2", "salary": "£26,000 - £30,000 a year",
        "description": migrate.IGE_GRAD_DESC,
    }
    ige_3y = {
        "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=f9d6ccfcd5a2d833",
        "title": "Geo-Environmental Engineer - 3 Years+", "company": "IGE Consulting",
        "location": "Manchester M2", "salary": "£33,000 - £40,000 a year",
        "description": "Experienced geo-environmental professional; full clean driving licence; "
                       "work from home; £33,000-£40,000 per year.",
    }
    r1 = await submit([hardgate, ige_grad, ige_3y])
    assert r1["stored"] == 3
    ids = [it["job_id"] for it in r1["items"]]
    assert len(set(ids)) == 3, f"conflicting companies/levels must stay separate: {r1['items']}"
    h_job = _payload(await mcp.call_tool("get_job", {"job_ids": [ids[0]]}))
    i_job = _payload(await mcp.call_tool("get_job", {"job_ids": [ids[1]]}))
    assert h_job["company"] == "Hardgate Consulting" and h_job["location_text"] == "Stanley, Liverpool"
    assert i_job["company"] == "IGE Consulting" and i_job["location_text"] == "Manchester M2"
    assert i_job["work_mode"] == "field"
    assert i_job["salary_min"] == 26000.0 and i_job["salary_max"] == 30000.0
    i3 = _payload(await mcp.call_tool("get_job", {"job_ids": [ids[2]]}))
    assert i3["company"] == "IGE Consulting" and i3["salary_min"] == 33000.0
    assert "3 Years+" in i3["title"] and "Graduate" not in i3["title"]
    assert "b47eeb76b671876c" not in json.dumps(h_job)

    # 2) AECOM Senior vs Engineering Geologist: seniority conflict prevents fuzzy merge.
    senior = {
        "source": "adzuna", "url": "https://www.adzuna.co.uk/jobs/details/5980292942",
        "title": "Senior Engineering Geologist", "company": "AECOM",
        "location": "Manchester, Greater Manchester", "salary": "£38828.87 a year",
        "description": "Company Description Work with Us. Change the World. At AECOM, we're delivering a better world.",
    }
    aecom_eg = {
        "source": "indeed", "url": f"https://uk.indeed.com/viewjob?jk={migrate.AECOM_JK}",
        "title": "Engineering Geologist", "company": "AECOM",
        "location": "Manchester, Greater Manchester", "salary": "Not disclosed",
        "work_mode": "hybrid", "description": migrate.AECOM_EG_DESC,
    }
    r2 = await submit([senior, aecom_eg])
    assert r2["stored"] == 2
    s_id, eg_id = [it["job_id"] for it in r2["items"]]
    assert s_id != eg_id
    assert r2["items"][1]["conflict_reason"] == "distinct_seniority"
    s_job = _payload(await mcp.call_tool("get_job", {"job_ids": [s_id]}))
    eg_job = _payload(await mcp.call_tool("get_job", {"job_ids": [eg_id]}))
    assert s_job["title"] == "Senior Engineering Geologist"
    assert s_job["description"].startswith("Company Description")
    assert s_job["work_mode"] is None and s_job["requirements_status"] in ("unknown", None)
    assert eg_job["title"] == "Engineering Geologist"
    assert eg_job["work_mode"] == "hybrid"
    assert eg_job["description"].startswith("We are seeking a Engineering Geologist")
    assert eg_job["salary_min"] is None

    # 3) Already-linked polluted URL (legacy exact_url link) must still be conflict-checked.
    s2 = _settings(tmp_path, db_name="legacy.db")
    mcp2, _ = create_server(s2)
    senior_hash = job_hash("Senior Engineering Geologist", "AECOM",
                           "Manchester, Greater Manchester", None)
    async with db.connect(s2.db_path) as conn:
        await _insert_job(
            conn, id=f"job_{senior_hash}", content_hash=senior_hash,
            first_seen="2026-12-06T18:57:38+00:00", last_seen="2026-12-23T14:13:43+00:00",
            source="adzuna", source_job_id="5980292942",
            url="https://www.adzuna.co.uk/jobs/details/5980292942",
            title="Senior Engineering Geologist", company="AECOM",
            location_text="Manchester, Greater Manchester",
            description="Company Description Work with Us. Change the World. At AECOM.",
            extra={"work_mode": None},
        )
        await _insert_sources(
            conn, senior_hash, "indeed",
            f"https://uk.indeed.com/viewjob?jk={migrate.AECOM_JK}",
            None, discovered_via="legacy_migration",
            first_seen="2026-12-23T14:13:43+00:00", last_seen="2026-12-23T14:13:43+00:00",
        )
        await conn.commit()
    legacy_senior_id = f"job_{senior_hash}"
    r_legacy = _payload(await mcp2.call_tool("submit_job_observations", {
        "observations": [aecom_eg], "query": "engineering geologist",
    }))
    assert r_legacy["stored"] == 1
    legacy_eg_id = r_legacy["items"][0]["job_id"]
    assert legacy_eg_id != legacy_senior_id
    assert r_legacy["items"][0]["conflict_reason"] == "same_url_different_seniority"
    legacy_senior = _payload(await mcp2.call_tool("get_job", {"job_ids": [legacy_senior_id]}))
    assert legacy_senior["title"] == "Senior Engineering Geologist"
    assert legacy_senior["description"].startswith("Company Description")
    assert legacy_senior["work_mode"] is None
    legacy_eg = _payload(await mcp2.call_tool("get_job", {"job_ids": [legacy_eg_id]}))
    assert legacy_eg["title"] == "Engineering Geologist" and legacy_eg["work_mode"] == "hybrid"

    # 4) Distinct significant external IDs never fuzzy-merge, even with identical content.
    tt_old = {
        "source": "adzuna", "url": "https://www.adzuna.co.uk/jobs/details/5953421678",
        "title": "Engineering Geologist", "company": "Tetra Tech",
        "location": "Manchester, Greater Manchester", "salary": "£41593.43 a year",
        "description": "Join Coffey Geotechnics, a Tetra Tech company.",
    }
    tt_new = {
        "source": "adzuna", "url": "https://www.adzuna.co.uk/jobs/details/5990058914",
        "title": "Engineering Geologist", "company": "Tetra Tech",
        "location": "Manchester, Greater Manchester", "salary": "£41593.43 a year",
        "description": "Join Coffey Geotechnics, a Tetra Tech company.",
    }
    r4 = await submit([tt_old, tt_new])
    assert r4["stored"] == 2
    assert r4["items"][0]["job_id"] != r4["items"][1]["job_id"]
    assert r4["items"][1]["conflict_reason"] in ("distinct_external_id", "hash_collision_distinct_external_id")


async def test_migration_on_polluted_copy_backup_restore_and_unified_history(tmp_path: Path) -> None:
    db_path = tmp_path / "polluted.db"
    settings = _settings(tmp_path, db_name="polluted.db")
    await _seed_polluted_copy(db_path)
    before_sig = migrate._apps_signature(sqlite3.connect(str(db_path)))
    before_counts = migrate._integrity(sqlite3.connect(str(db_path)))["counts"]

    plan = migrate.dry_run(db_path, settings)
    assert plan["change_count"] >= 8
    assert plan["applications_unchanged"] is True
    assert migrate._integrity(sqlite3.connect(str(db_path)))["counts"] == before_counts

    backup_dir = tmp_path / "backups"
    report = migrate.apply(db_path, backup_dir, settings)
    assert Path(report["backup_path"]).exists()
    assert report["applications_unchanged"] is True
    assert report["applications_before"] == before_sig == report["applications_after"]
    assert report["integrity_after"]["quick_check"] == "ok"
    assert report["integrity_after"]["foreign_key_violations"] == 0

    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row

    def job(jid):
        r = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        return dict(r) if r else None

    def extra(jid):
        return json.loads(job(jid)["extra"] or "{}")

    def rows(sql, args=()):
        return [dict(r) for r in con.execute(sql, args).fetchall()]

    # IGE and Hardgate separated; own descriptions/fields restored.
    h = job("job_b5bcbfec43dbf4aa")
    assert h["company"] == "Hardgate Consulting" and "Liverpool" in h["description"]
    assert migrate.IGE_GRAD_JK not in json.dumps(h)
    hx = extra("job_b5bcbfec43dbf4aa")
    assert hx.get("work_mode") is None and hx["distance_miles"] == 31
    assert hx["location_status"] == "unknown"
    assert "Hardgate Consulting" in hx["posted_by_reason"]
    assert hx["salary_source"] == "employer"
    assert hx["requirements_status"] == "unknown"
    assert rows("SELECT * FROM job_sources WHERE content_hash='b5bcbfec43dbf4aa'")[0]["source"] == "adzuna"

    ige = job("job_120e7dd1c3b8c073")
    assert ige and ige["company"] == "IGE Consulting" and ige["title"] == migrate.IGE_GRAD_TITLE
    assert ige["location_text"] == "Manchester M2"
    assert ige["salary_raw"] == "£26,000 - £30,000 a year"
    assert ige["salary_min"] == 26000.0 and ige["salary_max"] == 30000.0
    ix = extra("job_120e7dd1c3b8c073")
    assert ix["work_mode"] == "field" and ix["salary_source"] == "advertised"
    assert ix["observed_at"] <= ige["last_seen"]
    assert migrate.IGE_GRAD_JK in json.dumps(
        rows("SELECT * FROM job_source_urls WHERE content_hash='120e7dd1c3b8c073'")
    )
    assert rows("SELECT * FROM applications WHERE job_id='job_120e7dd1c3b8c073'") == []

    # AECOM Senior does not inherit foreign level; Engineering Geologist is separate.
    s = job("job_3b57586078e515d3")
    assert s["title"] == "Senior Engineering Geologist"
    assert s["description"].startswith("Company Description Work with Us")
    assert s["salary_min"] == 38828.87
    sx = extra("job_3b57586078e515d3")
    assert sx.get("work_mode") is None and sx["distance_miles"] == 42
    sz = [r["source_url"] for r in rows(
        "SELECT source_url FROM job_source_urls WHERE content_hash='3b57586078e515d3'"
    )]
    assert all(migrate.AECOM_JK not in (u or "") for u in sz)
    eg = job("job_c86dc7b2540ce434")
    assert eg and eg["title"] == "Engineering Geologist" and eg["company"] == "AECOM"
    assert eg["salary_raw"] == "Not disclosed" and eg["salary_min"] is None
    assert eg["description"].startswith("We are seeking a Engineering Geologist")
    ex = extra("job_c86dc7b2540ce434")
    assert ex["work_mode"] == "hybrid" and ex["work_mode_source"] == "observed_payload"
    assert ex["requirements_status"] in ("gap", "match", "unknown")
    assert any(a["kind"] == "unverified_legacy_source_link" for a in report["ambiguous"])
    assert any("5980292944" in str(a.get("url")) for a in report["ambiguous"])

    # Tetra Tech: one canonical row, prior application preserved, search_results moved.
    assert job("job_3946b1b3df746856") is None
    tt = job("job_1f842bb287c12cbc")
    assert tt and tt["source_job_id"] == "5953421678"
    assert "£41593.43" in tt["salary_raw"] and "£41,593" not in tt["salary_raw"]
    assert "Launch your career" in tt["description"]
    tx = extra("job_1f842bb287c12cbc")
    assert tx["duplicate_rows_merged"][0]["job_id"] == "job_3946b1b3df746856"
    assert tx.get("vacancy_closed") is False
    jsu = {r["source_job_id"] for r in rows(
        "SELECT source_job_id FROM job_source_urls WHERE content_hash='1f842bb287c12cbc'"
    )}
    assert {"5953421678", "5990058914"} <= jsu
    assert rows("SELECT id, status FROM applications WHERE id='app_bc2248eedab9'") == [
        {"id": "app_bc2248eedab9", "status": "submitted"}
    ]
    sr = rows("SELECT job_id, is_new FROM search_results WHERE search_id='sch_test' AND job_id='job_1f842bb287c12cbc'")
    assert len(sr) == 1
    assert rows("SELECT * FROM search_results WHERE job_id='job_3946b1b3df746856'") == []

    # Groundsolve keeps fields + prior application; IGE 3 Years+ fields restored.
    gs = job("job_ced36f5dc1a1c581")
    assert gs["location_text"] == migrate.GROUNDSOLVE_LOCATION
    assert gs["salary_raw"] == migrate.GROUNDSOLVE_SALARY_RAW
    assert gs["salary_min"] == 34000.0 and gs["salary_max"] == 39000.0
    gx = extra("job_ced36f5dc1a1c581")
    assert gx["work_mode"] == "field" and gx["work_mode_source"] == "observed_payload"
    assert gx["salary_source"] == "advertised"
    assert gx["observed_at"] <= gs["last_seen"]
    app = rows("SELECT * FROM applications WHERE id='app_6c6912a635bb'")[0]
    assert app["job_id"] == "job_ced36f5dc1a1c581" and app["status"] == "submitted"
    assert app["actual_cv_id"] == "cv_geo"
    assert app["actual_cv_filename"] == "Candidate_CV_Engineering_Geology.pdf"
    assert "submitted | Indeed" in app["evidence"]

    i3 = job("job_4430ddf25419418a")
    assert i3["location_text"] == "Manchester M2"
    assert i3["salary_raw"] == "£33,000 - £40,000 a year"
    assert i3["salary_min"] == 33000.0 and i3["salary_max"] == 40000.0
    assert extra("job_4430ddf25419418a")["observed_at"] == i3["last_seen"]
    other = job("job_ffffffffffffffff")
    assert extra("job_ffffffffffffffff")["observed_at"] == other["last_seen"]

    # Second dry-run makes zero changes.
    second = migrate.dry_run(db_path, settings)
    assert second["change_count"] == 0 and second["changes"] == []
    con.close()

    # ---- Unified history status across every tool path.
    mcp, _ = create_server(settings)

    gs_id = "job_ced36f5dc1a1c581"
    chk = _payload(await mcp.call_tool("check_applied", {"job_ids": [gs_id]}))
    gs_res = chk["results"][0]
    assert gs_res["prior_application"] is True
    assert gs_res["history_kind"] == "confirmed"
    assert [m["id"] for m in gs_res["confirmed_matches"]] == ["app_6c6912a635bb"]

    gj = _payload(await mcp.call_tool("get_job", {"job_ids": [gs_id]}))
    assert gj["history"]["history_kind"] == "confirmed"
    assert gj["history"]["prior_application"] is True

    ev = _payload(await mcp.call_tool("evaluate_jobs", {
        "job_ids": [gs_id], "constraints": {"ignore_location": True}, "compact": False,
    }))
    verdict = next(v for v in ev["verdicts"] if v["job_id"] == gs_id)
    assert verdict["gates"]["already_applied"] == "verified_fail"
    card = next(c for g in ev["groups"].values() for c in g if c.get("job_id") == gs_id)
    assert card["history_status"] == "already_applied"

    started = _payload(await mcp.call_tool("start_application", {"job_id": gs_id}))
    assert started["ok"] is True and started["already_exists"] is True
    assert "Do NOT submit again" in " ".join(started["cautions"])

    srch = _payload(await mcp.call_tool("search_jobs", {"search_id": "sch_test", "limit": 30}))
    brief = next((r for r in srch["results"] if r["job_id"] == gs_id), None)
    if brief is not None:
        assert brief["already_applied"] is True and brief["history_kind"] == "confirmed"

    # AECOM Engineering Geologist must NOT borrow an unrelated AECOM application (different role).
    eg_id = "job_c86dc7b2540ce434"
    async with db.connect(settings.db_path) as conn:
        await _insert_job(
            conn, id="job_aecom_other", content_hash="aecomotherhash",
            first_seen="2026-08-01T00:00:00+00:00", last_seen="2026-08-02T00:00:00+00:00",
            source="totaljobs",
            url="https://www.totaljobs.com/job/trainee-engineering-geologist/aecom-job1",
            title="Trainee Engineering Geologist", company="AECOM",
            location_text="Manchester", description="Trainee role.",
        )
        await _insert_app(
            conn, id="app_aecom_other", job_id="job_aecom_other", status="rejected",
            created_at="2026-08-28T19:58:30+00:00", updated_at="2026-09-18T16:13:27+00:00",
            notes="rejected", evidence={"x": 1},
        )
        await conn.commit()
    eg_chk = _payload(await mcp.call_tool("check_applied", {"job_ids": [eg_id]}))
    eg_res = eg_chk["results"][0]
    assert eg_res["prior_application"] is False
    assert eg_res["history_kind"] in ("none", "possible")
    assert "app_aecom_other" not in [m["id"] for m in eg_res["confirmed_matches"]]
    assert "app_aecom_other" not in [m["id"] for m in eg_res["possible_matches"]]
    eg_job = _payload(await mcp.call_tool("get_job", {"job_ids": [eg_id]}))
    assert eg_job["history"]["prior_application"] is False
    pre = _payload(await mcp.call_tool("start_application", {"job_id": eg_id}))
    assert pre["ok"] is False and pre.get("needs_user_permission") is True

    # Re-importing the IGE Graduate observation on the migrated DB stays on its own row.
    re_ige = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "indeed",
            "url": f"https://uk.indeed.com/viewjob?jk={migrate.IGE_GRAD_JK}",
            "title": migrate.IGE_GRAD_TITLE, "company": "IGE Consulting",
            "location": "Manchester M2", "salary": "£26,000 - £30,000 a year",
            "description": migrate.IGE_GRAD_DESC,
        }],
        "query": "graduate geo environmental",
    }))
    assert re_ige["items"][0]["job_id"] == "job_120e7dd1c3b8c073"
    # Re-importing Tetra Tech Adzuna 5990058914 stays on canonical row and keeps history.
    re_tt = _payload(await mcp.call_tool("submit_job_observations", {
        "search_id": "sch_test",
        "observations": [{
            "source": "adzuna",
            "url": "https://www.adzuna.co.uk/jobs/details/5990058914",
            "title": "Engineering Geologist", "company": "Tetra Tech",
            "location": "Manchester, Greater Manchester",
            "salary": "£41,593 per year (Adzuna estimate)",
            "description": "Launch your career with one of the UK's leading ground engineering consultancies.",
        }],
        "query": "engineering geologist",
    }))
    assert re_tt["items"][0]["job_id"] == "job_1f842bb287c12cbc"
    assert re_tt["items"][0]["prior_application"] is True
    assert re_tt["items"][0]["history_kind"] == "confirmed"
    # Groundsolve prior application survives re-import and reference checks.
    re_gs = _payload(await mcp.call_tool("submit_job_observations", {
        "observations": [{
            "source": "indeed", "url": "https://uk.indeed.com/viewjob?jk=307de06cf1ec1109",
            "title": "Geotechnical Site Engineer", "company": "Groundsolve Ltd",
            "location": "Queensferry, Flintshire CH5 2TB",
            "salary": "£34,000 - £39,000 a year", "work_mode": "field",
            "description": "Primarily field-based at project sites across the UK; BS 5930 logging.",
        }],
        "query": "geotechnical",
    }))
    assert re_gs["items"][0]["job_id"] == "job_ced36f5dc1a1c581"
    assert re_gs["items"][0]["prior_application"] is True
    assert re_gs["items"][0]["history_kind"] == "confirmed"

    # Restore backup: original polluted state returns and applications match backup.
    restored = migrate.restore_backup(db_path, Path(report["backup_path"]))
    assert restored["ok"] is True and restored["applications_match_backup"] is True
    assert restored["applications"] == before_sig
    con = sqlite3.connect(str(db_path))
    assert con.execute("SELECT COUNT(*) FROM jobs WHERE id='job_120e7dd1c3b8c073'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM jobs WHERE id='job_3946b1b3df746856'").fetchone()[0] == 1
    assert con.execute("SELECT location_text, salary_raw FROM jobs WHERE id='job_ced36f5dc1a1c581'").fetchone() == (None, None)
    con.close()
    again = migrate.dry_run(db_path, settings)
    assert again["change_count"] >= 8


def test_migration_transaction_rolls_back_on_error(tmp_path: Path) -> None:
    db_path = tmp_path / "rollback.db"
    settings = _settings(tmp_path, db_name="rollback.db")
    import asyncio

    asyncio.run(_seed_polluted_copy(db_path))
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TRIGGER block_tetra_delete BEFORE DELETE ON jobs "
        "WHEN old.id='job_3946b1b3df746856' BEGIN SELECT RAISE(ABORT,'forced rollback'); END"
    )
    con.commit()
    con.close()
    before = migrate._apps_signature(sqlite3.connect(str(db_path)))
    counts_before = migrate._integrity(sqlite3.connect(str(db_path)))["counts"]
    with pytest.raises(sqlite3.IntegrityError):
        migrate._run_in_transaction(db_path, settings, commit=True)
    after = migrate._apps_signature(sqlite3.connect(str(db_path)))
    counts_after = migrate._integrity(sqlite3.connect(str(db_path)))["counts"]
    assert before == after and counts_before == counts_after
    con = sqlite3.connect(str(db_path))
    assert con.execute("SELECT COUNT(*) FROM jobs WHERE id='job_120e7dd1c3b8c073'").fetchone()[0] == 0
    assert con.execute("SELECT location_text FROM jobs WHERE id='job_ced36f5dc1a1c581'").fetchone()[0] is None
    con.close()
