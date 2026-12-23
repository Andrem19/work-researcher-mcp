"""Relevance scoring: eligibility & fit FIRST, then query match, freshness,
verified salary, and source weight.

v0.3.0:
- Hard mismatches (requirements_status='gap', location_status='mismatch',
  confirmed agency when employer requested) carry heavy penalties so raw
  title keywords or aggregator salary estimates cannot outweigh poor fit.
- Aggregator-estimated salaries receive reduced credit vs employer-stated pay.
"""

from __future__ import annotations

from datetime import UTC, datetime

from .domain import JobCard
from .textutils import annualise, query_terms, term_coverage

SOURCE_WEIGHT = {
    "reed": 1.00, "adzuna": 0.98, "totaljobs": 1.00, "findajob": 0.95,
    "earthworks": 0.95, "jooble": 0.90, "indeed": 1.00, "linkedin": 0.98,
    "cv-library": 0.95, "glassdoor": 0.90, "observation": 0.90,
}

LOCATION_PENALTY = {"mismatch": 45.0, "caution": 10.0, "unknown": 5.0}
REQ_ADJUST = {"match": 10.0, "unknown": 0.0, "gap": -40.0}


def _days_since(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(tz=UTC) - dt).total_seconds() / 86400


def score_job(
    card: JobCard,
    query: str,
    min_salary: int | None = None,
    work_from_home: bool | None = None,
    location_status: str | None = None,
    requirements_status: str | None = None,
    posted_by: str | None = None,
) -> tuple[float, list[str]]:
    """Return (score 0..100, reasons)."""
    reasons: list[str] = []
    terms = query_terms(query)
    title_cov = term_coverage(terms, card.title)
    desc_cov = term_coverage(terms, card.description or "")
    score = title_cov * 38 + desc_cov * 18
    if title_cov >= 0.99:
        reasons.append("all query terms in title")
    elif title_cov >= 0.5:
        reasons.append(f"title match {title_cov:.0%}")

    # Freshness
    days = _days_since(card.posted_at)
    if days is not None:
        if days <= 3:
            score += 12
            reasons.append("posted <=3d ago")
        elif days <= 7:
            score += 9
            reasons.append("posted <=7d ago")
        elif days <= 14:
            score += 5
    else:
        score += 2

    # Salary (employer-stated vs aggregator estimate)
    is_est = card.extra.get("salary_source") == "aggregator_estimate"
    if card.salary_min:
        score += 3 if is_est else 7
        ann = annualise(card.salary_min, card.salary_period)
        if min_salary and ann and ann >= min_salary:
            score += 3 if is_est else 8
            reasons.append(
                f"estimated salary >= £{min_salary:,}" if is_est
                else f"salary >= £{min_salary:,}"
            )
        elif min_salary and ann and ann < min_salary * 0.8 and not is_est:
            score -= 12
            reasons.append(f"salary £{ann:,} below £{min_salary:,}")

    # Work mode preference
    if card.work_from_home or card.extra.get("work_mode") == "remote":
        score += 4

    # Eligibility & employer quality FIRST
    req_st = requirements_status or card.extra.get("requirements_status")
    if req_st in REQ_ADJUST:
        score += REQ_ADJUST[req_st]
        if req_st == "match":
            reasons.append("requirements matched")
        elif req_st == "gap":
            reasons.append("REQUIREMENTS GAP")

    pb = posted_by or card.extra.get("posted_by")
    if pb == "employer":
        score += 6
        if card.extra.get("posted_by_confidence") == "confirmed":
            score += 3
            reasons.append("confirmed direct employer")
    elif pb == "agency":
        score -= 18
        reasons.append("agency posting")

    score *= SOURCE_WEIGHT.get(card.source, 0.9)
    if work_from_home and card.work_from_home is False and card.extra.get("work_mode") != "remote":
        score -= 25
        reasons.append("not remote (remote requested)")
    if location_status in LOCATION_PENALTY:
        score -= LOCATION_PENALTY[location_status]
        if location_status == "mismatch":
            reasons.append("LOCATION MISMATCH — outside commute limit")
        elif location_status == "caution":
            reasons.append("confirm travel/relocation")
        elif location_status == "unknown":
            reasons.append("location/work_mode needs clarification")
    return round(max(0.0, min(100.0, score)), 1), reasons
