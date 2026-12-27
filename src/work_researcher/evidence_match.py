"""Evidence-based Candidate Match engine (v0.5.4).

Hybrid design: the calling agent (DeepSeek) performs semantic requirement
extraction/matching and submits a structured Requirement Evidence Matrix;
MCP validates every quote against the chosen CV / confirmed profile and the
job description, reconciles it with a deterministic completeness extractor,
and computes Candidate Match, confidence, thresholds and caching itself.
The model never chooses the final percentage.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from . import selection as sel_mod

ENGINE_VERSION = "evidence-match-v0.5.14-r7"
PROFILE_PARSER_VERSION = "1"

STATUSES = (
    "VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH",
    "LEARNABLE_GAP", "CONFIRMED_GAP", "UNKNOWN", "HARD_BLOCK",
)
# v0.5.14 calibrated coverage shares. The single numeric source is selection.py.
MULTIPLIERS = {
    "VERIFIED_MATCH": sel_mod.CM_COVERAGE_CREDITS["VERIFIED_MATCH"],
    "TRANSFERABLE_MATCH": sel_mod.CM_COVERAGE_CREDITS["TRANSFERABLE_MATCH"],
    "PARTIAL_MATCH": sel_mod.CM_COVERAGE_CREDITS["PARTIAL_MATCH"],
    "LEARNABLE_GAP": sel_mod.CM_COVERAGE_CREDITS["LEARNABLE_GAP"],
    "CONFIRMED_GAP": sel_mod.CM_COVERAGE_CREDITS["CONFIRMED_GAP"],
    "UNKNOWN": sel_mod.CM_COVERAGE_CREDITS["UNKNOWN"],
    "HARD_BLOCK": sel_mod.CM_COVERAGE_CREDITS["HARD_BLOCK"],
}
CATEGORY_LABEL = {
    "A": "critical", "B": "core", "C": "supporting", "D": "desirable",
}
WEIGHTS = dict(sel_mod.CM_CATEGORY_WEIGHTS)
_CATEGORY_ALIASES = {
    "a": "A", "critical": "A", "eligibility": "A", "must": "A",
    "b": "B", "core": "B", "substantive": "B", "substantial": "B", "essential": "B",
    "c": "C", "supporting": "C", "support": "C", "secondary": "C",
    "d": "D", "desirable": "D", "preferred": "D", "nice_to_have": "D", "bonus": "D",
}
_STATUS_ALIASES = {
    "verified": "VERIFIED_MATCH", "match": "VERIFIED_MATCH", "verified_match": "VERIFIED_MATCH",
    "transferable": "TRANSFERABLE_MATCH", "transferable_match": "TRANSFERABLE_MATCH",
    "partial": "PARTIAL_MATCH", "partial_match": "PARTIAL_MATCH",
    "learnable": "LEARNABLE_GAP", "learnable_gap": "LEARNABLE_GAP",
    "gap": "CONFIRMED_GAP", "confirmed_gap": "CONFIRMED_GAP", "missing": "CONFIRMED_GAP",
    "unknown": "UNKNOWN",
    "hard_block": "HARD_BLOCK", "hardblock": "HARD_BLOCK", "blocked": "HARD_BLOCK",
}

# ---------------------------------------------------------------------------
# text normalization & quote validation
# ---------------------------------------------------------------------------

_TRANS = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
    "\u2014": "-", "\u2015": "-", "\u00a0": " ",
})


def norm_text(text: str | None) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).translate(_TRANS)
    return re.sub(r"\s+", " ", s).strip()


def norm_key(text: str | None) -> str:
    s = norm_text(text).casefold()
    return re.sub(r"[^a-z0-9+#.]+", " ", s).strip()


def _strip_quote_edges(text: str) -> str:
    return norm_text(text).strip(" .,;:•-–—|\"'")


def quote_in(quote: str | None, source: str | None) -> bool:
    """True when quote is a real (whitespace/case-normalised) substring of source."""
    q = _strip_quote_edges(quote or "").casefold()
    src = norm_text(source or "").casefold()
    if len(q) < 3 or not src:
        return False
    return q in src


def _sha(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# skills / concepts
# ---------------------------------------------------------------------------

SKILL_DEFS: list[tuple[str, str]] = [
    ("Python", r"\bpython\b"),
    ("pandas", r"\bpandas\b"),
    ("SQL", r"\bsql\b"),
    ("PostgreSQL", r"\bpostgres(?:ql)?\b"),
    ("MySQL", r"\bmysql\b"),
    ("SQL Server", r"\bsql\s+server\b"),
    ("Oracle", r"\boracle\b"),
    ("MongoDB", r"\bmongodb\b"),
    ("JavaScript", r"\bjavascript\b|\bjs\b"),
    ("TypeScript", r"\btypescript\b"),
    ("Node.js", r"\bnode(?:\.js|js)\b"),
    ("Java", r"\bjava\b(?!script)"),
    ("C#", r"\bc#\b"),
    (".NET", r"\.net\b|\bdotnet\b"),
    ("F#", r"\bf#\b"),
    ("C++", r"\bc\+\+\b"),
    ("React", r"\breact(?:\.js)?\b"),
    ("Angular", r"\bangular\b"),
    ("Vue", r"\bvue(?:\.js)?\b"),
    ("AWS", r"\baws\b|amazon\s+web\s+services"),
    ("Azure", r"\bazure\b"),
    ("GCP", r"\bgcp\b|google\s+cloud"),
    ("AWS Bedrock", r"\bbedrock\b"),
    ("Docker", r"\bdocker\b|containers?\b"),
    ("Kubernetes", r"\bkubernetes\b|\bk8s\b"),
    ("Terraform", r"\bterraform\b"),
    ("Ansible", r"\bansible\b"),
    ("Helm", r"\bhelm\b"),
    ("Argo", r"\bargo\b"),
    ("Git", r"\bgit\b|\bversion\s+control\b"),
    ("Power BI", r"\bpower\s*bi\b"),
    ("Azure Synapse", r"\bsynapse\b"),
    ("Databricks", r"\bdatabricks\b"),
    ("Microsoft Fabric", r"\bmicrosoft\s+fabric\b"),
    ("Infrastructure as Code", r"\binfrastructure\s+as\s+code\b|\biac\b"),
    ("relational databases", r"\brelational\s+databases?\b"),
    ("data engineering", r"\bdata\s+engineering\b"),
    ("SharePoint", r"\bsharepoint\b"),
    ("MS Office", r"\bms\s+office\b|\bmicrosoft\s+office\b"),
    ("oil & gas", r"\boil\s*&\s*gas\b|\boil\s+and\s+gas\b"),
    ("CI/CD", r"\bci\s*/\s*cd\b|continuous\s+(?:integration|delivery|deployment)"),
    ("REST APIs", r"\brest(?:ful)?\s+apis?\b"),
    ("APIs", r"\bapis?\b"),
    ("GraphQL", r"\bgraphql\b"),
    ("webhooks", r"\bwebhooks?\b"),
    ("data pipelines", r"\bdata\s+(?:pipelines?|workflows?)\b|\betl\b"),
    ("data validation", r"\bdata\s+validation\b|\bvalidat(?:e|ion)\b"),
    ("data modelling", r"\b(?:relational|data)\s+model(?:l)?ing\b"),
    ("time-series", r"\btime[-\s]series\b"),
    ("Excel", r"\bexcel\b"),
    ("Linux", r"\blinux\b"),
    ("AI/LLM", r"\bllms?\b|\bai\b|agentic\s+ai|ai[-\s]assisted"),
    ("RAG", r"\brag\b|retrieval[-\s]augmented"),
    ("vector databases", r"\bvector\s+databases?\b"),
    ("prompt engineering", r"\bprompt\s+engineering\b"),
    ("agents/tool orchestration", r"\bagents?\b|\btool\s+orchestration\b|\bmcp\b"),
    ("Spark", r"\bspark\b"),
    ("Databricks", r"\bdatabricks\b"),
    ("Snowflake", r"\bsnowflake\b"),
    ("Kafka", r"\bkafka\b"),
    ("Airflow", r"\bairflow\b"),
    ("dbt", r"\bdbt\b"),
    ("machine learning", r"\bmachine\s+learning\b"),
    ("data analytics", r"\bdata\s+analytics?\b|\bdata\s+analysis\b"),
    ("geospatial/GIS", r"\bgeospatial\b|\bgis\b|\bqgis\b|\barcgis\b"),
    ("automation", r"\bautomation\b|\bautomate\b"),
    ("automated testing", r"\bautomated\s+tests?\b|\btesting\s+automation\b|\bsoftware\s+testing\b|\bbasic\s+testing\b|\bunit\s+tests?\b|\btest\s+automation\b"),
    ("code review", r"\bcode\s+reviews?\b"),
    ("secure coding", r"\bsecure\s+coding\b"),
    ("technical documentation", r"\bdocumentation\b|\brunbooks?\b"),
    ("production code", r"\bproduction\s+code\b|\bproduction\s+systems?\b"),
    ("mentoring", r"\bmentor(?:ing|ed)?\b"),
    ("leadership", r"\bleadership\b|\btechnical\s+ownership\b"),
    ("project management", r"\bproject\s+management\b"),
    ("communication", r"\bcommunication\s+skills?\b|\bexplain\s+technical\b"),
    ("problem solving", r"\bproblem[-\s]solving\b|\banalytical\b"),
    ("customer-facing", r"\bcustomer[-\s]facing\b|\bcustomer\s+discovery\b|\btechnical\s+consulting\b|\bsolutions\s+engineering\b"),
    ("collaboration", r"\bcollaborat(?:e|ion)\b|\bteamwork\b|\bwork\s+across\s+teams\b"),
    ("ownership", r"\bownership\b|\bproactive\b|\bcurious\b|\bmotivated\b"),
    ("willingness to learn", r"\bwillingness\s+to\s+learn\b|\bwilling\s+to\s+learn\b|\bopenness\s+to\s+feedback\b|\bcoachability\b"),
    ("cloud concepts", r"\bcloud\s+concepts?\b|\bcloud\s+(?:platforms?|services?|architectures?|infrastructure|technologies)\b"),
    ("DevOps", r"\bdevops\b"),
    ("IoT/energy", r"\biot\b|\benergy\s+systems?\b|\breal[-\s]time\s+data\b"),
    ("soil sampling/logging", r"\bsoil\s+(?:sampling|logging|identification|description|properties)\b|\bsoil\s+and\s+rock\s+logging\b|\bgroundwater\b|\bperturb(?:ed|ation)\b|\bsampling\b"),
    ("ground investigation", r"\bground\s+investigation\b|\bgeotechnical\b|\bsite\s+investigation\b|\btrial\s+pits?\b|\bboreholes?\b|\bdrilling\b"),
    ("geotechnical testing", r"\bgeotechnical\s+(?:testing|laboratory|lab)\b|\bpile\s+load\s+testing\b|\bsoil\s+resistivity\b|\bfield\s+instrumentation\b|\bin[-\s]situ\s+testing\b|\blaboratory\s+testing\b"),
    ("CPT", r"\bcpt\b|\bcone\s+penetration\b"),
    ("offshore operations", r"\boffshore\b|\bseabed\b|\bmarine\b|\bsurvey\s+vessels?\b"),
    ("HSE", r"\bhse\b|\bhealth\s+and\s+safety\b|\bsite\s+safety\b"),
    ("technical reporting", r"\btechnical\s+reports?\b|\bfactual\s+(?:geotechnical\s+)?(?:field\s+)?reports?\b|\breports?\b|\bdocumentation\b"),
    ("site leadership", r"\bsite\s+leadership\b|\bsupervis(?:e|ing|ion)\b|\bsite\s+coordination\b|\blead\s+daily\b|\bteam\s+supervision\b|\bmentor\b"),
]
_SKILL_PATTERNS = [(name, re.compile(pat, re.I)) for name, pat in SKILL_DEFS]

# Tables for evidence matching
_SKILL_ALIASES = {
    "C#": ["C#", "C#/.NET", ".NET", "dotnet"],
    ".NET": [".NET", "C#"],
    "AWS": ["AWS", "Amazon Web Services", "EC2", "S3", "CloudWatch", "Lambda", "DynamoDB"],
    "Azure": ["Azure"],
    "GCP": ["GCP", "Google Cloud"],
    "JavaScript": ["JavaScript", "Node.js", "TypeScript"],
    "Node.js": ["Node.js", "JavaScript"],
    "TypeScript": ["TypeScript", "JavaScript"],
    "AI/LLM": ["LLM", "AI", "AI-assisted", "agentic AI", "model environments", "Bedrock"],
    "agents/tool orchestration": ["MCP", "tool orchestration", "agent/task pipelines", "agents", "agentic"],
    "RAG": ["RAG", "retrieval"],
    "cloud concepts": ["AWS", "Azure", "GCP", "cloud", "EC2", "S3", "Azure (basic deployments)"],
    "data pipelines": ["data pipelines", "pipelines", "ETL", "data workflows", "data collection", "transformation", "time-series"],
    "automation": ["automation", "CI/CD", "workflows"],
    "automated testing": ["automated testing", "testing automation", "unit tests", "tests", "CI/CD", "testing"],
    "technical documentation": ["documentation", "technical reports", "reports", "records"],
    "soil sampling/logging": ["soil", "rock", "sampling", "logging", "groundwater", "lithological", "samples", "core"],
    "ground investigation": ["ground investigation", "geotechnical", "site investigation", "borehole", "trial pit", "drilling", "pile"],
    "geotechnical testing": ["pile load testing", "soil resistivity", "field instrumentation", "geotechnical laboratory", "laboratory", "in-situ", "testing"],
    "CPT": ["CPT", "cone penetration"],
    "offshore operations": ["offshore", "seabed", "marine", "vessel", "survey"],
    "HSE": ["HSE", "health, safety", "site safety", "safety"],
    "technical reporting": ["technical reports", "factual", "reports", "documentation", "records", "QA/QC"],
    "site leadership": ["Lead daily", "supervising", "coordination", "supervision", "managed", "lead"],
    "leadership": ["Lead daily", "supervising", "site lead", "technical ownership", "managed", "lead"],
    "mentoring": ["mentor", "supervising", "training"],
    "customer-facing": ["client", "site management", "collaboration", "stakeholders", "consulting"],
    "collaboration": ["collaboration", "coordinate", "coordinating", "work closely", "supporting collaboration"],
    "communication": ["technical reports", "documentation", "collaboration", "communicat"],
    "willingness to learn": ["willing to undertake", "currently pursuing", "specialising", "student", "training as required"],
    "ownership": ["Independent Projects", "self", "lead", "managed", "built"],
    "problem solving": ["investigated", "troubleshooting", "tracing issues", "analyse", "analysis", "validation"],
    "DevOps": ["Docker", "CI/CD", "Kubernetes", "Linux", "automation"],
    "IoT/energy": ["IoT", "energy systems", "real-time data", "real-time"],
    "MS Office": ["MS Office", "Microsoft Office", "Excel", "Word", "PowerPoint"],
    "relational databases": ["relational data models", "relational database", "SQL", "PostgreSQL", "SQL Server"],
    "data engineering": ["data engineering", "data pipelines", "data workflows", "data collection", "transformation"],
    "Infrastructure as Code": ["Terraform", "Ansible", "IaC", "Docker", "CI/CD"],
    "SharePoint": ["SharePoint"],
    "Power BI": ["Power BI"],
}

_SOFT_CONCEPTS = {
    "communication": r"communicat|technical\s+concepts|stakeholder",
    "collaboration": r"collaborat|teamwork|work\s+across|work\s+closely",
    "problem solving": r"problem[-\s]solving|analytical|troubleshoot|investigat",
    "ownership": r"ownership|proactive|curious|motivated|initiative",
    "mentoring": r"mentor|coach|supervis",
    "leadership": r"leadership|lead\b|ownership\s+of",
    "customer-facing": r"customer|client|stakeholder|consult",
    "communication skills": r"communicat",
    "attention to detail": r"attention\s+to\s+detail|accurate\s+records|data\s+quality|QA/QC",
    "willingness to learn": r"willingness\s+to\s+learn|willing\s+to\s+learn|willing\s+to\s+undertake|open\s+to\s+feedback|coachability",
}


def _skill_names_in(text: str) -> list[tuple[str, int, int]]:
    low = norm_text(text)
    found: list[tuple[str, int, int]] = []
    for name, pat in _SKILL_PATTERNS:
        for m in pat.finditer(low):
            found.append((name, m.start(), m.end()))
    found.sort(key=lambda x: (x[1], -(x[2] - x[1])))
    out: list[tuple[str, int, int]] = []
    occupied: list[tuple[int, int]] = []
    for name, s, e in found:
        if any(not (e <= os or s >= oe) for os, oe in occupied):
            continue
        out.append((name, s, e))
        occupied.append((s, e))
    return out


# ---------------------------------------------------------------------------
# competence profile
# ---------------------------------------------------------------------------

_LANG_NAMES = (
    "English", "Polish", "Russian", "Ukrainian", "German", "French", "Spanish",
    "Italian", "Swedish", "Danish", "Norwegian", "Dutch", "Portuguese", "Arabic",
    "Mandarin", "Chinese",
)
_LANG_RE = re.compile(r"\b(" + "|".join(_LANG_NAMES) + r")\b", re.I)

_MONTH_NUM = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_EXP_HEADER_RE = re.compile(
    r"(?P<start>(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+)?(?:19|20)\d{2})"
    r"\s*[–—-]\s*"
    r"(?P<end>Present|NOW|Current|(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+)?(?:19|20)\d{2})"
    r"\s+(?P<kind>EXPERIENCE|EDUCATION)\s*\|\s*(?P<title>[^|]{2,130}?)\s*\|\s*",
    re.I,
)


def _month_index(token: str, *, is_end: bool = False) -> float:
    t = norm_text(token).lower().strip(" .")
    if t in ("present", "now", "current"):
        now = datetime.now(tz=UTC)
        return now.year * 12 + (now.month - 1)
    m = re.match(r"([a-z]+)\.?\s+((?:19|20)\d{2})$", t)
    if m:
        month = _MONTH_NUM.get(m.group(1), 1)
        return int(m.group(2)) * 12 + (month - 1)
    y = re.search(r"((?:19|20)\d{2})", t)
    return int(y.group(1)) * 12 if y else 0.0


def _parse_date_range(start: str, end: str) -> tuple[float | None, float | None, float | None]:
    """Return (start_year, end_year, duration_years)."""
    s = _month_index(start, is_end=False)
    e = _month_index(end, is_end=True)
    if not s or not e or e < s:
        return None, None, None
    return s / 12.0, e / 12.0, round((e - s) / 12.0, 2)


def _domain_of(title: str, company: str, bullets: str = "") -> str:
    t = f"{title} {company}".lower()
    geo_title = bool(re.search(r"geolog|geotechnical|geological|ground\s+investigation|site\s+lead|drilling|geophysics", t))
    data_title = bool(re.search(r"\bdata\b|software|developer|backend|programming|analytics", t))
    if geo_title and data_title:
        return "data_engineering_geoscience"
    if geo_title:
        return "engineering_geology"
    if data_title:
        return "data_engineering"
    b = (bullets or "").lower()
    if re.search(r"geolog|geotechnical|borehole|trial\s+pit|soil\s+(?:sampling|logging)|drilling", b):
        return "engineering_geology"
    if re.search(r"\bdata\b|software|python|sql|api|backend|analytics", b):
        return "data_engineering"
    return "other"


def _evidence_type(title: str, company: str) -> str:
    t = f"{title} {company}".lower()
    if "freelance" in t or "independent project" in t or "self-employed" in t:
        return "independent_or_freelance"
    if "intern" in t:
        return "internship"
    if re.search(r"university|college|phd|postdoc|research\s+(?:assistant|fellow|associate)", t):
        return "academic_research"
    return "commercial_experience"


def _degree_level(text: str) -> str | None:
    low = text.lower()
    if re.search(r"\bphd\b|\bdoctorate\b", low):
        return "doctorate"
    if re.search(r"\bmsc\b|\bmeng\b|\bmaster'?s?\b|\bms\b|\bma\b|\bmba\b", low):
        return "master"
    if re.search(r"\bbsc\b|\bbeng\b|\bbachelor'?s?\b|\bba\b", low):
        return "bachelor"
    return None


def _degree_subject_from_text(text: str) -> str:
    t = norm_text(text)
    m = re.search(r"\b(?:BSc|MSc|MEng|BEng|BA|MA|PhD|Bachelor'?s?|Master'?s?)\b(?:\s*\(Hons?\))?\s*(?:in\s+)?([^|–—\n]{2,90})", t, re.I)
    if not m:
        return ""
    subj = m.group(1)
    subj = re.split(r"\s+(?:at|@)\s+|\s*\|\s*|\s+[–—-]\s+", subj)[0]
    return subj.strip(" .,;:-")


def _clean_degree_subject(raw: str) -> str:
    s = norm_text(raw)
    s = re.split(
        r"\s*(?:\||–|—| - |\bat\b|\bstudent\b|\bwith\s+hands|\bfrom\b|·|\()",
        s, maxsplit=1, flags=re.I,
    )[0]
    s = re.sub(r"^(?:in|of)\s+", "", s, flags=re.I).strip(" .,;:-")
    s = re.split(r"\b(?:Abertay|Taras|University|College)\b", s)[0].strip(" .,;:-")
    return s


def _degree_sentence_after(text: str, end: int) -> str:
    tail = text[end:end + 260]
    m = re.search(r"\.\s*(?=[A-Z0-9])|\.$", tail)
    return tail[:m.start()] if m else tail


def _parse_degrees(cv_text: str, source: str) -> list[dict[str, Any]]:
    text = norm_text(cv_text)
    records: dict[tuple[str, str], dict[str, Any]] = {}
    for m in re.finditer(r"\b(BSc|MSc|MEng|BEng|BA|MA|MBA|PhD|Bachelor'?s?|Master'?s?)\b", text, re.I):
        token = m.group(1)
        level = _degree_level(token)
        if not level:
            continue
        tail = _degree_sentence_after(text, m.end())
        raw_subject = re.split(
            r"\s*(?:\||–|—| - |\bat\b|\bstudent\b|\bwith\s+hands|\bfrom\b|·|\(|\.(?:\s|$))",
            tail, maxsplit=1, flags=re.I,
        )[0]
        raw_subject = re.split(r"\b(?:Abertay|Taras|University|College)\b", raw_subject)[0]
        raw_subject = raw_subject.strip(" .,;:-")
        raw_subject = re.sub(r"^(?:in|of)\s+", "", raw_subject, flags=re.I).strip(" .,;:-")
        if not (2 <= len(raw_subject) <= 95):
            continue
        if not re.match(r"[A-Za-z]", raw_subject):
            continue
        if raw_subject.lower().split()[0] in ("or", "and", "with", "the", "a", "an", "to", "at"):
            continue
        before = text[max(0, m.start() - 90):m.start()]
        ctx = before + " " + token + " " + tail
        in_progress = bool(re.search(
            r"\b(?:in\s+progress|currently\s+pursuing|currently\s+studying)\b", tail, re.I
        ))
        if re.search(r"\b(?:in\s+progress|currently\s+pursuing)\b", before, re.I) and " msc " in f" {ctx.lower()} ":
            in_progress = True
        if re.search(r"\bstudent\b", tail[:120], re.I) and level == "master" and "postgraduate" in before.lower():
            in_progress = True
        if re.search(
            r"(?:19|20)\d{2}\s*[-–]\s*(?:Present|NOW|Current)\s*(?:EDUCATION\s*\|\s*)?(?:\|\s*)?$",
            before, re.I,
        ):
            in_progress = True
        inst_m = re.search(
            r"(Abertay\s+University|Taras\s+Shevchenko[^.|·\n,]{0,70}|[A-Z][A-Za-z]+\s+University)",
            tail, re.I,
        )
        institution = inst_m.group(1).strip(" .,;:-") if inst_m else None
        year_m = re.search(r"\b((?:19|20)\d{2})\b", before[-45:])
        if not year_m:
            year_m = re.search(r"\b((?:19|20)\d{2})\b", tail[:90])
        year = int(year_m.group(1)) if year_m else None
        q_end = m.end() + min(len(tail), 135)
        quote = text[m.start():q_end].strip(" .,;:-")
        for sep in (" | ", " – ", " - "):
            if sep in quote:
                sealed = quote.split(sep)[0].strip(" .,;:-")
                if len(sealed) >= 6:
                    quote = sealed
                    break
        if not quote_in(quote, cv_text):
            quote = norm_text(m.group(0))
        key = (level, norm_key(raw_subject)[:60] or token.lower())
        in_progress = bool(in_progress)
        rec = records.get(key)
        new_rec = {
            "id": "",
            "level": level,
            "subject": raw_subject,
            "label": f"{token} {raw_subject}".strip(),
            "institution": institution,
            "year": year,
            "status": "in_progress" if in_progress else "awarded",
            "obtained": not in_progress,
            "evidence_quote": quote,
            "source": source,
            "experience_type": "academic_education",
        }
        if rec is None:
            records[key] = new_rec
        else:
            if rec.get("obtained") and not new_rec["obtained"]:
                chosen = rec
            elif new_rec["obtained"] and not rec.get("obtained"):
                chosen = new_rec
            else:
                chosen = rec
            if not chosen.get("institution") and new_rec.get("institution"):
                chosen["institution"] = new_rec["institution"]
            if not chosen.get("year") and new_rec.get("year"):
                chosen["year"] = new_rec["year"]
            records[key] = chosen
    out: list[dict[str, Any]] = []
    for rec in records.values():
        if not rec.get("subject") or len(rec["subject"]) > 95:
            continue
        if re.match(r"^(?:student|currently|postgraduate)\b", rec["subject"].lower()):
            continue
        rec["id"] = f"deg_{len(out) + 1}"
        out.append(rec)
    return out


_MARKER_RE = re.compile(
    r"(?P<start>(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+)?(?:19|20)\d{2})"
    r"\s*[–—-]\s*"
    r"(?P<end>Present|NOW|Current|(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+)?(?:19|20)\d{2})"
    r"\s+(?P<kind>EXPERIENCE|EDUCATION)\s*\|\s*",
    re.I,
)


def _parse_experiences(cv_text: str, source: str) -> list[dict[str, Any]]:
    text = norm_text(cv_text)
    markers = list(_MARKER_RE.finditer(text))
    exps: list[dict[str, Any]] = []
    for i, m in enumerate(markers):
        if (m.group("kind") or "").upper() != "EXPERIENCE":
            continue
        seg_start = m.end()
        seg_end = markers[i + 1].start() if i + 1 < len(markers) else min(len(text), seg_start + 1800)
        body = text[seg_start:seg_end]
        body = re.split(
            r"\s+(?:CAREER\s*&\s*EDUCATION\s+TIMELINE|ADDITIONAL|LANGUAGES|PROFESSIONAL CERTIFICATIONS|CORE SKILLS|EDUCATION SNAPSHOT)\b",
            body, maxsplit=1, flags=re.I,
        )[0]
        parts = [p.strip() for p in body.split("•")]
        head = parts[0]
        if "|" in head:
            title_part, company_part = head.split("|", 1)
        else:
            title_part, company_part = head, ""
        title = norm_text(title_part).strip(" .,;:-")
        company = norm_text(company_part).strip(" .,;:-")
        company = re.split(r"\.\s+(?=[A-Z])", company)[0].strip(" .,;:-")
        bullets = [p.strip(" .,;:-") for p in parts[1:] if len(p.strip()) > 12][:10]
        if not title:
            continue
        y1, y2, dur = _parse_date_range(m.group("start"), m.group("end"))
        current = bool(re.search(r"present|now|current", m.group("end"), re.I))
        etype = _evidence_type(title, company)
        domain = _domain_of(title, company, " ".join(bullets))
        raw_header = text[m.start():seg_start + len(head)]
        header_quote = norm_text(raw_header)[:260].strip(" .,;:-")
        if not quote_in(header_quote, cv_text):
            header_quote = norm_text(title)
        exps.append({
            "id": f"exp_{len(exps) + 1}",
            "title": title,
            "company": company,
            "start": m.group("start"),
            "end": m.group("end"),
            "start_year": y1,
            "end_year": y2,
            "duration_years": dur,
            "current": current,
            "experience_type": etype,
            "domain": domain,
            "evidence_quote": header_quote,
            "bullets": bullets,
            "source": source,
            "start_month": _month_index(m.group("start")),
            "end_month": _month_index(m.group("end"), is_end=True),
        })
    return exps


def _local_quote_around(text: str, start: int, end: int, *, max_len: int = 320) -> str:
    lo = max(0, start - 120)
    hi = min(len(text), end + 150)
    chunk = text[lo:hi]
    cuts = [0, len(chunk)]
    for sep_pat in (r"\s*[•|]\s*", r"\s*·\s*", r"(?<=[.!?])\s+"):
        for mm in re.finditer(sep_pat, chunk):
            if mm.end() <= start - lo:
                cuts.append(mm.end())
            elif mm.start() >= end - lo:
                cuts.append(mm.start())
    left = max([c for c in cuts if c <= start - lo] or [0])
    right = min([c for c in cuts if c >= end - lo] or [len(chunk)])
    q = chunk[left:right].strip(" .,;:-•|")
    if len(q) > max_len:
        center = (start + end) // 2
        q = text[max(0, center - max_len // 2):min(len(text), center + max_len // 2)].strip(" .,;:-•|")
    return q


def _parse_skills(cv_text: str, source: str, experiences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    text = norm_text(cv_text)
    skill_entries: dict[str, list[dict[str, Any]]] = {}

    def add(name: str, quote: str, etype: str, domain: str, dur: float | None, current: bool) -> None:
        q = norm_text(quote).strip(" .,;:-•|")
        if not q or not quote_in(q, cv_text):
            return
        bucket = skill_entries.setdefault(name, [])
        if any(x["quote"].casefold() == q.casefold() for x in bucket):
            return
        bucket.append({
            "quote": q, "source": "cv", "experience_type": etype,
            "domain": domain, "duration_years": dur, "current": current,
        })

    for e in experiences:
        for b in e.get("bullets") or []:
            for name, _, _ in _skill_names_in(b):
                add(name, b, e["experience_type"], e["domain"], e["duration_years"], e["current"])
            low = b.lower()
            if "borehole" in low or "drilling" in low:
                add("ground investigation", b, e["experience_type"], e["domain"], e["duration_years"], e["current"])
            if "sampling" in low or "soil" in low:
                add("soil sampling/logging", b, e["experience_type"], e["domain"], e["duration_years"], e["current"])
            if "technical report" in low or "documentation" in low or "reports" in low:
                add("technical reporting", b, e["experience_type"], e["domain"], e["duration_years"], e["current"])
            if "qa/qc" in low or "quality" in low or "validation" in low:
                add("attention to detail", b, e["experience_type"], e["domain"], e["duration_years"], e["current"])
            if "collaboration" in low or "coordinat" in low or "across teams" in low:
                add("collaboration", b, e["experience_type"], e["domain"], e["duration_years"], e["current"])
            if "supervis" in low or "coordinating" in low or "lead daily" in low:
                add("site leadership", b, e["experience_type"], e["domain"], e["duration_years"], e["current"])

    fname = norm_text(source).lower()
    default_domain = "engineering_geology" if "geology" in fname else ("data_engineering" if "data" in fname else "other")
    for name, pat in _SKILL_PATTERNS:
        for mm in pat.finditer(text):
            ctx_start = max(0, mm.start() - 220)
            ctx = text[ctx_start:mm.start()].lower()
            etype = "cv_skills_section"
            if re.search(r"additional|available for|certification|driving licen", ctx):
                etype = "profile_declaration"
            elif re.search(r"experience\s*\|", ctx[-90:]):
                etype = "commercial_experience"
            elif re.search(r"profile|summary", ctx[-120:]):
                etype = "professional_summary"
            q = _local_quote_around(text, mm.start(), mm.end())
            add(name, q, etype, default_domain, None, False)

    out = []
    for name, evidence in sorted(skill_entries.items()):
        rank = {"commercial_experience": 0, "professional_summary": 1, "cv_skills_section": 2,
                "profile_declaration": 3, "internship": 4, "independent_or_freelance": 5,
                "academic_education": 6, "academic_research": 5}
        evidence.sort(key=lambda x: (rank.get(x["experience_type"], 7), -(x.get("duration_years") or 0)))
        out.append({
            "name": name,
            "evidence": evidence,
            "types": sorted({x["experience_type"] for x in evidence}),
            "commercial": any(x["experience_type"] == "commercial_experience" for x in evidence),
            "duration_years": max([x.get("duration_years") or 0 for x in evidence] or [0]) or None,
        })
    return out


def _parse_languages(cv_text: str) -> list[dict[str, Any]]:
    text = norm_text(cv_text)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_lang(name: str, prof: str, quote: str) -> None:
        if name in seen:
            return
        q = norm_text(quote).strip(" .,;:-•|")
        if not q or not quote_in(q, cv_text):
            q = name
        out.append({"name": name, "proficiency": prof, "evidence_quote": q, "source": "cv"})
        seen.add(name)

    # Trailing comma/and language lists (e.g. "Polish, Russian and Ukrainian")
    for m in re.finditer(
        r"\b(" + "|".join(_LANG_NAMES) + r")(?:,\s*(" + "|".join(_LANG_NAMES) + r"))(?:\s+and\s+(" + "|".join(_LANG_NAMES) + r"))?",
        text, re.I,
    ):
        names = [g.title() for g in m.groups() if g]
        if len(names) >= 2:
            for n in names:
                if n not in seen:
                    add_lang(n, "listed (level not stated in this CV)", m.group(0))

    # "English - working proficiency (B2)" / "Polish - native"
    for m in re.finditer(
        r"\b(" + "|".join(_LANG_NAMES) + r")\b\s*[-–—:]\s*([A-Za-z0-9 ()/]{2,45}?)(?=\s*(?:\||·|ADDITIONAL|$|[.;]|[A-Z][a-z]+\s*[-–—]))",
        text, re.I,
    ):
        name = m.group(1).title()
        chunk = m.group(2).strip(" .,;:-() ").lower()
        if re.search(r"working\s+proficiency|native|fluent|proficient|advanced|basic|\b[abc][12]\b", chunk):
            prof = "working proficiency" if "working proficiency" in chunk else chunk
            add_lang(name, prof, m.group(0))

    # "English (working proficiency)"
    for m in re.finditer(
        r"\b(" + "|".join(_LANG_NAMES) + r")\s*\(([^)]{2,35})\)",
        text, re.I,
    ):
        name = m.group(1).title()
        chunk = m.group(2).strip().lower()
        if re.search(r"working\s+proficiency|native|fluent|proficient|advanced|basic|\b[abc][12]\b", chunk):
            prof = "working proficiency" if "working proficiency" in chunk else chunk
            add_lang(name, prof, m.group(0))

    # Only assign a bare language when its immediate context states a level.
    for m in _LANG_RE.finditer(text):
        name = m.group(1).title()
        if name in seen:
            continue
        before = text[max(0, m.start() - 14):m.start()].lower()
        after = text[m.end():m.end() + 16].lower()
        if re.search(r"\b(native|fluent|working\s+proficiency)\b", before + after):
            prof = "native" if "native" in after or "native" in before else (
                "fluent" if "fluent" in after or "fluent" in before else "working proficiency"
            )
            q = _local_quote_around(text, m.start(), m.end(), max_len=160)
            add_lang(name, prof, q)
    return out


def _parse_profile_certificates(cv_text: str) -> list[dict[str, Any]]:
    text = norm_text(cv_text)
    certs: list[dict[str, Any]] = []
    patterns = [
        ("driving licence", r"(?:full\s+UK\s+driving\s+licen[cs]e[^.|•]{0,40})"),
        ("CSCS White Card", r"(?:CSCS\s+White\s+Card[:]?[^.|•]{0,50})"),
        ("CITB HSE Test", r"(?:CITB\s+Health,\s*Safety\s+and\s+Environment\s+Test[:]?[^.|•]{0,60})"),
        ("Ecctis verification", r"(?:Ecctis\s+(?:Industry\s+Skills\s+Statement|confirmation)[^.|•]{0,80})"),
        ("right to work UK", r"(?:Unrestricted\s+right\s+to\s+work\s+in\s+the\s+UK)"),
        ("offshore/rotational availability", r"(?:Available\s+for\s+UK\s+and\s+international\s+assignments[^.]{0,130})"),
        ("willing to train", r"(?:Willing\s+to\s+undertake\s+OPITO[^.]{0,110})"),
    ]
    for name, pat in patterns:
        m = re.search(pat, text, re.I)
        if not m:
            continue
        q = m.group(0).strip(" .,;:-•|")
        if not quote_in(q, cv_text):
            q = _local_quote_around(text, m.start(), m.end(), max_len=240)
        if quote_in(q, cv_text):
            certs.append({"name": name, "evidence_quote": q, "source": "cv"})
    return certs


def _relevant_profile_fields(applicant: dict[str, Any] | None) -> dict[str, Any]:
    a = applicant or {}
    keys = (
        "right_to_work", "right_to_work_docs", "owns_car", "highest_qualification",
        "willing_to_relocate", "relocate_areas", "still_in_education",
        "notice_period", "earliest_start_date", "field_min_salary",
        "field_requires_expenses", "full_name",
        # Owner-confirmed standing preferences / current study status must be
        # part of the competence-profile version so they override general CV
        # statements and invalidate cached evaluations when they change.
        "available_night_shifts", "available_weekends", "willing_to_travel",
        "max_travel_percentage", "relocation_requires_employer_assistance",
        "masters_status", "masters_in_progress", "has_masters_degree",
        "uk_residence_start_year", "uk_residence_years", "right_to_work_uk",
        "country_of_residence", "resident_uk_or_european",
        "resident_mainland_china",
    )
    return {k: a.get(k) for k in keys if a.get(k) not in (None, "", [], {})}


def _parse_profile_facts(applicant: dict[str, Any] | None) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    relevant = _relevant_profile_fields(applicant)
    for key, val in relevant.items():
        if key == "full_name":
            continue
        if isinstance(val, (list, tuple)):
            text = ", ".join(str(x) for x in val)
        elif isinstance(val, bool):
            text = "Yes" if val else "No"
        else:
            text = str(val)
        if text.strip():
            facts.append({
                "key": key,
                "value": val,
                "quote": text,
                "source": f"profile:{key}",
            })
    return facts


def _profile_version(applicant: dict[str, Any] | None) -> str:
    relevant = _relevant_profile_fields(applicant)
    return _sha(json.dumps(relevant, sort_keys=True, ensure_ascii=False, default=str))


def _parse_explicit_years(cv_text: str) -> list[dict[str, Any]]:
    text = norm_text(cv_text)
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
    out: list[dict[str, Any]] = []
    for m in re.finditer(r"\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen)\s*\+?\s*years?\b", text, re.I):
        raw = m.group(1).lower()
        years = int(raw) if raw.isdigit() else words.get(raw)
        if not years:
            continue
        window = text[max(0, m.start() - 70):m.end() + 110].lower()
        if not re.search(r"\b(?:experience|ground\s+investigation|geotechnical|geolog|software|developer|data)\b", window):
            continue
        q = _local_quote_around(text, m.start(), m.end(), max_len=220)
        if not quote_in(q, cv_text):
            continue
        geo = bool(re.search(r"geolog|ground\s+investigation|geotechnical|site\s+investigation", window))
        data = bool(re.search(r"\bdata\b|software|developer|programming", window))
        domain = "geology" if geo and not data else ("software" if data else "generic")
        out.append({"years": years, "domain": domain, "quote": q})
    return out


def build_competence_profile(
    applicant: dict[str, Any] | None,
    cv_doc: dict[str, Any] | None,
    cv_text: str,
    *,
    profile_id: str = "default",
) -> dict[str, Any]:
    cv_doc = cv_doc or {}
    cv_id = str(cv_doc.get("id") or "cv")
    filename = str(cv_doc.get("filename") or cv_id)
    source_label = f"cv:{filename}"
    experiences = _parse_experiences(cv_text, source_label)
    degrees = _parse_degrees(cv_text, source_label)
    skills = _parse_skills(cv_text, source_label, experiences)
    languages = _parse_languages(cv_text)
    certificates = _parse_profile_certificates(cv_text)
    facts = _parse_profile_facts(applicant)
    explicit_years = _parse_explicit_years(cv_text)
    pv = _profile_version(applicant)
    cv_sha = _sha(cv_text)
    return {
        "cache_key": _sha(f"{profile_id}|{cv_id}|{cv_sha}|{pv}|{PROFILE_PARSER_VERSION}"),
        "profile_id": profile_id,
        "cv_id": cv_id,
        "cv_filename": filename,
        "cv_sha256": cv_sha,
        "profile_version": pv,
        "parser_version": PROFILE_PARSER_VERSION,
        "generated_at": _now_iso(),
        "degrees": degrees,
        "experiences": experiences,
        "skills": skills,
        "languages": languages,
        "certificates": certificates,
        "profile_facts": facts,
        "explicit_years": explicit_years,
        "profile_source_text": " | ".join(f"{f['key']}: {f['quote']}" for f in facts),
        "summary": {
            "awarded_degrees": [
                f"{d['level']} {d['subject']}".strip() for d in degrees if d.get("obtained")
            ],
            "in_progress_degrees": [
                f"{d['level']} {d['subject']}".strip() for d in degrees if not d.get("obtained")
            ],
            "commercial_roles": sum(1 for e in experiences if e["experience_type"] == "commercial_experience"),
            "independent_roles": sum(1 for e in experiences if e["experience_type"] == "independent_or_freelance"),
            "skills_count": len(skills),
            "languages": [f"{l['name']} ({l['proficiency']})" for l in languages],
        },
    }


async def ensure_competence_profile(
    conn, *, profile_id: str, applicant: dict[str, Any] | None,
    cv_doc: dict[str, Any] | None, cv_text: str,
) -> dict[str, Any]:
    """Load/build compact competence profile cached in existing SQLite DB."""
    fresh = build_competence_profile(applicant, cv_doc, cv_text, profile_id=profile_id)
    key = fresh["cache_key"]
    try:
        cur = await conn.execute("SELECT payload FROM competency_profiles WHERE cache_key=?", (key,))
        row = await cur.fetchone()
        if row:
            cached = json.loads(row["payload"])
            if isinstance(cached, dict) and cached.get("cache_key") == key:
                cached["cached"] = True
                return cached
    except Exception:  # noqa: BLE001 - cache table missing on pre-migration DB
        pass
    fresh["cached"] = False
    try:
        await conn.execute(
            "INSERT OR REPLACE INTO competency_profiles "
            "(cache_key, profile_id, cv_id, cv_sha256, profile_version, parser_version, payload, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (key, profile_id, fresh["cv_id"], fresh["cv_sha256"], fresh["profile_version"],
             PROFILE_PARSER_VERSION, json.dumps(fresh, ensure_ascii=False), _now_iso()),
        )
    except Exception:  # noqa: BLE001
        pass
    return fresh


# ---------------------------------------------------------------------------
# evidence lookup
# ---------------------------------------------------------------------------

def _cv_evidence_for_skill(profile: dict[str, Any], name: str) -> list[dict[str, Any]]:
    aliases = [name, *_SKILL_ALIASES.get(name, [])]
    alias_lows = {a.casefold() for a in aliases}
    out: list[dict[str, Any]] = []
    for entry in profile.get("skills") or []:
        en = str(entry.get("name") or "")
        if en.casefold() == name.casefold() or en.casefold() in alias_lows or name.casefold() in {a.casefold() for a in _SKILL_ALIASES.get(en, [])}:
            for ev in entry.get("evidence") or []:
                out.append({"skill": en, **ev})
    # Direct alias evidence in CV skills entries
    if not out:
        for entry in profile.get("skills") or []:
            en = str(entry.get("name") or "").casefold()
            if any(a.casefold() == en for a in aliases):
                for ev in entry.get("evidence") or []:
                    out.append({"skill": entry["name"], **ev})
    return out


def _profile_fact(profile: dict[str, Any], key: str) -> dict[str, Any] | None:
    for f in profile.get("profile_facts") or []:
        if f.get("key") == key:
            return f
    return None


_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12,
}


def _court_num(token: str | None) -> int | None:
    t = str(token or "").strip().lower()
    if t.isdigit():
        return int(t)
    return _NUM_WORDS.get(t)


def _match_uk_residence(text: str | None, profile: dict[str, Any]) -> tuple[bool, str | None, str] | None:
    """Match an explicit UK/EEA residence-duration eligibility condition against
    the owner-confirmed profile facts. Returns None when the text is not such a
    condition; otherwise (satisfied, verifiable_profile_quote, rationale)."""
    low = norm_text(str(text or "")).lower()
    if not low:
        return None
    if not re.search(r"\b(?:lived|living|reside|resided|resident|residence|residency)\b", low):
        return None
    if not re.search(r"\b(?:uk|united\s+kingdom|britain|eea|european\s+economic\s+area)\b", low):
        return None
    required_vals: list[int] = []
    # "3 of the last 5 years" requires 3 years, not 5 (the window length).
    for m in re.finditer(
        r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"of\s+(?:the\s+)?last\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+years?\b",
        low,
    ):
        val = _court_num(m.group(1))
        if val:
            required_vals.append(val)
    low_simple = re.sub(
        r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"of\s+(?:the\s+)?last\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+years?\b",
        " ", low,
    )
    for m in re.finditer(
        r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s*"
        r"(?:\+\s*)?(?:years?|yrs?)\b", low_simple,
    ):
        val = _court_num(m.group(1))
        if val:
            required_vals.append(val)
    if not required_vals:
        return None
    required = max(required_vals)
    start_fact = _profile_fact(profile, "uk_residence_start_year")
    years_fact = _profile_fact(profile, "uk_residence_years")
    start_year: int | None = None
    if start_fact and start_fact.get("value") not in (None, ""):
        mm = re.search(r"(19|20)\d{2}", str(start_fact.get("value")))
        if mm:
            start_year = int(mm.group(0))
    years: int | None = None
    if start_year:
        years = datetime.now(tz=UTC).year - start_year
    elif years_fact and years_fact.get("value") not in (None, ""):
        mm2 = re.search(r"\d+", str(years_fact.get("value")))
        if mm2:
            years = int(mm2.group(0))
    if years is None:
        return False, None, "UK residence duration requirement cannot be verified from confirmed profile facts — clarify."
    if years >= required:
        if start_year:
            quote = f"uk_residence_start_year: {start_year}"
            basis = f"confirmed continuous UK residence since {start_year} ({years} years)"
        else:
            quote = f"uk_residence_years: {years}"
            basis = f"confirmed UK residence duration {years} years"
        return True, quote, (
            f"Verified from Permanent Profile: {basis}, covering the stated UK/EEA residence "
            f"requirement of at least {required} years."
        )
    return False, None, (
        f"Confirmed profile UK residence ({years} years) is below the stated {required}-year requirement."
    )


def _profile_bool(profile: dict[str, Any], key: str) -> bool | None:
    fact = _profile_fact(profile, key)
    if not fact:
        return None
    val = fact.get("value")
    if isinstance(val, bool):
        return val
    low = str(val or "").strip().lower()
    if low in ("no", "false", "0", "not available", "unavailable", "none"):
        return False
    if low in ("yes", "true", "1", "available"):
        return True
    return None


def _mentions_night_work(text: str | None) -> bool:
    """True for actual night-shift work; 'overnight stay' must not match."""
    return bool(re.search(
        r"\bnight(?:\s+shifts?)?s?\b|\bnight[-\s]?work(?:ing)?\b|\bnight/weekend\b",
        norm_text(text or ""), re.I,
    ))


def _dedupe_same_concept_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop duplicate rows with the same canonical concept, dimension and category."""
    status_rank = {
        "VERIFIED_MATCH": 5, "TRANSFERABLE_MATCH": 4, "PARTIAL_MATCH": 3,
        "LEARNABLE_GAP": 2, "UNKNOWN": 1, "CONFIRMED_GAP": 0, "HARD_BLOCK": 0,
    }
    out: list[dict[str, Any]] = []
    seen: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in rows:
        key = (
            _row_concept_key(r),
            str(r.get("dimension") or "professional"),
            str(r.get("category") or ""),
        )
        prev = seen.get(key)
        if prev is not None:
            if status_rank.get(r.get("status"), 0) > status_rank.get(prev.get("status"), 0):
                prev.update({
                    k: r.get(k) for k in (
                        "status", "evidence_quote", "evidence_source", "rationale",
                        "compensable", "compensability", "confidence", "original_text",
                        "requirement_type", "reason",
                    )
                })
            continue
        seen[key] = r
        out.append(r)
    return out


def _apply_owner_preference_conflicts(
    rows: list[dict[str, Any]], profile: dict[str, Any],
) -> list[dict[str, Any]]:
    """Owner-confirmed refusal of night shifts overrides general CV availability.

    Travel, rotations, weekend availability or offshore field work do not prove
    willingness to work nights. A requirement that includes night work becomes a
    confirmed critical employment-condition conflict (Hard Block) and is kept
    out of the professional Candidate Match denominator.
    """
    night_ok = _profile_bool(profile, "available_night_shifts")
    if night_ok is not False:
        return rows
    out: list[dict[str, Any]] = []
    for r in rows:
        combined = f"{r.get('normalized') or ''} {r.get('original_text') or ''}"
        if _mentions_night_work(combined):
            r = dict(r)
            r.update({
                "category": "A",
                "status": "HARD_BLOCK",
                "dimension": "condition",
                "requirement_type": "employment_condition",
                "job_significance": "critical eligibility",
                "scored": False,
                "in_matrix": False,
                "evidence_quote": "available_night_shifts: No",
                "evidence_source": "profile",
                "rationale": (
                    "Owner-confirmed standing preference refuses night shifts. Travel, rotas, "
                    "weekends or general CV availability do not establish consent to night work."
                ),
                "compensable": False,
                "compensability": "Owner-confirmed night-shift refusal cannot be compensated by travel/rotation wording.",
                "confidence": "high",
                "validation": "owner_preference_conflict",
                "reason": "owner-confirmed night-shift refusal — critical employment-condition conflict",
            })
        out.append(r)
    return out


def _cv_text_quote(cv_text: str, pattern: str, *, max_len: int = 280) -> str | None:
    """Find a real substring/sentence from CV matching pattern."""
    text = norm_text(cv_text)
    m = re.search(pattern, text, re.I)
    if not m:
        return None
    lo = max(0, m.start() - 90)
    hi = min(len(text), m.end() + 130)
    chunk = text[lo:hi].strip(" .,;:-•")
    # Prefer sentence segment around match
    for piece in re.split(r"(?<=[.!?])\s+|\s*•\s*", chunk):
        if re.search(pattern, piece, re.I) and len(piece) >= 5:
            q = piece.strip(" .,;:-•")
            if len(q) > max_len:
                q = q[:max_len].rsplit(" ", 1)[0].strip(" .,;:-")
            if quote_in(q, cv_text):
                return q
    if quote_in(chunk, cv_text):
        return chunk[:max_len]
    return None


def _best_skill_evidence(profile: dict[str, Any], names: list[str], *, allow_independent: bool = True) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    for n in names:
        for ev in _cv_evidence_for_skill(profile, n):
            if not allow_independent and ev.get("experience_type") == "independent_or_freelance":
                continue
            candidates.append(ev)
    if not candidates:
        return None
    rank = {"commercial_experience": 0, "professional_summary": 1, "cv_skills_section": 2,
            "internship": 3, "independent_or_freelance": 4, "academic_education": 5, "academic_research": 4}
    candidates.sort(key=lambda e: (rank.get(e.get("experience_type"), 6), -(e.get("duration_years") or 0)))
    ev = candidates[0]
    types = {c.get("experience_type") for c in candidates}
    return {
        "quote": ev["quote"], "source": "cv", "experience_type": ev.get("experience_type"),
        "types": sorted(t for t in types if t), "domain": ev.get("domain"),
        "duration_years": max([c.get("duration_years") or 0 for c in candidates] or [0]) or None,
        "skill": ev.get("skill"),
    }


def _cv_quote_for_tokens(cv_text: str, text: str) -> str | None:
    tokens = _tokens(text)
    if not tokens:
        return None
    text_n = norm_text(cv_text)
    best = None
    for seg in re.split(r"(?<=[.!?])\s+|\s*•\s*|\n+", text_n):
        if len(seg) < 8:
            continue
        low = seg.lower()
        hits = sum(1 for t in tokens[:6] if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", low))
        if hits >= min(2, len(tokens)) or (len(tokens) == 1 and hits == 1):
            q = seg.strip(" .,;:-•")
            if len(q) > 260:
                q = q[:260].rsplit(" ", 1)[0].strip(" .,;:-")
            if quote_in(q, cv_text):
                best = q
                break
    return best


def _tokens(text: str | None) -> list[str]:
    stop = {
        "the", "and", "for", "with", "you", "your", "our", "will", "are", "this",
        "that", "from", "have", "has", "been", "into", "their", "they", "them",
        "role", "job", "work", "working", "experience", "requirements", "required",
        "essential", "desirable", "preferred", "must", "years", "year", "ability",
        "strong", "good", "knowledge", "understanding", "skills", "some", "prior",
        "including", "such", "areas", "area", "using", "based", "team", "teams",
        "within", "across", "other", "relevant", "related", "discipline", "subject",
        "degree", "similar", "field", "environment", "environments", "advantageous",
        "following", "languages", "language", "fluency", "fluent", "required",
        "equivalent", "professional", "minimum", "least", "plus", "bonus", "etc",
    }
    return [t for t in re.findall(r"[a-z0-9+#]{3,}", norm_text(text).lower()) if t not in stop]


def _years_from_profile(profile: dict[str, Any], domain: str) -> dict[str, Any]:
    """Compute non-overlapping commercial vs independent years for a domain."""
    exps = profile.get("experiences") or []
    if domain == "software":
        match = re.compile(r"software|developer|backend|data\s+research|engineer|data", re.I)
    elif domain == "data":
        match = re.compile(r"data|software|developer|backend|engineer|analytics", re.I)
    elif domain == "geology":
        match = re.compile(r"geolog|geotechnical|ground|borehole|site\s+lead|drilling|geophysics|geological", re.I)
    else:
        match = re.compile(r".", re.I)

    def _union(intervals: list[tuple[float, float]]) -> float:
        vals = []
        for y1, y2 in sorted(intervals):
            if y1 is None or y2 is None:
                continue
            vals.append((y1, y2))
        if not vals:
            return 0.0
        merged: list[list[float]] = []
        for s, e in vals:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return sum(e - s for s, e in merged)

    commercial: list[tuple[float, float]] = []
    independent: list[tuple[float, float]] = []
    quotes: list[dict[str, Any]] = []
    for e in exps:
        hay = f"{e.get('title')} {e.get('company')} {' '.join(e.get('bullets') or [])}"
        if domain in ("software", "data") and e.get("domain") not in ("data_engineering", "data_engineering_geoscience"):
            # allow a software/data titled role even if domain parser was unsure
            if not (re.search(r"software|developer|data", e.get("title", ""), re.I) and not re.search(r"geologist", e.get("title", ""), re.I)):
                continue
        if not match.search(hay):
            continue
        pair = (e.get("start_year"), e.get("end_year"))
        if pair[0] is None or pair[1] is None:
            continue
        etype = e.get("experience_type")
        if etype == "independent_or_freelance":
            independent.append(pair)
        else:
            commercial.append(pair)
        quotes.append({
            "title": e.get("title"), "company": e.get("company"),
            "duration_years": e.get("duration_years"), "experience_type": etype,
            "quote": e.get("evidence_quote") or e.get("title") or "",
        })
    comm_years = round(_union(commercial), 2)
    explicit = profile.get("explicit_years") or []
    if explicit:
        if domain == "geology":
            rel = [e for e in explicit if e.get("domain") in ("geology", "generic")]
        elif domain in ("software", "data"):
            rel = [e for e in explicit if e.get("domain") in ("software", "generic")]
        else:
            rel = explicit
        if rel:
            best = max(rel, key=lambda e: e.get("years") or 0)
            if (best.get("years") or 0) > comm_years:
                comm_years = float(best["years"])
                quotes.insert(0, {
                    "title": "Explicit CV experience statement", "company": "",
                    "duration_years": comm_years, "experience_type": "commercial_experience",
                    "quote": best.get("quote") or "",
                })
    return {
        "commercial_years": round(comm_years, 2),
        "independent_years": round(_union(independent), 2),
        "quotes": quotes,
    }


def _total_years(profile: dict[str, Any]) -> dict[str, Any]:
    exps = profile.get("experiences") or []
    def _union(pairs: list[tuple[float, float]]) -> float:
        vals = sorted((s, e) for s, e in pairs if s is not None and e is not None)
        merged: list[list[float]] = []
        for s, e in vals:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return round(sum(e - s for s, e in merged), 2)
    commercial = _union([(e.get("start_year"), e.get("end_year")) for e in exps if e.get("experience_type") == "commercial_experience"])
    independent = _union([(e.get("start_year"), e.get("end_year")) for e in exps if e.get("experience_type") == "independent_or_freelance"])
    quotes = [
        {"title": e.get("title"), "company": e.get("company"), "duration_years": e.get("duration_years"),
         "experience_type": e.get("experience_type"), "quote": e.get("evidence_quote") or ""}
        for e in exps
    ]
    explicit = profile.get("explicit_years") or []
    if explicit:
        best = max(explicit, key=lambda e: e.get("years") or 0)
        if (best.get("years") or 0) > commercial:
            commercial = float(best["years"])
            quotes.insert(0, {"title": "Explicit CV experience statement", "company": "",
                              "duration_years": commercial, "experience_type": "commercial_experience",
                              "quote": best.get("quote") or ""})
    return {"commercial_years": commercial, "independent_years": independent, "quotes": quotes}


# ---------------------------------------------------------------------------
# degree matching
# ---------------------------------------------------------------------------

_DEGREE_SUBJECT_GROUPS: dict[str, list[str]] = {
    "geology": ["geolog", "geological", "geoscience", "earth science", "earth sciences", "geophysics", "geophysical"],
    "geotechnical": ["geotechnical", "ground engineering", "engineering geology"],
    "civil": ["civil engineering", "civil"],
    "mechanical": ["mechanical engineering", "mechanical"],
    "electrical": ["electrical engineering", "electrical", "electronic"],
    "petroleum": ["petroleum engineering", "petroleum"],
    "chemical": ["chemical engineering", "chemical"],
    "engineering": ["engineering", "mechanical engineering", "electrical engineering", "petroleum engineering",
                     "civil engineering", "geotechnical engineering", "chemical engineering", "structural engineering",
                     "aerospace engineering", "manufacturing engineering"],
    "computer_science": ["computer science", "computing", "software engineering", "information systems", "informatics"],
    "data": ["data analytics", "data science", "data engineering", "data"],
    "stem": ["science", "scientific", "technology", "mathematics", "physics", "chemistry", "biology",
             "geology", "computer science", "engineering", "earth science"],
    "science": ["science", "scientific", "earth science", "geology", "geoscience", "physics", "chemistry", "biology"],
    "any": [],
}


def _candidate_degree_subjects(profile: dict[str, Any]) -> list[str]:
    vals = []
    for d in profile.get("degrees") or []:
        if not d.get("obtained"):
            continue
        vals.append(norm_text(f"{d.get('level')} {d.get('subject')}").lower())
    return vals


def _degree_requirement_parse(text: str) -> dict[str, Any]:
    low = norm_text(text).lower()
    low = re.sub(r"^(?:education|qualifications?|requirements?|skills?)\s*[:：]\s*", "", low)
    has_bachelor = bool(re.search(r"\b(?:bachelor'?s?|bsc|beng)\b", low))
    has_master = bool(re.search(r"\b(?:master'?s?|msc|meng|ma|mba)\b", low))
    has_doctorate = bool(re.search(r"\b(?:phd|doctorate)\b", low))
    generic_degree = bool(re.search(r"\bdegree\b", low))
    both_degree_master = bool(re.search(
        r"(?:a\s+)?degree\s+or\s+(?:a\s+)?master'?s?|master'?s?\s+or\s+(?:a\s+)?degree|"
        r"degree\s*\(or\s+equivalent\)", low))
    levels: set[str] = set()
    if has_bachelor and has_master:
        levels = {"bachelor", "master"}
    elif has_master:
        levels = {"bachelor", "master"} if both_degree_master else {"master"}
    elif has_bachelor:
        levels = {"bachelor"}
    elif has_doctorate:
        levels = {"doctorate"}
    else:
        levels = {"bachelor", "master"}
    subject_text = ""
    m = re.search(r"\b(?:degree|bachelor'?s?|master'?s?|bsc|msc|meng|beng|phd)\b[^.;]{0,35}?\bin\s+([^.;]{2,150})", low)
    if not m:
        m = re.search(r"\bdegree\s+level(?:\s+or\s+above)?\s+in\s+([^.;]{2,150})", low)
    if not m:
        # Only accept a generic "in X" fallback when X looks like a degree
        # subject; otherwise flattened bullet lists ("Located in or near...")
        # would be swallowed as the degree subject.
        m = re.search(
            r"\bin\s+((?:geolog\w*|geoscience|earth\s+sciences?|geophysics?|geotechnical\w*|"
            r"civil\s+engineering|environmental\s+science|computer\s+science|software\s+engineering|"
            r"information\s+systems?|computing|informatics|mechanical\s+engineering|"
            r"electrical\s+engineering|petroleum\s+engineering|chemical\s+engineering|"
            r"data\s+(?:science|analytics|engineering)|stem|science|engineering|mathematics|maths|physics)[^.;]{0,100})",
            low,
        )
    if m:
        subject_text = m.group(1)
    else:
        # "BSc Geology" / "Education: Bachelors/3-5 yr Degree" — strip degree
        # grammar and use a real subject only when one is present.
        stripped = re.sub(
            r"\b(?:bachelor'?s?|master'?s?|bsc|msc|meng|beng|phd|doctorate|degree|"
            r"education|qualification|honours|honors)\b", " ", low,
        )
        stripped = re.sub(r"[\d/–—-]+\s*(?:yr|year)s?", " ", stripped)
        stripped = re.sub(r"\s+", " ", stripped).strip(" .,;:-")
        # Keep only a short, plausible subject phrase; reject flattened lists.
        if len(stripped) <= 60 and not re.search(r"\b(?:located|proficient|ambitious|hold|full driving|package|salary)\b", stripped):
            if stripped and not re.fullmatch(r"(?:or|and|in|level|above|equivalent|\s)+", stripped):
                subject_text = stripped
    subject_text = re.sub(r"^education\s*[:：]\s*", "", subject_text).strip()
    subject_text = subject_text.split(" or equivalent")[0]
    subject_text = re.split(
        r"\s+(?:is\s+(?:desirable|preferred|advantageous)|but\s+not\s+(?:required|essential)|"
        r"would\s+be\s+(?:desirable|advantageous|preferred)|is\s+required|are\s+required)\b",
        subject_text, maxsplit=1, flags=re.I,
    )[0].strip(" .,;:-")
    experience_alt = bool(re.search(
        r"equivalent\s+(?:professional\s+)?experience|or\s+equivalent(?:\s+professional\s+experience)?\b|"
        r"strong\s+portfolio|relevant\s+portfolio|portfolio\s+of\s+relevant|professional\s+experience\s+considered|"
        r"or\s+equivalent\s+qualification", low))
    relation_alt = bool(re.search(
        r"\bor\s+(?:a\s+)?(?:closely\s+|highly\s+)?(?:related|similar|relevant)\b|"
        r"closely\s+related|related\s+(?:discipline|subject|field)|relevant\s+(?:field|discipline|subject)|"
        r"or\s+related\b|equivalent\s+(?:discipline|subject|field)", low))
    flexible = experience_alt or relation_alt
    if "degree level" in low or re.search(r"\brelevant\s+(?:field|discipline)\b", subject_text):
        relation_alt = True
        flexible = True
    groups: list[str] = []
    if re.search(r"\bgeolog(?:y|ical)\b|\bgeoscience\b|\bearth\s+sciences?\b|\bgeophysics?\b", subject_text):
        groups.append("geology")
    if re.search(r"\bgeotechnical\b|\bground\s+engineering\b|\bengineering\s+geology\b", subject_text):
        groups.append("geotechnical")
    if re.search(r"\bcivil\b", subject_text):
        groups.append("civil")
    if re.search(r"\bmechanical\b", subject_text):
        groups.append("mechanical")
    if re.search(r"\belectrical\b|\belectronic\b", subject_text):
        groups.append("electrical")
    if re.search(r"\bpetroleum\b", subject_text):
        groups.append("petroleum")
    if re.search(r"\bchemical\b", subject_text):
        groups.append("chemical")
    if re.search(r"\bcomputer\s+science\b|\bsoftware\s+engineering\b|\binformation\s+systems?\b|\bcomputing\b|\binformatics\b", subject_text):
        groups.append("computer_science")
    if re.search(r"\bdata\s+(?:analytics|science|engineering)\b", subject_text):
        groups.append("data")
    if (re.search(r"\bengineering\b", subject_text)
            and not set(groups) & {"mechanical", "electrical", "petroleum", "chemical", "civil", "geotechnical", "computer_science"}):
        groups.append("engineering")
    if not groups:
        if re.search(r"\bstem\b", subject_text):
            groups.append("stem")
        elif re.search(r"\bscience\b|\bsciences\b", subject_text):
            groups.append("science")
    if not groups or re.search(r"\brelevant\s+(?:field|discipline)\b", subject_text):
        groups = ["any"]
    technical_family = bool(set(groups) & {
        "engineering", "mechanical", "electrical", "petroleum", "chemical", "civil",
        "geotechnical", "computer_science", "data",
    }) and "any" not in groups
    return {
        "levels": levels or {"bachelor", "master"},
        "groups": groups,
        "flexible": flexible,
        "experience_alt": experience_alt,
        "relation_alt": relation_alt,
        "technical_family": technical_family,
        "subject_text": subject_text[:120],
    }


def _relevant_experience_quote(profile: dict[str, Any], groups: list[str]) -> str | None:
    want_geo = any(g in ("geology", "geotechnical", "civil", "science", "stem", "geophysics") for g in groups)
    want_data = any(g in ("computer_science", "data") for g in groups)
    ranked = []
    for e in profile.get("experiences") or []:
        dom = str(e.get("domain") or "")
        title_low = str(e.get("title") or "").lower()
        if want_data and dom.startswith("data"):
            bonus = 0 if re.search(r"software|developer|programming", title_low) else (0 if e.get("experience_type") == "commercial_experience" else 1)
            ranked.append((bonus, 0 if e.get("experience_type") == "commercial_experience" else 1, e))
        elif want_geo and dom == "engineering_geology":
            ranked.append((0, 0, e))
        elif e.get("experience_type") == "commercial_experience":
            ranked.append((1, 1, e))
    ranked.sort(key=lambda x: (x[0], x[1]))
    if not ranked:
        return None
    e = ranked[0][2]
    for b in e.get("bullets") or []:
        if len(b) > 15:
            return b
    return e.get("evidence_quote") or e.get("title")


_DEGREE_YEAR_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_DEGREE_ROUTE_SPLIT_RE = re.compile(
    r"(?:,\s*|\s+)or\s+(?=(?:a|an|the)?\s*(?:doctorate|phd|master'?s?|msc|meng|ma|mba|bachelor'?s?|bsc|beng|ms)\b)",
    re.I,
)
_DEGREE_ROUTE_LEVEL_RE = re.compile(
    r"\b(phd|doctorate|master'?s?|msc|meng|ma|mba|bachelor'?s?|bsc|beng|ms)\b", re.I,
)
_DEGREE_ROUTE_YEARS_RE = re.compile(
    r"\b(?:at\s+least\s+|minimum\s+(?:of\s+)?)?(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"\s*\+?\s*(?:years?|yrs?)\b[^.;,]{0,90}?\bexperience\b",
    re.I,
)


def _degree_route_level(token: str) -> str | None:
    low = (token or "").lower()
    if low in ("phd", "doctorate"):
        return "doctorate"
    if low in ("master's", "masters", "master", "msc", "meng", "ma", "mba", "ms"):
        return "master"
    if low in ("bachelor's", "bachelors", "bachelor", "bsc", "beng"):
        return "bachelor"
    return None


def _parse_degree_routes(text: str) -> list[dict[str, Any]]:
    """Parse explicit alternatives like 'PhD, or MSc + 3 years, or BSc + 5 years'.

    Only activates when at least one alternative attaches a years-of-experience
    threshold; ordinary 'Bachelor's or Master's degree' requirements stay on
    the existing path.
    """
    t = norm_text(text)
    if not re.search(r"\bor\b", t, re.I):
        return []
    parts = [p.strip(" .,;:-") for p in _DEGREE_ROUTE_SPLIT_RE.split(t) if p and p.strip(" .,;:-")]
    if len(parts) < 2:
        return []
    routes: list[dict[str, Any]] = []
    for part in parts:
        lm = _DEGREE_ROUTE_LEVEL_RE.search(part)
        if not lm:
            continue
        level = _degree_route_level(lm.group(1))
        if not level:
            continue
        ym = _DEGREE_ROUTE_YEARS_RE.search(part)
        years = None
        if ym:
            raw = ym.group(1).lower()
            years = int(raw) if raw.isdigit() else _DEGREE_YEAR_WORDS.get(raw)
        routes.append({"level": level, "min_years": years, "clause": norm_text(part)[:220]})
    if len(routes) < 2 or not any(r["min_years"] is not None for r in routes):
        return []
    # Same degree level repeated is not an alternative-route requirement.
    if len({r["level"] for r in routes}) < 2:
        return []
    return routes


def _degree_matches_subject(degree: dict[str, Any], groups: list[str]) -> bool:
    if "any" in groups:
        return True
    subj = norm_text(degree.get("subject") or "").lower()
    for g in groups:
        keys = _DEGREE_SUBJECT_GROUPS.get(g, [])
        if g == "geology":
            keys = ["geolog", "geological", "geoscience", "earth science", "earth sciences", "geophysics", "geophysical"]
        if any(k in subj for k in keys):
            return True
    return False


def _route_domain(groups: list[str]) -> str:
    if set(groups) & {"computer_science"}:
        return "software"
    if set(groups) & {"data"}:
        return "data"
    if set(groups) & {"geology", "geotechnical", "geophysics"}:
        return "geology"
    return "generic"


def _match_degree_routes(routes: list[dict[str, Any]], parsed: dict[str, Any],
                         profile: dict[str, Any], *, category: str) -> dict[str, Any]:
    groups = parsed.get("groups") or ["any"]
    domain = _route_domain(groups)
    if domain == "generic":
        yrs = _total_years(profile)
        comm = float(yrs.get("commercial_years") or 0.0)
        indep = float(yrs.get("independent_years") or 0.0)
    else:
        yrs = _years_from_profile(profile, domain)
        comm = float(yrs.get("commercial_years") or 0.0)
        indep = float(yrs.get("independent_years") or 0.0)
    obtained = [d for d in profile.get("degrees") or [] if d.get("obtained")]
    in_progress = [d for d in profile.get("degrees") or [] if not d.get("obtained")]
    met_route = None
    exp_quote = _relevant_experience_quote(profile, groups)
    notes: list[str] = []
    short_notes: list[str] = []
    partial = False
    for route in routes:
        level = route["level"]
        need = route["min_years"]
        deg_ok = next(
            (d for d in obtained if d.get("level") == level and _degree_matches_subject(d, groups)),
            None,
        )
        deg_prog = next(
            (d for d in in_progress if d.get("level") == level and _degree_matches_subject(d, groups)),
            None,
        )
        label = f"{level.capitalize()}" + (f" + {need} years" if need else "")
        if deg_ok:
            if need is None or comm >= need:
                notes.append(
                    f"{label} route: satisfied by awarded {deg_ok.get('level')} {deg_ok.get('subject')}"
                    + (f" and ≈{comm:.1f} commercial {domain} years." if need else ".")
                )
                if met_route is None:
                    met_route = {"route": route, "degree": deg_ok, "years": comm if need else None}
                continue
            partial = True
            short_notes.append(f"{level} degree met but commercial experience ≈{comm:.1f} years is below {need}")
            notes.append(
                f"{label} route: degree requirement met by awarded {deg_ok.get('level')} {deg_ok.get('subject')}, "
                f"but relevant professional experience ≈{comm:.1f} commercial years is below {need} "
                f"(independent/freelance ≈{indep:.1f} years is not counted as salaried professional tenure)."
            )
            continue
        if deg_prog:
            short_notes.append(f"{level} degree in progress / not yet awarded — not counted as obtained")
            notes.append(
                f"{label} route: {deg_prog.get('level')} {deg_prog.get('subject')} is in progress / not yet awarded "
                f"— it is not counted as an obtained diploma"
                + (f"; commercial {domain} experience ≈{comm:.1f} years is also below {need}." if need else ".")
            )
            continue
        other = next((d for d in obtained if d.get("level") == level), None)
        years_short = ""
        if need is not None and comm < need:
            years_short = (
                f" Commercial {domain} experience ≈{comm:.1f} years is below {need}"
                f" (freelance/independent ≈{indep:.1f} years is not counted as salaried professional tenure)."
            )
        if other:
            short_notes.append(
                f"{level} awarded in a different subject"
                + (f" and commercial experience ≈{comm:.1f} years is below {need}" if need is not None and comm < need else "")
            )
            notes.append(
                f"{label} route: awarded {other.get('level')} {other.get('subject')} does not match the stated "
                f"subject field ({parsed.get('subject_text') or ', '.join(groups)}).{years_short}"
            )
        else:
            short_notes.append(f"no {level} degree held")
            notes.append(f"{label} route: not held (no awarded {level} degree in the chosen CV).{years_short}")
    if met_route:
        d = met_route["degree"]
        q = d.get("evidence_quote") or (exp_quote if met_route["route"].get("min_years") else None)
        if not q and exp_quote:
            q = exp_quote
        # If the satisfying route depended on years, cite the experience quote too.
        rationale = "Alternative qualification routes checked: " + " ".join(notes)
        return {
            "status": "VERIFIED_MATCH", "evidence_quote": q, "evidence_source": "cv" if q else "none",
            "rationale": rationale[:700], "compensable": True, "confidence": "high",
            "route_block": False,
        }
    status = "HARD_BLOCK" if category == "A" and not partial else (
        "PARTIAL_MATCH" if partial and category != "D" else
        ("CONFIRMED_GAP" if category != "A" else "HARD_BLOCK")
    )
    if category == "D" and status == "HARD_BLOCK":
        status = "CONFIRMED_GAP"
    if category == "A" and partial:
        # For a critical eligibility alternative, those already fully met are
        # verified; a shortfall on every remaining route is still a hard block.
        status = "HARD_BLOCK"
    quote = None
    if in_progress:
        quote = in_progress[0].get("evidence_quote")
    if not quote and obtained:
        quote = obtained[0].get("evidence_quote")
    rationale = (
        "No permitted qualification/experience route is met: " + "; ".join(short_notes) + ". "
        + " ".join(notes)
        + (f" In-progress degree {in_progress[0].get('level')} {in_progress[0].get('subject')} is not yet awarded."
           if in_progress else "")
    )
    return {
        "status": status,
        "evidence_quote": quote, "evidence_source": "cv" if quote else "none",
        "rationale": rationale[:700],
        "compensable": False if category == "A" else bool(partial),
        "confidence": "high", "route_block": True,
    }


def _match_degree(text: str, profile: dict[str, Any], *, category: str) -> dict[str, Any]:
    routes = _parse_degree_routes(text)
    if routes:
        parsed_routes = _degree_requirement_parse(text)
        res = _match_degree_routes(routes, parsed_routes, profile, category=category)
        res["parsed"] = parsed_routes
        return res
    parsed = _degree_requirement_parse(text)
    obtained = [d for d in profile.get("degrees") or [] if d.get("obtained")]
    in_progress = [d for d in profile.get("degrees") or [] if not d.get("obtained")]
    levels = parsed["levels"]
    groups = parsed["groups"]
    matched_degree = None
    level_ok = False
    for d in obtained:
        dl = d.get("level")
        if dl == "doctorate" and ("doctorate" in levels or "master" in levels):
            ok = True
        else:
            ok = dl in levels
        if not ok:
            continue
        if "any" in groups:
            matched_degree = d
            level_ok = True
            break
        subj = norm_text(d.get("subject") or "").lower()
        for g in groups:
            keys = _DEGREE_SUBJECT_GROUPS.get(g, [])
            if g == "geology":
                keys = ["geolog", "geological", "geoscience", "earth science", "earth sciences", "geophysics", "geophysical"]
            if any(k in subj for k in keys):
                matched_degree = d
                level_ok = True
                break
        if matched_degree:
            break
    if matched_degree:
        return {
            "status": "VERIFIED_MATCH", "evidence_quote": matched_degree.get("evidence_quote"),
            "evidence_source": "cv",
            "rationale": f"Awarded {matched_degree.get('level')} degree in {matched_degree.get('subject')} satisfies the stated degree requirement.",
            "compensable": True, "confidence": "high",
        }
    # No direct degree match. Only an explicit equivalent-experience/portfolio
    # alternative can rescue a different subject/level; "or related field" does
    # not make Engineering/CS interchangeable with Geology.
    eng_groups = bool(set(groups) & {"engineering", "mechanical", "electrical", "petroleum", "chemical", "civil", "geotechnical"})
    data_groups = bool(set(groups) & {"computer_science", "data"})
    if parsed["experience_alt"] and not eng_groups:
        if data_groups:
            yrs = _years_from_profile(profile, "software")
            total = yrs["commercial_years"] + yrs["independent_years"]
            strong = total >= 2.0 or yrs["commercial_years"] >= 1.0
        elif any(g in ("geology", "geotechnical", "science", "stem") for g in groups):
            yrs = _years_from_profile(profile, "geology")
            total = yrs["commercial_years"]
            strong = total >= 1.0
        else:
            strong = False
        quote = _relevant_experience_quote(profile, groups)
        if strong and quote:
            return {
                "status": "VERIFIED_MATCH", "evidence_quote": quote, "evidence_source": "cv",
                "rationale": (
                    "Degree subject/level is not a direct match"
                    + (f" (in-progress degree is not awarded: {', '.join(d.get('subject') or '' for d in in_progress[:1])})" if in_progress else "")
                    + "; the advert explicitly accepts equivalent professional experience or a strong portfolio, and the chosen CV evidences that alternative route."
                ),
                "compensable": True, "confidence": "medium",
            }
        if quote:
            return {
                "status": "TRANSFERABLE_MATCH", "evidence_quote": quote, "evidence_source": "cv",
                "rationale": "Degree subject/level is not a direct match; the advert allows an equivalent-experience/portfolio route, but the alternative evidence is limited — confirm acceptance.",
                "compensable": True, "confidence": "medium",
            }
        return {
            "status": "UNKNOWN", "evidence_quote": None, "evidence_source": "none",
            "rationale": "Flexible equivalent-experience/portfolio route is stated, but the alternative evidence was not verified in the chosen CV.",
            "compensable": True, "confidence": "low",
        }
    # Strict or technical-family mismatch
    strict = (not parsed["flexible"]) or (eng_groups and not parsed["experience_alt"])
    status = "HARD_BLOCK" if (category == "A" and strict) else "CONFIRMED_GAP"
    if parsed["flexible"] and not strict:
        status = "CONFIRMED_GAP"
    return {
        "status": status,
        "evidence_quote": (obtained[0].get("evidence_quote") if obtained else (in_progress[0].get("evidence_quote") if in_progress else None)),
        "evidence_source": "cv" if (obtained or in_progress) else "none",
        "rationale": (
            f"Required degree: {', '.join(sorted(levels))} in {parsed['subject_text'] or 'specified subject'}"
            + (f"; candidate holds {', '.join(str(d.get('level')) + ' ' + str(d.get('subject')) for d in obtained)}" if obtained else "; no awarded degree found")
            + (f"; in-progress degree is not yet obtained ({', '.join(d.get('subject') or '' for d in in_progress[:1])})" if in_progress else "")
            + (
                "; the advert's 'related field' wording does not make a different technical discipline equivalent."
                if strict and parsed["flexible"] else
                ("; no related-field or equivalent-experience alternative is stated." if strict else "; the stated related-field/experience alternative is not satisfied by the chosen CV.")
            )
        ),
        "compensable": bool(parsed["flexible"] and not strict),
        "confidence": "high",
    }


def _degree_row(text: str, profile: dict[str, Any]) -> dict[str, Any]:
    parsed = _degree_requirement_parse(text)
    routes = _parse_degree_routes(text)
    is_pref = bool(re.search(r"\b(?:preferred|desirable|advantageous|nice\s+to\s+have)\b", text, re.I))
    probe = _match_degree(text, profile, category="D" if is_pref else ("A" if routes else "B"))
    eng_groups = bool(set(parsed["groups"]) & {"engineering", "mechanical", "electrical", "petroleum", "chemical", "civil", "geotechnical"})
    strict = (not parsed["flexible"]) or (eng_groups and not parsed["experience_alt"])
    if probe["status"] == "VERIFIED_MATCH":
        category = "D" if is_pref else "B"
        status = "VERIFIED_MATCH"
        rationale = probe["rationale"]
        comp = True
    elif routes and probe.get("route_block"):
        category = "D" if is_pref else "A"
        status = "CONFIRMED_GAP" if is_pref else "HARD_BLOCK"
        rationale = probe["rationale"]
        comp = bool(probe.get("compensable")) and is_pref
    elif strict:
        category = "A"
        status = "HARD_BLOCK"
        rationale = probe["rationale"]
        comp = False
    else:
        category = "B"
        status = probe["status"]
        rationale = probe["rationale"]
        comp = bool(probe.get("compensable"))
    label_parts = []
    lv = parsed["levels"]
    token_match = re.search(r"\b(BSc|MSc|MEng|BEng|PhD)\b", norm_text(text), re.I)
    if len(lv) == 1 and token_match:
        label_parts.append(token_match.group(1))
    elif "bachelor" in lv and "master" in lv:
        label_parts.append("Bachelor's or Master's degree")
    elif "master" in lv:
        label_parts.append("Master's degree")
    elif "doctorate" in lv:
        label_parts.append("Doctorate")
    else:
        label_parts.append("Bachelor's degree")
    subject = parsed["subject_text"].strip(" .,;:-")
    subject = " ".join(
        w if w.lower() in ("or", "and", "of", "with", "for") else (w[:1].upper() + w[1:])
        for w in subject.split()
    )
    normalized = " ".join(label_parts) + (f" in {subject[:70]}" if subject and subject != "any" else "")
    if parsed["flexible"]:
        normalized += " (alternative route stated)" if parsed["experience_alt"] else " (related-field route stated)"
    return {
        "type": "degree",
        "original_text": norm_text(text),
        "normalized": normalized,
        "category": category,
        "status": status,
        "evidence_quote": probe.get("evidence_quote"),
        "evidence_source": probe.get("evidence_source") or "none",
        "rationale": rationale,
        "compensable": comp,
        "compensability": "Alternative route may compensate; confirm." if parsed["flexible"] and category != "A" else "Strict academic eligibility requirement.",
        "confidence": probe.get("confidence") or "medium",
        "job_significance": "critical eligibility" if category == "A" else "core qualification",
    }


# ---------------------------------------------------------------------------
# language / clearance / RTW helpers
# ---------------------------------------------------------------------------

def _candidate_language(profile: dict[str, Any], name: str) -> dict[str, Any] | None:
    for l in profile.get("languages") or []:
        if l.get("name", "").lower() == name.lower():
            return l
    return None


def _lang_level_rank(prof: str | None) -> int:
    """CEFR-like rank: A1=1..C2=6, native=6 (never treat B2 as C1)."""
    p = (prof or "").lower()
    if "native" in p or "mother tongue" in p or "c2" in p:
        return 6
    if "c1" in p:
        return 5
    if "fluent" in p or "advanced" in p:
        return 5
    if "b2" in p or "upper-intermediate" in p or "upper intermediate" in p:
        return 4
    if "working" in p or "proficient" in p:
        return 4
    if "b1" in p or "intermediate" in p:
        return 3
    if "a2" in p:
        return 2
    if "basic" in p or "elementary" in p or "a1" in p:
        return 1
    return 0


def _formal_language_requirement(text: str) -> bool:
    """True only for a formal CEFR level or recognised language exam score."""
    return bool(re.search(
        r"\b(?:cefr\s*)?[abc][12]\b|\b(?:ielts|toefl|toeic|cambridge|pte|duolingo)\b",
        text, re.I,
    ))


def _match_language_unit(text: str, profile: dict[str, Any], *, category: str) -> list[dict[str, Any]]:
    t = norm_text(text)
    low = t.lower()
    m = re.search(
        r"(?:fluency|fluent|proficien\w*)\s+in\s+([A-Za-z]+)\s+and\s+one\s+of\s+the\s+following\s+languages\s*:?\s*([A-Za-z ,]+)",
        t, re.I,
    )
    if m:
        primary = m.group(1).title()
        alts = [x.title() for x in _LANG_RE.findall(m.group(2))]
        alts = [a for a in alts if a.lower() != primary.lower()]
        rows: list[dict[str, Any]] = []
        if primary.lower() in [x.lower() for x in _LANG_NAMES]:
            rows.append(_language_row(t, primary, "fluent", profile, category="A", alternatives=None))
        if alts:
            alt_row = _language_row(t, "one of", "fluent", profile, category="A", alternatives=alts)
            alt_row["normalized"] = "Fluency in one of: " + ", ".join(alts)
            rows.append(alt_row)
        if rows:
            return rows
    m2 = re.search(r"one\s+of\s+the\s+following\s+languages\s*:?\s*([A-Za-z ,]+)", t, re.I)
    if m2:
        alts = [x.title() for x in _LANG_RE.findall(m2.group(1))]
        if alts:
            row = _language_row(t, "one of", "fluent", profile, category="A", alternatives=alts)
            row["normalized"] = "Fluency in one of: " + ", ".join(alts)
            return [row]
    langs = list(dict.fromkeys(x.title() for x in _LANG_RE.findall(t)))
    if not langs:
        return []

    def _level_for(name: str) -> str:
        pos = low.find(name.lower())
        window = low[max(0, pos - 25):pos + len(name) + 35] if pos >= 0 else low
        if re.search(r"\b(?:native|mother\s+tongue)\b", window):
            return "native"
        if re.search(r"\b(?:fluent|fluency)\b", window):
            return "fluent"
        if re.search(r"\b(?:advanced|c1|c2)\b", window):
            return "advanced"
        if re.search(r"\b(?:upper[-\s]?intermediate|working\s+(?:proficiency|knowledge)|proficient|intermediate|b2|c1)\b", window):
            return "upper-intermediate"
        if re.search(r"\b(?:basic|elementary|conversational|a1|a2|b1)\b", window):
            return "basic"
        return "mentioned"

    # Alternate languages joined by "or" are alternatives; otherwise cumulative.
    if len(langs) > 1 and re.search(r"\bor\b", low) and not re.search(r"\band\b", low):
        level = _level_for(langs[0])
        row = _language_row(t, "one of", level, profile, category=category, alternatives=langs)
        row["normalized"] = f"Language requirement: one of {', '.join(langs)}"
        return [row]
    return [_language_row(t, lang, _level_for(lang), profile, category=category, alternatives=None) for lang in langs]


def _language_row(text: str, primary: str, level: str, profile: dict[str, Any], *,
                  category: str, alternatives: list[str] | None) -> dict[str, Any]:
    original = norm_text(text)
    formal = _formal_language_requirement(original)
    ev_status = "CONFIRMED_GAP"
    quote = None
    source = "none"
    rationale = ""
    compensable = False

    def _assess(lang_name: str, l: dict[str, Any]) -> None:
        nonlocal ev_status, rationale, compensable, quote, source
        prof = l.get("proficiency")
        rank = _lang_level_rank(prof)
        quote, source = l.get("evidence_quote"), "cv"
        if level in ("fluent", "advanced"):
            if rank >= 5:
                ev_status = "VERIFIED_MATCH"
                rationale = f"{lang_name} ({prof}) meets the required {level} level."
            elif formal:
                ev_status, compensable = "CONFIRMED_GAP", False
                rationale = (
                    f"{lang_name} formal requirement ({level}, CEFR/test level specified in the advert) "
                    f"is above the confirmed {prof} level in the CV/profile."
                )
            elif rank >= 3:
                # Vague "Advanced/Fluent English" is not a formal CEFR C1 bar.
                ev_status, compensable = "UNKNOWN", True
                rationale = (
                    f"{lang_name} is evidenced at {prof} (professional working proficiency, B2); "
                    f"the advert asks for '{level}' without a formal CEFR/test level — "
                    "confirm employer assessment; do not treat B2 as automatic failure."
                )
            else:
                ev_status, compensable = "UNKNOWN", True
                rationale = (
                    f"{lang_name} is evidenced at {prof}; advert asks for vague '{level}' without formal CEFR/test — "
                    "confirm employer requirement."
                )
        elif level == "native":
            if rank >= 6:
                ev_status, compensable = "VERIFIED_MATCH", True
                rationale = f"{lang_name} ({prof}) meets the native/mother-tongue requirement."
            else:
                ev_status, compensable = "CONFIRMED_GAP", False
                rationale = f"{lang_name} native/mother-tongue level required; CV evidences {prof}."
        elif level in ("working", "upper-intermediate", "proficient"):
            need = 4
            if rank >= need:
                ev_status, compensable = "VERIFIED_MATCH", True
                rationale = f"{lang_name} ({prof}) meets the required professional working level."
            elif rank == need - 1:
                ev_status, compensable = "PARTIAL_MATCH", True
                rationale = f"{lang_name} is evidenced at {prof}; required working/upper-intermediate level — confirm employer accepts."
            else:
                ev_status, compensable = "CONFIRMED_GAP", False
                rationale = f"{lang_name} level ({prof}) is below the required working/upper-intermediate level."
        elif level == "intermediate":
            if rank >= 3:
                ev_status, compensable = "VERIFIED_MATCH", True
                rationale = f"{lang_name} ({prof}) meets the intermediate requirement."
            elif rank == 2:
                ev_status, compensable = "PARTIAL_MATCH", True
                rationale = f"{lang_name} ({prof}) is near the intermediate requirement — confirm employer accepts."
            else:
                ev_status, compensable = "CONFIRMED_GAP", False
                rationale = f"{lang_name} ({prof}) is below the intermediate requirement."
        elif level == "basic":
            if rank >= 1:
                ev_status, compensable = "VERIFIED_MATCH", True
                rationale = f"{lang_name} ({prof}) meets the basic language requirement."
            else:
                ev_status, compensable = "CONFIRMED_GAP", False
                rationale = f"{lang_name} language requirement not evidenced."
        else:  # mentioned / unspecified level
            if rank >= 3:
                ev_status, compensable = "VERIFIED_MATCH", True
                rationale = (
                    f"{lang_name} ({prof}) evidenced; advert mentions {lang_name} without a formal level — "
                    "confirm only if the employer requires a specific assessment."
                )
            else:
                ev_status, compensable = "UNKNOWN", True
                rationale = f"{lang_name} mentioned in the advert; candidate proficiency is not clearly evidenced — confirm."

    if alternatives:
        cands = []
        for alt in alternatives:
            l = _candidate_language(profile, alt)
            if l:
                cands.append((alt, l))
        if cands:
            alt, l = cands[0]
            _assess(alt, l)
            if ev_status == "VERIFIED_MATCH":
                rationale = f"Candidate language {alt} ({l.get('proficiency')}) meets the alternative list. " + rationale
        else:
            any_lang = next((l for l in profile.get("languages") or [] if l.get("name")), None)
            if any_lang:
                quote, source = any_lang.get("evidence_quote"), "cv"
            rationale = (
                f"Required one of {', '.join(alternatives)}; chosen CV/profile evidences only "
                f"{', '.join(l.get('name', '') for l in profile.get('languages') or [])} — confirmed language gap."
            )
            ev_status, compensable = ("HARD_BLOCK" if category == "A" else "CONFIRMED_GAP"), False
    else:
        l = _candidate_language(profile, primary)
        if not l:
            any_lang = next((l2 for l2 in profile.get("languages") or [] if l2.get("name")), None)
            if any_lang:
                quote, source = any_lang.get("evidence_quote"), "cv"
            rationale = f"{primary} language requirement not evidenced in chosen CV/profile."
            ev_status, compensable = ("HARD_BLOCK" if category == "A" else "CONFIRMED_GAP"), False
        else:
            _assess(primary, l)
    if category == "A" and ev_status in ("CONFIRMED_GAP", "HARD_BLOCK"):
        ev_status = "HARD_BLOCK"
    if alternatives:
        label = f"Fluency in one of: {', '.join(alternatives)}"
    else:
        level_label = level
        if level in ("fluent", "advanced") and not formal:
            level_label = f"{level}, no formal CEFR/test specified"
        label = f"{primary} language requirement ({level_label})"
    return {
        "type": "language",
        "original_text": original,
        "normalized": label,
        "category": category,
        "status": ev_status,
        "evidence_quote": quote,
        "evidence_source": source,
        "rationale": rationale,
        "compensable": compensable,
        "compensability": "Not compensable before start (mandatory language eligibility)." if not compensable else "Confirm accepted proficiency level.",
        "confidence": "high" if formal or ev_status == "VERIFIED_MATCH" else "medium",
        "job_significance": "critical eligibility" if category == "A" else "core requirement",
    }


# ---------------------------------------------------------------------------
# deterministic requirement extraction
# ---------------------------------------------------------------------------

_DES_RE = re.compile(
    r"\b(desirable|desired|preferred|preferable|nice to have|advantageous|beneficial|helpful|"
    r"a plus|an advantage|is a bonus|strong plus|big plus|great plus|not required but)\b", re.I,
)
_MAND_RE = re.compile(
    r"\b(essential|required|requirement|requirements|must have|must|mandatory|minimum|you will need|"
    r"you(?:'ll| will) need|need to have|qualifications?|proven|demonstrable|at least|minimum of)\b",
    re.I,
)
_REQ_CUE_RE = re.compile(
    r"\b(degree|bsc|msc|meng|beng|bachelor|master|phd|qualification|equivalent|"
    r"\d+\+?\s*years?|years?\s+(?:of\s+)?(?:relevant\s+|professional\s+|industry\s+)?experience|"
    r"experience|proficiency|proficient|fluent|fluency|language|right to work|"
    r"authorized to work|authorised to work|visa sponsorship|dbs|clearance|driving licen[cs]e|"
    r"licence|license|certification|chartered|cgeol|ceng|knowledge of|understanding of|"
    r"familiarity with|exposure to|willingness|ability to|skilled in|competent in|"
    r"programming ability|hands-on programming|prior exposure|introductory understanding|"
    r"basic experience|some understanding|training provided|full training|licensed|degree in|"
    r"major in|looking for candidates|only\s+open\s+to|not\s+open\s+to|work\s+rights?|citizens?|"
    r"must\s+already\s+be\s+based|applicant\s+location\s+requirement)\b",
    re.I,
)
_SOFT_RE = re.compile(
    r"\b(attention\s+to\s+detail|collaborat|communicat|curious|eager\s+to\s+learn|motivated|"
    r"problem[-\s]solving|logical,?\s+structured|analytical|proactive|ownership|coachability|"
    r"openness\s+to\s+feedback|teamwork|reliable\s+systems|eagerness|willingness\s+to\s+learn|"
    r"user[-\s]?focused|cares\s+about|passionate|empathy|people\s+services)\b",
    re.I,
)
_SKIP_RE = re.compile(
    r"\b(equal opportunit|diversity|privacy policy|terms and conditions|disclaimer|salary advertised|"
    r"advertised is a guideline|offered remuneration|apply for this job|back to last search|"
    r"recruitment limited acts|employment agency|employment business|cookie|"
    r"we are committed to|sustainability|health and safety responsibilities you are expected|"
    r"background checks|we are an equal|reference:\s*[A-Z0-9]{4,}|employee growth|"
    r"applicant education|applicant seniority|hiring insights|chart with|data ranges|"
    r"created with highcharts|set alert|similar jobs|unlock hiring|easy apply|premium free trial|"
    r"people you can reach out to|meet the hiring team|job poster|responses managed|"
    r"safety always matters|you are expected to work safely|committed to providing equal|"
    r"reasonable accommodation during any stage|contact us|chat with us|click here|"
    r"believes in offering our people|fulfilling and inclusive|workplace where|employee selection process|"
    r"pre-employment testing|accommodation request|privacy notice|application process|equal employment|"
    r"early-career role spanning|with up to (?:five|\d+) years|candidates with more qualifications|"
    r"set alert|similar jobs|keywords:|about the company|"
    r"our people|our clients|our customers|our goal is simple|our approach combines|"
    r"satisfactory disclosure|disclosure and barring|barring service|social housing sector appointment|"
    r"competence and conduct standard|may require specific qualifications|study towards a professional qualification|"
    r"working towards accreditation|disability confident|advanced employer for investing|"
    r"click apply|apply now|previously worked|previous industry experience isn|"
    r"you don't tick every box|tick every box|excited but worry|doesn't exactly align|"
    r"no offshore allowance|allowance or visa sponsorship stated|visa sponsorship stated|"
    r"candidates with transferable.*encouraged to apply|willing to learn are also encouraged)\b",
    re.I,
)
_BENEFIT_SKIP_RE = re.compile(
    r"^(?:benefits?|salary|package|holiday|leave|pension|private healthcare|healthcare|bupa|life insurance|"
    r"cycle to work|bonus|equity|perks|why join|what we offer|we offer|about the|the company|"
    r"location|contract|hours|rate of pay|working conditions|reference|keywords)\b",
    re.I,
)
_DUTY_START_RE = re.compile(
    r"^(?:you will (?:work|gain|receive|help|be|support|assist|build|design|develop|contribute|collaborate|"
    r"participate|troubleshoot|create|write|play|join|learn|have the opportunity|report|manage)|"
    r"assist in|help (?:build|us|develop)|support the|work (?:closely|with|across)|contribute to|"
    r"design and|develop |build |create |collaborate with|participate in|troubleshoot |write clean|"
    r"operate |maintain |ensure |provide |manage |process,|transform |deploy |monitor |lead daily|"
    r"you(?:'ll| will) be (?:responsible|working|building|developing)|turn ideas|connect systems|"
    r"identify opportunities|working alongside|support design|build integrations|build and execute)\b",
    re.I,
)

_NEG_EXPERIENCE_RE = re.compile(
    r"\b(?:no\s+(?:previous\s+|prior\s+)?(?:professional\s+|formal\s+|industry\s+)?experience\s+"
    r"(?:is\s+)?(?:required|needed|necessary)|no\s+(?:previous\s+)?experience\s+(?:required|needed)|"
    r"experience\s+(?:is\s+)?(?:not\s+(?:required|essential|necessary)|isn't\s+(?:required|essential))|"
    r"not\s+required\s+but\s+(?:a\s+)?(?:strong\s+)?(?:plus|bonus))\b",
    re.I,
)

# Heading patterns: (section, regex). Applied case-insensitively with a guard
# that a heading must be followed by a colon/dash/capital/digit/end (so ordinary
# prose like "the role combines..." is not treated as a heading).
_HEADING_SPECS: list[tuple[str, str]] = [
    ("requirements", r"Requirements\s+added\s+by\s+the\s+job\s+poster"),
    ("requirements", r"What\s+You\s+Bring\s+To\s+The\s+Role|What\s+you\s+bring|What\s+we(?:'re|\s+are)\s+looking\s+for"),
    ("requirements", r"Who\s+we(?:'re|\s+are)\s+looking\s+for|Who\s+you\s+are|What\s+we\s+expect"),
    ("requirements", r"Basic\s+Qualifications?|Minimum\s+Requirements?"),
    ("requirements", r"Education\s+and\s+experience|Skills\s+and\s+experience|Experience\s+and\s+skills|(?:Essential\s+)?Qualifications?\s+(?:and|&)\s+Experience"),
    ("requirements", r"Person\s+Specification|Person\s+Spec|The\s+Person|Candidate\s+profile|About\s+you|Core\s+Capabilities|Skills,\s*Qualifications\s*&\s*Experience|Training,\s*Qualifications\s*&\s*Experience|To\s+be\s+considered\s+for[^:]{0,80}:"),
    ("requirements", r"Essential\s+(?:Criteria|Requirements?|Skills)|Technical\s+foundations|Personal\s+qualities|Personal\s+Attributes|What\s+you(?:'ll|\s+will)\s+(?:bring|need)|Technical\s+skills|Critical\s+skills|Experience\s*&\s*approach"),
    ("requirements", r"You(?:'ll|\s+will)\s+need|Qualifications?|Requirements?|Required\s*:|"
                     r"What\s+(?:do\s+)?(?:we|they)\s+need\s+from\s+you|What\s+will\s+you\s+bring"),
    ("desirable", r"Desirable\s+(?:Skills|Criteria|Qualifications|Knowledge|Experience)|Desirable\s*[:]|Nice\s+to\s+have|Advantageous\s*[:]|Preferred\s+Qualifications?|It\s+would\s+(?:also\s+)?be\s+great\s+if\s+you\s+have|It\s+would\s+be\s+(?:great|advantageous)\s+if|Great\s+if\s+you\s+have"),
    ("duties", r"Key\s+Responsibilities|Responsibilities|What\s+you(?:'ll|\s+will)\s+do|What\s+you(?:'ll|\s+will)\s+be\s+doing"),
    ("duties", r"Job\s+Objective|Main\s+duties|Key\s+duties|Role\s+overview|Day[-\s]to[-\s]day|The\s+Role\s*[:]|"
               r"What\s+will\s+your\s+(?:typical\s+)?day\s+look\s+like|"
               r"What\s+does\s+a\s+(?:typical\s+)?day\s+look\s+like|A\s+typical\s+day"),
    ("about", r"Health\s+and\s+Safety\s+Responsibilities|Diversity\s+Statement|Sustainability|About\s+MJ\s+Quinn"),
    ("about", r"About\s+the\s+company|About\s+the\s+job|About\s+the\s+role|About\s+us|Who\s+we\s+are|The\s+company"),
    ("about", r"Our\s+technology\s+landscape|You\s+will\s+gain\s+practical\s+experience|What\s+we\s+offer|Benefits?|"
              r"What\s+will\s+you\s+get\s+from\s+us|What's\s+in\s+it\s+for\s+you|What’s\s+in\s+it\s+for\s+you"),
    ("about", r"Department\s+overview|The\s+opportunity|Working\s+conditions|Terms\s+and\s+Conditions|Why\s+join|Your\s+Impact|Purpose\s*&\s*Scope|Our\s+Commitment"),
]


def _heading_regex() -> re.Pattern:
    alts = []
    for kind, pat in sorted(_HEADING_SPECS, key=lambda x: -len(x[1])):
        alts.append(f"(?P<h{len(alts)}_{kind}>(?:{pat}))")
    # Ordering by length keeps group names unique; kind resolved separately below.
    return re.compile(
        r"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z]))(?i:(?:" + "|".join(alts) + r"))(?=\s*(?:[:•\-–—?]|[A-Z0-9]|$))"
    )


_HEADING_COMBINED_RE = None


def _heading_kind(matched_text: str) -> str:
    for kind, pat in _HEADING_SPECS:
        if re.fullmatch(pat, matched_text, re.I):
            return kind
    # group names encode kind; fallback substring
    low = matched_text.lower()
    if any(k in low for k in ("desirable", "nice to have", "advantageous")):
        return "desirable"
    if any(k in low for k in ("responsib", "what you", "duties", "the role", "job objective", "day-to-day")):
        return "duties"
    if any(k in low for k in ("about", "benefits", "company", "why join", "technology landscape", "what we offer")):
        return "about"
    return "requirements"


def _split_sentences_preserve(line: str) -> list[str]:
    line = line.strip()
    if not line:
        return []
    # Flattened bullet lists often join sentences with spaces only, e.g.
    # "...AWS) Experience working with Azure data platforms ... Strong analytical ...".
    line = "\x00".join(re.split(
        r"(?<=\s)(?=(?:Experience|Strong|Understanding|Excellent|Ability|Able|Knowledge|Awareness|"
        r"Desirable|Technical\s+skills|Proven|Demonstrable|Experience\s*&\s*approach)\b)",
        line,
    ))
    # Split jammed bullet starts such as "equipmentBackground in offshore..." without
    # inserting characters (quotes must remain verbatim substrings of the source).
    line = "\x00".join(re.split(
        r"(?<=[a-z])(?=(?:Experience|Background|Willingness|Strong|Years|Ability|Knowledge|"
        r"Understanding|Proficiency|Familiarity|Demonstrable|Proven|Excellent|Good|Must|Hold|"
        r"Previous|Prior|Hands[\s-]on|Practical|Relevant|Commercial|Professional|Curious|Motivated|"
        r"Collaborative|Attention)\b)",
        line,
    ))
    # Protect dotted technology names (.NET, Node.js, Vue.js, ASP.NET) from
    # sentence splitting before splitting on full stops.
    protected = re.sub(
        r"(?i)(?<![a-z0-9])(\.net|node\.js|vue\.js|next\.js|nuxt\.js|asp\.net|react\.js)",
        lambda m: m.group(1).replace(".", "\x01"), line,
    )
    # Works for flattened LinkedIn text where bullets have no whitespace after "."
    parts = re.split(r"(?<=[.!?])\s*(?=[A-Z0-9\"'‘(])", protected)
    parts = [p.replace("\x01", ".") for p in parts]
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if ";" in p and len(p) > 55 and re.search(r"\b(?:essential|required|must|qualification|experience|degree|right to work|licen[cs]e)\b", p, re.I):
            clauses = [c.strip(" .;:-") for c in p.split(";") if c.strip(" .;:-")]
            out.extend(c for c in clauses if len(c) >= 8)
        else:
            out.append(p.strip(" .;:-"))
    cleaned = []
    for x in out:
        for piece in x.split("\x00"):
            piece = piece.strip(" .,;:-")
            if len(piece) >= 6:
                cleaned.append(piece)
    return cleaned


def _iter_units_with_sections(desc: str) -> list[tuple[str, str]]:
    global _HEADING_COMBINED_RE
    if _HEADING_COMBINED_RE is None:
        _HEADING_COMBINED_RE = _heading_regex()
    text = norm_text(desc).replace("•", " \n ").replace("·", " \n ").replace("’", "'")
    # First split lines/bullets, then locate headings within each line.
    result: list[tuple[str, str]] = []
    section = "unknown"
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        headings = list(_HEADING_COMBINED_RE.finditer(line))
        if not headings:
            for u in _split_sentences_preserve(line):
                result.append((u, section))
            continue
        pos = 0
        for hm in headings:
            before = line[pos:hm.start()].strip(" .;:-")
            if before:
                for u in _split_sentences_preserve(before):
                    result.append((u, section))
            section = _heading_kind(hm.group(0))
            pos = hm.end()
        after = line[pos:].strip(" .;:-")
        if after:
            for u in _split_sentences_preserve(after):
                result.append((u, section))
    return result


def _section_for_quote(desc: str, quote: str) -> str | None:
    q = norm_key(quote)[:120]
    if not q or not desc:
        return None
    for unit, section in _iter_units_with_sections(desc):
        if q and q in norm_key(unit):
            return section
    return None


def _is_benefit_unit(unit: str) -> bool:
    low = unit.lower().strip()
    if len(low) < 8:
        return True
    if _BENEFIT_SKIP_RE.search(low) or _SKIP_RE.search(low):
        return True
    if re.search(r"\b(?:followers|employees|similar jobs|easy apply|promoted by hirer|about the company)\b", low):
        return True
    if re.search(r"£\s*\d", low) and not re.search(
        r"\b(?:clearance|right\s+to\s+work|degree|experience|must|required|essential|qualification|skills?|"
        r"salary\s+(?:is\s+)?not|per\s+year|per\s+annum|per\s+day)\b", low):
        return True
    if re.search(r"\b(?:your\s+choice\s+regarding\s+cookies|we\s+use\s+cookies|share\s+hide\s+add\s+skills|"
                 r"add\s+skills\s+to\s+your\s+profile|similar\s+jobs|create\s+profile)\b", low):
        return True
    if re.search(r"\b(?:gain\s+hands[\s-]?on\s+experience|opportunities\s+to\s+develop|kick[\s-]?start\s+your\s+career|"
                 r"fantastic\s+opportunity|excellent\s+opportunity\s+for|dissertation\s+is\s+not\s+important|"
                 r"equal\s+opportunities\s+employer|professional\s+development\s+opportunities)\b", low) and not _MAND_RE.search(unit):
        return True
    if re.search(r"\bdegree\s+apprentice\b", low) and not re.search(r"\b(?:must\s+(?:hold|have)|requires?\s+(?:a\s+)?degree|degree\s+is\s+required)\b", low):
        return True
    if re.search(r"\b(?:training\s+and\s+mentoring\s+provided|mentoring\s+provided|training\s+provided\s+for|"
                 r"training\s+and\s+career\s+progression|offers\s+training\s+and)\b", low) and not re.search(r"\b(?:must|required|essential)\b", low):
        return True
    if re.search(r"\b(?:active\s+mentoring|ongoing\s+technical\s+development|support\s+towards\s+professional\s+chartership|"
                 r"support\s+towards\s+chartership|mentoring\s*,?\s*ongoing|structured\s+mentoring|"
                 r"long-term\s+career\s+opportunities|supportive\s+(?:professional\s+)?team|more\s+information|please\s+contact|"
                 r"do\s+not\s+hesitate|get\s+in\s+touch|next\s+skills|other\s+roles|contact\s+[A-Z][a-z]+\s+[A-Z][a-z]+)\b", low):
        return True
    return False


# ---------------------------------------------------------------------------
# Requirement classification: separate real requirements from service info,
# future duties, employment conditions, employer-trained skills and benefits.
# ---------------------------------------------------------------------------
_SERVICE_INFO_RE = re.compile(
    r"(?:\brequisition\s*(?:#|no\.?|number)?\s*\d+\b|"
    r"\b(?:job|position|vacancy)\s*(?:id|ref(?:erence)?|number|#)\s*[:#]?\s*[A-Z0-9-]+\b|"
    r"\b(?:this\s+is\s+)?(?:the\s+)?entry(?:\s+level)?\s+position\s+(?:for|in)\b|"
    r"\bthis\s+is\s+(?:an?|the)\s+entry(?:\s+level)?\s+(?:position|role)\b|"
    r"\bexperience\s+level\s*[:\-]?\s*entry\b|"
    r"^\s*(?:posted|date|employment\s+type|workplace\s+type|work\s+location|job\s+family|job\s+title|"
    r"company|location|reference|job\s+reference|salary\s+range)\s*[:\-]|"
    r"\b(?:full|part)[-\s]?time\s+(?:salaried\s+)?employee\s*\.?$|"
    r"^\s*\d{1,2}\s+[A-Z][a-z]{2}\s+\d{4}\s*$|"
    r"^\s*(?:posted|date)\s+[A-Z][a-z]{2}\s+\d{1,2},?\s+\d{4}\s*\.?$|"
    r"^\s*(?:posted|date)\s+\d{4}-\d{2}-\d{2}\s*\.?$)",
    re.I,
)
_COMPANY_DESC_RE = re.compile(
    r"\b(?:about\s+(?:us|the\s+company|our\s+company|the\s+employer)|who\s+we\s+are|"
    r"our\s+(?:mission|vision|values|culture|story|history)|company\s+overview|"
    r"equal\s+opportunit(?:y|ies)(?:\s+employer)?|diversity\s+(?:and|&)\s+inclusion|"
    r"disability\s+confident|we\s+are\s+an?\s+(?:equal|global|leading)|"
    r"our\s+client\s+is\s+(?:a|an|one\s+of)\b|"
    r"they\s+are\s+(?:a|an)\s+(?:global|leading|premier|world[- ]leading)\b|"
    r"their\s+(?:leading|innovative|global|world[- ]class)\s+(?:technolog(?:y|ies)|solutions?|services?)\b|"
    r"life\s+at\s+[A-Z]|about\s+the\s+employer)\b",
    re.I,
)
_BENEFIT_CONDITION_RE = re.compile(
    r"\b(?:competitive\s+salary|salary\s*(?:is\s+)?(?:competitive|negotiable|depending|up\s+to|from|range)?|"
    r"benefits?\s*(?:package|include|offered|available)?|pension|annual\s+leave|paid\s+leave|"
    r"holiday\s+entitlement|private\s+(?:medical|healthcare|health)|health\s+insurance|"
    r"life\s+(?:assurance|insurance)|(?:annual|yearly|performance|discretionary|company|joining|signing)\s+bonus|"
    r"bonus\s+(?:scheme|package|potential|opportunity)|share\s+(?:scheme|plan)|stock\s+options|"
    r"relocation\s+(?:package|assistance|support)|visa\s+sponsorship|sponsorship\s+(?:available|provided)|"
    r"accommodation\s+(?:provided|paid|covered)|company\s+car|car\s+allowance|"
    r"wellbeing\s+programme|employee\s+discounts?|perks?|"
    r"career\s+progression|development\s+opportunities|training\s+(?:will\s+be\s+)?(?:provided|programme|program|opportunities))\b",
    re.I,
)
_WORK_CONDITION_RE = re.compile(
    r"(?:\b(?:willing(?:ness)?|able|availability|available)\s+(?:for|to)\s+(?:work\s+)?"
    r"(?:primarily\s+)?(?:offshore|on\s+rotat|rotational|in\s+(?:a\s+)?field|field[-\s]?based|"
    r"away\s+from\s+home|shifts?|nights?|weekends?|travel|relocat)|"
    r"\bwork(?:ing)?\s+(?:primarily\s+|full[-\s]?time\s+)?offshore\b|"
    r"\b(?:offshore|rotational|fifo|residential)\s+(?:rotation|rota|schedule|pattern|basis|cycle|work(?:ing)?\s+pattern)\b|"
    r"\b(?:rotational\s+basis|rotation\s+basis|rotational\s+schedule|3\s*weeks?\s+on|three\s+weeks?\s+on|"
    r"two\s+weeks?\s+on|four\s+weeks?\s+on|28\s*/\s*28|14\s*/\s*14|12[-\s]?hour\s+shifts?|"
    r"sea\s+days?|offshore\s+days?|project[-\s]dependent\s+offshore)\b|"
    r"\b(?:fly[-\s]?in[-\s]?fly[-\s]?out|\bfifo\b|\bglobally\s+mobile|mobility\s+(?:required|essential)|"
    r"must\s+be\s+(?:globally\s+)?mobile)\b|"
    r"\bfield[-\s]?based\s+operational\s+environment\b|"
    r"\b(?:willing|ability)\s+to\s+work\s+in\s+(?:a\s+)?field[-\s]?based\b|"
    r"\b(?:shift\s+work|night\s+shifts?|weekend\s+work|on[-\s]?call\s+rotation|overnight\s+stays?|working\s+away)\b|"
    r"\b(?:early[-\s]?career\s+(?:band|level|programme|program|scheme)|"
    r"up\s+to\s+(?:five|5|five\s*\(5\)|\d+)\s+years?\s+(?:of\s+)?(?:professional\s+|relevant\s+)?experience|"
    r"based\s+in\s+[A-Z][^.]{0,70}\b(?:work|office|role|hybrid|on[-\s]?site)\b))",
    re.I,
)
_FUTURE_DUTY_RE = re.compile(
    r"(?:^\s*(?:under\s+(?:strict|direct|general)\s+supervision\b|responsibilities\s+(?:are|include|will\s+include)\b|"
    r"serves?\s+as\b|performs?\s+(?:assignments|duties|tasks|work)\b|maintains?\s+(?:equipment|inventory|database|records)\b|"
    r"you\s+will\s+(?:be\s+responsible|learn|deliver|work|maintain|provide|support|assist|develop|write|build|perform|carry|ensure|help)\b|"
    r"as\s+a\s+[^.]{0,80}\byou\s+will\s+(?:be\s+)?(?:responsible|deliver|work|maintain|provide|support|assist|develop|learn|write|build|perform|carry|ensure|help)\b|"
    r"the\s+role\s+(?:will|involves)\b|day[-\s]to[-\s]day\s+(?:tasks|duties)\b)|"
    r"\bthe\s+successful\s+(?:candidate|applicant|[A-Za-z ]{2,35})\s+will\s+"
    r"(?:undertake|gain|prepare|carry|liaise|support|work|deliver|develop|complete|assist)\b|"
    r"\bresponsibilities\s+are\s+to\s+learn\b|\bmaintains?\s+equipment\s+inventory\b|\bprepares?\s+job\s+tickets?\b|"
    r"\bcompletes?\s+(?:administrative|required)\s+(?:tasks|paperwork|training)\b)",
    re.I,
)
_EXPLICIT_REQUIREMENT_RE = re.compile(
    r"\b(?:must|required|requires?|essential|mandatory|minimum|at\s+least|qualification|qualifications|"
    r"degree|diploma|bachelor|master|bsc|msc|beng|meng|phd|licen[cs]e|clearance|right\s+to\s+work|"
    r"fluent|fluency|proficien\w*|familiar(?:ity)?|working\s+knowledge|demonstrable|proven|"
    r"ability\s+to|knowledge\s+of|understanding\s+of|experience\s+(?:in|with|of)|"
    r"(?:previous|prior|relevant|demonstrable|proven)\s+experience|years?\s+(?:of\s+)?(?:relevant\s+|industry\s+|practical\s+)?(?:experience|tenure)|"
    r"\b\d+\+?\s*years?\b|at\s+least\s+\d+\s+years?)\b",
    re.I,
)
_TRAINING_PROVIDED_RE = re.compile(
    r"\b(?:training\s+(?:will\s+be\s+)?provided|full\s+training|structured\s+training|"
    r"training\s+programme|training\s+program|development\s+programme|development\s+program|"
    r"advanced\s+technical\s+training|assigned\s+well\s+site\s+development\s+programs?|"
    r"developing\s+and\s+demonstrating\s+proficiency|"
    r"will\s+(?:provide\s+training|put\s+you\s+through|sponsor)|mentoring\s+provided|"
    r"learn\s+the\s+job\s+role|learn\s+on\s+the\s+job|employer\s+(?:will\s+)?train|trainee\s+(?:role|position)|"
    r"no\s+(?:previous\s+|prior\s+)?(?:industry\s+|professional\s+)?experience\s+(?:is\s+)?(?:required|needed|necessary))\b",
    re.I,
)
_ENTRY_CONTEXT_RE = re.compile(
    r"\b(?:graduate|entry[-\s]?level|junior|trainee|apprentice(?:ship)?|associate|early[-\s]?career|"
    r"(?:field\s+(?:specialist|professional|engineer|technician|operator)|software\s+developer|"
    r"data\s+engineer|geologist|geotechnical\s+engineer|analyst|consultant)\s+(?:i|1)\b|"
    r"(?:level|grade)\s+(?:i|1)\b|"
    r"no\s+(?:previous\s+|prior\s+)?(?:industry\s+|professional\s+)?experience\s+(?:is\s+)?(?:required|needed|necessary)|"
    r"experience\s+(?:is\s+)?(?:not\s+(?:required|essential)|isn't\s+(?:required|essential))|"
    r"training\s+(?:will\s+be\s+)?provided|full\s+training|development\s+programme|graduate\s+(?:scheme|programme|program)|"
    r"advanced\s+technical\s+training|assigned\s+well\s+site\s+development\s+programs?)\b",
    re.I,
)
_HIGH_SENIORITY_TITLE_RE = re.compile(
    r"\b(?:senior|lead|principal|associate\s+director|director|head\s+of|"
    r"mid[-\s]level|intermediate|chief|deputy\s+manager|engineering\s+manager|manager)\b",
    re.I,
)


def _certificate_timing(text: str, status: str | None = None) -> str | None:
    """Certificate validity timing: before application / before start / employer/trainable / unknown."""
    low = norm_text(text).lower()
    if not re.search(
        r"\b(?:certificates?|certifications?|certified|clearance|licen[cs]e|dbs|enhanced\s+dbs|bosiet|opito|"
        r"medical|card|cscs|smsts|sssts|first\s+aid|cpr|ipaf|iwcf|iadc|h2s|confined\s+space)\b", low,
    ):
        return None
    if re.search(
        r"\b(?:(?:must\s+)?already\s+(?:hold|have|possess)|existing|active|current|valid)\b[^.]{0,50}"
        r"\b(?:certificates?|certifications?|clearance|licen[cs]e|dbs|bosiet|opito|medical|card|cscs|smsts|sssts|first\s+aid|cpr|ipaf|iwcf|iadc|h2s|confined\s+space)\b|"
        r"\b(?:existing|active|current|valid)\b[^.]{0,30}\b(?:certificates?|clearance|licen[cs]e|dbs)\b|"
        r"\b(?:before\s+(?:applying|application)|at\s+application)\b",
        low,
    ):
        return "before_application"
    if re.search(r"\b(?:before\s+(?:start|starting|commencement|joining)|prior\s+to\s+(?:start|joining)|by\s+start\s+date)\b", low):
        return "before_start"
    if _TRAINING_PROVIDED_RE.search(text) or re.search(
        r"\b(?:obtainable|willing\s+to\s+(?:obtain|undertake|work\s+towards)|"
        r"sponsor(?:ed|ship)|employer\s+(?:will\s+)?(?:provide|fund|arrange))\b", low,
    ):
        return "employer_provided_or_trainable"
    if status == "LEARNABLE_GAP":
        return "trainable_or_obtainable"
    return "unknown"


def classify_requirement_item(
    text: str,
    *,
    normalized: str | None = None,
    category: str | None = None,
    status: str | None = None,
    section: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Classify an extracted item into one of the 9 requirement categories.

    Returned keys: requirement_type, dimension (eligibility|professional|condition|excluded),
    scored (bool), in_matrix (bool), reason, certificate_timing (optional).
    """
    raw = norm_text(text)
    norm = norm_text(normalized or text)
    low = raw.lower()
    meta = {
        "requirement_type": "core_competency",
        "dimension": "professional",
        "scored": True,
        "in_matrix": True,
        "reason": "professional competency/experience requirement",
        "certificate_timing": _certificate_timing(raw, status),
    }
    def _set(rtype: str, dim: str, reason: str, **extra: Any) -> dict[str, Any]:
        meta.update({"requirement_type": rtype, "dimension": dim, "reason": reason})
        meta["scored"] = dim in ("eligibility", "professional")
        meta["in_matrix"] = dim in ("eligibility", "professional")
        meta.update(extra)
        return meta

    work_auth_restriction = bool(re.search(
        r"\b(?:work\s+authori[sz]ation|will\s+not\s+(?:provide|offer)\s+(?:work\s+authori[sz]ation|sponsorship)|"
        r"no\s+(?:visa\s+)?sponsorship|cannot\s+(?:provide|offer)\s+(?:visa\s+)?sponsorship|"
        r"sponsorship\s+(?:is\s+)?not\s+(?:available|provided)|only\s+open\s+to|not\s+open\s+to|"
        r"applicant\s+location\s+requirement|must\s+already\s+be\s+based|right\s+to\s+work|"
        r"authori[sz]ed\s+to\s+work|eligible\s+to\s+work)\b",
        raw, re.I,
    ))
    # Job title / requisition / posting metadata
    if title and (
        low == norm_text(title).lower()
        or norm.lower() == norm_text(title).lower()
    ):
        return _set("service_info", "excluded", "job title/metadata, not a requirement")
    if not work_auth_restriction and (
        _SERVICE_INFO_RE.search(raw) or _SERVICE_INFO_RE.fullmatch(norm)
    ):
        return _set("service_info", "excluded", "requisition/posting/employment metadata, not a requirement")
    if re.search(
        r"\b(?:you\s+)?(?:don'?t|do\s+not|doesn'?t|does\s+not)\s+(?:need|require)\s+"
        r"(?:\w+\s+){0,5}(?:years?|experience)\b|"
        r"\bno\s+(?:previous\s+|prior\s+|formal\s+|professional\s+|industry\s+)?"
        r"(?:years?\s+(?:of\s+)?)?experience\s+(?:is\s+)?(?:needed|required|necessary)\b|"
        r"\bno\s+years?\s+(?:of\s+)?experience\s+(?:is\s+)?(?:needed|required|necessary)\b",
        raw, re.I,
    ):
        return _set("negative_statement", "excluded", "statement explicitly says experience/years are not needed — not a requirement")
    if _COMPANY_DESC_RE.search(raw) or (
        section == "about" and not _EXPLICIT_REQUIREMENT_RE.search(raw)
    ):
        return _set("company_description", "excluded", "company/employer description, not a requirement")

    work_condition = bool(_WORK_CONDITION_RE.search(raw))
    professional_experience = bool(re.search(
        r"\b(?:experience|background|tenure|years?|worked|proven|previous|prior|expertise|knowledge\s+of)\b",
        raw, re.I,
    ))
    credential_cue = bool(re.search(
        r"\b(?:driving\s+licen[cs]e|driver'?s?\s+licen[cs]e|right\s+to\s+work|work\s+authori[sz]ation|"
        r"security\s+clearance|active\s+(?:DV|SC|CTC)|degree|diploma|bachelor|master|bsc|msc|"
        r"certificate|certification|cscs|bosiet|oguk\s+medical)\b",
        raw, re.I,
    ))
    role_band_condition = bool(re.search(
        r"\b(?:early[-\s]?career\s+(?:band|level|programme|program|scheme)|"
        r"up\s+to\s+(?:five|5|five\s*\(5\)|\d+)\s+years?\s+(?:of\s+)?(?:professional\s+|relevant\s+)?experience)\b",
        raw, re.I,
    ))
    if (role_band_condition or (work_condition and not professional_experience)) and not credential_cue:
        timing = None
        if re.search(r"\b(?:rotat|offshore|fifo|shift|field|travel|based\s+in)\b", low):
            timing = "role_condition"
        return _set("employment_condition", "condition", "role/work-arrangement condition, not a professional skill score", work_condition_timing=timing)

    explicit = bool(_EXPLICIT_REQUIREMENT_RE.search(raw))
    eligibility_cue = bool(
        re.search(
            r"\b(?:right\s+to\s+work|work\s+authori[sz]|sponsorship|clearance|licen[cs]e|"
            r"degree|diploma|bachelor|master|certificate|certification|cscs|bosiet|card|"
            r"medical|registration)\b", raw, re.I,
        )
        and re.search(r"\b(?:must|required|requires?|essential|mandatory|need|hold|possess|obtain)\b", raw, re.I)
    )
    benefit_condition = bool(_BENEFIT_CONDITION_RE.search(raw))
    professional_cue = bool(re.search(
        r"\b(?:experience|knowledge|skill|ability|degree|licen[cs]e|clearance|proficien\w*|"
        r"familiar(?:ity)?|years?|design|build|develop|analyse|analyze|engineer)\b", raw, re.I,
    ))
    training_offered = bool(_TRAINING_PROVIDED_RE.search(raw))
    cert_timing = meta.get("certificate_timing")
    if _FUTURE_DUTY_RE.search(raw) and not explicit:
        return _set("future_duty", "excluded", "future duty/responsibility without prerequisite experience requirement")
    if status == "LEARNABLE_GAP" and category != "A" and (
        training_offered
        or cert_timing in ("employer_provided_or_trainable", "trainable_or_obtainable", "before_start")
    ):
        return _set(
            "employer_trained_skill", "professional",
            "skill/certificate trainable or obtainable (employer-provided/before-start/unknown timing); not a hard prerequisite",
            employer_trained=True,
        )
    if benefit_condition and not explicit and not eligibility_cue and not work_auth_restriction and not professional_cue:
        return _set("employment_condition", "condition", "salary/benefit/relocation/visa term, not a professional competency")

    if category == "A":
        return _set("eligibility", "eligibility", "critical eligibility requirement (separate Hard Block gate)")
    if category == "D":
        if re.search(r"\bpreferred\b", low):
            return _set("preferred", "professional", "preferred/desirable requirement (D)")
        return _set("desirable", "professional", "desirable requirement (D)")
    if category == "C":
        return _set("core_competency", "professional", "supporting competency requirement (C)")
    return _set("core_competency", "professional", "core professional competency/experience requirement")


def _row_named_skills(row: dict[str, Any]) -> set[str]:
    """Named concrete skills/tools in a requirement row (excludes soft/industry traits)."""
    text = norm_text(row.get("normalized") or "")
    out = {name for name, rx in _SKILL_PATTERNS if rx.search(text) and name not in _CONCEPT_SKILL_NAMES}
    for label, rx, _cv, _l, _d in _SPECIALTY_TERMS:
        if re.search(rx, text, re.I):
            out.add(label)
    return out


def _row_concept_key(row: dict[str, Any]) -> str:
    """Canonical concept key for cross-wording duplicate detection."""
    norm = norm_text(row.get("normalized") or "").lower()
    raw = norm_text(row.get("original_text") or "").lower()
    both = f"{norm} {raw}"
    kind = str(row.get("type") or "").lower()
    if _mentions_night_work(both):
        return "condition:night"
    if row.get("category") == "A" or row.get("dimension") == "eligibility":
        if re.search(r"right\s+to\s+work|work\s+authori[sz]|eligible\s+to\s+work", both):
            m = re.search(r"\b(uk|united\s+kingdom|britain|ireland|canada|australia|singapore|"
                          r"thailand|malaysia|united\s+arab\s+emirates|uae|saudi|qatar|norway|"
                          r"new\s+zealand|south\s+africa|india|united\s+states|usa)\b", both)
            return "elig:rtw:" + (re.sub(r"\s+", "_", m.group(1)) if m else "generic")
        if re.search(r"clearance|developed\s+vetting|\bdv\b|\bsc\b|\bctc\b", both):
            m = re.search(r"\b(dv|sc|ctc)\b", both)
            return "elig:clearance:" + (m.group(1) if m else "generic")
        if re.search(r"driving\s+licen|driver'?s?\s+licen", both):
            m = re.search(r"\b(wa|western\s+australia|australian|new\s+zealand|us|usa|canadian|"
                          r"indian|uk|united\s+kingdom)\b", both)
            return "elig:licence:" + (re.sub(r"\s+", "_", m.group(1)) if m else "generic")
        if re.search(r"language|english|french|italian|spanish|swedish|german|dutch", both) and _LANG_RE.search(both):
            langs = sorted({x.lower() for x in _LANG_RE.findall(norm)}) or sorted({x.lower() for x in _LANG_RE.findall(both)})
            if re.search(r"\bone\s+of\b|\bor\b", norm):
                return "elig:language:oneof:" + ",".join(langs[:6])
            return "elig:language:primary:" + (langs[0] if langs else "generic")
        if re.search(r"degree|bachelor|master|diploma|high\s+school|bsc|msc|beng|meng|phd", both):
            lvl = []
            if re.search(r"high\s+school|secondary|diploma|hnd|hnc", both): lvl.append("vocational")
            if re.search(r"bachelor|bsc|beng|degree", both): lvl.append("bachelor")
            if re.search(r"master|msc|meng", both): lvl.append("master")
            if re.search(r"phd|doctorate", both): lvl.append("doctorate")
            return "elig:degree:" + "/".join(lvl or ["generic"])
    # Named technical skills
    skills = sorted({name.lower() for name, rx in _SKILL_PATTERNS if rx.search(norm) and name not in _CONCEPT_SKILL_NAMES})
    specialty = []
    for label, rx, _cv, _l, _d in _SPECIALTY_TERMS:
        if re.search(rx, norm, re.I):
            specialty.append(label.lower())
    if skills or specialty:
        return "skill:" + ",".join((skills + specialty)[:8])
    # Named language requirement
    if kind == "language" or re.search(r"\blanguage\b|\bfluency\b|\bfluent\b", norm):
        langs = sorted({x.lower() for x in _LANG_RE.findall(norm)}) or sorted({x.lower() for x in _LANG_RE.findall(both)})
        if langs:
            if re.search(r"\bone\s+of\b|\bor\b", norm):
                return "lang:oneof:" + ",".join(langs[:6])
            return "lang:primary:" + langs[0]
    if kind == "degree":
        parsed = _degree_requirement_parse(row.get("original_text") or norm)
        return "degree:" + "/".join(pos for pos in ("bachelor" if "bachelor" in parsed["levels"] else "",
                                                    "master" if "master" in parsed["levels"] else "",
                                                    "doctorate" if "doctorate" in parsed["levels"] else "") if pos) + ":" + ",".join(parsed["groups"])
    # Generic normalized concept
    toks = sorted({t for t in _tokens(norm) if t not in ("experience", "skills", "skill", "knowledge", "ability", "work", "working", "role", "required", "requirement", "requirements", "years") and len(t) > 2})
    return "gen:" + " ".join(toks[:8])


def _extract_years_req(unit: str) -> tuple[int, int | None, str, str] | None:
    t = norm_text(unit)
    word_nums = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
    # "X-Y years of ... experience" or "X+ years ... experience"; phrases such as
    # "up to five years" / "0-5 years" describe an upper band, not a requirement.
    pat = re.compile(
        r"\b(?:minimum(?:\s+of)?\s+|at\s+least\s+|over\s+|more\s+than\s+)?"
        r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen)"
        r"(?:\s*(?:[-–]|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)(?:'|’)?s?\s+"
        r"(?:of\s+)?(?:work\s+)?([^.;•]{0,85}?)\bexperience\b",
        re.I,
    )
    m = pat.search(t)
    if not m:
        m = re.search(
            r"\b(?:minimum(?:\s+of)?\s+|at\s+least\s+)?(\d{1,2})(?:\s*(?:[-–]|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)(?:'|’)?s?\s+"
            r"(?:of\s+)?(?:relevant\s+|professional\s+|commercial\s+|industry\s+|practical\s+|hands[-\s]on\s+|post[-\s]graduate\s+|proven\s+|UK\s+)*experience\b",
            t, re.I,
        )
    if not m:
        return None
    prefix = t[max(0, m.start() - 24):m.start()].lower()
    if re.search(r"\b(?:up\s+to|no\s+more\s+than|less\s+than|under|maximum(?:\s+of)?|0\s*[-–]\s*)\s*$", prefix):
        return None
    # "0-3 years" / "up to five years" band context
    band_ctx = t[max(0, m.start() - 12):m.end() + 12].lower()
    if re.search(r"\b0\s*[-–]\s*\d", band_ctx) or re.search(r"\bup\s+to\b", prefix):
        return None
    raw_min = m.group(1).lower()
    ymin = int(raw_min) if raw_min.isdigit() else word_nums.get(raw_min)
    if not ymin:
        return None
    ymax = None
    if m.lastindex and m.lastindex >= 2 and m.group(2) and str(m.group(2)).isdigit():
        ymax = int(m.group(2))
    full = t.lower()
    if re.search(r"software|developer|programming|javascript|python|typescript|java\b|c#|backend|full[-\s]stack|cloud|devops", full):
        domain = "software"
    elif re.search(r"data\s+(?:engineering|analyst|analytics|science|platform)|data engineer|\bdata\b", full):
        domain = "data"
    elif re.search(r"geolog|geotechnical|ground\s+investigation|offshore|geotechnical|drill|borehole|soil|field", full):
        domain = "geology"
    else:
        domain = "generic"
    return ymin, ymax, domain, norm_text(m.group(0))


def _status_for_years(profile: dict[str, Any], ymin: int, ymax: int | None, domain: str,
                      training_offered: bool = False) -> dict[str, Any]:
    if domain in ("software", "data", "geology"):
        info = _years_from_profile(profile, domain)
    else:
        info = _total_years(profile)
    comm = info["commercial_years"] or 0.0
    indep = info["independent_years"] or 0.0
    quotes = [q for q in info.get("quotes") or [] if q.get("quote")]
    q = quotes[0]["quote"] if quotes else None
    total = comm + indep
    if comm >= ymin:
        status = "VERIFIED_MATCH"
        rationale = f"Commercial {domain} experience ≈{comm:.1f} year(s) meets the {ymin}{('–' + str(ymax)) if ymax else '+'} year requirement."
        comp = True
    elif total >= ymin and comm > 0 and comm >= ymin * 0.5:
        status = "TRANSFERABLE_MATCH"
        rationale = f"Commercial {domain} tenure ≈{comm:.1f} year(s) plus independent/freelance ≈{indep:.1f} year(s) totals above {ymin}+ years; independent/freelance work is adjacent transferable evidence, not fully equivalent to salaried commercial tenure — confirm."
        comp = True
    elif total >= ymin and comm > 0:
        status = "PARTIAL_MATCH"
        rationale = f"Commercial {domain} experience ≈{comm:.1f} year(s) plus independent/freelance ≈{indep:.1f} year(s) falls short of {ymin}+ commercial years; adjacent/independent work is not equivalent to professional tenure."
        comp = True
    elif total >= ymin and comm == 0:
        status = "TRANSFERABLE_MATCH"
        rationale = f"No commercial {domain} tenure, but independent/adjacent ≈{indep:.1f} year(s) is transferable — confirm accepted."
        comp = True
    elif comm > 0:
        status = "PARTIAL_MATCH"
        shortage = ymin - comm
        rationale = f"Commercial {domain} experience ≈{comm:.1f} year(s) is below the {ymin}+ year requirement (shortfall ≈{shortage:.1f} years)."
        comp = True
    elif training_offered:
        status = "LEARNABLE_GAP"
        rationale = f"No verified {domain} commercial tenure; structured training provided, so trainable — confirm."
        comp = True
    else:
        status = "CONFIRMED_GAP"
        rationale = f"No verified {domain} experience in the chosen CV/profile for the required {ymin}+ years."
        comp = False
    return {"status": status, "evidence_quote": q, "evidence_source": "cv" if q else "none",
            "rationale": rationale, "compensable": comp, "confidence": "medium",
            "experience_years": info}


def _skill_row_from_group(unit: str, names: list[str], profile: dict[str, Any], category: str,
                          *, training_offered: bool = False, alternatives: bool = False) -> dict[str, Any]:
    ev = _best_skill_evidence(profile, names)
    primary_ev = ev
    if not primary_ev and any(n == "CPT" for n in names):
        adjacent = _best_skill_evidence(profile, ["geotechnical testing", "ground investigation"])
        if adjacent and adjacent.get("quote"):
            primary_ev = {**adjacent, "skill": "adjacent geotechnical field testing"}
    status = "CONFIRMED_GAP"
    rationale = ""
    evidence_quote = None
    evidence_source = "none"
    compensable = False
    if primary_ev and primary_ev.get("quote"):
        evidence_quote = primary_ev["quote"]
        evidence_source = "cv"
        etype = primary_ev.get("experience_type")
        types = set(primary_ev.get("types") or [])
        if etype:
            types.add(etype)
        direct_types = {"commercial_experience", "cv_skills_section", "professional_summary", "profile_declaration", "internship"}
        if "CPT" in names and "CPT" not in (primary_ev.get("types") or []) and (primary_ev.get("skill") or "").startswith("adjacent"):
            status = "TRANSFERABLE_MATCH"
            rationale = "No direct CPT/cone penetration evidence; adjacent geotechnical field testing/instrumentation/pile testing provides transferable practical experience."
            compensable = True
        elif "automated testing" in names and (primary_ev.get("skill") in ("CI/CD", "automation") or "ci/cd" in (evidence_quote or "").lower()) and not re.search(r"\b(?:automated\s+tests?|test\s+automation|unit\s+tests?|software\s+testing)\b", evidence_quote or "", re.I):
            status = "TRANSFERABLE_MATCH"
            rationale = f"{', '.join(names)} is not explicitly evidenced; CI/CD/automation experience in the chosen CV is adjacent, not direct testing evidence."
            compensable = True
        elif types & direct_types:
            status = "VERIFIED_MATCH"
            rationale = f"{', '.join(names)} evidenced in the chosen CV ({sorted(types & direct_types)[0]})."
            compensable = True
        else:
            status = "TRANSFERABLE_MATCH"
            rationale = f"Evidence exists in {primary_ev.get('skill') or ', '.join(names)} via {etype or 'CV'}; independent/academic evidence is transferable, not equivalent to commercial experience."
            compensable = True
        if alternatives and len(names) > 1 and primary_ev.get("skill") and primary_ev.get("skill") not in names:
            rationale = f"Requirement satisfied via CV evidence ({primary_ev.get('skill')}): " + rationale
        elif alternatives and len(names) > 1:
            rationale = f"Alternative requirement satisfied via {primary_ev.get('skill') or names[0]}: " + rationale
    elif training_offered:
        status = "LEARNABLE_GAP"
        rationale = f"No {', '.join(names)} evidence in the chosen CV; training is provided, so learnable — confirm."
        compensable = True
    else:
        status = "CONFIRMED_GAP"
        rationale = f"No {', '.join(names)} evidence found in the chosen CV/profile."
        compensable = False
        # Some soft/generic missing items are unknown rather than confirmed gap
        soft_terms = {"communication", "collaboration", "ownership", "willingness to learn", "problem solving", "attention to detail"}
        if any(n in soft_terms for n in names) or category == "C":
            status = "UNKNOWN"
            rationale = f"No direct {', '.join(names)} evidence found; confirm through application/profile — not assumed."
            compensable = True
    label = " or ".join(names) if alternatives else ", ".join(names)
    return {
        "type": "skill",
        "original_text": norm_text(unit),
        "normalized": f"Experience/skill: {label}",
        "category": category,
        "status": status,
        "evidence_quote": evidence_quote,
        "evidence_source": evidence_source,
        "rationale": rationale,
        "compensable": compensable,
        "compensability": (
            "Transferable/learnable — may compensate." if compensable and status in ("TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP")
            else ("Evidence present." if status == "VERIFIED_MATCH" else "No direct evidence; confirm or omit.")
        ),
        "confidence": "medium",
        "job_significance": "core professional" if category == "B" else ("supporting" if category == "C" else "desirable"),
        "alternatives": names if alternatives and len(names) > 1 else None,
    }


def _extract_skill_groups(unit: str) -> list[tuple[list[str], bool]]:
    """Return [(skill_names, is_alternative_group)] from a requirement unit."""
    found = _skill_names_in(unit)
    names = list(dict.fromkeys(n for n, _, _ in found))
    if not names:
        return []
    low = norm_text(unit).lower()
    # Alternative phrase joins e.g. "Python or JavaScript", "AWS, Azure, or GCP".
    # Only treat skills as one alternative requirement when they are locally joined
    # (a long joined-bullet unit must not turn unrelated skills into alternatives).
    if len(names) > 1:
        positions = sorted((st, en, n) for n, st, en in found)
        span = positions[-1][1] - positions[0][0]
        between = low[positions[0][0]:positions[-1][1]]
        if span <= 95 and re.search(r"\bor\b|\band/or\b|/", between) and not re.search(r"\band\b(?![^.]*\bor\b)", between):
            return [(names, True)]
        if span <= 95 and re.search(r"\bor\b|\band/or\b", between):
            return [(names, True)]
    return [([n], False) for n in names]


_SUPPORTING_SKILL_NAMES = {"MS Office", "SharePoint", "Power BI", "Excel"}

_CONCEPT_SKILL_NAMES = {
    "CPT", "offshore operations", "ground investigation", "geotechnical testing",
    "soil sampling/logging", "technical reporting", "site leadership", "leadership",
    "mentoring", "customer-facing", "collaboration", "communication", "ownership",
    "willingness to learn", "problem solving",
}


def _quote_pattern(cv_text: str, pattern: str, *, max_len: int = 260) -> str | None:
    text = norm_text(cv_text)
    m = re.search(pattern, text, re.I)
    if not m:
        return None
    q = _local_quote_around(text, m.start(), m.end(), max_len=max_len)
    return q if quote_in(q, cv_text) else None


def _concept_result(unit: str, profile: dict[str, Any], cv_text: str, name: str,
                    category: str, status: str, quote: str | None, rationale: str,
                    compensable: bool, *, concept: str | None = None, elem_type: str = "skill") -> dict[str, Any]:
    sig = {
        "cpt": "CPT / cone penetration testing experience",
        "equipment": "Practical technical/mechanical/hydraulic equipment operation",
        "offshore": "Offshore/seabed experience or willingness for offshore work",
        "offshore_pattern": "Offshore rotational/working pattern (role condition)",
        "energy": "Energy / oil & gas industry experience",
        "geotech": "Geotechnical soil/data understanding and field experience",
        "customer": "Customer-facing / consulting exposure",
        "leadership": "Technical leadership / mentoring experience",
        "soft": "Communication and collaboration",
        "soft_problem": "Analytical problem-solving",
        "soft_independent": "Independent delivery and continuous improvement",
        "willingness": "Willingness to learn / coachability",
        "detail": "Attention to detail / quality focus",
        "ownership": "Ownership, curiosity and motivation",
        "mobility": "Global mobility / travel and field-work willingness",
        "modern_tooling": "Modern programming language and standard tooling",
        "aws_services": "Hands-on AWS services (Lambda, S3, DynamoDB, CloudWatch)",
        "geotech_years": "Geotechnical/offshore operations experience",
        "generic": name,
        "background": "Relevant sector/background experience",
        "data_engineering": "Data engineering lifecycle & database solutions",
    }.get(concept or "", name)
    return {
        "type": elem_type,
        "original_text": norm_text(unit),
        "normalized": sig,
        "category": category,
        "status": status,
        "evidence_quote": quote,
        "evidence_source": "cv" if quote else "none",
        "rationale": rationale,
        "compensable": bool(compensable),
        "compensability": (
            "Transferable/trainable route may compensate; confirm."
            if compensable and status in ("TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP", "UNKNOWN")
            else ("Evidence present." if status == "VERIFIED_MATCH" else "Not evidenced / not compensable.")
        ),
        "confidence": "medium",
        "job_significance": "desirable" if category == "D" else ("supporting" if category == "C" else "core professional"),
    }


def _generic_concept_row(unit: str, profile: dict[str, Any], cv_text: str, category: str, *,
                         training_offered: bool) -> dict[str, Any] | None:
    low = norm_text(unit).lower()
    is_des = category == "D"
    # ---- AWS service breadth (desirable in MJ Quinn-style bullets) ----
    if re.search(r"\b(?:lambda|dynamodb|cloudwatch|s3)\b", low) and ("aws" in low or "services" in low):
        services = [s for s in ("lambda", "s3", "dynamodb", "cloudwatch") if re.search(rf"\b{s}\b", low)]
        present = [s for s in services if re.search(rf"\b{s}\b", cv_text, re.I)]
        q = _best_skill_evidence(profile, ["AWS"])
        quote = q.get("quote") if q else (_quote_pattern(cv_text, r"\bS3\b|\bAWS\b", max_len=180))
        if services and len(present) == len(services):
            return _concept_result(unit, profile, cv_text, "AWS services", category, "VERIFIED_MATCH", quote,
                                   "All named AWS services are evidenced in the chosen CV.", True, concept="aws_services")
        if present:
            return _concept_result(unit, profile, cv_text, "AWS services", category, "PARTIAL_MATCH", quote,
                                   f"AWS evidence covers {', '.join(s.upper() for s in present)} only; "
                                   f"{', '.join(s.upper() for s in services if s not in present)} are not evidenced in the chosen CV.",
                                   True, concept="aws_services")
        return _concept_result(unit, profile, cv_text, "AWS services", category,
                               "UNKNOWN" if is_des else "CONFIRMED_GAP", None,
                               "Named AWS services are not evidenced in the chosen CV/profile.", True, concept="aws_services")
    # ---- Modern language / standard tooling ----
    if re.search(r"modern\s+language|standard\s+tooling|at\s+least\s+one\s+(?:modern\s+|programming\s+)?language|"
                 r"working\s+knowledge\s+of\s+(?:at\s+least\s+)?one\s+(?:programming\s+)?language|"
                 r"programming\s+ability|hands[-\s]on\s+programming", low):
        ev = _best_skill_evidence(profile, ["Python", "C#", ".NET", "Git", "CI/CD", "JavaScript"])
        if ev and ev.get("quote"):
            return _concept_result(unit, profile, cv_text, "modern language/tooling", category, "VERIFIED_MATCH",
                                   ev["quote"],
                                   f"Verified via {ev.get('skill') or 'demonstrated languages'}: modern language and standard tooling evidenced in chosen CV.",
                                   True, concept="modern_tooling")
        return _concept_result(unit, profile, cv_text, "modern language/tooling", category,
                               "LEARNABLE_GAP" if training_offered else "CONFIRMED_GAP", None,
                               "No modern programming language/tooling evidence found in the chosen CV.", training_offered,
                               concept="modern_tooling")
    # ---- Global mobility / willingness to travel / field work ----
    if re.search(r"globally\s+mobile|willing\s+to\s+work\s+field|willingness\s+to\s+travel|travel\s+readiness|"
                 r"willing\s+to\s+travel|work\s+offshore\s+when\s+required|willingness\s+to\s+work\s+offshore|"
                 r"offshore\s+for\s+extended\s+periods|available\s+for\s+uk\s+and\s+international|"
                 r"comfortable\s+working\s+onsite|travel\s+offshore", low):
        if (not is_des and category == "B" and re.search(r"willingness\s+to\s+travel|occasionally\s+travel|occasional\s+travel", low)
                and not re.search(r"\b(?:must|required|essential|globally\s+mobile|field-based\s+operational|"
                                  r"extended\s+periods|offshore\s+for)\b", low)):
            category = "C"
        quote = _quote_pattern(cv_text, r"Available\s+for\s+UK\s+and\s+international\s+assignments[^.]{0,140}")
        if quote:
            reloc = _profile_fact(profile, "willing_to_relocate")
            reloc_false = bool(reloc is not None and str(reloc.get("value")).strip().lower() in ("false", "no", "0"))
            if reloc_false and re.search(r"globally\s+mobile", low):
                return _concept_result(unit, profile, cv_text, "global mobility", category, "PARTIAL_MATCH", quote,
                                       "CV states availability for UK/international assignments, offshore and rotational work, "
                                       "but the confirmed Permanent Profile says willing_to_relocate=false — clarify whether "
                                       "global mobility means rotational travel or permanent relocation.",
                                       True, concept="mobility")
            return _concept_result(unit, profile, cv_text, "travel/offshore willingness", category, "VERIFIED_MATCH", quote,
                                   "Chosen CV explicitly states availability for international/offshore/rotational field work.", True,
                                   concept="mobility")
        # No explicit availability statement in the chosen CV: field roles and a driving licence are transferable readiness, not proof.
        field_q = _quote_pattern(cv_text, r"Lead\s+daily\s+geotechnical\s+field\s+operations[^.]{0,110}|"
                                          r"Supervised\s+drilling\s+operations[^.]{0,110}|full\s+UK\s+driving\s+licen[cs]e[^.]{0,50}")
        if field_q:
            return _concept_result(unit, profile, cv_text, "travel/offshore willingness", category,
                                   "TRANSFERABLE_MATCH" if not is_des else "PARTIAL_MATCH", field_q,
                                   "Chosen CV evidences field-site work and a full UK driving licence, but does not explicitly state travel/customer-site or offshore availability — transferable readiness, confirm.",
                                   True, concept="mobility")
        return _concept_result(unit, profile, cv_text, "travel/offshore willingness", category,
                               "UNKNOWN" if not is_des else "CONFIRMED_GAP", None,
                               "Willingness/availability for travel or offshore work is not explicitly evidenced in the chosen CV/profile.",
                               True, concept="mobility")
    # ---- Alternative-sector background (e.g. offshore/marine/construction/engineering/site investigation) ----
    if re.search(r"background\s+in\s+[^.]{0,120}(?:site\s+investigation|construction|engineering|offshore|marine)\b", low) and re.search(r"\b(?:advantageous|desirable|preferred|welcome|relevant)\b|\bor\b", low):
        ev = _best_skill_evidence(profile, ["ground investigation", "geotechnical testing", "soil sampling/logging"])
        if ev and ev.get("quote"):
            # The advert lists alternatives; site investigation/engineering is satisfied by the candidate's geology/ground-investigation background.
            if re.search(r"site\s+investigation|engineering|construction", low):
                return _concept_result(unit, profile, cv_text, "sector background", category, "VERIFIED_MATCH", ev["quote"],
                                       "Alternative background accepted by the advert (offshore, marine, construction, engineering or site investigation); chosen CV evidences site investigation/geotechnical engineering experience.",
                                       True, concept="background", elem_type="experience")
        return _concept_result(unit, profile, cv_text, "sector background", category, "UNKNOWN", None,
                               "Alternative sector background is listed; direct evidence was not verified — confirm.", True,
                               concept="background", elem_type="experience")

    # ---- Concept-specific semantic mapping ----
    concept = None
    if re.search(r"\bcpt\b|cone\s+penetration", low):
        concept = "cpt"
    elif re.search(r"geotechnical\s+operations|geotechnical\s+engineering\s+operations", low):
        concept = "geotech_years"
    elif re.search(r"mechanical|hydraulic|technical\s+equipment|specialist\s+geotechnical\s+equipment|"
                   r"operat(?:e|ing)\s+(?:specialist\s+)?(?:geotechnical\s+)?equipment|"
                   r"maintaining\s+specialist", low):
        concept = "equipment"
    elif re.search(r"\boffshore\b|\bseabed\b|\bmarine\b|\bvessel", low):
        concept = "offshore"
    elif re.search(r"energy\s+industry|oil\s*&\s*gas|oil\s+and\s+gas|oilfield|petroleum\s+industry|reservoir\s+(?:simulation|engineering)|well\s+construction", low):
        concept = "energy"
    elif re.search(r"soil\s+propert|soil\s+and\s+rock|soil\s+logging|soil\s+identif|soil\s+sampling|"
                   r"groundwater|geotechnical\s+data|geotechnical\s+soil|in[-\s]situ\s+testing|geotechnical\s+equipment|"
                   r"\bgeotechnical\b|ground\s+investigation|geo[\s-]?environmental|geotechnical\s+engineering", low):
        concept = "geotech"
    elif re.search(r"mentor|technical\s+ownership|leadership|manage\s+project|project\s+responsib", low):
        concept = "leadership"
    elif re.search(r"customer[-\s]facing|technical\s+consult|customer\s+discovery|customer\s+sites|"
                   r"listening\s+to\s+colleagues|stakeholder|client\s+interaction|client[\s-]facing|"
                   r"use\s+feedback|communicate\s+engineering\s+significance", low):
        concept = "customer"
    elif re.search(r"attention\s+to\s+detail|reliable\s+systems|eagerness\s+to\s+build", low):
        concept = "detail"
    elif re.search(r"willingness\s+to\s+learn|willing\s+to\s+learn|curious|eager\s+to\s+learn|"
                   r"openness\s+to\s+feedback|coachability|developing\s+new\s+skills", low):
        concept = "willingness"
    elif re.search(r"motivated|ownership|proactive|initiative|self[-\s]?starter|ambitious", low):
        concept = "ownership"
    elif re.search(r"communication|collaborat|teamwork|work\s+across\s+teams|logical,?\s+structured|"
                   r"problem[-\s]solving|analytical|translate\s+it\s+into\s+practical|work\s+independently|"
                   r"manage\s+delivery|continuous\s+improvement|improvement\s+mindset|user[-\s]?focused|"
                   r"cares\s+about\s+people|people\s+using\s+our\s+services|passionate|empathy", low):
        concept = "soft"

    if concept:
        cat = "D" if is_des else category
        if concept in ("soft", "willingness", "detail", "ownership", "customer") and not is_des and cat == "B":
            cat = "C"
        if concept == "cpt":
            ev = _best_skill_evidence(profile, ["CPT"])
            if not ev:
                adjacent = _best_skill_evidence(profile, ["geotechnical testing", "ground investigation"])
                if adjacent and adjacent.get("quote"):
                    ev = {**adjacent, "skill": "adjacent geotechnical testing"}
            if ev and ev.get("quote"):
                if re.search(r"\bcpt\b|cone\s+penetration", (ev.get("skill") or "") + " " + ev.get("quote", ""), re.I):
                    return _concept_result(unit, profile, cv_text, "CPT", cat, "VERIFIED_MATCH", ev["quote"],
                                           "CPT/cone penetration evidence found in chosen CV.", True, concept="cpt", elem_type="experience")
                return _concept_result(unit, profile, cv_text, "CPT", cat, "TRANSFERABLE_MATCH", ev["quote"],
                                       "No direct CPT/cone penetration evidence; adjacent geotechnical field testing/instrumentation/pile testing provides transferable practical experience.",
                                       True, concept="cpt", elem_type="experience")
            return _concept_result(unit, profile, cv_text, "CPT", cat,
                                   "LEARNABLE_GAP" if training_offered else "CONFIRMED_GAP", None,
                                   "CPT/cone penetration experience not evidenced" + ("; full training provided." if training_offered else "."),
                                   training_offered, concept="cpt", elem_type="experience")
        if concept == "equipment":
            ev = _best_skill_evidence(profile, ["geotechnical testing", "ground investigation", "site leadership"])
            if ev and ev.get("quote"):
                maintain = bool(re.search(r"maintain", low))
                st = "PARTIAL_MATCH" if maintain else "TRANSFERABLE_MATCH"
                return _concept_result(unit, profile, cv_text, "equipment operation", cat, st, ev["quote"],
                                       "Practical geotechnical field/testing equipment experience (pile load testing, field instrumentation, sampling/logging) is adjacent to specialist equipment operation"
                                       + ("; maintenance of specialist offshore equipment is not evidenced (partial)." if maintain else ", but direct offshore equipment experience is not evidenced (transferable)."),
                                       True, concept="equipment", elem_type="experience")
            return _concept_result(unit, profile, cv_text, "equipment operation", cat,
                                   "LEARNABLE_GAP" if training_offered else "UNKNOWN", None,
                                   "Practical equipment operation is not directly evidenced" + ("; training provided." if training_offered else "; confirm."),
                                   True, concept="equipment", elem_type="experience")
        if concept == "offshore":
            experience_req = bool(re.search(r"\b(?:experience|background|previous|prior|advantageous|years|worked|tenure)\b", low))
            if re.search(r"rotational|rotation|three\s+weeks|12[-\s]?hour|sea\s+days?|offshore\s+days?|project-dependent|full[-\s]?time\s+offshore|onboard", low) and not experience_req:
                q = _quote_pattern(cv_text, r"Available\s+for\s+UK\s+and\s+international\s+assignments[^.]{0,140}")
                if q:
                    return _concept_result(unit, profile, cv_text, "offshore working pattern", "C" if not is_des else "D",
                                           "VERIFIED_MATCH", q,
                                           "Offshore/rotational working pattern is a role condition; chosen CV explicitly states availability for offshore and rotational work schedules.",
                                           True, concept="offshore_pattern", elem_type="experience")
                return _concept_result(unit, profile, cv_text, "offshore working pattern", "C" if not is_des else "D",
                                       "UNKNOWN", None,
                                       "Offshore/rotational working pattern is a role condition; availability is not stated in the chosen CV — confirm.",
                                       True, concept="offshore_pattern", elem_type="experience")
            willingness = bool(re.search(r"willing|available|travel|work\s+offshore|extended\s+periods|rotational|onsite|on[-\s]site", low))
            if willingness:
                q = _quote_pattern(cv_text, r"Available\s+for\s+UK\s+and\s+international\s+assignments[^.]{0,130}")
                if q:
                    return _concept_result(unit, profile, cv_text, "offshore work", cat, "VERIFIED_MATCH", q,
                                           "Chosen CV explicitly states availability for offshore/rotational/international field work.", True,
                                           concept="offshore", elem_type="experience")
                return _concept_result(unit, profile, cv_text, "offshore work", cat, "UNKNOWN", None,
                                       "Willingness/availability for offshore work is not explicitly evidenced; confirm with candidate.",
                                       True, concept="offshore", elem_type="experience")
            # Actual offshore experience required/advantageous
            q = _quote_pattern(cv_text, r"\boffshore\b|\bseabed\b|\bvessel\b", max_len=220)
            # Exclude the declaration sentence from "experience" evidence
            if q and "available for uk and international" in q.lower():
                q = None
            if q:
                return _concept_result(unit, profile, cv_text, "offshore experience", cat, "VERIFIED_MATCH", q,
                                       "Offshore/marine experience evidenced in chosen CV.", True, concept="offshore", elem_type="experience")
            ev = _best_skill_evidence(profile, ["geotechnical testing", "ground investigation", "soil sampling/logging"])
            if ev and ev.get("quote"):
                return _concept_result(unit, profile, cv_text, "offshore experience", cat, "PARTIAL_MATCH", ev["quote"],
                                       "No offshore/seabed tenure evidenced; onshore geotechnical ground investigation/field testing experience is adjacent transferable (partial).",
                                       True, concept="offshore", elem_type="experience")
            return _concept_result(unit, profile, cv_text, "offshore experience", cat,
                                   "LEARNABLE_GAP" if training_offered else ("UNKNOWN" if is_des else "CONFIRMED_GAP"), None,
                                   "Offshore experience is not evidenced in chosen CV.", training_offered or is_des,
                                   concept="offshore", elem_type="experience")
        if concept == "energy":
            return _concept_result(unit, profile, cv_text, "energy industry", cat,
                                   "UNKNOWN" if is_des else "CONFIRMED_GAP", None,
                                   "Energy / oil & gas industry experience is not evidenced in the chosen CV"
                                   + (" (desirable only)." if is_des else "."), is_des, concept="energy", elem_type="experience")
        if concept in ("geotech", "geotech_years"):
            ev = _best_skill_evidence(profile, ["soil sampling/logging", "ground investigation", "geotechnical testing"])
            if ev and ev.get("quote"):
                if concept == "geotech_years":
                    return _concept_result(unit, profile, cv_text, "geotechnical operations", cat, "VERIFIED_MATCH", ev["quote"],
                                           "Commercial geological/geotechnical operations experience evidenced (≈8 years across GRI, Geo Proekt and DYL); role-specific offshore equipment tenure remains separate.",
                                           True, concept=concept, elem_type="experience")
                return _concept_result(unit, profile, cv_text, "geotechnical soil/data", cat, "VERIFIED_MATCH", ev["quote"],
                                       "Soil/rock logging, sampling and ground investigation evidence found in chosen CV.", True,
                                       concept=concept, elem_type="experience")
            return _concept_result(unit, profile, cv_text, "geotechnical", cat, "UNKNOWN", None,
                                   "Geotechnical soil/data evidence not verified in chosen CV; confirm.", True, concept=concept, elem_type="experience")
        if concept == "leadership":
            q = _quote_pattern(cv_text, r"Lead\s+daily\s+geotechnical\s+field\s+operations[^.]{0,130}|supervis(?:e|ing)[^.]{0,120}")
            if q:
                return _concept_result(unit, profile, cv_text, "leadership", cat, "PARTIAL_MATCH", q,
                                       "Leadership evidence is field/site team supervision and project coordination; enterprise-scale technical ownership/mentoring in data engineering is not evidenced (partial/transferable only — confirm scope).",
                                       True, concept="leadership", elem_type="skill")
            return _concept_result(unit, profile, cv_text, "leadership", cat, "CONFIRMED_GAP", None,
                                   "No technical leadership/mentoring evidence found in chosen CV.", False,
                                   concept="leadership", elem_type="skill")
        if concept == "customer":
            q = _quote_pattern(cv_text, r"coordinat(?:e|ing)\s+with\s+site\s+management[^.]{0,100}|supporting\s+collaboration\s+across\s+projects|technical\s+reports?")
            if q:
                return _concept_result(unit, profile, cv_text, "customer-facing", cat, "TRANSFERABLE_MATCH", q,
                                       "Client/stakeholder-facing evidence is adjacent (site coordination, technical reporting/collaboration), not direct customer-facing software consulting.",
                                       True, concept="customer", elem_type="skill")
            return _concept_result(unit, profile, cv_text, "customer-facing", cat, "UNKNOWN", None,
                                   "Customer-facing experience is not evidenced; confirm.", True, concept="customer", elem_type="skill")
        if concept == "soft":
            soft_kind = ("soft_problem" if re.search(r"analytical|problem[-\s]solving", low)
                         else "soft_independent" if re.search(r"work\s+independently|manage\s+delivery|continuous\s+improvement|improvement\s+mindset", low)
                         else "soft")
            q = (_quote_pattern(cv_text, r"supporting\s+collaboration\s+across\s+projects|coordinat(?:e|ing)\s+with\s+site\s+management|"
                                          r"investigated\s+anomalies[^.]{0,100}|troubleshooting|technical\s+reports?|Independent\s+Projects[^.]{0,100}") or
                 _quote_pattern(cv_text, r"collaborat|coordinat|communicat|troubleshoot|investigat|Independent\s+Projects"))
            if q:
                direct = bool(re.search(r"collaboration\s+across\s+projects|technical\s+reports|investigated\s+anomalies|troubleshooting|Independent\s+Projects", q, re.I))
                st = "VERIFIED_MATCH" if direct and (
                    re.search(r"collaborat|communication|analytical|problem|teamwork|technical\s+report|independent|delivery|continuous\s+improvement", low)
                ) else "TRANSFERABLE_MATCH"
                return _concept_result(unit, profile, cv_text, "soft capability", cat, st, q,
                                       "Direct CV evidence of collaboration, technical reporting, issue investigation or independent delivery supports this soft requirement." if st == "VERIFIED_MATCH" else
                                       "Collaboration/communication/analytical evidence is present via project coordination, technical reporting and issue investigation; transferable rather than exact confirmation.",
                                       True, concept=soft_kind, elem_type="skill")
            return _concept_result(unit, profile, cv_text, "soft capability", cat, "UNKNOWN", None,
                                   "Communication/collaboration/soft evidence not directly verified; confirm in application.", True,
                                   concept=soft_kind, elem_type="skill")
        if concept == "willingness":
            q = (_quote_pattern(cv_text, r"Currently\s+pursuing\s+an?\s+MSc[^.]{0,110}|Now\s+specialising\s+in\s+data\s+engineering[^.]{0,80}|"
                                          r"Willing\s+to\s+undertake\s+OPITO[^.]{0,100}|Postgraduate\s+MSc[^.]{0,80}"))
            if q:
                return _concept_result(unit, profile, cv_text, "willingness to learn", cat, "TRANSFERABLE_MATCH", q,
                                       "Active postgraduate study / stated willingness to train demonstrates learning orientation; willingness itself is self-declared — transferable, confirm.",
                                       True, concept="willingness", elem_type="skill")
            return _concept_result(unit, profile, cv_text, "willingness to learn", cat, "UNKNOWN", None,
                                   "Willingness to learn is not directly evidenced; confirm.", True, concept="willingness", elem_type="skill")
        if concept == "detail":
            q = _quote_pattern(cv_text, r"ensuring\s+data\s+accuracy\s+and\s+quality|QA/QC\s+documentation|data\s+quality|data\s+validation")
            if q:
                return _concept_result(unit, profile, cv_text, "attention to detail", cat, "VERIFIED_MATCH", q,
                                       "QA/QC, data accuracy and validation evidence found in chosen CV.", True,
                                       concept="detail", elem_type="skill")
            return _concept_result(unit, profile, cv_text, "attention to detail", cat, "UNKNOWN", None,
                                   "Attention-to-detail evidence not directly verified; confirm.", True, concept="detail", elem_type="skill")
        if concept == "ownership":
            q = _quote_pattern(cv_text, r"Independent\s+Projects[^.]{0,100}|Now\s+specialising[^.]{0,80}|built\s+reproducible[^.]{0,90}|currently\s+pursuing[^.]{0,90}")
            if q:
                return _concept_result(unit, profile, cv_text, "ownership/motivation", cat, "TRANSFERABLE_MATCH", q,
                                       "Self-directed projects/postgraduate study evidence initiative; soft attribute is transferable, not a formal qualification.",
                                       True, concept="ownership", elem_type="skill")
            return _concept_result(unit, profile, cv_text, "ownership/motivation", cat, "UNKNOWN", None,
                                   "Ownership/motivation evidence not directly verified; confirm.", True, concept="ownership", elem_type="skill")
    # ---- Data engineering lifecycle/database delivery (verified when CV shows SQL/data pipeline delivery) ----
    if re.search(r"\b(?:data\s+development\s+lifecycle|data\s+lifecycle|building\s+and\s+maintaining\s+databases|"
                 r"data\s+management\s+solutions|data\s+platforms?\s+delivery)\b", low):
        ev = _best_skill_evidence(profile, ["data engineering", "relational databases", "SQL", "PostgreSQL", "data pipelines"])
        if ev and ev.get("quote"):
            return _concept_result(unit, profile, cv_text, "data engineering lifecycle", category, "VERIFIED_MATCH", ev["quote"],
                                   "Chosen CV evidences SQL/PostgreSQL data workflows, pipelines and validation across the data lifecycle; database delivery capability is verified.",
                                   True, concept="data_engineering", elem_type="skill")
    # ---- Generic fallback ----
    if re.search(r"\b(?:experience|background|knowledge|familiarity|understanding|exposure|ability|willingness)\b", low):
        tokens = _tokens(unit)
        if not tokens:
            return None
        # Keep a clean requirement label (no synthetic "Related requirement:" prefix
        # and no service/duty fragment as the normalized concept).
        label_core = re.sub(
            r"^(?:you\s+(?:must|will)\s+(?:have|hold|need)|must\s+(?:have|hold)|"
            r"requires?\s+(?:ability\s+to\s+)?|"
            r"ability\s+to|knowledge\s+(?:of|and\s+application\s+of)|understanding\s+of|"
            r"experience\s+(?:with|in|of)|familiarity\s+with|exposure\s+to|demonstrable\s+)\s*",
            "", norm_text(unit), flags=re.I,
        ).strip(" .,;:-")
        label = " ".join(label_core.split()[:14]) or " ".join(tokens[:9])
        if len(label) > 3:
            label = label[0].upper() + label[1:]
        q = _cv_quote_for_tokens(cv_text, unit)
        if q:
            return _concept_result(unit, profile, cv_text, label, category, "TRANSFERABLE_MATCH", q,
                                   "Related evidence found in chosen CV; transferable rather than exact requirement confirmation — confirm relevance.",
                                   True, concept="generic", elem_type="experience")
        status = "LEARNABLE_GAP" if training_offered else "UNKNOWN"
        return _concept_result(unit, profile, cv_text, label, category, status, None,
                               f"No direct evidence of '{label}' in chosen CV/profile; requirement remains unknown"
                               + (" (training provided)." if training_offered else "."),
                               True, concept="generic", elem_type="experience")
    return None


def _years_specialty(unit: str, title: str) -> str | None:
    generic = {"relevant", "professional", "commercial", "industry", "similar", "related", "practical",
               "hands-on", "proven", "work", "general", "technical", "engineering", "experience"}
    m = re.search(r"years?(?:'|’)?s?\s+(?:of\s+)?([A-Za-z][A-Za-z /&\-]{2,45}?)\s+experience", unit, re.I)
    if m:
        phrase = m.group(1).strip()
        toks = [w for w in re.split(r"[ /&-]+", phrase.lower()) if len(w) >= 3 and w not in generic]
        if toks:
            return phrase
    # Role-title specialty terms (MWD/LWD/geosteering) are required experience domains.
    tm = re.search(r"\b(MWD|LWD|geosteering|directional\s+drilling|well\s+control|wireline|wellsite|reservoir|completion)\b", title, re.I)
    if tm:
        return tm.group(1)
    return None



_SPECIALTY_TERMS: list[tuple[str, str, str, bool, bool]] = [
    # label, requirement regex, CV regex, learnable tool, duty-level supporting
    ("ISO 17025", r"\bISO\s*17025\b", r"\bISO\s*17025\b", False, False),
    ("Databricks", r"\bDatabricks\b", r"\bDatabricks\b", True, False),
    ("Microsoft Fabric", r"\bMicrosoft\s+Fabric\b", r"\bMicrosoft\s+Fabric\b", True, False),
    ("Azure Synapse", r"\bSynapse\b", r"\bSynapse\b", True, False),
    ("Power BI", r"\bPower\s*BI\b", r"\bPower\s*BI\b", True, False),
    ("GPR / Ground Penetrating Radar", r"\bGPR\b|Ground\s+Penetrating\s+Radar", r"\bGPR\b|Ground\s+Penetrating\s+Radar", True, True),
    ("resistivity surveys", r"\bresistivity\b", r"\bresistivity\b", True, True),
    ("magnetometry", r"\bmagnetometry\b", r"\bmagnetometry\b", True, True),
    ("seismic data", r"\bseismic\b", r"\bseismic\b", True, True),
    ("geosteering", r"\bgeosteering\b", r"\bgeosteering\b", False, False),
    ("ROGII StarSteer", r"\bStarSteer\b|\bROGII\b", r"\bStarSteer\b|\bROGII\b", False, False),
    ("LWD", r"\bLWD\b", r"\bLWD\b", False, False),
    ("MWD", r"\bMWD\b", r"\bMWD\b", False, False),
    ("directional drilling", r"\bdirectional\s+drilling\b", r"\bdirectional\s+drilling\b", False, False),
    ("electronic assembly repair", r"\belectronic\s+assemblies\b|\belectronic\s+assembly\b", r"\belectronic\s+assembl", False, False),
    ("PAS128 utility surveys", r"\bPAS\s*128\b", r"\bPAS\s*128\b", True, True),
    ("buried utility detection", r"\bburied\s+utility", r"\bburied\s+utility", True, True),
    ("GPS / total station / EM locating", r"\bGPS\b|\btotal\s+station\b|\bEM\s+locat", r"\bGPS\b|\btotal\s+station\b", True, True),
    ("charts/maps/drafting workflows", r"\bcharts?\b|\bmaps?\b|\bdrafting\b", r"\bcharts?\b|\bmaps?\b|\bdraft(?:ing)?\b", True, True),
    ("shallow geophysical data processing", r"shallow\s+geophysical|geophysical\s+data\s+processing|processing\s+and\s+interpretation\s+of\s+shallow", r"shallow\s+geophysical|geophysical\s+data\s+processing", False, False),
    ("geohazard interpretation reports", r"\bgeohazard\b", r"\bgeohazard\b", True, False),
    ("marine survey industry", r"\bmarine\s+survey\b|vessel\s+operations?\b", r"\bmarine\s+survey\b|vessel\s+operations?\b", True, True),
    ("CPT / cone penetration testing", r"\bCPT\b|cone\s+penetration", r"\bCPT\b|cone\s+penetration", True, True),
    ("CorePlan/Acquire geological database", r"\bCorePlan\b|\bAcquire\b(?=[/)])", r"\bCorePlan\b|\bAcquire\b(?=[/)])", True, False),
]
_CAP_VERB_RE = re.compile(
    r"\b(?:process|interpret|prepare|review|ensure|investigate|provide|transform|compile|monitor|operate|maintain|"
    r"support|supervise|manage|coordinate|build|design|develop|use|using|carry\s+out|assist|perform|conduct|"
    r"deliver|communicate|integrate|upload|produce|plan|undertake|contribute|analyse|analyze|evaluate|"
    r"delivery|supervision|monitoring|reporting|inspection|testing|sampling|logging|collection|review|"
    r"maintenance|coordination|preparation|interpretation|processing|management)\b", re.I)


def _extract_capability_rows(
    desc: str, title: str, cv_text: str, profile: dict[str, Any],
    existing: list[dict[str, Any]], location_text: str = "",
) -> list[dict[str, Any]]:
    """Fallback extraction of capability statements for concise / unstructured adverts.

    Only used when explicit requirement extraction found little. Duties are not
    turned into mandatory prerequisites when an explicit requirements section
    exists; concise role summaries with no separate criteria are evaluated as
    capability evidence with cautious statuses (never Hard Blocks).
    """
    units = _iter_units_with_sections(desc)
    has_req_sec = any(sec == "requirements" and len(u) > 20 for u, sec in units)
    allow_duties = (not has_req_sec)
    entry_ctx = bool(_ENTRY_CONTEXT_RE.search(f"{title} {desc[:2500]}")) and not bool(
        _HIGH_SENIORITY_TITLE_RE.search(title or "")
    )
    existing_blob = " ".join(
        f"{r.get('normalized','')} {r.get('original_text','')}" for r in existing
    ).lower()
    out: list[dict[str, Any]] = []
    for unit, section in units:
        if len(unit) < 12 or _is_benefit_unit(unit):
            continue
        low = unit.lower()
        if section == "about":
            continue
        if has_req_sec and section not in ("requirements", "desirable"):
            continue
        if section == "duties" and not allow_duties:
            continue
        if re.match(r"^(?:about|join|we\s+are|our\s+|this\s+is|company|who\s+we|benefits|salary|location|"
                    r"reference|keywords|equal\s+|discover\s+|with\s+around|everyone|people|we\s+build|"
                    r"primary\s+disciplines|technologies\s+include|tools\s+include|designed\s+for|"
                    r"are\s+you|do\s+you|if\s+you|interested|please|apply|click)", low):
            continue
        if re.search(r"\b(?:recent\s+graduates?\s+(?:are\s+)?encouraged|encouraged\s+to\s+apply|"
                     r"sponsorship|right\s+to\s+work|visa|salary|relocation\s+assistance|deadline|"
                     r"interview|recruit|equal\s+opportunit|diversity|accommodation|application\s+process|"
                     r"closing\s+date|offer\s+of\s+employment|competitive\s+salary|career\s+progression|"
                     r"fantastic\s+opportunity|excellent\s+opportunity|training\s+will\s+be\s+provided|"
                     r"full\s+training|previous\s+professional\s+experience\s+required|"
                     r"not\s+require\s+specific\s+qualifications|study\s+towards\s+a\s+professional|"
                     r"active\s+mentoring|technical\s+development\s+and\s+support|provides\s+active|"
                     r"support\s+towards\s+professional\s+chartership|discover\s+stonewater|"
                     r"with\s+around\s+\d|our\s+mission|we\s+are\s+a\s+disability|we\s+have\s+also|"
                     r"to\s+apply|click\s+apply|please\s+click|accreditation\s+for\s+being|"
                     r"this\s+role\s+may\s+require\s+specific\s+qualifications|if\s+not\s+already\s+qualified|"
                     r"excited\s+but\s+worry|doesn'?t\s+exactly\s+align|don't\s+worry\s+if\s+you\s+don't\s+tick|"
                     r"we\s+care\s+more\s+about\s+your\s+energy|tick\s+every\s+box|more\s+information|"
                     r"please\s+contact|do\s+not\s+hesitate|get\s+in\s+touch|contact\s+[A-Z][a-z]+\s+[A-Z][a-z]+|"
                     r"next\s+skills|other\s+roles|other\s+geo\s+roles|please\s+do\s+not|"
                     r"impact\s+in\s+this\s+position|responsible\s+for\s+delivering|"
                     r"location\s*:|salary\s*:|reference\s*:|job\s+title\s*:)\b", low):
            continue
        if section == "unknown" and not (_CAP_VERB_RE.search(unit) or _SOFT_RE.search(unit)
                                         or any(re.search(rx, unit, re.I) for _, rx, _, _, _ in _SPECIALTY_TERMS)):
            continue
        if not (section in ("requirements", "desirable") or _CAP_VERB_RE.search(unit)
                or any(re.search(rx, unit, re.I) for _, rx, _, _, _ in _SPECIALTY_TERMS)
                or _SOFT_RE.search(unit)):
            continue
        unit_is_des = section == "desirable" or bool(_DES_RE.search(re.sub(r"\([^)]*\)", " ", unit)) if section != "desirable" else True)
        if re.search(r"\b(?:not\s+required|no\s+(?:previous|prior)|no\s+commercial\s+experience|previous\s+industry\s+experience\s+isn'?t|previous\s+industry\s+experience\s+is\s+not)\b", low) and not re.search(r"\b(?:plus|bonus|helpful|advantage)\b", low):
            continue
        if re.search(r"\b(?:degree|qualification|bsc|msc|beng|meng|phd)\b", low) and any(r.get("type") == "degree" for r in existing):
            continue
        if any(str(k) in existing_blob for k in ("ground investigation", "geotechnical soil")) and re.search(r"ground\s+investigation|geotechnical|soil\s+sampling", low):
            continue
        base_cat = "D" if unit_is_des else (
            "C" if _SOFT_RE.search(unit) and not re.search(
                r"\b(?:process|interpret|prepare|ensure|investigate|transform|survey|equipment|operate|maintain|"
                r"geophysical|seismic|data\s+processing|report|ISO|MWD|LWD|geosteering)\b", low) else "B")
        added = 0
        # Concrete specialty terms absent/present in the chosen CV.
        for label, req_re, cv_re, learnable, duty_level in _SPECIALTY_TERMS:
            if not re.search(req_re, unit, re.I):
                continue
            if label.lower() in existing_blob:
                continue
            q = _quote_pattern(cv_text, cv_re, max_len=180)
            if q:
                status = "VERIFIED_MATCH"
                rationale = f"{label} evidenced in chosen CV."
                comp = True
            elif learnable or entry_ctx:
                status = "LEARNABLE_GAP"
                rationale = (
                    f"{label} is referenced by the role but not evidenced in the chosen CV; "
                    + ("entry-level/training context — employer trains this capability; " if entry_ctx else "")
                    + "trainable tool/technique — confirm learning route."
                )
                comp = True
            else:
                status = "CONFIRMED_GAP"
                rationale = f"{label} is a specialist requirement in the advert and is not evidenced in the chosen CV."
                comp = True
            cat = "D" if unit_is_des else ("C" if (duty_level and (section in ("duties", "about") or not has_req_sec and len(desc) > 1200)) else base_cat)
            out.append({
                "type": "capability", "original_text": norm_text(unit)[:340],
                "normalized": f"Capability: {label}",
                "category": cat, "status": status, "evidence_quote": q,
                "evidence_source": "cv" if q else "none", "rationale": rationale,
                "compensable": comp,
                "compensability": "Trainable/adjacent route may compensate; confirm." if status != "VERIFIED_MATCH" else "Verified.",
                "confidence": "medium" if status == "VERIFIED_MATCH" else "low",
                "job_significance": "desirable" if cat == "D" else ("supporting" if cat == "C" else "core professional"),
                "source": "deterministic_capability",
            })
            added += 1
        # Known skill groups
        skill_groups = []
        for names, alt in _extract_skill_groups(unit):
            concrete = [n for n in names if n not in _CONCEPT_SKILL_NAMES]
            if concrete:
                skill_groups.append((concrete, alt))
        for names, alt in skill_groups[:5]:
            label = " or ".join(names) if alt else ", ".join(names)
            if label.lower() in existing_blob and not alt:
                continue
            cat = "D" if unit_is_des else ("C" if any(n in ("communication", "collaboration", "ownership", "willingness to learn", "problem solving", "customer-facing") or n in _SUPPORTING_SKILL_NAMES for n in names) else base_cat)
            row = _skill_row_from_group(unit, names, profile, cat, training_offered=True, alternatives=alt)
            row = dict(row)
            row["normalized"] = "Capability: " + str(row.get("normalized") or "").replace("Experience/skill: ", "")
            row["original_text"] = norm_text(unit)[:340]
            row["source"] = "deterministic_capability"
            out.append(row)
            added += 1
        # Concept rows (soft / equipment / geotech / etc.)
        ccat = "D" if unit_is_des else ("C" if _SOFT_RE.search(unit) else base_cat)
        crow = _generic_concept_row(unit, profile, cv_text, ccat, training_offered=True)
        if crow:
            crow = dict(crow)
            crow["normalized"] = "Capability: " + str(crow.get("normalized", "")).split(" — ")[0]
            crow["original_text"] = norm_text(unit)[:340]
            crow["source"] = "deterministic_capability"
            if not any(_overlap(crow["normalized"], e.get("normalized", "")) >= 0.7 for e in [*out, *existing]):
                out.append(crow)
                added += 1
        if added:
            continue
        # Generic capability statement matched against CV text
        if section in ("requirements", "desirable") or _CAP_VERB_RE.search(unit) or _SOFT_RE.search(unit):
            tokens = _tokens(unit)
            if len(tokens) < 2:
                continue
            q = _cv_quote_for_tokens(cv_text, unit)
            if not q:
                continue
            cat = "D" if unit_is_des else ("C" if _SOFT_RE.search(unit) and not re.search(r"\b(?:process|interpret|prepare|ensure|investigate|transform|survey|equipment|report|data)\b", low) else base_cat)
            direct_pattern = bool(re.search(
                r"site\s*(?:&|and)\s*field\s+delivery|combining\s+office[^.]{0,30}site\s+investigations|"
                r"strong\s+interest\s+in\s+engineering\s+geology[^.]{0,80}(?:academic|industry)\s+experience|"
                r"engineering\s+geology\s*[-–:]?\s*bring\s+a\s+strong\s+interest|"
                r"data\s+development\s+lifecycle|building\s+and\s+maintaining\s+databases|"
                r"data\s+management\s+solutions", low))
            if direct_pattern:
                status = "VERIFIED_MATCH"
                rationale = "Chosen CV directly evidences field/site investigation experience and relevant geological academic/industry background for this core capability."
                conf = "medium"
            else:
                status = "TRANSFERABLE_MATCH"
                rationale = "Role capability relates to CV evidence; transferable, confirm depth."
                conf = "low"
            out.append({
                "type": "capability", "original_text": norm_text(unit)[:340],
                "normalized": "Capability: " + " ".join(tokens[:9]),
                "category": cat,
                "status": status,
                "evidence_quote": q, "evidence_source": "cv",
                "rationale": rationale,
                "compensable": True,
                "compensability": "Evidence present." if status == "VERIFIED_MATCH" else "Transferable evidence; confirm.",
                "confidence": conf,
                "job_significance": "desirable" if cat == "D" else ("supporting" if cat == "C" else "core professional"),
                "source": "deterministic_capability",
            })
    # Deduplicate capability additions and cap output
    dedup: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in out:
        k = norm_key(r.get("normalized"))
        if not k or k in seen:
            continue
        if any(_overlap(str(e.get("normalized", "")), str(r.get("normalized", ""))) >= 0.85 for e in existing):
            continue
        rt = {t for t in _tokens(r.get("normalized", ""))}
        dup_subset = False
        for e in existing:
            et = {t for t in _tokens(e.get("normalized", ""))}
            if len(et) >= 2 and (et <= rt or rt <= et) and len(et & rt) >= 2:
                dup_subset = True
                break
        if dup_subset:
            continue
        seen.add(k)
        dedup.append(r)
        if len(dedup) >= 10:
            break
    return dedup


def _extract_deterministic_rows(desc: str, title: str, cv_text: str, profile: dict[str, Any], *,
                                truncated: bool = False, location_text: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    units = _iter_units_with_sections(desc)
    training_offered = bool(re.search(
        r"\btraining\s+(?:will\s+be\s+)?provided\b|\bfull\s+training\b|\bstructured\s+training\b|"
        r"\bmentor\b|\bmentoring\b|\bwill\s+(?:put\s+you\s+through|sponsor)\b", desc, re.I,
    ))
    rtw_pat = re.compile(
        r"\b(?:right\s+to\s+work|authori[sz](?:ed|ation)\s+to\s+work|eligible\s+to\s+work|work\s+authori[sz]ation)\b|"
        r"\b(?:unable\s+to\s+offer|cannot\s+offer|no|not\s+able\s+to\s+offer|without)\s+(?:visa\s+)?sponsorship\b", re.I,
    )
    for unit, section in units:
        if _is_benefit_unit(unit):
            continue
        pre_cls = classify_requirement_item(unit, section=section, title=title)
        if (
            pre_cls.get("dimension") != "excluded"
            and _profile_bool(profile, "available_night_shifts") is False
            and _mentions_night_work(unit)
            and not re.search(r"\bovernight\s+stay", unit, re.I)
        ):
            rows.append({
                "type": "work_condition",
                "original_text": norm_text(unit)[:340],
                "normalized": "Night shift work (owner-confirmed refusal)",
                "category": "A", "status": "HARD_BLOCK",
                "evidence_quote": "available_night_shifts: No", "evidence_source": "profile",
                "rationale": (
                    "Owner-confirmed standing preference refuses night shifts. Travel, rotas, "
                    "weekends or general CV availability do not establish consent to night work."
                ),
                "compensable": False,
                "compensability": "Owner-confirmed night-shift refusal cannot be compensated by travel/rotation wording.",
                "confidence": "high", "job_significance": "critical eligibility",
                "requirement_type": "employment_condition", "dimension": "condition",
                "scored": False, "in_matrix": False,
                "reason": "owner-confirmed night-shift refusal — critical employment-condition conflict",
                "explicit_requirement": True, "work_condition_timing": "role_condition",
                "source": "deterministic_condition",
            })
            continue
        # Service metadata, company prose, pure future duties and employment
        # conditions/benefits are not professional requirements and must not
        # enter the Requirement Evidence Matrix.
        if pre_cls.get("dimension") in ("excluded", "condition"):
            continue
        low = unit.lower()
        if re.search(r"\b(?:you(?:'ll|\s+will)\s+gain|you(?:'ll|\s+will)\s+have\s+opportunities\s+to\s+develop|"
                     r"this\s+is\s+a\s+fantastic\s+opportunity|join\s+our\s+\d+\s+apprentice|degree\s+apprentice\s*\()\b", low) \
                and not re.search(r"\b(?:must|required|essential|degree|qualification)\b", low):
            continue
        if re.search(r"\b(?:full\s+training\s+(?:will\s+be\s+)?provided|training\s+will\s+be\s+provided|"
                     r"opportunity\s+to\s+develop\s+your|opportunity\s+to\s+progress|develop\s+your\s+career|"
                     r"excellent\s+training\s+and\s+progression)\b", low) and not re.search(
                r"\b(?:must|required|essential|degree|qualification|\d+\+?\s*years?)\b", low):
            continue
        # Negated experience / "not required" statements are not gaps.
        if re.search(r"\b(?:no\s+(?:previous\s+|prior\s+)?(?:professional\s+|formal\s+|industry\s+|commercial\s+|coding\s+|work\s+|relevant\s+|hands[-\s]?on\s+)?experience\s+"
                     r"(?:is\s+)?(?:required|needed|necessary)|no\s+(?:previous\s+)?experience\s+(?:required|needed)|"
                     r"experience\s+(?:is\s+)?(?:not\s+(?:required|essential|necessary)|isn't\s+(?:required|essential)))\b", low) \
                and not re.search(r"\b(?:plus|bonus|advantage)\b", low):
            continue
        early_career_unit = bool(re.search(
            r"\b(?:ideal\s+for\s+someone\s+with\s+early[-\s]career\s+experience|"
            r"early[-\s]career\s+experience\s+or\s+strong\s+academic/portfolio|"
            r"strong\s+academic/portfolio\s+work)\b", low))
        if section in ("duties", "about") and not early_career_unit:
            strong = bool(re.search(
                r"\b(?:must|required|essential|qualification|degree|right\s+to\s+work|fluent|clearance|"
                r"licen[cs]e|\d+\+?\s*years?|years?\s+of\s+experience|previous\s+offshore|proven\s+experience)\b", low))
            if not strong or _DUTY_START_RE.match(low):
                continue
        lang_related = bool(_LANG_RE.search(unit) and re.search(
            r"\b(?:fluent|fluency|native|proficien\w*|speaking|language|working\s+knowledge|advanced|upper[-\s]?intermediate|intermediate|conversational|basic|"
            r"good\s+communication\s+in|communicat(?:e|ion)\s+(?:well\s+)?in|written\s+and\s+spoken|verbal\s+and\s+written|good\s+(?:verbal|written))\b", unit, re.I))
        role_condition = bool(re.search(
            r"work\s+primarily\s+offshore|offshore[^.]{0,60}rotational|rotational\s+basis|"
            r"three\s+weeks\s+on|12[-\s]?hour\s+shifts?|sea\s+days?|offshore\s+days?|"
            r"approximately\s+\d+\s+offshore\s+days", low))
        has_cue = bool(
            _REQ_CUE_RE.search(unit) or _MAND_RE.search(unit) or _SOFT_RE.search(unit) or lang_related
            or rtw_pat.search(unit) or role_condition or re.search(
                r"\b(?:experience|degree|skill|knowledge|understanding|background|exposure|familiarity|"
                r"ability|willingness|programming|early[-\s]career|portfolio)\b", low)
        )
        if re.search(r"^(?:located\s+in|based\s+in\s+(?:or\s+near|the)|location\s*:)", low) and not re.search(r"\b(?:must|required|relocat)\b", low):
            continue
        if re.search(r"^(?:primary\s+disciplines|technologies\s+include|tools\s+include|our\s+stack|tech\s+stack|"
                     r"platforms\s+include|we\s+are\s+looking\s+for\s+a\s+curious|responsible\s+for\s+delivery|"
                     r"designed\s+for\s+software\s+engineers|candidates?\s+will\s+be\s+required\s+to\s+undertake\s+additional)", low):
            continue
        if re.search(r"\b(?:you(?:'ll|\s+will)\s+(?:gain|have\s+opportunities\s+to\s+develop|be\s+involved|work\s+as\s+part)|"
                     r"this\s+is\s+a\s+fantastic\s+opportunity|join\s+our|we\s+are\s+looking\s+for|"
                     r"we\s+are\s+looking\s+to\s+appoint|our\s+team|the\s+team\s+delivers)\b", low) and not re.search(
                r"\b(?:required|essential|must|degree|qualification|clearance|right\s+to\s+work|"
                r"authori[sz]ation|visa|citizen|licen[cs]e|\d+\+?\s*years?)\b", low):
            continue
        if section == "unknown" and not has_cue:
            continue
        if section == "requirements" and not has_cue and not re.search(
            r"\b(?:experience|degree|skill|knowledge|understanding|background(?:\s+of)?|exposure|familiarity|"
            r"ability|willingness|programming|early[-\s]career|portfolio|proficient|client[\s-]facing|"
            r"written\s+and\s+verbal|full\s+(?:uk\s+)?driving|hold\s+a|relevant\s+degree|"
            r"ambitious|located\s+in)\b", low):
            continue
        des_text = re.sub(r"\([^)]*\)", " ", unit) if section != "desirable" else unit
        is_des = section == "desirable" or (bool(_DES_RE.search(des_text)) and not re.search(
            r"\b(?:not|isn't|is not)\s+(?:desirable|preferred)\b", unit, re.I))
        if re.search(r"\b(?:not required but|strong plus|big plus|is a bonus)\b", low):
            is_des = True
        res_check = _match_uk_residence(unit, profile)
        if res_check is not None:
            satisfied, res_quote, res_rationale = res_check
            rows.append({
                "type": "residency", "original_text": norm_text(unit)[:340],
                "normalized": "UK/EEA residency duration eligibility requirement",
                "category": "D" if is_des else "A",
                "status": "VERIFIED_MATCH" if satisfied else "UNKNOWN",
                "evidence_quote": res_quote,
                "evidence_source": "profile" if res_quote else "none",
                "rationale": res_rationale,
                "compensable": bool(satisfied) if is_des else True,
                "compensability": "Verified from confirmed profile." if satisfied else "Clarify residence history.",
                "confidence": "high" if satisfied else "low",
                "job_significance": "desirable" if is_des else "critical eligibility",
                "requirement_type": "eligibility",
            })
            continue
        # Phrases such as "not required but strong plus" are optional; negated
        # "no previous professional experience required" was skipped above.
        training_ctx = training_offered or bool(re.search(
            r"\btraining\s+(?:will\s+be\s+)?provided\b|\bfull\s+training\b|\bwill\s+be\s+(?:provided|sponsored|put through)\b", low))
        unit_rows: list[dict[str, Any]] = []

        # Early-career / portfolio eligibility statement in a role overview is a real requirement (MJ Quinn).
        if re.search(r"\b(?:ideal\s+for\s+someone\s+with\s+early[-\s]career\s+experience|early[-\s]career\s+experience\s+or\s+strong\s+academic/portfolio|strong\s+academic/portfolio\s+work)\b", low) and not is_des:
            q = (_quote_pattern(cv_text, r"Built\s+backend/data\s+services[^.]{0,140}|Postgraduate\s+MSc[^.]{0,100}|Built\s+reproducible\s+Python/SQL[^.]{0,120}") or
                 _quote_pattern(cv_text, r"Independent\s+Projects[^.]{0,100}"))
            if q:
                unit_rows.append({
                    "type": "experience", "original_text": norm_text(unit),
                    "normalized": "Early-career experience or strong academic/portfolio work",
                    "category": "B", "status": "VERIFIED_MATCH", "evidence_quote": q, "evidence_source": "cv",
                    "rationale": "Chosen CV evidences early-career commercial data/software work plus independent projects and postgraduate study — satisfies the early-career/portfolio route.",
                    "compensable": True, "compensability": "Verified.",
                    "confidence": "medium", "job_significance": "core professional",
                })

        # ---- Explicit country/citizenship restrictions (critical eligibility) ----
        restricted_country = None
        restrict_reason = ""
        m_only = re.search(r"\bonly\s+open\s+to\s+([A-Za-z][A-Za-z ]{2,30}?)\s+(?:citizens?|PR|permanent\s+residents?|residents?)\b", unit, re.I)
        m_based = re.search(r"\bmust\s+already\s+be\s+based\s+in\s+([A-Za-z][A-Za-z' ]{2,30}?)(?=\s+(?:and|with)\b|[.;,]|$)", unit, re.I)
        m_locreq = re.search(r"\bapplicant\s+location\s+requirement\s+([A-Za-z][A-Za-z ]{2,30}?)(?=[.;,]|$)", unit, re.I)
        m_unspon = re.search(r"\b(?:will\s+not\s+provide|not\s+provide|no|cannot\s+provide)\s+work\s+authori[sz]ation|\bno\s+relocation\s+assistance\b|\bwill\s+not\s+(?:provide|offer)\s+work\s+authori[sz]ation", unit, re.I)
        m_notuk = re.search(r"\bnot\s+open\s+to\s+(?:UK|US|EU|Australia|Canada)[-\s]?based\s+applicants\b[^.;]{0,80}", unit, re.I)
        m_sgrights = re.search(r"\b([A-Z][a-z]+)\s+work\s+rights\b", unit, re.I)
        if m_only:
            restricted_country = m_only.group(1).strip()
            restrict_reason = f"advert is only open to {restricted_country} citizens/PRs"
        elif m_based:
            restricted_country = m_based.group(1).strip(" ,.;:-")
            restrict_reason = f"applicants must already be based in {restricted_country}"
        elif m_locreq:
            restricted_country = m_locreq.group(1).strip(" ,.;:-")
            restrict_reason = f"applicant location requirement: {restricted_country}"
        elif m_notuk:
            restricted_country = (m_sgrights.group(1) if m_sgrights else "that country").strip()
            restrict_reason = "advert is not open to UK-based applicants without local work rights"
        elif m_unspon:
            # No sponsorship stated alongside a non-UK job location
            loc_off = location_text or ""
            if loc_off and not re.search(r"\buk\b|united\s+kingdom|britain|remote", loc_off, re.I):
                restricted_country = re.sub(r"\([^)]*\)", "", loc_off).split(",")[-1].strip() or loc_off
                restrict_reason = "advert explicitly provides no work authorization/sponsorship and is located outside the UK"
        # Ignore "preferred" work-rights wording (not a hard restriction).
        if restricted_country and re.search(r"\b(?:preferred|desirable|advantageous|a\s+plus)\b", low) and not (m_only or m_based or m_locreq or m_notuk):
            restricted_country = None
        if restricted_country:
            ctry = restricted_country
            if re.match(r"^(?:uk|united\s+kingdom|britain|england|scotland|wales)\b", ctry, re.I):
                pass  # handled as UK requirement below
            else:
                fact = _profile_fact(profile, "right_to_work")
                q_rtw = str(fact.get("quote")) if (fact and str(fact.get("value") or "").lower().startswith(("yes", "true"))) else _quote_pattern(cv_text, r"Unrestricted\s+right\s+to\s+work\s+in\s+the\s+UK", max_len=140)
                explicit_block = bool(m_only or m_based or m_locreq or m_notuk or m_unspon)
                unit_rows.append({
                    "type": "right_to_work", "original_text": norm_text(unit),
                    "normalized": f"Work authorization/location restriction: {ctry}",
                    "category": "A",
                    "status": "HARD_BLOCK" if (explicit_block and not is_des) else "UNKNOWN",
                    "evidence_quote": q_rtw, "evidence_source": "profile" if q_rtw else "none",
                    "rationale": f"Critical eligibility restriction: {restrict_reason}. Confirmed Permanent Profile/CV evidences UK right to work only; no right to work or residence in {ctry} is evidenced — confirmed incompatibility." if (explicit_block and not is_des) else f"Work authorization/location restriction: {restrict_reason or ctry}; confirm eligibility for {ctry}.",
                    "compensable": False if (explicit_block and not is_des) else True,
                    "compensability": "Legal/location eligibility restriction — cannot be compensated before start." if (explicit_block and not is_des) else "Confirm eligibility/visa.",
                    "confidence": "high" if explicit_block else "low",
                    "job_significance": "critical eligibility",
                })

        # ---- Right to work / sponsorship ----
        rtw_match = rtw_pat.search(unit)
        if rtw_match:
            skip_rtw = bool(re.search(r"visa\s+sponsorship\s+(?:stated|not\s+stated)|sponsorship\s+not\s+stated", low))
            if not skip_rtw:
                uk_req = bool(re.search(
                    r"(?:right\s+to\s+work|authori[sz](?:ed|ation)\s+to\s+work|eligible\s+to\s+work)[^.]{0,35}\b(?:in\s+)?(?:the\s+)?(?:uk|united\s+kingdom|britain)\b|"
                    r"\b(?:uk|united\s+kingdom)\s+(?:right\s+to\s+work|work\s+authori[sz]ation)\b", unit, re.I))
                other_country = None
                m_other = re.search(
                    r"(?:right\s+to\s+work|authori[sz]ed\s+to\s+work|eligible\s+to\s+work|work\s+authori[sz]ation)\s+in\s+(?:the\s+)?([A-Za-z][A-Za-z ]{2,30}?)(?=\s*(?:[.;,]|required|is\s+required|with\b|and\b|$)|\s+(?:required|essential|needed))",
                    unit, re.I,
                )
                if not uk_req and not m_other and re.search(r"\bright\s+to\s+work\b", low, re.I):
                    loc_low = (location_text or "").lower()
                    if not loc_low or re.search(r"\buk\b|united\s+kingdom|britain|england|scotland|wales|remote", loc_low):
                        uk_req = True
                if m_other and not uk_req:
                    ctry = m_other.group(1).strip()
                    if re.match(r"^(?:that|this|the|a|an|any|such|which|their|your|our|location|country|role|position|area|region)\b", ctry, re.I) or "location specified" in low:
                        ctry = ""
                    elif re.match(r"^(?:uk|united\s+kingdom|britain)\b", ctry, re.I):
                        uk_req = True
                        ctry = ""
                    elif not (bool(re.match(r"^[A-Z]", ctry))):
                        ctry = ""
                    if ctry:
                        other_country = ctry
                # "authorized to work in that location" -> resolve via the job's actual location.
                if re.search(r"authori[sz]ed\s+to\s+work\s+in\s+(?:that\s+location|the\s+location\s+specified)|"
                             r"right\s+to\s+work\s+in\s+(?:that\s+location|the\s+location\s+specified)", low):
                    loc_low = (location_text or "").lower()
                    if re.search(r"\buk\b|united\s+kingdom|britain|england|scotland|wales|remote", loc_low):
                        uk_req = True
                # UK right to work never establishes work rights in another country.
                if uk_req and not other_country and location_text:
                    loc_low = location_text.lower()
                    if not re.search(r"\buk\b|united\s+kingdom|britain|england|scotland|wales|northern\s+ireland|remote", loc_low):
                        m_ctry = re.search(
                            r"\b(?:australia|canada|united\s+states|usa|united\s+arab\s+emirates|uae|"
                            r"saudi\s+arabia|norway|denmark|netherlands|germany|france|malaysia|indonesia|"
                            r"brazil|argentina|ghana|ivory\s+coast|c[oô]te\s+d['’]ivoire|qatar|oman|"
                            r"kuwait|bahrain|iraq|india|singapore|new\s+zealand|south\s+africa|angola|"
                            r"namibia|guyana|mexico|romania|turkey|t[uü]rkiye|egypt|nigeria|kenya|"
                            r"thailand|vietnam|philippines|china|japan|korea|azerbaijan|kazakhstan)\b",
                            location_text, re.I,
                        )
                        if m_ctry:
                            other_country = m_ctry.group(0).title()
                            uk_req = False
                no_sponsor = bool(re.search(
                    r"\b(?:unable\s+to\s+offer|cannot\s+offer|not\s+able\s+to\s+offer|no|without)\s+(?:visa\s+)?sponsorship\b",
                    unit, re.I))
                fact = _profile_fact(profile, "right_to_work")
                cv_rtw = None
                for c in profile.get("certificates") or []:
                    if c.get("name") == "right to work UK":
                        cv_rtw = c.get("evidence_quote")
                if not cv_rtw:
                    cv_rtw = _quote_pattern(
                        cv_text,
                        r"(?:Full\s+UK\s+|Unrestricted\s+)?right\s+to\s+work(?:\s+in\s+the\s+UK)?",
                        max_len=100,
                    )
                if uk_req or (no_sponsor and not other_country):
                    if fact and str(fact.get("value") or "").strip().lower().startswith(("yes", "true")):
                        status, q, src = "VERIFIED_MATCH", str(fact.get("quote")), "profile"
                        rationale = "Confirmed Permanent Profile: " + str(fact.get("quote")) + " (also evidenced on CV)."
                        comp = True
                    elif cv_rtw:
                        status, q, src = "VERIFIED_MATCH", cv_rtw, "cv"
                        rationale = "Chosen CV states unrestricted right to work in the UK."
                        comp = True
                    else:
                        status, q, src, comp = "UNKNOWN", None, "none", True
                        rationale = "Right-to-work evidence not found in profile/chosen CV; confirm legal eligibility."
                    label = "Right to work in the UK" + (" (no visa sponsorship)" if no_sponsor else "")
                elif other_country:
                    status, q, src, comp = "UNKNOWN", None, "none", True
                    rationale = f"Advert asks work authorization in {other_country}; profile confirms UK right to work only — confirm eligibility; do not infer from nationality."
                    label = f"Right to work in {other_country}"
                else:
                    status, q, src, comp = "UNKNOWN", None, "none", True
                    rationale = "Work authorization requirement needs confirmation."
                    label = "Work authorization"
                if not is_des:
                    unit_rows.append({
                        "type": "right_to_work", "original_text": norm_text(unit), "normalized": label,
                        "category": "A", "status": status, "evidence_quote": q, "evidence_source": src,
                        "rationale": rationale, "compensable": comp,
                        "compensability": "Legal eligibility — cannot be compensated before start." if status != "UNKNOWN" else "Confirm eligibility.",
                        "confidence": "high", "job_significance": "critical eligibility",
                    })

        # ---- Security clearance ----
        clearance_negated = bool(re.search(
            r"\b(?:not\s+(?:required|needed|necessary|essential)|isn't\s+(?:required|needed|necessary)|"
            r"not\s+a\s+requirement|no\s+clearance\s+required)\b", low,
        ))
        if re.search(
            r"\b(?:sc|dv|ctc)[\s-]+(?:security\s+)?clear(?:ed|ance)\b|"
            r"\bsecurity\s+check(?:\s+clearance)?\b|\bsecurity\s+clearance\b|"
            r"\bdeveloped\s+vetting\b|\bdbs\s+(?:check|certified|certificate|certification|required|clearance)\b",
            low,
        ) and not rtw_match and not clearance_negated:
            if re.search(r"\bdv\b|developed\s+vetting", low):
                cname = "DV"
            elif re.search(r"\bsecurity\s+check(?:\s+clearance)?\b|\bsecurity\s+clearance\b", low):
                cname = "Security Check"
            elif re.search(r"\bsc\b", low):
                cname = "SC"
            elif re.search(r"\bctc\b", low):
                cname = "CTC"
            else:
                cname = "DBS"
            obtainable = bool(re.search(
                r"\b(?:eligible\s+to\s+(?:obtain|apply)|able\s+to\s+obtain|willing\s+to\s+(?:undergo|obtain)|"
                r"ability\s+to\s+obtain|obtainable|will\s+(?:sponsor|put\s+you\s+through)|must\s+be\s+eligible|apply\s+for)\b", low))
            active_required = bool(re.search(
                r"\b(?:must|required|essential|need)\b[^.]{0,30}\b(?:hold|have|possess)\b[^.]{0,45}"
                r"\b(?:security\s+clearance|clearance|dbs)\b|"
                r"\b(?:already|currently)\s+(?:hold|have|possess)\b[^.]{0,45}\b(?:clearance|dbs)\b|"
                r"\b(?:active|current|valid|existing)\s+(?:\w+\s+){0,4}(?:security\s+clearance|clearance|dbs(?:\s+(?:check|certificate|certification))?)\b|"
                r"\b(?:security\s+clearance|clearance|dbs)\b[^.]{0,25}\b(?:must\s+be\s+)?(?:active|current|already\s+held|held)\b|"
                r"\b(?:before\s+(?:applying|application)|at\s+application)\b[^.]{0,60}\b(?:clearance|dbs)\b",
                low,
            )) and not obtainable
            has_clearance = False
            q_clear = None
            for c in profile.get("certificates") or []:
                if "clearance" in str(c.get("name", "")).lower():
                    has_clearance = True
                    q_clear = c.get("evidence_quote")
            if not has_clearance:
                q_clear = _quote_pattern(cv_text, r"\b(?:SC|DV|CTC)\s+clearance\b")
                has_clearance = bool(q_clear)
            if has_clearance:
                status, comp, rationale, cat = "VERIFIED_MATCH", True, f"Active {cname} clearance evidenced in chosen CV.", ("A" if active_required else "B")
            elif active_required and not is_des:
                status, comp, rationale, cat = "HARD_BLOCK", False, f"{cname} clearance must already be held; chosen CV/profile contains no active {cname} clearance — confirmed incompatibility.", "A"
            else:
                status = "LEARNABLE_GAP" if (training_ctx or obtainable or cname == "DBS") else "UNKNOWN"
                comp, cat = True, ("B" if not is_des else "D")
                rationale = f"{cname} clearance/check is referenced as obtainable or not explicitly required to be active; candidate does not evidence it — confirm process/willingness; not a Hard Block."
            if is_des:
                cat = "D"
                if status == "HARD_BLOCK":
                    status = "CONFIRMED_GAP"
            unit_rows.append({
                "type": "clearance", "original_text": norm_text(unit),
                "normalized": f"{cname} security clearance" + (" (active, mandatory)" if active_required and not is_des else " (obtainable/eligibility route)"),
                "category": cat, "status": status, "evidence_quote": q_clear,
                "evidence_source": "cv" if q_clear else "none", "rationale": rationale, "compensable": comp,
                "compensability": "Not compensable before start." if not comp else "Employer process/training may enable clearance; confirm eligibility.",
                "confidence": "high" if active_required else "medium",
                "job_significance": "critical eligibility" if cat == "A" else ("desirable" if cat == "D" else "core requirement"),
            })

        # ---- Driving licence ----
        foreign_licence = re.search(
            r"\b(?:current\s+)?(WA|Western\s+Australia|Australian|Australia|New\s+Zealand|US|USA|United\s+States|Canadian|Canada|Indian|India)\b"
            r"[^.;]{0,35}(?:driver'?s?\s+)?licen[cs]e|"
            r"(?:driver'?s?\s+)?licen[cs]e[^.;]{0,20}\b(WA|Australian|Western\s+Australia|New\s+Zealand|US|USA)\b",
            unit, re.I,
        )
        if (re.search(r"\b(?:full\s+(?:uk\s+)?)?driving\s+licen[cs]e\b|\b(?:valid\s+)?driver'?s?\s+licen[cs]e\b", low)
                and not rtw_match):
            if foreign_licence:
                jur = (foreign_licence.group(1) or foreign_licence.group(2) or "").strip()
                mandatory_f = bool(re.search(r"\b(?:requires?|required|must|essential|current)\b", unit, re.I)) and not is_des
                q_uk = _quote_pattern(cv_text, r"full\s+UK\s+driving\s+licen[cs]e[^.]{0,40}", max_len=120)
                unit_rows.append({
                    "type": "licence", "original_text": norm_text(unit),
                    "normalized": f"{jur} driving licence" + ("" if not is_des else " (desirable)"),
                    "category": "A" if mandatory_f else ("D" if is_des else "B"),
                    "status": "HARD_BLOCK" if mandatory_f else ("UNKNOWN" if not is_des else "CONFIRMED_GAP"),
                    "evidence_quote": q_uk, "evidence_source": "cv" if q_uk else "none",
                    "rationale": f"Advert requires a current {jur} driver's licence; chosen CV holds only a full UK driving licence — jurisdiction-specific licence is not interchangeable.",
                    "compensable": False if mandatory_f else True,
                    "compensability": "Not held; mandatory jurisdiction-specific licence." if mandatory_f else "Could be obtained, but not evidenced.",
                    "confidence": "high", "job_significance": "critical eligibility" if mandatory_f else "licence requirement",
                })
                # skip the generic UK licence block below for this unit
                foreign_licence = True
            else:
                foreign_licence = False
        if (re.search(r"\b(?:full\s+(?:uk\s+)?)?driving\s+licen[cs]e\b|\b(?:valid\s+)?driver'?s?\s+licen[cs]e\b", low)
                and not rtw_match and not foreign_licence):
            q = None
            for c in profile.get("certificates") or []:
                if c.get("name") == "driving licence":
                    q = c.get("evidence_quote")
            mandatory = bool(re.search(r"\b(?:must|essential|required|need|is\s+required)\b", low)) and not is_des
            cat = "D" if is_des else ("A" if mandatory else "B")
            if q:
                status, rationale, comp = "VERIFIED_MATCH", "Chosen CV states full UK driving licence.", True
            else:
                status = "UNKNOWN" if cat != "D" else "CONFIRMED_GAP"
                comp = cat != "A"
                rationale = "Driving licence requirement not evidenced in chosen CV/profile."
            unit_rows.append({
                "type": "licence", "original_text": norm_text(unit),
                "normalized": "Full UK driving licence" + (" (desirable)" if is_des else ""),
                "category": cat, "status": status, "evidence_quote": q,
                "evidence_source": "cv" if q else "none", "rationale": rationale, "compensable": comp,
                "compensability": "Must hold licence before start." if cat == "A" else "Licence/training can be obtained before start (desirable).",
                "confidence": "high", "job_significance": "critical eligibility" if cat == "A" else ("desirable" if is_des else "supporting"),
            })

        # ---- Language ----
        if lang_related and not re.search(r"\b(?:GCSE|A[-\s]?level|Mathematics|Maths)\b", unit, re.I) and not restricted_country:
            lrows = _match_language_unit(unit, profile, category=("D" if is_des else "A"))
            for lr in lrows:
                if is_des and lr["status"] == "HARD_BLOCK":
                    lr["status"] = "CONFIRMED_GAP"
                unit_rows.append(lr)

        # ---- Degree / high-school / diploma ----
        degree_added = False
        if re.search(r"\b(?:ucas\s+points|a[\s-]?level|btec|scottish\s+highers|irish\s+highers)\b", low) and re.search(
                r"degree\s+apprentice|apprenticeship", f"{title} {desc[:400]}", re.I):
            degq = _quote_pattern(cv_text, r"BSc\s+(?:in\s+)?Geology[^.|]{0,90}|BSc\s+Geological[^.|]{0,90}", max_len=160)
            if not degq:
                awarded = [d for d in profile.get("degrees") or [] if d.get("obtained")]
                degq = awarded[0].get("evidence_quote") if awarded else None
            unit_rows.append({
                "type": "degree", "original_text": norm_text(unit)[:340],
                "normalized": "Level 6 apprenticeship academic entry requirements (UCAS/A-level/BTEC or equivalent)",
                "category": "B", "status": "VERIFIED_MATCH" if degq else "UNKNOWN",
                "evidence_quote": degq, "evidence_source": "cv" if degq else "none",
                "rationale": "Awarded BSc (UK RQF Level 6) exceeds the Level 3/UCAS academic entry requirements for a Level 6 degree apprenticeship." if degq else "Apprenticeship academic entry requirements not verified.",
                "compensable": True, "compensability": "Higher qualification satisfies the Level 3/UCAS entry requirements." if degq else "Confirm equivalency.",
                "confidence": "high", "job_significance": "core qualification",
            })
            degree_added = True
        elif re.search(r"\b(?:high\s+school\s+diploma|secondary\s+school\s+diploma|high\s+school\s+education|high\s+school\s+equivalent)\b", low):
            degq = _quote_pattern(cv_text, r"BSc\s+(?:in\s+)?Geology[^.|]{0,90}|BSc\s+Geological[^.|]{0,90}", max_len=160)
            if not degq:
                awarded = [d for d in profile.get("degrees") or [] if d.get("obtained")]
                degq = awarded[0].get("evidence_quote") if awarded else None
            unit_rows.append({
                "type": "degree", "original_text": norm_text(unit),
                "normalized": "High school diploma or equivalent (higher qualification acceptable)",
                "category": "D" if is_des else "B",
                "status": "VERIFIED_MATCH" if degq else "UNKNOWN",
                "evidence_quote": degq, "evidence_source": "cv" if degq else "none",
                "rationale": "Awarded BSc degree (UK RQF Level 6) exceeds the high-school diploma/equivalent requirement." if degq else "High-school diploma requirement not verified in chosen CV/profile.",
                "compensable": True, "compensability": "Higher qualification satisfies the requirement." if degq else "Confirm education.",
                "confidence": "high" if degq else "low",
                "job_significance": "desirable" if is_des else "core qualification",
            })
            degree_added = True
        elif re.search(r"\b(?:diploma|HND|HNC)\b[^.]{0,70}(?:technical|engineering|related)|(?:technical|engineering|related)[^.]{0,40}\b(?:diploma|HND|HNC)\b", low):
            degq = _quote_pattern(cv_text, r"BSc\s+(?:in\s+)?Geology[^.|]{0,90}|BSc\s+Geological[^.|]{0,90}", max_len=160)
            if not degq:
                awarded = [d for d in profile.get("degrees") or [] if d.get("obtained")]
                degq = awarded[0].get("evidence_quote") if awarded else None
            or_equivalent = bool(re.search(r"\bor\s+equivalent\b", unit, re.I))
            if not degq:
                status = "UNKNOWN"
                rationale = "Diploma/HND requirement not verified."
                compensability = "Confirm education."
            elif or_equivalent:
                # Higher level alone does not prove equivalence to a different
                # technical discipline; keep the admission conditional.
                status = "PARTIAL_MATCH"
                rationale = (
                    "Awarded BSc Geology (Level 6 science degree) is higher than the stated "
                    "Diploma/HND minimum, but it is not an engineering diploma; the advert allows "
                    "'or equivalent' — employer confirmation of equivalence is required (conditional admission)."
                )
                compensability = "Conditional admission: confirm employer accepts Geology BSc as equivalent to HND in engineering."
            else:
                status = "VERIFIED_MATCH"
                rationale = "Awarded BSc Geology (Level 6 technical science degree) is higher than the stated Diploma/HND minimum."
                compensability = "Higher qualification satisfies the minimum education level."
            unit_rows.append({
                "type": "degree", "original_text": norm_text(unit),
                "normalized": "Diploma/HND in Technical, Engineering or related discipline (or higher)",
                "category": "D" if is_des else "B",
                "status": status,
                "evidence_quote": degq, "evidence_source": "cv" if degq else "none",
                "rationale": rationale,
                "compensable": True, "compensability": compensability,
                "confidence": "medium",
                "job_significance": "desirable" if is_des else "core qualification",
            })
            degree_added = True
        elif (re.search(r"\b(?:degree|bachelor|master|bsc|msc|meng|beng|phd)\b", low)
                and not re.search(r"\b(?:degree\s+apprentice|apprenticeship)\b", low)):
            deg_row = _degree_row(unit, profile)
            if is_des and deg_row["category"] == "A":
                deg_row["category"] = "D"
                if deg_row["status"] == "HARD_BLOCK":
                    deg_row["status"] = "CONFIRMED_GAP"
                deg_row["job_significance"] = "desirable"
            elif is_des:
                deg_row["category"] = "D"
                deg_row["job_significance"] = "desirable"
            unit_rows.append(deg_row)
            degree_added = True

        # ---- Explicit UK ground-investigation/site experience ----
        uk_exp = re.search(
            r"\b(?:previous\s+|prior\s+|demonstrable\s+|proven\s+)?UK\s+"
            r"(?:ground\s+investigation|GI|geotechnical|site\s+investigation|geological)?"
            r"(?:\s+(?:site|field|industry|practical))?\s*experience\b|"
            r"\bexperience\s+(?:of\s+)?(?:working\s+)?in\s+the\s+UK\b",
            low, re.I,
        )
        if uk_exp and not is_des:
            q = _quote_pattern(
                cv_text,
                r"(?:across|within)\s+the\s+UK[^.]{0,130}|UK\s+(?:ground\s+investigation|site|geotechnical)[^.]{0,100}",
                max_len=200,
            )
            unit_rows.append({
                "type": "experience", "original_text": norm_text(unit),
                "normalized": "Previous UK ground investigation / site experience",
                "category": "B", "status": "VERIFIED_MATCH" if q else "CONFIRMED_GAP",
                "evidence_quote": q, "evidence_source": "cv" if q else "none",
                "rationale": "Chosen CV evidences UK ground investigation/site work." if q else "Advert requires previous UK ground investigation/site experience; chosen CV evidences non-UK ground investigation experience only — transferable but the UK requirement is not verified (clarify whether non-UK experience is accepted).",
                "compensable": True, "compensability": "Non-UK ground investigation experience is transferable; confirm acceptance.",
                "confidence": "high" if q else "medium", "job_significance": "core professional",
            })

        # ---- Months of field experience (e.g. minimum three months MWD) ----
        months_handled = False
        if not degree_added:
            mm = re.search(
                r"(?:minimum(?:\s+of)?\s+|at\s+least\s+)?(\d{1,2}|one|two|three|four|five|six|nine|twelve)\s+months?\s+"
                r"(?:of\s+)?([A-Za-z /&-]{0,45}?)\bexperience\b(?:\s+in\s+([A-Za-z /&\-]{2,40}))?",
                unit, re.I,
            )
            if mm:
                word_m = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "nine": 9, "twelve": 12}
                raw_m = mm.group(1).lower()
                months = int(raw_m) if raw_m.isdigit() else word_m.get(raw_m, 0)
                target = (mm.group(3) or mm.group(2) or "").strip(" .,;:-")
                tm = re.search(r"\b(MWD|LWD|geosteering|directional\s+drilling|wireline|wellsite)\b", f"{target} {title}", re.I)
                if tm:
                    target = tm.group(1)
                target_absent = bool(target and not re.search(r"\b" + r"\b|\b".join(re.escape(t) for t in re.findall(r"[A-Za-z]{3,}", target)) + r"\b", cv_text, re.I)) if target else False
                if target_absent:
                    q = _best_skill_evidence(profile, ["ground investigation", "geotechnical testing", "soil sampling/logging"])
                    unit_rows.append({
                        "type": "years_experience", "original_text": norm_text(unit),
                        "normalized": f"Minimum {months} month(s) field experience in {target}",
                        "category": "D" if is_des else "B", "status": "CONFIRMED_GAP",
                        "evidence_quote": q.get("quote") if q else None,
                        "evidence_source": "cv" if q and q.get("quote") else "none",
                        "rationale": f"Requires at least {months} month(s) of field experience in {target}; chosen CV evidences general geological/field experience but no {target} experience — not equivalent.",
                        "compensable": False, "compensability": "Specialist field-experience requirement not evidenced.",
                        "confidence": "medium", "job_significance": "core professional" if not is_des else "desirable",
                    })
                else:
                    q = _best_skill_evidence(profile, ["ground investigation", "geotechnical testing"])
                    unit_rows.append({
                        "type": "years_experience", "original_text": norm_text(unit),
                        "normalized": f"Minimum {months} month(s) field experience" + (f" in {target}" if target else ""),
                        "category": "D" if is_des else "B", "status": "VERIFIED_MATCH" if q else "UNKNOWN",
                        "evidence_quote": q.get("quote") if q else None,
                        "evidence_source": "cv" if q and q.get("quote") else "none",
                        "rationale": "Chosen CV evidences well over the stated minimum field experience (≈8 years geology/field roles)." if q else "Field experience not verified.",
                        "compensable": True, "compensability": "Verified." if q else "Confirm.",
                        "confidence": "medium", "job_significance": "core professional" if not is_des else "desirable",
                    })
                months_handled = True

        # ---- Years of experience ----
        years_handled = False
        yreq = None if months_handled else _extract_years_req(unit)
        if yreq:
            ymin, ymax, domain, _matched = yreq
            skills_here = [
                n for n, _, _ in _skill_names_in(unit)
                if n not in _CONCEPT_SKILL_NAMES and n not in ("cloud concepts",)
            ]
            skills_here = list(dict.fromkeys(skills_here))
            specialty = _years_specialty(unit, title)
            specialty_absent = False
            if specialty:
                spec_tokens = [
                    t for t in re.findall(r"[A-Za-z]{3,}", specialty)
                    if t.lower() not in {"and", "the", "with", "for", "years", "year"}
                ]

                def _spec_token_present(tok: str) -> bool:
                    low = tok.lower()
                    forms = {low}
                    if low.endswith("ing") and len(low) > 5:
                        forms.add(low[:-3])       # engineering -> engineer
                    if low.endswith("ers") and len(low) > 4:
                        forms.add(low[:-1])
                    elif low.endswith("er") and len(low) > 4:
                        forms.add(low)
                    return any(
                        re.search(r"\b" + re.escape(f) + r"(?:s|es)?\b", cv_text, re.I)
                        for f in forms
                    )

                specialty_absent = bool(spec_tokens and not all(_spec_token_present(t) for t in spec_tokens))
            # "1+ years work experience with JavaScript" / "5-10 years geosteering experience" -> named-specialty years requirement
            if specialty_absent:
                adjacent = _best_skill_evidence(profile, ["Python", "C#", ".NET", "ground investigation", "geotechnical testing", "geology"])
                evidence_quote = adjacent.get("quote") if adjacent and adjacent.get("quote") else None
                unit_rows.append({
                    "type": "years_experience", "original_text": norm_text(unit),
                    "normalized": f"{ymin}{'-' + str(ymax) if ymax else '+'} years experience in {specialty}",
                    "category": "D" if is_des else "B", "status": "CONFIRMED_GAP",
                    "evidence_quote": evidence_quote, "evidence_source": "cv" if evidence_quote else "none",
                    "rationale": f"Role requires {ymin}{'-' + str(ymax) if ymax else '+'} years of experience in {specialty}; chosen CV evidences general geology/data experience but no {specialty} experience — general tenure is not equivalent.",
                    "compensable": False,
                    "compensability": "Specialist experience requirement not evidenced; not automatically compensable.",
                    "confidence": "medium", "job_significance": "core professional" if not is_des else "desirable",
                })
                years_handled = True
            elif skills_here and re.search(r"\bwork\s+experience\b|\bexperience\s+(?:with|in|of)\b", low):
                ev = _best_skill_evidence(profile, skills_here)
                alt_skills = skills_here
                if ev and ev.get("quote") and not re.search(r"\bor\b", low):
                    types = set(ev.get("types") or [])
                    etype = ev.get("experience_type")
                    if etype:
                        types.add(etype)
                    if types & {"commercial_experience", "cv_skills_section", "professional_summary", "profile_declaration"}:
                        # Check relevant commercial tenure (not just skill listing)
                        info = _years_from_profile(profile, domain)
                        if info["commercial_years"] >= ymin:
                            status, comp = "VERIFIED_MATCH", True
                            rationale = f"{', '.join(skills_here)} evidenced in chosen CV with ≈{info['commercial_years']:.1f} year(s) commercial {domain} experience."
                        else:
                            status, comp = "PARTIAL_MATCH", True
                            rationale = f"{', '.join(skills_here)} is evidenced, but commercial {domain} tenure ≈{info['commercial_years']:.1f} year(s) is below the {ymin}+ year requirement."
                    else:
                        status, comp = "TRANSFERABLE_MATCH", True
                        rationale = f"{', '.join(skills_here)} is evidenced via {etype or 'portfolio/academic work'}; independent evidence does not equal professional tenure — transferable only."
                    evidence_quote = ev["quote"]
                else:
                    # No direct named-skill evidence; check adjacent skills for compensability narrative
                    adj = _best_skill_evidence(profile, ["Python", "C#", ".NET", "JavaScript", "TypeScript", "Java"]) if domain == "software" else None
                    evidence_quote = adj.get("quote") if adj and adj.get("quote") else None
                    status, comp = "CONFIRMED_GAP", bool(adj)
                    rationale = (
                        f"{ymin}+ year(s) of work experience specifically with {', '.join(skills_here)} is not evidenced in the chosen CV"
                        + (f"; adjacent programming evidence ({adj.get('skill')}) exists but does not replace the named requirement." if adj else ".")
                    )
                label = f"{ymin}{'-' + str(ymax) if ymax else '+'} years work experience with {' or '.join(skills_here)}"
                unit_rows.append({
                    "type": "years_experience", "original_text": norm_text(unit), "normalized": label,
                    "category": "D" if is_des else "B", "status": status, "evidence_quote": evidence_quote,
                    "evidence_source": "cv" if evidence_quote else "none", "rationale": rationale,
                    "compensable": comp,
                    "compensability": "Adjacent skill may be trainable, but named experience gap must be confirmed." if status != "VERIFIED_MATCH" else "Verified.",
                    "confidence": "medium", "job_significance": "core professional" if not is_des else "desirable",
                })
            else:
                res = _status_for_years(profile, ymin, ymax, domain, training_offered=training_ctx)
                label = f"{ymin}-{ymax} years {domain} experience" if ymax else f"{ymin}+ years {domain} experience"
                unit_rows.append({
                    "type": "years_experience", "original_text": norm_text(unit), "normalized": label,
                    "category": "D" if is_des else "B", "status": res["status"],
                    "evidence_quote": res.get("evidence_quote"), "evidence_source": res.get("evidence_source") or "none",
                    "rationale": res["rationale"], "compensable": res["compensable"],
                    "compensability": "Transferable/adjacent experience may partly compensate; confirm." if res["compensable"] and res["status"] != "VERIFIED_MATCH" else ("Verified." if res["status"] == "VERIFIED_MATCH" else "Not compensable."),
                    "confidence": res["confidence"], "job_significance": "core professional" if not is_des else "desirable",
                })
            years_handled = True

        # ---- Professional certification / chartership ----
        cert_m = None if (degree_added or years_handled) else re.search(
            r"\b(CGeol|CEng|IEng|CSci|P\.?Eng|professional\s+registration|CSCS(?:\s+card)?|SMSTS|SSSTS|"
            r"(?:on\s+and\s+offshore\s+|offshore\s+)?safety\s+certificates?|"
            r"first\s+aid|CPR|IPAF|IWCF|IADC(?:\s+Well\s+Control(?:\s+Level\s+\d)?)?|BOSIET|"
            r"OGUK\s+medical|offshore\s+medical|4WD\s+certificate)\b", unit, re.I)
        if not cert_m and not is_des and re.search(
                r"\b(?:must\s+be\s+chartered|chartered\s+(?:status|engineer|geologist)\s+(?:required|essential)|"
                r"(?:CEng|CGeol)\s+(?:required|essential)|chartered\s+required)\b", low):
            cert_m = re.search(r"(chartered)", low)
        if cert_m:
            token = cert_m.group(1)
            q = _quote_pattern(cv_text, re.escape(token), max_len=160)
            if not q and token.upper() == "CSCS":
                q = _quote_pattern(cv_text, r"CSCS\s+White\s+Card", max_len=160)
            if not q and token.upper() == "BOSIET":
                q = _quote_pattern(cv_text, r"OPITO\s+BOSIET[^.]{0,60}", max_len=140)
            has = bool(q) and not re.search(r"willing\s+to\s+undertake", q or "", re.I)
            token_low = token.lower()
            obtainable_tokens = (
                "cscs", "smsts", "sssts", "first aid", "cpr", "ipaf", "bosiet",
                "oguk medical", "offshore medical", "4wd certificate", "safety certificate",
            )
            timing = _certificate_timing(unit, status="LEARNABLE_GAP")
            obtainable = bool(re.search(
                r"\b(?:obtainable|willing\s+to\s+work\s+towards|training\s+(?:will\s+be\s+)?provided|"
                r"full\s+training|support\s+(?:for|towards)|sponsor|learn\s+the\s+job\s+role)\b", low,
            )) or any(t in token_low for t in obtainable_tokens)
            # Offshore safety/medical/first-aid/induction cards are obtainable
            # before start and must never create a Hard Block on their own.
            safety_cert = any(t in token_low for t in (
                "safety", "medical", "bosiet", "first aid", "cpr", "cscs", "smsts",
                "sssts", "ipaf", "4wd", "oguk",
            ))
            if has:
                status, comp, rationale = "VERIFIED_MATCH", True, f"{token} evidenced in chosen CV."
                cat = "D" if is_des else ("A" if timing == "before_application" and not safety_cert else "B")
            elif is_des:
                status, comp, rationale, cat = "CONFIRMED_GAP", True, f"{token} not evidenced (desirable).", "D"
            elif timing == "before_application" and not safety_cert:
                status, comp, rationale, cat = "HARD_BLOCK", False, (
                    f"{token} must already be held before application and is not evidenced in the chosen CV/profile."
                ), "A"
            elif obtainable or training_ctx or safety_cert:
                status, comp, rationale, cat = "LEARNABLE_GAP", True, (
                    f"{token} not currently held; advert/training indicates an obtainable/trainable route "
                    "(timing: before start/employer-provided/unknown) — confirm timing; not a Hard Block."
                ), "B"
            elif "iwcf" in token_low or "iadc" in token_low:
                status, comp, rationale, cat = "CONFIRMED_GAP", True, f"Valid {token} well-control certification is not held; requires training/assessment — substantive gap, confirm route.", "B"
            else:
                status, comp, rationale, cat = "HARD_BLOCK", False, f"{token} is a mandatory professional certification/licence not evidenced in chosen CV/profile.", "A"
            unit_rows.append({
                "type": "certification", "original_text": norm_text(unit),
                "normalized": ("Desirable certification: " if is_des else "Mandatory certification: ") + token,
                "category": cat, "status": status, "evidence_quote": q,
                "evidence_source": "cv" if q else "none", "rationale": rationale, "compensable": comp,
                "compensability": "Learner/obtainable route." if comp and status != "VERIFIED_MATCH" else ("Held." if status == "VERIFIED_MATCH" else "Not held; mandatory."),
                "confidence": "high", "job_significance": "critical eligibility" if cat == "A" else ("desirable" if is_des else "core professional"),
            })

        # ---- Skills / soft concepts ----
        soft_willingness = bool(re.search(
            r"willingness\s+to\s+learn|willing\s+to\s+learn|curious\s+and\s+eager|eager\s+to\s+learn|"
            r"openness\s+to\s+feedback|coachability|developing\s+new\s+skills", low))
        if not years_handled and not soft_willingness:
            skill_groups = []
            for names, alt in _extract_skill_groups(unit):
                concrete = [n for n in names if n not in _CONCEPT_SKILL_NAMES]
                # Keep group if at least one concrete skill name; for alternative groups keep all labels for transparency
                if concrete:
                    if alt:
                        # remove concept-only names from alternative group unless all removed
                        kept = concrete
                        skill_groups.append((kept, True))
                    else:
                        skill_groups.append((concrete, False))
            if skill_groups:
                for names, alt in skill_groups:
                    cat = "D" if is_des else ("C" if any(n in ("communication", "collaboration", "ownership", "willingness to learn", "problem solving", "customer-facing") or n in _SUPPORTING_SKILL_NAMES for n in names) else "B")
                    unit_rows.append(_skill_row_from_group(unit, names, profile, cat,
                                                           training_offered=training_ctx, alternatives=alt))
            # Concept/soft fallback only when this unit has no specific row yet.
            # v0.5.4: never append a generic "Related requirement" duplicate on top
            # of an already extracted degree/skill/years row from the same unit.
            if not unit_rows:
                ccat = "D" if is_des else "B"
                crow = _generic_concept_row(unit, profile, cv_text, ccat, training_offered=training_ctx)
                if crow and not any(_overlap(crow["normalized"], r["normalized"]) >= 0.8 for r in unit_rows):
                    unit_rows.append(crow)
            # Split "globally mobile ... willing to work field-based ..." into two distinct requirements.
            if re.search(r"globally\s+mobile", low) and re.search(r"willing\s+to\s+work\s+field|field-based\s+operational", low):
                q = _quote_pattern(cv_text, r"Available\s+for\s+UK\s+and\s+international\s+assignments[^.]{0,130}")
                if q:
                    unit_rows.append({
                        "type": "experience", "original_text": norm_text(unit),
                        "normalized": "Willing to work in a field-based operational environment",
                        "category": "D" if is_des else "B", "status": "VERIFIED_MATCH", "evidence_quote": q,
                        "evidence_source": "cv",
                        "rationale": "Chosen CV explicitly states availability for offshore and onshore fieldwork and rotational work schedules; CV also evidences field/site roles.",
                        "compensable": True, "compensability": "Verified availability for field-based operational work.",
                        "confidence": "medium", "job_significance": "core professional",
                    })
        elif soft_willingness and not unit_rows:
            crow = _generic_concept_row(unit, profile, cv_text, "D" if is_des else "C", training_offered=training_ctx)
            if crow:
                unit_rows.append(crow)

        # De-duplicate within this unit
        seen_unit: set[str] = set()
        for r in unit_rows:
            k = norm_key(r.get("normalized"))
            if not k or k in seen_unit:
                continue
            # Identical normalized requirement already extracted from another sentence -> dedupe globally below
            seen_unit.add(k)
            rows.append(r)

    level_row = _seniority_row(title, desc, profile)
    if level_row:
        rows.append(level_row)
    scope_row = _senior_scope_row(title, desc, profile)
    if scope_row:
        rows.append(scope_row)
    # International roles with unstated visa/relocation terms carry an explicit supporting uncertainty.
    loc_low = (location_text or "").lower()
    if (loc_low and not re.search(r"\buk\b|united\s+kingdom|britain|england|scotland|wales|remote\s*\(uk|uk\s*remote", loc_low)
            and re.search(r"\b(?:visa|relocation|work\s+authori[sz]ation|sponsorship)\b[^.]{0,45}\b(?:not\s+(?:stated|specified|captured|confirmed)|not\s+provided\s+in\s+the\s+ad)\b", desc, re.I)
            and not any(r.get("category") == "A" and r.get("type") == "right_to_work" for r in rows)):
        rows.append({
            "type": "right_to_work", "original_text": norm_text(desc[-260:]),
            "normalized": "Work authorization / visa / relocation terms not stated for this non-UK role",
            "category": "C", "status": "UNKNOWN", "evidence_quote": None, "evidence_source": "none",
            "rationale": "Advert does not state visa sponsorship, relocation or local work-authorization terms; confirm before applying — supporting uncertainty, not a Hard Block.",
            "compensable": True, "compensability": "Confirm visa/relocation terms with employer.",
            "confidence": "low", "job_significance": "supporting uncertainty",
        })

    status_rank = {
        "VERIFIED_MATCH": 5, "TRANSFERABLE_MATCH": 4, "PARTIAL_MATCH": 3,
        "LEARNABLE_GAP": 2, "UNKNOWN": 1, "CONFIRMED_GAP": 0, "HARD_BLOCK": 0,
    }
    by_key: dict[str, dict[str, Any]] = {}
    dedup: list[dict[str, Any]] = []
    for r in rows:
        key = norm_key(r.get("normalized"))
        if not key:
            continue
        # Same requirement normalized (especially concept rows) counted once.
        if key in by_key:
            existing = by_key[key]
            # Keep the stronger-evidence row for the same requirement; never double count.
            if status_rank.get(r.get("status"), 0) > status_rank.get(existing.get("status"), 0):
                existing.update({k: r.get(k) for k in ("status", "evidence_quote", "evidence_source", "rationale", "compensable", "compensability", "confidence")})
            continue
        # Avoid double-counting near-identical skill wordings from the same sentence
        if any(_overlap(e.get("normalized", ""), r.get("normalized", "")) >= 0.92 and e.get("type") == r.get("type") for e in dedup):
            continue
        by_key[key] = r
        dedup.append(r)
    substantive_now = [r for r in dedup if r.get("category") != "A"]
    specific_now = [r for r in substantive_now if not str(r.get("normalized") or "").startswith("Related requirement")]
    weight_now = sum(WEIGHTS.get(r.get("category", ""), 0.0) for r in substantive_now)
    extras = []
    if len(specific_now) < 4 or weight_now < 14.0:
        extras = _extract_capability_rows(desc, title, cv_text, profile, dedup, location_text=location_text)
    for r in extras:
        key = norm_key(r.get("normalized"))
        if not key or key in by_key:
            continue
        by_key[key] = r
        dedup.append(r)
    # Named technical tools/methods mentioned in duties: supporting gaps only,
    # never treated as critical prerequisites or Hard Blocks.
    existing_blob = " ".join(f"{r.get('normalized','')} {r.get('original_text','')}" for r in dedup).lower()
    has_req_sec_scan = any(sec == "requirements" and len(u) > 20 for u, sec in units)
    for label, req_re, cv_re, learnable, duty_level in _SPECIALTY_TERMS:
        if label.lower() in existing_blob:
            continue
        for unit, section in units:
            if not re.search(req_re, unit, re.I):
                continue
            if _is_benefit_unit(unit) or re.search(r"\b(?:salary|benefits|sponsorship|relocation)\b", unit.lower()) and not re.search(r"\b(?:experience|using|knowledge|familiarity|proficiency|operate|maintain|interpret|process)\b", unit, re.I):
                continue
            q = _quote_pattern(cv_text, cv_re, max_len=180)
            duty_context = section in ("duties", "about") or (section == "unknown" and has_req_sec_scan)
            if q:
                status = "VERIFIED_MATCH"
                rationale = f"{label} evidenced in chosen CV."
            elif duty_context:
                status = "PARTIAL_MATCH"
                rationale = f"{label} appears in role duties; adjacent geotechnical/data experience is transferable, but direct evidence is not in the chosen CV (partial)."
            else:
                status = "LEARNABLE_GAP" if learnable else "CONFIRMED_GAP"
                rationale = (f"{label} appears in role requirements but is not evidenced in the chosen CV"
                             + ("; trainable tool/technique — confirm learning route." if learnable else "; specialist gap."))
            r = {
                "type": "capability", "original_text": norm_text(unit)[:340],
                "normalized": f"Capability: {label}",
                "category": "C" if duty_context else "B",
                "status": status, "evidence_quote": q, "evidence_source": "cv" if q else "none",
                "rationale": rationale, "compensable": True if status != "HARD_BLOCK" else False,
                "compensability": "Trainable/adjacent route may compensate; confirm." if status != "VERIFIED_MATCH" else "Verified.",
                "confidence": "medium" if q else "low",
                "job_significance": "supporting" if duty_context else "core professional",
                "source": "deterministic_capability",
            }
            key = norm_key(r["normalized"])
            if key not in by_key:
                by_key[key] = r
                dedup.append(r)
            break
    # Final classification/dedupe pass (v0.5.4): mark requirement type and
    # dimension, drop service/company/future-duty items from the matrix, and
    # collapse cross-wording duplicates (e.g. high-school diploma + generic
    # "high school diploma previous").
    status_rank = {
        "VERIFIED_MATCH": 5, "TRANSFERABLE_MATCH": 4, "PARTIAL_MATCH": 3,
        "LEARNABLE_GAP": 2, "UNKNOWN": 1, "CONFIRMED_GAP": 0, "HARD_BLOCK": 0,
    }
    entry_ctx = bool(_ENTRY_CONTEXT_RE.search(f"{title} {desc[:2500]}")) and not bool(
        _HIGH_SENIORITY_TITLE_RE.search(title or "")
    )
    classified: list[dict[str, Any]] = []
    by_concept: dict[str, dict[str, Any]] = {}
    for r in dedup:
        cls = classify_requirement_item(
            r.get("original_text") or "", normalized=r.get("normalized"),
            category=r.get("category"), status=r.get("status"), title=title,
        )
        if cls.get("dimension") == "excluded":
            continue
        r = dict(r)
        r.update(cls)
        r["explicit_requirement"] = bool(
            _EXPLICIT_REQUIREMENT_RE.search(r.get("original_text") or "")
        )
        if (
            entry_ctx
            and r.get("status") == "LEARNABLE_GAP"
            and r.get("category") == "B"
            and (
                r.get("source") == "deterministic_capability"
                or (r.get("type") in ("experience", "years_experience", "certification") and not _row_named_skills(r))
            )
        ):
            r.update({
                "requirement_type": "employer_trained_skill",
                "dimension": "professional",
                "scored": True,
                "in_matrix": True,
                "employer_trained": True,
                "reason": "entry-level/training context — employer trains this capability/experience",
            })
        ck = _row_concept_key(r)
        # Only merge same-type concept duplicates; do not collapse distinct
        # soft qualities or different eligibility jurisdictions.
        prev = by_concept.get(ck)
        if prev is not None and prev.get("category") == r.get("category"):
            if status_rank.get(r.get("status"), 0) > status_rank.get(prev.get("status"), 0):
                keep_meta = {k: prev.get(k) for k in ("id", "category", "category_label") if k in prev}
                prev.update(r)
                prev.update({k: v for k, v in keep_meta.items() if v is not None})
            continue
        by_concept[ck] = r
        classified.append(r)
    return classified


def _senior_scope_row(title: str, desc: str, profile: dict[str, Any]) -> dict[str, Any] | None:
    jlvl, _ = _title_level(title, desc)
    if not jlvl or jlvl < 4:
        return None
    t = norm_text(title).lower()
    data_role = bool(re.search(r"data|software|developer|engineer|architect|platform|ai|ml", t))
    desc_low = norm_text(desc).lower()
    if data_role and jlvl >= 6 and re.search(r"technical\s+ownership|enterprise-scale|leadership|mentoring", desc_low):
        q_lines = "\n".join((b for e in profile.get("experiences") or [] for b in e.get("bullets") or []))
        q = _cv_text_quote(q_lines, r"Lead\s+daily[^.]{0,130}|supervis(?:e|ing)[^.]{0,110}", max_len=240)
        return {
            "type": "seniority", "original_text": norm_text(title),
            "normalized": "Enterprise-scale technical ownership, leadership and mentoring",
            "category": "B", "status": "PARTIAL_MATCH" if q else "CONFIRMED_GAP",
            "evidence_quote": q, "evidence_source": "cv" if q else "none",
            "rationale": "Leadership evidence is limited to field/site supervision and coordination; enterprise-scale data engineering technical ownership and mentoring at Principal level are not evidenced (partial/transferable only)." if q else "No enterprise-scale technical ownership/leadership/mentoring evidence in chosen CV.",
            "compensable": False, "compensability": "Not realistically compensable at Principal level without enterprise technical leadership.",
            "confidence": "medium", "job_significance": "core professional", "level_gap": jlvl - 3,
        }
    if data_role and re.search(r"greenfield|from\s+scratch|ownership\s+of\s+architecture|architecture,?\s+engineering\s+and\s+delivery|technical\s+ownership|mentor(?:ing)?\s+junior|leading\s+(?:a\s+)?team", desc_low):
        return {
            "type": "seniority", "original_text": norm_text(title),
            "normalized": "Senior architecture ownership / technical leadership (greenfield platform)",
            "category": "B", "status": "CONFIRMED_GAP", "evidence_quote": None, "evidence_source": "none",
            "rationale": "Advert requires ownership of architecture/engineering delivery or technical leadership at Senior level; chosen CV evidences software/data delivery and independent projects but no senior architecture ownership, greenfield platform ownership or team technical leadership — core gap.",
            "compensable": False, "compensability": "Not evidenced; senior scope gap is not automatically compensable.",
            "confidence": "medium", "job_significance": "core professional", "level_gap": 1,
        }
    return None


def _title_level(title: str, desc: str) -> tuple[int | None, str | None]:
    t = norm_text(title).lower()
    patterns = [
        (7, r"\b(director|head\s+of|vp|vice\s+president|chief)\b"),
        (6, r"\b(principal|staff\s+engineer|architect)\b"),
        (5, r"\b(manager|lead\s+engineer|technical\s+lead|engineering\s+lead|team\s+lead)\b"),
        (4, r"\b(senior|sr\.?)\b"),
        (3, r"\b(associate|intermediate|mid[-\s]level)\b"),
        (2, r"\b(junior|graduate|trainee|entry[-\s]level|early\s+career)\b"),
        (1, r"\b(apprentice|intern|assistant)\b"),
    ]
    for lvl, pat in patterns:
        if re.search(pat, t):
            return lvl, re.search(pat, t).group(0) if re.search(pat, t) else None
    return None, None


def _candidate_level(profile: dict[str, Any], title: str) -> int:
    # Candidate: geology ~8 yrs incl site lead (mid), software/data ~2.5 commercial + 4 independent (junior/mid)
    t = norm_text(title).lower()
    geo_role = bool(re.search(r"geolog|geotechnical|ground|geotechnical|offshore|site", t)) and not re.search(r"data|software|developer", t)
    exps = profile.get("experiences") or []
    if geo_role:
        geo_years = _years_from_profile(profile, "geology")["commercial_years"]
        leadership = any(re.search(r"lead|supervis", " ".join(e.get("bullets") or []), re.I) for e in exps if e.get("domain") == "engineering_geology")
        if geo_years >= 8 and leadership:
            return 3
        if geo_years >= 5:
            return 3
        return 2 if geo_years >= 1 else 1
    data_years = _years_from_profile(profile, "software")["commercial_years"]
    if data_years >= 5:
        return 4
    if data_years >= 2:
        return 3  # junior/mid; no technical ownership/mentoring in data
    if data_years > 0:
        return 2
    return 1


def _seniority_row(title: str, desc: str, profile: dict[str, Any]) -> dict[str, Any] | None:
    jlvl, match_word = _title_level(title, desc)
    if not jlvl or jlvl < 4:
        return None
    clvl = _candidate_level(profile, title)
    diff = jlvl - clvl
    if diff <= 0:
        return None
    # Find verbatim source for quote: title if present in desc or title itself (allowed)
    title_n = norm_text(title)
    desc_n = norm_text(desc)
    quote = title_n if (quote_in(title_n, desc_n) or title_n) else title_n
    original = title_n if quote_in(title_n, desc_n) else title_n
    # Prefer a phrase from description if it mentions leadership/ownership/years
    m = re.search(r"[^.]{0,60}(?:technical\s+ownership|leadership|mentoring|extensive\s+experience|proven\s+experience)[^.]{0,120}", desc_n, re.I)
    if m and len(m.group(0).strip()) > 12:
        original = m.group(0).strip(" .,;:-")
    if diff >= 2:
        status, comp = "CONFIRMED_GAP", False
        rationale = f"Advert level '{match_word}' / {title} is materially above the candidate's evidenced level (≈level {clvl}): no evidence of enterprise-scale technical ownership/leadership/mentoring at this seniority in the chosen CV."
        cat = "B"
    else:
        status, comp = "PARTIAL_MATCH", True
        rationale = f"Advert level '{match_word}' is one step above the candidate's evidenced level (≈level {clvl}); relevant domain experience supports partial transfer, but seniority scope needs confirmation."
        cat = "B"
    return {
        "type": "seniority",
        "original_text": original,
        "normalized": f"Seniority level: {match_word or title} (title level {jlvl} vs candidate ≈{clvl})",
        "category": cat,
        "status": status,
        "evidence_quote": None,
        "evidence_source": "none",
        "rationale": rationale,
        "compensable": comp,
        "compensability": "Not realistically compensable at Principal/Lead level without demonstrated senior scope." if not comp else "Seniority scope may be bridgeable; confirm.",
        "confidence": "medium",
        "job_significance": "core professional",
        "level_gap": diff,
    }


# ---------------------------------------------------------------------------
# semantic assessment validation / reconciliation
# ---------------------------------------------------------------------------

def _row_category(value: Any) -> str | None:
    return _CATEGORY_ALIASES.get(str(value or "").strip().lower())


def _row_status(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if raw in STATUSES:
        return raw
    return _STATUS_ALIASES.get(raw.lower(), "UNKNOWN")


def _validate_quote(quote: Any, source: str | None, *, cv_text: str, profile: dict[str, Any]) -> tuple[str | None, str, bool]:
    """Return (quote, resolved_source, valid)."""
    q = norm_text(str(quote or "")).strip()
    if len(q) < 3:
        return None, "none", False
    src = str(source or "cv").strip().lower()
    if src in ("profile", "permanent_profile", "applicant_profile"):
        if quote_in(q, profile.get("profile_source_text") or ""):
            return q, "profile", True
        # Fallback: exact quote may be in CV
        if quote_in(q, cv_text):
            return q, "cv", True
        return None, "none", False
    if quote_in(q, cv_text):
        return q, "cv", True
    if quote_in(q, profile.get("profile_source_text") or ""):
        return q, "profile", True
    return None, "none", False


_GENERIC_REQUIREMENT_FRAGMENT_RE = re.compile(
    r"^(?:familiarity|familiar|exposure|experience|knowledge|understanding|proficiency|ability|"
    r"skills?|competenc(?:y|ies)|qualifications?|requirements?|degree)"
    r"(?:\s+(?:with|in|of|to|and))?$",
    re.I,
)


def _is_generic_requirement_fragment(original: str, normalized: str) -> bool:
    """Reject dangling heading-like fragments such as 'Familiarity with'."""
    norm = norm_text(normalized).strip(" .,;:-").lower()
    if norm and _GENERIC_REQUIREMENT_FRAGMENT_RE.fullmatch(norm):
        return True
    orig = norm_text(original).strip(" .,;:-").lower()
    if orig and _GENERIC_REQUIREMENT_FRAGMENT_RE.fullmatch(orig):
        return True
    if _GENERIC_REQUIREMENT_FRAGMENT_RE.match(orig) and len(_meaningful_tokens(orig)) <= 1:
        return True
    return False


def validate_semantic_assessment(
    assessment: Any, *, desc: str, title: str, cv_text: str, profile: dict[str, Any],
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    rows: list[dict[str, Any]] = []
    dismissals: list[dict[str, Any]] = []
    excluded_items: list[dict[str, Any]] = []
    if assessment is None:
        return {"rows": [], "dismissals": [], "errors": [], "warnings": [], "submitted": 0,
                "valid": 0, "invalid": 0, "downgraded": 0, "contradictions": [], "excluded": []}
    if isinstance(assessment, list):
        req_list = assessment
        meta = {}
    elif isinstance(assessment, dict):
        req_list = assessment.get("requirements") or assessment.get("matrix") or []
        meta = assessment
    else:
        return {"rows": [], "dismissals": [], "errors": ["assessment must be an object or list"],
                "warnings": [], "submitted": 0, "valid": 0, "invalid": 0, "downgraded": 0, "contradictions": []}
    if not isinstance(req_list, list):
        return {"rows": [], "dismissals": [], "errors": ["assessment.requirements must be a list"],
                "warnings": [], "submitted": 0, "valid": 0, "invalid": 0, "downgraded": 0, "contradictions": []}
    submitted = 0
    invalid = 0
    downgraded = 0
    valid = 0
    seen_keys: set[str] = set()
    for idx, raw in enumerate(req_list):
        if not isinstance(raw, dict):
            invalid += 1
            errors.append(f"row {idx}: not an object")
            continue
        submitted += 1
        original_raw = raw.get("original_text") or raw.get("source_quote") or raw.get("quote_from_job")
        original = norm_text(str(original_raw or "")).strip(" .,;:-•")
        if len(original) < 4 or not (quote_in(original, desc) or quote_in(original, title)):
            invalid += 1
            warnings.append(f"row {idx}: original_text not found verbatim in job description/title — rejected")
            continue
        category = _row_category(raw.get("category"))
        if not category:
            invalid += 1
            warnings.append(f"row {idx}: invalid category {raw.get('category')!r} — rejected")
            continue
        normalized = norm_text(str(raw.get("normalized") or raw.get("normalized_requirement") or original)).strip(" .,;:-")
        norm = normalized or original
        if _is_generic_requirement_fragment(original, norm):
            invalid += 1
            warnings.append(f"row {idx}: generic fragment '{norm[:50]}' rejected — not a complete requirement")
            continue
        key = norm_key(norm)
        if key in seen_keys:
            warnings.append(f"row {idx}: duplicate requirement deduplicated ({norm[:60]})")
            continue
        seen_keys.add(key)
        status = _row_status(raw.get("status"))
        cls = classify_requirement_item(
            original, normalized=norm, category=category, status=status, title=title,
        )
        # Explicit semantic override for future-duty judgment is accepted only
        # for that non-scored classification; service/company metadata can
        # never enter the Requirement Evidence Matrix.
        declared_type = norm_text(str(raw.get("requirement_type") or raw.get("category_type") or "")).lower().replace(" ", "_")
        if declared_type in ("future_duty", "future_duties", "duty", "responsibility"):
            cls = {**cls, "requirement_type": "future_duty", "dimension": "excluded",
                   "scored": False, "in_matrix": False,
                   "reason": "semantic assessment marked this as future duty, not a prerequisite"}
        if declared_type in ("employer_trained_skill", "employer_trained") and cls.get("dimension") != "excluded":
            cls = {**cls, "requirement_type": "employer_trained_skill", "dimension": "professional",
                   "scored": True, "in_matrix": True, "employer_trained": True,
                   "reason": "employer-trained skill; entry-level/training route"}
        if cls.get("dimension") == "excluded":
            excluded_items.append({
                "index": idx, "requirement": norm[:160], "original_text": original[:160],
                "requirement_type": cls.get("requirement_type"),
                "reason": cls.get("reason"),
            })
            warnings.append(
                f"row {idx}: {cls.get('requirement_type')} — excluded from requirement matrix ({cls.get('reason')})"
            )
            continue
        rationale = norm_text(str(raw.get("rationale") or raw.get("reason") or ""))
        compensable_raw = raw.get("compensable")
        if isinstance(compensable_raw, str):
            comp_text = compensable_raw.lower()
            compensable = not bool(re.search(r"\b(not|no|cannot|can't|n't)\b", comp_text))
            comp_note = compensable_raw
        elif isinstance(compensable_raw, bool):
            compensable = compensable_raw
            comp_note = norm_text(str(raw.get("compensability") or raw.get("compensation") or ""))
        else:
            compensable = status in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP")
            comp_note = norm_text(str(raw.get("compensability") or raw.get("compensation") or ""))
        if raw.get("not_a_requirement") is True or raw.get("dismissed") is True:
            dismissals.append({"original_text": original, "normalized": norm, "rationale": rationale})
            submitted -= 1
            continue
        # HARD_BLOCK only allowed for category A critical non-condition requirements
        if status == "HARD_BLOCK" and category != "A":
            status = "CONFIRMED_GAP"
            downgraded += 1
            warnings.append(f"row {idx}: HARD_BLOCK on non-critical category {category} converted to CONFIRMED_GAP")
        if status == "HARD_BLOCK" and cls.get("dimension") == "condition":
            status = "CONFIRMED_GAP"
            downgraded += 1
            warnings.append(f"row {idx}: HARD_BLOCK on employment condition converted to non-scored condition gap")
        # Certificates: only an explicit before-application/active requirement can
        # Hard Block; unknown timing is a gap/clarification, never a Hard Block.
        cert_timing = cls.get("certificate_timing")
        if status == "HARD_BLOCK" and cert_timing and cert_timing != "before_application":
            if cert_timing in ("employer_provided_or_trainable", "trainable_or_obtainable", "before_start"):
                status = "LEARNABLE_GAP"
                compensable = True
            else:
                status = "UNKNOWN"
            downgraded += 1
            warnings.append(
                f"row {idx}: certificate HARD_BLOCK downgraded to {status} — timing is {cert_timing}, not proven before-application"
            )
        if status == "HARD_BLOCK" and len(rationale) < 8:
            status = "UNKNOWN"
            downgraded += 1
            warnings.append(f"row {idx}: HARD_BLOCK without rationale downgraded to UNKNOWN")
        # Validate evidence
        quote_raw = raw.get("evidence_quote") or raw.get("cv_evidence") or raw.get("evidence")
        source_raw = raw.get("evidence_source") or raw.get("source")
        q, src, q_ok = _validate_quote(quote_raw, source_raw, cv_text=cv_text, profile=profile)
        needs_evidence = status in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH")
        if needs_evidence:
            if not quote_raw or not q_ok:
                status = "UNKNOWN"
                downgraded += 1
                warnings.append(f"row {idx}: {raw.get('status')} without verifiable CV/profile evidence → downgraded to UNKNOWN")
                rationale = (rationale + " " if rationale else "") + "[MCP: unsupported claim downgraded — evidence quote missing or not found in chosen CV/profile]"
                q, src = None, "none"
            else:
                rationale = rationale or "Evidence quote verified in " + ("Permanent Profile" if src == "profile" else "chosen CV") + "."
                # A verified quote must actually support the named skill/tool
                # claimed. A CV quote about Excel cannot prove Power BI or Docker.
                req_skills = _row_named_skills({"normalized": norm, "original_text": original})
                if req_skills:
                    q_text = norm_text(q or "").lower()
                    q_skills = {n for n, _s, _e in _skill_names_in(q or "")}
                    supported = False
                    for sk in req_skills:
                        aliases = [sk, *_SKILL_ALIASES.get(sk, [])]
                        if sk in q_skills or any(str(a).lower() in q_text for a in aliases):
                            supported = True
                            break
                    if not supported:
                        status = "UNKNOWN"
                        downgraded += 1
                        warnings.append(
                            f"row {idx}: evidence quote does not mention required skill(s) "
                            f"{', '.join(sorted(req_skills))} → downgraded to UNKNOWN"
                        )
                        rationale = (
                            (rationale + " " if rationale else "")
                            + "[MCP: quote verified in CV but does not evidence the named requirement skill(s)]"
                        )
                        q, src = None, "none"
        elif quote_raw and not q_ok:
            warnings.append(f"row {idx}: evidence quote for {status} not found — quote discarded")
            q, src = None, "none"
        if status in ("CONFIRMED_GAP", "HARD_BLOCK", "LEARNABLE_GAP") and not rationale:
            rationale = f"Requirement assessed as {status} based on the job advert and chosen CV/profile."
            warnings.append(f"row {idx}: missing rationale added for {status}")
        if status == "HARD_BLOCK" and category == "A" and len(rationale) < 8:
            status = "UNKNOWN"
            downgraded += 1
            warnings.append(f"row {idx}: critical HARD_BLOCK without rationale downgraded to UNKNOWN")
        if status == "CONFIRMED_GAP" and category == "A":
            # critical confirmed gap is treated as hard block by scoring
            comp_note = comp_note or "Critical eligibility requirement confirmed unmet."
        if status == "HARD_BLOCK" and category == "A":
            compensable = False
        if category == "A":
            # Prefer the verbatim advert quote; a shortened normalized label
            # such as "3 of last 5 years" must not add a spurious 5-year floor.
            res_check = _match_uk_residence(original, profile)
            if res_check is None:
                res_check = _match_uk_residence(norm, profile)
            if res_check and res_check[0]:
                status = "VERIFIED_MATCH"
                compensable = True
                q = res_check[1]
                src = "profile"
                rationale = res_check[2]
        positive = status in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH")
        gap_text = ""
        if not positive:
            gap_text = (
                f"{status}: {norm[:180]}"
                + (f" — {comp_note[:120]}" if comp_note else "")
            )
        if status in ("HARD_BLOCK", "CONFIRMED_GAP") and category == "A":
            impact = "critical condition — подтверждённое препятствие/Hard Block, исключает автоматическую рекомендацию"
        elif status == "UNKNOWN" and category == "A":
            impact = "critical condition — неизвестно, баллы не начисляются; требуется уточнение до подачи"
        elif status == "UNKNOWN":
            impact = "неизвестно — в знаменателе без баллов; уточнить и переоценить"
        elif status == "CONFIRMED_GAP":
            impact = "подтверждённый пробел — снижает Candidate Match/может ограничить подачу"
        elif status == "LEARNABLE_GAP":
            if cls.get("requirement_type") == "employer_trained_skill":
                impact = "работодатель обучает навыку — частичный зачёт 85% (до 90% при обосновании)"
            else:
                impact = "конкретный осваиваемый пробел — частичный зачёт 40%"
        elif status == "PARTIAL_MATCH":
            impact = "частичное соответствие — зачёт 60%, подтвердить остаток требования"
        elif status == "TRANSFERABLE_MATCH":
            impact = "переносимый опыт с доказательством — зачёт 85%"
        else:
            impact = "подтверждённое соответствие — полный зачёт 100%"
        row = {
            "type": str(raw.get("type") or "requirement")[:40],
            "original_text": original,
            "normalized": norm[:220],
            "category": category,
            "category_label": CATEGORY_LABEL.get(category, "supporting"),
            "importance": category,
            "status": status,
            "evidence_quote": q,
            "evidence_source": src,
            "evidence_link": (
                "cv:chosen" if src == "cv" else ("profile:confirmed" if src == "profile" else None)
            ),
            "rationale": rationale[:420],
            "gap": gap_text[:300] or None,
            "decision_impact": impact,
            "compensable": bool(compensable),
            "compensability": comp_note[:240],
            "confidence": str(raw.get("confidence") or "medium").lower()[:10],
            "job_significance": str(raw.get("job_significance") or CATEGORY_LABEL.get(category) or "")[:80],
            "source": "semantic",
            "alternatives": raw.get("alternatives") if isinstance(raw.get("alternatives"), list) else None,
            "validation": "ok" if (not needs_evidence or q_ok) else "downgraded",
            "requirement_type": cls.get("requirement_type"),
            "dimension": cls.get("dimension"),
            "scored": bool(cls.get("scored")),
            "in_matrix": bool(cls.get("in_matrix")),
            "reason": cls.get("reason"),
            "explicit_requirement": bool(_EXPLICIT_REQUIREMENT_RE.search(original)),
            "certificate_timing": cert_timing,
            "work_condition_timing": cls.get("work_condition_timing"),
            "employer_training_justification": norm_text(
                str(raw.get("employer_training_justification") or raw.get("credit_justification") or "")
            )[:240] or None,
        }
        # A requirement that sits in a genuinely desirable section of the advert
        # must not be submitted or scored as mandatory. Only unambiguously optional
        # wording is downgraded; explicit must/essential text inside a desirable
        # heading is left untouched.
        row_section = _section_for_quote(desc, original)
        if (
            row_section == "desirable"
            and row["category"] != "D"
            and not re.search(r"\b(?:must|essential|mandatory|required)\b", original, re.I)
        ):
            row["category"] = "D"
            row["job_significance"] = "desirable"
            row["requirement_type"] = "desirable"
            row["reason"] = "desirable section — optional preference (D)"
            row["compensable"] = True
            warnings.append(f"row {idx}: desirable-section requirement downgraded to category D")
        # Alternative degree+experience routes are evaluated per route using only
        # awarded degrees and salaried commercial experience; in-progress study
        # never counts as an obtained diploma.
        routes = _parse_degree_routes(original)
        if routes:
            rr = _match_degree(original, profile, category=row["category"])
            q2 = rr.get("evidence_quote")
            src2 = rr.get("evidence_source") or "cv"
            if q2:
                qv, sv, okv = _validate_quote(q2, src2, cv_text=cv_text, profile=profile)
                q2, src2 = (qv if okv else None), (sv if okv else "none")
            if rr["status"] in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH") and not q2:
                rr = {
                    **rr, "status": "UNKNOWN", "rationale": rr.get("rationale", "")
                    + " [MCP: alternative-route evidence quote could not be verified]",
                }
            row.update({
                "status": rr["status"],
                "evidence_quote": q2,
                "evidence_source": src2 if q2 else "none",
                "rationale": str(rr.get("rationale") or "")[:700],
                "compensable": bool(rr.get("compensable")),
                "confidence": rr.get("confidence") or row["confidence"],
                "validation": "route_checked",
            })
        rows.append(row)
        valid += 1
    rows = _apply_owner_preference_conflicts(rows, profile)
    contradictions = []
    if isinstance(meta, dict):
        raw_c = meta.get("contradictions") or []
        if isinstance(raw_c, list):
            contradictions = [norm_text(str(x))[:200] for x in raw_c if str(x).strip()][:6]
    # Deduplicate by canonical concept across different wordings (same category/dimension).
    status_rank = {
        "VERIFIED_MATCH": 5, "TRANSFERABLE_MATCH": 4, "PARTIAL_MATCH": 3,
        "LEARNABLE_GAP": 2, "UNKNOWN": 1, "CONFIRMED_GAP": 0, "HARD_BLOCK": 0,
    }
    deduped: list[dict[str, Any]] = []
    by_concept: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        ck = _row_concept_key(r)
        mk = (ck, str(r.get("dimension") or "professional"))
        prev = by_concept.get(mk)
        if prev is not None and prev.get("category") == r.get("category"):
            if status_rank.get(r.get("status"), 0) > status_rank.get(prev.get("status"), 0):
                prev.update({
                    k: r.get(k) for k in (
                        "status", "evidence_quote", "evidence_source", "rationale",
                        "compensable", "compensability", "confidence", "original_text",
                        "certificate_timing", "requirement_type", "reason",
                    )
                })
            warnings.append(f"concept duplicate merged: {r.get('normalized')} / {prev.get('normalized')}")
            continue
        by_concept[mk] = r
        deduped.append(r)
    return {
        "rows": deduped,
        "dismissals": dismissals,
        "excluded": excluded_items,
        "errors": errors,
        "warnings": warnings[:30],
        "submitted": submitted,
        "valid": len(deduped),
        "invalid": invalid,
        "downgraded": downgraded,
        "contradictions": contradictions,
        "notes": norm_text(str(meta.get("notes") or ""))[:300] if isinstance(meta, dict) else "",
    }


def _overlap(a: str, b: str) -> float:
    ta = {t for t in _tokens(a)}
    tb = {t for t in _tokens(b)}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def _meaningful_tokens(text: str) -> set[str]:
    stop = {
        "the", "and", "or", "of", "in", "to", "for", "with", "a", "an", "on", "as",
        "at", "by", "from", "is", "are", "be", "must", "required", "requirement",
        "requirements", "essential", "experience", "knowledge", "ability", "skills",
        "skill", "work", "working", "role", "years", "year", "relevant", "strong",
        "good", "excellent", "demonstrable", "proven", "using", "use", "including",
    }
    return {t for t in _tokens(text) if t not in stop and len(t) > 1}


def _rows_cover(semantic_row: dict[str, Any], det_row: dict[str, Any]) -> bool:
    """Generous semantic coverage check to prevent false deterministic duplicates."""
    s_dim = semantic_row.get("dimension") or "professional"
    d_dim = det_row.get("dimension") or "professional"
    s_norm0 = semantic_row.get("normalized") or ""
    d_norm0 = det_row.get("normalized") or ""
    s_orig0 = semantic_row.get("original_text") or ""
    d_orig0 = det_row.get("original_text") or ""
    if norm_key(s_orig0) and norm_key(s_orig0) == norm_key(d_orig0):
        return True
    if (
        s_dim != d_dim
        and {s_dim, d_dim} <= {"eligibility", "professional"}
        and re.search(r"degree|diploma|hnd|hnc|bachelor|master|doctorate|phd", s_norm0 + " " + d_norm0, re.I)
    ):
        # The same education requirement can be classified as eligibility by one
        # pass and as a core qualification by another; never double-score it.
        st = _meaningful_tokens(s_norm0)
        dt = _meaningful_tokens(d_norm0)
        if st and dt:
            inter = st & dt
            if len(inter) >= 2 and len(inter) / min(len(st), len(dt)) >= 0.5:
                return True
    if s_dim != d_dim:
        return False
    if semantic_row.get("category") == det_row.get("category") and _row_concept_key(semantic_row) == _row_concept_key(det_row):
        return True
    s_norm = semantic_row.get("normalized") or ""
    d_norm = det_row.get("normalized") or ""
    if norm_key(s_norm) and norm_key(s_norm) == norm_key(d_norm):
        return True
    if norm_key(semantic_row.get("original_text")) == norm_key(det_row.get("original_text")):
        return True
    s_tok = _meaningful_tokens(s_norm)
    d_tok = _meaningful_tokens(d_norm)
    if s_tok and d_tok:
        inter = s_tok & d_tok
        if len(inter) >= 2 and len(inter) / min(len(s_tok), len(d_tok)) >= 0.55:
            return True
        # Acronym/expansion pairs such as "MWD" vs "measurement while drilling"
        if any(t in {"mwd", "lwd", "cpt", "gis", "sql", "aws"} for t in inter):
            if len(inter) >= 1 and len(inter) / min(len(s_tok), len(d_tok)) >= 0.34:
                return True
    # Same degree level/subject or eligibility jurisdiction even when wording differs.
    sk = _row_concept_key(semantic_row)
    dk = _row_concept_key(det_row)
    if sk == dk and sk.split(":", 1)[0] in ("elig", "degree", "lang"):
        return True
    # Named skills intersection (e.g. "Python" covered by "Python or JavaScript").
    s_skills = {name for name, rx in _SKILL_PATTERNS if rx.search(s_norm) and name not in _CONCEPT_SKILL_NAMES}
    d_skills = {name for name, rx in _SKILL_PATTERNS if rx.search(d_norm) and name not in _CONCEPT_SKILL_NAMES}
    if s_skills and d_skills and (s_skills & d_skills):
        return True
    return False


def _reconcile_rows(semantic_rows: list[dict[str, Any]], deterministic_rows: list[dict[str, Any]],
                    dismissals: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Semantic rows authoritative; append only clean, explicit MCP completeness rows.

    v0.5.4: never append generic "Related requirement" / capability / duty /
    service / duplicate rows on top of a semantic assessment. A deterministic
    row is added only when it is an explicit professional/eligibility
    requirement genuinely missing from the semantic matrix.
    """
    rows = [dict(r) for r in semantic_rows]
    if not rows:
        return [dict(r) for r in deterministic_rows], []
    added: list[dict[str, Any]] = []
    for d in deterministic_rows:
        # Deterministic conditions/excluded/capability fallbacks and generic
        # fragments are never inserted over a semantic assessment — except a
        # critical owner-confirmed condition conflict, which must survive even
        # when the semantic pass omitted it.
        d_dim = d.get("dimension") or "professional"
        if d_dim not in ("professional", "eligibility") and not (
            d_dim == "condition" and d.get("category") == "A" and d.get("status") == "HARD_BLOCK"
        ):
            continue
        if d.get("source") == "deterministic_capability":
            continue
        if str(d.get("normalized") or "").startswith("Related requirement"):
            continue
        if str(d.get("type") or "") in ("seniority", "scope") and not d.get("explicit_requirement"):
            continue
        if not d.get("explicit_requirement") and not (
            d.get("category") == "A" and d.get("status") in ("HARD_BLOCK", "UNKNOWN", "VERIFIED_MATCH")
        ):
            continue
        if d.get("confidence") == "low":
            continue
        # Dismissed by semantic with overlapping rationale/quote
        is_dismissed = False
        for dis in dismissals:
            if (dis.get("normalized") and _overlap(dis["normalized"], d.get("normalized") or "") >= 0.7) or (
                dis.get("rationale") and _overlap(dis["rationale"], d.get("original_text") or "") >= 0.65
            ):
                is_dismissed = True
                break
        if is_dismissed:
            continue
        if any(_rows_cover(sr, d) for sr in rows):
            continue
        # Only append honest substantive/critical completeness rows; skip weak
        # supporting UNKNOWN extras that would lower match without a hard cue.
        cat = d.get("category")
        if cat == "C" and d.get("status") == "UNKNOWN":
            continue
        d2 = dict(d)
        d2["source"] = "mcp_completeness_check"
        d2["validation"] = "added_by_mcp_completeness_check"
        d2["confidence"] = "medium"
        rows.append(d2)
        added.append(d2)
    # Final concept + normalized dedupe (merge strongest status for same concept)
    status_rank = {
        "VERIFIED_MATCH": 5, "TRANSFERABLE_MATCH": 4, "PARTIAL_MATCH": 3,
        "LEARNABLE_GAP": 2, "UNKNOWN": 1, "CONFIRMED_GAP": 0, "HARD_BLOCK": 0,
    }
    out: list[dict[str, Any]] = []
    seen_norm: set[str] = set()
    by_concept: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        k = norm_key(r.get("normalized"))
        if not k or k in seen_norm:
            continue
        seen_norm.add(k)
        ck = _row_concept_key(r)
        mk = (ck, str(r.get("dimension") or "professional"))
        prev = by_concept.get(mk)
        if prev is not None and prev.get("category") == r.get("category"):
            if status_rank.get(r.get("status"), 0) > status_rank.get(prev.get("status"), 0):
                prev.update({
                    x: r.get(x) for x in (
                        "status", "evidence_quote", "evidence_source", "rationale",
                        "compensable", "compensability", "confidence", "original_text",
                        "requirement_type", "reason",
                    )
                })
            continue
        by_concept[mk] = r
        out.append(r)
    return out, added


# ---------------------------------------------------------------------------
# scoring, confidence, categories
# ---------------------------------------------------------------------------

def _source_reliability(source_url: str | None, source: str | None = None) -> str:
    u = (source_url or "").lower()
    s = (source or "").lower()
    high_hosts = (
        "careers.", "jobs.", "smartrecruiters.com", "myworkdayjobs.com", "workday", "greenhouse.io",
        "lever.co", "icims.com", "taleo.net", "successfactors", "recruitee.com", "personio.",
        "ashbyhq.com", "fugro.", "gardline.com", "slb.com", "halliburton.com", "boskalis",
    )
    if any(h in u for h in high_hosts) or s in ("smartrecruiters.com", "smartrecruiters", "linkedin"):
        # LinkedIn can be official/official-ish but less authoritative than employer ATS
        return "high" if "linkedin" not in u and s != "linkedin" else "medium"
    if any(h in u for h in ("reed.co.uk", "adzuna.", "totaljobs", "indeed.", "nesfircroft", "rigzone", "earthworks")):
        return "medium"
    if "linkedin" in u:
        return "medium"
    return "low"


def _description_info(desc: str, title: str, source_url: str | None, source: str | None, is_full: bool) -> dict[str, Any]:
    d = norm_text(desc)
    explicit_partial = bool(re.search(
        r"requirements?\s+(?:were\s+|are\s+)?not\s+fully\s+captured|not\s+fully\s+captured|"
        r"stored\s+excerpt|summary\s+only|excerpt\s+only|description\s+truncated|truncated\s+description|"
        r"description\s+unavailable|full\s+description\s+not\s+available|"
        r"full\s+job\s+description[^.]{0,60}(?:one[- ]click\s+apply|available\s+(?:on|at)|on\s+[A-Z])",
        d, re.I,
    ))
    truncated = bool(re.search(r"(?:…|\.\.\.)\s*$", d)) or bool(re.search(r"[A-Za-z]$", d)) and len(d) < 430 and bool(re.search(r"\b(?:no previous|professiona|responsibilit|qualification|require|looking for|about the role)\b", d, re.I))
    # explicit truncated marker or mid-word ending (e.g. "professiona")
    if re.search(r"[A-Za-z]{3,}$", d):
        last = d.split()[-1] if d.split() else ""
        # Hard to tell valid sentence ending; only flag if tails of known words
        if last.lower() in ("professiona", "require", "responsibilit", "qualification", "experienc", "opportu") or not re.search(r"[.!?)]$", d) and len(d) < 900:
            truncated = True
    if re.search(r"(?:…|\.\.\.)\s*$", d) or explicit_partial:
        truncated = True
    heading_truncated = False
    if not re.search(r"[.!?)]\s*$", d) and len(d) > 900:
        try:
            hmatches = list(_heading_regex().finditer(d))
        except Exception:  # noqa: BLE001
            hmatches = []
        real_headings = [m for m in hmatches if "job poster" not in norm_text(m.group(0)).lower()]
        if real_headings and (len(d) - real_headings[-1].end()) < 90:
            truncated = True
            heading_truncated = True
    reliability = _source_reliability(source_url, source)
    req_head = re.search(
        r"\b(qualifications?|requirements?|essential|person specification|what you(?:'ll|\s+will)\s+(?:bring|need)|"
        r"basic qualifications|preferred qualifications|the person|core capabilities|training,\s*qualifications)\b", d, re.I)
    # Heading text at the very end with no content is a truncated advert, not a section.
    has_req_section = bool(req_head and (len(d) - req_head.end()) > 120)
    tail_clipped = bool(truncated)
    # If the advert's requirements section is present and the role content is long,
    # a clipped summary tail/intro is handled as low-impact tail clipping rather than
    # as an unusable description (Harnham-style opening-only adverts stay truncated).
    if truncated and has_req_section and is_full and len(d) > 1000:
        truncated = False
    # Description completeness is a first-class status so partial/short adverts
    # never receive a falsely precise final Candidate Match.
    if not is_full:
        description_status = "card" if len(d) < 200 else "partial"
    elif truncated or heading_truncated:
        description_status = "partial"
    elif not has_req_section and len(d) < 450:
        description_status = "partial"
    else:
        description_status = "full"
    missing_information: list[str] = []
    if description_status != "full":
        if not has_req_section:
            missing_information.append("requirements/qualifications section not captured")
        if truncated:
            missing_information.append("description is truncated/partial")
        if len(d) < 450:
            missing_information.append("description is short (role summary only)")
        if not missing_information:
            missing_information.append("full official job description")
    return {
        "length": len(d),
        "is_full": is_full,
        "truncated": truncated,
        "heading_truncated": heading_truncated,
        "tail_clipped": tail_clipped,
        "complete": bool(is_full and description_status == "full" and not tail_clipped),
        "description_status": description_status,
        "missing_information": missing_information,
        "explicit_partial_marker": explicit_partial,
        "source_reliability": reliability,
        "has_requirements_section": has_req_section,
        # Entry-level/graduate/trainee/associate/junior/early-career context:
        # employer-trained/learnable skills are not treated as near-misses.
        "entry_level": bool(
            _ENTRY_CONTEXT_RE.search(f"{title} {d[:3000]}")
            and not _HIGH_SENIORITY_TITLE_RE.search(title or "")
        ),
    }


_POSITIVE_STATUSES = frozenset({"VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP"})


def _scored_row(r: dict[str, Any]) -> bool:
    """Requirement rows that enter Candidate Match weights.

    Unknown/confirmed-gap employment conditions are NOT scored (unknown
    rotation/visa/flights/benefits never lower professional Candidate Match).
    Confirmed/partial positive role conditions (e.g. verified offshore
    availability) remain visible and can contribute evidence.
    """
    dim = r.get("dimension")
    if dim == "excluded":
        return False
    if dim == "condition" and r.get("status") not in _POSITIVE_STATUSES:
        # A confirmed incompatibility with a critical employment condition
        # (e.g. owner refuses mandatory night shifts) is a Hard Block. It is
        # kept out of the B/C/D score denominator because category A is not
        # weighted, but it must still exclude automatic recommendations.
        return bool(
            r.get("category") == "A"
            and r.get("status") in ("HARD_BLOCK", "CONFIRMED_GAP")
        )
    return r.get("category") in WEIGHTS or r.get("category") == "A"


def _score_rows(rows: list[dict[str, Any]], desc_info: dict[str, Any]) -> dict[str, Any]:
    hard_reasons: list[str] = []
    for r in rows:
        if not _scored_row(r):
            continue
        if r.get("category") == "A" and r.get("status") in ("HARD_BLOCK", "CONFIRMED_GAP"):
            hard_reasons.append(r.get("normalized") or "critical requirement unmet")
        if r.get("status") == "HARD_BLOCK" and r.get("category") != "A":
            # safety: only A can hard block
            r["status"] = "CONFIRMED_GAP"
    hard_block = bool(hard_reasons)

    # Calibrated requirement coverage: VERIFIED 100%, TRANSFERABLE 85%,
    # PARTIAL 60%, concrete LEARNABLE gap 40%; explicit employer training earns
    # 85% (up to 90% only with a recorded justification). UNKNOWN earns zero.
    def _multiplier(r: dict[str, Any]) -> float:
        credit = sel_mod.cm_credit(r)
        status = r.get("status", "UNKNOWN")
        if (
            status == "UNKNOWN"
            and r.get("requirement_type") == "employer_trained_skill"
        ):
            credit = sel_mod.CM_COVERAGE_CREDITS["EMPLOYER_TRAINED"]
        return credit

    substantive = [r for r in rows if r.get("category") != "A" and _scored_row(r)]
    total_weight = sum(WEIGHTS.get(r.get("category", ""), 0.0) for r in substantive)
    earned = sum(WEIGHTS.get(r.get("category", ""), 0.0) * _multiplier(r) for r in substantive)
    unknown_weight = sum(WEIGHTS.get(r.get("category", ""), 0.0) for r in substantive if r.get("status") == "UNKNOWN")
    insufficient_reasons: list[str] = []
    desc_status = str(desc_info.get("description_status") or "")
    if not desc_status:
        if not desc_info.get("is_full"):
            desc_status = "card"
        elif desc_info.get("truncated") or desc_info.get("heading_truncated"):
            desc_status = "partial"
        else:
            desc_status = "full"
    if not desc_info.get("is_full"):
        insufficient_reasons.append("Full job description not loaded (short excerpt/stub)")
    elif desc_status == "partial":
        missing = desc_info.get("missing_information") or ["requirements/qualifications section not captured"]
        insufficient_reasons.append(
            "Job description is partial/incomplete (" + "; ".join(str(x) for x in missing[:3]) + ")"
        )
    if not substantive:
        insufficient_reasons.append("No substantive B/C/D requirements could be extracted")
    elif total_weight < 3:
        insufficient_reasons.append("Too little requirement evidence (total weight < 3)")
    if desc_info.get("heading_truncated"):
        insufficient_reasons.append("Stored job description is cut off at a heading before requirements/capabilities")
    elif desc_info.get("truncated") and not substantive:
        insufficient_reasons.append("Stored job description appears truncated/incomplete with no substantive requirements")
    insufficient = bool(insufficient_reasons)
    raw = None
    potential = None
    cap_applied = None
    preliminary_range: list[float] | None = None
    preliminary_midpoint: float | None = None
    match_status = "insufficient_evidence"
    if substantive and total_weight >= 3 and not desc_info.get("heading_truncated"):
        provisional = earned / total_weight * 100.0
        provisional_pot = min(100.0, (earned + unknown_weight) / total_weight * 100.0)
        substantive_count = len(substantive)
        all_verified = all(r.get("status") == "VERIFIED_MATCH" for r in substantive)
        if all_verified and provisional >= 100.0 and (substantive_count < 5 or total_weight < 20.0):
            provisional = 90.0
            cap_applied = "100% capped at 90: too few requirements for a fully confirmed match"
        # Any unfulfilled/partial/transferable/unknown substantive item keeps the score below the Excellent band.
        if any(r.get("status") != "VERIFIED_MATCH" for r in substantive):
            provisional = min(provisional, 94.9)
        b_weight = sum(WEIGHTS.get(r.get("category", ""), 0.0) for r in substantive if r.get("category") == "B")
        if b_weight < 10.0 and total_weight < 8.0:
            provisional = min(provisional, 75.0)
            cap_applied = (cap_applied + "; " if cap_applied else "") + "score capped at 75: insufficient core (B) requirement evidence"
        provisional = round(max(0.0, min(100.0, provisional)), 1)
        provisional_pot = round(max(provisional, min(100.0, provisional_pot)), 1)
        if not insufficient:
            raw = provisional
            potential = provisional_pot
            match_status = "evaluated"
        elif desc_status == "partial" and desc_info.get("is_full"):
            # Partial description with some evidence: return a range, never a
            # final numeric Candidate Match.
            lo = round(max(0.0, provisional - 15.0), 1)
            hi = round(min(100.0, provisional + 15.0), 1)
            preliminary_range = [lo, hi]
            preliminary_midpoint = provisional
            match_status = "preliminary_match"
        else:
            match_status = "insufficient_evidence"
    else:
        match_status = "insufficient_evidence"
    # gaps / compensability
    core_gaps = [r for r in substantive if r.get("category") == "B" and r.get("status") in ("CONFIRMED_GAP", "HARD_BLOCK")]
    uncompensable_core = [r for r in core_gaps if not r.get("compensable")]
    unknown_critical = [r for r in rows if r.get("category") == "A" and r.get("status") == "UNKNOWN"]
    unknown_core = [r for r in substantive if r.get("category") == "B" and r.get("status") == "UNKNOWN"]
    confirmed_gaps = [r for r in rows if r.get("status") in ("CONFIRMED_GAP", "HARD_BLOCK")]
    if hard_block:
        match_status = "hard_block"
    entry_context = bool(desc_info.get("entry_level"))
    entry_multiplier = sel_mod.CM_COVERAGE_CREDITS["EMPLOYER_TRAINED"]
    band_key, band_label = sel_mod.cm_band(raw)
    return {
        "candidate_match": None if raw is None else int(raw),
        "candidate_match_exact": raw,
        "candidate_match_band": band_key,
        "candidate_match_band_ru": band_label,
        "potential_match": None if potential is None else int(potential),
        "potential_match_exact": potential,
        "preliminary_match_range": preliminary_range,
        "preliminary_match_midpoint": preliminary_midpoint,
        "match_status": match_status,
        "description_status": desc_status,
        "missing_information": list(desc_info.get("missing_information") or []) or insufficient_reasons[:6],
        "insufficient_reasons": insufficient_reasons,
        "hard_block": hard_block,
        "hard_block_reasons": hard_reasons,
        "total_weight": round(total_weight, 1),
        "earned_weight": round(earned, 2),
        "unknown_weight": round(unknown_weight, 1),
        "entry_context": entry_context,
        "entry_learnable_multiplier": entry_multiplier,
        "entry_unknown_experience_multiplier": 0.0,
        "coverage_credit_rates": dict(sel_mod.CM_COVERAGE_CREDITS),
        "cap_applied": cap_applied,
        "core_gaps": core_gaps,
        "uncompensable_core_gaps": uncompensable_core,
        "unknown_critical": unknown_critical,
        "unknown_core": unknown_core,
        "confirmed_gaps": confirmed_gaps,
    }


def _confidence(rows: list[dict[str, Any]], desc_info: dict[str, Any], *,
                semantic_used: bool, validation: dict[str, Any] | None,
                data_conflicts: list[dict[str, Any]] | None, added_by_mcp: list[dict[str, Any]] | None) -> dict[str, Any]:
    score = 100
    factors: list[str] = []
    validation = validation or {}
    if not desc_info.get("is_full"):
        score -= 45
        factors.append("full description not loaded (-45)")
    if desc_info.get("truncated"):
        score -= 35
        factors.append("description truncated/incomplete (-35)")
    elif desc_info.get("tail_clipped"):
        score -= 5
        factors.append("description tail/intro clipped; requirements section intact (-5)")
    rel = desc_info.get("source_reliability")
    if rel == "low":
        score -= 12
        factors.append("low source reliability (-12)")
    elif rel == "medium":
        score -= 3
        factors.append("aggregator/board source (-3)")
    if not semantic_used:
        score -= 10
        factors.append("deterministic baseline only; semantic analysis not submitted (-10)")
    scored_rows = [r for r in rows if _scored_row(r)]
    core = [r for r in scored_rows if r.get("category") in ("A", "B")]
    if core:
        evidenced = [r for r in core if r.get("evidence_quote") or r.get("status") in ("CONFIRMED_GAP", "HARD_BLOCK", "LEARNABLE_GAP")]
        coverage = len(evidenced) / len(core)
        if coverage < 0.5:
            score -= 30
            factors.append(f"key requirement evidence coverage {coverage:.0%} (-30)")
        elif coverage < 0.75:
            score -= 15
            factors.append(f"key requirement evidence coverage {coverage:.0%} (-15)")
    else:
        coverage = 0.0
        score -= 30
        factors.append("no critical/core requirements extracted (-30)")
    unk_crit = [r for r in scored_rows if r.get("category") == "A" and r.get("status") == "UNKNOWN"]
    if unk_crit:
        penalty = min(36, 18 * len(unk_crit))
        score -= penalty
        factors.append(f"{len(unk_crit)} unknown critical condition(s) (-{penalty})")
    unk_core = [r for r in scored_rows if r.get("category") == "B" and r.get("status") == "UNKNOWN"]
    if unk_core:
        penalty = min(16, 4 * len(unk_core))
        score -= penalty
        factors.append(f"{len(unk_core)} unknown core requirement(s) (-{penalty})")
    invalid = int(validation.get("invalid") or 0)
    downgraded = int(validation.get("downgraded") or 0)
    if invalid:
        score -= min(16, 8 * invalid)
        factors.append(f"{invalid} invalid semantic row(s) (-{min(16, 8 * invalid)})")
    if downgraded:
        score -= min(16, 6 * downgraded)
        factors.append(f"{downgraded} unsupported claim(s) downgraded (-{min(16, 6 * downgraded)})")
    if validation.get("errors"):
        score -= 10
        factors.append("semantic assessment malformed (-10)")
    if added_by_mcp:
        score -= min(12, 4 * len(added_by_mcp))
        factors.append(f"semantic matrix omitted {len(added_by_mcp)} requirement(s) added by MCP completeness check (-{min(12, 4 * len(added_by_mcp))})")
    if desc_info.get("description_status") == "partial":
        score -= 35
        factors.append("partial/incomplete job description (-35)")
    if desc_info.get("truncated") or not desc_info.get("is_full") or desc_info.get("length", 0) < 350:
        conf = "low"
    elif validation.get("contradictions") or data_conflicts:
        score -= 15
        factors.append("contradiction/data conflict flagged (-15)")
    if desc_info.get("truncated") or not desc_info.get("is_full") or desc_info.get("description_status") == "partial":
        conf = "low"
    elif score >= 80 and semantic_used:
        conf = "high"
    elif score >= 55:
        conf = "medium"
    else:
        conf = "low"
    if not semantic_used and conf == "high":
        conf = "medium"
    # Deterministic-only baseline with sparse coverage must not produce a
    # confident Strong/Excellent recommendation; route to clarification instead.
    if not semantic_used:
        substantive_rows = [r for r in scored_rows if r.get("category") in WEIGHTS]
        sub_weight = sum(WEIGHTS.get(r.get("category", ""), 0.0) for r in substantive_rows)
        if (len(substantive_rows) < 4 or sub_weight < 16.0) and conf != "low":
            conf = "low"
            score = max(0, score - 35)
            factors.append("deterministic-only sparse requirement coverage — priority clarification before relying on verdict (-35)")
    if unk_crit:
        conf = "low"
        factors.append("unknown critical eligibility condition -> confidence low (clarification required)")
    return {"confidence": conf, "score": max(0, score), "coverage": round(coverage, 2), "factors": factors}


def _needs_priority_clarification(sc: dict[str, Any], confidence: str, desc_info: dict[str, Any]) -> bool:
    if sc.get("hard_block"):
        return False
    if sc.get("unknown_critical"):
        return True
    if confidence != "low":
        return False
    cm = sc.get("candidate_match")
    pot = sc.get("potential_match")
    return bool(desc_info.get("truncated") or not desc_info.get("is_full") or (cm is not None and cm >= 80) or (pot is not None and pot >= 80))


def _category_for(sc: dict[str, Any], opp_value: int, confidence: str, thresholds: dict[str, Any]) -> tuple[str, str, bool, str]:
    excellent = float(thresholds.get("excellent_match", 95))
    strong = float(thresholds.get("strong_match", 90))
    strat_min = float(thresholds.get("strategic_min_match", 80))
    strat_opp = float(thresholds.get("strategic_min_opportunity", 85))
    low = float(thresholds.get("low_match_threshold", 80))
    if sc.get("hard_block"):
        reasons = "; ".join(sc.get("hard_block_reasons") or [])[:180]
        return "hard_block", "hard_block", False, f"Hard Block: критическое обязательное требование не выполнено — {reasons}"
    if sc.get("match_status") == "insufficient_evidence":
        return "insufficient_evidence", "insufficient_evidence", False, "Insufficient evidence: " + "; ".join(sc.get("insufficient_reasons") or [])
    if sc.get("match_status") == "preliminary_match":
        rng = sc.get("preliminary_match_range") or []
        rng_txt = f" {rng[0]:g}–{rng[1]:g}%" if len(rng) == 2 else ""
        missing = "; ".join(str(x) for x in (sc.get("missing_information") or sc.get("insufficient_reasons") or [])[:3])
        return (
            "preliminary_match", "preliminary_match", False,
            f"Preliminary match only — partial/incomplete description, no final numeric Candidate Match"
            f" (estimated range{rng_txt}); verify full official description first. Missing: {missing}",
        )
    raw = sc.get("candidate_match_exact")
    if raw is None:
        return "insufficient_evidence", "insufficient_evidence", False, "Insufficient evidence: no scored requirements"
    if confidence == "low":
        return "low", "below_confidence_threshold", False, f"Candidate Match {raw:.1f}% but confidence Low — not in final recommended ranking; priority clarification queue"
    if sc.get("uncompensable_core_gaps"):
        names = "; ".join(r.get("normalized") or "" for r in sc["uncompensable_core_gaps"][:2])
        return "low", "confirmed_core_gap", False, f"Confirmed non-compensable core gap(s): {names}"
    if raw >= excellent:
        return "excellent", "excellent_match", True, f"Excellent Match {raw:.1f}% — все существенные требования подтверждены доказательствами"
    if raw >= strong:
        return "strong", "strong_match", True, f"Strong Match {raw:.1f}% — рекомендуется к подаче"
    if raw >= strat_min and opp_value >= strat_opp:
        return "strategic", "strategic_opportunity", True, (
            f"Strategic Opportunity: Candidate Match {raw:.1f}% + Opportunity Value {opp_value}% "
            f"(порог {int(strat_opp)}%), пробелы компенсируемы, достоверность {confidence}"
        )
    if raw < low:
        return "low", "low_match", False, f"Low Match {raw:.1f}% (<{int(low)}%) — ниже основного порога"
    return "low", "below_strategic_threshold", False, (
        f"Candidate Match {raw:.1f}%, но Opportunity Value {opp_value}% ниже порога {int(strat_opp)}%"
    )


def categorize(match: dict[str, Any], opp_value: int, thresholds: dict[str, Any]) -> tuple[str, str, bool, str]:
    """Public category wrapper used by evaluation.evaluate_job."""
    sc_like = {
        "hard_block": bool(match.get("hard_block")),
        "hard_block_reasons": match.get("hard_block_reasons") or [],
        "match_status": match.get("match_status"),
        "candidate_match_exact": match.get("candidate_match_exact"),
        "preliminary_match_range": match.get("preliminary_match_range"),
        "missing_information": match.get("missing_information") or [],
        "insufficient_reasons": match.get("insufficient_reasons") or [],
        "uncompensable_core_gaps": [{"normalized": x} for x in (match.get("uncompensable_gaps") or [])],
    }
    return _category_for(sc_like, opp_value, str(match.get("confidence") or "low"), thresholds)


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------

def match_cache_key(job_id: str, desc: str, cv_text: str, profile: dict[str, Any],
                    semantic_rows: list[dict[str, Any]] | None = None) -> tuple[str, str, str, str]:
    desc_sha = _sha(norm_text(desc))
    cv_sha = profile.get("cv_sha256") or _sha(cv_text)
    pv = profile.get("profile_version") or ""
    sem_hash = _sha(json.dumps(semantic_rows or [], sort_keys=True, ensure_ascii=False)) if semantic_rows else "none"
    key = _sha(f"{job_id}|{desc_sha}|{cv_sha}|{pv}|{ENGINE_VERSION}|{sem_hash}")
    return key, desc_sha, cv_sha, sem_hash


async def load_cached_match(conn, key: str) -> dict[str, Any] | None:
    try:
        cur = await conn.execute("SELECT payload FROM match_evaluations WHERE evaluation_key=?", (key,))
        row = await cur.fetchone()
        if row:
            data = json.loads(row["payload"])
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return None


async def save_cached_match(conn, key: str, *, job_id: str, desc_sha: str, cv_sha: str,
                            profile_version: str, semantic_hash: str, payload: dict[str, Any]) -> None:
    try:
        now = _now_iso()
        await conn.execute(
            "INSERT OR REPLACE INTO match_evaluations "
            "(evaluation_key, job_id, desc_sha256, cv_sha256, profile_version, engine_version, "
            "semantic_hash, payload, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, job_id, desc_sha, cv_sha, profile_version, ENGINE_VERSION, semantic_hash,
             json.dumps(payload, ensure_ascii=False), now, now),
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# public assessment entry point
# ---------------------------------------------------------------------------

_COMPACT_FIELDS = (
    "id", "normalized", "category", "importance", "status", "evidence_quote",
    "evidence_source", "evidence_link", "rationale", "gap", "decision_impact", "compensable",
)


def compact_matrix(rows: list[dict[str, Any]], limit: int | None = 8) -> list[dict[str, Any]]:
    out = []
    for i, r in enumerate(rows[:limit] if limit else rows, 1):
        q = r.get("evidence_quote")
        rationale = r.get("rationale") or ""
        out.append({
            "id": r.get("id") or f"r{i}",
            "requirement": (r.get("normalized") or "")[:150],
            "original_text": (r.get("original_text") or "")[:220],
            "category": r.get("category"),
            "importance": r.get("importance") or r.get("category"),
            "status": r.get("status"),
            "evidence_quote": (q[:180] if isinstance(q, str) else q),
            "evidence_source": r.get("evidence_source"),
            "evidence_link": r.get("evidence_link"),
            "rationale": rationale[:180],
            "gap": (r.get("gap") or "")[:180] or None,
            "decision_impact": (r.get("decision_impact") or "")[:200] or None,
            "compensable": bool(r.get("compensable")),
            "origin": r.get("source") or "deterministic",
        })
    return out


async def assess_job(
    conn, *, job_id: str, title: str, desc: str, source_url: str | None, source: str | None,
    is_full: bool, cv_text: str, cv_id: str, cv_filename: str,
    applicant: dict[str, Any] | None, profile_id: str,
    semantic_assessment: Any = None, data_conflicts: list[dict[str, Any]] | None = None,
    include_matrix: bool = False, location_text: str = "",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Main hybrid assessment; returns (gate, requirements_obj, match_obj)."""
    checked_at = _now_iso()
    cv_doc = {"id": cv_id, "filename": cv_filename}
    profile = await ensure_competence_profile(
        conn, profile_id=profile_id, applicant=applicant, cv_doc=cv_doc, cv_text=cv_text,
    )
    semantic_reused = False
    reused_semantic_payload: dict[str, Any] | None = None
    # v0.5.4: re-evaluating the same job/CV/profile without resubmitting
    # assessments must not silently flip a semantic verdict to a lower
    # deterministic-only result. Reuse the latest semantic rows for this exact
    # job description/CV/profile/engine.
    if semantic_assessment is None:
        try:
            cur_prev = await conn.execute(
                "SELECT payload FROM match_evaluations WHERE job_id=? AND desc_sha256=? "
                "AND cv_sha256=? AND profile_version=? AND engine_version=? AND semantic_hash<>'none' "
                "ORDER BY updated_at DESC LIMIT 1",
                (
                    job_id, _sha(norm_text(desc)),
                    profile.get("cv_sha256") or _sha(cv_text),
                    str(profile.get("profile_version") or ""), ENGINE_VERSION,
                ),
            )
            prev_row = await cur_prev.fetchone()
            if prev_row:
                prev_payload = json.loads(prev_row["payload"])
                prev_rows = list(prev_payload.get("rows") or []) + list(prev_payload.get("conditions") or [])
                prev_sem = [r for r in prev_rows if r.get("source") == "semantic"]
                if prev_sem:
                    semantic_assessment = {
                        "requirements": [
                            {
                                "original_text": r.get("original_text"),
                                "normalized": r.get("normalized"),
                                "category": r.get("category"),
                                "status": r.get("status"),
                                "evidence_quote": r.get("evidence_quote"),
                                "evidence_source": r.get("evidence_source"),
                                "rationale": r.get("rationale"),
                                "compensable": r.get("compensable"),
                                "requirement_type": r.get("requirement_type"),
                                "employer_training_justification": r.get("employer_training_justification"),
                            }
                            for r in prev_sem
                        ],
                        "contradictions": (prev_payload.get("validation") or {}).get("contradictions") or [],
                    }
                    semantic_reused = True
                    reused_semantic_payload = prev_payload
        except Exception:  # noqa: BLE001
            semantic_reused = False
    validation = validate_semantic_assessment(
        semantic_assessment, desc=desc, title=title, cv_text=cv_text, profile=profile,
    ) if semantic_assessment is not None else {
        "rows": [], "dismissals": [], "excluded": [], "errors": [], "warnings": [], "submitted": 0,
        "valid": 0, "invalid": 0, "downgraded": 0, "contradictions": [], "notes": "",
    }
    semantic_rows = validation.get("rows") or []
    semantic_usable = bool(semantic_rows)
    desc_info = _description_info(desc, title, source_url, source, is_full)
    det_rows = _extract_deterministic_rows(desc, title, cv_text, profile, truncated=desc_info["truncated"], location_text=location_text)
    rows, added_by_mcp = _reconcile_rows(semantic_rows, det_rows, validation.get("dismissals") or [])
    rows = _apply_owner_preference_conflicts(rows, profile)
    rows = _dedupe_same_concept_rows(rows)
    # Ensure classification metadata exists (deterministic rows are classified
    # in the extractor; semantic rows during validation).
    for r in rows:
        if not r.get("requirement_type") or not r.get("dimension"):
            r.update(classify_requirement_item(
                r.get("original_text") or "", normalized=r.get("normalized"),
                category=r.get("category"), status=r.get("status"), title=title,
            ))
        r.setdefault("category_label", CATEGORY_LABEL.get(str(r.get("category") or "C"), "supporting"))
        r.setdefault("importance", r.get("category") or "C")
        if r.get("evidence_source") == "cv":
            r["evidence_link"] = f"cv:{cv_id}"
        elif r.get("evidence_source") == "profile":
            r["evidence_link"] = "profile:confirmed"
        status = str(r.get("status") or "UNKNOWN")
        if not r.get("decision_impact"):
            if status == "UNKNOWN":
                r["decision_impact"] = (
                    "critical condition — неизвестно, баллы не начисляются; требуется уточнение до подачи"
                    if r.get("category") == "A" else
                    "неизвестно — в знаменателе без баллов; уточнить и переоценить"
                )
            elif status in ("CONFIRMED_GAP", "HARD_BLOCK"):
                r["decision_impact"] = "подтверждённый пробел/препятствие — снижает Candidate Match или исключает рекомендацию"
            elif status == "LEARNABLE_GAP":
                r["decision_impact"] = (
                    "работодатель обучает навыку — зачёт 85% (до 90% при обосновании)"
                    if r.get("requirement_type") == "employer_trained_skill" else
                    "конкретный осваиваемый пробел — частичный зачёт 40%"
                )
            elif status == "PARTIAL_MATCH":
                r["decision_impact"] = "частичное соответствие — зачёт 60%, подтвердить остаток"
            elif status == "TRANSFERABLE_MATCH":
                r["decision_impact"] = "переносимый опыт с доказательством — зачёт 85%"
            else:
                r["decision_impact"] = "подтверждённое соответствие — полный зачёт 100%"
        if not r.get("gap") and status not in ("VERIFIED_MATCH", "TRANSFERABLE_MATCH", "PARTIAL_MATCH"):
            r["gap"] = f"{status}: {r.get('normalized') or ''}"[:300]
        # Entry-level/graduate roles with no experience requirement: missing
        # industry/trainable capabilities are not scored as near-misses, while
        # concrete named tool gaps (e.g. GIS) keep their normal weight.
        if (
            desc_info.get("entry_level")
            and r.get("status") == "LEARNABLE_GAP"
            and r.get("category") == "B"
            and (r.get("dimension") or "professional") == "professional"
            and not _row_named_skills(r)
        ):
            r["requirement_type"] = "employer_trained_skill"
            r["employer_trained"] = True
            r["reason"] = "entry-level/training context — employer trains this capability/experience"
            r["decision_impact"] = "работодатель обучает навыку/опыту — зачёт 85% (до 90% при обосновании)"
    # Separate scored requirement matrix from employment conditions. Conditions
    # are reported separately and never penalise professional Candidate Match.
    condition_rows = [r for r in rows if r.get("dimension") == "condition"]
    excluded_items = list(validation.get("excluded") or [])
    # Unknown/confirmed-gap conditions never penalise professional Candidate
    # Match; positive verified/partial role conditions can stay in the scored
    # matrix as supporting evidence.
    rows = [
        r for r in rows
        if (r.get("dimension") or "professional") in ("professional", "eligibility")
        or (r.get("dimension") == "condition" and r.get("status") in _POSITIVE_STATUSES)
        or (r.get("dimension") == "condition" and r.get("category") == "A"
            and r.get("status") in ("HARD_BLOCK", "CONFIRMED_GAP"))
    ]
    completeness_review: list[dict[str, Any]] = []
    if semantic_usable:
        for d in det_rows:
            if (d.get("dimension") or "professional") not in ("professional", "eligibility"):
                continue
            if any(_rows_cover(sr, d) for sr in semantic_rows):
                continue
            if any(
                (dis.get("normalized") and _overlap(dis["normalized"], d.get("normalized") or "") >= 0.7)
                or (dis.get("rationale") and _overlap(dis["rationale"], d.get("original_text") or "") >= 0.65)
                for dis in (validation.get("dismissals") or [])
            ):
                continue
            if d.get("source") == "deterministic_capability" or str(d.get("normalized") or "").startswith("Related requirement"):
                continue
            completeness_review.append({
                "requirement": (d.get("normalized") or "")[:150],
                "category": d.get("category"),
                "status": d.get("status"),
                "reason": (
                    "explicit-looking deterministic item not added automatically; verify against full advert"
                    if d.get("explicit_requirement") else
                    "non-explicit duty/generic/soft fragment skipped by deterministic completeness filter"
                ),
            })
            if len(completeness_review) >= 8:
                break
    # assign ids and normalize fields
    for i, r in enumerate(rows, 1):
        r["id"] = f"req_{i}"
        if r.get("status") == "VERIFIED_MATCH":
            if not r.get("evidence_quote"):
                r["status"] = "UNKNOWN"
                r["rationale"] = (r.get("rationale") or "") + " [no verified quote]"
        if r.get("category") not in ("A", "B", "C", "D"):
            r["category"] = "C"
        r["category_label"] = CATEGORY_LABEL[r["category"]]
    for i, r in enumerate(condition_rows, 1):
        r["id"] = f"cond_{i}"
        if r.get("category") not in ("A", "B", "C", "D"):
            r["category"] = "C"
        r["category_label"] = CATEGORY_LABEL[r["category"]]
    key_rows = rows + condition_rows
    key, desc_sha, cv_sha, sem_hash = match_cache_key(job_id, desc, cv_text, profile, key_rows)
    cached = reused_semantic_payload or await load_cached_match(conn, key)
    if cached:
        payload = cached
        cache_hit = True
    else:
        sc = _score_rows(rows, desc_info)
        conf = _confidence(rows, desc_info, semantic_used=semantic_usable, validation=validation,
                           data_conflicts=data_conflicts, added_by_mcp=added_by_mcp)
        payload = {
            "engine_version": ENGINE_VERSION,
            "profile_version": profile.get("profile_version"),
            "profile_parser_version": PROFILE_PARSER_VERSION,
            "cv_sha256": cv_sha,
            "desc_sha256": desc_sha,
            "semantic_hash": sem_hash,
            "evaluation_key": key,
            "rows": rows,
            "conditions": condition_rows,
            "excluded_items": excluded_items,
            "completeness_review": completeness_review,
            "scoring": {k: v for k, v in sc.items() if k not in ("core_gaps", "uncompensable_core_gaps", "unknown_critical", "unknown_core", "confirmed_gaps", "hard_block_reasons")},
            "scoring_extra": {
                "hard_block_reasons": sc.get("hard_block_reasons") or [],
                "uncompensable_core_gap_ids": [r.get("id") for r in sc.get("uncompensable_core_gaps") or []],
                "unknown_critical_ids": [r.get("id") for r in sc.get("unknown_critical") or []],
            },
            "confidence": conf,
            "desc_info": desc_info,
            "semantic_used": semantic_usable,
            "semantic_reused": semantic_reused,
            "validation": {k: v for k, v in validation.items() if k not in ("rows", "dismissals")},
            "added_by_mcp": [{"normalized": r.get("normalized"), "category": r.get("category"), "status": r.get("status")} for r in added_by_mcp],
        }
        await save_cached_match(
            conn, key, job_id=job_id, desc_sha=desc_sha, cv_sha=cv_sha,
            profile_version=str(profile.get("profile_version") or ""), semantic_hash=sem_hash, payload=payload,
        )
        cache_hit = False
    # Reconstruct live scoring structures from cached payload
    rows = [dict(r) for r in payload["rows"]]
    for i, r in enumerate(rows, 1):
        r.setdefault("id", f"req_{i}")
    condition_rows = [dict(r) for r in (payload.get("conditions") or [])]
    excluded_items = list(payload.get("excluded_items") or [])
    completeness_review = list(payload.get("completeness_review") or [])
    sc = dict(payload["scoring"])
    extra = payload.get("scoring_extra") or {}
    sc["hard_block_reasons"] = extra.get("hard_block_reasons") or []
    id_map = {r.get("id"): r for r in rows}
    sc["uncompensable_core_gaps"] = [id_map[i] for i in extra.get("uncompensable_core_gap_ids") or [] if i in id_map]
    sc["unknown_critical"] = [id_map[i] for i in extra.get("unknown_critical_ids") or [] if i in id_map]
    sc["core_gaps"] = [r for r in rows if r.get("category") == "B" and r.get("status") in ("CONFIRMED_GAP", "HARD_BLOCK")]
    sc["unknown_core"] = [r for r in rows if r.get("category") == "B" and r.get("status") == "UNKNOWN"]
    sc["confirmed_gaps"] = [r for r in rows if r.get("status") in ("CONFIRMED_GAP", "HARD_BLOCK")]
    conf = payload["confidence"]
    desc_info = payload["desc_info"]
    validation = payload.get("validation") or {}
    semantic_usable = bool(payload.get("semantic_used"))
    semantic_reused = semantic_reused or bool(payload.get("semantic_reused"))
    added_by_mcp = payload.get("added_by_mcp") or []

    # requirement object (compat + evidence matrix)
    cat_groups: dict[str, list[str]] = {"critical": [], "core": [], "supporting": [], "desirable": []}
    for r in rows:
        cat_groups[r.get("category_label") or CATEGORY_LABEL.get(r["category"], "supporting")].append(
            f"{r.get('normalized')}: {r.get('status')}"
        )
    met = [r for r in rows if r.get("status") == "VERIFIED_MATCH"]
    transfer = [r for r in rows if r.get("status") == "TRANSFERABLE_MATCH"]
    partial = [r for r in rows if r.get("status") == "PARTIAL_MATCH"]
    learnable = [r for r in rows if r.get("status") == "LEARNABLE_GAP"]
    gaps = [r for r in rows if r.get("status") == "CONFIRMED_GAP"]
    hard = [r for r in rows if r.get("status") == "HARD_BLOCK"]
    unknown_rows = [r for r in rows if r.get("status") == "UNKNOWN"]
    all_missing = [*hard, *gaps]
    full_matrix = [dict(r) for r in rows]
    compact = compact_matrix(rows, None if include_matrix else 8)
    hard_block = bool(sc.get("hard_block"))
    elig_rows = [r for r in rows if r.get("category") == "A" or r.get("dimension") == "eligibility"]
    eligibility_unknown = [r for r in elig_rows if r.get("status") == "UNKNOWN"]
    eligibility_gaps = [r for r in elig_rows if r.get("status") in ("HARD_BLOCK", "CONFIRMED_GAP")]
    eligibility_status = (
        "hard_block" if hard_block else
        "unknown" if eligibility_unknown else
        "confirmed_gap" if eligibility_gaps else
        "verified_match" if elig_rows and all(r.get("status") == "VERIFIED_MATCH" for r in elig_rows) else
        "not_applicable"
    )
    condition_brief = [
        {
            "requirement": (r.get("normalized") or "")[:160],
            "status": r.get("status"),
            "category": r.get("category"),
            "requirement_type": r.get("requirement_type") or "employment_condition",
            "certificate_timing": r.get("certificate_timing"),
            "work_condition_timing": r.get("work_condition_timing"),
            "reason": (r.get("rationale") or "")[:180],
            "compensable": bool(r.get("compensable")),
        }
        for r in condition_rows[:10]
    ]
    eligibility_brief = [
        {
            "requirement": (r.get("normalized") or "")[:160],
            "status": r.get("status"),
            "category": r.get("category"),
            "requirement_type": r.get("requirement_type") or "eligibility",
            "reason": (r.get("rationale") or "")[:180],
        }
        for r in elig_rows[:10]
    ]
    classification_counts: dict[str, int] = {}
    for r in [*rows, *condition_rows, *excluded_items]:
        rt = str(r.get("requirement_type") or r.get("category_type") or "unknown")
        classification_counts[rt] = classification_counts.get(rt, 0) + 1
    requirement_question_rows = [*unknown_rows, *[r for r in condition_rows if r.get("status") in ("UNKNOWN", "CONFIRMED_GAP", "PARTIAL_MATCH")]]
    requirements_status = (
        "hard_block" if hard_block else
        "insufficient_evidence" if sc.get("match_status") == "insufficient_evidence" else
        "preliminary_match" if sc.get("match_status") == "preliminary_match" else
        "gap" if (all_missing or sc.get("unknown_critical")) else
        "match" if (met and not unknown_rows and not partial and not transfer) else "unknown"
    )
    reason_bits = []
    if hard_block:
        reason_bits.append("Hard block: " + "; ".join(sc.get("hard_block_reasons") or [])[:180])
    elif sc.get("match_status") == "insufficient_evidence":
        reason_bits.append("Insufficient evidence: " + "; ".join(sc.get("insufficient_reasons") or []))
    elif sc.get("match_status") == "preliminary_match":
        rng = sc.get("preliminary_match_range") or []
        rng_txt = f" range {rng[0]:g}-{rng[1]:g}%" if len(rng) == 2 else ""
        reason_bits.append("Preliminary match only" + rng_txt + " — partial description; verify full official description")
    else:
        if met:
            reason_bits.append("Verified matches: " + "; ".join(r["normalized"][:70] for r in met[:3]))
        if transfer or partial:
            reason_bits.append("Partial/transferable: " + "; ".join(r["normalized"][:70] for r in [*transfer, *partial][:3]))
        if all_missing or learnable:
            reason_bits.append("Gaps: " + "; ".join(r["normalized"][:70] for r in [*all_missing, *learnable][:3]))
        if unknown_rows:
            reason_bits.append("Unknown: " + "; ".join(r["normalized"][:70] for r in unknown_rows[:3]))
    req_obj = {
        "status": requirements_status,
        "hard": [r["normalized"][:120] for r in rows if r.get("category") == "A"][:8],
        "desirable": [r["normalized"][:120] for r in rows if r.get("category") == "D"][:8],
        "met": [r["normalized"] for r in [*met, *transfer, *partial]][:8],
        "unmet": [r["normalized"] for r in [*hard, *gaps, *learnable]][:8],
        "uncertain": [r["normalized"] for r in unknown_rows][:8],
        "categories": cat_groups,
        "cv_experience_years": round(_total_years(profile)["commercial_years"] + _total_years(profile)["independent_years"], 1),
        "reason": " | ".join(reason_bits)[:600] if reason_bits else "No explicit requirements extracted — review advert",
        "evidence_matrix": compact_matrix(rows, 6),
        "matrix_total": len(full_matrix),
        "matrix_returned": min(len(full_matrix), 6),
        "matrix_full_stored": True,
        "conditions": condition_brief[:6],
        "conditions_total": len(condition_rows),
        "excluded_total": len(excluded_items),
        "classification_summary": classification_counts,
        "engine_version": ENGINE_VERSION,
    }
    # match object
    confidence = conf["confidence"]
    categories_payload = {
        "critical": [f"{r['normalized']}: {r['status']}" for r in rows if r["category"] == "A"][:8],
        "core": [f"{r['normalized']}: {r['status']}" for r in rows if r["category"] == "B"][:8],
        "supporting": [f"{r['normalized']}: {r['status']}" for r in rows if r["category"] == "C"][:8],
        "desirable": [f"{r['normalized']}: {r['status']}" for r in rows if r["category"] == "D"][:8],
    }
    def _row_brief(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "requirement": r.get("normalized"),
            "category": r.get("category"),
            "status": r.get("status"),
            "evidence_quote": r.get("evidence_quote"),
            "evidence_source": r.get("evidence_source"),
            "evidence_link": r.get("evidence_link"),
            "rationale": r.get("rationale"),
            "gap": r.get("gap"),
            "decision_impact": r.get("decision_impact"),
            "compensable": r.get("compensable"),
        }
    scores = payload.get("scoring") or {}
    hard_block_reasons = sc.get("hard_block_reasons") or []
    band_key, band_label = sel_mod.cm_band(scores.get("candidate_match_exact"))
    match = {
        "match_engine_version": ENGINE_VERSION,
        "match_status": sc.get("match_status") or "evaluated",
        "candidate_match": scores.get("candidate_match"),
        "candidate_match_exact": scores.get("candidate_match_exact"),
        "candidate_match_band": band_key,
        "candidate_match_band_ru": band_label,
        "potential_match": scores.get("potential_match"),
        "potential_match_exact": scores.get("potential_match_exact"),
        "preliminary_match_range": scores.get("preliminary_match_range"),
        "preliminary_match_midpoint": scores.get("preliminary_match_midpoint"),
        "description_status": desc_info.get("description_status"),
        "missing_information": scores.get("missing_information") or desc_info.get("missing_information") or [],
        "confidence": confidence,
        "confidence_reason": ("; ".join(conf.get("factors") or []) or "Evidence-based confidence")[:300],
        "confidence_score": conf.get("score"),
        "confidence_factors": conf.get("factors") or [],
        "confidence_coverage": conf.get("coverage"),
        "categories": categories_payload,
        "matches": [r["normalized"] for r in met][:8],
        "transferable_matches": [r["normalized"] for r in transfer][:6],
        "partial_matches": [r["normalized"] for r in partial][:6],
        "missing": [r["normalized"] for r in [*hard, *gaps, *learnable]][:8],
        "missing_desirable": [r["normalized"] for r in [*gaps, *hard] if r.get("category") == "D"][:6],
        "compensable": [
            {
                "requirement": r["normalized"],
                "reason": r.get("compensability") or r.get("rationale") or "Transferable/learnable — confirm",
                "compensable": bool(r.get("compensable")),
                "status": r.get("status"),
            }
            for r in [r for r in rows if r.get("status") in ("TRANSFERABLE_MATCH", "PARTIAL_MATCH", "LEARNABLE_GAP", "CONFIRMED_GAP") and r.get("compensable")][:8]
        ],
        "uncompensable_gaps": [r["normalized"] for r in sc.get("uncompensable_core_gaps") or []][:5],
        "unknown_conditions": list(dict.fromkeys(
            [r["normalized"] for r in requirement_question_rows]
        ))[:10],
        "eligible_condition_unknowns": [r["normalized"] for r in condition_rows if r.get("status") == "UNKNOWN"][:6],
        "eligibility": {
            "status": eligibility_status,
            "hard_block": hard_block,
            "requirements": eligibility_brief,
            "unknown": [r["normalized"] for r in eligibility_unknown][:6],
            "confirmed_gaps": [r["normalized"] for r in eligibility_gaps][:6],
            "note": "Eligibility is a separate gate/Hard Block check and does not change the professional Candidate Match percentage.",
        },
        "conditions": condition_brief,
        "excluded_requirements": excluded_items[:8],
        "classification_summary": classification_counts,
        "completeness_review": completeness_review[:8],
        "unknown_critical": [r["normalized"] for r in sc.get("unknown_critical") or []][:5],
        "hard_block": hard_block,
        "hard_block_reasons": [r["normalized"] for r in hard[:5]] if hard else hard_block_reasons[:5],
        "reason": reason_bits[:5],
        "requirement_count": len(rows),
        "cv_experience_years": req_obj["cv_experience_years"],
        "evidence_matrix": compact if include_matrix else compact_matrix(rows, 8),
        "matrix_total": len(rows),
        "matrix_truncated": not include_matrix and len(rows) > 8,
        "matrix_full_stored": True,
        "profile_version": profile.get("profile_version"),
        "competence_profile": profile.get("summary"),
        "evaluation_key": payload.get("evaluation_key") or key,
        "cached": cache_hit,
        "semantic_used": semantic_usable,
        "semantic_assessment": {
            "submitted": validation.get("submitted", 0),
            "valid": validation.get("valid", 0),
            "invalid": validation.get("invalid", 0),
            "downgraded": validation.get("downgraded", 0),
            "warnings": validation.get("warnings") or [],
            "errors": validation.get("errors") or [],
            "contradictions": validation.get("contradictions") or [],
            "added_by_mcp_completeness": added_by_mcp[:5],
            "excluded": (validation.get("excluded") or [])[:6],
            "conditions_total": len(condition_rows),
            "completeness_review": completeness_review[:6],
            "reused_from_cache": semantic_reused,
        },
        "weights": {
            "B": sel_mod.CM_CATEGORY_WEIGHTS["B"],
            "C": sel_mod.CM_CATEGORY_WEIGHTS["C"],
            "D": sel_mod.CM_CATEGORY_WEIGHTS["D"],
            "A": "separate hard-block gate",
        },
        "total_weight": scores.get("total_weight"),
        "earned_weight": scores.get("earned_weight"),
        "unknown_weight": scores.get("unknown_weight"),
        "entry_context": scores.get("entry_context"),
        "entry_learnable_multiplier": scores.get("entry_learnable_multiplier"),
        "cap_applied": scores.get("cap_applied"),
        "description_completeness": desc_info,
        "priority_clarification": _needs_priority_clarification(sc, confidence, desc_info),
        "insufficient_reasons": sc.get("insufficient_reasons") or [],
    }
    # Gate compatibility: gate only on critical eligibility (A) and core (B)
    # requirements; desirable (D) preferences and supporting (C) items inform the
    # score/confidence but do not block a verified requirements gate.
    core_rows = [r for r in rows if r.get("category") == "B"]
    core_non_verified = [r for r in core_rows if r.get("status") != "VERIFIED_MATCH"]
    critical_unknown = [r for r in rows if r.get("category") == "A" and r.get("status") == "UNKNOWN"]
    if hard_block:
        gate_status, gate_reason = "verified_fail", "Hard block (critical requirement unmet): " + "; ".join(sc.get("hard_block_reasons") or [])[:240]
    elif sc.get("match_status") == "insufficient_evidence":
        gate_status, gate_reason = "unknown", "Insufficient evidence: " + "; ".join(sc.get("insufficient_reasons") or [])[:220]
    elif sc.get("match_status") == "preliminary_match":
        rng = sc.get("preliminary_match_range") or []
        rng_txt = f" range {rng[0]:g}-{rng[1]:g}%" if len(rng) == 2 else ""
        gate_status = "unknown"
        gate_reason = (
            f"Preliminary match only{rng_txt} — description is partial/incomplete; verify full official description and requirements"
        )[:240]
    elif critical_unknown:
        gate_status, gate_reason = "unknown", "Critical condition not verified: " + "; ".join(r["normalized"] for r in critical_unknown)[:220]
    elif core_non_verified:
        gate_status = "unknown"
        gate_reason = "Core requirements need confirmation/transfer assessment: " + "; ".join(
            r["normalized"] for r in core_non_verified[:3]
        )[:220]
    elif core_rows and all(r.get("status") == "VERIFIED_MATCH" for r in core_rows):
        gate_status = "verified_match"
        gate_reason = "All core professional and critical eligibility requirements verified in chosen CV/profile."
    elif not rows:
        gate_status, gate_reason = "unknown", "No explicit requirements extracted from full JD — review essential criteria manually"
    elif all(r.get("status") == "VERIFIED_MATCH" for r in rows if r.get("category") in ("A", "C", "D")):
        gate_status = "verified_match"
        gate_reason = "Applicable eligibility and extracted requirements verified in chosen CV/profile."
    else:
        gate_status = "unknown"
        gate_reason = "Substantive requirements need confirmation/transfer assessment."
    gate = {
        "gate": "requirements",
        "status": gate_status,
        "reason": gate_reason,
        "source": source_url,
        "checked_at": checked_at,
        "facts": {
            "match_status": sc.get("match_status"),
            "candidate_match": match["candidate_match"],
            "potential_match": match["potential_match"],
            "confidence": confidence,
            "hard_block": hard_block,
            "eligibility_status": eligibility_status,
            "condition_count": len(condition_rows),
            "requirement_count": len(rows),
            "profile_version": profile.get("profile_version"),
            "engine_version": ENGINE_VERSION,
            "cached": cache_hit,
            "semantic_used": semantic_usable,
        },
    }
    return gate, req_obj, match


__all__ = [
    "ENGINE_VERSION", "STATUSES", "MULTIPLIERS", "WEIGHTS",
    "build_competence_profile", "ensure_competence_profile",
    "validate_semantic_assessment", "assess_job", "quote_in", "compact_matrix",
]
