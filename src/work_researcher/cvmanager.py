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
        "geology", "geologist", "geoscience", "geosciences", "geotechnical",
        "engineering geologist", "ground investigation", "site investigation",
        "geo-environmental", "geoenvironmental", "geoenvironmental engineer",
        "geohazard", "hydrogeology", "hydrogeologist", "geophysics",
        "geophysical", "contaminated land", "land quality", "quarry", "mining",
        "mineral", "mudlogger", "mud logging", "field technician", "geoenvironmental",
    ),
    "geospatial_data_engineering": (
        "geospatial", "gis", "qgis", "arcgis", "postgis", "geomatics",
        "spatial data", "remote sensing", "earth observation", "survey processor",
        "geographic information",
    ),
    "data_engineering": (
        "data engineer", "data engineering", "data pipeline", "etl", "elt",
        "airflow", "dbt", "pyspark", "databricks", "data warehouse", "lakehouse",
        "data platform", "snowflake", "bigquery", "analytics engineer",
    ),
    "data_analytics": (
        "data analyst", "data analytics", "business intelligence", "power bi",
        "tableau", "dashboard", "reporting analyst", "data scientist",
    ),
    "software_engineering": (
        "software engineer", "software developer", "software engineering",
        "full stack", "backend", "frontend", "python developer", "qa tester",
        "qa engineer", "test engineer", "automation engineer", "lab integration",
        "digital systems", "api developer", "devops", "graduate qa",
    ),
    "general_it": (
        "power platform", "dynamics 365", "it support", "technical support",
        "helpdesk", "service desk", "systems administrator",
    ),
}

_DOMAIN_ALIASES = {
    "geology": "engineering_geology",
    "engineering_geology": "engineering_geology",
    "geotechnical": "engineering_geology",
    "geospatial": "geospatial_data_engineering",
    "gis": "geospatial_data_engineering",
    "data_analyst": "data_analytics",
    "software": "software_engineering",
    "it": "general_it",
}


def infer_role_domains(text: str | None) -> set[str]:
    """Infer canonical role domains from the user's current request text."""
    low = (text or "").lower()
    matched: set[str] = set()
    for domain, phrases in INTENT_DOMAIN_TERMS.items():
        for phrase in phrases:
            if phrase in low:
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
    """Canonical role domains inferred from current job/request text."""
    return infer_role_domains(job_text)


async def pick_cvs_for_query(
    conn: aiosqlite.Connection,
    query_or_job: str | dict,
    cv_id: str | None = None,
    role_domain: str | None = None,
) -> tuple[list[dict], str]:
    """Select ONLY relevant doc_type='cv' document(s) for requirements checking.

    An explicit cv_id always wins; otherwise the role's domain (title/request)
    outranks incidental keyword mentions in unrelated CV text.
    """
    if cv_id:
        cur = await conn.execute(
            "SELECT id, filename, purpose, full_text, doc_type FROM cvs "
            "WHERE id=? AND COALESCE(doc_type,'cv')='cv'",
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
            "SELECT id, filename, purpose, full_text, doc_type FROM cvs WHERE id=?",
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
    """Rank ONLY doc_type='cv' files for a job using role domain first, then fit.

    v0.3.1: purpose/filename domain match dominates; incidental keyword matches
    in an unrelated CV (e.g. 'geoscience' mentioned in a Data Analytics CV) can
    never override the role-matched CV.
    """
    from .textutils import query_terms, term_coverage

    cur = await conn.execute(
        "SELECT id, filename, tags, purpose, full_text, indexed_at, doc_type "
        "FROM cvs WHERE COALESCE(doc_type, 'cv') = 'cv'"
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

    query_text = " ".join(x for x in (title_text, str(job.get("description") or "")[:300]) if x)
    terms = query_terms(query_text)[:12]

    scored = []
    for r in cv_rows:
        full_text = r["full_text"] or ""
        filename = r["filename"] or ""
        fn_low = filename.lower()
        fn_words = fn_low.replace("-", " ").replace("_", " ").replace(".", " ")
        purpose = normalize_domain(r["purpose"])
        tags_raw = re.findall(r"[a-z_]+", r["tags"] or "")
        tags = {normalize_domain(t) for t in tags_raw if normalize_domain(t)}
        domain_score = 0.0
        domain_match: set[str] = set()

        if primary_domains:
            if purpose and purpose in primary_domains:
                domain_score += 1.0
                domain_match.add(purpose)
            fn_domains = infer_role_domains(fn_words)
            fn_match = primary_domains & fn_domains
            if fn_match:
                domain_score += 0.55
                domain_match |= fn_match
            head_domains = infer_role_domains(full_text[:800])
            head_match = primary_domains & head_domains
            if head_match:
                domain_score += 0.15
                domain_match |= head_match
            if purpose and purpose not in primary_domains and purpose not in ("general", "") and not fn_match:
                domain_score -= 0.35
            if primary_domains & tags:
                domain_score += 0.05

        cov = term_coverage(terms, full_text) if terms else 0.0
        score = round(max(0.0, min(1.0, domain_score + 0.15 * cov)), 2)
        scored.append({
            "cv_id": r["id"],
            "filename": filename,
            "purpose": r["purpose"],
            "doc_type": r["doc_type"] or "cv",
            "tags": tags_raw,
            "score": score,
            "role_domains": sorted(primary_domains),
            "indexed_at": r["indexed_at"],
            "domain_match": sorted(domain_match),
        })

    scored.sort(key=lambda x: (-x["score"], -(1 if x["domain_match"] else 0), x["filename"]))
    return scored[:limit]
