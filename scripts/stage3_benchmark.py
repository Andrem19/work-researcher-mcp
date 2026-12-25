"""Reproducible Stage 3 mock-ATS before/after workflow benchmark.

Run baseline v0.5.2 code:
  .venv/Scripts/python.exe scripts/stage3_benchmark.py \
      --src <baseline-src> --mode baseline --output data/stage3/benchmark_baseline.json
Run Stage 3 code:
  .venv/Scripts/python.exe scripts/stage3_benchmark.py \
      --src src --mode optimized --output data/stage3/benchmark_stage3.json

Both modes use the same local mock ATS fixtures and the same seeded local SQLite
dataset. `mode=baseline` uses the legacy v0.5.2 tool workflow (full snapshots +
ad-hoc browser_eval probes); `mode=optimized` uses compact defaults,
browser_extract_cards and browser_inspect_form.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _payload_and_bytes(res) -> tuple[dict, int]:
    raw = res.content[0].text if hasattr(res, "content") else res
    if isinstance(raw, (tuple, list)):
        raw = raw[0]
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    data = json.loads(raw) if isinstance(raw, str) else raw
    return data, len(raw.encode("utf-8"))


def _config_text(tmp: Path) -> str:
    return (
        f'[general]\ndata_dir = "{(tmp / "data").as_posix()}"\n'
        f'cv_dir = "{(tmp / "cvs").as_posix()}"\n'
        '[applicant]\nfull_name = "Benchmark Candidate"\nhome_location = "Blackpool"\n'
        'home_postcode = "FY2 9JF"\ndaily_commute_miles = 25\noccasional_commute_miles = 50\n'
        '[search]\ndefault_location = "UK"\n'
        '[browser]\nheadless = true\nchannel = "msedge"\ndefault_timeout_ms = 8000\n'
    )


def _js_job_cards_light() -> str:
    return r"""() => Array.from(document.querySelectorAll('.job-card')).slice(0, 20).map(c => ({
      title: ((c.querySelector('a') || {}).innerText || '').trim(),
      company: ((c.querySelector('.company') || {}).innerText || '').trim(),
      location: ((c.querySelector('.location') || {}).innerText || '').trim(),
      href: ((c.querySelector('a') || {}).href) || null,
      salary: ((c.querySelector('.salary') || {}).innerText || '').trim(),
      posted: ((c.querySelector('.posted') || {}).innerText || '').trim()
    }))"""


def _js_pagination() -> str:
    return r"""() => {
      const all = [];
      const walk = (r) => {
        all.push(...Array.from(r.querySelectorAll('a[rel="next"], a')));
        r.querySelectorAll('*').forEach(e => { if (e.shadowRoot) walk(e.shadowRoot); });
      };
      walk(document);
      const a = all.find(x => x.matches('a[rel="next"]'));
      return {next_url: a ? a.href : null, next_text: a ? a.innerText.trim() : null};
    }"""


def _js_job_cards_shadow() -> str:
    return r"""() => {
      const host = document.querySelector('jobs-shadow');
      if (!host || !host.shadowRoot) return [];
      return Array.from(host.shadowRoot.querySelectorAll('.job-card')).map(c => ({
        title: ((c.querySelector('a') || {}).innerText || '').trim(),
        company: ((c.querySelector('.company') || {}).innerText || '').trim(),
        location: ((c.querySelector('.location') || {}).innerText || '').trim(),
        href: ((c.querySelector('a') || {}).href) || null,
        salary: ((c.querySelector('.salary') || {}).innerText || '').trim(),
        posted: ((c.querySelector('.posted') || {}).innerText || '').trim()
      }));
    }"""


def _js_shadow_fields() -> str:
    return r"""() => {
      const out = [];
      const walk = (root) => {
        root.querySelectorAll('input, select, textarea, button').forEach(e => out.push({
          name: e.getAttribute('name') || null, label: e.getAttribute('aria-label') || null,
          type: e.getAttribute('type') || e.tagName.toLowerCase(), required: !!e.required
        }));
        root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) walk(e.shadowRoot); });
      };
      walk(document);
      return out;
    }"""


def _js_options() -> str:
    return r"""() => {
      const out = [];
      document.querySelectorAll('select').forEach(s => out.push({
        name: s.name, options: Array.from(s.options).map(o => ({
          label: o.text.trim(), value: o.value, disabled: o.disabled, selected: o.selected
        }))
      }));
      const c = document.querySelector('[role="combobox"]');
      if (c && c.getAttribute('aria-controls')) {
        const list = document.getElementById(c.getAttribute('aria-controls'));
        if (list) out.push({name: c.id, options: Array.from(list.querySelectorAll('[role="option"]')).map(o => ({
          label: o.textContent.trim(), value: o.getAttribute('data-value'),
          disabled: o.getAttribute('aria-disabled') === 'true',
          selected: o.getAttribute('aria-selected') === 'true'
        }))});
      }
      return out;
    }"""


def _js_errors() -> str:
    return r"""() => Array.from(document.querySelectorAll('[role="alert"], .error')).map(e => e.innerText.trim()).filter(Boolean)"""


async def run(mode: str, src: str) -> dict:
    src_path = str(Path(src).resolve())
    sys.path.insert(0, src_path)
    sys.path.insert(0, str(ROOT / "tests"))
    from mock_ats import start_mock_ats  # noqa: PLC0415

    from work_researcher import dedup, persistence as db  # noqa: PLC0415
    from work_researcher.config import load_settings  # noqa: PLC0415
    from work_researcher.domain import JobCard, SearchParams  # noqa: PLC0415
    from work_researcher.server import create_server  # noqa: PLC0415
    from work_researcher import __version__  # noqa: PLC0415

    tmp = Path(tempfile.mkdtemp(prefix=f"wr_stage3_{mode}_"))
    cfg = tmp / "config.toml"
    cfg.write_text(_config_text(tmp), encoding="utf-8")
    settings = load_settings(cfg)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.cv_dir.mkdir(parents=True, exist_ok=True)
    cv_name = "Benchmark_Candidate_CV.docx"
    (settings.cv_dir / cv_name).write_bytes(b"PK\x03\x04 benchmark synthetic docx " * 30)

    cards = []
    for i in range(24):
        cards.append(JobCard(
            source="reed" if i % 2 == 0 else "adzuna",
            source_job_id=f"BENCH-{i:03d}",
            url=f"https://www.reed.co.uk/jobs/benchmark-geologist/{700000 + i}",
            title=f"Benchmark Graduate Geologist {i}",
            company=f"Benchmark Employer {i} Ltd",
            location_text="Blackpool",
            salary_raw="£36,000 per year",
            salary_min=36000, salary_max=36000, salary_period="year",
            description=(
                "Ground investigation and borehole logging role. Essential requirements: "
                "BSc Geology, full UK driving licence. Ground investigation, trial pits and "
                "factual reporting. Salary £36,000 per year. " + ("Detailed duties. " * 30)
            ),
            extra={"posted_by": "employer", "salary_source": "employer",
                   "requirements_status": "match"},
        ))
    async with db.connect(settings.db_path) as conn:
        decs, rmap, _ = dedup.resolution_map_detailed(cards, [])
        hm = await db.upsert_jobs(conn, cards, rmap, decisions=decs)
        job_ids = [hm[d["card_hash"]][0] for d in decs]
        sid = "sch_stage3_benchmark"
        await db.create_search(
            conn, sid, SearchParams(query="Geologist", location="UK"),
            {"providers": {}, "coverage": []},
        )
        await db.add_search_results(conn, sid, [
            (jid, 88.0 - rank * 0.4, rank, rank <= 10, "new" if rank <= 10 else "seen_before")
            for rank, jid in enumerate(job_ids, 1)
        ])
        await db.upsert_cv(conn, {
            "id": "cv_bench", "filename": cv_name,
            "path": str(settings.cv_dir / cv_name),
            "full_text": (
                "BSc Geology. Full UK driving licence. Ground investigation, borehole logging, "
                "trial pits and factual reporting experience in the UK."
            ),
            "tags": "['engineering_geology']", "doc_type": "cv", "purpose": "engineering_geology",
        })
        await conn.commit()

    srv = start_mock_ats()
    mcp, _ = create_server(settings)
    metrics: dict = {
        "mode": mode,
        "package_version": __version__,
        "src": src_path,
        "total_bytes": 0,
        "total_tool_calls": 0,
        "browser_calls": 0,
        "browser_eval_calls": 0,
        "pagination_calls": 0,
        "truncations": 0,
        "by_tool": {},
        "steps": [],
    }

    async def call(name: str, args: dict) -> dict:
        res = await mcp.call_tool(name, args)
        data, size = _payload_and_bytes(res)
        metrics["total_bytes"] += size
        metrics["total_tool_calls"] += 1
        if name.startswith("browser_"):
            metrics["browser_calls"] += 1
        if name == "browser_eval":
            metrics["browser_eval_calls"] += 1
        if args.get("cursor"):
            metrics["pagination_calls"] += 1
        if isinstance(data, dict) and (data.get("truncated") or data.get("truncated_by_budget")):
            metrics["truncations"] += 1
        slot = metrics["by_tool"].setdefault(name, {"calls": 0, "bytes": 0})
        slot["calls"] += 1
        slot["bytes"] += size
        metrics["steps"].append({"tool": name, "bytes": size})
        if isinstance(data, dict) and data.get("error") and "error" not in name:
            # Legitimate tool errors (e.g. element refs) are still measured, but
            # the benchmark workflow itself must complete.
            metrics["steps"][-1]["error"] = str(data["error"])[:160]
        return data

    try:
        # 1. Large form open (baseline full snapshot vs compact default).
        await call("browser_open", {"url": srv.base_url + "/large"})

        # 2. Job listing extraction on the mock job board.
        await call("browser_open", {"url": srv.base_url + "/job-board"})
        if mode == "baseline":
            await call("browser_eval", {"js": _js_job_cards_light()})
            await call("browser_eval", {"js": _js_pagination()})
            await call("browser_eval", {"js": _js_job_cards_shadow()})
        else:
            await call("browser_extract_cards", {"limit": 25})

        # 3. Light + nested Shadow DOM form inspection.
        await call("browser_open", {"url": srv.base_url + "/shadow-form"})
        if mode == "baseline":
            await call("browser_form", {})
            await call("browser_eval", {"js": _js_shadow_fields()})
            await call("browser_eval", {"js": _js_options()})
            await call("browser_eval", {"js": _js_errors()})
        else:
            await call("browser_inspect_form", {"limit": 60})

        # 4. Simple application form: set two fields, upload CV, click submit.
        simplified = await call("browser_open", {"url": srv.base_url + "/simple"})
        if mode == "baseline":
            elements = simplified.get("elements") or []
            def ref_for(etype: str | None = None, name: str | None = None) -> int:
                for e in elements:
                    if etype and e.get("tag") != etype:
                        continue
                    if name and e.get("name") != name:
                        continue
                    return int(e["n"])
                raise AssertionError(f"ref not found: {etype} {name}")
            name_ref = ref_for("input", "Full name")
            email_ref = ref_for("input", "Email")
            file_ref = ref_for("input", "CV file")
            submit_ref = None
            for e in elements:
                if e.get("tag") == "button" and "Submit" in (e.get("name") or ""):
                    submit_ref = int(e["n"])
                    break
            assert submit_ref is not None
        else:
            inspected = await call("browser_inspect_form", {"limit": 30})
            controls = inspected.get("controls") or []
            def control_ref(name: str, kind: str | None = None) -> int:
                for c in controls:
                    if c.get("name") == name and (kind is None or c.get("kind") == kind):
                        return int(c["ref"])
                raise AssertionError(f"control ref not found: {name} {kind}")
            name_ref = control_ref("full_name")
            email_ref = control_ref("email")
            file_ref = control_ref("cv_file", "file")
            submit_ref = None
            for c in controls:
                if c.get("purpose") == "submit":
                    submit_ref = int(c["ref"])
                    break
            assert submit_ref is not None
        await call("browser_set", {"n": name_ref, "value": "Benchmark Candidate"})
        await call("browser_set", {"n": email_ref, "value": "benchmark@example.test"})
        await call("browser_upload", {"n": file_ref, "file_path": str(settings.cv_dir / cv_name)})
        await call("browser_click", {"n": submit_ref})

        # 5. Compact job pipeline: search/list/evaluate/observations.
        cursor = None
        while True:
            args = {"search_id": sid}
            if cursor:
                args = {"cursor": cursor}
            page = await call("search_jobs", args)
            if not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
            assert cursor

        cursor = None
        while True:
            args = {"search_id": sid}
            if cursor:
                args = {"cursor": cursor}
            page = await call("list_stored_jobs", args)
            if not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
            assert cursor

        cursor = None
        while True:
            args = {
                "job_ids": job_ids[:8], "cv_id": "cv_bench",
                "constraints": {"ignore_location": True}, "limit": 20,
            }
            if cursor:
                args = {"cursor": cursor}
            page = await call("evaluate_jobs", args)
            if not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
            assert cursor

        observations = []
        for i in range(6):
            observations.append({
                "source": "indeed",
                "url": f"https://uk.indeed.com/viewjob?jk={0x2000000000000000 + i:016x}",
                "title": f"Observed Benchmark Geologist {i}",
                "company": f"Observed Benchmark Employer {i} Ltd",
                "location_text": "Blackpool",
                "salary_raw": "£36,000 per year",
                "description": (
                    "Ground investigation and borehole logging role with trial pits and "
                    "factual reporting. Essential: BSc Geology, full UK driving licence. "
                    + ("Observed duties. " * 20)
                ),
            })
        await call("submit_job_observations", {"observations": observations, "query": "Geologist"})
        await call("browser_close", {})
    finally:
        try:
            await mcp.call_tool("browser_close", {})
        except Exception:
            pass
        srv.close()
    return metrics


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["baseline", "optimized"], required=True)
    ap.add_argument("--src", default=str(ROOT / "src"))
    ap.add_argument("--output")
    args = ap.parse_args()
    result = asyncio.run(run(args.mode, args.src))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
