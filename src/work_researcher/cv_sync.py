"""One-way public Google Drive -> local CV_collection sync.

The two canonical CVs are link-shared on Google Drive. Each check uses the
fixed Drive file IDs (never filename search) and performs an unauthenticated
direct download into memory:

  1. download both DOCX files (no OAuth, API key, cookies or browser session);
  2. verify the response is a real, readable Word DOCX (not an HTML page);
  3. compare SHA-256 of the downloaded bytes with the local files;
  4. write changed/missing/corrupt files atomically via a temp file + verify;
  5. reindex only what is stale in SQLite;
  6. if Drive is unreachable, keep the last verified local copy and report a
     warning instead of deleting or corrupting working files.

No schedule, cron job, background process or extra server is used: the MCP
server calls this module at the start of a new task and before a new
application stage.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .safety import assert_disposable_path
from .textutils import now_iso

DEFAULT_DOWNLOAD_URL = "https://drive.google.com/uc?export=download&id={file_id}"

_BLOCKED_SUBMISSION_STATUSES = {
    "failed_keep_previous",
    "unavailable",
    "local_fallback_unverified_untracked",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def configured_documents(settings: Settings) -> list[dict[str, Any]]:
    """Return normalized configured Drive documents (fixed IDs + local names)."""
    cfg = settings.cv_sync or {}
    raw_docs = cfg.get("documents") or []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_docs:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "").strip()
        drive_file_id = str(
            item.get("drive_file_id") or item.get("file_id") or ""
        ).strip()
        track = str(item.get("track") or item.get("role_domain") or "").strip().lower()
        if not filename or not drive_file_id:
            continue
        # A filename must be a single plain basename inside cv_dir.
        if Path(filename).name != filename or filename in (".", ".."):
            continue
        if not track:
            track = "engineering_geology" if "geolog" in filename.lower() else "data_engineering"
        key = (track, filename)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "doc_key": track,
            "track": track,
            "filename": filename,
            "drive_file_id": drive_file_id,
        })
    return out


def validate_docx_bytes(data: bytes | None) -> tuple[bool, str | None]:
    """Verify bytes are a complete, readable Word DOCX (not HTML/truncated)."""
    if not data:
        return False, "empty file"
    if not data.startswith(b"PK\x03\x04"):
        head = data[:512].lstrip().lower()
        if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
            return False, "received an HTML page instead of a DOCX (file not public?)"
        return False, "not a DOCX/ZIP archive (missing PK signature)"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                return False, "ZIP archive is not a Word DOCX (missing word/document.xml)"
            bad = zf.testzip()
            if bad is not None:
                return False, f"corrupt DOCX archive entry: {bad}"
            document_xml = zf.read("word/document.xml")
        if not document_xml.strip():
            return False, "empty word/document.xml"
        ET.fromstring(document_xml)
    except Exception as exc:  # noqa: BLE001 - any parse/zip failure means invalid
        return False, f"invalid DOCX: {exc}"
    return True, None


def _atomic_replace(target: Path, data: bytes) -> None:
    """Write data to a temp file in the target folder, verify, then replace."""
    assert_disposable_path(target, kind="CV")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        written = tmp.read_bytes()
        if written != data:
            raise OSError("temporary file content verification failed")
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


async def _fetch_document(doc: dict[str, Any], cfg: dict[str, Any]) -> tuple[bytes | None, dict[str, Any]]:
    """Download one Drive document into memory, validating it is a DOCX."""
    template = str(cfg.get("download_url_template") or DEFAULT_DOWNLOAD_URL)
    url = template.format(file_id=doc["drive_file_id"])
    timeout = float(cfg.get("timeout_seconds", 20) or 20)
    max_bytes = int(cfg.get("max_bytes", 25 * 1024 * 1024) or (25 * 1024 * 1024))
    headers = {
        # Public link: no Authorization, no Cookie, no Google session.
        "User-Agent": "Mozilla/5.0 (compatible; work-researcher-cv-sync/0.5)",
        "Accept": "application/vnd.openxmlformats-officedocument.wordprocessingml.document, application/octet-stream, */*",
    }
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(timeout),
            headers=headers,
        ) as client:
            response = await client.get(url)
    except Exception as exc:  # noqa: BLE001 - network/timeout/TLS errors
        return None, {"error": f"download failed: {type(exc).__name__}: {str(exc)[:180]}"}

    if response.status_code != 200:
        return None, {"error": f"HTTP {response.status_code} from Google Drive"}
    data = response.content
    if not data:
        return None, {"error": "empty response from Google Drive"}
    if len(data) > max_bytes:
        return None, {"error": f"response too large ({len(data)} bytes > {max_bytes})"}
    ok, err = validate_docx_bytes(data)
    if not ok:
        return None, {"error": err}
    version = (
        response.headers.get("last-modified")
        or response.headers.get("x-goog-generation")
        or None
    )
    return data, {
        "drive_version": version,
        "http_status": response.status_code,
        "content_type": response.headers.get("content-type"),
    }


def _doc_result(doc: dict[str, Any], target: Path) -> dict[str, Any]:
    return {
        "track": doc.get("track"),
        "filename": doc["filename"],
        "drive_file_id": doc["drive_file_id"],
        "path": str(target),
        "status": None,
        "local_sha256": None,
        "cloud_sha256": None,
        "checksum_match": None,
        "drive_version": None,
        "source": None,
        "cloud_fresh": False,
        "trusted": False,
        "used_cached": False,
        "submission_ready": False,
        "warning": None,
        "error": None,
    }


async def sync_cvs_from_drive(settings: Settings, *, trigger: str = "manual") -> dict[str, Any]:
    """Run one full Drive -> local -> SQLite synchronization check.

    Always downloads both configured documents into memory (public direct
    links), but writes/reindexes only when a checksum differs, a local file is
    missing/corrupt, or the SQLite index is stale.
    """
    cfg = dict(settings.cv_sync or {})
    docs = configured_documents(settings)
    result: dict[str, Any] = {
        "enabled": bool(cfg.get("enabled")),
        "trigger": trigger,
        "checked_at": now_iso(),
        "documents": [],
        "updated": [],
        "unchanged": [],
        "restored": [],
        "repaired": [],
        "failed": [],
        "warnings": [],
        "downloaded_in_memory": 0,
        "files_written": 0,
        "reindexed": 0,
        "index_stale": False,
        "submission_ready": True,
    }
    if not cfg.get("enabled") or not docs:
        return result

    from . import persistence as db
    from .cvmanager import index_cvs

    settings.cv_dir.mkdir(parents=True, exist_ok=True)
    doc_results: list[dict[str, Any]] = []

    async with db.connect(settings.db_path) as conn:
        for doc in docs:
            target = Path(settings.cv_dir) / doc["filename"]
            entry = _doc_result(doc, target)
            previous = await db.get_cv_sync_state(conn, doc["doc_key"])
            prev_sha = (previous or {}).get("sha256")
            prev_trusted = bool((previous or {}).get("trusted"))
            prev_verified_at = (previous or {}).get("last_verified_at")
            prev_synced_at = (previous or {}).get("last_synced_at")

            local_exists = target.is_file()
            local_bytes = await asyncio.to_thread(target.read_bytes) if local_exists else None
            local_valid, local_err = (
                validate_docx_bytes(local_bytes) if local_exists else (False, "missing")
            )
            local_sha = _sha256(local_bytes) if local_bytes is not None else None
            entry["local_sha256"] = local_sha

            cloud_data, meta = await _fetch_document(doc, cfg)
            if cloud_data is not None:
                result["downloaded_in_memory"] += 1
                cloud_sha = _sha256(cloud_data)
                cloud_version = meta.get("drive_version")
                entry["cloud_sha256"] = cloud_sha
                entry["drive_version"] = cloud_version
                entry["checksum_match"] = bool(local_exists and local_valid and local_sha == cloud_sha)

                if local_exists and local_valid and local_sha == cloud_sha:
                    status = "unchanged"
                    result["unchanged"].append(doc["filename"])
                    last_synced = prev_synced_at or now_iso()
                    last_verified = now_iso()
                    trusted = True
                    cloud_fresh = True
                    source = "google_drive"
                    entry["used_cached"] = False
                    entry["submission_ready"] = True
                else:
                    try:
                        await asyncio.to_thread(_atomic_replace, target, cloud_data)
                        written = await asyncio.to_thread(target.read_bytes)
                        wok, werr = validate_docx_bytes(written)
                        if not wok or _sha256(written) != cloud_sha:
                            raise OSError(
                                f"written file verification failed: {werr or 'checksum mismatch'}"
                            )
                        if not local_exists:
                            status = "restored"
                            result["restored"].append(doc["filename"])
                        elif not local_valid:
                            status = "repaired"
                            result["repaired"].append(doc["filename"])
                        else:
                            status = "updated"
                            result["updated"].append(doc["filename"])
                        result["files_written"] += 1
                        now = now_iso()
                        last_synced = now
                        last_verified = now
                        trusted = True
                        cloud_fresh = True
                        source = "google_drive"
                        entry["local_sha256"] = cloud_sha
                        entry["checksum_match"] = True
                        entry["submission_ready"] = True
                    except Exception as exc:  # noqa: BLE001 - keep previous working file
                        status = "failed_keep_previous"
                        result["failed"].append({"filename": doc["filename"], "error": str(exc)[:180]})
                        last_synced = prev_synced_at
                        last_verified = prev_verified_at
                        trusted = bool(local_exists and local_valid and prev_sha == local_sha and prev_trusted)
                        cloud_fresh = False
                        source = "local_cache" if local_exists and local_valid else "none"
                        entry["checksum_match"] = False
                        entry["error"] = str(exc)[:180]
                        entry["submission_ready"] = False
                        warning = (
                            f"Failed to update {doc['filename']} from Google Drive ({str(exc)[:120]}); "
                            "the previous local copy was kept, but do not submit an application until "
                            "the update succeeds."
                        )
                        result["warnings"].append(warning)
                        entry["warning"] = warning
            else:
                err = meta.get("error") or "Google Drive unavailable"
                entry["error"] = err
                if local_exists and local_valid:
                    tracked = bool(prev_sha and prev_sha == local_sha and prev_trusted)
                    trusted = tracked
                    cloud_fresh = False
                    source = "local_cache"
                    last_synced = prev_synced_at
                    last_verified = prev_verified_at
                    if tracked:
                        status = "local_fallback_unverified"
                        entry["used_cached"] = True
                        entry["submission_ready"] = True
                        warning = (
                            f"Google Drive unavailable for {doc['filename']} ({err}); using the last "
                            "verified local copy — cloud freshness could not be confirmed."
                        )
                    else:
                        status = "local_fallback_unverified_untracked"
                        entry["used_cached"] = True
                        entry["submission_ready"] = False
                        warning = (
                            f"Google Drive unavailable for {doc['filename']} ({err}); a local copy "
                            "exists but its checksum has never been verified against Google Drive — "
                            "do not submit an application until Drive is reachable."
                        )
                    result["warnings"].append(warning)
                    entry["warning"] = warning
                else:
                    status = "unavailable"
                    trusted = False
                    cloud_fresh = False
                    source = "none"
                    last_synced = prev_synced_at
                    last_verified = prev_verified_at
                    entry["used_cached"] = False
                    entry["submission_ready"] = False
                    warning = (
                        f"Google Drive unavailable for {doc['filename']} ({err}) and the local copy is "
                        f"{local_err} — this CV is unavailable; do not use unreliable data or submit "
                        "an application with another CV."
                    )
                    result["warnings"].append(warning)
                    entry["warning"] = warning
                    result["failed"].append({"filename": doc["filename"], "error": err})

            entry.update({
                "status": status,
                "source": source,
                "cloud_fresh": cloud_fresh,
                "trusted": trusted,
                "drive_version": entry.get("drive_version") or (previous or {}).get("drive_version"),
            })
            if status in ("local_fallback_unverified", "local_fallback_unverified_untracked", "unavailable"):
                entry["local_sha256"] = local_sha
                entry["cloud_sha256"] = None
                entry["checksum_match"] = None
            if not entry["submission_ready"]:
                result["submission_ready"] = False

            await db.upsert_cv_sync_state(conn, {
                "doc_key": doc["doc_key"],
                "track": doc.get("track"),
                "filename": doc["filename"],
                "drive_file_id": doc["drive_file_id"],
                "sha256": entry["local_sha256"] if trusted or status in ("unchanged", "updated", "restored", "repaired") else None,
                "size": target.stat().st_size if target.is_file() else None,
                "drive_version": entry.get("drive_version"),
                "source": source,
                "cloud_fresh": cloud_fresh,
                "trusted": trusted,
                "last_checked_at": result["checked_at"],
                "last_verified_at": last_verified,
                "last_synced_at": last_synced,
                "last_status": status,
                "last_error": entry.get("error"),
            })
            doc_results.append(entry)
        await conn.commit()

    index_result = await index_cvs(settings, force=False, prune_missing=True)
    result["index"] = index_result
    result["reindexed"] = int(index_result.get("indexed") or 0)
    result["index_stale"] = bool(
        index_result.get("indexed")
        or index_result.get("removed_missing")
        or index_result.get("archived_missing")
    )
    result["documents"] = doc_results
    result["all_checksums_match"] = bool(
        doc_results and all(d.get("checksum_match") is True for d in doc_results)
    )
    return result


async def validate_cv_for_submission(
    settings: Settings,
    conn,
    doc: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """Refuse to start/record an application with an inactive, missing or stale CV."""
    cfg = settings.cv_sync or {}
    if doc is None:
        return False, "no CV selected"
    if (doc.get("doc_type") or "cv") != "cv":
        return False, f"document {doc.get('filename')} is not a CV"
    if int(doc.get("is_active") if doc.get("is_active") is not None else 1) != 1:
        return False, (
            f"CV {doc.get('filename')} is archived/inactive and cannot be used for a new application"
        )
    if not cfg.get("enabled"):
        return True, None

    from . import persistence as db

    docs = configured_documents(settings)
    by_filename = {d["filename"]: d for d in docs}
    doc_cfg = by_filename.get(str(doc.get("filename") or ""))
    if not doc_cfg:
        return False, (
            f"document {doc.get('filename')} is not one of the two configured Google Drive CVs; "
            "old/legacy CVs cannot be used for a new application"
        )
    path = Path(str(doc.get("path") or ""))
    if not path.is_file():
        return False, f"CV file is missing on disk: {path}"
    data = await asyncio.to_thread(path.read_bytes)
    ok, err = validate_docx_bytes(data)
    if not ok:
        return False, f"CV file is invalid: {err}"
    sha = _sha256(data)
    if doc.get("sha256") != sha:
        return False, "CV index checksum does not match the local file — sync_cvs() is required"
    state = await db.get_cv_sync_state(conn, doc_cfg["doc_key"])
    if not state:
        return False, "CV sync state is missing — run sync_cvs() before applying"
    if state.get("sha256") != sha:
        return False, "local CV is not the last verified Google Drive version"
    if not state.get("trusted"):
        return False, (
            f"CV is not verified against Google Drive (status={state.get('last_status')}): "
            f"{state.get('last_error') or 'cloud check failed'}"
        )
    if state.get("last_status") in _BLOCKED_SUBMISSION_STATUSES:
        return False, (
            f"CV update is not in a submittable state (status={state.get('last_status')}); "
            "retry sync_cvs() when Google Drive is reachable"
        )
    return True, None


async def validate_cv_upload(
    settings: Settings,
    conn,
    file_path: str,
) -> tuple[bool, str | None]:
    """Guard browser_upload so an unverified/stale configured CV cannot be attached."""
    cfg = settings.cv_sync or {}
    if not cfg.get("enabled"):
        return True, None
    name = Path(file_path).name
    docs = configured_documents(settings)
    doc_cfg = next((d for d in docs if d["filename"] == name), None)
    if not doc_cfg:
        return True, None

    from . import persistence as db

    state = await db.get_cv_sync_state(conn, doc_cfg["doc_key"])
    if not state:
        return False, f"{name} has no verified sync state — run sync_cvs() first"
    if not state.get("trusted"):
        return False, (
            f"{name} is not verified against Google Drive (status={state.get('last_status')}): "
            f"{state.get('last_error') or 'cloud check failed'}"
        )
    if state.get("last_status") in _BLOCKED_SUBMISSION_STATUSES:
        return False, (
            f"{name} cannot be uploaded: CV sync status is {state.get('last_status')}"
        )
    path = Path(file_path)
    if path.is_file():
        data = await asyncio.to_thread(path.read_bytes)
        if state.get("sha256") and _sha256(data) != state.get("sha256"):
            return False, f"{name} changed on disk after verification — run sync_cvs() first"
    return True, None
