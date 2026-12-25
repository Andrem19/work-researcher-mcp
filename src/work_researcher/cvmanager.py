"""CV collection manager: active profile's local CV directory + SQLite index.

v0.3.0 fixes:
- Document type classification (`cv` | `cover_letter` | `supporting_statement` |
  `certificate` | `unknown`) + `purpose` + manual override (`doc_type_manual`).
- Only confirmed `doc_type = 'cv'` documents participate in CV recommendations
  and requirements matching. Cover letters, supporting statements, and
  certificates remain untouched on disk and can be inspected when explicitly
  requested.
- Richer domain taxonomy: engineering_geology, software_engineering,
  data_engineering, data_analytics, geospatial_data_engineering, general_it.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path

import aiosqlite

from .config import Settings
from .textutils import clean, now_iso

CV_EXTENSIONS = {".docx", ".pdf", ".doc"}
DOC_TYPES = frozenset({"cv", "cover_letter", "supporting_statement", "certificate", "unknown"})

DOMAIN_TAGS = {
    "engineering_geology": [
        "geolog", "geotech", "geoscience", "site investigation", "ground investigation",
        "drilling", "borehole", "strata", "mineral", "exploration", "logging",
        "contamination", "contaminated land", "hydrogeolog", "rock", "soil",
        "fieldwork", "mapping", "engineering geologist", "geo-environmental",
        "phase 1", "phase 2", "desk study", "trial pit", "quarry", "aggregates",
    ],
    "data_engineering": [
        "data engineer", "etl", "elt", "pipeline", "airflow", "dbt", "spark",
        "pyspark", "data warehouse", "snowflake", "bigquery", "redshift",
        "databricks", "kafka", "sql", "python", "data modelling", "data modeling",
        "ci/cd", "docker", "azure data", "aws glue", "medallion", "lakehouse",
    ],
    "data_analytics": [
        "sql", "tableau", "power bi", "powerbi", "python", "pandas", "excel",
        "dashboard", "analytics", "data analyst", "data analysis",
        "visualization", "visualisation", "machine learning", "statistics",
        "kpi", "reporting", "looker", "business intelligence",
    ],
    "software_engineering": [
        "software engineer", "software developer", "backend", "frontend",
        "full stack", "api", "rest", "microservices", "git", "unit test",
        "pytest", "typescript", "javascript", "java", "c#", "c++", "react",
        "django", "fastapi", "flask", "node.js", "qa", "testing", "automation",
        "python", "oop", "algorithms", "ci/cd",
    ],
    "geospatial_data_engineering": [
        "gis", "geospatial", "qgis", "arcgis", "postgis", "gdal", "geopandas",
        "shapefile", "geojson", "raster", "vector", "spatial", "remote sensing",
        "coordinate", "esri", "python", "sql", "etl", "cartograph",
    ],
    "general_it": [
        "it", "technical support", "systems", "linux", "windows", "networking",
        "sql", "python", "automation", "scripting", "power platform", "cloud",
        "azure", "aws", "database", "helpdesk", "troubleshooting",
    ],
}

# Backwards-compatible alias used in older tests/docs.
JOB_DOMAIN_HINTS = {
    "geology": (
        "geolog", "geoscience", "geotech", "geophysic", "hydrogeolog",
        "borehole", "drilling", "mud log", "site investigation",
        "contaminated land", "mineral", "mining", "quarry", "fieldwork",
        "geophysical logging", "geo-environmental", "ground investigation",
    ),
    "engineering_geology": (
        "engineering geologist", "geotech", "ground investigation",
        "site investigation", "geo-environmental", "contaminated land",
        "phase 1", "phase 2", "borehole", "logging", "rock", "soil",
        "geolog", "mudlog", "mud log",
    ),
    "geospatial_data_engineering": (
        "gis", "geospatial", "qgis", "arcgis", "postgis", "gdal", "spatial",
        "remote sensing", "earth observation", "cartograph",
    ),
    "data_engineering": (
        "data engineer", "etl", "elt", "data pipeline", "airflow", "dbt",
        "spark", "pyspark", "data warehouse", "snowflake", "bigquery",
        "databricks", "lakehouse", "data platform", "integration engineer",
    ),
    "software_engineering": (
        "software engineer", "software developer", "full stack", "backend",
        "frontend", "python developer", "qa tester", "qa engineer",
        "test engineer", "automation engineer", "systems engineer",
        "lab integration", "digital systems", "api developer", "power platform",
    ),
    "data_analytics": (
        "data analyst", "analytics", "tableau", "power bi", "dashboard",
        "insight", "reporting analyst", "business intelligence", "bi analyst",
        "data scientist", "data technician",
    ),
}

_LANG_HINTS = {
    "en": ("education", "experience", "skills", "summary", "references"),
    "ru": ("образование", "опыт", "навыки", "резюме", "о себе"),
}

_COVER_NAME_RE = re.compile(r"(cover[_\s-]?letter|motivation[_\s-]?letter|application[_\s-]?letter|\bcl\b)", re.I)
_STATEMENT_NAME_RE = re.compile(r"(supporting[_\s-]?statement|personal[_\s-]?statement|technical[_\s-]?statement)", re.I)
_CERT_NAME_RE = re.compile(r"(certificate|diploma|transcript|naric|enic|award|degree[_\s-]?cert)", re.I)
_CV_NAME_RE = re.compile(r"(\bcv\b|_cv_|_cv\.|^cv_|curriculum[_\s-]?vitae|\bresume\b)", re.I)

_COVER_TEXT_RE = re.compile(r"(dear\s+(?:hiring|recruiting|sir|madam|team|talent)|yours\s+(?:sincerely|faithfully)|i\s+am\s+writing\s+to\s+apply)", re.I)
_CV_SECTION_RE = re.compile(r"\b(work\s+experience|employment\s+history|professional\s+experience|education|technical\s+skills|key\s+skills|profile|summary)\b", re.I)


def _extract_docx(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(c.text for c in row.cells))
    return "\n".join(parts)


def _extract_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def extract_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        return _extract_docx(path)
    if path.suffix.lower() == ".pdf":
        return _extract_pdf(path)
    return ""


def classify_document(filename: str, text: str = "") -> tuple[str, str]:
    """Return (doc_type, purpose) for an indexed file.

    doc_type: 'cv' | 'cover_letter' | 'supporting_statement' | 'certificate' | 'unknown'.
    Only 'cv' documents are eligible for automatic CV selection & requirements checks.
    """
    fn = filename or ""
    low = (text or "").lower()

    if _STATEMENT_NAME_RE.search(fn):
        return "supporting_statement", "written supporting/personal statement (excluded from CV picker)"
    if _COVER_NAME_RE.search(fn):
        return "cover_letter", "application cover letter (excluded from CV picker)"
    if _CERT_NAME_RE.search(fn):
        return "certificate", "certificate/transcript/credential (excluded from CV picker)"

    # Text-based check even if filename is ambiguous
    if _COVER_TEXT_RE.search(low[:1500]) and not _CV_NAME_RE.search(fn):
        return "cover_letter", "letter salutation/opening detected (excluded from CV picker)"

    cv_sections = len({m.group(1).lower() for m in _CV_SECTION_RE.finditer(low)})
    if _CV_NAME_RE.search(fn) and (cv_sections >= 2 or not text.strip()):
        purpose = _infer_cv_purpose(fn, low)
        return "cv", purpose
    if cv_sections >= 3 and len(low) >= 400 and not _COVER_TEXT_RE.search(low[:1000]):
        purpose = _infer_cv_purpose(fn, low)
        return "cv", purpose
    if _CV_NAME_RE.search(fn):
        purpose = _infer_cv_purpose(fn, low)
        return "cv", purpose
    return "unknown", "unclassified document (set doc_type manually via sync_cvs)"


def _infer_cv_purpose(filename: str, low_text: str) -> str:
    fn = filename.lower()
    if "geospatial" in fn or ("gis" in fn and "data" in fn):
        return "geospatial_data_engineering"
    if "geolog" in fn or "geotech" in fn:
        return "engineering_geology"
    if "data_engineering" in fn or "data engineering" in fn or "data-engineering" in fn:
        return "data_engineering"
    if "data_analytics" in fn or "data analytics" in fn or "data_analyst" in fn:
        return "data_analytics"
    if "software" in fn:
        return "software_engineering"
    if "powerplatform" in fn or "power_platform" in fn:
        return "general_it"
    tags = classify(low_text)
    if "geospatial_data_engineering" in tags and "gis" in low_text:
        return "geospatial_data_engineering"
    if "engineering_geology" in tags:
        return "engineering_geology"
    if tags:
        return tags[0]
    return "general"


def classify(text: str) -> list[str]:
    """Return focused domain tags for a CV (top-scoring domains only).

    v0.3.1: generic words like SQL/Python/geology appear in every template and
    used to tag every CV as data_analytics+geology. Score weighted hits and keep
    only the dominant domain(s) so tags do not mislead CV selection.
    """
    low = (text or "").lower()
    scores: dict[str, int] = {}
    for domain, keywords in DOMAIN_TAGS.items():
        score = 0
        for kw in keywords:
            if kw in low:
                score += 2 if " " in kw else 1
        scores[domain] = score
    if not scores:
        return []
    top = max(scores.values())
    if top < 3:
        return []
    # Specific technical domains beat broad buckets on ties.
    priority = {
        "geospatial_data_engineering": 5,
        "engineering_geology": 4,
        "data_engineering": 3,
        "software_engineering": 3,
        "data_analytics": 2,
        "general_it": 1,
    }
    tags = [
        d for d, sc in scores.items()
        if sc >= max(3, int(top * 0.55))
    ]
    tags.sort(key=lambda d: (-scores[d], -priority.get(d, 0)))
    tags = tags[:2]
    if "engineering_geology" in tags and "geology" not in tags:
        tags.append("geology")
    return tags


# Phrase -> canonical CV domain used to read the CURRENT user request (not old
# saved rules). "geoscience" is a geology/geotechnical signal, NOT data analytics.
INTENT_DOMAIN_TERMS: dict[str, tuple[str, ...]] = {
    "engineering_geology": (
        "engineering geology", "engineering geologist", "geology", "geologist",
        "geoscience", "geosciences", "geotechnical", "geotechnical engineering",
        "geotechnical engineer", "ground investigation", "site investigation",
        "geo-environmental", "geo environmental", "geo-environmental engineering",
        "geo environmental engineering", "geoenvironmental", "geoenvironmental engineer",
        "environmental geoscience", "environmental geoscientist",
        "geohazard", "hydrogeology", "hydrogeologist", "geophysics",
        "geophysicist", "geophysical", "geophysical survey", "geophysical engineering",
        "contaminated land", "land quality", "quarry", "mining",
        "mineral", "mudlogger", "mud logging", "field technician", "field geologist",
        "geological", "engineering geological",
    ),
    "geospatial_data_engineering": (
        "geospatial", "geospatial data", "gis", "qgis", "arcgis", "postgis",
        "geomatics", "spatial data", "remote sensing", "earth observation",
        "survey processor", "geographic information", "gis developer",
        "gis analyst", "geospatial data engineer",
    ),
    "data_engineering": (
        "data engineer", "data engineering", "data pipeline", "etl", "elt",
        "airflow", "dbt", "pyspark", "databricks", "data warehouse", "lakehouse",
        "data platform", "snowflake", "bigquery", "analytics engineer",
        "database engineering", "database engineer", "data systems",
        "data & systems", "data and systems", "data & systems engineering",
        "data and systems engineering", "data systems engineering",
    ),
    "data_analytics": (
        "data analyst", "data analytics", "business intelligence", "power bi",
        "tableau", "dashboard", "reporting analyst", "data scientist",
        "analytics engineer",
    ),
    "software_engineering": (
        "software engineer", "software developer", "software engineering",
        "software development", "full stack", "full-stack", "backend",
        "backend development", "backend developer", "backend engineer",
        "frontend", "python developer", "qa tester",
        "qa engineer", "test engineer", "automation engineer", "automation developer",
        "systems engineer", "lab integration", "digital systems", "api developer",
        "devops", "graduate qa",
    ),
    "general_it": (
        "power platform", "dynamics 365", "it support", "technical support",
        "helpdesk", "service desk", "systems administrator",
    ),
}

_DOMAIN_ALIASES = {
    "geology": "engineering_geology",
    "engineering_geology": "engineering_geology",
    "engineering_geologist": "engineering_geology",
    "geotechnical": "engineering_geology",
    "geotechnical_engineering": "engineering_geology",
    "geotechnical_engineer": "engineering_geology",
    "geo_environmental": "engineering_geology",
    "geo_environmental_engineering": "engineering_geology",
    "geoenvironmental": "engineering_geology",
    "geoenvironmental_engineering": "engineering_geology",
    "ground_investigation": "engineering_geology",
    "site_investigation": "engineering_geology",
    "environmental_geoscience": "engineering_geology",
    "environmental_geoscientist": "engineering_geology",
    "geophysics": "engineering_geology",
    "geophysicist": "engineering_geology",
    "geophysical": "engineering_geology",
    "hydrogeology": "engineering_geology",
    "geospatial": "geospatial_data_engineering",
    "gis": "geospatial_data_engineering",
    "gis_developer": "geospatial_data_engineering",
    "gis_analyst": "geospatial_data_engineering",
    "data_engineer": "data_engineering",
    "database_engineering": "data_engineering",
    "database_engineer": "data_engineering",
    "data_systems_engineering": "data_engineering",
    "data_and_systems_engineering": "data_engineering",
    "data_analyst": "data_analytics",
    "software": "software_engineering",
    "software_engineer": "software_engineering",
    "software_developer": "software_engineering",
    "backend": "software_engineering",
    "backend_development": "software_engineering",
    "backend_developer": "software_engineering",
    "backend_engineer": "software_engineering",
    "devops": "software_engineering",
    "it": "general_it",
}

# Maps every specific role domain to one of the two canonical CV tracks.
# Engineering Geology and Data Engineering are the only two active CVs.
CANONICAL_CV_TRACKS = ("engineering_geology", "data_engineering")
_DOMAIN_TRACKS = {
    "engineering_geology": "engineering_geology",
    "geology": "engineering_geology",
    "geotechnical": "engineering_geology",
    "geotechnical_engineering": "engineering_geology",
    "geo_environmental": "engineering_geology",
    "geo_environmental_engineering": "engineering_geology",
    "ground_investigation": "engineering_geology",
    "site_investigation": "engineering_geology",
    "environmental_geoscience": "engineering_geology",
    "geophysics": "engineering_geology",
    "hydrogeology": "engineering_geology",
    "data_engineering": "data_engineering",
    "software_engineering": "data_engineering",
    "data_analytics": "data_engineering",
    "geospatial_data_engineering": "data_engineering",
    "general_it": "data_engineering",
    "backend": "data_engineering",
    "database_engineering": "data_engineering",
    "data_systems_engineering": "data_engineering",
    "automation": "data_engineering",
}


def domain_track(value: str | None) -> str | None:
    """Canonical CV track ('engineering_geology' | 'data_engineering') for a domain."""
    d = normalize_domain(value)
    if not d:
        return None
    if d in CANONICAL_CV_TRACKS:
        return d
    if d in _DOMAIN_TRACKS:
        return _DOMAIN_TRACKS[d]
    low = d.replace("_", " ")
    if any(w in low for w in ("geolog", "geotech", "geophys", "geoenviron", "geo environ", "ground investigation", "site investigation", "hydrogeolog", "geoscience", "quarry", "mining")):
        return "engineering_geology"
    if any(w in low for w in ("data", "software", "gis", "geospatial", "backend", "database", "automation", "system", "it", "devops", "analytics", "analyst")):
        return "data_engineering"
    return None


def infer_role_domains(text: str | None) -> set[str]:
    """Infer canonical role domains from the user's current request text."""
    low = re.sub(r"\s+", " ", (text or "").lower())
    matched: set[str] = set()
    for domain, phrases in INTENT_DOMAIN_TERMS.items():
        for phrase in phrases:
            # Word-boundary matching: short tokens like "gis" must not match
            # inside "geologist", and "etl" must not match inside another word.
            if re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", low):
                matched.add(domain)
                break
    if "geospatial_data_engineering" in matched:
        # A geospatial query is specific; keep it primary rather than generic data.
        matched.discard("data_engineering")
        matched.discard("data_analytics")
    if "software_engineering" in matched and "data_analytics" in matched:
        # "Data Analytics Engineer" etc.: keep both only if both explicit phrases exist
        pass
    return matched


def normalize_domain(value: str | None) -> str | None:
    low = (value or str(value or "")).strip().lower().replace("-", "_").replace(" ", "_")
    if not low:
        return None
    return _DOMAIN_ALIASES.get(low, low)

def detect_language(text: str) -> str | None:
    low = text.lower()
    best, best_hits = None, 0
    for lang, hints in _LANG_HINTS.items():
        hits = sum(1 for h in hints if h in low)
        if hits > best_hits:
            best, best_hits = lang, hits
    return best


_NAME_RE = re.compile(r"^[A-Z][a-zA-Z.'-]+(?:\s+[A-Z][a-zA-Z.'-]+){1,3}$")


def guess_name(text: str) -> str | None:
    """The first standalone line that looks like a person's full name."""
    for line in text.splitlines()[:12]:
        line = clean(line)
        if 5 <= len(line) <= 45 and _NAME_RE.match(line):
            if not re.search(r"(cv|curriculum|resume|address|phone|email|profile)", line, re.I):
                return line
    return None


def scan_local(settings: Settings) -> list[Path]:
    if not settings.cv_dir.exists():
        return []
    return sorted(
        p
        for p in settings.cv_dir.iterdir()
        if p.is_file() and p.suffix.lower() in CV_EXTENSIONS and not p.name.startswith("~$")
    )


async def index_cvs(
    settings: Settings,
    force: bool = False,
    prune_missing: bool = True,
    doc_type_overrides: dict[str, str] | None = None,
) -> dict:
    """Make the CV index mirror the active profile's local directory.

    Stale rows are detected from content SHA-256 (not just mtime), so a
    corrupted/outdated index is repaired without touching unchanged files.
    When a local file disappears, its row is archived (is_active=0) instead of
    deleted whenever an application history row references it; unreferenced
    rows are removed.
    """
    from . import persistence as db

    files = scan_local(settings)
    overrides = doc_type_overrides or {}
    scanned, updated, skipped, failed, removed, archived, overrides_applied = 0, 0, 0, 0, 0, 0, 0

    async with db.connect(settings.db_path) as conn:
        if prune_missing:
            local_paths = {path.resolve() for path in files}
            local_names = {path.name for path in files}
            cursor = await conn.execute(
                "SELECT id, path, filename, COALESCE(is_active, 1) AS is_active FROM cvs"
            )
            missing_delete: list[tuple[str]] = []
            missing_archive: list[tuple[str, str]] = []
            for row in await cursor.fetchall():
                if not row["is_active"]:
                    continue
                indexed_path = Path(row["path"])
                try:
                    is_missing = indexed_path.resolve() not in local_paths
                except OSError:
                    is_missing = indexed_path not in files
                # A row whose filename is present in the current cv_dir is the
                # same document moved between OS paths (Windows <-> Linux);
                # keep its id and let the file loop update the path below.
                if is_missing and row["filename"] not in local_names:
                    # Preserve any CV referenced by application history: archive
                    # rather than delete so IDs/filenames/checksums stay intact.
                    app_ref = await conn.execute(
                        "SELECT 1 FROM applications WHERE cv_id=? OR actual_cv_id=? LIMIT 1",
                        (row["id"], row["id"]),
                    )
                    if await app_ref.fetchone() is None:
                        missing_delete.append((row["id"],))
                    else:
                        missing_archive.append((now_iso(), row["id"]))
            if missing_archive:
                await conn.executemany(
                    "UPDATE cvs SET is_active=0, archived_at=? WHERE id=?",
                    missing_archive,
                )
                archived = len(missing_archive)
            if missing_delete:
                await conn.executemany("DELETE FROM cvs WHERE id=?", missing_delete)
                removed = len(missing_delete)

        for path in files:
            scanned += 1
            stat = path.stat()
            key = f"{stat.st_size}:{int(stat.st_mtime)}"
            local_bytes = await asyncio.to_thread(path.read_bytes)
            local_sha = hashlib.sha256(local_bytes).hexdigest()
            cur = await conn.execute(
                "SELECT id, mtime, sha256, doc_type, doc_type_manual, purpose, "
                "full_text, COALESCE(is_active, 1) AS is_active FROM cvs WHERE path=?",
                (str(path),),
            )
            row = await cur.fetchone()
            if row is None:
                # Portability: the same profile DB may be moved between
                # Windows and Linux (different absolute cv_dir). Match the
                # active document by filename and keep its stable CV id.
                cur = await conn.execute(
                    "SELECT id, mtime, sha256, doc_type, doc_type_manual, purpose, "
                    "full_text, COALESCE(is_active, 1) AS is_active FROM cvs "
                    "WHERE filename=? AND COALESCE(is_active, 1)=1 "
                    "ORDER BY indexed_at DESC, id LIMIT 1",
                    (path.name,),
                )
                row = await cur.fetchone()
                if row is not None:
                    await conn.execute(
                        "UPDATE cvs SET path=? WHERE id=?", (str(path), row["id"])
                    )
            existing_id = row["id"] if row else None
            manual_override = overrides.get(path.name) or (overrides.get(existing_id) if existing_id else None)
            if manual_override and manual_override not in DOC_TYPES:
                manual_override = None
            needs_text = path.suffix.lower() in (".docx", ".pdf")
            row_fresh = bool(
                row
                and row["is_active"] == 1
                and row["sha256"] == local_sha
                and row["doc_type"]
                and (not needs_text or (row["full_text"] or "").strip())
            )

            if row_fresh and not force and not manual_override:
                if row["mtime"] != key:
                    # Content is already indexed; refresh metadata only.
                    await conn.execute(
                        "UPDATE cvs SET mtime=?, size=? WHERE id=?",
                        (key, stat.st_size, existing_id),
                    )
                skipped += 1
                continue

            if row_fresh and not force and manual_override:
                await conn.execute(
                    "UPDATE cvs SET doc_type=?, doc_type_manual=1, mtime=?, size=? WHERE id=?",
                    (manual_override, key, stat.st_size, existing_id),
                )
                overrides_applied += 1
                continue

            try:
                text = await asyncio.to_thread(extract_text, path)
            except Exception as exc:
                failed += 1
                doc_type, purpose = classify_document(path.name, "")
                if manual_override:
                    doc_type = manual_override
                await db.upsert_cv(
                    conn,
                    {
                        "id": existing_id,
                        "filename": path.name,
                        "path": str(path),
                        "sha256": None,
                        "size": stat.st_size,
                        "mtime": key,
                        "text_preview": f"[parse failed: {exc}]",
                        "full_text": "",
                        "tags": "[]",
                        "language": None,
                        "name_guess": None,
                        "doc_type": doc_type,
                        "purpose": purpose,
                        "doc_type_manual": 1 if manual_override else 0,
                        "is_active": 0,
                        "archived_at": now_iso(),
                    },
                )
                continue

            updated += 1
            auto_type, purpose = classify_document(path.name, text)
            if manual_override:
                doc_type = manual_override
                is_manual = 1
                overrides_applied += 1
            elif row and row["doc_type_manual"]:
                doc_type = row["doc_type"]
                is_manual = 1
            else:
                doc_type = auto_type
                is_manual = 0

            recorded_id = await db.upsert_cv(
                conn,
                {
                    "id": existing_id,
                    "filename": path.name,
                    "path": str(path),
                    "sha256": local_sha,
                    "size": stat.st_size,
                    "mtime": key,
                    "text_preview": clean(text)[:600],
                    "full_text": text[:20000],
                    "tags": str(classify(text)) if doc_type == "cv" else "[]",
                    "language": detect_language(text),
                    "name_guess": guess_name(text),
                    "doc_type": doc_type,
                    "purpose": purpose,
                    "doc_type_manual": is_manual,
                    "is_active": 1,
                },
            )
            sync_cur = await conn.execute(
                "SELECT drive_version, source FROM cv_sync_state WHERE filename=?",
                (path.name,),
            )
            sync_row = await sync_cur.fetchone()
            await db.record_cv_version(conn, {
                "cv_id": existing_id or recorded_id,
                "filename": path.name,
                "sha256": local_sha,
                "size": stat.st_size,
                "drive_version": sync_row["drive_version"] if sync_row else None,
                "doc_type": doc_type,
                "purpose": purpose,
                "source": sync_row["source"] if sync_row else "index",
            })
        await conn.commit()

    return {
        "files_found": scanned,
        "indexed": updated,
        "unchanged": skipped,
        "failed": failed,
        "removed_missing": removed,
        "archived_missing": archived,
        "overrides_applied": overrides_applied,
        "cv_dir": str(settings.cv_dir),
    }


def job_domains(job_text: str) -> set[str]:
    """Canonical role domains inferred from current job/request text."""
    return infer_role_domains(job_text)


async def pick_cvs_for_query(
    conn: aiosqlite.Connection,
    query_or_job: str | dict,
    cv_id: str | None = None,
    role_domain: str | None = None,
) -> tuple[list[dict], str]:
    """Select ONLY relevant active doc_type='cv' document(s) for requirements.

    An explicit cv_id always wins (unless archived/inactive); otherwise the
    role's domain/track (title/request) outranks incidental keyword mentions.
    """
    if cv_id:
        cur = await conn.execute(
            "SELECT id, filename, purpose, full_text, doc_type FROM cvs "
            "WHERE id=? AND COALESCE(doc_type,'cv')='cv' AND COALESCE(is_active,1)=1",
            (cv_id,),
        )
        row = await cur.fetchone()
        if row:
            return [dict(row)], f"pinned:{row['filename']}"
        return [], f"pinned_invalid:{cv_id}"

    if isinstance(query_or_job, dict):
        job_dict = dict(query_or_job)
    else:
        job_dict = {"title": str(query_or_job or ""), "description": ""}

    recs = await recommend_cv(conn, job_dict, limit=1, role_domain=role_domain)
    if recs:
        cur = await conn.execute(
            "SELECT id, filename, purpose, full_text, doc_type FROM cvs "
            "WHERE id=? AND COALESCE(is_active,1)=1",
            (recs[0]["cv_id"],),
        )
        row = await cur.fetchone()
        if row:
            return [dict(row)], f"matched:{row['filename']}"
    return [], "no_cv_indexed"


async def recommend_cv(
    conn: aiosqlite.Connection,
    job: dict,
    limit: int = 3,
    role_domain: str | None = None,
) -> list[dict]:
    """Rank ONLY active doc_type='cv' files for a job using role track first.

    There are two canonical CV tracks:
      * engineering_geology — Engineering/Geotechnical/Geo-Environmental,
        Ground Investigation, Environmental Geoscience, Geophysics.
      * data_engineering — Data/Software Engineering, Data Analytics,
        Geospatial/GIS, Backend, Database, Data & Systems, Automation/IT.

    Legacy CV purposes (e.g. software_engineering, data_analytics) still map
    to their track so older indexes remain compatible, but a canonical
    track-matched CV always outranks a legacy one. Scores are sorted before
    clamping so two saturated scores preserve their true ranking.
    """
    from .textutils import query_terms, term_coverage

    cur = await conn.execute(
        "SELECT id, filename, tags, purpose, full_text, indexed_at, doc_type "
        "FROM cvs WHERE COALESCE(doc_type, 'cv') = 'cv' AND COALESCE(is_active, 1) = 1"
    )
    rows = await cur.fetchall()
    cv_rows = []
    for r in rows:
        dt = r["doc_type"]
        if dt is None:
            auto_t, _ = classify_document(r["filename"] or "", r["full_text"] or "")
            if auto_t != "cv":
                continue
        elif dt != "cv":
            continue
        cv_rows.append(r)

    title_text = str(job.get("title") or "")
    job_text = " ".join(
        str(job.get(k) or "") for k in ("title", "description", "company", "location_text")
    )
    explicit_domain = normalize_domain(role_domain)
    if explicit_domain:
        primary_domains = {explicit_domain}
    else:
        primary_domains = infer_role_domains(title_text) or infer_role_domains(job_text)
    primary_tracks = {t for t in (domain_track(d) for d in primary_domains) if t}

    query_text = " ".join(x for x in (title_text, str(job.get("description") or "")[:300]) if x)
    terms = query_terms(query_text)[:12]

    scored = []
    for r in cv_rows:
        full_text = r["full_text"] or ""
        filename = r["filename"] or ""
        fn_low = filename.lower()
        fn_words = fn_low.replace("-", " ").replace("_", " ").replace(".", " ")
        purpose = normalize_domain(r["purpose"])
        purpose_track = domain_track(purpose)
        tags_raw = re.findall(r"[a-z_]+", r["tags"] or "")
        tags = {normalize_domain(t) for t in tags_raw if normalize_domain(t)}
        domain_score = 0.0
        domain_match: set[str] = set()

        if primary_domains:
            if purpose and purpose in primary_domains:
                domain_score += 1.0
                domain_match.add(purpose)
            elif purpose in CANONICAL_CV_TRACKS and purpose in primary_tracks:
                domain_score += 0.9
                domain_match.add(purpose)
            elif purpose_track and purpose_track in primary_tracks:
                domain_score += 0.35
                domain_match.add(purpose_track)
            elif purpose and purpose not in ("general", ""):
                domain_score -= 0.35

            fn_domains = infer_role_domains(fn_words)
            fn_tracks = {t for t in (domain_track(d) for d in fn_domains) if t}
            if primary_tracks & fn_tracks:
                domain_score += 0.55
                domain_match |= (primary_domains & fn_domains) or (primary_tracks & fn_tracks)
            head_domains = infer_role_domains(full_text[:800])
            head_tracks = {t for t in (domain_track(d) for d in head_domains) if t}
            if primary_tracks & head_tracks:
                domain_score += 0.15
                domain_match |= (primary_domains & head_domains) or (primary_tracks & head_tracks)
            tag_tracks = {t for t in (domain_track(t) for t in tags) if t}
            if primary_tracks & tag_tracks:
                domain_score += 0.05

        cov = term_coverage(terms, full_text) if terms else 0.0
        raw_score = max(0.0, domain_score + 0.15 * cov)
        scored.append({
            "cv_id": r["id"],
            "filename": filename,
            "purpose": r["purpose"],
            "doc_type": r["doc_type"] or "cv",
            "tags": tags_raw,
            "score": round(min(1.0, raw_score), 2),
            "_raw_score": raw_score,
            "role_domains": sorted(primary_domains),
            "indexed_at": r["indexed_at"],
            "domain_match": sorted(domain_match),
        })

    scored.sort(key=lambda x: (-x["_raw_score"], -(1 if x["domain_match"] else 0), x["filename"]))
    for item in scored:
        item.pop("_raw_score", None)
    return scored[:limit]
