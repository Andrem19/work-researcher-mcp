"""Who posted this vacancy: recruitment agency or direct employer.

v0.3.0 distinguishes:
- ('agency', reason, 'confirmed')   — explicit agency signal
- ('employer', reason, 'confirmed') — direct employer explicitly matches poster
- ('employer', reason, 'unverified') — legacy compatibility default? NO:
  when there are NO agency signals AND no direct-employer confirmation, we
  return ('unknown', reason, 'unverified') so unverified listings are NOT
  silently assumed to be direct employers!
"""

from __future__ import annotations

import re

AGENCY_NAME_WORDS = (
    "recruitment", "recruiter", "recruiting", "staffing",
    "personnel", "resourcing", "search & selection", "search and selection",
    "employment agency", "staff solutions", "work solutions",
    "talent solutions", "talent acquisition", "talent partner",
    "talent group", "recruitment consultancy", "recruitment agency",
    "executive search", "headhunt", "jobs board",
    # Note: bare "consulting" / "consultancy" / "associates" are NOT markers —
    # engineering/geology consultancies (Arcadis, RSK, Groundtech Consulting,
    # IGE Consulting, Tetra Tech, AtkinsRéalis) are direct employers.
)

AGENCY_BRANDS = (
    "harnham", "experis", "hays", "adecco", "office angels",
    "staffline", "manpower", "randstad", "monarch", "matchtech",
    "computer futures", "progressive recruitment", "real it", "vanrath",
    "jonathan lee", "s_three", "sthree", "morgan law", "sanderson",
    "baxter clay", "acquity", "frank recruitment", "tenth revolution",
    "nicoll jackson", "penguin recruitment", "itol recruit", "itology",
    "nigel wright", "neo recruitment", "holt recruitment",
    "robert walters", "michael page", "page personnel", "badenoch",
    "outsource uk", "carrington west", "hudson shribman",
    "calibre search", "zenith people", "spectrum it",
    "workshop recruitment", "recruit select",
    "noir", "oscar", "zachary daniels", "nowskills", "back 2 work",
    "ernest gordon", "bridgewater resources", "halecroft",
    "njr", "apsley", "finlay jude",
    # Audit-verified agencies missed previously:
    "elevate technology group", "candour solutions",
    "talent acquisition partnership", "pws recruitment",
)

# Exact short-name agencies matched as whole words only (to avoid false hits).
_AGENCY_EXACT_RE = re.compile(
    r"(?:^|[\s,\-/])(pws|reed|outsource|g2|hays|noir|oscar)(?:$|[\s,\-/])",
    re.I,
)

AGENCY_DESCRIPTION_PHRASES = (
    "our client is seeking", "our client is looking", "our client is hiring",
    "on behalf of our client", "on behalf of a client", "on behalf of one of our",
    "recruiting on behalf", "acting on behalf of",
    "working with a ", "working with an ", "working in partnership with a",
    "partnered with a ", "partnered with an ",
    "our client, a ", "our client, an ", "our client based",
    "we are recruiting for a", "we are recruiting for an",
    "our prestigious client", "client of ours", "a leading client",
    "confidential client", "undisclosed client",
    "recruitment agency", "acting as an employment agency",
    "acting as an employment business",
)

# Domains/orgs that confirm a direct employer ATS posting.
DIRECT_EMPLOYER_HOSTS = (
    "careers.", "jobs.", "myworkdayjobs.com", "taleo.net", "selectminds.com",
    "successfactors.", "oraclecloud.com", "greenhouse.io", "lever.co",
    "smartrecruiters.com", "jobs.nhs.uk", "civilservicejobs.service.gov.uk",
    "icims.com", "workable.com", "breezy.hr", "applytojob.com",
)
_BOARD_HOSTS = (
    "indeed.com", "reed.co.uk", "totaljobs.com", "jobsite.co.uk",
    "adzuna.co.uk", "jooble.org", "cv-library.co.uk", "glassdoor.co.uk",
    "linkedin.com", "jobs.service.gov.uk",
)

# Well-known direct employer wording inside JD.
_DIRECT_DESC_RE = re.compile(
    r"\b(we are (?:an? )?(?:equal opportunity|proud to be)|join our team at|"
    r"working directly (?:for|with) us|this is a direct (?:hire|role)|"
    r"direct\s+employer|hiring\s+directly|our\s+own\s+team)\b",
    re.I,
)

# Consultancy/engineering-employer markers (never reject solely for "Consulting").
_ENG_EMPLOYER_RE = re.compile(
    r"\b(geotechnical|geo-?environmental|engineering|geology|geological|"
    r"environmental|civil|ground investigation|council|nhs|university|foundation trust)\b",
    re.I,
)


def classify_detailed(
    company: str | None,
    description: str | None,
    recruiter: str | None = None,
    url: str | None = None,
) -> tuple[str, str, str]:
    """Return (posted_by, reason, confidence).

    posted_by: 'agency' | 'employer' | 'unknown'
    confidence: 'confirmed' | 'unverified' | 'unknown'
    """
    company_l = (company or "").lower().strip()
    desc_l = (description or "").lower()
    url_l = (url or "").lower()

    if recruiter and company:
        recruiter_l = recruiter.lower().strip()
        if recruiter_l and recruiter_l != company_l:
            return "agency", f"posted by recruiter '{recruiter}'", "confirmed"

    for w in AGENCY_NAME_WORDS:
        if w in company_l:
            return "agency", f"'{w}' in poster name", "confirmed"
    for b in AGENCY_BRANDS:
        if b in company_l:
            return "agency", f"known agency brand '{b}'", "confirmed"
    if company_l and _AGENCY_EXACT_RE.search(company_l):
        tok = _AGENCY_EXACT_RE.search(company_l).group(1)
        # "Reed" is also a job board host; only flag when it's the company name.
        if tok.lower() == "reed" and "reed technology" not in company_l and "reed specialist" not in company_l and company_l != "reed":
            pass
        else:
            return "agency", f"known agency name '{tok}'", "confirmed"
    for p in AGENCY_DESCRIPTION_PHRASES:
        if p in desc_l:
            return "agency", f"description says '{p}'", "confirmed"

    if not company_l:
        return "unknown", "no company name on the card", "unknown"

    # Confirmed direct employer signals:
    is_board = any(b in url_l for b in _BOARD_HOSTS)
    if url_l and not is_board and any(h in url_l for h in DIRECT_EMPLOYER_HOSTS):
        return "employer", "posted on employer career portal/ATS", "confirmed"

    if _DIRECT_DESC_RE.search(desc_l) and not any(w in company_l for w in ("partners", "group")):
        return "employer", "direct-employer language in description", "confirmed"

    # Unverified when only a company name appeared on a board with no agency marker.
    return (
        "unknown",
        f"no agency signals for '{company}' (direct employer unverified — verify on employer site)",
        "unverified",
    )


def classify(
    company: str | None,
    description: str | None,
    recruiter: str | None = None,
    url: str | None = None,
) -> tuple[str, str | None]:
    """Backward-compatible wrapper returning (posted_by, reason)."""
    seller, reason, _conf = classify_detailed(company, description, recruiter, url)
    return seller, reason
