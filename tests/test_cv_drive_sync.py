"""Google Drive public CV sync, two-track selection and history preservation.

All cloud changes use isolated synthetic DOCX files served by a local HTTP
server; the real user CVs on Google Drive are never modified by tests.
"""
from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from docx import Document

from work_researcher import cv_sync, cvmanager, dedup, persistence as db
from work_researcher import server as server_mod
from work_researcher.config import load_settings
from work_researcher.domain import JobCard
from work_researcher.server import create_server

FIX = Path(__file__).parent / "fixtures"
GEO_NAME = "Andrew_Remniow_CV_Engineering_Geology.docx"
DATA_NAME = "Andrew_Remniow_CV_Data_Engineering.docx"
GEO_ID = "geo_file_id"
DATA_ID = "data_file_id"


def make_cv_docx(kind: str, version: str = "v1") -> bytes:
    """Build a small synthetic DOCX whose content fits the named CV track."""
    doc = Document()
    doc.add_paragraph("Test Candidate")
    if kind == "engineering_geology":
        doc.add_heading("Engineering Geologist", level=1)
        doc.add_paragraph("PROFILE")
        doc.add_paragraph(
            "Engineering Geologist with BSc Geology, ground investigation, geotechnical "
            "engineering, borehole logging, soil and rock sampling, geophysics and "
            "geo-environmental fieldwork."
        )
        doc.add_paragraph("WORK EXPERIENCE")
        doc.add_paragraph(
            "Geologist / Site Lead - trial pits, borehole supervision, ground investigation."
        )
        doc.add_paragraph("EDUCATION")
        doc.add_paragraph("BSc Geology")
        doc.add_paragraph("SKILLS")
        doc.add_paragraph("Ground investigation, geotechnical, logging, HSE, Excel, basic Python")
    else:
        doc.add_heading("Data Engineer", level=1)
        doc.add_paragraph("PROFILE")
        doc.add_paragraph(
            "Data Engineer and Software Engineer with Python, SQL, PostgreSQL, ETL pipelines, "
            "REST APIs, Docker, AWS, GIS and data analytics."
        )
        doc.add_paragraph("WORK EXPERIENCE")
        doc.add_paragraph(
            "Geotechnical Data Engineer - SQL PostgreSQL Python data pipelines."
        )
        doc.add_paragraph("Software Engineer - C# .NET backend APIs Docker AWS Git CI/CD.")
        doc.add_paragraph("EDUCATION")
        doc.add_paragraph("MSc Computer Science with Data Analytics")
        doc.add_paragraph("SKILLS")
        doc.add_paragraph(
            "Python, SQL, PostgreSQL, pandas, REST APIs, Docker, Linux, AWS, GIS, Power BI"
        )
    doc.add_paragraph(f"CV VERSION {version}")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


class DriveServer:
    """Tiny local HTTP server emulating public Google Drive direct downloads."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {
            GEO_ID: make_cv_docx("engineering_geology"),
            DATA_ID: make_cv_docx("data_engineering"),
        }
        self.force_error: set[str] = set()
        self.force_html: set[str] = set()
        self.requests: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401 - silence test output
                return

            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                file_id = (parse_qs(parsed.query).get("id") or [""])[0]
                owner.requests.append(file_id)
                if file_id in owner.force_error:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"temporarily unavailable")
                    return
                if file_id in owner.force_html:
                    body = b"<!DOCTYPE html><html><body>Google Drive sign in</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                data = owner.files.get(file_id)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Last-Modified",
                    owner.version_header(file_id),
                )
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def version_header(self, file_id: str) -> str:
        data = self.files.get(file_id, b"")
        return f"Mon, 01 Jan 2026 00:00:{sum(data) % 60:02d} GMT"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def count(self, file_id: str | None = None) -> int:
        if file_id is None:
            return len(self.requests)
        return sum(1 for f in self.requests if f == file_id)

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def drive():
    srv = DriveServer()
    yield srv
    srv.stop()


def _settings(tmp_path: Path, drive: DriveServer, *, min_interval: float = 0):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        f'[cv_sync]\nenabled = true\nauto_check = true\nmin_interval_seconds = {min_interval}\n'
        'timeout_seconds = 5\n'
        f'download_url_template = "{drive.base_url}/uc?export=download&id={{file_id}}"\n'
        '[[cv_sync.documents]]\n'
        'track = "engineering_geology"\n'
        f'filename = "{GEO_NAME}"\n'
        f'drive_file_id = "{GEO_ID}"\n'
        '[[cv_sync.documents]]\n'
        'track = "data_engineering"\n'
        f'filename = "{DATA_NAME}"\n'
        f'drive_file_id = "{DATA_ID}"\n',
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


async def _active_cvs(settings) -> list[dict]:
    async with db.connect(settings.db_path) as conn:
        return await db.list_cvs(conn, include_non_cv=False)


async def _index_rows(settings) -> dict[str, dict]:
    async with db.connect(settings.db_path) as conn:
        rows = await db.list_cvs(conn, include_non_cv=True, include_inactive=True)
    return {r["filename"]: r for r in rows}


# --------------------------------------------------------------- sync tests ----


async def test_initial_sync_downloads_two_active_cvs(tmp_path: Path, drive: DriveServer) -> None:
    s = _settings(tmp_path, drive)
    result = await cv_sync.sync_cvs_from_drive(s, trigger="test_initial")

    assert result["enabled"] and result["all_checksums_match"] is True
    assert result["files_written"] == 2 and result["reindexed"] == 2
    assert sorted(result["restored"]) == sorted([GEO_NAME, DATA_NAME])
    assert (s.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    assert (s.cv_dir / DATA_NAME).read_bytes() == drive.files[DATA_ID]

    active = await _active_cvs(s)
    assert sorted(c["filename"] for c in active) == sorted([GEO_NAME, DATA_NAME])
    assert {c["purpose"] for c in active} == {"engineering_geology", "data_engineering"}
    async with db.connect(s.db_path) as conn:
        full = [await db.get_cv(conn, c["id"]) for c in active]
    assert all(c["doc_type"] == "cv" and c["full_text"] for c in full)
    assert drive.count() == 2


async def test_repeat_run_unchanged_writes_nothing_and_reindexes_nothing(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="first")
    before = await _index_rows(s)
    geo_stat_before = (s.cv_dir / GEO_NAME).stat().st_mtime_ns
    drive.requests.clear()

    result = await cv_sync.sync_cvs_from_drive(s, trigger="second")

    assert result["files_written"] == 0
    assert result["reindexed"] == 0
    assert result["index_stale"] is False
    assert result["updated"] == [] and result["restored"] == [] and result["repaired"] == []
    assert sorted(result["unchanged"]) == sorted([GEO_NAME, DATA_NAME])
    assert result["all_checksums_match"] is True
    assert drive.count() == 2  # in-memory checksum check only, no disk writes
    after = await _index_rows(s)
    assert {n: rows["indexed_at"] for n, rows in before.items()} == {
        n: rows["indexed_at"] for n, rows in after.items()
    }
    assert (s.cv_dir / GEO_NAME).stat().st_mtime_ns == geo_stat_before


async def test_one_cv_changed_updates_only_that_cv(tmp_path: Path, drive: DriveServer) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    before = await _index_rows(s)
    drive.files[GEO_ID] = make_cv_docx("engineering_geology", version="v2")

    result = await cv_sync.sync_cvs_from_drive(s, trigger="one_changed")

    assert result["updated"] == [GEO_NAME]
    assert result["unchanged"] == [DATA_NAME]
    assert result["files_written"] == 1
    assert result["reindexed"] == 1
    assert result["documents"][0]["checksum_match"] is True
    assert result["documents"][1]["checksum_match"] is True
    assert (s.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    assert (s.cv_dir / DATA_NAME).read_bytes() == drive.files[DATA_ID]
    after = await _index_rows(s)
    assert after[GEO_NAME]["sha256"] != before[GEO_NAME]["sha256"]
    assert after[GEO_NAME]["sha256"] == cv_sync._sha256(drive.files[GEO_ID])
    assert after[DATA_NAME]["sha256"] == before[DATA_NAME]["sha256"]
    assert after[DATA_NAME]["sha256"] == cv_sync._sha256(drive.files[DATA_ID])
    # The superseded checksum is preserved in cv_versions (history).
    async with db.connect(s.db_path) as conn:
        versions = await db.list_cv_versions(conn, before[GEO_NAME]["id"])
    shas = [v["sha256"] for v in versions]
    assert before[GEO_NAME]["sha256"] in shas
    assert after[GEO_NAME]["sha256"] in shas
    assert versions[-1]["sha256"] == after[GEO_NAME]["sha256"]
    assert any(v["sha256"] == before[GEO_NAME]["sha256"] and v["retired_at"] for v in versions)


async def test_both_cvs_changed_updates_both(tmp_path: Path, drive: DriveServer) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    drive.files[GEO_ID] = make_cv_docx("engineering_geology", version="v2")
    drive.files[DATA_ID] = make_cv_docx("data_engineering", version="v2")

    result = await cv_sync.sync_cvs_from_drive(s, trigger="both_changed")

    assert sorted(result["updated"]) == sorted([GEO_NAME, DATA_NAME])
    assert result["files_written"] == 2 and result["reindexed"] == 2
    assert (s.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    assert (s.cv_dir / DATA_NAME).read_bytes() == drive.files[DATA_ID]


async def test_deleted_local_cv_is_restored(tmp_path: Path, drive: DriveServer) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    (s.cv_dir / GEO_NAME).unlink()

    result = await cv_sync.sync_cvs_from_drive(s, trigger="deleted")

    assert result["restored"] == [GEO_NAME]
    assert result["files_written"] == 1
    # The previous SQLite row still matches the restored bytes, so no re-extract.
    assert result["reindexed"] == 0
    assert (s.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    active = await _active_cvs(s)
    assert len(active) == 2


async def test_corrupted_local_cv_is_replaced(tmp_path: Path, drive: DriveServer) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    (s.cv_dir / DATA_NAME).write_bytes(b"PK\x03\x04 corrupted-not-a-full-zip")

    result = await cv_sync.sync_cvs_from_drive(s, trigger="corrupt")

    assert result["repaired"] == [DATA_NAME]
    assert result["files_written"] == 1
    assert (s.cv_dir / DATA_NAME).read_bytes() == drive.files[DATA_ID]
    active = await _active_cvs(s)
    assert len(active) == 2
    data_row = next(c for c in active if c["filename"] == DATA_NAME)
    assert data_row["sha256"] == cv_sync._sha256(drive.files[DATA_ID])
    assert "Data Engineer" in data_row["text_preview"] or "Data Engineer" in data_row["full_text"]


async def test_stale_sqlite_index_is_reindexed_without_rewriting_file(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    async with db.connect(s.db_path) as conn:
        await conn.execute(
            "UPDATE cvs SET sha256='stale', full_text='', text_preview='stale' WHERE filename=?",
            (GEO_NAME,),
        )
        await conn.commit()
    before_stat = (s.cv_dir / GEO_NAME).stat().st_mtime_ns
    drive.requests.clear()

    result = await cv_sync.sync_cvs_from_drive(s, trigger="stale_index")

    assert result["files_written"] == 0
    assert result["updated"] == []
    assert result["reindexed"] == 1
    assert result["index_stale"] is True
    assert (s.cv_dir / GEO_NAME).stat().st_mtime_ns == before_stat
    assert (s.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    row = (await _index_rows(s))[GEO_NAME]
    assert row["sha256"] == cv_sync._sha256(drive.files[GEO_ID])
    async with db.connect(s.db_path) as conn:
        full_row = await db.get_cv(conn, row["id"])
    assert "Engineering Geologist" in full_row["full_text"]
    assert "stale" not in full_row["text_preview"]


async def test_drive_unavailable_uses_last_verified_local_copy(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    before_geo = (s.cv_dir / GEO_NAME).read_bytes()
    before_data = (s.cv_dir / DATA_NAME).read_bytes()
    before_rows = await _index_rows(s)
    drive.force_error = {GEO_ID, DATA_ID}

    result = await cv_sync.sync_cvs_from_drive(s, trigger="offline")

    assert result["files_written"] == 0 and result["reindexed"] == 0
    assert result["submission_ready"] is True
    for doc in result["documents"]:
        assert doc["status"] == "local_fallback_unverified"
        assert doc["used_cached"] is True and doc["trusted"] is True
        assert doc["cloud_fresh"] is False and doc["checksum_match"] is None
    assert any("Google Drive unavailable" in w for w in result["warnings"])
    assert (s.cv_dir / GEO_NAME).read_bytes() == before_geo
    assert (s.cv_dir / DATA_NAME).read_bytes() == before_data
    after_rows = await _index_rows(s)
    assert {n: r["sha256"] for n, r in before_rows.items()} == {
        n: r["sha256"] for n, r in after_rows.items()
    }


async def test_drive_unavailable_untracked_local_is_not_submittable(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    (s.cv_dir / GEO_NAME).write_bytes(drive.files[GEO_ID])
    (s.cv_dir / DATA_NAME).write_bytes(drive.files[DATA_ID])
    drive.force_error = {GEO_ID, DATA_ID}

    result = await cv_sync.sync_cvs_from_drive(s, trigger="offline_first")

    assert result["submission_ready"] is False
    for doc in result["documents"]:
        assert doc["status"] == "local_fallback_unverified_untracked"
        assert doc["trusted"] is False and doc["submission_ready"] is False
    async with db.connect(s.db_path) as conn:
        row = await db.get_cv(conn, str(s.cv_dir / GEO_NAME))
        ok, err = await cv_sync.validate_cv_for_submission(s, conn, row)
    assert ok is False and "verified" in (err or "").lower()


async def test_download_error_keeps_previous_file_working(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    before = (s.cv_dir / GEO_NAME).read_bytes()
    drive.force_error = {GEO_ID}
    drive.files[DATA_ID] = make_cv_docx("data_engineering", version="v2")

    result = await cv_sync.sync_cvs_from_drive(s, trigger="one_error")

    assert (s.cv_dir / GEO_NAME).read_bytes() == before
    geo_doc = next(d for d in result["documents"] if d["filename"] == GEO_NAME)
    assert geo_doc["status"] == "local_fallback_unverified"
    assert geo_doc["trusted"] is True and geo_doc["used_cached"] is True
    assert result["updated"] == [DATA_NAME]
    assert any("Google Drive unavailable" in w for w in result["warnings"])


async def test_html_page_instead_of_docx_is_rejected(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive)
    drive.force_html = {GEO_ID}

    result = await cv_sync.sync_cvs_from_drive(s, trigger="html")

    geo_doc = next(d for d in result["documents"] if d["filename"] == GEO_NAME)
    assert geo_doc["status"] == "unavailable"
    assert "HTML" in (geo_doc["error"] or "")
    assert not (s.cv_dir / GEO_NAME).exists()
    assert not result["submission_ready"]
    data_doc = next(d for d in result["documents"] if d["filename"] == DATA_NAME)
    assert data_doc["status"] == "restored" and data_doc["trusted"] is True


async def test_failed_atomic_replace_keeps_previous_file(
    tmp_path: Path, drive: DriveServer, monkeypatch
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    before = (s.cv_dir / GEO_NAME).read_bytes()
    drive.files[GEO_ID] = make_cv_docx("engineering_geology", version="v2")

    def boom(target, data):
        raise OSError("disk full")

    monkeypatch.setattr(cv_sync, "_atomic_replace", boom)
    result = await cv_sync.sync_cvs_from_drive(s, trigger="write_fail")

    assert (s.cv_dir / GEO_NAME).read_bytes() == before
    geo_doc = next(d for d in result["documents"] if d["filename"] == GEO_NAME)
    assert geo_doc["status"] == "failed_keep_previous"
    assert geo_doc["submission_ready"] is False
    assert result["submission_ready"] is False
    assert any("Failed to update" in w for w in result["warnings"])
    async with db.connect(s.db_path) as conn:
        state = await db.get_cv_sync_state(conn, "engineering_geology")
    assert state["last_status"] == "failed_keep_previous"
    assert state["trusted"] == 1


def test_validate_docx_rejects_html_corrupt_and_truncated() -> None:
    good = make_cv_docx("data_engineering")
    assert cv_sync.validate_docx_bytes(good)[0] is True
    assert cv_sync.validate_docx_bytes(b"<html><body>sign in</body></html>")[0] is False
    assert cv_sync.validate_docx_bytes(good[: len(good) // 2])[0] is False
    assert cv_sync.validate_docx_bytes(b"PK\x03\x04 random")[0] is False
    assert cv_sync.validate_docx_bytes(b"")[0] is False


# ------------------------------------------------------ MCP automatic sync ----


async def test_mcp_auto_sync_on_task_start_and_ttl_guard(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive, min_interval=300)
    mcp, _ = create_server(s)

    status = _payload(await mcp.call_tool("get_status", {}))
    assert status["version"] == "0.5.11"
    assert status["cv_storage"]["mode"] == "google_drive_sync"
    assert len(status["cv_storage"]["cv_sync"]["documents"]) == 2
    assert drive.count() == 2
    assert status["database"]["cvs"] == 2

    # Same task: list_cvs reuses the get_status check, no extra Drive hits.
    cvs = _payload(await mcp.call_tool("list_cvs", {}))
    assert cvs["cv_count"] == 2 and drive.count() == 2
    assert cvs["cv_sync"]["cached_check"] is True


async def test_same_mcp_new_get_status_detects_google_change_without_ttl_wait(
    tmp_path: Path, drive: DriveServer
) -> None:
    """Acceptance: edit Drive, start next task -> detected even within TTL."""
    s = _settings(tmp_path, drive, min_interval=300)
    mcp, _ = create_server(s)
    first = _payload(await mcp.call_tool("get_status", {}))
    assert first["version"] == "0.5.11" and drive.count() == 2
    assert len(first["cv_storage"]["cv_sync"]["documents"]) == 2

    drive.files[GEO_ID] = make_cv_docx("engineering_geology", version="edited-in-drive")
    second = _payload(await mcp.call_tool("get_status", {}))
    check = second["cv_storage"]["cv_sync"]["last_check"]
    assert check["cached_check"] is False
    assert check["updated"] == [GEO_NAME]
    assert check["unchanged"] == [DATA_NAME]
    assert check["files_written"] == 1 and check["reindexed"] == 1
    assert drive.count() == 4
    assert (s.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    assert cv_sync._sha256((s.cv_dir / GEO_NAME).read_bytes()) == cv_sync._sha256(drive.files[GEO_ID])


async def test_mcp_restart_picks_up_cloud_change(tmp_path: Path, drive: DriveServer) -> None:
    s = _settings(tmp_path, drive, min_interval=300)
    mcp1, _ = create_server(s)
    first = _payload(await mcp1.call_tool("list_cvs", {}))
    assert first["cv_count"] == 2
    drive.files[GEO_ID] = make_cv_docx("engineering_geology", version="v2")

    # New MCP process (fresh closure/TTL) on the same config, DB and CV folder.
    s2 = _settings(tmp_path, drive, min_interval=300)
    mcp2, _ = create_server(s2)
    second = _payload(await mcp2.call_tool("list_cvs", {}))
    assert second["cv_count"] == 2
    assert second["cv_sync"]["updated"] == [GEO_NAME] or GEO_NAME in second["cv_sync"]["updated"]
    assert (s2.cv_dir / GEO_NAME).read_bytes() == drive.files[GEO_ID]
    assert cv_sync._sha256((s2.cv_dir / GEO_NAME).read_bytes()) == cv_sync._sha256(drive.files[GEO_ID])


async def test_search_jobs_triggers_sync_only_for_new_search(
    tmp_path: Path, drive: DriveServer, monkeypatch
) -> None:
    s = _settings(tmp_path, drive, min_interval=0)
    async def fake_run_search(_settings, params, prior_reports=None):
        return {}, []
    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)
    drive.requests.clear()

    first = _payload(await mcp.call_tool("search_jobs", {
        "query": "Graduate Engineering Geologist", "location": "UK",
    }))
    assert drive.count() == 2
    # Paging an existing search_id is not a new task: no Drive check.
    drive.requests.clear()
    await mcp.call_tool("search_jobs", {"search_id": first["search_id"]})
    assert drive.count() == 0


# ------------------------------------------------------- two CV selection ----


@pytest.mark.parametrize(
    "title",
    [
        "Engineering Geologist",
        "Graduate Geotechnical Engineer",
        "Geo-Environmental Engineer",
        "Ground Investigation Engineer",
        "Environmental Geoscientist",
        "Geophysicist",
        "Assistant Geologist",
        "Field Geologist",
    ],
)
async def test_engineering_geology_roles_pick_geology_cv(
    tmp_path: Path, drive: DriveServer, title: str
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    async with db.connect(s.db_path) as conn:
        selected, reason = await cvmanager.pick_cvs_for_query(conn, title)
    assert [c["filename"] for c in selected] == [GEO_NAME], (title, reason, selected)


@pytest.mark.parametrize(
    "title",
    [
        "Data Engineer",
        "Software Engineer",
        "Data Analyst",
        "GIS Developer",
        "Geospatial Data Engineer",
        "Backend Developer",
        "Database Engineer",
        "Data & Systems Engineer",
        "Automation Engineer",
        "Python Developer",
        "IT Support Technician",
    ],
)
async def test_data_engineering_roles_pick_data_cv(
    tmp_path: Path, drive: DriveServer, title: str
) -> None:
    s = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    async with db.connect(s.db_path) as conn:
        selected, reason = await cvmanager.pick_cvs_for_query(conn, title)
    assert [c["filename"] for c in selected] == [DATA_NAME], (title, reason, selected)


async def test_search_pins_correct_cv_for_both_tracks(
    tmp_path: Path, drive: DriveServer, monkeypatch
) -> None:
    s = _settings(tmp_path, drive, min_interval=0)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")

    async def fake_run_search(_settings, params, prior_reports=None):
        return {}, []

    monkeypatch.setattr(server_mod, "run_search", fake_run_search)
    mcp, _ = create_server(s)

    geo = _payload(await mcp.call_tool("search_jobs", {
        "query": "Graduate Engineering Geologist", "role_domain": "engineering_geology",
        "location": "UK", "limit_per_source": 5, "context_window": 1000000,
    }))
    data = _payload(await mcp.call_tool("search_jobs", {
        "query": "Data Engineer", "role_domain": "data_engineering",
        "location": "UK", "limit_per_source": 5, "context_window": 1000000,
    }))
    assert geo["cv_pinning"]["filename"] == GEO_NAME
    assert geo["cv_pinning"]["role_domain"] == "engineering_geology"
    assert data["cv_pinning"]["filename"] == DATA_NAME
    assert data["cv_pinning"]["role_domain"] == "data_engineering"
    assert geo["search_id"] != data["search_id"]


# ---------------------------------------------------- history & old CVs ----


async def test_list_cvs_exactly_two_and_old_archived_cv_cannot_be_selected(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive, min_interval=0)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")

    # Simulate a legacy CV referenced by application history, then removed.
    old_path = s.cv_dir / "Andrew_Remniow_CV_Software_Engineering.docx"
    old_bytes = make_cv_docx("data_engineering", version="old-software")
    old_path.write_bytes(old_bytes)
    async with db.connect(s.db_path) as conn:
        old_id = await db.upsert_cv(conn, {
            "filename": old_path.name, "path": str(old_path),
            "sha256": cv_sync._sha256(old_bytes), "size": len(old_bytes),
            "full_text": "Software Engineering CV old archived version",
            "doc_type": "cv", "purpose": "software_engineering",
        })
        card = JobCard(
            source="reed", url="https://www.reed.co.uk/jobs/old/1",
            title="Software Engineer", company="Old Employer Ltd",
            location_text="Blackpool", description="Old role.",
        )
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        app_id = await db.create_application(conn, job_id, old_id, "legacy draft")
        evidence = {"cv_sha256": cv_sync._sha256(old_bytes), "portal": "legacy"}
        await conn.execute(
            "UPDATE applications SET status='submitted', submitted_at=?, "
            "actual_cv_id=?, actual_cv_filename=?, evidence=? WHERE id=?",
            (
                "2026-12-01T10:00:00+00:00", old_id, old_path.name,
                json.dumps(evidence, ensure_ascii=False), app_id,
            ),
        )
        await conn.commit()

    old_path.unlink()
    result = await cv_sync.sync_cvs_from_drive(s, trigger="archive_old")
    assert result["index"]["archived_missing"] == 1

    rows = await _index_rows(s)
    old_row = rows[old_path.name]
    assert old_row["id"] == old_id and old_row["is_active"] == 0
    assert old_row["sha256"] == cv_sync._sha256(old_bytes)
    assert old_row["filename"] == old_path.name

    # A second job with no history is used to prove an old CV cannot be chosen.
    async with db.connect(s.db_path) as conn:
        card2 = JobCard(
            source="reed", url="https://www.reed.co.uk/jobs/new/2",
            title="Software Engineer", company="New Employer Ltd",
            location_text="Blackpool", description="New role.",
        )
        decs2, rmap2, _ = dedup.resolution_map_detailed([card2], [])
        hm2 = await db.upsert_jobs(conn, [card2], rmap2, decisions=decs2)
        new_job_id = hm2[decs2[0]["card_hash"]][0]
        await conn.commit()

    mcp, _ = create_server(s)
    listed = _payload(await mcp.call_tool("list_cvs", {}))
    assert listed["cv_count"] == 2
    assert sorted(c["filename"] for c in listed["cvs"]) == sorted([GEO_NAME, DATA_NAME])

    by_id = _payload(await mcp.call_tool("list_cvs", {"cv_id": old_id, "include_text": True}))
    assert by_id.get("code") == "inactive_cv_id"

    bad_search = _payload(await mcp.call_tool("search_jobs", {
        "query": "Software Engineer", "cv_id": old_id, "location": "UK",
    }))
    assert bad_search["code"] == "inactive_cv_id"

    bad_start = _payload(await mcp.call_tool("start_application", {
        "job_id": new_job_id, "cv_id": old_id, "user_confirmed": True,
    }))
    assert bad_start["ok"] is False and bad_start.get("code") == "cv_not_ready"

    # History application row and evidence are intact.
    async with db.connect(s.db_path) as conn:
        app = await db.get_application(conn, app_id)
    assert app["status"] == "submitted" and app["actual_cv_id"] == old_id
    assert app["actual_cv_filename"] == old_path.name
    assert json.loads(app["evidence"]) == evidence
    # Old archived row must never be recommended for new work.
    async with db.connect(s.db_path) as conn:
        recs = await cvmanager.recommend_cv(
            conn, {"title": "Software Engineer", "description": "Python backend"}, limit=5
        )
    assert all(r["cv_id"] != old_id for r in recs)
    assert any(r["cv_id"] == next(c["id"] for c in listed["cvs"] if c["filename"] == DATA_NAME) for r in recs)


async def test_start_application_blocked_when_drive_docs_unavailable(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive, min_interval=0)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    # Cloud disappears AND local files are removed/corrupted.
    drive.force_error = {GEO_ID, DATA_ID}
    (s.cv_dir / GEO_NAME).unlink()
    (s.cv_dir / DATA_NAME).write_bytes(b"broken")

    async with db.connect(s.db_path) as conn:
        card = JobCard(
            source="reed", url="https://www.reed.co.uk/jobs/blocked/1",
            title="Graduate Engineering Geologist", company="Test Employer Ltd",
            location_text="Blackpool", description="Graduate geology role ground investigation.",
        )
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        await conn.commit()

    mcp, _ = create_server(s)
    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "user_confirmed": True,
    }))
    assert started["ok"] is False
    assert started["code"] == "cv_not_ready"


async def test_application_records_actual_cv_checksum_and_version(
    tmp_path: Path, drive: DriveServer
) -> None:
    s = _settings(tmp_path, drive, min_interval=0)
    await cv_sync.sync_cvs_from_drive(s, trigger="initial")
    geo_sha = cv_sync._sha256(drive.files[GEO_ID])
    async with db.connect(s.db_path) as conn:
        card = JobCard(
            source="reed", url="https://www.reed.co.uk/jobs/record/1",
            title="Graduate Engineering Geologist", company="Mock Employer Ltd",
            location_text="Blackpool",
            description="Entry level graduate engineering geologist role with ground investigation.",
            extra={"vacancy_closed": False, "closed_checked_at": "2026-12-23T22:00:00+00:00"},
        )
        decs, rmap, _ = dedup.resolution_map_detailed([card], [])
        hm = await db.upsert_jobs(conn, [card], rmap, decisions=decs)
        job_id = hm[decs[0]["card_hash"]][0]
        await conn.commit()
        rows = await db.list_cvs(conn, include_non_cv=False)
        geo_id = next(r["id"] for r in rows if r["filename"] == GEO_NAME)
        await conn.commit()

    mcp, _ = create_server(s)
    started = _payload(await mcp.call_tool("start_application", {
        "job_id": job_id, "cv_id": geo_id, "user_confirmed": True,
    }))
    assert started["ok"] is True, started
    assert started["plan"]["cv"]["sha256"] == geo_sha
    assert started["plan"]["cv"]["version"]
    app_id = started["plan"]["application_id"]

    recorded = _payload(await mcp.call_tool("record_application", {
        "application_id": app_id,
        "status": "submitted",
        "user_confirmed": True,
        "confirmation_text": "Thank you for your application. Your application has been submitted successfully.",
        "confirmed_employer": "Mock Employer Ltd",
        "confirmed_job_title": "Graduate Engineering Geologist",
        "actual_cv_id": geo_id,
        "actual_cv_filename": GEO_NAME,
        "idempotency_key": "cv-sync-test-1",
        "evidence": {"confirmation_url": "https://example.test/confirm/1"},
    }))
    assert recorded["ok"] is True, recorded
    app = recorded["application"]
    assert app["actual_cv_sha256"] == geo_sha
    assert app["actual_cv_version"]
    assert recorded["actual_cv"]["sha256"] == geo_sha
    assert recorded["actual_cv"]["drive_file_id"] == GEO_ID

    listed = _payload(await mcp.call_tool("list_applications", {"limit": 100}))
    row = next(a for a in listed["applications"] if a["id"] == app_id)
    assert row["actual_cv_sha256"] == geo_sha and row["actual_cv_version"]


async def test_cv_dir_move_between_platform_paths_keeps_ids_and_two_active(
    tmp_path: Path, drive: DriveServer
) -> None:
    """Portability: moving DB+Cvs to a different absolute path (Win<->Linux)
    must keep the same CV IDs and exactly two active rows, no duplicates."""
    import sqlite3

    s1 = _settings(tmp_path, drive)
    await cv_sync.sync_cvs_from_drive(s1, trigger="initial")
    before = {c["filename"]: c["id"] for c in await _active_cvs(s1)}
    assert len(before) == 2

    moved = tmp_path / "linux_style_root"
    (moved / "data").mkdir(parents=True)
    (moved / "cvs").mkdir(parents=True)
    src = sqlite3.connect(str(s1.db_path))
    dst = sqlite3.connect(str(moved / "data" / "test.db"))
    src.backup(dst)
    dst.close()
    src.close()
    for name in before:
        (moved / "cvs" / name).write_bytes((s1.cv_dir / name).read_bytes())

    s2 = _settings(moved, drive, min_interval=0)
    result = await cv_sync.sync_cvs_from_drive(s2, trigger="moved")

    assert result["files_written"] == 0
    assert result["reindexed"] == 0
    active = await _active_cvs(s2)
    assert len(active) == 2
    assert {c["filename"]: c["id"] for c in active} == before
    assert all(Path(c["path"]).parent == s2.cv_dir for c in active)


async def test_default_config_never_calls_network(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[general]\ndata_dir = "data"\ncv_dir = "cvs"\n'
        '[applicant]\nfull_name = "Test Candidate"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir = tmp_path / "data"
    s.cv_dir = tmp_path / "cvs"
    s.db_path = s.data_dir / "test.db"

    async def fail_get(*args, **kwargs):
        raise AssertionError("network must not be called when cv_sync is disabled")

    monkeypatch.setattr(cv_sync.httpx.AsyncClient, "get", fail_get)
    mcp, _ = create_server(s)
    status = _payload(await mcp.call_tool("get_status", {}))
    listed = _payload(await mcp.call_tool("list_cvs", {}))
    assert status["cv_storage"]["mode"] == "local_manual"
    assert listed["cv_count"] == 0
