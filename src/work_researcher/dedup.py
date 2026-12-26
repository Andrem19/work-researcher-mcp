"""Unified vacancy identity and cross-board duplicate detection.

Key invariants (v0.3.0):
1. Extract reliable external identities with domain + id_kind + id value
   (Indeed jk/vjk, Reed, Adzuna, Totaljobs, LinkedIn, SelectMinds, Taleo,
   GOV.UK Work Hub, and explicit employer requisition numbers).
2. Hard non-merge rules ALWAYS win over fuzzy matching:
   - different reliable board/host IDs on the same host NEVER auto-merge
   - different known normalized companies NEVER auto-merge
   - different employer requisition IDs NEVER auto-merge
   - conflicting seniority/level (graduate vs non-graduate, senior/lead vs
     junior/assistant) NEVER auto-merge unless they share the exact same
     reliable external ID or requisition ID
3. Exact hash collisions never swallow distinct reliable IDs.
4. Fuzzy similarity produces `similar_candidates` for manual awareness, and
   only merges when all hard compatibility checks pass.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import aiosqlite
from rapidfuzz import fuzz

from .domain import JobCard
from .textutils import job_hash

TITLE_THRESHOLD = 85.0
COMPANY_THRESHOLD = 80.0
COMBINED_THRESHOLD = 88.0
SIMILAR_THRESHOLD = 75.0


# Query params that carry tracking/campaign data, never job identity.
_TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "msclkid", "dclid", "mc_cid", "mc_eid", "spm",
    "campaignid", "tk", "bb", "se", "ref", "ref_src", "via", "trk",
    "trkinfo", "etid", "cmpid", "sharedid", "publisherid", "from", "vjs",
    "advn", "adid", "xpse", "xkcb", "guid", "source", "src",
    "referrer", "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "s_cid", "icid", "origin", "v",
})

_COMPANY_SUFFIX_RE = re.compile(
    r"\b(ltd|limited|plc|llp|inc|corp|corporation|co|company|uk|holdings|"
    r"group|uk\s+limited|uk\s+ltd)\b",
    re.I,
)

# Seniority buckets for conflict detection.
_GRAD_RE = re.compile(r"\b(graduate|grad\s+scheme|grad\s+programme)\b", re.I)
_JUNIOR_RE = re.compile(r"\b(junior|jr|assistant|trainee|apprentice|entry[\s-]level)\b", re.I)
_SENIOR_RE = re.compile(r"\b(senior|sr|lead|principal|head\s+of|director|chief|manager)\b", re.I)

# Requisition ID patterns on URLs / titles / descriptions.
_REQ_SELECTMINDS_RE = re.compile(r"-(\d{4,8})(?:/)?$")
_REQ_TALEO_RE = re.compile(r"(?:job|requisitionid)=([a-z0-9_-]{4,20})", re.I)
_REQ_TEXT_RE = re.compile(
    r"\b(?:req(?:uisition)?(?:\s+id|\s+no|\s+number|#)?|job\s+(?:ref|reference|number|id))"
    r"\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{3,18})\b",
    re.I,
)
_REED_ID_RE = re.compile(r"/jobs/[^/]+/(\d{5,12})(?:/)?$")
_ADZUNA_ID_RE = re.compile(r"/jobs/(?:details|land/ad)/(\d{6,14})(?:/)?$")
_TOTALJOBS_ID_RE = re.compile(r"-job(\d{5,12})(?:/)?$")
_LINKEDIN_ID_RE = re.compile(r"/jobs/view/(?:[^/]*-)?(\d{7,14})(?:/)?$")
_WORKHUB_ID_RE = re.compile(r"/jobs/([a-f0-9]{20,})(?:/)?$", re.I)
_GENERIC_ATS_ID_RE = re.compile(
    r"/(?:careers/job|job-details|jobs|job|vacancy|vacancies)/([A-Za-z0-9_-]{3,24})(?:/|$)"
)
_STANTEC_VACANCY_RE = re.compile(r"/vacancies/(\d{2,10})(?:/|$)", re.I)
_VACANCY_TEXT_RE = re.compile(
    r"\bvacancy\s*(?:id|no\.?|number|ref(?:erence)?)?\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{2,18})\b",
    re.I,
)


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", (text or "").lower()).strip()


def normalize_company_identity(company: str | None) -> str:
    """Normalize company name for identity comparison (preserves core tokens)."""
    if not company:
        return ""
    s = company.lower()
    # Strip parenthetical trade names only if there is a main name before it?
    # Keep words inside parentheses for subsidiary distinction, just strip punctuation.
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = _COMPANY_SUFFIX_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def _seniority_flags(title: str | None) -> dict[str, bool]:
    t = title or ""
    return {
        "grad": bool(_GRAD_RE.search(t)),
        "junior": bool(_JUNIOR_RE.search(t)),
        "senior": bool(_SENIOR_RE.search(t)),
    }


def seniority_conflicts(title1: str | None, title2: str | None) -> bool:
    """True if two titles clearly target incompatible career levels."""
    if not title1 or not title2:
        return False
    f1, f2 = _seniority_flags(title1), _seniority_flags(title2)
    # One is Graduate and the other is NOT Graduate (e.g. "Graduate Engineering
    # Geologist" vs "Engineering Geologist").
    if f1["grad"] != f2["grad"]:
        return True
    # Senior/Lead vs non-senior.
    if f1["senior"] != f2["senior"]:
        return True
    # Junior/Assistant/Trainee vs non-junior roles.
    if f1["junior"] != f2["junior"]:
        return True
    return False



# Role-function families used to prevent false duplicates between e.g.
# "Software Test Engineer" and "Software Engineer" at the same employer.
# Broad/legal tokens and skills do not create a family; only explicit function
# families do.  Two titles are compatible when their family sets agree (or
# both are empty).  Shared board ID / shared requisition ID remains stronger
# evidence and is handled before this check.
_ROLE_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("qa", re.compile(r"(?<![a-z])(?:test|testing|tester|qa|q[.]a[.]|quality[ -]+assurance|sdet|software[ -]+test)(?![a-z])", re.I)),
    ("platform_devops", re.compile(r"(?<![a-z])(?:devops|dev[ -]+ops|sre|site[ -]+reliability|platform|infrastructure|cloud)(?![a-z])", re.I)),
    ("frontend", re.compile(r"(?<![a-z])(?:frontend|front[ -]+end|ui|ux|react|angular|vue)(?![a-z])", re.I)),
    ("backend", re.compile(r"(?<![a-z])(?:backend|back[ -]+end|server[ -]+side|api[ -]+developer|api[ -]+engineer)(?![a-z])", re.I)),
    ("mobile", re.compile(r"(?<![a-z])(?:ios|android|mobile)(?![a-z])", re.I)),
    ("data_analytics", re.compile(r"(?<![a-z])(?:data[ -]+analyst|data[ -]+analytics|data[ -]+scientist|machine[ -]+learning|artificial[ -]+intelligence|ml[ -]+engineer|ai[ -]+engineer|bi[ -]+analyst|business[ -]+intelligence|insights?[ -]+analyst|decision[ -]+science)(?![a-z])", re.I)),
    ("data_engineering", re.compile(r"(?<![a-z])(?:data[ -]+engineer|data[ -]+engineering|data[ -]+platform|etl[ -]+(?:developer|engineer)|database[ -]+(?:developer|engineer|administrator)|bi[ -]+developer|sql[ -]+developer)(?![a-z])", re.I)),
    ("security", re.compile(r"(?<![a-z])(?:security|cyber|penetration|soc[ -]+analyst)(?![a-z])", re.I)),
    ("embedded", re.compile(r"(?<![a-z])(?:embedded|firmware|electronics|hardware)(?![a-z])", re.I)),
    ("networking", re.compile(r"(?<![a-z])(?:network|networking|noc)(?![a-z])", re.I)),
    ("support", re.compile(r"(?<![a-z])(?:helpdesk|help[ -]+desk|application[ -]+support|technical[ -]+support|it[ -]+support|service[ -]+desk)(?![a-z])", re.I)),
    ("research", re.compile(r"(?<![a-z])(?:research[ -]+(?:scientist|engineer|associate)|postdoc|postdoctoral)(?![a-z])", re.I)),
    ("product_project", re.compile(r"(?<![a-z])(?:product[ -]+(?:owner|manager)|project[ -]+(?:manager|engineer)|programme[ -]+manager|delivery[ -]+manager|scrum[ -]+master)(?![a-z])", re.I)),
)


def role_function_families(title: str | None) -> set[str]:
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        return set()
    # A "test analyst" is QA, not a generic analyst.
    if re.search(r"(?<![a-z])(?:test|qa|quality)[ -]+(?:analyst|engineer|specialist)(?![a-z])", text, re.I):
        families = {"qa"}
        if re.search(r"(?<![a-z])data[ -]+test(?![a-z])", text, re.I):
            families.add("data_analytics")
        return families
    return {name for name, pat in _ROLE_FAMILY_PATTERNS if pat.search(text)}


def role_function_conflicts(title1: str | None, title2: str | None) -> bool:
    """True when two titles name materially different job functions.

    Similar titles at the same employer are not enough to merge a different
    function (e.g. Software Test Engineer vs Software Engineer).  Different
    languages/skill parentheticals do not create a conflict.
    """
    if not title1 or not title2:
        return False
    return role_function_families(title1) != role_function_families(title2)


def _host_family(host: str) -> str:
    h = host.lower().removeprefix("www.")
    if h.endswith("indeed.com"):
        return "indeed"
    if h.endswith("reed.co.uk"):
        return "reed"
    if h.endswith("adzuna.co.uk"):
        return "adzuna"
    if h.endswith("totaljobs.com") or h.endswith("jobsite.co.uk"):
        return "totaljobs"
    if h.endswith("linkedin.com"):
        return "linkedin"
    if h.endswith("jobs.service.gov.uk"):
        return "findajob"
    if h.endswith("civilservicejobs.service.gov.uk"):
        return "civilservicejobs"
    if "selectminds.com" in h:
        return "selectminds"
    if "taleo.net" in h:
        return "taleo"
    return h


def extract_external_identity(
    source: str | None = None,
    source_job_id: str | None = None,
    url: str | None = None,
    title: str | None = None,
    description: str | None = None,
) -> dict[str, str | None]:
    """Extract canonical board/ATS identity and optional requisition ID.

    Returns {
      host_family, id_kind, external_id, identity_key, requisition_id
    }.
    """
    host_family: str | None = None
    id_kind: str | None = None
    external_id: str | None = None
    req_id: str | None = None

    if url:
        raw = url.strip()
        parts = urlsplit(raw)
        host = (parts.netloc or "").lower()
        path = (parts.path or "").rstrip("/")
        qparams = [(k.strip().lower(), v.strip()) for k, v in parse_qsl(parts.query, keep_blank_values=False)]
        host_family = _host_family(host) if host else None

        if host_family == "indeed":
            jk = next((v.lower() for k, v in qparams if k in ("jk", "vjk") and v), None)
            if jk:
                id_kind, external_id = "indeed_jk", jk
        elif host_family == "reed":
            m = _REED_ID_RE.search(path)
            if m:
                id_kind, external_id = "reed_id", m.group(1)
        elif host_family == "adzuna":
            m = _ADZUNA_ID_RE.search(path)
            if m:
                id_kind, external_id = "adzuna_id", m.group(1)
        elif host_family == "totaljobs":
            m = _TOTALJOBS_ID_RE.search(path)
            if m:
                id_kind, external_id = "totaljobs_id", m.group(1)
        elif host_family == "linkedin":
            m = _LINKEDIN_ID_RE.search(path)
            if m:
                id_kind, external_id = "linkedin_id", m.group(1)
        elif host_family == "findajob":
            m = _WORKHUB_ID_RE.search(path)
            if m:
                id_kind, external_id = "workhub_id", m.group(1).lower()
        elif host_family == "selectminds":
            m = _REQ_SELECTMINDS_RE.search(path)
            if m:
                id_kind, external_id = "selectminds_req", m.group(1)
                req_id = m.group(1)
        elif host_family == "taleo":
            m = _REQ_TALEO_RE.search(parts.query or "")
            if m:
                id_kind, external_id = "taleo_req", m.group(1).lower()
                req_id = m.group(1).lower()
        elif host_family and "myworkdayjobs.com" in host_family:
            # Workday: requisition ID at end of the slug (Tender-Engineer_R0032767).
            last = path.split("/")[-1] if path else ""
            m = re.search(r"(?:^|[_-])([A-Za-z]{0,4}\d{3,}(?:-\d+)?)(?:/)?$", last)
            if m:
                val = m.group(1).lower()
                id_kind, external_id, req_id = f"{host_family}_req", val, val
        elif host_family and "rigzone.com" in host_family:
            m = re.search(r"/oil/jobs/postings/(\d{4,})", path)
            if m:
                id_kind, external_id = "rigzone.com_id", m.group(1)
        elif host_family and "halliburton.com" in host_family:
            m = re.search(r"/job/[^/]+/(\d{5,})(?:/|$)", path)
            if m:
                id_kind, external_id = f"{host_family}_id", m.group(1)
        elif host_family and "bakerhughes.com" in host_family:
            m = re.search(r"/job/[^/]+/(?:[^/]*[_-])?((?:R|REQ[-_]?|JR)?\d{4,})(?:/|$)", path)
            if m:
                val = m.group(1)
                id_kind, external_id = f"{host_family}_id", val.lower()
                req_id = val.lower()
        elif "stantec.com" in (host_family or ""):
            m = _STANTEC_VACANCY_RE.search(path)
            if m:
                id_kind, external_id = "stantec_vacancy", m.group(1)
                req_id = m.group(1)
        elif host_family:
            # Generic employer ATS query params (e.g. ?id=330318, ?job=12345)
            for k, v in qparams:
                if k in ("job", "jobid", "job_id", "jobnumber", "job_number",
                         "requisitionid", "req", "id", "vacancyid", "postingid") and re.fullmatch(r"[A-Za-z0-9_-]{4,24}", v):
                    id_kind, external_id = f"{host_family}_id", v.lower()
                    if k in ("requisitionid", "req", "vacancyid", "jobnumber", "job_number", "postingid"):
                        req_id = v.lower()
                    break
            if not external_id:
                m = _GENERIC_ATS_ID_RE.search(path)
                if m and re.search(r"\d", m.group(1)):
                    id_kind, external_id = f"{host_family}_path_id", m.group(1).lower()

    if not external_id and source_job_id:
        sid = str(source_job_id).strip()
        if sid:
            src_fam = (source or "").strip().lower() or host_family or "source"
            host_family = host_family or src_fam
            id_kind = f"{src_fam}_id"
            external_id = sid.lower()

    if not req_id and description:
        m = _REQ_TEXT_RE.search(description)
        if m:
            candidate = m.group(1).strip().lower()
            if re.search(r"\d", candidate):
                req_id = candidate
        if not req_id:
            m = _VACANCY_TEXT_RE.search(description)
            if m:
                candidate = m.group(1).strip().lower()
                if re.search(r"\d", candidate):
                    req_id = candidate

    identity_key = f"{host_family}::{id_kind}={external_id}" if (host_family and id_kind and external_id) else None
    return {
        "host_family": host_family,
        "id_kind": id_kind,
        "external_id": external_id,
        "identity_key": identity_key,
        "requisition_id": req_id,
    }


def _url_key(url: str | None) -> str | None:
    """Canonical URL identity for dedup.

    For Indeed hosts the jk/vjk param alone is the identity (search URLs carry
    vjk for the same job the view URL carries as jk). Tracking params are
    stripped everywhere else while keeping identity-bearing query params.
    """
    if not url:
        return None
    url = url.strip().rstrip("/")
    m = re.match(r"^(https?://[^/?#]+)([^?#]*)(?:\?([^#]*))?(?:#.*)?$",
                 url, re.IGNORECASE)
    if not m:
        return re.sub(r"[?#].*$", "", url).lower()
    host, path, query = m.group(1).lower(), (m.group(2) or "").lower(), m.group(3) or ""
    params = [(k.strip().lower(), v.strip().lower())
              for k, _, v in (p.partition("=") for p in query.split("&") if p)]
    if host.endswith("indeed.com"):
        jk = next((v for k, v in params if k in ("jk", "vjk") and v), None)
        if jk:
            return f"{host}::jk={jk}"
    kept = sorted(f"{k}={v}" for k, v in params
                  if not k.startswith("utm_") and k not in _TRACKING_PARAMS)
    return f"{host}{path}" + (f"?{'&'.join(kept)}" if kept else "")


def card_hash(card: JobCard) -> str:
    """Compute a card's content hash, disambiguating reliable external IDs
    ONLY when needed (Wait: we keep base hash compatible with existing DB rows,
    and disambiguate collisions in resolution_map_detailed)."""
    return job_hash(card.title, card.company, card.location_text, card.salary_min)


# Generic trade/legal/service tokens that do not identify an employer on
# their own ("IGE Consulting" vs "Hardgate Consulting" are different firms).
_COMPANY_GENERIC_TOKENS = frozenset({
    "consulting", "consultancy", "solutions", "services", "associates",
    "partners", "recruitment", "recruiters", "staffing", "international",
})


def _company_tokens(company: str | None) -> list[str]:
    norm = normalize_company_identity(company)
    if not norm:
        return []
    all_tokens = norm.split()
    distinctive = [t for t in all_tokens if t not in _COMPANY_GENERIC_TOKENS]
    return distinctive or all_tokens


def _companies_match(c1: str | None, c2: str | None) -> bool:
    """Conservative employer compatibility.

    Accepts identical normalized names, spelling/spacing variants and a
    parent/trading-name extension ("Tetra Tech" subset of "Tetra Tech Coffey
    Geotechnics"), but requires the distinctive tokens to agree. Shared
    generic words like "Consulting" alone never make two different firms match.
    """
    n1, n2 = normalize_company_identity(c1), normalize_company_identity(c2)
    if not n1 or not n2:
        return False
    if n1 == n2:
        return True
    t1, t2 = _company_tokens(c1), _company_tokens(c2)
    if not t1 or not t2:
        return False
    s1, s2 = set(t1), set(t2)
    if s1 <= s2 or s2 <= s1:
        return True
    return "".join(t1) == "".join(t2)


def _companies_conflict(c1: str | None, c2: str | None) -> bool:
    n1, n2 = normalize_company_identity(c1), normalize_company_identity(c2)
    if not n1 or not n2:
        return False
    return not _companies_match(c1, c2)


_GENERIC_LOCATION_TOKENS = frozenset({
    "uk", "united", "kingdom", "england", "scotland", "wales", "northern",
    "ireland", "remote", "hybrid", "nationwide", "various", "multiple",
    "locations", "location", "site", "onsite", "on_site", "field", "based",
    "area", "region", "and", "the", "near",
})


def _location_tokens(loc: str | None) -> set[str]:
    return {
        t for t in _norm(loc).split()
        if t not in _GENERIC_LOCATION_TOKENS and len(t) > 1
    }


def _locations_compatible(l1: str | None, l2: str | None) -> bool:
    """False when two explicit, specific locations share no meaningful token."""
    if not l1 or not l2:
        return True
    a, b = _location_tokens(l1), _location_tokens(l2)
    if not a or not b:
        return True
    return bool(a & b)


def _external_ids_conflict(id1: dict[str, str | None], id2: dict[str, str | None]) -> bool:
    """True when both records carry reliable IDs on the same host family and
    those IDs differ."""
    if (id1.get("host_family") and id1.get("host_family") == id2.get("host_family")
            and id1.get("external_id") and id2.get("external_id")
            and id1.get("id_kind") == id2.get("id_kind")
            and id1["external_id"] != id2["external_id"]):
        return True
    if (id1.get("requisition_id") and id2.get("requisition_id")
            and id1["requisition_id"] != id2["requisition_id"]):
        return True
    return False


def _row_identity(row: dict) -> dict[str, str | None]:
    return extract_external_identity(
        source=row.get("source"),
        source_job_id=row.get("source_job_id"),
        url=row.get("url"),
        title=row.get("title"),
        description=row.get("description"),
    )


def _card_identity(card: JobCard) -> dict[str, str | None]:
    return extract_external_identity(
        source=card.source,
        source_job_id=card.source_job_id,
        url=card.url,
        title=card.title,
        description=card.description,
    )


async def load_pool(conn: aiosqlite.Connection, window_days: int = 90,
                    limit: int = 5000) -> list[dict]:
    cur = await conn.execute(
        """SELECT id, content_hash, source, source_job_id, url, apply_url, title,
                  company, location_text, salary_min,
                  substr(COALESCE(description,''), 1, 1000) AS description
           FROM jobs WHERE last_seen >= datetime('now', ?) ORDER BY last_seen DESC LIMIT ?""",
        (f"-{window_days} days", limit),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    # Also attach any alternate URLs from job_sources/job_source_urls so
    # cross-board URL identity checks work even after a job was merged
    # previously. Conflicting rows are still validated before any merge.
    if rows:
        hashes = [r["content_hash"] for r in rows]
        marks = ",".join("?" * len(hashes))
        by_h: dict[str, list[dict]] = {}
        seen_alt: set[tuple[str, str]] = set()
        for tbl in ("job_sources", "job_source_urls"):
            try:
                cur2 = await conn.execute(
                    f"SELECT content_hash, source, source_url, source_job_id FROM {tbl} WHERE content_hash IN ({marks})",  # noqa: S608
                    hashes,
                )
                for sr in await cur2.fetchall():
                    d = dict(sr)
                    key = (str(d.get("source") or ""), str(d.get("source_url") or ""))
                    if key in seen_alt:
                        continue
                    seen_alt.add(key)
                    by_h.setdefault(d["content_hash"], []).append(d)
            except Exception:  # noqa: BLE001
                continue
        for r in rows:
            r["_alt_sources"] = by_h.get(r["content_hash"], [])
    return rows


def _fuzzy_match(card: JobCard, row: dict, cid: dict, rid: dict) -> tuple[bool, str | None]:
    """Return (matched, conflict_reason)."""
    t1, t2 = _norm(card.title), _norm(row.get("title"))
    c1, c2 = normalize_company_identity(card.company), normalize_company_identity(row.get("company"))
    l1, l2 = _norm(card.location_text), _norm(row.get("location_text"))
    if not t1 or not t2:
        return False, None
    title_r = fuzz.token_set_ratio(t1, t2)
    if title_r < TITLE_THRESHOLD:
        return False, None
    if _external_ids_conflict(cid, rid):
        return False, "distinct_external_id"
    if _companies_conflict(card.company, row.get("company")):
        return False, "distinct_company"
    if seniority_conflicts(card.title, row.get("title")):
        return False, "distinct_seniority"
    if role_function_conflicts(card.title, row.get("title")):
        return False, "distinct_function"
    if not _locations_compatible(card.location_text, row.get("location_text")):
        return False, "distinct_location"
    if not (c1 and c2):
        # One side missing company: require strong location agreement.
        if not (l1 and l2 and fuzz.token_set_ratio(l1, l2) >= 85.0):
            return False, "missing_company_or_location"
    combined = fuzz.token_set_ratio(f"{t1} {c1} {l1}", f"{t2} {c2} {l2}")
    if combined >= COMBINED_THRESHOLD:
        return True, None
    return False, None


def resolve_detailed(card: JobCard, chash: str, pool: list[dict]) -> dict[str, Any]:
    """Resolve card against pool with strict identity rules and diagnostics.

    Returns {
      canonical_hash: str | None,
      match_type: 'new'|'exact_id'|'exact_url'|'exact_hash'|'fuzzy_confirmed',
      conflict_reason: str | None,
      similar_candidates: list[dict],
    }.
    """
    cid = _card_identity(card)
    card_url = _url_key(card.url)
    card_apply_url = _url_key(card.apply_url) if card.apply_url else None
    similar: list[dict] = []
    first_conflict: str | None = None

    # 1. Exact reliable external identity match (board ID or requisition ID).
    if cid.get("identity_key"):
        for row in pool:
            rid = _row_identity(row)
            if rid.get("identity_key") == cid["identity_key"]:
                if _companies_conflict(card.company, row.get("company")):
                    first_conflict = first_conflict or "same_id_different_company"
                    continue
                return {
                    "canonical_hash": row["content_hash"],
                    "match_type": "exact_id",
                    "conflict_reason": None,
                    "similar_candidates": [],
                }
            # Cross-board requisition ID match (only if companies agree).
            if (cid.get("requisition_id") and rid.get("requisition_id")
                    and cid["requisition_id"] == rid["requisition_id"]
                    and _companies_match(card.company, row.get("company"))
                    and not seniority_conflicts(card.title, row.get("title"))):
                return {
                    "canonical_hash": row["content_hash"],
                    "match_type": "exact_id",
                    "conflict_reason": None,
                    "similar_candidates": [],
                }

    # 2. Exact canonical URL match (primary url, apply_url, or stored alt URLs).
    # Already-linked URLs are checked against company/level conflicts too, so a
    # legacy polluted link cannot absorb a different role/employer.
    url_keys = {u for u in (card_url, card_apply_url) if u}
    if url_keys:
        for row in pool:
            primary_keys = {u for u in (_url_key(row.get("url")), _url_key(row.get("apply_url"))) if u}
            alt_keys: set[str] = set()
            for alt in row.get("_alt_sources") or []:
                ak = _url_key(alt.get("source_url"))
                if ak:
                    alt_keys.add(ak)
            via_primary = bool(url_keys & primary_keys)
            via_alt = bool(url_keys & (alt_keys - primary_keys))
            if not (via_primary or via_alt):
                continue
            rid = _row_identity(row)
            if _companies_conflict(card.company, row.get("company")):
                first_conflict = first_conflict or "same_url_different_company"
                continue
            if seniority_conflicts(card.title, row.get("title")):
                first_conflict = first_conflict or "same_url_different_seniority"
                continue
            if role_function_conflicts(card.title, row.get("title")):
                # A legacy false merge attached a Software Test Engineer URL to a
                # Software Engineer record; similar title/company alone is not
                # enough for an exact-URL link either when functions differ.
                first_conflict = first_conflict or "same_url_different_function"
                continue
            if via_primary and _external_ids_conflict(cid, rid):
                first_conflict = first_conflict or "same_url_different_external_id"
                continue
            if via_alt:
                # A stale alternate URL on the same board must not absorb a
                # different posting ID; cross-board alt URLs stay allowed when
                # title/function/company agree.
                bad_alt = False
                for alt in row.get("_alt_sources") or []:
                    if _url_key(alt.get("source_url")) not in url_keys:
                        continue
                    alt_id = extract_external_identity(
                        source=alt.get("source"), source_job_id=alt.get("source_job_id"),
                        url=alt.get("source_url"), title=card.title,
                    )
                    if (alt_id.get("host_family") == cid.get("host_family")
                            and alt_id.get("external_id") and cid.get("external_id")
                            and alt_id.get("external_id") != cid.get("external_id")):
                        bad_alt = True
                        break
                if bad_alt:
                    first_conflict = first_conflict or "same_url_different_external_id"
                    continue
            return {
                "canonical_hash": row["content_hash"],
                "match_type": "exact_url",
                "conflict_reason": None,
                "similar_candidates": [],
            }

    # 3. Exact content hash — ONLY if external IDs/companies/seniority do not conflict!
    for row in pool:
        if row["content_hash"] == chash:
            rid = _row_identity(row)
            if _external_ids_conflict(cid, rid):
                first_conflict = first_conflict or "hash_collision_distinct_external_id"
                similar.append({
                    "job_id": row.get("id"),
                    "title": row.get("title"),
                    "company": row.get("company"),
                    "url": row.get("url"),
                    "reason": "hash_collision_distinct_external_id",
                })
                continue
            if _companies_conflict(card.company, row.get("company")):
                first_conflict = first_conflict or "hash_collision_distinct_company"
                continue
            if seniority_conflicts(card.title, row.get("title")):
                first_conflict = first_conflict or "hash_collision_distinct_seniority"
                continue
            if role_function_conflicts(card.title, row.get("title")):
                first_conflict = first_conflict or "hash_collision_distinct_function"
                continue
            return {
                "canonical_hash": row["content_hash"],
                "match_type": "exact_hash",
                "conflict_reason": None,
                "similar_candidates": [],
            }

    # 4. Same source + explicit source_job_id (legacy rows without parsed URL ID).
    if card.source_job_id:
        for row in pool:
            if (card.source == row.get("source") and row.get("source_job_id")
                    and str(card.source_job_id).lower() == str(row["source_job_id"]).lower()):
                if _companies_conflict(card.company, row.get("company")):
                    first_conflict = first_conflict or "same_source_id_different_company"
                    continue
                if seniority_conflicts(card.title, row.get("title")):
                    first_conflict = first_conflict or "same_source_id_different_seniority"
                    continue
                if role_function_conflicts(card.title, row.get("title")):
                    first_conflict = first_conflict or "same_source_id_different_function"
                    continue
                return {
                    "canonical_hash": row["content_hash"],
                    "match_type": "exact_id",
                    "conflict_reason": None,
                    "similar_candidates": [],
                }

    # 5. Strict fuzzy match (never overrides conflicting IDs, companies, or seniority).
    t1 = _norm(card.title)
    for row in pool:
        rid = _row_identity(row)
        matched, conflict = _fuzzy_match(card, row, cid, rid)
        if matched:
            return {
                "canonical_hash": row["content_hash"],
                "match_type": "fuzzy_confirmed",
                "conflict_reason": None,
                "similar_candidates": [],
            }
        if conflict:
            first_conflict = first_conflict or conflict
            similar.append({
                "job_id": row.get("id"),
                "title": row.get("title"),
                "company": row.get("company"),
                "url": row.get("url"),
                "reason": conflict,
            })
        elif t1 and row.get("title"):
            title_r = fuzz.token_set_ratio(t1, _norm(row["title"]))
            if title_r >= SIMILAR_THRESHOLD and _companies_match(card.company, row.get("company")):
                similar.append({
                    "job_id": row.get("id"),
                    "title": row.get("title"),
                    "company": row.get("company"),
                    "url": row.get("url"),
                    "reason": "similar_same_company",
                })

    return {
        "canonical_hash": None,
        "match_type": "new",
        "conflict_reason": first_conflict,
        "similar_candidates": similar[:5],
    }


def resolve(card: JobCard, chash: str, pool: list[dict]) -> str | None:
    """Backward-compatible wrapper returning canonical content_hash or None."""
    return resolve_detailed(card, chash, pool)["canonical_hash"]


def resolution_map_detailed(
    cards: list[JobCard], pool: list[dict]
) -> tuple[list[dict[str, Any]], dict[str, str], int]:
    """Resolve each card independently (per-index) against pool + prior cards.

    Returns (per_card_decisions, legacy_hash_map, merged_count).
    When two distinct cards share the same base job_hash (e.g. same title,
    company, location, salary) but have conflicting external IDs, the second
    card gets a disambiguated hash including its external_id so neither row
    collapses or overwrites the other.
    """
    decisions: list[dict[str, Any]] = []
    out: dict[str, str] = {}
    by_hash: dict[str, dict] = {row["content_hash"]: row for row in pool}
    merged = 0
    for card in cards:
        base_hash = job_hash(card.title, card.company, card.location_text, card.salary_min)
        cid = _card_identity(card)
        res = resolve_detailed(card, base_hash, list(by_hash.values()))
        canon = res["canonical_hash"]
        assigned_hash = base_hash
        if canon is None:
            # Guard against base_hash collision with an existing incompatible row.
            if base_hash in by_hash:
                disambig = cid.get("identity_key") or cid.get("requisition_id") or _url_key(card.url) or f"{card.source}:{card.source_job_id or ''}"
                assigned_hash = job_hash(
                    card.title, card.company, card.location_text, card.salary_min,
                    external_id=disambig,
                )
            canon = assigned_hash
            by_hash[canon] = {
                "id": f"job_{canon}",
                "content_hash": canon,
                "source": card.source,
                "source_job_id": card.source_job_id,
                "url": card.url,
                "apply_url": card.apply_url,
                "title": card.title,
                "company": card.company,
                "location_text": card.location_text,
                "salary_min": card.salary_min,
                "description": (card.description or "")[:1000],
            }
        else:
            if res["match_type"] != "new":
                merged += 1
        out[base_hash] = canon
        decisions.append({
            "card_hash": assigned_hash,
            "base_hash": base_hash,
            "canonical_hash": canon,
            "match_type": res["match_type"],
            "conflict_reason": res["conflict_reason"],
            "similar_candidates": res["similar_candidates"],
            "external_identity": cid,
        })
    return decisions, out, merged


def resolution_map(conn_cards: list[JobCard], pool: list[dict]) -> tuple[dict[str, str], int]:
    """Backward-compatible wrapper returning (content_hash -> canonical_hash, merged)."""
    _, out, merged = resolution_map_detailed(conn_cards, pool)
    return out, merged
