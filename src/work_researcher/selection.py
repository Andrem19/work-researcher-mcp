"""v0.5.14 selection, calibration and owner-facing ranking rules.

All numeric rules for Candidate Match bands, coverage credits, Opportunity
Value factor weights, top ranking weights and selection thresholds live here so
the MCP server, evaluator and documentation cannot drift apart.

Candidate Match measures requirement coverage, not the probability of being
hired.  Legacy recommendation flags remain strict application-readiness gates;
the independent owner shortlist is a viewing list and may contain a strong
vacancy with one open question.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
import re

from .textutils import query_terms, term_coverage

# ---------------------------------------------------------------------------
# Single source of numeric rules
# ---------------------------------------------------------------------------

CM_CATEGORY_WEIGHTS: dict[str, float] = {"B": 5.0, "C": 3.0, "D": 1.0}
CM_COVERAGE_CREDITS: dict[str, float] = {
    "VERIFIED_MATCH": 1.0,
    "TRANSFERABLE_MATCH": 0.85,
    "PARTIAL_MATCH": 0.60,
    "LEARNABLE_GAP": 0.40,
    "EMPLOYER_TRAINED": 0.85,
    "EMPLOYER_TRAINED_JUSTIFIED": 0.90,
    "CONFIRMED_GAP": 0.0,
    "UNKNOWN": 0.0,
    "HARD_BLOCK": 0.0,
}

# Lower bound of each band is inclusive; decisions use the exact unrounded score.
CM_BANDS: tuple[tuple[float, str, str], ...] = (
    (90.0, "excellent", "Отличное соответствие"),
    (80.0, "good", "Хорошее соответствие"),
    (70.0, "realistic", "Реалистичный кандидат"),
    (60.0, "conditional", "Рассматривать при конкретных сильных преимуществах"),
    (0.0, "low_priority", "Обычно низкий приоритет"),
)

OV_FACTOR_WEIGHTS: dict[str, float] = {
    "pay": 25.0,            # подтверждённая зарплата
    "career": 25.0,         # карьерный рост, наставничество и обучение
    "direction": 25.0,      # профессиональное направление и сочетание компетенций
    "arrangement": 10.0,    # формат работы и график
    "location": 10.0,       # местоположение и логистика
    "benefits": 5.0,        # льготы и дополнительные преимущества
}

TOP_RANK_WEIGHTS: dict[str, float] = {
    "candidate_match": 0.55,
    "opportunity_confirmed": 0.35,
    "additional_potential": 0.10,
}
ADDITIONAL_POTENTIAL_CAP = 10.0
# Confirmed OV has 0.35 final weight; keeping the gap coefficient below 0.35
# guarantees that a better confirmed package never lowers the total score.
# Missing salary/conditions are excluded from confirmed OV and therefore must
# not create an offsetting "upside" advantage over an advertised package.
ADDITIONAL_POTENTIAL_GAP_FACTOR = 0.25
DEFAULT_OWNER_TOP_N = 10
MIN_OWNER_TOP_N = 5
MAX_OWNER_TOP_N = 10
OWNER_VIEW_MIN_CM = 60.0
SELECTION_QUEUE_TARGET_MIN = 20
SELECTION_QUEUE_TARGET_MAX = 35


def cm_band(exact: float | None) -> tuple[str, str]:
    """Return (band key, Russian label) from an exact, unrounded CM score."""
    if exact is None:
        return "insufficient", "Недостаточно доказательств для числовой оценки"
    value = float(exact)
    for lower, key, label in CM_BANDS:
        if value >= lower:
            return key, label
    return "low_priority", "Обычно низкий приоритет"


def cm_credit(row: dict[str, Any]) -> float:
    """Coverage share for one requirement row (v0.5.14 calibration)."""
    status = str(row.get("status") or "UNKNOWN").upper()
    if status == "LEARNABLE_GAP" and str(row.get("requirement_type") or "") == "employer_trained_skill":
        justification = str(
            row.get("employer_training_justification")
            or row.get("credit_justification")
            or ""
        ).strip()
        if justification and len(justification) >= 12:
            return CM_COVERAGE_CREDITS["EMPLOYER_TRAINED_JUSTIFIED"]
        return CM_COVERAGE_CREDITS["EMPLOYER_TRAINED"]
    return CM_COVERAGE_CREDITS.get(status, 0.0)


def additional_potential_points(card: dict[str, Any]) -> float:
    """Bounded 0..10 upside from explicit evidence-backed OV potential.

    Confirmed OV is not rewarded through the gap: the coefficient is below the
    0.35 confirmed-OV weight, so an advertised package always beats an
    otherwise identical unknown/estimate copy. Missing dimensions never create
    potential basis; evaluated cards carry the already-justified value.
    """
    explicit = card.get("additional_potential_points")
    if explicit is not None:
        try:
            return round(max(0.0, min(ADDITIONAL_POTENTIAL_CAP, float(explicit))), 2)
        except (TypeError, ValueError):
            pass
    confirmed = card.get("opportunity_confirmed")
    if confirmed is None:
        confirmed = card.get("opportunity_value")
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    potential = card.get("opportunity_potential")
    if potential is None:
        potential = match.get("opportunity_potential")
    if confirmed is None or potential is None:
        return 0.0
    basis = card.get("opportunity_potential_basis")
    if isinstance(basis, list) and not basis:
        return 0.0
    try:
        gap = max(0.0, float(potential) - float(confirmed))
    except (TypeError, ValueError):
        return 0.0
    if gap <= 0:
        return 0.0
    return round(
        min(ADDITIONAL_POTENTIAL_CAP, gap * ADDITIONAL_POTENTIAL_GAP_FACTOR), 2,
    )


def owner_rank_score(card: dict[str, Any]) -> float | None:
    """Unified 0..100 owner ranking score: 55% CM + 35% OV + <=10 potential.

    A vacancy without a trustworthy numeric CM keeps score=None (never a fake
    zero or maximum) and is ordered separately after an explicit provisional
    substantive check.
    """
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    cm = card.get("candidate_match_exact")
    if cm is None:
        cm = match.get("candidate_match_exact")
    # No numeric CM (preliminary range/partial description) -> separate
    # provisional substantive review, never a fake midpoint score.
    if cm is None:
        return None
    confirmed = card.get("opportunity_confirmed")
    if confirmed is None:
        confirmed = card.get("opportunity_value")
    if confirmed is None:
        confirmed = match.get("opportunity_confirmed")
    if confirmed is None:
        return None
    add = additional_potential_points(card)
    return round(
        TOP_RANK_WEIGHTS["candidate_match"] * float(cm)
        + TOP_RANK_WEIGHTS["opportunity_confirmed"] * float(confirmed)
        + add,
        1,
    )


def _stable_id(card: dict[str, Any]) -> str:
    return str(card.get("job_id") or card.get("id") or "")


def _risk_summary(card: dict[str, Any]) -> str:
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    if match.get("hard_block"):
        reasons = match.get("hard_block_reasons") or []
        return "Hard Block: " + ("; ".join(str(x) for x in reasons[:2]) or "обязательное условие не выполнено")
    unknowns = match.get("unknown_conditions") or card.get("unknowns") or []
    questions = card.get("questions") or []
    if unknowns:
        return "уточнить: " + str((questions or unknowns)[0])[:180]
    failed = [g for g in (card.get("gates") or []) if g.get("status") == "verified_fail"]
    if failed:
        return "подтверждённое ограничение: " + str(failed[0].get("reason") or failed[0].get("gate"))[:160]
    missing = match.get("missing") or []
    if missing:
        return "профессиональный пробел/риск: " + "; ".join(str(x) for x in missing[:2])[:160]
    if card.get("recheck_required"):
        return "нужна проверка первоисточника из-за расхождения данных"
    return "существенных открытых условий не выявлено"


def _why_high(card: dict[str, Any]) -> str:
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    cm = card.get("candidate_match_exact")
    if cm is None:
        cm = match.get("candidate_match_exact")
    band = cm_band(cm)[1] if cm is not None else "предварительная оценка"
    cm_txt = f"CM {float(cm):g}% ({band})" if cm is not None else "CM без числовой оценки — требуется содержательная проверка"
    bits = [cm_txt]
    confirmed = card.get("opportunity_confirmed", card.get("opportunity_value"))
    potential = card.get("opportunity_potential")
    if confirmed is not None:
        ov = f"подтверждённый OV {confirmed}%"
        if potential is not None:
            ov += f", потенциал {potential}%"
        bits.append(ov)
    salary_source = str(card.get("salary_source") or "")
    if salary_source == "advertised" and card.get("salary_annual_min"):
        lo, hi = card.get("salary_annual_min"), card.get("salary_annual_max")
        bits.append(
            "подтверждённый оклад £" + f"{int(lo):,}"
            + (f"–£{int(hi):,}" if hi and hi != lo else "")
        )
    elif salary_source == "aggregator_estimate":
        bits.append("зарплата — только оценка агрегатора")
    if card.get("work_mode"):
        bits.append(f"формат: {card.get('work_mode')}")
    top_factors = [str(f) for f in (card.get("opportunity_factors") or []) if str(f).startswith("confirmed advantage")][:2]
    bits.extend(top_factors)
    return "; ".join(bits)[:360]


def _duties_summary(card: dict[str, Any]) -> str:
    """Russian duty summary without leaking raw English requirement matches.

    The previous implementation copied the first three matched requirement
    strings into `duties_summary_ru`; those are requirements (often English),
    not duties. The published report uses the agent-authored `summary_ru`;
    owner_shortlist keeps an explicit neutral Russian hint when none exists.
    """
    explicit = str(card.get("summary_ru") or "").strip()
    if explicit:
        return explicit[:600]
    return "Обязанности — в полном описании вакансии."


def _readiness(card: dict[str, Any]) -> tuple[bool, str, str | None]:
    """Strict submission readiness, independent from owner-view eligibility."""
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    if match.get("hard_block") or card.get("hard_block"):
        return False, "Сначала уточнить", _risk_summary(card)
    failed = [g for g in (card.get("gates") or []) if g.get("status") == "verified_fail"]
    if failed:
        return False, "Сначала уточнить", str(failed[0].get("reason") or failed[0].get("gate"))[:200]
    questions = [str(x) for x in (card.get("questions") or []) if x]
    unknowns = questions or [str(x) for x in (match.get("unknown_conditions") or []) if x]
    semantic_used = bool(match.get("semantic_used"))
    # Finalists need a verifiable agent Evidence Matrix on the full advert;
    # a deterministic-only score is a preliminary screening result.
    if not semantic_used:
        return False, "Сначала уточнить", (
            "Нужна проверка полного описания и семантическая Evidence Matrix "
            "(текущая оценка — предварительная, rule-based)"
        )
    if unknowns:
        return False, "Сначала уточнить", unknowns[0][:220]
    if card.get("recommended") is True and match.get("recommended") is not False:
        return True, "Можно рассматривать для подачи", None
    cm = card.get("candidate_match_exact")
    if cm is None:
        cm = match.get("candidate_match_exact")
    confidence = str(card.get("match_confidence") or match.get("confidence") or "")
    if cm is not None and float(cm) >= 80.0 and confidence != "low" and not match.get("uncompensable_gaps"):
        return True, "Можно рассматривать для подачи", None
    if match.get("match_status") in ("preliminary_match", "insufficient_evidence") or cm is None:
        return False, "Сначала уточнить", _risk_summary(card)
    return False, "Сначала уточнить", _risk_summary(card)


def _view_eligible(card: dict[str, Any]) -> bool:
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    if match.get("hard_block") or card.get("hard_block"):
        return False
    if card.get("history_status") in ("already_applied", "application_in_progress"):
        return False
    if any(g.get("status") == "verified_fail" for g in (card.get("gates") or [])):
        return False
    if card.get("confirmed_exclusion"):
        return False
    cm = card.get("candidate_match_exact")
    if cm is None:
        cm = match.get("candidate_match_exact")
    if cm is None:
        cm = card.get("candidate_match")
    if cm is None:
        cm = match.get("candidate_match")
    if cm is not None:
        if float(cm) >= OWNER_VIEW_MIN_CM:
            return True
        # Below 60 is usually low priority; allow only with strong confirmed
        # value AND an explicitly compensable/specific open issue.
        ov = card.get("opportunity_confirmed", card.get("opportunity_value")) or 0
        return bool(
            float(ov) >= 85
            and (match.get("compensable") or match.get("match_status") in ("preliminary_match", "insufficient_evidence"))
        )
    # No numeric CM: content check requires a substantive FULL description,
    # confirmed value, and a concrete removable question/issue; a partial or
    # truncated stub gets no place in the owner top list.
    desc_len = int(card.get("description_length") or 0)
    ov = card.get("opportunity_confirmed", card.get("opportunity_value")) or 0
    desc_info = match.get("description_completeness") or {}
    desc_status = card.get("description_status") or desc_info.get("description_status")
    substantive_desc = desc_len >= 350 and desc_status in (None, "full")
    if isinstance(desc_info, dict) and desc_info:
        if (
            desc_info.get("description_status") not in (None, "full")
            or desc_info.get("truncated")
            or desc_info.get("heading_truncated")
            or desc_info.get("is_full") is False
            or desc_info.get("complete") is False
        ):
            substantive_desc = False
    return bool(
        substantive_desc
        and float(ov) >= 65
        and match.get("match_status") in ("preliminary_match", "insufficient_evidence")
        and (_risk_summary(card) not in ("", "существенных открытых условий не выявлено"))
    )


def view_eligible_card(card: dict[str, Any]) -> bool:
    """Public wrapper for independent owner-view eligibility."""
    return _view_eligible(card)


def readiness_for_card(card: dict[str, Any]) -> tuple[bool, str, str | None]:
    """Public wrapper for strict application-readiness status."""
    return _readiness(card)


def _family_key(card: dict[str, Any]) -> tuple[str, str]:
    title = re.sub(r"[^a-z0-9]+", " ", str(card.get("title") or "").lower()).strip()
    company = re.sub(r"[^a-z0-9]+", " ", str(card.get("company") or "").lower()).strip()
    company = re.sub(r"\b(?:ltd|limited|uk|plc|group|consultancy)\b", "", company).strip()
    title = re.sub(r"\b(?:remote|hybrid|onsite|on site)\b", "", title).strip()
    return company, title


def _card_description_hash(card: dict[str, Any]) -> str:
    hint = card.get("description_fingerprint")
    if hint:
        return str(hint)
    return str(card.get("description_hash") or "")


def _shortlist_entry(card: dict[str, Any], rank: int, rank_score: float | None, *, provisional: bool) -> dict[str, Any]:
    ready, status_ru, question = _readiness(card)
    match = card.get("match") if isinstance(card.get("match"), dict) else {}
    cm = card.get("candidate_match_exact")
    if cm is None:
        cm = match.get("candidate_match_exact")
    confirmed = card.get("opportunity_confirmed", card.get("opportunity_value"))
    potential = card.get("opportunity_potential")
    add = additional_potential_points(card)
    return {
        "rank": rank,
        "job_id": card.get("job_id"),
        "employer": card.get("company"),
        "company": card.get("company"),
        "title": card.get("title"),
        "url": card.get("url"),
        "location": card.get("location_text"),
        "location_text": card.get("location_text"),
        "work_mode": card.get("work_mode"),
        "rotation_pattern": card.get("rotation_pattern"),
        "salary": card.get("salary_raw"),
        "salary_source": card.get("salary_source"),
        "salary_annual_min": card.get("salary_annual_min"),
        "salary_annual_max": card.get("salary_annual_max"),
        "candidate_match": card.get("candidate_match"),
        "candidate_match_exact": cm,
        "candidate_match_band": card.get("candidate_match_band") or cm_band(cm)[0],
        "candidate_match_band_ru": cm_band(cm)[1],
        "opportunity_confirmed": confirmed,
        "opportunity_value": card.get("opportunity_value", confirmed),
        "opportunity_potential": potential,
        "additional_potential": add,
        "owner_rank_score": rank_score,
        "provisional": provisional,
        "status_ru": status_ru,
        "ready_to_apply": ready,
        "why_high_ru": _why_high(card),
        "main_risk_ru": _risk_summary(card),
        "question_ru": question,
        "duties_summary_ru": _duties_summary(card),
        "practical_group": card.get("practical_group"),
        "match_confidence": card.get("match_confidence"),
        "chosen_cv": card.get("cv_filename"),
        "cv_id": card.get("cv_id"),
        "same_role_other_job_ids": list(card.get("same_role_other_job_ids") or []),
        "semantic_evaluated": bool(match.get("semantic_used")),
        "evaluation_quality": (
            "agent_semantic_evidence_matrix"
            if match.get("semantic_used")
            else "deterministic_rule_screen_preliminary"
        ),
    }


def build_owner_shortlist(
    cards: list[dict[str, Any]],
    *,
    top_n: int = DEFAULT_OWNER_TOP_N,
    include_reserve: bool = False,
    clamp_top_n: bool = True,
) -> dict[str, Any]:
    """Build the independent unified owner list from already evaluated cards.

    No legacy `recommended=false`, threshold, confidence or opportunity gate is
    allowed to hide a view-eligible vacancy.  Duplicate same-role listings and
    office variants share one slot; distinct roles stay separate.

    `clamp_top_n=False` lets the report publisher request a larger explicit
    list (up to 100, the PWA schema limit) without changing the legacy 5..10
    owner_shortlist contract.
    """
    if clamp_top_n:
        n = max(MIN_OWNER_TOP_N, min(MAX_OWNER_TOP_N, int(top_n or DEFAULT_OWNER_TOP_N)))
    else:
        n = max(1, min(100, int(top_n or DEFAULT_OWNER_TOP_N)))
    unique: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for card in cards:
        if not isinstance(card, dict):
            continue
        jid = _stable_id(card)
        if not jid or not _view_eligible(card):
            continue
        prev = unique.get(jid)
        if prev is None or (card.get("last_evaluated_at") or "") > (prev.get("last_evaluated_at") or ""):
            unique[jid] = card

    # Collapse the same role/employer family to its strongest listed office or
    # publication so identical publications cannot occupy several places.
    families: dict[tuple[str, str], list[dict[str, Any]]] = {}
    singles: list[dict[str, Any]] = []
    for card in unique.values():
        desc_hash = _card_description_hash(card)
        if desc_hash and _family_key(card)[1]:
            families.setdefault(_family_key(card), []).append(card)
        else:
            singles.append(card)
    _compare_stop = {
        "the", "and", "for", "with", "you", "your", "will", "are", "our", "this",
        "that", "from", "have", "has", "can", "all", "their", "they", "into",
        "within", "what", "more", "about", "role", "team", "work", "working",
        "experience", "knowledge", "skills", "ability", "data", "we", "be", "an",
        "or", "of", "to", "in", "on", "as", "a", "is", "it", "at", "by",
    }

    def _compare_tokens(card: dict[str, Any]) -> set[str]:
        sample = str(card.get("_description_compare_text") or "")
        if not sample:
            return set()
        return {tok for tok in re.findall(r"[a-z]{3,}", sample.lower()) if tok not in _compare_stop}

    def _same_role_publication(a: dict[str, Any], b: dict[str, Any]) -> bool:
        ha, hb = _card_description_hash(a), _card_description_hash(b)
        if ha and hb and ha == hb:
            return True
        ta, tb = _compare_tokens(a), _compare_tokens(b)
        if len(ta) >= 20 and len(tb) >= 20:
            overlap = len(ta & tb) / min(len(ta), len(tb))
            jaccard = len(ta & tb) / len(ta | tb)
            if overlap >= 0.80 and jaccard >= 0.45:
                return True
        ea = str(a.get("description_excerpt") or "")
        eb = str(b.get("description_excerpt") or "")
        if len(ea) >= 120 and len(eb) >= 120:
            return SequenceMatcher(None, ea[:800], eb[:800]).ratio() >= 0.90
        return False

    collapsed: list[dict[str, Any]] = list(singles)
    family_variants: dict[str, list[str]] = {}
    for _key, group in families.items():
        # Collapse only exact or near-identical publications of the same role;
        # genuinely different teams with the same title remain separate.
        clusters: list[list[dict[str, Any]]] = []
        for card in sorted(group, key=lambda c: (
            # For the same publication prefer the source with employer-advertised
            # base salary over an aggregator estimate or missing pay; then the
            # owner overlap score and fuller description, deterministically.
            -int(bool(c.get("base_salary_confirmed")) or c.get("salary_source") == "advertised"),
            -(owner_rank_score(c) if owner_rank_score(c) is not None else -1.0),
            -int(c.get("description_length") or 0),
            _stable_id(c),
        )):
            placed = False
            for cluster in clusters:
                if _same_role_publication(cluster[0], card):
                    cluster.append(card)
                    placed = True
                    break
            if not placed:
                clusters.append([card])
        for cluster in clusters:
            primary = cluster[0]
            others = [_stable_id(c) for c in cluster[1:]]
            if others:
                primary = dict(primary)
                primary["same_role_other_job_ids"] = others
                family_variants[_stable_id(primary)] = others
            collapsed.append(primary)

    numeric: list[tuple[float, dict[str, Any]]] = []
    provisional: list[tuple[float, dict[str, Any]]] = []
    for card in collapsed:
        score = owner_rank_score(card)
        if score is None:
            ov = float(card.get("opportunity_confirmed", card.get("opportunity_value")) or 0)
            provisional.append((ov, card))
        else:
            numeric.append((score, card))

    def _tie(card: dict[str, Any]) -> tuple:
        cm = card.get("candidate_match_exact")
        if cm is None:
            cm = (card.get("match") or {}).get("candidate_match_exact") or 0
        rb = card.get("rank_basis") or {}
        conf_rank = {"high": 0, "medium": 1, "low": 2}.get(str(card.get("match_confidence") or ""), 3)
        return (
            -float(cm),
            int(rb.get("travel_rank") if rb.get("travel_rank") is not None else 9),
            conf_rank,
            str(card.get("title") or ""),
            _stable_id(card),
        )

    numeric.sort(key=lambda pair: (-pair[0], _tie(pair[1])))
    provisional.sort(key=lambda pair: (-pair[0], _tie(pair[1])))

    ranked_all: list[dict[str, Any]] = []
    for score, card in numeric:
        ranked_all.append({"card": card, "score": score, "provisional": False})
    for ov_score, card in provisional:
        ranked_all.append({"card": card, "score": None, "provisional": True, "provisional_order": ov_score})

    top_entries: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked_all[:n], 1):
        top_entries.append(
            _shortlist_entry(item["card"], rank, item["score"], provisional=bool(item["provisional"]))
        )
    reserve_entries: list[dict[str, Any]] = []
    if include_reserve:
        for rank, item in enumerate(ranked_all[n:], n + 1):
            reserve_entries.append(
                _shortlist_entry(item["card"], rank, item["score"], provisional=bool(item["provisional"]))
            )
    return {
        "top_n": n,
        "top": top_entries,
        "reserve": reserve_entries,
        "reserve_count": len(ranked_all) - len(top_entries),
        "eligible_total": len(ranked_all),
        "numeric_total": len(numeric),
        "provisional_total": len(provisional),
        "weights": dict(TOP_RANK_WEIGHTS),
        "additional_potential_cap": ADDITIONAL_POTENTIAL_CAP,
        "note": (
            "Independent owner viewing list: not hidden by legacy recommended=false, "
            "thresholds 90/80/85 or low confidence. Status «Можно рассматривать для подачи» "
            "is stricter than mere presence; unanswered conditions stay «Сначала уточнить»."
        ),
        "omitted_counts": {
            "below_view_floor": max(0, len([c for c in cards if isinstance(c, dict) and _view_eligible(c)]) - len(ranked_all)),
        },
        "family_variants": family_variants,
    }


# ---------------------------------------------------------------------------
# Preliminary decisions for every available unique position
# ---------------------------------------------------------------------------

ENTRY_RE = re.compile(
    r"\b(?:junior|graduate|trainee|apprentice(?:ship)?|entry[- ]level|early[- ]career|"
    r"no\s+(?:previous\s+|prior\s+)?(?:coding\s+|industry\s+|professional\s+)?experience|"
    r"training\s+(?:provided|programme|program|opportunities)|structured\s+training|"
    r"mentor(?:ing|ship)?|study\s+support|degree\s+apprenticeship)\b",
    re.I,
)
TRAINING_RE = re.compile(
    r"\b(?:training\s+(?:provided|programme|program|opportunities|and\s+development)|"
    r"structured\s+(?:training|mentoring|development)|dedicated\s+mentor|"
    r"graduate\s+(?:scheme|programme|program)|career\s+progression|"
    r"professional\s+development|chartership\s+support|funded\s+qualification)\b",
    re.I,
)
GEO_RE = re.compile(
    r"\b(?:geolog\w*|geotechnical|geotechnical\s+engineer|geo[-\s]?environmental|"
    r"ground\s+investigation|site\s+investigation|geophysic\w*|hydrogeolog\w*|"
    r"geoscience|geoscientist|subsurface|soil\s+(?:logging|sampling)|"
    r"borehole\s+logging|core\s+logging|contaminated\s+land|environmental\s+data)\b",
    re.I,
)
DATA_RE = re.compile(
    r"\b(?:data\s+(?:engineer|engineering|scientist|analyst|analytics|platform|quality)|"
    r"software\s+(?:engineer|developer|development)|developer|programmer|devops|"
    r"automation|qa\s+(?:engineer|analyst)|test\s+(?:analyst|engineer)|"
    r"python|sql|power\s*bi|azure|aws|cloud|api|database|gis|geospatial|"
    r"machine\s+learning|systems?\s+developer|reporting\s+analyst)\b",
    re.I,
)
LOCAL_PLACES_RE = re.compile(
    r"\b(?:blackpool|fy[1-8]|fleetwood|cleveleys|poulton|lytham|st\s+annes|"
    r"kirkham|preston|chorley|leyland|blackburn|lancaster|morecambe|wigan|"
    r"blackpool\s+hybrid|remote\s+uk)\b",
    re.I,
)
PROCUREMENT_RE = re.compile(
    r"\b(?:procurement|purchasing|buyer|supplier\s+management|vendor\s+management|"
    r"purchase\s+orders?|tender(?:ing|s)?|contract\s+administrator|category\s+manager|"
    r"commercial\s+administrator|supply\s+chain|invoic(?:e|ing)\s+processing)\b",
    re.I,
)


def _norm_company(value: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    return re.sub(r"\b(?:ltd|limited|uk|plc|group|consultancy)\b", "", s).strip()


def _norm_title(value: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    s = re.sub(r"\b(?:remote|hybrid|onsite|on site|uk|energy|water sector)\b", "", s).strip()
    return re.sub(r"\s+", " ", s)


def _norm_location(value: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    s = re.sub(r"\b(?:uk|united kingdom|england|west midlands|north west)\b", "", s).strip()
    return s


def _desc_fingerprint(desc: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(desc or "").lower())[:1200]


def _same_or_overlapping_location(a: str, b: str) -> bool:
    """Conservative location overlap check for duplicate publications."""
    la, lb = _norm_location(a), _norm_location(b)
    if not la or not lb:
        return True
    if la == lb or la in lb or lb in la:
        return True
    # Coventry / Warwickshire style same-region variants.
    region_pairs = (
        ("coventry", "warwickshire"),
        ("manchester", "salford"),
        ("liverpool", "merseyside"),
        ("preston", "lancashire"),
        ("blackpool", "lancashire"),
    )
    return any((x in la and y in lb) or (y in la and x in lb) for x, y in region_pairs)


@dataclass
class CandidateDecision:
    candidate_key: str
    job_id: str | None
    title: str | None
    company: str | None
    source: str | None
    external_id: str | None
    url: str | None
    decision: str
    basis: str
    next_step: str
    priority_score: float = 0.0
    flags: list[str] | None = None
    primary_job_id: str | None = None
    relation: str | None = None
    evaluated: bool = False
    rank: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidate_key": self.candidate_key,
            "job_id": self.job_id,
            "title": self.title,
            "company": self.company,
            "source": self.source,
            "external_id": self.external_id,
            "url": self.url,
            "decision": self.decision,
            "basis": self.basis,
            "reason": self.basis,
            "next_step": self.next_step,
            "priority_score": round(float(self.priority_score), 1),
            "flags": list(self.flags or []),
            "primary_job_id": self.primary_job_id,
            "relation": self.relation,
            "evaluated": bool(self.evaluated),
        }


def _candidate_flags(
    job: dict[str, Any], *,
    query: str | None,
    role_domain: str | None,
    previous_evals: list[dict[str, Any]],
) -> tuple[float, list[str], float, str]:
    title = str(job.get("title") or "")
    desc = str(job.get("description") or "")
    low_title = title.lower()
    duty_text = desc[:5000]
    flags: list[str] = []
    score = 0.0

    # Query relevance and core domain relevance. Generic job-level words
    # ("engineer", "developer", "analyst") alone must not make an unrelated
    # role query-relevant (e.g. DevOps Engineer for Engineering Geologist).
    terms = query_terms(query or "")
    generic_query_terms = {
        "engineer", "engineering", "developer", "development", "analyst",
        "assistant", "technician", "specialist", "consultant", "manager",
        "officer", "graduate", "junior", "trainee", "apprentice", "senior",
        "lead", "principal", "data", "software", "role", "jobs", "job",
    }
    specific_terms = [t for t in terms if t not in generic_query_terms]
    query_terms_used = specific_terms or list(terms)
    title_cov = term_coverage(query_terms_used, title) if query_terms_used else 0.0
    full_cov = term_coverage(query_terms_used, f"{title} {duty_text}") if query_terms_used else 0.0
    score += 18.0 * title_cov + 8.0 * full_cov
    if title_cov >= 0.5:
        flags.append("query_title_match")

    geo_title = bool(GEO_RE.search(title))
    data_title = bool(DATA_RE.search(title))
    geo_text = bool(GEO_RE.search(f"{title} {duty_text[:2500]}"))
    data_text = bool(DATA_RE.search(f"{title} {duty_text[:2500]}"))
    spatial_adjacent = bool(re.search(
        r"\b(?:gis|geospatial|geographic\s+information|remote\s+sensing|earth\s+observation)\b",
        f"{title} {duty_text[:2500]}", re.I,
    ))
    domain = str(role_domain or "").lower()
    domain_matched = True
    if domain == "data_engineering":
        domain_matched = bool(data_title or data_text)
        if data_title or data_text:
            score += 24.0
            flags.append("target_domain")
        if geo_text and data_text:
            score += 14.0
            flags.append("interdisciplinary")
    elif domain == "engineering_geology":
        domain_matched = bool(geo_title or geo_text or spatial_adjacent)
        if geo_title or geo_text:
            score += 24.0
            flags.append("target_domain")
        elif spatial_adjacent:
            score += 12.0
            flags.append("adjacent_domain")
        if geo_text and data_text:
            score += 14.0
            flags.append("interdisciplinary")
    else:
        if geo_title or data_title or geo_text or data_text:
            score += 12.0
        if geo_text and data_text:
            flags.append("interdisciplinary")
    if geo_title and data_title:
        flags.append("interdisciplinary_title")
        score += 10.0

    # Entry/training roles are always reviewable even when a keyword score is low.
    if ENTRY_RE.search(f"{title} {duty_text[:3000]}"):
        score += 28.0
        flags.append("entry_or_training")
    if TRAINING_RE.search(duty_text[:4000]):
        score += 12.0
        flags.append("training_or_mentoring")

    # Local/remote fit signals.
    loc_text = f"{job.get('location_text') or ''} {duty_text[:1500]}"
    extra = {}
    try:
        extra = __import__("json").loads(job.get("extra") or "{}")
    except Exception:  # noqa: BLE001
        extra = {}
    loc_status = str(extra.get("location_status") or "")
    wm = str(extra.get("work_mode") or "").lower()
    if LOCAL_PLACES_RE.search(loc_text) or loc_status in ("ok", "match", "verified_match"):
        score += 20.0
        flags.append("local_offer")
    elif wm == "remote" or (wm == "hybrid" and int(extra.get("office_days_per_week") or 0) <= 2):
        score += 16.0
        flags.append("remote_or_hybrid")
    elif loc_status == "mismatch":
        score -= 16.0
    elif loc_status == "caution":
        score += 4.0

    # Confirmed pay / training budget ambiguity.
    salary_source = str(extra.get("salary_source") or "")
    raw_salary = str(job.get("salary_raw") or "")
    if salary_source == "aggregator_estimate" or "estimate" in raw_salary.lower():
        score += 2.0
    elif job.get("salary_min") and salary_source in ("", "employer", "advertised"):
        score += 10.0
        if float(job.get("salary_min") or 0) >= 35000 and ("field" in wm or geo_text):
            score += 8.0
            flags.append("field_pay_above_35k")
        elif float(job.get("salary_min") or 0) >= 30000:
            score += 4.0
        flags.append("confirmed_salary_signal")
    elif raw_salary:
        score += 4.0

    # Preserve prior strong evaluations even if stale by engine/profile rules.
    best_prev = 0.0
    for ev in previous_evals:
        try:
            p = ev.get("payload") or {}
            sc = p.get("scoring") or {}
            cm = sc.get("candidate_match_exact")
            if cm is None:
                cm = sc.get("candidate_match")
            pot = sc.get("potential_match")
            best = max(float(cm or 0), float(pot or 0))
            best_prev = max(best_prev, best)
        except Exception:  # noqa: BLE001
            continue
    if best_prev >= 70.0 and domain_matched:
        score += 18.0
        flags.append("previous_strong_find")

    # Title/duties classification contradiction deserves semantic review.
    title_proc = bool(PROCUREMENT_RE.search(low_title))
    duty_data_strong = bool(re.search(r"\b(?:python|sql|etl|data\s+pipelines?|power\s*bi|devops|software\s+development|automation)\b", duty_text[:3500], re.I))
    if title_proc and duty_data_strong:
        score += 14.0
        flags.append("classification_contradiction")
    elif (data_title or geo_title) and PROCUREMENT_RE.search(duty_text[:2000]) and not duty_data_strong:
        score += 10.0
        flags.append("classification_contradiction")

    # Search score is only a small signal, never an arrival-order cutoff.
    try:
        score += max(0.0, min(12.0, float(job.get("search_score") or 0) * 0.12))
    except (TypeError, ValueError):
        pass

    if domain in ("data_engineering", "engineering_geology") and not domain_matched:
        # Off-domain roles are recorded as traceable low-priority findings, not
        # promoted into this domain's deep-review queue merely by generic words
        # ("engineer", "IT", "systems", "ground") or prior scores on another CV.
        flags = ["off_domain"]
        score = min(score - 80.0, -10.0)

    basis_bits = []
    if flags:
        basis_bits.extend(flags)
    else:
        basis_bits.append("no strong relevance/entry/local signal")
    return round(score, 1), flags, round(best_prev, 1), ", ".join(basis_bits)


def build_selection_state(
    *,
    search_id: str,
    jobs: list[dict[str, Any]],
    evaluations_current: set[str],
    evaluation_info: dict[str, dict[str, Any]],
    applied_ids: set[str],
    query: str | None = None,
    role_domain: str | None = None,
    raw_context: dict[str, dict[str, Any]] | None = None,
    fixed_queue_ids: set[str] | None = None,
    known_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Assign a preliminary decision to every available unique position.

    Decisions: evaluated | confirmed_exclusion | duplicate | needs_review |
    low_priority.  The full queue of needs_review positions is persisted and
    paginated, never truncated to 20 or cut by arrival order/source/response
    size.
    """
    by_id: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for job in jobs:
        jid = str(job.get("id") or job.get("job_id") or "")
        if jid:
            by_id[jid] = dict(job)
    raw_context = raw_context or {}
    decisions: dict[str, CandidateDecision] = {}
    duplicate_of: dict[str, str] = {}

    # Exact same-role duplicate detection: identical description fingerprint
    # with same employer/title and overlapping location. Cross-office variants
    # stay visible but are grouped for top-slot purposes.
    fp_groups: dict[tuple[str, str, str], list[str]] = {}
    role_groups: dict[tuple[str, str], list[str]] = {}
    for jid, job in by_id.items():
        fkey = (_norm_company(job.get("company")), _norm_title(job.get("title")), _desc_fingerprint(job.get("description")))
        if fkey[0] and fkey[1] and len(fkey[2]) >= 50:
            fp_groups.setdefault(fkey, []).append(jid)
        rkey = (_norm_company(job.get("company")), _norm_title(job.get("title")))
        if rkey[0] and rkey[1]:
            role_groups.setdefault(rkey, []).append(jid)

    def _primary_sort(jid: str) -> tuple:
        job = by_id[jid]
        extra = {}
        try:
            extra = __import__("json").loads(job.get("extra") or "{}")
        except Exception:  # noqa: BLE001
            extra = {}
        advertised = 0 if extra.get("salary_source") != "aggregator_estimate" and job.get("salary_min") else 1
        return (
            0 if jid in applied_ids else 1,
            advertised,
            -len(str(job.get("description") or "")),
            int(job.get("search_rank") or 999999),
            jid,
        )

    for group in fp_groups.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=_primary_sort)
        primary = ordered[0]
        for jid in ordered[1:]:
            if _same_or_overlapping_location(
                by_id[jid].get("location_text"), by_id[primary].get("location_text")
            ):
                duplicate_of[jid] = primary

    # Same role/employer, same OR closely matching description (>=0.90) and
    # overlapping location = duplicate even if punctuation differs.
    for rkey, group in role_groups.items():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=_primary_sort)
        for i, jid in enumerate(ordered):
            if jid in duplicate_of:
                continue
            for primary in ordered[:i]:
                if primary in duplicate_of:
                    continue
                if not _same_or_overlapping_location(
                    by_id[jid].get("location_text"), by_id[primary].get("location_text")
                ):
                    continue
                a = _desc_fingerprint(by_id[jid].get("description"))[:1000]
                b = _desc_fingerprint(by_id[primary].get("description"))[:1000]
                if min(len(a), len(b)) >= 200 and SequenceMatcher(None, a, b).ratio() >= 0.90:
                    duplicate_of[jid] = primary
                    break

    # Confirmed pre-evaluation exclusions: prior active application or closed.
    exclusions: dict[str, str] = {}
    for jid, job in by_id.items():
        if jid in applied_ids:
            exclusions[jid] = "prior active application on record (already applied/in progress)"
            continue
        extra = {}
        try:
            extra = __import__("json").loads(job.get("extra") or "{}")
        except Exception:  # noqa: BLE001
            extra = {}
        if extra.get("vacancy_closed") is True:
            exclusions[jid] = "vacancy confirmed closed on the saved advert/check"
        skip_reason_ctx = str(raw_context.get(jid, {}).get("skip_reason") or "")
        if skip_reason_ctx.startswith("blocked:"):
            exclusions[jid] = f"owner blocklist: {skip_reason_ctx}"

    pending: list[tuple[float, str, list[str]]] = []
    for jid, job in by_id.items():
        info = evaluation_info.get(jid) or {}
        if jid in exclusions:
            decisions[jid] = CandidateDecision(
                candidate_key=jid, job_id=jid, title=job.get("title"), company=job.get("company"),
                source=job.get("source"), external_id=job.get("source_job_id"), url=job.get("url"),
                decision="confirmed_exclusion", basis=exclusions[jid],
                next_step="не включать в новый список; сохранить историю/причину",
            )
            continue
        # A duplicate publication of a non-excluded role is a duplicate decision.
        if jid in duplicate_of:
            primary = duplicate_of[jid]
            decisions[jid] = CandidateDecision(
                candidate_key=jid, job_id=jid, title=job.get("title"), company=job.get("company"),
                source=job.get("source"), external_id=job.get("source_job_id"), url=job.get("url"),
                decision="duplicate", basis=f"same employer/role/location publication as {primary}",
                next_step=f"использовать основную запись {primary}; не занимать отдельное место",
                primary_job_id=primary, relation="duplicate_publication",
                evaluated=jid in evaluations_current,
            )
            continue
        if jid in evaluations_current:
            ev = info.get("summary") or {}
            decisions[jid] = CandidateDecision(
                candidate_key=jid, job_id=jid, title=job.get("title"), company=job.get("company"),
                source=job.get("source"), external_id=job.get("source_job_id"), url=job.get("url"),
                decision="evaluated",
                basis=(
                    (
                        f"current evaluation: CM {ev.get('candidate_match')}%, "
                        + (
                            f"OV {ev.get('opportunity_confirmed')}%, "
                            if ev.get("opportunity_confirmed") is not None else ""
                        )
                        + f"status {ev.get('match_status')}"
                    )
                    if ev else "current Evidence Matrix evaluation persisted"
                ),
                next_step="использовать текущую оценку; при изменении данных переоценить",
                evaluated=True,
            )
            continue
        prev = list(info.get("previous_payloads") or [])
        score, flags, best_prev, basis = _candidate_flags(
            job, query=query, role_domain=role_domain, previous_evals=prev,
        )
        pending.append((score, jid, flags))
        decisions[jid] = CandidateDecision(
            candidate_key=jid, job_id=jid, title=job.get("title"), company=job.get("company"),
            source=job.get("source"), external_id=job.get("source_job_id"), url=job.get("url"),
            decision="low_priority", basis=basis, next_step="",
            priority_score=score, flags=flags, evaluated=False,
        )

    # Adaptive queue: no arrival/source/response-size truncation. Prefer a
    # 20..35 target by substantive priority, keeping all ties at the boundary.
    # Clearly irrelevant/low-signal positions remain low_priority when enough
    # substantive candidates exist, so the queue is not padded with weak jobs.
    pending.sort(key=lambda item: (-item[0], item[1]))

    def _adaptive_select(pool: list[tuple[float, str, list[str]]]) -> set[str]:
        eligible_pending = [
            item for item in pool
            if item[0] >= 10.0 or any(flag != "off_domain" for flag in item[2])
        ]
        target = min(SELECTION_QUEUE_TARGET_MAX, len(eligible_pending))
        if target < SELECTION_QUEUE_TARGET_MIN and len(eligible_pending) > target:
            target = min(SELECTION_QUEUE_TARGET_MIN, len(eligible_pending))
        selected_local: set[str] = set()
        if not eligible_pending:
            return selected_local
        cutoff_idx = target - 1
        cutoff_score = eligible_pending[cutoff_idx][0]
        for i, (score, jid, _flags) in enumerate(eligible_pending):
            if i < target or score >= cutoff_score:
                selected_local.add(jid)
        # Never omit an explicitly flagged high-priority role when the queue is
        # still under its target ceiling.
        if len(selected_local) < SELECTION_QUEUE_TARGET_MAX:
            for score, jid, flags in eligible_pending:
                if jid in selected_local:
                    continue
                must = any(flag in flags for flag in (
                    "entry_or_training", "interdisciplinary", "interdisciplinary_title",
                    "previous_strong_find", "classification_contradiction", "local_offer",
                    "remote_or_hybrid", "field_pay_above_35k",
                ))
                if must and (score >= 18 or len(selected_local) < SELECTION_QUEUE_TARGET_MIN):
                    selected_local.add(jid)
                if len(selected_local) >= SELECTION_QUEUE_TARGET_MAX:
                    break
        return selected_local

    if fixed_queue_ids is not None:
        # The deep-review queue is chosen once from the full search result set
        # (20–35 positions, more when flagged strong). Evaluating those cards
        # must drain the queue rather than endlessly promote new reserve items.
        selected: set[str] = {
            jid for _score, jid, _flags in pending if jid in fixed_queue_ids
        }
        known = known_ids or set()
        new_pending = [item for item in pending if item[1] not in known]
        if not selected and new_pending:
            selected = _adaptive_select(new_pending)
    else:
        selected = _adaptive_select(pending)

    for jid in selected:
        d = decisions[jid]
        d.decision = "needs_review"
        d.next_step = "прочитать полное описание и выполнить evaluate_jobs с семантической Evidence Matrix"
        if jid not in {x[1] for x in pending}:
            d.basis = "selected for deep semantic review"
    # Low priority decisions keep a concrete next step and recorded basis.
    for _score, jid, _flags in pending:
        d = decisions[jid]
        if d.decision == "low_priority":
            d.next_step = "оставить в резерве; оценить при запросе/появлении сильного сигнала"

    queue_items = [
        decisions[jid].as_dict()
        for score, jid, _flags in pending
        if jid in selected
    ]
    # Stable queue order: priority desc then job_id; recorded rank.
    queue_sorted = sorted(
        (d for d in decisions.values() if d.decision == "needs_review"),
        key=lambda d: (-d.priority_score, d.job_id or d.candidate_key),
    )
    for i, d in enumerate(queue_sorted, 1):
        d.rank = i
    decision_list: list[dict[str, Any]] = []
    for rank, jid in enumerate(by_id, 1):
        item = decisions[jid].as_dict()
        item["search_rank"] = rank
        decision_list.append(item)

    counts: dict[str, int] = {}
    for item in decision_list:
        counts[item["decision"]] = counts.get(item["decision"], 0) + 1

    return {
        "schema": "selection-v0.5.14",
        "search_id": search_id,
        "query": query,
        "role_domain": role_domain,
        "total_unique": len(by_id),
        "decision_counts": counts,
        "decisions": decision_list,
        "queue": [d.as_dict() | {"rank": d.rank} for d in queue_sorted],
        "queue_total": len(queue_sorted),
        "queue_ids": [d.job_id for d in queue_sorted if d.job_id],
        "selection_policy": {
            "target_queue": [SELECTION_QUEUE_TARGET_MIN, SELECTION_QUEUE_TARGET_MAX],
            "no_arrival_order_cutoff": True,
            "no_source_or_response_size_cutoff": True,
            "duplicate_policy": "one primary per identical role/publication; different roles/employers preserved",
        },
    }


def paginate_queue(queue: list[dict[str, Any]], *, offset: int, limit: int) -> dict[str, Any]:
    total = len(queue)
    offset = max(0, int(offset or 0))
    limit = max(1, min(100, int(limit or 20)))
    page = queue[offset:offset + limit]
    nxt = offset + len(page) if offset + len(page) < total else None
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "returned": len(page),
        "has_more": nxt is not None,
        "has_more_after_page": nxt is not None,
        "next_offset": nxt,
        "next_action": (
            f"call evaluate_jobs(search_id=..., completion_check=True, queue_offset={nxt}, queue_limit={limit})"
            if nxt is not None else "queue fully read; evaluate every listed job and re-check until queue_total=0"
        ),
        "items": page,
    }
