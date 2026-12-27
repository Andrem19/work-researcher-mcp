"""SQLite persistence: jobs, searches, applications, CVs, observations.

One connection per operation (aiosqlite); WAL mode keeps concurrent harness
sessions safe. Migrations are idempotent CREATE TABLE IF NOT EXISTS.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from .domain import JobCard
from .safety import assert_disposable_path
from .textutils import annualise, is_salary_estimate_text, job_hash, now_iso, parse_dt

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL UNIQUE,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    source TEXT NOT NULL,
    source_job_id TEXT,
    url TEXT,
    apply_url TEXT,
    title TEXT,
    company TEXT,
    location_text TEXT,
    salary_raw TEXT,
    salary_min REAL,
    salary_max REAL,
    salary_period TEXT,
    contract_type TEXT,
    work_from_home INTEGER,
    description TEXT,
    posted_at TEXT,
    fetched_at TEXT,
    latitude REAL,
    longitude REAL,
    extra TEXT
);
CREATE TABLE IF NOT EXISTS job_sources (
    content_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (content_hash, source)
);
CREATE TABLE IF NOT EXISTS searches (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    query TEXT NOT NULL,
    params TEXT NOT NULL,
    stats TEXT
);
CREATE TABLE IF NOT EXISTS search_results (
    search_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    score REAL NOT NULL,
    rank INTEGER NOT NULL,
    is_new INTEGER DEFAULT 0,
    novelty TEXT,
    PRIMARY KEY (search_id, job_id)
);
CREATE TABLE IF NOT EXISTS response_snapshots (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    cv_id TEXT,
    actual_cv_id TEXT,
    actual_cv_filename TEXT,
    status TEXT NOT NULL DEFAULT 'planned',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT,
    notes TEXT,
    cover_letter TEXT,
    evidence TEXT
);
CREATE TABLE IF NOT EXISTS application_identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id TEXT NOT NULL,
    employer_display TEXT,
    employer_norm TEXT,
    role_title_display TEXT,
    role_title_norm TEXT,
    requisition_id TEXT,
    external_url_key TEXT,
    evidence_source TEXT,
    evidence_text TEXT,
    verified INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(application_id, employer_norm, role_title_norm, requisition_id)
);
CREATE INDEX IF NOT EXISTS idx_app_identities_app ON application_identities(application_id);
CREATE TABLE IF NOT EXISTS cvs (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT,
    size INTEGER,
    mtime TEXT,
    text_preview TEXT,
    full_text TEXT,
    tags TEXT,
    language TEXT,
    name_guess TEXT,
    doc_type TEXT DEFAULT 'cv',
    purpose TEXT,
    doc_type_manual INTEGER DEFAULT 0,
    indexed_at TEXT NOT NULL,
    is_active INTEGER DEFAULT 1,
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS cv_sync_state (
    doc_key TEXT PRIMARY KEY,
    track TEXT,
    filename TEXT NOT NULL,
    drive_file_id TEXT,
    sha256 TEXT,
    size INTEGER,
    drive_version TEXT,
    source TEXT,
    cloud_fresh INTEGER DEFAULT 0,
    trusted INTEGER DEFAULT 0,
    last_checked_at TEXT,
    last_verified_at TEXT,
    last_synced_at TEXT,
    last_status TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS cv_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cv_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER,
    drive_version TEXT,
    doc_type TEXT,
    purpose TEXT,
    source TEXT,
    first_seen_at TEXT NOT NULL,
    retired_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_cv_versions_cv ON cv_versions(cv_id, sha256);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at TEXT NOT NULL,
    task_id TEXT,
    observation_type TEXT,
    source TEXT,
    count INTEGER,
    search_id TEXT
);
CREATE TABLE IF NOT EXISTS locations (
    place TEXT PRIMARY KEY,
    lat REAL,
    lon REAL,
    resolved_name TEXT,
    fetched_at TEXT,
    admin_district TEXT,
    admin_county TEXT,
    region TEXT,
    country TEXT,
    precision TEXT,
    matched_code TEXT
);
CREATE TABLE IF NOT EXISTS blocklist (
    kind TEXT NOT NULL,            -- company | keyword
    value TEXT NOT NULL,
    normalized TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, normalized)
);
CREATE TABLE IF NOT EXISTS job_source_urls (
    content_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url_key TEXT NOT NULL,
    source_url TEXT,
    source_job_id TEXT,
    discovered_via TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (content_hash, source, source_url_key)
);
CREATE TABLE IF NOT EXISTS competency_profiles (
    cache_key TEXT PRIMARY KEY,
    profile_id TEXT,
    cv_id TEXT,
    cv_sha256 TEXT,
    profile_version TEXT,
    parser_version TEXT,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS match_evaluations (
    evaluation_key TEXT PRIMARY KEY,
    job_id TEXT,
    desc_sha256 TEXT,
    cv_sha256 TEXT,
    profile_version TEXT,
    engine_version TEXT,
    semantic_hash TEXT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_report_drafts (
    draft_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    external_report_id TEXT NOT NULL,
    status TEXT NOT NULL,
    search_ids TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_report_publications (
    draft_id TEXT PRIMARY KEY,
    external_report_id TEXT NOT NULL,
    search_ids TEXT NOT NULL,
    report_id TEXT,
    url TEXT,
    job_count INTEGER,
    created_at TEXT,
    published_at TEXT,
    status TEXT NOT NULL,
    request_sha256 TEXT,
    response_json TEXT,
    error TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_report_pub_report ON job_report_publications(report_id);
CREATE INDEX IF NOT EXISTS idx_job_report_pub_ext ON job_report_publications(external_report_id);
CREATE INDEX IF NOT EXISTS idx_match_eval_job ON match_evaluations(job_id);
CREATE INDEX IF NOT EXISTS idx_match_eval_updated ON match_evaluations(updated_at);
CREATE INDEX IF NOT EXISTS idx_jobs_posted ON jobs(posted_at);
CREATE INDEX IF NOT EXISTS idx_jobs_hash ON jobs(content_hash);
CREATE INDEX IF NOT EXISTS idx_apps_job ON applications(job_id);
CREATE INDEX IF NOT EXISTS idx_jsu_hash ON job_source_urls(content_hash);
"""

_MIGRATION_COLUMNS: list[tuple[str, str, str]] = [
    ("cvs", "doc_type", "TEXT DEFAULT 'cv'"),
    ("cvs", "purpose", "TEXT"),
    ("cvs", "doc_type_manual", "INTEGER DEFAULT 0"),
    ("cvs", "is_active", "INTEGER DEFAULT 1"),
    ("cvs", "archived_at", "TEXT"),
    ("applications", "actual_cv_id", "TEXT"),
    ("applications", "actual_cv_filename", "TEXT"),
    ("applications", "actual_cv_sha256", "TEXT"),
    ("applications", "actual_cv_version", "TEXT"),
    ("search_results", "is_new", "INTEGER DEFAULT 0"),
    ("search_results", "novelty", "TEXT"),
    ("locations", "admin_district", "TEXT"),
    ("locations", "admin_county", "TEXT"),
    ("locations", "region", "TEXT"),
    ("locations", "country", "TEXT"),
    ("locations", "precision", "TEXT"),
    ("locations", "matched_code", "TEXT"),
]


async def _ensure_migrations(conn: aiosqlite.Connection) -> None:
    """Apply idempotent column additions to existing SQLite databases."""
    cols_by_table: dict[str, set[str]] = {}
    for table, col, decl in _MIGRATION_COLUMNS:
        if table not in cols_by_table:
            cur = await conn.execute(f"PRAGMA table_info({table})")  # noqa: S608
            cols_by_table[table] = {r[1] for r in await cur.fetchall()}
        if col not in cols_by_table[table]:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")  # noqa: S608
            cols_by_table[table].add(col)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class connect:  # noqa: N801 - async context manager factory
    """`async with connect(db_path) as conn:` — opens WAL, applies the schema,
    commits and closes on exit."""

    def __init__(self, db_path: Path):
        assert_disposable_path(db_path, kind="database")
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def __aenter__(self) -> aiosqlite.Connection:
        assert_disposable_path(self._db_path, kind="database")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.executescript(SCHEMA)
        await _ensure_migrations(self._conn)
        await _refresh_blocklist_normalizations(self._conn)
        return self._conn

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        assert self._conn is not None
        try:
            await self._conn.commit()
        finally:
            await self._conn.close()
        return False


async def init_db(db_path: Path) -> None:
    async with connect(db_path):
        pass


# ---------------------------------------------------------------- jobs ----
def _card_row(card: JobCard, chash: str) -> tuple:
    extra = json.dumps(card.extra, ensure_ascii=False, default=str)
    return (
        f"job_{chash}", chash, now_iso(), now_iso(),
        card.source, card.source_job_id, card.url, card.apply_url,
        card.title, card.company, card.location_text, card.salary_raw,
        card.salary_min, card.salary_max, card.salary_period, card.contract_type,
        1 if card.work_from_home else 0 if card.work_from_home is not None else None,
        card.description,
        card.posted_at.isoformat() if card.posted_at else None,
        now_iso(),
        card.extra.get("latitude"), card.extra.get("longitude"),
        extra,
    )


_COLS = (
    "id, content_hash, first_seen, last_seen, source, source_job_id, url, apply_url, "
    "title, company, location_text, salary_raw, salary_min, salary_max, salary_period, "
    "contract_type, work_from_home, description, posted_at, fetched_at, "
    "latitude, longitude, extra"
)


_FACT_TTL_DAYS = 14
_VOLATILE_FACT_KEYS = (
    "work_mode", "office_days_per_week", "expenses_paid",
    "location_status", "location_reason", "distance_miles", "distance_type",
    "straight_line_miles", "estimated_journey_miles", "journey_distance_type",
    "distance_precision",
    "posted_by", "posted_by_reason", "posted_by_confidence",
    "requirements_status", "requirements_unmet",
    "vacancy_closed", "closed_checked_at",
)


async def upsert_jobs(
    conn: aiosqlite.Connection,
    cards: list[JobCard],
    resolution: dict[str, str] | None = None,
    decisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Store cards, merging duplicates per the dedup resolution map/decisions.

    When `decisions` (from `dedup.resolution_map_detailed`) is supplied, each
    card uses its own canonical_hash so hash collisions with distinct external
    IDs never overwrite each other. Returns {card_hash: (job_id, is_new)}.

    Field preservation rules:
    - a conflicting company/level never rewrites identity, description or
      derived facts of the stored row;
    - a reliable advertised salary is never replaced by an aggregator estimate
      (an estimate may be upgraded to an advertised salary);
    - an explicitly observed work_mode is not erased by a later classifier;
    - future client `observed_at` values are ignored (server receipt time only);
    - re-imports only fill missing fields and never erase reliable data.
    """
    from .dedup import _companies_conflict, _url_key, seniority_conflicts

    out: dict[str, Any] = {}
    resolution = resolution or {}
    created_here: dict[str, JobCard] = {}  # canonical_hash -> representative card
    now_dt = datetime.now(tz=UTC)
    now = now_iso()

    for idx, card in enumerate(cards):
        base_hash = job_hash(card.title, card.company, card.location_text, card.salary_min)
        if decisions and idx < len(decisions):
            chash = decisions[idx]["card_hash"]
            canon = decisions[idx]["canonical_hash"]
        else:
            chash = base_hash
            canon = resolution.get(base_hash, base_hash)
        if canon not in created_here:
            created_here[canon] = card
        rep = created_here[canon]
        cur = await conn.execute(
            "SELECT id, content_hash, company, title, description, extra, fetched_at, "
            "url, apply_url, location_text, salary_raw, salary_min, salary_max, "
            "salary_period, contract_type FROM jobs WHERE content_hash=?",
            (canon,),
        )
        existing = await cur.fetchone()
        if existing is not None:
            job_id, is_new = existing["id"], False
        else:
            job_id, is_new = f"job_{canon}", True
        if is_new:
            row = _card_row(rep, canon)
            await conn.execute(
                f"INSERT INTO jobs ({_COLS}) VALUES ({','.join('?' * 23)})", row
            )
        else:
            old_extra: dict[str, Any] = {}
            if existing["extra"]:
                try:
                    parsed_extra = json.loads(existing["extra"])
                    if isinstance(parsed_extra, dict):
                        old_extra = parsed_extra
                except (TypeError, ValueError):
                    old_extra = {}
            old_extra = dict(old_extra)
            # Distrust impossible future receipt times already stored.
            try:
                old_obs = old_extra.get("observed_at")
                if old_obs:
                    old_dt = parse_dt(str(old_obs))
                    if old_dt is not None:
                        if old_dt.tzinfo is None:
                            old_dt = old_dt.replace(tzinfo=UTC)
                        if old_dt > now_dt:
                            old_extra.pop("observed_at", None)
            except Exception:  # noqa: BLE001
                pass
            # Cached verified facts are reused only within their freshness TTL.
            # Older derived fields must be re-derived from fresh text instead
            # of silently treating stale facts as current.
            fetched_at = existing["fetched_at"] if "fetched_at" in existing.keys() else None
            if fetched_at:
                try:
                    age_days = (datetime.now(tz=UTC) - parse_dt(fetched_at)).total_seconds() / 86400
                    if age_days > _FACT_TTL_DAYS:
                        for k in _VOLATILE_FACT_KEYS:
                            old_extra.pop(k, None)
                except Exception:  # noqa: BLE001
                    pass

            company_conflict = _companies_conflict(existing["company"], card.company)
            level_conflict = seniority_conflicts(existing["title"], card.title)
            identity_conflict = company_conflict or level_conflict

            old_desc = existing["description"] or ""
            new_desc = card.description or ""
            allow_desc_update = (
                (not identity_conflict) and len(new_desc) > len(old_desc)
            )
            desc_val = new_desc if allow_desc_update else old_desc

            new_extra = card.extra or {}
            old_salary_raw = existing["salary_raw"] or ""
            old_salary_min = existing["salary_min"]
            # Placeholders like "Not disclosed"/"Competitive" are not reliable salary data.
            old_has_salary = bool(
                old_salary_min is not None or re.search(r"\d", old_salary_raw)
            )
            new_has_salary = bool(
                card.salary_min is not None or re.search(r"\d", card.salary_raw or "")
            )
            old_src = str(old_extra.get("salary_source") or "").lower()
            new_src = str(new_extra.get("salary_source") or "").lower()
            old_is_est = (
                old_src == "aggregator_estimate"
                or bool(old_extra.get("salary_is_predicted"))
                or (not old_src and is_salary_estimate_text(old_salary_raw))
            )
            new_is_est = (
                new_src == "aggregator_estimate"
                or bool(new_extra.get("salary_is_predicted"))
                or is_salary_estimate_text(card.salary_raw)
            )
            old_raw_has_numbers = bool(re.search(r"\d", old_salary_raw))
            replace_salary = bool(
                (not identity_conflict)
                and new_has_salary
                and (
                    not old_has_salary
                    or (old_is_est and not new_is_est)
                    or (not old_raw_has_numbers and not new_is_est)
                )
            )
            if replace_salary:
                salary_raw_val = card.salary_raw
                salary_min_val = card.salary_min
                salary_max_val = card.salary_max
                salary_period_val = card.salary_period
            else:
                salary_raw_val = old_salary_raw if old_salary_raw.strip() else card.salary_raw
                salary_min_val = old_salary_min if old_salary_min is not None else card.salary_min
                salary_max_val = (
                    existing["salary_max"]
                    if existing["salary_max"] is not None else card.salary_max
                )
                salary_period_val = existing["salary_period"] or card.salary_period

            merged_extra = dict(old_extra)
            if not identity_conflict:
                for k, v in new_extra.items():
                    if v is None:
                        continue
                    if k == "work_mode":
                        old_wm_src = old_extra.get("work_mode_source")
                        new_wm_src = new_extra.get("work_mode_source")
                        if old_wm_src == "observed_payload" and old_extra.get("work_mode"):
                            # Never erase an explicitly observed work mode on re-import;
                            # an observed payload only upgrades missing/classified values.
                            continue
                        if new_wm_src == "observed_payload" or old_wm_src != "observed_payload":
                            merged_extra[k] = v
                        continue
                    if k == "work_mode_source":
                        old_wm_src = old_extra.get("work_mode_source")
                        if old_wm_src == "observed_payload" and old_extra.get("work_mode"):
                            continue
                        if v == "observed_payload" or old_wm_src != "observed_payload":
                            merged_extra[k] = v
                        continue
                    if k == "salary_source":
                        if replace_salary:
                            merged_extra[k] = v
                        elif not merged_extra.get("salary_source"):
                            merged_extra[k] = v
                        continue
                    if k == "source_page_url":
                        # A newer observation's current SERP context immediately
                        # supersedes a stale/old glassdoor search URL.
                        merged_extra[k] = v
                        continue
                    if k == "observed_at":
                        dt = parse_dt(v if isinstance(v, str) else str(v))
                        if dt is not None:
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=UTC)
                            if dt > now_dt:
                                continue
                        merged_extra[k] = v
                        continue
                    if k in _VOLATILE_FACT_KEYS or k in (
                        "posted_by", "posted_by_reason", "posted_by_confidence",
                        "training_offer", "training_reason", "salary_is_predicted",
                    ) or merged_extra.get(k) is None:
                        merged_extra[k] = v
                if replace_salary:
                    if new_src:
                        merged_extra["salary_source"] = new_src
                    elif merged_extra.get("salary_source") == "aggregator_estimate":
                        merged_extra["salary_source"] = "advertised"
                    if "salary_is_predicted" in new_extra and new_extra.get("salary_is_predicted") is not None:
                        merged_extra["salary_is_predicted"] = new_extra["salary_is_predicted"]
                    elif merged_extra.get("salary_source") != "aggregator_estimate":
                        merged_extra["salary_is_predicted"] = False

            await conn.execute(
                """UPDATE jobs SET last_seen=?,
                   url=COALESCE(url,?), apply_url=COALESCE(apply_url,?),
                   title=CASE WHEN COALESCE(title,'')='' THEN ? ELSE title END,
                   company=CASE WHEN COALESCE(company,'')='' THEN ? ELSE company END,
                   location_text=CASE WHEN COALESCE(location_text,'')=''
                                      THEN ? ELSE location_text END,
                   salary_raw=?, salary_min=?, salary_max=?, salary_period=?,
                   contract_type=CASE WHEN COALESCE(contract_type,'')=''
                                      THEN ? ELSE contract_type END,
                   work_from_home=COALESCE(work_from_home,?),
                   description=?,
                   posted_at=COALESCE(posted_at,?), fetched_at=?, extra=?
                   WHERE id=?""",
                (now, card.url, card.apply_url, card.title, card.company,
                 card.location_text, salary_raw_val, salary_min_val, salary_max_val,
                 salary_period_val, card.contract_type,
                 1 if card.work_from_home else None,
                 desc_val,
                 card.posted_at.isoformat() if card.posted_at else None,
                 now, json.dumps(merged_extra, ensure_ascii=False, default=str),
                 job_id),
            )
        out[chash] = (job_id, is_new)
        out[base_hash] = (job_id, is_new) if base_hash not in out else out[base_hash]
        # Keep legacy job_sources populated (without clobbering existing URLs of another ID).
        await conn.execute(
            """INSERT INTO job_sources (content_hash, source, source_url, first_seen, last_seen)
               VALUES (?,?,?,?,?)
               ON CONFLICT(content_hash, source) DO UPDATE SET
                   last_seen=excluded.last_seen,
                   source_url=COALESCE(job_sources.source_url, excluded.source_url)""",
            (canon, card.source, card.url, now, now),
        )
        # Preserve EVERY confirmed URL independently in job_source_urls.
        url_k = _url_key(card.url) or f"no_url::{card.source_job_id or chash}"
        await conn.execute(
            """INSERT INTO job_source_urls
                   (content_hash, source, source_url_key, source_url, source_job_id,
                    discovered_via, first_seen, last_seen)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(content_hash, source, source_url_key) DO UPDATE SET
                   last_seen=excluded.last_seen,
                   source_url=COALESCE(excluded.source_url, source_url),
                   source_job_id=COALESCE(excluded.source_job_id, source_job_id)""",
            (canon, card.source, url_k, card.url, card.source_job_id,
             card.extra.get("discovered_via") or ("browser_observation" if card.extra.get("observed") else "http_provider"),
             now, now),
        )
    return out


async def create_search(conn: aiosqlite.Connection, search_id: str, params, stats: dict) -> None:
    await conn.execute(
        "INSERT INTO searches (id, created_at, query, params, stats) VALUES (?,?,?,?,?)",
        (search_id, now_iso(), params.query, params.model_dump_json(), json.dumps(stats)),
    )


async def add_search_results(
    conn: aiosqlite.Connection,
    search_id: str,
    rows: list[tuple],
) -> None:
    """Store (search_id, job_id, score, rank[, is_new, novelty])."""
    formatted = []
    for item in rows:
        if len(item) == 3:
            j, s, r = item
            formatted.append((search_id, j, s, r, 0, None))
        else:
            j, s, r, is_new, novelty = item
            formatted.append((search_id, j, s, r, 1 if is_new else 0, novelty))
    await conn.executemany(
        """INSERT OR REPLACE INTO search_results
               (search_id, job_id, score, rank, is_new, novelty)
           VALUES (?,?,?,?,?,?)""",
        formatted,
    )


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    d["work_from_home"] = bool(d["work_from_home"]) if d["work_from_home"] is not None else None
    return d


async def get_search_results(conn: aiosqlite.Connection, search_id: str, limit: int,
                              offset: int = 0) -> tuple[list[dict], int]:
    cur = await conn.execute(
        "SELECT COUNT(*) FROM search_results WHERE search_id=?", (search_id,)
    )
    total = (await cur.fetchone())[0]
    cur = await conn.execute(
        """SELECT j.*, sr.score, sr.rank,
                  COALESCE(sr.is_new, 0) AS sr_is_new,
                  sr.novelty AS sr_novelty,
                  (SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS app_count,
                  (SELECT a.status FROM applications a WHERE a.job_id=j.id
                    ORDER BY a.updated_at DESC LIMIT 1) AS app_status,
                  (SELECT a.submitted_at FROM applications a WHERE a.job_id=j.id
                    ORDER BY a.updated_at DESC LIMIT 1) AS app_date
           FROM search_results sr JOIN jobs j ON j.id=sr.job_id
           WHERE sr.search_id=? ORDER BY sr.rank LIMIT ? OFFSET ?""",
        (search_id, limit, offset),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    return rows, total


async def get_search_result_ids(conn, search_id: str) -> list[str]:
    cur = await conn.execute(
        "SELECT job_id FROM search_results WHERE search_id=? ORDER BY rank", (search_id,)
    )
    return [r[0] for r in await cur.fetchall()]


async def get_search_results_for_ids(conn, search_id: str,
                                     job_ids: list[str]) -> list[dict]:
    if not job_ids:
        return []
    marks = ",".join("?" * len(job_ids))
    cur = await conn.execute(
        f"""SELECT j.*, sr.score, sr.rank,
                  COALESCE(sr.is_new, 0) AS sr_is_new,
                  sr.novelty AS sr_novelty,
                  (SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS app_count,
                  (SELECT a.status FROM applications a WHERE a.job_id=j.id
                    ORDER BY a.updated_at DESC LIMIT 1) AS app_status,
                  (SELECT a.submitted_at FROM applications a WHERE a.job_id=j.id
                    ORDER BY a.updated_at DESC LIMIT 1) AS app_date
            FROM search_results sr JOIN jobs j ON j.id=sr.job_id
            WHERE sr.search_id=? AND sr.job_id IN ({marks})
            ORDER BY sr.rank""",  # noqa: S608 - marks are placeholders
        (search_id, *job_ids),
    )
    by_id = {str(r["id"]): dict(r) for r in await cur.fetchall()}
    return [by_id[jid] for jid in job_ids if jid in by_id]


async def save_response_snapshot(
    conn, kind: str, payload: dict, snapshot_id: str | None = None,
) -> str:
    """Persist a bounded response snapshot.

    Supplying a deterministic ``snapshot_id`` makes capture idempotent: an
    existing row is updated rather than duplicated (used by page-card capture
    and crash/retry recovery).
    """
    snapshot_id = snapshot_id or new_id("snap")
    await conn.execute(
        """INSERT INTO response_snapshots (id, kind, payload, created_at)
           VALUES (?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, payload=excluded.payload""",
        (snapshot_id, kind, json.dumps(payload, ensure_ascii=False), now_iso()),
    )
    return snapshot_id


async def get_response_snapshot(conn, snapshot_id: str, kind: str) -> dict | None:
    cur = await conn.execute(
        "SELECT payload FROM response_snapshots WHERE id=? AND kind=?",
        (snapshot_id, kind),
    )
    row = await cur.fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


async def _application_match_context(conn):
    """Load application rows, alternate URLs and verified identities once."""
    from .dedup import _url_key

    cur = await conn.execute(
        """SELECT a.*, j.title AS job_title, j.company, j.url AS job_url,
                  j.apply_url AS job_apply_url, j.source AS job_source,
                  j.source_job_id AS job_source_id, j.location_text, j.content_hash,
                  substr(COALESCE(j.description,''), 1, 1000) AS job_description
           FROM applications a JOIN jobs j ON j.id=a.job_id
           ORDER BY a.updated_at DESC LIMIT 1000"""
    )
    rows = [dict(r) for r in await cur.fetchall()]
    alt_urls_by_hash: dict[str, set[str]] = {}
    if rows:
        hashes = list({r["content_hash"] for r in rows if r.get("content_hash")})
        if hashes:
            marks = ",".join("?" * len(hashes))
            for tbl in ("job_sources", "job_source_urls"):
                try:
                    c2 = await conn.execute(
                        f"SELECT content_hash, source_url FROM {tbl} WHERE content_hash IN ({marks})",  # noqa: S608
                        hashes,
                    )
                    for sr in await c2.fetchall():
                        uk = _url_key(sr["source_url"])
                        if uk:
                            alt_urls_by_hash.setdefault(sr["content_hash"], set()).add(uk)
                except Exception:  # noqa: BLE001
                    pass
    identities_by_app: dict[str, list[dict]] = {}
    try:
        icur = await conn.execute(
            "SELECT * FROM application_identities WHERE verified=1 ORDER BY id"
        )
        for irow in await icur.fetchall():
            d = dict(irow)
            identities_by_app.setdefault(d["application_id"], []).append(d)
    except Exception:  # noqa: BLE001 - migration not applied yet on very old DB
        identities_by_app = {}
    return rows, alt_urls_by_hash, identities_by_app


def _categorize_from_context(
    rows: list[dict],
    alt_urls_by_hash: dict[str, set[str]],
    identities_by_app: dict[str, list[dict]],
    *,
    query_id: dict[str, Any],
    q_url_key: str | None,
    title: str | None,
    company: str | None,
    job_id: str | None,
    query_vacancy_closed: bool | None,
) -> dict[str, list[dict]]:
    from rapidfuzz import fuzz

    from .dedup import (
        _companies_conflict,
        _companies_match,
        _external_ids_conflict,
        extract_external_identity,
        normalize_company_identity,
        role_function_conflicts,
        seniority_conflicts,
    )

    def norm(s: str | None) -> str:
        return re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).strip()

    def norm_title(s: str | None) -> str:
        return re.sub(r"\s+", " ", norm(s)).strip()

    def employer_match(a: str | None, b: str | None) -> bool:
        na, nb = normalize_company_identity(a), normalize_company_identity(b)
        if not na or not nb:
            return False
        if na == nb:
            return True
        if _companies_match(a, b):
            return True
        short, long_ = sorted((na, nb), key=len)
        return len(short) >= 5 and f" {short} " in f" {long_} "

    def title_match(a: str | None, b: str | None) -> bool:
        na, nb = norm_title(a), norm_title(b)
        if not na or not nb:
            return False
        if na == nb:
            return True
        return (
            fuzz.token_sort_ratio(na, nb) >= 96.0
            and not seniority_conflicts(a, b)
        )

    query_description = query_id.pop("_description", "") if isinstance(query_id, dict) else ""
    confirmed: list[dict] = []
    evidence_matches: list[dict] = []
    possible: list[dict] = []
    matched_app_ids: set[str] = set()
    t = norm(title)

    for r in rows:
        row_clean = {k: v for k, v in r.items() if k not in ("evidence", "job_description")}
        if job_id and r.get("job_id") == job_id:
            row_clean["match_reason"] = "exact_job_id"
            confirmed.append(row_clean)
            matched_app_ids.add(r["id"])
            continue

        row_id = extract_external_identity(
            source=r.get("job_source"),
            source_job_id=r.get("job_source_id"),
            url=r.get("job_url"),
            title=r.get("job_title"),
            description=r.get("job_description"),
        )
        # 1. Exact reliable external identity (same host+id or same req+company)
        if query_id.get("identity_key") and row_id.get("identity_key") == query_id["identity_key"]:
            if not _companies_conflict(company, r.get("company")):
                row_clean["match_reason"] = "exact_external_id"
                confirmed.append(row_clean)
                matched_app_ids.add(r["id"])
                continue
        if (query_id.get("requisition_id") and row_id.get("requisition_id")
                and query_id["requisition_id"] == row_id["requisition_id"]
                and _companies_match(company, r.get("company"))
                and not seniority_conflicts(title, r.get("job_title"))):
            row_clean["match_reason"] = "exact_requisition_id"
            confirmed.append(row_clean)
            matched_app_ids.add(r["id"])
            continue

        # 2. Exact canonical URL match (primary, apply_url, or alternate URLs)
        if q_url_key:
            row_urls = {u for u in (_url_key_local(r.get("job_url")), _url_key_local(r.get("job_apply_url"))) if u}
            row_urls |= alt_urls_by_hash.get(r.get("content_hash"), set())
            if q_url_key in row_urls:
                if (
                    not _companies_conflict(company, r.get("company"))
                    and not _external_ids_conflict(query_id, row_id)
                    and not seniority_conflicts(title, r.get("job_title"))
                    and not role_function_conflicts(title, r.get("job_title"))
                ):
                    row_clean["match_reason"] = "exact_url"
                    confirmed.append(row_clean)
                    matched_app_ids.add(r["id"])
                    continue
                # A stale/corrupted alternate URL linking a different job function
                # never transfers a submitted application; keep it for manual review.
                row_clean["match_reason"] = "same_url_different_function_or_level"
                possible.append(row_clean)
                continue

        # 2b. Verified prior-application evidence identity (different board row).
        if r["id"] not in matched_app_ids:
            for ident in identities_by_app.get(r["id"], []):
                ident_req = str(ident.get("requisition_id") or "").strip().lower() or None
                query_req = str(query_id.get("requisition_id") or "").strip().lower() or None
                # Never equate two different requisitions at the same employer.
                if query_req and ident_req and query_req != ident_req:
                    continue
                reason = None
                if q_url_key and ident.get("external_url_key") and q_url_key == ident["external_url_key"]:
                    reason = "prior_application_url"
                elif (query_id.get("requisition_id") and ident.get("requisition_id")
                      and query_id["requisition_id"] == str(ident["requisition_id"]).lower()
                      and (employer_match(company, ident.get("employer_display"))
                           or _companies_match(company, r.get("company")))):
                    reason = "prior_application_requisition"
                elif (employer_match(company, ident.get("employer_display"))
                      and title_match(title, ident.get("role_title_display"))):
                    reason = "prior_application_employer_role"
                if reason:
                    ev_row = dict(row_clean)
                    ev_row.update({
                        "match_reason": reason,
                        "identity_id": ident["id"],
                        "employer": ident.get("employer_display"),
                        "role_title": ident.get("role_title_display"),
                        "requisition_id": ident.get("requisition_id"),
                        "evidence_source": ident.get("evidence_source"),
                        "evidence_text": (ident.get("evidence_text") or "")[:400],
                    })
                    evidence_matches.append(ev_row)
                    matched_app_ids.add(r["id"])
                    break
            if r["id"] in matched_app_ids:
                continue

        # 3. Fuzzy similarity ONLY (never promoted to confirmed/evidence!)
        if t and not _external_ids_conflict(query_id, row_id):
            rt = norm(r.get("job_title"))
            title_r = fuzz.token_set_ratio(t, rt) if rt else 0
            if company and r.get("company"):
                if _companies_conflict(company, r.get("company")):
                    continue
                if title_r >= 82 and not seniority_conflicts(title, r.get("job_title")) and not role_function_conflicts(title, r.get("job_title")):
                    row_clean["match_reason"] = "fuzzy_title_company"
                    possible.append(row_clean)
            elif title_r >= 88 and not seniority_conflicts(title, r.get("job_title")) and not role_function_conflicts(title, r.get("job_title")):
                row_clean["match_reason"] = "fuzzy_title_only"
                possible.append(row_clean)

    return {
        "confirmed": confirmed[:20],
        "evidence": evidence_matches[:20],
        "possible": possible[:10],
        "query_vacancy_closed": query_vacancy_closed,
    }


def _url_key_local(url: str | None) -> str | None:
    from .dedup import _url_key

    return _url_key(url)


async def find_applications_categorized(
    conn: aiosqlite.Connection,
    url: str | None = None,
    title: str | None = None,
    company: str | None = None,
    source: str | None = None,
    source_job_id: str | None = None,
    job_id: str | None = None,
) -> dict[str, list[dict]]:
    """Unified application lookup separating confirmed from evidence-based history.

    Uses the exact same URL/external-ID identity rules as `dedup.py`, plus
    verified `application_identities` rows for prior applications whose vacancy
    was submitted through a different board/agency row (structured evidence
    stored by migration, never inferred from title alone). Fuzzy similarity
    stays in `possible` and is never promoted. Different requisitions at one
    employer never match each other.

    Returns {confirmed, evidence, possible}.
    """
    from .dedup import _url_key, extract_external_identity

    # A check by job_id must also use that job's stored title/company/URL so
    # prior evidence on another agency/board row is discoverable.
    query_description = ""
    query_vacancy_closed = None
    if job_id:
        cur_j = await conn.execute(
            "SELECT title, company, url, apply_url, source, source_job_id, "
            "COALESCE(description,'') AS description, extra FROM jobs WHERE id=?",
            (job_id,),
        )
        jrow = await cur_j.fetchone()
        if jrow:
            title = title or jrow["title"]
            company = company or jrow["company"]
            url = url or jrow["apply_url"] or jrow["url"]
            source = source or jrow["source"]
            source_job_id = source_job_id or jrow["source_job_id"]
            query_description = (jrow["description"] or "")[:2000]
            try:
                query_vacancy_closed = json.loads(jrow["extra"] or "{}").get("vacancy_closed")
            except (TypeError, ValueError):
                query_vacancy_closed = None

    rows, alt_urls_by_hash, identities_by_app = await _application_match_context(conn)
    query_id = extract_external_identity(
        source=source, source_job_id=source_job_id, url=url, title=title,
        description=query_description or None,
    )
    q_url_key = _url_key(url)
    return _categorize_from_context(
        rows, alt_urls_by_hash, identities_by_app,
        query_id=query_id, q_url_key=q_url_key, title=title, company=company,
        job_id=job_id, query_vacancy_closed=query_vacancy_closed,
    )


def summarize_history(cat: dict[str, Any]) -> dict[str, Any]:
    """Consistent confirmed/evidence/possible/none status for every tool."""
    confirmed = cat.get("confirmed") or []
    evidence = cat.get("evidence") or []
    possible = cat.get("possible") or []
    positives = ("submitted", "interview", "offer")
    drafts = ("planned", "applying")
    pending = ("pending_verification", "unknown")
    prior = ("rejected", "withdrawn", "failed")
    all_conf = confirmed + evidence
    kind = "none"
    verdict = "no prior application"
    if any((m.get("status") or "") in positives for m in confirmed):
        kind, verdict = "confirmed", "ALREADY APPLIED — do not submit again"
    elif any((m.get("status") or "") in positives for m in evidence):
        kind = "evidence"
        verdict = (
            "PRIOR APPLICATION ON RECORD (evidence match) — do not submit "
            "again unless the user confirms this is a different vacancy"
        )
    elif any((m.get("status") or "") in pending for m in all_conf):
        kind, verdict = "pending", "submission pending verification — do NOT resubmit; check the portal/email"
    elif any((m.get("status") or "") in drafts for m in all_conf):
        kind, verdict = "draft", "in progress (planned/applying)"
    elif any((m.get("status") or "") in prior for m in all_conf):
        kind, verdict = "prior_attempt", "prior attempt (rejected/withdrawn/failed)"
    elif possible:
        kind, verdict = "possible", "no confirmed application (review possible_matches manually)"
    statuses = [m.get("status") for m in all_conf if m.get("status")]
    dates = [m.get("submitted_at") or m.get("updated_at") for m in all_conf if (m.get("submitted_at") or m.get("updated_at"))]
    return {
        "history_kind": kind,
        "verdict": verdict,
        "prior_application": bool(all_conf),
        "application_status": statuses[0] if statuses else None,
        "application_date": dates[0] if dates else None,
        "confirmed_matches": confirmed,
        "evidence_matches": evidence,
        "possible_matches": possible,
        "confirmed_count": len(confirmed),
        "evidence_count": len(evidence),
        "possible_count": len(possible),
        "vacancy_closed": cat.get("query_vacancy_closed"),
    }


async def history_summaries(conn: aiosqlite.Connection,
                            jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Batch history summary for rows using the same categorizer as every tool."""
    from .dedup import _url_key, extract_external_identity

    if not jobs:
        return {}
    rows, alt_urls_by_hash, identities_by_app = await _application_match_context(conn)
    out: dict[str, dict[str, Any]] = {}
    for job in jobs:
        jid = str(job.get("id") or job.get("job_id") or "")
        if not jid:
            continue
        extra = {}
        raw_extra = job.get("extra")
        if isinstance(raw_extra, dict):
            extra = raw_extra
        elif isinstance(raw_extra, str) and raw_extra:
            try:
                extra = json.loads(raw_extra)
            except (TypeError, ValueError):
                extra = {}
        desc = (job.get("description") or "")[:2000]
        url = job.get("apply_url") or job.get("url")
        query_id = extract_external_identity(
            source=job.get("source"), source_job_id=job.get("source_job_id"),
            url=url, title=job.get("title"), description=desc or None,
        )
        cat = _categorize_from_context(
            rows, alt_urls_by_hash, identities_by_app,
            query_id=query_id, q_url_key=_url_key(url),
            title=job.get("title"), company=job.get("company"), job_id=jid,
            query_vacancy_closed=extra.get("vacancy_closed"),
        )
        out[jid] = summarize_history(cat)
    return out


async def upsert_application_identity(
    conn: aiosqlite.Connection,
    application_id: str,
    *,
    employer_display: str | None,
    role_title_display: str | None,
    requisition_id: str | None = None,
    external_url_key: str | None = None,
    evidence_source: str | None = None,
    evidence_text: str | None = None,
    verified: bool = True,
) -> int:
    """Store a verified cross-board identity for a prior application.

    Only structured evidence with an explicit employer and role title may be
    recorded. Returns the row id (existing row on repeat -> idempotent).
    """
    from .dedup import normalize_company_identity

    def norm_title(s: str | None) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()

    emp_disp = (employer_display or "").strip() or None
    title_disp = (role_title_display or "").strip() or None
    emp_norm = normalize_company_identity(emp_disp) or None
    title_norm = norm_title(title_disp) or None
    req = (requisition_id or "").strip().lower() or None
    if not application_id or not emp_norm or not title_norm:
        raise ValueError("application_id, employer and role title are required for a verified identity")
    await conn.execute(
        """INSERT INTO application_identities
               (application_id, employer_display, employer_norm, role_title_display,
                role_title_norm, requisition_id, external_url_key, evidence_source,
                evidence_text, verified, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(application_id, employer_norm, role_title_norm, requisition_id)
           DO UPDATE SET
               employer_display=excluded.employer_display,
               role_title_display=excluded.role_title_display,
               external_url_key=COALESCE(excluded.external_url_key, application_identities.external_url_key),
               evidence_source=excluded.evidence_source,
               evidence_text=excluded.evidence_text,
               verified=excluded.verified""",
        (
            application_id, emp_disp, emp_norm, title_disp, title_norm,
            req, external_url_key, evidence_source,
            (evidence_text or "")[:1000], 1 if verified else 0, now_iso(),
        ),
    )
    cur = await conn.execute(
        """SELECT id FROM application_identities
           WHERE application_id=? AND employer_norm=? AND role_title_norm=?
             AND COALESCE(requisition_id,'')=COALESCE(?, '')""",
        (application_id, emp_norm, title_norm, req),
    )
    row = await cur.fetchone()
    return int(row["id"]) if row else 0


async def list_application_identities(conn: aiosqlite.Connection,
                                      application_id: str | None = None) -> list[dict]:
    if application_id:
        cur = await conn.execute(
            "SELECT * FROM application_identities WHERE application_id=? ORDER BY id",
            (application_id,),
        )
    else:
        cur = await conn.execute("SELECT * FROM application_identities ORDER BY id")
    return [dict(r) for r in await cur.fetchall()]


async def find_applications_like(conn: aiosqlite.Connection, url: str | None = None,
                                 title: str | None = None,
                                 company: str | None = None) -> list[dict]:
    """Backward-compatible wrapper returning confirmed + verified evidence + possible."""
    cat = await find_applications_categorized(conn, url=url, title=title, company=company)
    return cat["confirmed"] + cat["evidence"] + cat["possible"]


def _url_norm(url: str | None) -> str | None:
    from .dedup import _url_key

    return _url_key(url)


async def get_job(conn: aiosqlite.Connection, job_id: str) -> dict | None:
    cur = await conn.execute(
        """SELECT j.*, (SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS app_count
           FROM jobs j WHERE j.id=?""",
        (job_id,),
    )
    row = await cur.fetchone()
    return _row_to_dict(row) if row else None


async def _job_row_resolved(row: aiosqlite.Row | dict, resolved_by: str) -> dict[str, Any]:
    d = _row_to_dict(row) if isinstance(row, aiosqlite.Row) else dict(row)
    d["_resolved_by"] = resolved_by
    return d


async def resolve_job_reference(
    conn: aiosqlite.Connection,
    ref: str | None,
    *,
    url: str | None = None,
    source: str | None = None,
    source_job_id: str | None = None,
) -> dict[str, Any] | None:
    """Resolve an internal job_id OR a saved external board ID / canonical URL.

    Returns the job row with ``_resolved_by`` (``job_id``, ``external_id``,
    ``source_url_id`` or ``canonical_url``).  Ambiguous references return a
    dict with ``_ambiguous=True`` and candidate ``job_ids`` (never a guess).
    Unknown references return ``None``.
    """
    from .dedup import _url_key

    raw_ref = str(ref or "").strip()
    if raw_ref:
        direct = await get_job(conn, raw_ref)
        if direct:
            return await _job_row_resolved(direct, "job_id")

    candidates: dict[str, str] = {}

    async def _add_where(sql: str, args: tuple, reason: str) -> None:
        cur = await conn.execute(sql, args)
        for r in await cur.fetchall():
            jid = str(r[0])
            candidates.setdefault(jid, reason)

    # Exact external/source job ID on jobs.
    ext_values = [v for v in (raw_ref, str(source_job_id or "").strip()) if v]
    for val in ext_values:
        await _add_where(
            "SELECT id FROM jobs WHERE lower(COALESCE(source_job_id,''))=? ORDER BY last_seen DESC LIMIT 20",
            (val.lower(),),
            "external_id",
        )
        await _add_where(
            """SELECT j.id FROM job_source_urls u JOIN jobs j ON j.content_hash=u.content_hash
               WHERE lower(COALESCE(u.source_job_id,''))=? ORDER BY j.last_seen DESC LIMIT 20""",
            (val.lower(),),
            "source_url_id",
        )

    # Canonical URL identity across primary, apply and stored alternate URLs.
    url_values = [v for v in (raw_ref if raw_ref.startswith(("http://", "https://")) else None, url) if v]
    for val in url_values:
        key = _url_key(val)
        if not key:
            continue
        await _add_where(
            """SELECT j.id FROM job_source_urls u JOIN jobs j ON j.content_hash=u.content_hash
               WHERE u.source_url_key=? ORDER BY j.last_seen DESC LIMIT 20""",  # noqa: S608
            (key,), "canonical_url",
        )
        await _add_where(
            "SELECT id FROM jobs WHERE url=? OR apply_url=? ORDER BY last_seen DESC LIMIT 20",
            (val, val), "canonical_url",
        )
        if not candidates:
            # Scan a bounded pool for canonicalised legacy URLs (tracking params).
            pool = await load_pool(conn, window_days=3650, limit=5000)
            for row in pool:
                keys = {_url_key(row.get("url")), _url_key(row.get("apply_url"))}
                for alt in row.get("_alt_sources") or []:
                    keys.add(_url_key(alt.get("source_url")))
                if key in keys:
                    candidates.setdefault(str(row.get("id")), "canonical_url")

    # A source hint can disambiguate two boards that happen to reuse a bare number.
    if source and len(candidates) > 1:
        source_l = source.strip().lower()
        cur = await conn.execute(
            f"SELECT id, source FROM jobs WHERE id IN ({','.join('?' * len(candidates))})",
            tuple(candidates),
        )
        narrowed = {str(r["id"]) for r in await cur.fetchall()
                    if str(r["source"] or "").lower() == source_l}
        if len(narrowed) == 1:
            candidates = {next(iter(narrowed)): next(iter(candidates.values()))}

    if len(candidates) == 1:
        jid, reason = next(iter(candidates.items()))
        row = await get_job(conn, jid)
        return await _job_row_resolved(row, reason) if row else None
    if len(candidates) > 1:
        return {"_ambiguous": True, "job_ids": sorted(candidates), "_resolved_by": "ambiguous"}
    return None


async def get_job_search_ids(conn: aiosqlite.Connection, job_id: str) -> list[str]:
    cur = await conn.execute(
        "SELECT search_id FROM search_results WHERE job_id=? ORDER BY search_id",
        (job_id,),
    )
    return [str(r[0]) for r in await cur.fetchall()]


async def job_sources(conn: aiosqlite.Connection, content_hash: str) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    try:
        cur = await conn.execute(
            "SELECT source, source_url, source_job_id, discovered_via, first_seen, last_seen "
            "FROM job_source_urls WHERE content_hash=?",
            (content_hash,),
        )
        for r in await cur.fetchall():
            d = dict(r)
            seen.add((d["source"], d.get("source_url") or ""))
            rows.append(d)
    except Exception:  # noqa: BLE001
        pass
    cur = await conn.execute(
        "SELECT source, source_url, first_seen, last_seen FROM job_sources WHERE content_hash=?",
        (content_hash,),
    )
    for r in await cur.fetchall():
        d = dict(r)
        if (d["source"], d.get("source_url") or "") not in seen:
            rows.append(d)
    return rows


async def sources_for_hashes(conn: aiosqlite.Connection,
                             hashes: list[str]) -> dict[str, list[dict]]:
    if not hashes:
        return {}
    marks = ",".join("?" * len(hashes))
    cur = await conn.execute(
        f"SELECT content_hash, source, source_url FROM job_sources WHERE content_hash IN ({marks})",  # noqa: S608
        hashes,
    )
    out: dict[str, list[dict]] = {}
    for r in await cur.fetchall():
        out.setdefault(r["content_hash"], []).append(
            {"source": r["source"], "source_url": r["source_url"]}
        )
    return out


# -------------------------------------------------------- applications ----
APP_STATUSES = {
    "planned", "applying", "submitted", "interview", "offer",
    "pending_verification", "unknown",
    "rejected", "withdrawn", "failed",
}


async def create_application(conn: aiosqlite.Connection, job_id: str,
                              cv_id: str | None, notes: str | None) -> str:
    app_id = new_id("app")
    await conn.execute(
        """INSERT INTO applications (id, job_id, cv_id, status, created_at, updated_at, notes)
           VALUES (?,?,?,?,?,?,?)""",
        (app_id, job_id, cv_id, "planned", now_iso(), now_iso(), notes),
    )
    return app_id


def normalize_status_metadata(
    evidence: dict | None,
    new_status: str,
    previous_status: str | None = None,
    *,
    at: str | None = None,
) -> dict:
    """Keep current evidence status metadata consistent with the top-level status.

    Older records could retain stale current fields (e.g. ``status: BLOCKED``,
    ``record_status: applying``, ``blocker``) after a later successful
    submission. Such values are moved into evidence ``history`` as an event
    (with timestamps), never discarded; current fields are set to the real
    top-level status. Idempotent: repeating the same transition adds no event.
    """
    ev = dict(evidence or {})
    at = at or now_iso()
    history = list(ev.get("history") or []) if isinstance(ev.get("history"), list) else []
    stale: dict[str, Any] = {}
    for key in ("status", "record_status", "blocker"):
        if key not in ev:
            continue
        val = ev[key]
        if key == "blocker":
            if val and new_status not in ("blocked", "applying", "planned"):
                stale[key] = val
        elif str(val or "").strip().lower() != new_status.lower():
            stale[key] = val
    if stale:
        dedup = (
            previous_status,
            new_status,
            tuple(sorted((k, str(v)) for k, v in stale.items())),
        )
        already = any(
            isinstance(h, dict)
            and h.get("event") == "status_metadata_normalized"
            and (
                h.get("from_status"), h.get("to_status"),
                tuple(sorted((k, str(v)) for k, v in (h.get("previous") or {}).items())),
            ) == dedup
            for h in history
        )
        if not already:
            history.append({
                "event": "status_metadata_normalized",
                "from_status": previous_status,
                "to_status": new_status,
                "at": at,
                "previous": stale,
            })
        for key in stale:
            ev.pop(key, None)
    ev["status"] = new_status
    ev["record_status"] = new_status
    if history:
        ev["history"] = history
    return ev


async def update_application(conn: aiosqlite.Connection, app_id: str,
                              status: str | None = None, notes: str | None = None,
                              cover_letter: str | None = None,
                              evidence: dict | None = None,
                              cv_id: str | None = None,
                              actual_cv_id: str | None = None,
                              actual_cv_filename: str | None = None,
                              actual_cv_sha256: str | None = None,
                              actual_cv_version: str | None = None) -> dict | None:
    cur = await conn.execute("SELECT * FROM applications WHERE id=?", (app_id,))
    row = await cur.fetchone()
    if row is None:
        return None
    d = dict(row)
    sets, vals = ["updated_at=?"], [now_iso()]
    if status:
        if status not in APP_STATUSES:
            raise ValueError(f"status must be one of {sorted(APP_STATUSES)}")
        sets.append("status=?")
        vals.append(status)
        if status == "submitted" and not d.get("submitted_at"):
            sets.append("submitted_at=?")
            vals.append(now_iso())
    if cv_id is not None:
        sets.append("cv_id=?")
        vals.append(cv_id)
    if actual_cv_id is not None:
        sets.append("actual_cv_id=?")
        vals.append(actual_cv_id)
    if actual_cv_filename is not None:
        sets.append("actual_cv_filename=?")
        vals.append(actual_cv_filename)
    if actual_cv_sha256 is not None:
        sets.append("actual_cv_sha256=?")
        vals.append(actual_cv_sha256)
    if actual_cv_version is not None:
        sets.append("actual_cv_version=?")
        vals.append(actual_cv_version)
    if notes is not None:
        sets.append("notes=?")
        vals.append(notes)
    if cover_letter is not None:
        sets.append("cover_letter=?")
        vals.append(cover_letter)
    if evidence is not None or status:
        merged = json.loads(d.get("evidence") or "{}")
        if evidence is not None:
            merged.update(evidence)
        if status:
            merged = normalize_status_metadata(merged, status, d.get("status"))
        sets.append("evidence=?")
        vals.append(json.dumps(merged, ensure_ascii=False))
    vals.append(app_id)
    await conn.execute(f"UPDATE applications SET {', '.join(sets)} WHERE id=?", vals)
    cur = await conn.execute(
        """SELECT a.*, j.title AS job_title, j.company AS company
           FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=?""",
        (app_id,),
    )
    return dict(await cur.fetchone())


async def list_applications(conn: aiosqlite.Connection,
                            status: str | None = None, limit: int = 50) -> list[dict]:
    q = (
        "SELECT a.*, j.title AS job_title, j.company AS company, j.url AS job_url "
        "FROM applications a JOIN jobs j ON j.id=a.job_id"
    )
    args: list = []
    if status:
        q += " WHERE a.status=?"
        args.append(status)
    q += " ORDER BY a.updated_at DESC LIMIT ?"
    args.append(limit)
    cur = await conn.execute(q, args)
    return [dict(r) for r in await cur.fetchall()]


async def application_for_job(conn: aiosqlite.Connection, job_id: str) -> dict | None:
    cur = await conn.execute(
        "SELECT * FROM applications WHERE job_id=? ORDER BY updated_at DESC LIMIT 1",
        (job_id,),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def get_application(conn: aiosqlite.Connection,
                          app_id: str) -> dict | None:
    cur = await conn.execute(
        "SELECT a.*, j.title AS job_title, j.company AS company "
        "FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=?",
        (app_id,),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


# ----------------------------------------------------------------- cvs ----
async def upsert_cv(conn: aiosqlite.Connection, rec: dict) -> str:
    cv_id = rec.get("id") or new_id("cv")
    is_active = int(rec.get("is_active", 1) if rec.get("is_active") is not None else 1)
    archived_at = rec.get("archived_at") if not is_active else None
    await conn.execute(
        """INSERT INTO cvs (id, filename, path, sha256, size, mtime,
                            text_preview, full_text, tags, language,
                            name_guess, indexed_at, doc_type, purpose, doc_type_manual,
                            is_active, archived_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(path) DO UPDATE SET
               filename=excluded.filename, sha256=excluded.sha256, size=excluded.size,
               mtime=excluded.mtime,
               text_preview=excluded.text_preview, full_text=excluded.full_text,
               tags=excluded.tags, language=excluded.language,
               name_guess=excluded.name_guess, indexed_at=excluded.indexed_at,
               doc_type=CASE WHEN cvs.doc_type_manual=1 AND excluded.doc_type_manual=0
                             THEN cvs.doc_type ELSE excluded.doc_type END,
               purpose=excluded.purpose,
               doc_type_manual=CASE WHEN excluded.doc_type_manual=1 THEN 1 ELSE cvs.doc_type_manual END,
               is_active=excluded.is_active, archived_at=excluded.archived_at""",
        (cv_id, rec["filename"], rec["path"], rec.get("sha256"), rec.get("size"),
         rec.get("mtime"), rec.get("text_preview"), rec.get("full_text"),
         rec.get("tags"), rec.get("language"), rec.get("name_guess"), now_iso(),
         rec.get("doc_type") or "cv", rec.get("purpose"), int(rec.get("doc_type_manual") or 0),
         is_active, archived_at),
    )
    return cv_id


async def list_cvs(
    conn: aiosqlite.Connection,
    include_non_cv: bool = True,
    include_inactive: bool = False,
) -> list[dict]:
    sql = (
        "SELECT id, filename, path, sha256, size, mtime, text_preview, tags, "
        "language, name_guess, indexed_at, COALESCE(doc_type, 'cv') AS doc_type, "
        "purpose, COALESCE(doc_type_manual, 0) AS doc_type_manual, "
        "COALESCE(is_active, 1) AS is_active, archived_at FROM cvs"
    )
    clauses: list[str] = []
    if not include_non_cv:
        clauses.append("COALESCE(doc_type, 'cv') = 'cv'")
    if not include_inactive:
        clauses.append("COALESCE(is_active, 1) = 1")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY filename"
    cur = await conn.execute(sql)
    rows = []
    for r in await cur.fetchall():
        d = dict(r)
        d.pop("full_text", None)
        rows.append(d)
    return rows


async def get_cv(conn: aiosqlite.Connection, cv_id: str) -> dict | None:
    cur = await conn.execute("SELECT * FROM cvs WHERE id=? OR path=?", (cv_id, cv_id))
    row = await cur.fetchone()
    return dict(row) if row else None


async def get_cv_sync_state(conn: aiosqlite.Connection, doc_key: str) -> dict | None:
    cur = await conn.execute(
        "SELECT * FROM cv_sync_state WHERE doc_key=? OR track=? OR filename=?",
        (doc_key, doc_key, doc_key),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def get_cv_sync_state_by_filename(conn: aiosqlite.Connection,
                                        filename: str) -> dict | None:
    cur = await conn.execute(
        "SELECT * FROM cv_sync_state WHERE filename=? ORDER BY last_checked_at DESC LIMIT 1",
        (filename,),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def list_cv_sync_states(conn: aiosqlite.Connection) -> list[dict]:
    cur = await conn.execute("SELECT * FROM cv_sync_state ORDER BY doc_key")
    return [dict(r) for r in await cur.fetchall()]


async def record_cv_version(conn: aiosqlite.Connection, rec: dict) -> None:
    """Keep every CV content checksum ever indexed (history preservation).

    The active cvs row keeps the current sha256; superseded checksums remain
    here with first_seen_at/retired_at so historical application evidence and
    previously submitted CV versions are auditable.
    """
    sha = rec.get("sha256")
    cv_id = rec.get("cv_id")
    if not sha or not cv_id:
        return
    cur = await conn.execute(
        "SELECT id, sha256, retired_at FROM cv_versions WHERE cv_id=? ORDER BY id DESC",
        (cv_id,),
    )
    rows = await cur.fetchall()
    if rows and rows[0]["sha256"] == sha and rows[0]["retired_at"] is None:
        return
    now = now_iso()
    if rows:
        await conn.execute(
            "UPDATE cv_versions SET retired_at=? WHERE cv_id=? AND retired_at IS NULL",
            (now, cv_id),
        )
    await conn.execute(
        """INSERT INTO cv_versions (cv_id, filename, sha256, size, drive_version,
                                    doc_type, purpose, source, first_seen_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (cv_id, rec.get("filename"), sha, rec.get("size"), rec.get("drive_version"),
         rec.get("doc_type"), rec.get("purpose"), rec.get("source") or "index", now),
    )


async def list_cv_versions(conn: aiosqlite.Connection, cv_id: str | None = None) -> list[dict]:
    if cv_id:
        cur = await conn.execute(
            "SELECT * FROM cv_versions WHERE cv_id=? ORDER BY id", (cv_id,)
        )
    else:
        cur = await conn.execute("SELECT * FROM cv_versions ORDER BY id")
    return [dict(r) for r in await cur.fetchall()]


async def upsert_cv_sync_state(conn: aiosqlite.Connection, rec: dict) -> None:
    await conn.execute(
        """INSERT INTO cv_sync_state (doc_key, track, filename, drive_file_id, sha256, size,
                                      drive_version, source, cloud_fresh, trusted,
                                      last_checked_at, last_verified_at, last_synced_at,
                                      last_status, last_error)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(doc_key) DO UPDATE SET
               track=excluded.track, filename=excluded.filename,
               drive_file_id=excluded.drive_file_id, sha256=excluded.sha256,
               size=excluded.size, drive_version=excluded.drive_version,
               source=excluded.source, cloud_fresh=excluded.cloud_fresh,
               trusted=excluded.trusted, last_checked_at=excluded.last_checked_at,
               last_verified_at=excluded.last_verified_at,
               last_synced_at=excluded.last_synced_at,
               last_status=excluded.last_status, last_error=excluded.last_error""",
        (rec["doc_key"], rec.get("track"), rec["filename"], rec.get("drive_file_id"),
         rec.get("sha256"), rec.get("size"), rec.get("drive_version"), rec.get("source"),
         int(bool(rec.get("cloud_fresh"))), int(bool(rec.get("trusted"))),
         rec.get("last_checked_at"), rec.get("last_verified_at"),
         rec.get("last_synced_at"), rec.get("last_status"), rec.get("last_error")),
    )


# --------------------------------------------------------- observations ----
async def log_observation(conn: aiosqlite.Connection, task_id: str | None,
                          observation_type: str, source: str | None, count: int,
                          search_id: str | None) -> None:
    await conn.execute(
        """INSERT INTO observations (observed_at, task_id, observation_type, source, count, search_id)
           VALUES (?,?,?,?,?,?)""",
        (now_iso(), task_id, observation_type, source, count, search_id),
    )


# ------------------------------------------------------------ blocklist ----
# Only legal-entity suffixes are ignored when normalizing a company name.
# Descriptive trading words such as "Recruitment", "Consulting" or "Solutions"
# are part of the name: stripping them turned "Penguin Recruitment Ltd" into
# the dangerously broad token "penguin" and could block unrelated companies.
_COMPANY_NOISE = re.compile(
    r"\b(ltd|limited|plc|llp|inc|corp|corporation|co|company|uk|holdings)\b", re.I)
_COMPANY_TRAILING_NOISE = frozenset({"group", "holdings", "uk", "international", "partners"})


def normalize_company(name: str | None) -> str:
    if not name:
        return ""
    low = name.lower()
    low = re.sub(r"[^a-z0-9]+", " ", low)
    low = _COMPANY_NOISE.sub(" ", low)
    return re.sub(r"\s+", " ", low).strip()


def company_matches_blocked(norm: str, blocked: set[str]) -> str | None:
    """Return the matching blocklist token, or None.

    Exact normalized equality handles the same company with/without Ltd.
    A blocked multi-word name also covers trailing generic descriptors
    (e.g. "Penguin Recruitment Group") without matching "Penguin Books".
    """
    if not norm:
        return None
    if norm in blocked:
        return norm
    norm_tokens = norm.split()
    for entry in blocked:
        entry_tokens = entry.split()
        if len(entry_tokens) < 2 or len(norm_tokens) <= len(entry_tokens):
            continue
        if norm_tokens[:len(entry_tokens)] == entry_tokens:
            extra = norm_tokens[len(entry_tokens):]
            if all(tok in _COMPANY_TRAILING_NOISE for tok in extra):
                return entry
    return None


async def _refresh_blocklist_normalizations(conn: aiosqlite.Connection) -> None:
    """Bring legacy stored blocklist normalizations in line with the fixed rule."""
    cur = await conn.execute("SELECT kind, value, normalized FROM blocklist WHERE kind='company'")
    rows = list(await cur.fetchall())
    for row in rows:
        old = str(row["normalized"] or "")
        new = normalize_company(str(row["value"] or ""))
        if not new or new == old:
            continue
        cur_dup = await conn.execute(
            "SELECT 1 FROM blocklist WHERE kind='company' AND normalized=?", (new,)
        )
        if await cur_dup.fetchone() is not None:
            await conn.execute(
                "DELETE FROM blocklist WHERE kind='company' AND normalized=?", (old,)
            )
        else:
            await conn.execute(
                "UPDATE blocklist SET normalized=? WHERE kind='company' AND normalized=?",
                (new, old),
            )


async def ensure_seed_blocklist(conn: aiosqlite.Connection, settings) -> int:
    """Merge [blocklist] config entries into the DB once (idempotent)."""
    added = 0
    for value in settings.blocklist_companies or []:
        value = str(value).strip()
        if not value:
            continue
        cur = await conn.execute(
            "SELECT 1 FROM blocklist WHERE kind='company' AND normalized=?",
            (normalize_company(value),),
        )
        if await cur.fetchone() is None:
            await conn.execute(
                "INSERT OR IGNORE INTO blocklist (kind, value, normalized, reason, created_at) "
                "VALUES ('company', ?, ?, 'config.toml seed', ?)",
                (value, normalize_company(value), now_iso()),
            )
            added += 1
    return added


async def blocklist_add(conn: aiosqlite.Connection, kind: str, value: str,
                        reason: str | None) -> bool:
    norm = normalize_company(value) if kind == "company" else value.lower().strip()
    if not norm:
        return False
    cur = await conn.execute(
        "SELECT 1 FROM blocklist WHERE kind=? AND normalized=?", (kind, norm)
    )
    exists = await cur.fetchone() is not None
    await conn.execute(
        "INSERT OR IGNORE INTO blocklist (kind, value, normalized, reason, created_at) "
        "VALUES (?,?,?,?,?)",
        (kind, value.strip(), norm, reason, now_iso()),
    )
    return not exists


async def blocklist_remove(conn: aiosqlite.Connection, kind: str, value: str) -> bool:
    norm = normalize_company(value) if kind == "company" else value.lower().strip()
    cur = await conn.execute(
        "DELETE FROM blocklist WHERE kind=? AND normalized=?", (kind, norm)
    )
    return cur.rowcount > 0


async def blocklist_list(conn: aiosqlite.Connection) -> list[dict]:
    cur = await conn.execute(
        "SELECT kind, value, reason, created_at FROM blocklist ORDER BY kind, value"
    )
    return [dict(r) for r in await cur.fetchall()]


async def load_blocked_norms(conn: aiosqlite.Connection) -> tuple[set[str], set[str]]:
    cur = await conn.execute("SELECT kind, value, normalized FROM blocklist")
    companies: set[str] = set()
    keywords: set[str] = set()
    for r in await cur.fetchall():
        if r["kind"] == "company":
            # Recompute from the human-readable value so legacy rows are always
            # interpreted with the current normalizer.
            companies.add(normalize_company(str(r["value"] or "")) or str(r["normalized"] or ""))
        else:
            keywords.add(str(r["normalized"] or ""))
    companies.discard("")
    return companies, keywords


def is_blocked(company: str | None, text: str | None,
               companies: set[str], keywords: set[str]) -> str | None:
    """Return the matching blocklist entry reason-key if blocked, else None."""
    norm = normalize_company(company)
    hit = company_matches_blocked(norm, companies)
    if hit:
        return f"company:{hit}"
    if text:
        low = text.lower()
        for kw in keywords:
            if kw and kw in low:
                return f"keyword:{kw}"
    return None


# ------------------------------------------------------------- helpers ----
def brief_from_row(row: dict, rank: int, is_new: bool, sources: list[str]) -> dict:
    posted = parse_dt(row.get("posted_at"))
    extra = {}
    if row.get("extra"):
        try:
            extra = json.loads(row["extra"])
        except (TypeError, ValueError):
            extra = {}
    desc_text = (row.get("description") or "").strip()
    if not desc_text:
        desc_text = (extra.get("description") or "").strip()
    return {
        "job_id": row["id"], "rank": rank, "score": round(row.get("score", 0.0), 1),
        "is_new": bool(row.get("sr_is_new")) if "sr_is_new" in row else bool(is_new),
        "novelty": row.get("sr_novelty") or ("new" if is_new else "seen_before"),
        "title": row.get("title"), "company": row.get("company"),
        "location_text": row.get("location_text"), "salary_raw": row.get("salary_raw"),
        "salary_annum": annualise(row.get("salary_min"), row.get("salary_period"))
        if row.get("salary_min") else None,
        "salary_source": extra.get("salary_source") or ("employer" if row.get("salary_raw") else None),
        "work_from_home": row.get("work_from_home"), "posted_at": posted,
        "sources": sources, "url": row.get("apply_url") or row.get("url"),
        "apply_method": row.get("extra_apply_method"),
        "already_applied": bool(row.get("app_count")),
        "application_status": row.get("app_status"),
        "application_date": row.get("app_date"),
        "work_mode": extra.get("work_mode"),
        "office_days_per_week": extra.get("office_days_per_week"),
        "expenses_paid": extra.get("expenses_paid"),
        "distance_miles": extra.get("distance_miles"),
        "distance_type": extra.get("distance_type"),
        "location_status": extra.get("location_status"),
        "location_reason": extra.get("location_reason"),
        "posted_by": extra.get("posted_by"),
        "posted_by_confidence": extra.get("posted_by_confidence"),
        "posted_by_reason": extra.get("posted_by_reason"),
        "training_offer": extra.get("training_offer", False) or False,
        "requirements_status": extra.get("requirements_status") or "unknown",
        "requirements_unmet": extra.get("requirements_unmet"),
        "vacancy_closed": extra.get("vacancy_closed"),
        "closed_checked_at": extra.get("closed_checked_at"),
        "description_excerpt": (re.sub(r"\s+", " ", desc_text)[:240] or None) if desc_text else None,
        "observed": bool(extra.get("observed")),
        "observed_at": extra.get("observed_at"),
        "discovered_via": extra.get("discovered_via"),
        "first_seen": row.get("first_seen"),
        "last_seen": row.get("last_seen"),
        "facts_verified_at": extra.get("closed_checked_at") or row.get("fetched_at"),
    }


async def count_rows(conn: aiosqlite.Connection, table: str) -> int:
    cur = await conn.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608 - fixed table list
    return (await cur.fetchone())[0]


def days_ago_iso(days: int) -> str:
    return (datetime.now(tz=UTC) - timedelta(days=days)).isoformat(timespec="seconds")
