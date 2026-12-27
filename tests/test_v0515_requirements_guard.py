"""v0.5.15 requirements guard regressions (single-letter tech tokens and long
English requirement wording wrapped with Russian explanation)."""
from __future__ import annotations

from work_researcher import job_report as jr


def test_alternative_split_guard_uses_word_boundaries() -> None:
    description = (
        "Requirements: Programming experience using Python, R, MATLAB or C++. "
        "Experience with risk reporting and regulatory data. "
        "Degree in Engineering, Geography or a related discipline, or equivalent experience."
    )
    payload = {
        "rows": [
            {"original_text": "Programming experience using Python, R, MATLAB or C++",
             "normalized": "Programming experience (Python/R/MATLAB/C++)", "status": "VERIFIED_MATCH"},
            {"original_text": "Experience with risk reporting and regulatory data",
             "normalized": "Risk reporting and regulatory data", "status": "VERIFIED_MATCH"},
            {"original_text": "Degree in Engineering, Geography or a related discipline, or equivalent experience",
             "normalized": "Degree in Engineering/Geography or equivalent", "status": "VERIFIED_MATCH"},
        ],
        "conditions": [],
        "desc_info": {"description_status": "full"},
    }
    value = {
        "coverage": "complete",
        "required": [
            "Опыт программирования на Python, R, MATLAB или C++ (альтернатива сохранена одним пунктом).",
            "Опыт подготовки риск-отчётности и работы с регуляторными данными.",
            "Высшее образование по инженерии, географии или смежной дисциплине либо эквивалентный опыт.",
        ],
        "preferred": [],
        "unspecified": [],
    }
    normalized, issues = jr.validate_requirements(value, description=description, payload=payload, card={})
    assert normalized is not None
    assert not any("Альтернатива" in i.get("reason", "") for i in issues), issues
    assert not any("Нет подтверждения" in i.get("reason", "") for i in issues), issues
