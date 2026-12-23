"""Adzuna — free aggregate API (needs app_id + app_key from adzuna.com).

v0.3.0 fixes:
- Removes unsupported `work_from_home=1` parameter (Adzuna GB API returns HTTP 400
  HTML whenever `work_from_home` is passed). Remote filtering is performed
  locally by the unified geo/work_mode pipeline.
- Converts `radius_miles` to kilometres (`distance` in Adzuna API is km).
- Tags `salary_source`: 'aggregator_estimate' when `salary_is_predicted == '1'`,
  else 'employer'.
- Returns [] cleanly on 0 results (status='empty') instead of raising an error.
"""

from __future__ import annotations

from datetime import datetime

from ..domain import JobCard
from ..textutils import clean
from .base import ProviderError, ProviderSkip, SearchQuery, json_client

API = "https://api.adzuna.com/v1/api/jobs/gb/search/{page}"


def build_params(query: SearchQuery, app_id: str, app_key: str) -> dict:
    """Build validated Adzuna GB API query parameters."""
    what = clean(query.query)
    if not what:
        raise ValueError("Adzuna query 'what' cannot be empty")
    params: dict = {
        "app_id": app_id,
        "app_key": app_key,
        "what": what,
        "results_per_page": max(1, min(int(query.limit), 50)),
        "sort_by": "date",
        "content-type": "application/json",
    }
    loc = query.location.strip()
    if loc and loc.upper() not in ("UK", "UNITED KINGDOM", "GREAT BRITAIN"):
        params["where"] = loc
        # Adzuna `distance` is in kilometres.
        km = round(max(1, int(query.radius_miles)) * 1.60934)
        params["distance"] = max(5, min(km, 100))
    if query.max_days_old and int(query.max_days_old) > 0:
        params["max_days_old"] = min(int(query.max_days_old), 365)
    # Note: DO NOT pass work_from_home=1 to Adzuna GB — returns HTTP 400!
    return params


async def fetch(query: SearchQuery, cfg: dict) -> list[JobCard]:
    app_id, app_key = cfg.get("app_id"), cfg.get("app_key")
    if not (app_id and app_key):
        raise ProviderSkip(
            "missing app_id/app_key — register free at adzuna.com (see SETUP.md)",
            status="not_configured",
        )
    params = build_params(query, app_id, app_key)
    url = API.format(page=1)
    async with json_client() as client:
        data = await client.get(url, params=params)
        if data.status_code == 400:
            raise ProviderError(
                f"adzuna HTTP 400 (invalid params, not retried): {data.text[:120]}"
            )
        if data.status_code != 200:
            raise ProviderError(f"adzuna HTTP {data.status_code}: {data.text[:150]}")
        payload = data.json()
    cards = []
    for j in payload.get("results", []):
        created = None
        if j.get("created"):
            try:
                created = datetime.fromisoformat(j["created"].replace("Z", "+00:00"))
            except ValueError:
                created = None
        sal_min = j.get("salary_min")
        sal_max = j.get("salary_max")
        period = "day" if j.get("salary_is_daily") else "year"
        is_predicted = str(j.get("salary_is_predicted") or "0") == "1"
        salary_source = (
            "aggregator_estimate" if is_predicted
            else ("employer" if (sal_min or sal_max) else None)
        )
        cards.append(JobCard(
            source="adzuna",
            source_job_id=str(j.get("id")),
            url=j.get("redirect_url"),
            apply_url=j.get("redirect_url"),
            title=j.get("title"),
            company=(j.get("company") or {}).get("display_name"),
            location_text=(j.get("location") or {}).get("display_name"),
            salary_raw=(
                f"£{int(sal_min):,} - £{int(sal_max):,} per {period}"
                if (sal_min and sal_max and sal_min != sal_max)
                else (f"£{int(sal_min):,} per {period}" if sal_min else None)
            ) + (" (Adzuna estimate)" if is_predicted and sal_min else "") if sal_min else None,
            salary_min=float(sal_min) if sal_min else None,
            salary_max=float(sal_max) if sal_max else None,
            salary_period=period,
            contract_type=j.get("contract_time"),
            description=clean(j.get("description"))[:1200],
            posted_at=created,
            extra={
                "category": (j.get("category") or {}).get("label"),
                "salary_source": salary_source,
                "salary_is_predicted": is_predicted,
                "latitude": j.get("latitude"),
                "longitude": j.get("longitude"),
            },
        ))
    return cards
