"""v0.5.13 geography controls: exact postcodes, admin validation, honest ambiguity."""
from __future__ import annotations

import re
from pathlib import Path

import aiosqlite
import pytest

from work_researcher import geo
from work_researcher.config import load_settings


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


POSTCODES = {
    "FY29JF": {
        "postcode": "FY2 9JF", "latitude": 53.850923, "longitude": -3.048292,
        "admin_district": "Blackpool", "admin_county": "", "region": "North West",
        "country": "England", "admin_ward": "Bispham",
    },
    "PR13AS": {
        "postcode": "PR1 3AS", "latitude": 53.757027, "longitude": -2.700301,
        "admin_district": "Preston", "admin_county": "Lancashire", "region": "North West",
        "country": "England",
    },
    "BL14QG": {
        "postcode": "BL1 4QG", "latitude": 53.586271, "longitude": -2.45596,
        "admin_district": "Bolton", "admin_county": "", "region": "North West",
        "country": "England",
    },
    "BD233FD": {
        "postcode": "BD23 3FD", "latitude": 53.956303, "longitude": -2.102604,
        "admin_district": "North Yorkshire", "admin_county": "North Yorkshire",
        "region": "Yorkshire and The Humber", "country": "England",
    },
}

OUTCODES = {
    "PR1": {
        "latitude": 53.7573228, "longitude": -2.7015834,
        "admin_district": ["Preston"], "admin_county": ["Lancashire"],
        "region": "North West", "country": ["England"],
    },
    "BL5": {
        "latitude": 53.5481347, "longitude": -2.5156518,
        "admin_district": ["Bolton"], "admin_county": [],
        "region": "North West", "country": ["England"],
    },
}

PLACES = {
    "preston": [{
        "name_1": "Preston", "local_type": "Town", "county_unitary": "Lancashire",
        "district_borough": "Preston", "region": "North West", "country": "England",
        "latitude": 53.7605543, "longitude": -2.6985276, "outcode": "PR1",
    }],
    "bolton": [
        {
            "name_1": "Bolton", "local_type": "Town", "county_unitary": "Greater Manchester",
            "district_borough": "Bolton", "region": "North West", "country": "England",
            "latitude": 53.5777093, "longitude": -2.4310407, "outcode": "BL1",
        },
        {
            "name_1": "Bolton", "local_type": "Village", "county_unitary": "Cumbria",
            "district_borough": "Allerdale", "region": "North West", "country": "England",
            "latitude": 54.6, "longitude": -3.3, "outcode": "CA13",
        },
        {
            "name_1": "Bolton", "local_type": "Village", "county_unitary": "East Lothian",
            "district_borough": "East Lothian", "region": "Scotland", "country": "Scotland",
            "latitude": 55.9205, "longitude": -2.7909, "outcode": "EH41",
        },
    ],
    "bolton by bowland": [{
        "name_1": "Bolton-by-Bowland", "local_type": "Village",
        "county_unitary": "Lancashire", "district_borough": "Ribble Valley",
        "region": "North West", "country": "England",
        "latitude": 53.9399872, "longitude": -2.3240676, "outcode": "BB7",
    }],
    "bootle": [
        {
            "name_1": "Bootle", "local_type": "Town", "county_unitary": "Merseyside",
            "district_borough": "Sefton", "region": "North West", "country": "England",
            "latitude": 53.4545026, "longitude": -2.9913848, "outcode": "L20",
        },
        {
            "name_1": "Bootle", "local_type": "Village", "county_unitary": "Cumbria",
            "district_borough": "Copeland", "region": "North West", "country": "England",
            "latitude": 54.2816, "longitude": -3.3735, "outcode": "CA19",
        },
    ],
    "blackpool": [{
        "name_1": "Blackpool", "local_type": "Town", "county_unitary": "Blackpool",
        "district_borough": "Blackpool", "region": "North West", "country": "England",
        "latitude": 53.8208597, "longitude": -3.0515421, "outcode": "FY1",
    }],
    "fylde coast": [{
        "name_1": "Poulton-le-Fylde", "local_type": "Town", "county_unitary": "Lancashire",
        "district_borough": "Wyre", "region": "North West", "country": "England",
        "latitude": 53.847, "longitude": -2.993, "outcode": "FY6",
    }],
}


class _Resp:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    calls: list[tuple[str, str, dict]] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url: str, params: dict | None = None):
        self.__class__.calls.append(("GET", url, dict(params or {})))
        path = url.split("api.postcodes.io/", 1)[-1]
        if path.startswith("postcodes/"):
            code = path.split("/", 1)[1].upper()
            res = POSTCODES.get(code)
            return _Resp(200 if res else 404, {"result": res} if res else {})
        if path.startswith("outcodes/"):
            code = path.split("/", 1)[1].upper()
            res = OUTCODES.get(code)
            return _Resp(200 if res else 404, {"result": res} if res else {})
        if path == "places":
            q = _norm((params or {}).get("q") or "")
            rows = PLACES.get(q, [])
            return _Resp(200, {"result": {"result": rows}})
        return _Resp(404, {})


@pytest.fixture
def fake_postcodes(monkeypatch):
    _FakeClient.calls = []
    monkeypatch.setattr(geo.httpx, "AsyncClient", _FakeClient)
    return _FakeClient


async def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[general]\n"
        f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
        "[applicant]\n"
        'home_location = "Blackpool"\nhome_postcode = "FY2 9JF"\n'
        "home_lat = 53.850923\nhome_lon = -3.048292\n"
        "max_commute_miles = 50\ndaily_commute_miles = 25\noccasional_commute_miles = 50\n",
        encoding="utf-8",
    )
    return load_settings(cfg)


@pytest.mark.asyncio
async def test_exact_postcode_outcode_and_admin_checked_settlement(tmp_path: Path, fake_postcodes) -> None:
    settings = await _settings(tmp_path)
    pr = await geo.geocode(settings, "Preston PR1 3AS")
    assert pr["precision"] == "postcode" and pr["matched_code"] == "PR1 3AS"
    assert pr["admin_district"] == "Preston" and pr["admin_county"] == "Lancashire"
    assert pr["region"] == "North West" and pr["country"] == "England"
    assert (round(pr["lat"], 4), round(pr["lon"], 4)) == (53.7570, -2.7003)

    pr_out = await geo.geocode(settings, "Preston (PR1)")
    assert pr_out["precision"] == "outcode" and pr_out["matched_code"] == "PR1"
    assert pr_out["admin_district"] == "Preston"
    assert (round(pr_out["lat"], 3), round(pr_out["lon"], 3)) == (53.757, -2.702)

    bolton = await geo.geocode(settings, "Bolton, Greater Manchester")
    assert bolton["precision"] == "place"
    assert bolton["admin_district"] == "Bolton" and bolton["region"] == "North West"
    assert (round(bolton["lat"], 3), round(bolton["lon"], 3)) == (53.578, -2.431)

    by_bowland = await geo.geocode(settings, "Bolton-by-Bowland")
    assert by_bowland["precision"] == "place"
    assert by_bowland["admin_district"] == "Ribble Valley"
    assert by_bowland["admin_county"] == "Lancashire"

    bootle = await geo.geocode(settings, "Bootle, Merseyside")
    assert bootle["admin_district"] == "Sefton" and bootle["admin_county"] == "Merseyside"
    assert (round(bootle["lat"], 3), round(bootle["lon"], 3)) == (53.455, -2.991)

    fy = await geo.geocode(settings, "FY2 9JF")
    assert fy["precision"] == "postcode" and fy["matched_code"] == "FY2 9JF"
    assert fy["admin_district"] == "Blackpool"


@pytest.mark.asyncio
async def test_region_and_ambiguous_place_stay_unresolved(tmp_path: Path, fake_postcodes) -> None:
    settings = await _settings(tmp_path)
    commands = ("North West", "North West England, UK", "Fylde Coast", "Remote", "Preston, Lancashire, PR0")
    for place in commands:
        assert await geo.geocode(settings, place) is None
    # Even if the upstream returns a fuzzy place, only an exact settlement matches.
    calls_before = len(fake_postcodes.calls)
    assert await geo.geocode(settings, "Fylde Coast") is None
    assert len(fake_postcodes.calls) > calls_before


@pytest.mark.asyncio
async def test_legacy_wrong_place_cache_is_regeocoded_but_exact_postcode_reused(
    tmp_path: Path, fake_postcodes,
) -> None:
    settings = await _settings(tmp_path)
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await conn.execute(
        "CREATE TABLE locations (place TEXT PRIMARY KEY, lat REAL, lon REAL, "
        "resolved_name TEXT, fetched_at TEXT, admin_district TEXT, admin_county TEXT, "
        "region TEXT, country TEXT, precision TEXT, matched_code TEXT)"
    )
    # Old untyped cache wrongly stored Bolton in Scotland and Preston in Scotland.
    await conn.execute(
        "INSERT INTO locations (place, lat, lon, resolved_name, fetched_at) "
        "VALUES ('bolton, greater manchester', 55.9205, -2.7909, 'Bolton', 'old')"
    )
    await conn.execute(
        "INSERT INTO locations (place, lat, lon, resolved_name, fetched_at) "
        "VALUES ('preston, lancashire', 55.9571, -2.9770, 'Preston', 'old')"
    )
    # Exact-postcode legacy row is safe and should remain cached (no HTTP call).
    await conn.execute(
        "INSERT INTO locations (place, lat, lon, resolved_name, fetched_at) "
        "VALUES ('fy2 9jf', 53.850923, -3.048292, 'Blackpool', 'old')"
    )
    await conn.commit()

    bolton = await geo.geocode(settings, "Bolton, Greater Manchester", conn)
    assert round(bolton["lat"], 3) == 53.578
    assert bolton["admin_district"] == "Bolton"
    preston = await geo.geocode(settings, "Preston, Lancashire", conn)
    assert round(preston["lat"], 3) == 53.761
    assert preston["admin_district"] == "Preston"

    calls_before = len(fake_postcodes.calls)
    cached = await geo.geocode(settings, "FY2 9JF", conn)
    assert cached["lat"] == 53.850923
    assert cached["precision"] == "postcode"
    assert len(fake_postcodes.calls) == calls_before

    cur = await conn.execute("SELECT precision FROM locations WHERE place='bolton, greater manchester'")
    row = await cur.fetchone()
    assert row["precision"] == "place"
    await conn.close()


def test_straight_line_and_journey_estimate_are_separate_fields() -> None:
    ev = geo.evaluate_location(
        work_mode="on_site",
        job_lat=53.757027, job_lon=-2.700301,
        job_location="Preston PR1 3AS",
        home_lat=53.850923, home_lon=-3.048292, home_location="Blackpool FY2 9JF",
        max_commute_miles=50, willing_to_relocate=False,
        daily_commute_miles=25, occasional_commute_miles=50,
        geocode_precision="postcode",
    )
    assert ev["distance_type"] == "straight_line"
    assert ev["straight_line_miles"] == ev["distance_miles"]
    assert ev["estimated_journey_miles"] == round(ev["straight_line_miles"] * 1.27, 1)
    assert ev["journey_distance_type"] == "road_estimate_from_straight_line"
    assert ev["distance_precision"] == "postcode"


def test_region_estimate_is_not_treated_as_verified_local_address() -> None:
    ev = geo.evaluate_location(
        work_mode="on_site", job_lat=None, job_lon=None, job_location="North West",
        home_lat=53.850923, home_lon=-3.048292, home_location="Blackpool FY2 9JF",
        max_commute_miles=50, willing_to_relocate=False,
        daily_commute_miles=25, occasional_commute_miles=50,
    )
    assert ev["distance_type"] == "region_estimate"
    assert ev["straight_line_miles"] is None
    assert ev["location_status"] == "unknown"
    assert "region" in ev["reason"].lower()
    assert ev["distance_precision"] == "region"


def _reed_page_html(cards: list[tuple[int, str]]) -> str:
    arts = []
    for sid, company in cards:
        arts.append(
            f'<article data-qa="job-card">'
            f'<a data-qa="job-card-title" data-id="job{sid}" '
            f'href="/jobs/role-{sid}/{sid}">Role {sid}</a>'
            f'<span data-qa="job-posted-by">Posted by {company}</span>'
            f'<span data-qa="job-metadata-location">Preston</span>'
            f'</article>'
        )
    return "<html><body>" + "".join(arts) + "</body></html>"


class _ReedResp:
    def __init__(self, status: int, text: str):
        self.status_code = status
        self.text = text


class _ReedClient:
    def __init__(self, pages: dict[int, _ReedResp]):
        self.pages = pages
        self.calls: list[str] = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url: str):
        self.calls.append(url)
        page = 1
        m = re.search(r"pageno=(\d+)", url)
        if m:
            page = int(m.group(1))
        return self.pages.get(page, _ReedResp(404, "not found"))


def _reed_query(limit: int = 25):
    from work_researcher.providers.base import SearchQuery
    return SearchQuery({"query": "Data Engineer", "location": "Preston", "limit_per_source": limit})


@pytest.mark.asyncio
async def test_reed_continues_past_25_agencies_to_direct_employer(monkeypatch) -> None:
    from work_researcher.providers import reed

    page1 = [(900000 + i, "Hays Recruitment") for i in range(25)]
    client = _ReedClient({
        1: _ReedResp(200, _reed_page_html(page1)),
        2: _ReedResp(200, _reed_page_html([(900101, "Northwind Energy Ltd")])),
    })
    monkeypatch.setattr(reed, "html_client", client)
    cards, meta = await reed.fetch_with_meta(_reed_query(), {})
    assert cards[0].source_job_id == "900101"
    assert cards[0].company == "Northwind Energy Ltd"
    assert len(cards) <= 25
    assert meta["stop_reason"] == "exhausted"
    assert meta["pages_fetched"] == 2
    assert meta["agency_filtered"] == 25
    assert meta["direct_candidates"] == 1
    assert len(client.calls) == 2
    assert "pageno=2" in client.calls[1]


@pytest.mark.asyncio
async def test_reed_stops_on_repeated_page_and_reports_reason(monkeypatch) -> None:
    from work_researcher.providers import reed

    page1 = [(910000 + i, "Hays Recruitment") for i in range(25)]
    html = _reed_page_html(page1)
    client = _ReedClient({
        1: _ReedResp(200, html),
        2: _ReedResp(200, html),
        3: _ReedResp(200, _reed_page_html([(910101, "Direct Employer Ltd")])),
    })
    monkeypatch.setattr(reed, "html_client", client)
    cards, meta = await reed.fetch_with_meta(_reed_query(), {})
    assert meta["stop_reason"] == "repeated_page"
    assert meta["pages_fetched"] == 2
    assert len(client.calls) == 2  # never loops through page 3 after repeated page
    assert cards and all(c.source_job_id != "910101" for c in cards)


@pytest.mark.asyncio
async def test_reed_stops_at_direct_target_limit_and_http_error_is_partial(monkeypatch) -> None:
    from work_researcher.providers import reed

    mixed = [(920000 + i, "Direct Employer Ltd" if i < 5 else "Hays Recruitment") for i in range(25)]
    client = _ReedClient({1: _ReedResp(200, _reed_page_html(mixed))})
    monkeypatch.setattr(reed, "html_client", client)
    cards, meta = await reed.fetch_with_meta(_reed_query(), {})
    assert meta["stop_reason"] == "limit"
    assert meta["limit_kind"] == "direct_target"
    assert meta["pages_fetched"] == 1
    assert len(cards) == 25 and cards[0].source_job_id == "920000"

    page1 = [(930000 + i, "Hays Recruitment") for i in range(25)]
    client2 = _ReedClient({
        1: _ReedResp(200, _reed_page_html(page1)),
        2: _ReedResp(503, "service unavailable"),
    })
    monkeypatch.setattr(reed, "html_client", client2)
    cards2, meta2 = await reed.fetch_with_meta(_reed_query(), {})
    assert len(cards2) == 25
    assert meta2["stop_reason"] == "http_error" and meta2["partial"] is True


def test_seller_distinguishes_central_public_recruitment_from_commercial_agency() -> None:
    from work_researcher import seller

    for company, desc in (
        ("Civil Service Resourcing",
         "The Cabinet Office is recruiting directly for this Civil Service role. This is a direct employer."),
        ("NHS England Recruitment Team",
         "Join NHS England in a public-sector team. We are an equal opportunity employer."),
        ("Manchester City Council Resourcing",
         "Manchester City Council is recruiting a permanent analyst."),
        ("Greater Manchester Police Recruitment",
         "Greater Manchester Police is hiring directly. Equal opportunities employer."),
        ("Government Recruitment Service",
         "DWP is recruiting directly for this Civil Service role. This is a direct employer."),
    ):
        pb, reason, conf = seller.classify_detailed(company, desc, None, "https://www.reed.co.uk/jobs/x/1")
        assert pb == "employer" and conf == "confirmed", (company, pb, reason)

    for company, desc, recruiter in (
        ("Hays Recruitment", "Our client is seeking a Data Engineer.", None),
        ("NHS Recruitment Agency", "Recruitment agency acting on behalf of a client.", None),
        ("NHS Trust", "Join our team.", "Hays Recruitment"),
        ("Civil Service Resourcing", "Our client is seeking a Data Engineer.", None),
    ):
        pb, _reason, conf = seller.classify_detailed(company, desc, recruiter, "https://www.reed.co.uk/jobs/x/1")
        assert pb == "agency" and conf == "confirmed", (company, pb)

    # Direct employers often say "working with an analyst/team" — ordinary
    # collaboration wording must not be mistaken for an agency client phrase.
    pb, reason, conf = seller.classify_detailed(
        "Plus Dane Housing",
        "You will work with an analyst to get a dataset ready for a dashboard.",
        None, "https://www.jobs.service.gov.uk/jobs/6b256367744afa7d0dfb30f5",
    )
    assert pb != "agency", reason
    pb2, _, _ = seller.classify_detailed(
        "Mystery Ltd", "We are working with a leading fintech client.", None,
        "https://www.reed.co.uk/jobs/x/1",
    )
    assert pb2 == "agency"


def test_totaljobs_resolver_preserves_filters_on_next_page() -> None:
    from urllib.parse import parse_qs, urlsplit
    from work_researcher.browser import resolve_totaljobs_search_url

    raw = (
        "https://www.totaljobs.com/jobs/data-engineer/in-blackpool"
        "?action=facet_selected%3Bage%3Bage_7&postedWithin=age_7&siteId=4&page=2&radius=25"
    )
    resolved = resolve_totaljobs_search_url(raw)
    parts = urlsplit(resolved)
    q = parse_qs(parts.query)
    assert parts.path == "/jobs/data-engineer/in-blackpool"
    assert q["postedWithin"] == ["age_7"]
    assert q["action"] == ["facet_selected;age;age_7"]
    assert q["siteId"] == ["4"] and q["page"] == ["2"]
    assert "radius" not in q

    legacy = resolve_totaljobs_search_url(
        "https://www.totaljobs.com/jobs/data-engineer-in-blackpool"
        "?postedWithin=age_14&radius=25&siteId=4&page=2"
    )
    lparts = urlsplit(legacy)
    lq = parse_qs(lparts.query)
    assert lparts.path == "/jobs/data-engineer/in-blackpool"
    assert lq["postedWithin"] == ["age_14"] and "radius" not in lq
    assert lq["page"] == ["2"] and lq["siteId"] == ["4"]


@pytest.mark.asyncio
async def test_run_search_propagates_reed_stop_metadata(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from work_researcher import providers as providers_mod
    from work_researcher.domain import JobCard

    settings = await _settings(tmp_path)

    class FakeReed:
        async def fetch_with_meta(self, query, cfg):
            return [JobCard(
                source="reed", source_job_id="77", url="https://www.reed.co.uk/jobs/x/77",
                title="Data Engineer", company="Direct Employer Ltd",
            )], {
                "stop_reason": "exhausted", "stop_detail": "Reed result pages exhausted",
                "pages_fetched": 2, "agency_filtered": 25, "partial": False,
            }

    monkeypatch.setattr(providers_mod, "provider_modules", lambda _s: {"reed": FakeReed()})
    cards, reports = await providers_mod.run_search(
        settings, {"query": "Data Engineer", "location": "Preston", "sources": ["reed"]},
    )
    assert len(cards["reed"]) == 1
    rep = next(r for r in reports if r.provider == "reed")
    assert rep.status == "ok" and rep.stop_reason == "exhausted"
    assert rep.pages_fetched == 2 and rep.agency_filtered == 25


@pytest.mark.asyncio
async def test_indeed_extract_cards_excludes_nav_and_messages(tmp_path: Path) -> None:
    from work_researcher.browser import BrowserSession

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[general]\n"
        f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        "[browser]\nchannel = \"msedge\"\ndefault_timeout_ms = 8000\n"
        "[browser.pacing]\nnavigation_delay_min_s = 0\nnavigation_delay_max_s = 0\n"
        "click_delay_min_s = 0\nclick_delay_max_s = 0\nburst_cooldown_min_s = 0\n"
        "burst_cooldown_max_s = 0\n",
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    sess = BrowserSession(settings)
    try:
        page = await sess.ensure(headless=True)
        await page.set_content("""<!doctype html><html><body><main>
          <article class="job_seen_beacon">
            <a id="real1" href="https://uk.indeed.com/viewjob?jk=abc1111">Graduate Geologist</a>
            <span data-testid="company-name">North Geo Ltd</span>
            <span data-testid="text-location">Blackpool</span>
          </article>
          <article class="job_seen_beacon">
            <a id="real2" href="https://uk.indeed.com/rc/clk?jk=abc2222&fccid=xyz">Data Engineer</a>
            <span data-testid="company-name">Data Co Ltd</span>
            <span data-testid="text-location">Preston</span>
          </article>
          <article class="job_seen_beacon">
            <a id="message" href="https://uk.indeed.com/messages?jk=abc1111">Message from employer</a>
            <span data-testid="company-name">Indeed</span>
          </article>
          <article class="job_seen_beacon">
            <a id="alert" href="https://uk.indeed.com/job-alerts?jk=abc3333">Save this job alert</a>
            <span data-testid="company-name">Indeed</span>
          </article>
          <a id="nav" href="https://uk.indeed.com/jobs?q=geologist&l=Blackpool">Jobs in Blackpool</a>
        </main></body></html>""")
        out = await sess.extract_cards(limit=25, offset=0)
        titles = {c["title"] for c in out["cards"]}
        assert titles == {"Graduate Geologist", "Data Engineer"}
        assert {c["source_job_id"] for c in out["cards"]} == {"abc1111", "abc2222"}
    finally:
        await sess.close()


@pytest.mark.asyncio
async def test_extract_cards_reports_network_error_not_empty_on_chrome_error(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from work_researcher.browser import BrowserSession

    settings = await _settings(tmp_path)
    sess = BrowserSession(settings)
    sess._active = lambda: SimpleNamespace(url="chrome-error://chromewebdata/")
    out = await sess.extract_cards(limit=25, offset=0)
    assert out["ok"] is False and out["status"] == "error"
    assert out["code"] == "network_error" and out["cards"] == []
    assert "not blocked/empty" in out["error"].lower()


@pytest.mark.asyncio
async def test_stale_network_cookie_cleanup_only_touches_ak_bmsc(tmp_path: Path) -> None:
    from work_researcher.browser import BrowserSession

    settings = await _settings(tmp_path)
    sess = BrowserSession(settings)
    calls: list[tuple] = []

    class FakeContext:
        async def cookies(self, urls):
            return [
                {"name": "ak_bmsc", "domain": ".totaljobs.com"},
                {"name": "AuthCA", "domain": "www.totaljobs.com"},
                {"name": "AnonymousUser", "domain": "www.totaljobs.com"},
            ]

        async def clear_cookies(self, *, name=None, domain=None, path=None):
            calls.append((name, domain, path))

    sess._context = FakeContext()
    cleared = await sess._clear_stale_akamai_cookie(
        "https://www.totaljobs.com/jobs/data-engineer/in-blackpool?page=2"
    )
    assert cleared == [".totaljobs.com"]
    assert calls == [("ak_bmsc", ".totaljobs.com", None)]
    assert all(name != "AuthCA" and name != "AnonymousUser" for name, _d, _p in calls)



