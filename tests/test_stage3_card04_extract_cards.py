"""Stage 3 card 04: browser_extract_cards for job listing pages."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_ats import start_mock_ats  # noqa: E402

from work_researcher.config import load_settings  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

MAX_6KB = 6144


def _settings(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[general]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp_path / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Test Candidate"\nhome_location = "Blackpool"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.cv_dir.mkdir(parents=True, exist_ok=True)
    return s


def _payload(res):
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    return json.loads(raw) if isinstance(raw, str) else raw


async def _call(mcp, name: str, args: dict) -> tuple[dict, int]:
    res = await mcp.call_tool(name, args)
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    return json.loads(raw), len(raw.encode("utf-8"))


def _card(cards: list[dict], company: str | None = None, title: str | None = None) -> dict:
    for c in cards:
        if company is not None and c.get("company") != company:
            continue
        if title is not None and c.get("title") != title:
            continue
        return c
    raise AssertionError(f"card not found company={company!r} title={title!r}: {cards}")


@pytest.fixture
async def env(tmp_path: Path):
    srv = start_mock_ats()
    s = _settings(tmp_path)
    mcp, _ = create_server(s)
    yield s, mcp, srv
    try:
        await _call(mcp, "browser_close", {})
    finally:
        srv.close()


def _assert_bounded(payload: dict, raw_bytes: int) -> None:
    assert raw_bytes <= MAX_6KB, (raw_bytes, payload.get("returned"))
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(compact) <= MAX_6KB, len(compact)


async def test_extract_cards_dedup_metadata_shadow_pagination_and_filters(env) -> None:
    _s, mcp, srv = env
    await _call(mcp, "browser_open", {"url": srv.base_url + "/job-board"})
    data, raw = await _call(mcp, "browser_extract_cards", {})
    _assert_bounded(data, raw)
    assert data["ok"] is True and data["url"] == srv.base_url + "/job-board"
    assert data["total_unfiltered"] == data["total"] == data["returned"] == 6
    assert data["limit"] == 25 and data["offset"] == 0
    assert data["has_more"] is False and data["next_offset"] is None
    assert data["truncated_by_budget"] is False
    cards = data["cards"]
    assert len(cards) == 6

    # Card 1: explicit metadata, canonical absolute href (utm removed), GBP/year.
    c1 = _card(cards, company="Rock Labs Ltd")
    assert c1["title"] == "Graduate Geologist"
    assert c1["location"] == "Blackpool"
    assert c1["href"] == "https://uk.indeed.com/viewjob?jk=1111222233334444"
    assert "ground investigation" in c1["snippet"].lower()
    assert c1["posted_at"] == "2026-12-20"
    assert c1["salary"] == {"raw": "£34,000 per year", "currency": "GBP", "period": "year"}
    assert c1["source_job_id"] == "CARD-1001" and c1["requisition_id"] is None
    assert c1["work_mode"] == "hybrid" and c1["contract_type"] == "permanent"
    assert c1["source"] == "indeed" and c1["frame"] == 0 and "shadow_path" not in c1

    # Card 2: explicit job/requisition IDs, salary range, onsite/contract.
    c2 = _card(cards, company="Field Geo Ltd")
    assert c2["title"] == "Field Geologist" and c2["location"] == "Lancaster"
    assert c2["href"] == "https://www.reed.co.uk/jobs/field-geologist/57712345"
    assert c2["salary"]["currency"] == "GBP" and c2["salary"]["period"] == "year"
    assert "36,500" in c2["salary"]["raw"] and "40,000" in c2["salary"]["raw"]
    assert c2["source_job_id"] == "JOB-778" and c2["requisition_id"] == "REQ-778"
    assert c2["work_mode"] == "onsite" and c2["contract_type"] == "contract"
    assert c2["source"] == "reed" and c2["posted_at"] == "2 days ago"

    # Card 3: genuinely missing optional metadata stays null (never invented).
    c3 = _card(cards, title="Offshore Survey Geologist")
    assert c3["company"] is None and c3["location"] is None and c3["salary"] is None
    assert c3["posted_at"] is None and c3["source_job_id"] is None
    assert c3["requisition_id"] is None and c3["contract_type"] is None
    assert c3["work_mode"] == "offshore" and c3["source"] == "example.test"
    assert c3["href"] == "https://example.test/jobs/778899"

    # Similar titles with distinct companies/links/IDs are NOT merged; exact
    # canonical-link and strong-ID repeats were deduplicated above.
    north = _card(cards, company="North Geo Ltd")
    south = _card(cards, company="South Geo Ltd")
    assert north["title"] == south["title"] == "Graduate Geologist"
    assert north["href"].endswith("/jobs/graduate-geologist/1003")
    assert south["href"].endswith("/jobs/graduate-geologist/1004")
    assert north["source_job_id"] == "CARD-1003" and south["source_job_id"] == "CARD-1004"
    assert sum(1 for c in cards if c["company"] == "Rock Labs Ltd") == 1

    # Card inside an open shadowRoot container, with shadow provenance.
    c_shadow = _card(cards, company="Shadow Geo Ltd")
    assert c_shadow["title"] == "Geotechnical Engineer"
    assert c_shadow["href"] == "https://www.cv-library.co.uk/job/225925283/geotechnical-engineer"
    assert c_shadow["location"] == "Preston"
    assert c_shadow["salary"]["currency"] == "GBP" and c_shadow["salary"]["period"] == "year"
    assert c_shadow["source_job_id"] == "SHADOW-2001"
    assert c_shadow["work_mode"] == "remote" and c_shadow["contract_type"] == "permanent"
    assert c_shadow["source"] == "cv-library"
    assert c_shadow["shadow_path"] and "jobs-shadow" in c_shadow["shadow_path"][0]

    # Next-page link inside a shadow root is detected and actionable.
    pag = data["pagination"]
    assert pag["found"] is True and pag["type"] == "link"
    assert pag["next_url"] == srv.base_url + "/job-board?page=2"
    assert pag["next_text"] == "Next" and pag["disabled"] is False
    assert isinstance(pag["ref"], int) and pag["selector"]
    assert pag["shadow_path"] and "pagination-shadow" in pag["shadow_path"][0]
    assert pag["frame"] == 0

    # keyword_filter narrows after dedup; metadata totals stay explicit.
    kw, kw_raw = await _call(mcp, "browser_extract_cards", {"keyword_filter": "geotechnical"})
    _assert_bounded(kw, kw_raw)
    assert kw["total_unfiltered"] == 6 and kw["total"] == 1
    assert [c["company"] for c in kw["cards"]] == ["Shadow Geo Ltd"]
    none, none_raw = await _call(mcp, "browser_extract_cards", {"keyword_filter": "zz-no-match"})
    _assert_bounded(none, none_raw)
    assert none["total"] == 0 and none["cards"] == [] and none["warnings"]

    # limit/offset continuation preserves ordering and reports metadata.
    page2, _ = await _call(mcp, "browser_extract_cards", {"limit": 2, "offset": 2})
    assert page2["limit"] == 2 and page2["offset"] == 2
    assert page2["returned"] == 2 and len(page2["cards"]) == 2
    assert page2["has_more"] is True and page2["next_offset"] == 4
    assert [c["href"] for c in page2["cards"]] == [c["href"] for c in cards[2:4]]

    # Shadow pagination ref is clickable through browser_click.
    clicked, _ = await _call(mcp, "browser_click", {"n": pag["ref"]})
    assert clicked.get("error") is None
    assert clicked.get("url", "").endswith("/job-board?page=2")

    # Tool registration/schema.
    tools = await mcp.list_tools()
    tool = next(t for t in tools if t.name == "browser_extract_cards")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    for key in ("limit", "offset", "keyword_filter"):
        assert key in schema["properties"]
    desc = (tool.description or "").lower()
    assert "job" in desc and "shadow" in desc and "salary" in desc and "pagination" in desc


async def test_extract_cards_complex_pagination_byte_cap_and_limit(env) -> None:
    _s, mcp, srv = env
    await _call(mcp, "browser_open", {"url": srv.base_url + "/complex-jobs"})

    first, first_raw = await _call(mcp, "browser_extract_cards", {})
    _assert_bounded(first, first_raw)
    assert first["total_unfiltered"] == first["total"] == 30
    assert first["limit"] == 25 and first["offset"] == 0
    assert 1 <= first["returned"] <= 25
    assert first["has_more"] is True
    assert first["next_offset"] == first["returned"]
    assert first["truncated_by_budget"] is True

    all_cards: list[dict] = []
    offset = 0
    pages = 0
    while offset is not None:
        page, page_raw = await _call(mcp, "browser_extract_cards", {
            "limit": 25, "offset": offset,
        })
        _assert_bounded(page, page_raw)
        pages += 1
        assert page["offset"] == offset and page["limit"] == 25
        assert page["returned"] == len(page["cards"]) <= 25
        assert page["total"] == 30
        all_cards.extend(page["cards"])
        if not page["has_more"]:
            break
        offset = page["next_offset"]
        assert pages < 20
    ids = [c["source_job_id"] for c in all_cards]
    assert len(ids) == len(set(ids)) == 30
    assert set(ids) == {f"CX-{i:03d}" for i in range(30)}
    assert pages >= 2
    for c in all_cards:
        assert len(c["snippet"]) <= 220
        assert c["salary"]["currency"] == "GBP" and c["salary"]["period"] == "year"
        assert c["work_mode"] in ("remote", "hybrid")
        assert c["contract_type"] == "permanent"
        assert c["source"] == "example.test"

    # Explicit small limit is obeyed and still covers every card via continuation.
    seen: list[str] = []
    offset = 0
    pages = 0
    while offset is not None:
        page, page_raw = await _call(mcp, "browser_extract_cards", {
            "limit": 3, "offset": offset,
        })
        _assert_bounded(page, page_raw)
        pages += 1
        assert page["limit"] == 3 and page["returned"] == len(page["cards"]) <= 3
        seen.extend(c["source_job_id"] for c in page["cards"])
        offset = page["next_offset"] if page["has_more"] else None
        assert pages < 40
    assert len(seen) == len(set(seen)) == 30 and set(seen) == {f"CX-{i:03d}" for i in range(30)}

    # Out-of-range offset is honest and empty.
    empty, empty_raw = await _call(mcp, "browser_extract_cards", {"offset": 999})
    _assert_bounded(empty, empty_raw)
    assert empty["cards"] == [] and empty["has_more"] is False
