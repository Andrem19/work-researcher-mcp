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
from .textutils import clean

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
    low = (text or "").lower()
    tags = []
    for domain, keywords in DOMAIN_TAGS.items():
        hits = sum(1 for kw in keywords if kw in low)
        if domain == "engineering_geology" and hits >= 2:
            tags.append(domain)
            if "geology" not in tags:
                tags.append("geology")
        elif domain == "geospatial_data_engineering" and hits >= 3:
            tags.append(domain)
        elif domain in ("data_engineering", "data_analytics", "software_engineering") and hits >= 3:
            tags.append(domain)
        elif domain == "general_it" and hits >= 3:
            tags.append(domain)
    return tags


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
    """Make the CV index mirror the active profile's local directory."""
    from . import persistence as db

    files = scan_local(settings)
    overrides = doc_type_overrides or {}
    scanned, updated, skipped, failed, removed, overrides_applied = 0, 0, 0, 0, 0, 0

    async with db.connect(settings.db_path) as conn:
        if prune_missing:
            local_paths = {path.resolve() for path in files}
            cursor = await conn.execute("SELECT id, path FROM cvs")
            missing_ids = []
            for row in await cursor.fetchall():
                indexed_path = Path(row["path"])
                try:
                    same_folder = indexed_path.parent.resolve() == settings.cv_dir.resolve()
                    is_missing = indexed_path.resolve() not in local_paths
                except OSError:
                    same_folder = indexed_path.parent == settings.cv_dir
                    is_missing = indexed_path not in files
                if same_folder and is_missing:
                    # Do NOT delete a CV record referenced by an application.
                    app_ref = await conn.execute(
                        "SELECT 1 FROM applications WHERE cv_id=? OR actual_cv_id=? LIMIT 1",
                        (row["id"], row["id"]),
                    )
                    if await app_ref.fetchone() is None:
                        missing_ids.append((row["id"],))
            if missing_ids:
                await conn.executemany("DELETE FROM cvs WHERE id=?", missing_ids)
                removed = len(missing_ids)

        for path in files:
            scanned += 1
            stat = path.stat()
            key = f"{stat.st_size}:{int(stat.st_mtime)}"
            cur = await conn.execute(
                "SELECT id, mtime, doc_type, doc_type_manual, purpose FROM cvs WHERE path=?",
                (str(path),),
            )
            row = await cur.fetchone()
            existing_id = row["id"] if row else None
            manual_override = overrides.get(path.name) or (overrides.get(existing_id) if existing_id else None)
            if manual_override and manual_override not in DOC_TYPES:
                manual_override = None

            if row and row["mtime"] == key and not force and not manual_override and row["doc_type"]:
                skipped += 1
                continue

            if row and row["mtime"] == key and not force and manual_override:
                await conn.execute(
                    "UPDATE cvs SET doc_type=?, doc_type_manual=1 WHERE id=?",
                    (manual_override, existing_id),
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

            await db.upsert_cv(
                conn,
                {
                    "id": existing_id,
                    "filename": path.name,
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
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
                },
            )
        await conn.commit()

    return {
        "files_found": scanned,
        "indexed": updated,
        "unchanged": skipped,
        "failed": failed,
        "removed_missing": removed,
        "overrides_applied": overrides_applied,
        "cv_dir": str(settings.cv_dir),
    }


def job_domains(job_text: str) -> set[str]:
    low = (job_text or "").lower()
    matched = set()
    for d, words in JOB_DOMAIN_HINTS.items():
        if any(w in low for w in words):
            matched.add(d)
    if "engineering_geology" in matched:
        matched.add("geology")
    return matched


async def pick_cvs_for_query(
    conn: aiosqlite.Connection,
    query_or_job: str | dict,
    cv_id: str | None = None,
) -> tuple[list[dict], str]:
    """Select ONLY relevant doc_type='cv' document(s) for requirements checking.

    Replaces the old `SELECT full_text FROM cvs ORDER BY length(full_text) DESC LIMIT 3`
    which mixed cover letters and unrelated CVs together.
    """
    if cv_id:
        cur = await conn.execute(
            "SELECT id, filename, purpose, full_text, doc_type FROM cvs WHERE id=? AND COALESCE(doc_type,'cv')='cv'",
            (cv_id,),
        )
        row = await cur.fetchone()
        if row:
            return [dict(row)], f"explicit:{row['filename']}"

    if isinstance(query_or_job, dict):
        job_dict = query_or_job
    else:
        job_dict = {"title": str(query_or_job or ""), "description": ""}

    recs = await recommend_cv(conn, job_dict, limit=1)
    if recs:
        cur = await conn.execute(
            "SELECT id, filename, purpose, full_text, doc_type FROM cvs WHERE id=?",
            (recs[0]["cv_id"],),
        )
        row = await cur.fetchone()
        if row:
            return [dict(row)], f"matched:{row['filename']}"
    return [], "no_cv_indexed"


async def recommend_cv(conn: aiosqlite.Connection, job: dict, limit: int = 3) -> list[dict]:
    """Rank ONLY doc_type='cv' files for a job using domain + purpose + title fit."""
    from .textutils import query_terms, term_coverage

    cur = await conn.execute(
        "SELECT id, filename, tags, purpose, full_text, indexed_at, doc_type "
        "FROM cvs WHERE COALESCE(doc_type, 'cv') = 'cv'"
    )
    rows = await cur.fetchall()
    # Defense in depth for legacy un-migrated rows: also exclude obvious cover letters.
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
    title_domains = job_domains(title_text)
    all_domains = job_domains(job_text)
    primary_domains = title_domains or all_domains

    # Determine the best specific domain for filename/purpose bonus.
    scored = []
    for r in cv_rows:
        tags = re.findall(r"[a-z_]+", r["tags"] or "")
        purpose = (r["purpose"] or "").lower()
        fn_low = (r["filename"] or "").lower().replace("-", "_").replace(" ", "_")

        tag_bonus = 0.0
        for domain in primary_domains:
            if domain in tags or domain == purpose:
                tag_bonus += 0.35
            elif tags and domain in ("geology", "engineering_geology") and not (
                "geology" in tags or "engineering_geology" in tags or "geology" in fn_low
            ):
                tag_bonus -= 0.20

        # Strong exact-purpose bonus when CV filename/purpose matches the role.
        purpose_bonus = 0.0
        if "engineering_geology" in primary_domains and ("geolog" in purpose or "geolog" in fn_low):
            purpose_bonus += 0.40
        elif "geospatial_data_engineering" in primary_domains and ("geospatial" in purpose or "geospatial" in fn_low or "gis" in fn_low):
            purpose_bonus += 0.45
        elif "data_engineering" in primary_domains and ("data_engineering" in purpose or "data_engineering" in fn_low):
            purpose_bonus += 0.40
        elif "software_engineering" in primary_domains and ("software" in purpose or "software" in fn_low):
            purpose_bonus += 0.40
        elif "data_analytics" in primary_domains and ("data_analytics" in purpose or "data_analytics" in fn_low):
            purpose_bonus += 0.40
        # Never pick a bespoke single-company CV (e.g. RSK_PowerPlatform) unless relevant.
        if "powerplatform" in fn_low and "power platform" not in job_text.lower():
            purpose_bonus -= 0.30

        cov = term_coverage(query_terms(job_text)[:15], r["full_text"] or "")
        score = round(max(0.0, min(1.0, cov * 0.6 + tag_bonus + purpose_bonus)), 2)
        scored.append({
            "cv_id": r["id"],
            "filename": r["filename"],
            "purpose": r["purpose"],
            "doc_type": r["doc_type"] or "cv",
            "tags": tags,
            "score": score,
            "indexed_at": r["indexed_at"],
            "domain_match": sorted((primary_domains & set(tags)) | ({purpose} & primary_domains)),
        })

    scored.sort(key=lambda x: (-x["score"], 0 if x["domain_match"] else 1, x["filename"]))
    return scored[:limit]
