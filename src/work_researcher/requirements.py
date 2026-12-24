"""Hard-requirements matching: parse job descriptions for mandatory
qualifications/experience and check them against the candidate's CVs.

v0.3.0 fixes:
- Empty descriptions, cookie walls, or JDs with zero parsed requirements return
  status='unknown' (NEVER 'match').
- Broken/ambiguous fragments ('degree in a', 'degree in any', bare 'ACA' inside
  non-accounting words) are filtered out.
- Handles acceptable degree alternatives and keeps an evidence snippet for each
  extracted requirement.
- Distinguishes 'match' (requirements parsed and met), 'gap' (at least one hard
  requirement clearly unmet), and 'unknown' (insufficient JD text or no clear
  hard requirements parsed).
"""

from __future__ import annotations

import re

# --- cookie / stub detection -----------------------------------------------

COOKIE_STUB_RE = re.compile(
    r"(we use cookies|manage cookies|cookie preferences|accept all cookies|"
    r"enable javascript|please enable js|just a moment|access denied|"
    r"checking your browser|challenge validation)",
    re.I,
)


def is_stub_or_cookie_text(text: str | None) -> bool:
    """True when extracted page text is empty, tiny, or just a cookie/bot wall."""
    if not text:
        return True
    stripped = re.sub(r"\s+", " ", text).strip()
    if len(stripped) < 120:
        return True
    if len(stripped) < 400 and COOKIE_STUB_RE.search(stripped):
        return True
    return False


# --- requirement extraction ------------------------------------------------

REQ_SECTION_RE = re.compile(
    r"(?:essential(?:\s+criteria|\s+requirements|\s+skills)?|required|"
    r"must have|you will (?:need|have)|key requirements|"
    r"person specification|minimum requirements|what we(?:'re| are) looking for)"
    r"\s*:?\s*(?:\n|\s{2,})((?:.*\n?){0,35})",
    re.I,
)

DESIRABLE_SECTION_RE = re.compile(
    r"(?:desirable|preferred|nice to have|advantageous|beneficial|bonus)\s*:?\s*\n"
    r"((?:.*\n){0,15})",
    re.I,
)

# Stopwords that invalidate broken fragments like "degree in a", "degree in any"
_BAD_DEGREE_SUBJECTS = frozenset({
    "a", "an", "any", "the", "this", "that", "your", "relevant", "related",
    "or", "and", "to", "of", "in", "with", "good", "strong",
})

# Qualification patterns
QUAL_PATTERNS = [
    (re.compile(r"\b(AAT\s*(?:Level\s*)?[1-4])\b", re.I), "qualification"),
    # Accounting certs: require exact uppercase token to avoid matching substrings/names
    (re.compile(r"(?<![A-Za-z])(CIMA|ACCA|ACA|CFA|ATT|CIOT)(?![A-Za-z])"), "qualification"),
    (re.compile(
        r"\b(BSc|MSc|MEng|BEng|PhD)\b(?:[ \t]*\(?(?:Hons?|Honours)\)?)?(?:\s+in\s+[A-Za-z][A-Za-z0-9\s,&/()-]{2,65})?",
        re.I,
    ), "qualification"),
    (re.compile(r"\b(bachelor'?s|master'?s|degree)\s+(?:degree\s+)?in\s+([A-Za-z][A-Za-z0-9\s,&/-]{2,40})", re.I), "qualification"),
    (re.compile(r"\b(CGeol|FGS|MGS|CEng|IEng|CSci|CITB|CSCS)\b"), "qualification"),
    (re.compile(r"\b(full\s+(?:UK\s+)?driving\s+licen[cs]e|driving\s+licen[cs]e)\b", re.I), "licence"),
    (re.compile(r"\b(NVQ\s*(?:Level\s*)?[1-5])\b", re.I), "qualification"),
    (re.compile(r"\b(SC\s+clearance|DV\s+clearance|CTC\s+clearance|security\s+clearance|DBS\s+(?:check|certified))\b", re.I), "clearance"),
    (re.compile(r"\b(\d+)\+?\s*years?(?:'?s)?\s+(?:of\s+)?(?:relevant\s+|practical\s+|industry\s+|hands[- ]on\s+|proven\s+|post[- ]graduate\s+|UK\s+)?experience\s+(?:in|of|with)\s+([a-zA-Z0-9+#.,/\s]{3,45})", re.I), "experience"),
    (re.compile(r"\b(\d{1,2})\s*\+?\s*years?(?:'?s)?\s+(?:of\s+)?(?:relevant\s+|practical\s+|industry\s+|hands[- ]on\s+|proven\s+|post[- ]graduate\s+|UK\s+)?experience\b(?!\s+(?:in|of|with)\b)", re.I), "experience_years"),
    (re.compile(r"\bproven\s+experience\s+(?:in|of|with)\s+([a-zA-Z0-9+#.,/\s]{3,45})", re.I), "experience"),
    # Graduation-date / recent-grad eligibility gates
    (re.compile(r"\b(graduat(?:ed|ion)\s+(?:within|in)\s+(?:the\s+)?(?:last|past)\s+\w+\s+years?|within\s+\w+\s+years?\s+of\s+graduat\w+|recent\s+graduate|2:1\s+(?:or\s+above|classification|degree))\b", re.I), "eligibility"),
]

NEG_RE = re.compile(r"\b(?:no(?:t)?\s+(?:require|need)|without|optional|desirable|preferred|nice to have)\b", re.I)

_DESIRABLE_MARK_RE = re.compile(
    r"\b(?:desirable|desired|preferred|preferable|nice to have|advantageous|beneficial|"
    r"a plus|an advantage|bonus|not essential|isn't essential|is not essential|"
    r"not required|isn't required|is not required|not mandatory|not necessary|optional)\b",
    re.I,
)
_MANDATORY_MARK_RE = re.compile(
    r"\b(?:essential|required|requirement|requirements|must have|must|mandatory|minimum|"
    r"you\s+will\s+(?:need|have)|you'll\s+(?:need|have)|need\s+to\s+have|"
    r"looking\s+for|qualifications?|criteria|proven|demonstrable)\b",
    re.I,
)


def _nearest_distance(pattern: re.Pattern, text: str, start: int, end: int) -> int | None:
    best = None
    for m in pattern.finditer(text):
        # A mandatory word negated in the immediate prefix ("not mandatory",
        # "isn't essential") is not a positive mandatory signal.
        if pattern is _MANDATORY_MARK_RE:
            prefix = text[max(0, m.start() - 14):m.start()].lower()
            if re.search(r"(?:\bnot\s+|\bisn't\s+|\bis\s+not\s+|\baren't\s+|\bare\s+not\s+|\bno\s+)$", prefix):
                continue
        if m.end() <= start:
            dist = start - m.end()
        elif m.start() >= end:
            dist = m.start() - end
        else:
            dist = 0
        if best is None or dist < best:
            best = dist
    return best


def classify_clause(text: str | None, start: int, end: int, pad: int = 95) -> str:
    """Classify one requirement mention as desirable / mandatory / neutral.

    Uses the nearest explicit marker within the local clause/sentence window
    so "BSc essential; MSc preferred" or "experience is desirable but not
    mandatory" are not confused with mandatory requirements.
    """
    t = text or ""
    lo = max(0, start - pad)
    hi = min(len(t), end + pad)
    window = t[lo:hi]
    s0, s1 = start - lo, end - lo
    des_dist = _nearest_distance(_DESIRABLE_MARK_RE, window, s0, s1)
    mand_dist = _nearest_distance(_MANDATORY_MARK_RE, window, s0, s1)
    if des_dist is not None and (mand_dist is None or des_dist <= mand_dist + 3):
        return "desirable"
    if mand_dist is not None:
        return "mandatory"
    return "neutral"


_WORD_NUMS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
}
_CV_YEARS_RE = re.compile(
    r"\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty)"
    r"\s*\+?\s*(?:years?|yrs?)\b",
    re.I,
)


def cv_experience_years(cv_text: str | None) -> int | None:
    """Best-effort years of experience explicitly evidenced in the CV text."""
    if not cv_text:
        return None
    vals: list[int] = []
    for m in _CV_YEARS_RE.finditer(cv_text):
        token = m.group(1).lower()
        try:
            vals.append(int(token))
        except ValueError:
            if token in _WORD_NUMS:
                vals.append(_WORD_NUMS[token])
    return max(vals) if vals else None

# Acceptable stem/geology degree equivalence groups
_DEGREE_SYNONYMS = {
    "stem": ("bsc", "msc", "geology", "computer science", "engineering", "data", "mathematics", "science"),
    "science": ("bsc", "msc", "geology", "computer science", "engineering", "science"),
    "engineering": ("engineering", "geology", "geotech", "computer science", "software"),
    "geology": ("geology", "geoscience", "earth science", "geotechnical"),
    "geoscience": ("geology", "geoscience", "earth science"),
    "computing": ("computer science", "software", "computing", "data analytics", "it"),
    "computer": ("computer science", "computing", "software"),
    "data": ("data analytics", "data engineering", "data science", "computer science"),
}


def _degree_level_ok(key: str, cv: str) -> bool:
    """Check required degree level matches the candidate's degree level.

    A master's requirement must not be satisfied by a BSc simply because the
    subject matches; a combined "BSc or MSc" requirement accepts either.
    """
    levels: set[str] = set()
    for lvl in ("bsc", "msc", "beng", "meng", "phd"):
        if re.search(rf"(?<![a-z]){lvl}(?![a-z])", key):
            levels.add(lvl)
    if re.search(r"(?<![a-z])(?:bachelors?|bachelor['’]?s?)(?![a-z])", key):
        levels.add("bachelor")
    if re.search(r"(?<![a-z])(?:masters?|master['’]?s?)(?![a-z])", key):
        levels.add("master")
    if not levels:
        return True

    def has(pat: str) -> bool:
        return bool(re.search(rf"(?<![a-z])(?:(?:{pat})s?|(?:{pat})['’]s?)(?![a-z])", cv))

    for lvl in levels:
        if lvl == "bsc" and has(r"bsc|bachelor"):
            return True
        if lvl == "bachelor" and has(r"bsc|bachelor"):
            return True
        if lvl == "msc" and has(r"msc|master"):
            return True
        if lvl == "master" and has(r"msc|master"):
            return True
        if lvl == "beng" and has(r"beng|bsc|bachelor"):
            return True
        if lvl == "meng" and has(r"meng|msc|master"):
            return True
        if lvl == "phd" and has(r"phd|doctorate"):
            return True
    return False

# Accounting context guard: only treat ACA/ACCA/CIMA as accounting qualification
# when surrounded by accounting/finance/chartered context or standalone bullet.
_ACCOUNTING_CTX_RE = re.compile(
    r"\b(account(?:ant|ing|ancy)|chartered|finance|financial|audit|tax|part[\s-]qualified|qualified|icaew|member|studying towards)\b",
    re.I,
)


def _clean_snippet(text: str, start: int, end: int) -> str:
    lo = max(0, start - 35)
    hi = min(len(text), end + 55)
    return re.sub(r"\s+", " ", text[lo:hi]).strip()


def extract_requirements(description: str | None) -> dict:
    """Return {hard: [{type, value, evidence_snippet}], desirable: [...], experience_years: int|None, insufficient_text: bool}."""
    if is_stub_or_cookie_text(description):
        return {"hard": [], "desirable": [], "experience_years": None, "insufficient_text": True}

    text = description or ""
    essential_text = text
    desirable_text = ""
    m = REQ_SECTION_RE.search(text)
    if m:
        essential_text = m.group(1) or text
    m_des = DESIRABLE_SECTION_RE.search(text)
    if m_des:
        desirable_text = m_des.group(1) or ""
        if desirable_text:
            essential_text = essential_text.replace(desirable_text, "")

    hard: list[dict] = []
    desirable: list[dict] = []
    seen_hard: set[str] = set()
    exp_years: int | None = None

    for pattern, rtype in QUAL_PATTERNS:
        for match in pattern.finditer(essential_text):
            ctx = essential_text[max(0, match.start() - 40):match.end() + 45]
            clause = classify_clause(essential_text, match.start(), match.end())
            value = re.sub(r"\s+", " ", match.group(0)).strip(" .;,:")
            if rtype in ("experience", "experience_years"):
                band_ctx = essential_text[max(0, match.start() - 60):match.end() + 60].lower()
                if (re.search(r"\b0\s*(?:-|\u2013|to)\s*\d{1,2}\s*years?\b", band_ctx)
                        or re.search(r"\b(?:graduate\s+to|up\s+to|no\s+more\s+than|less\s+than|under)\b[^.]{0,30}\byears?\b", band_ctx)):
                    continue
            if clause == "desirable":
                desirable.append({
                    "type": rtype,
                    "value": value,
                    "evidence_snippet": _clean_snippet(essential_text, match.start(), match.end()),
                })
                continue
            if NEG_RE.search(ctx) and clause != "mandatory":
                continue
            if rtype == "qualification":
                # Drop broken fragments like "degree in a", "degree in any"
                low_val = value.lower()
                if "degree in " in low_val:
                    subj = low_val.split("degree in ", 1)[1].strip().split()[0]
                    if subj in _BAD_DEGREE_SUBJECTS or len(subj) < 3:
                        continue
                # Guard ACA/ACCA/CIMA/CFA against non-accounting false positives
                if value in ("ACA", "ACCA", "CIMA", "CFA", "ATT", "CIOT"):
                    if not _ACCOUNTING_CTX_RE.search(ctx):
                        continue
                if value in ("SC clearance", "DV clearance", "CTC clearance"):
                    pass
            if rtype == "experience":
                years = int(match.group(1)) if match.lastindex and match.group(1).isdigit() else None
                if years is not None and (exp_years is None or years > exp_years):
                    exp_years = years
            key = f"{rtype}:{value.lower()}"
            if key in seen_hard:
                continue
            seen_hard.add(key)
            hard.append({
                "type": rtype,
                "value": value,
                "evidence_snippet": _clean_snippet(essential_text, match.start(), match.end()),
                "clause": clause,
            })
        if desirable_text:
            for match in pattern.finditer(desirable_text):
                value = re.sub(r"\s+", " ", match.group(0)).strip(" .;,:")
                desirable.append({
                    "type": rtype,
                    "value": value,
                    "evidence_snippet": _clean_snippet(desirable_text, match.start(), match.end()),
                })

    return {
        "hard": hard,
        "desirable": desirable,
        "experience_years": exp_years,
        "insufficient_text": False,
    }


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9+#. ]", " ", (text or "").lower()).strip()


def match_requirements(reqs: dict, cv_text: str | None) -> dict:
    """Check hard requirements against CV text.

    Returns {status: match|gap|unknown, unmet: [...], met: [...],
             uncertain: [...], experience_gap: int|None}.
    """
    if reqs.get("insufficient_text"):
        return {"status": "unknown", "unmet": [], "met": [], "uncertain": [], "experience_gap": None}
    hard = reqs.get("hard") or []
    if not hard:
        # No hard requirements parsed — do NOT claim 'match' blindly!
        return {"status": "unknown", "unmet": [], "met": [], "uncertain": [], "experience_gap": reqs.get("experience_years")}
    if not cv_text or not _norm(cv_text):
        return {"status": "unknown", "unmet": [], "met": [], "uncertain": hard, "experience_gap": reqs.get("experience_years")}

    cv = _norm(cv_text)
    unmet: list[dict] = []
    met: list[dict] = []
    uncertain: list[dict] = []

    for req in hard:
        value = _norm(req["value"])
        rtype = req["type"]
        if rtype == "experience_years":
            m_years = re.search(r"\b(\d{1,2})\b", value)
            req_years = int(m_years.group(1)) if m_years else None
            cand_years = cv_experience_years(cv_text)
            if req_years is None or cand_years is None:
                uncertain.append(req)
            elif cand_years >= req_years:
                met.append(req)
            else:
                unmet.append(req)
        elif rtype == "experience":
            m_req = re.search(r"\b(\d{1,2})\b", req.get("value") or "")
            req_years = int(m_req.group(1)) if m_req else None
            cand_years = cv_experience_years(cv_text)
            domain = re.sub(r"^\s*\d+\+?\s*years?(?:'?s)?\s+(?:of\s+)?(?:relevant\s+|practical\s+|industry\s+|hands[- ]on\s+|proven\s+|post[- ]graduate\s+|UK\s+)?experience\s*(?:in|of|with)?\s*", "", value).strip()
            domain = re.sub(r"^proven\s+experience\s*(?:in|of|with)\s*", "", domain).strip()
            domain_tokens = [t for t in domain.split() if len(t) >= 3 and t not in ("and", "the", "for", "with")]
            domain_ok = bool(domain_tokens and any(t in cv for t in domain_tokens))
            domain_missing = bool(domain_tokens and all(t not in cv for t in domain_tokens[:3]))
            if domain_missing:
                unmet.append(req)
            elif req_years is not None and cand_years is not None and cand_years < req_years:
                unmet.append(req)
            elif domain_ok and (req_years is None or cand_years is None or cand_years >= req_years):
                if req_years is not None and cand_years is None:
                    uncertain.append(req)
                else:
                    met.append(req)
            else:
                uncertain.append(req)
        elif rtype == "licence":
            if "driving licence" in value or "driving license" in value:
                if any(k in cv for k in ("driving licence", "driving license", "full uk driving", "clean driving", "uk driving")):
                    met.append(req)
                else:
                    uncertain.append(req)
            else:
                uncertain.append(req)
        elif rtype == "clearance":
            if "dbs" in value and "dbs" in cv:
                met.append(req)
            else:
                # Clearances are often obtainable or need user confirmation.
                uncertain.append(req)
        elif rtype == "eligibility":
            # Recent graduate / 2:1 classification gates MUST be surfaced for review.
            uncertain.append(req)
        elif rtype == "qualification":
            key = value.replace("level", "").strip().lower()
            deg_levels = ("bsc", "msc", "beng", "meng", "phd", "bachelor", "master", "degree")
            if any(re.search(rf"(?<![a-z]){lvl}(?![a-z])", key) for lvl in deg_levels):
                m_in = re.search(r"\b(?:in|of)\s+(.+)$", key)
                subject = m_in.group(1).strip() if m_in else ""
                if subject:
                    matched_deg = False
                    if _degree_level_ok(key, cv):
                        # Prefer specific subject groups over broad buckets ("science"
                        # must not turn "computer science" into a geology match).
                        generic_groups = {"stem", "science", "engineering", "data"}
                        matched_groups = [
                            (g, syns) for g, syns in _DEGREE_SYNONYMS.items()
                            if re.search(rf"(?<![a-z]){re.escape(g)}(?![a-z])", subject)
                        ]
                        specific_groups = [(g, syns) for g, syns in matched_groups if g not in generic_groups]
                        groups_to_use = specific_groups or matched_groups
                        for _group_key, syns in groups_to_use:
                            for syn in syns:
                                if len(syn) <= 3:
                                    if re.search(rf"(?<![a-z0-9]){re.escape(syn)}(?![a-z0-9])", cv):
                                        matched_deg = True
                                        break
                                elif re.search(rf"(?<![a-z0-9]){re.escape(syn)}(?![a-z0-9])", cv):
                                    matched_deg = True
                                    break
                            if matched_deg:
                                break
                        if not matched_deg:
                            toks = [
                                t for t in re.findall(r"[a-z0-9]+", subject)
                                if len(t) >= 4 and t not in (
                                    "equivalent", "related", "relevant", "degree", "discipline",
                                    "subject", "field", "other", "similar", "hons", "honours",
                                    "science", "sciences", "studies", "with", "from",
                                )
                            ]
                            if toks and any(
                                re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", cv)
                                for t in toks
                            ):
                                matched_deg = True
                    if matched_deg:
                        met.append(req)
                    else:
                        ctx = (req.get("evidence_snippet") or "").lower()
                        if (req.get("clause") == "mandatory"
                                or re.search(r"\b(essential|required|requirement|requirements|must have|mandatory|minimum|qualification|criteria)\b", ctx)):
                            unmet.append(req)
                        else:
                            uncertain.append(req)
                else:
                    key_levels = [lvl for lvl in deg_levels if re.search(rf"(?<![a-z]){lvl}(?![a-z])", key)]
                    matched_deg = _degree_level_ok(key, cv)
                    if matched_deg and not any(
                        lvl in key_levels for lvl in ("bsc", "msc", "beng", "meng", "phd", "bachelor", "master")
                    ):
                        matched_deg = bool(re.search(
                            r"(?<![a-z])(bsc|msc|beng|meng|phd|bachelor|master|degree)(?![a-z])", cv
                        ))
                    if matched_deg:
                        met.append(req)
                    else:
                        uncertain.append(req)
            else:
                qual_token = key.split()[0] if key else value
                if qual_token and len(qual_token) >= 2:
                    if re.search(rf"(?<![a-z0-9]){re.escape(qual_token)}(?![a-z0-9])", cv) or value in cv:
                        met.append(req)
                    else:
                        unmet.append(req)
                else:
                    uncertain.append(req)
        else:
            uncertain.append(req)

    if unmet:
        status = "gap"
    elif met and not uncertain:
        status = "match"
    else:
        status = "unknown"

    return {
        "status": status,
        "unmet": unmet,
        "met": met,
        "uncertain": uncertain,
        "experience_gap": reqs.get("experience_years"),
    }
