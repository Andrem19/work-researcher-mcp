"""v0.5.15 integration with the real Job Review PWA validator and a local
idempotent HTTP test receiver (no production writes)."""
from __future__ import annotations

import json
import sys
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v0515_report_publication import (  # noqa: E402
    CV_DATA, _desc_data, _enrich_draft, _payload, _seed_search, _settings,
)

PWA_ROOT = Path("D:/PYTHON/JOB_REVIEW_PWA")
if str(PWA_ROOT) not in sys.path:
    sys.path.insert(0, str(PWA_ROOT))
from jobreview.validation import (  # noqa: E402
    ValidationError, content_digest, validate_report,
)

from work_researcher import job_report as jr  # noqa: E402
from work_researcher import persistence as db  # noqa: E402
from work_researcher.server import create_server  # noqa: E402

KEY = "local-receiver-test-key-9f2a"


class ReceiverState:
    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.reports: dict[str, dict] = {}
        self.force_statuses: list[int] = []
        self.redirect_next = False
        self.lock = threading.Lock()


def _make_receiver(state: ReceiverState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: A003
            return

        def _send_json(self, status: int, payload: dict, extra_headers: dict | None = None):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            auth = self.headers.get("Authorization") or ""
            with state.lock:
                state.posts.append({
                    "path": self.path, "auth_ok": auth == f"Bearer {KEY}",
                    "content_type": self.headers.get("Content-Type"), "raw": raw,
                })
            if self.path != "/api/v1/reports":
                self._send_json(404, {"error": {"code": "not_found", "message": "not found"}})
                return
            if auth != f"Bearer {KEY}":
                self._send_json(401, {"error": {"code": "unauthorized", "message": "unauthorized"}})
                return
            with state.lock:
                if state.redirect_next:
                    state.redirect_next = False
                    self._send_json(302, {"error": {"code": "redirect", "message": "redirect"}},
                                    {"Location": "https://evil.example/reports"})
                    return
                forced = state.force_statuses.pop(0) if state.force_statuses else None
            if forced == 429:
                self._send_json(429, {"error": {"code": "rate_limited", "message": "slow down"}},
                                {"Retry-After": "0"})
                return
            if forced in (500, 502, 503, 504):
                self._send_json(forced, {"error": {"code": "unavailable", "message": "try later"}})
                return
            if forced == 413:
                self._send_json(413, {"error": {"code": "payload_too_large", "message": "too big"}})
                return
            try:
                body = json.loads(raw.decode("utf-8"))
                report = validate_report(body)
            except ValidationError as exc:
                self._send_json(422, {"error": {"code": "validation_error",
                                                "message": "Validation failed",
                                                "details": exc.issues}})
                return
            except Exception:
                self._send_json(422, {"error": {"code": "json_invalid", "message": "invalid json"}})
                return
            ext_id = report["external_report_id"]
            digest = content_digest(report)
            host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_address[1]}"
            with state.lock:
                existing = state.reports.get(ext_id)
                if existing:
                    if existing["digest"] != digest:
                        self._send_json(409, {"error": {"code": "external_report_id_conflict",
                                                        "message": "conflict"}})
                        return
                    self._send_json(200, existing["response"])
                    return
                rid = str(uuid.uuid4())
                response = {
                    "report_id": rid,
                    "url": f"http://{host}/r/{rid}",
                    "job_count": len(report["jobs"]),
                    "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                state.reports[ext_id] = {"digest": digest, "body": body, "response": response}
            self._send_json(201, response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.mark.asyncio
async def test_real_pwa_validation_and_local_receiver_retry_idempotency(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    job = {"job_id": "job_pwa", "title": "Graduate Data Engineer", "rank": 1,
           "description": _desc_data("Graduate Data Engineer"),
           "url": "https://example.test/jobs/pwa", "salary_min": 38000, "salary_max": 38000,
           "salary_period": "year", "salary_raw": "£38,000 per year"}
    mcp = await _seed_search(s, search_id="sch_pwa", cv_id="cv_data", cv_text=CV_DATA,
                             role_domain="data_engineering", query="Data Engineer", jobs=[job])
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_pwa"], "top_n": 5, "is_demo": True,
        "title": "Проверка интеграции Job Review", "area": "Blackpool",
    }))
    assert prep["ok"] and prep["count"] == 1, prep
    upd = await _enrich_draft(mcp, prep["draft_id"])
    assert upd.get("status") == "ready", upd

    state = ReceiverState()
    state.force_statuses = [429]
    server = _make_receiver(state)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("JOB_REVIEW_BASE_URL", base)
    monkeypatch.setenv("JOB_REVIEW_PUBLISH_KEY", KEY)
    try:
        pub = _payload(await mcp.call_tool("publish_job_report", {
            "action": "publish", "draft_id": prep["draft_id"],
        }))
        assert pub["ok"] and pub["published"], pub
        assert pub["job_count"] == 1 and pub["url"].startswith(base + "/r/")
        assert KEY not in json.dumps(pub, ensure_ascii=False)
        # 429 then 201: same exact body and same external id on both attempts.
        assert len(state.posts) == 2
        assert state.posts[0]["raw"] == state.posts[1]["raw"]
        assert state.posts[0]["auth_ok"] and all(p["auth_ok"] for p in state.posts)
        assert all(p["path"] == "/api/v1/reports" for p in state.posts)
        assert all("charset=utf-8" in (p["content_type"] or "").lower() for p in state.posts)
        saved_id = pub["external_report_id"]
        assert len(state.reports) == 1
        stored = state.reports[saved_id]
        # The actual tool-built JSON passed the real PWA validator unchanged
        # (including is_demo=true and all required/optional fields).
        validated = validate_report(stored["body"])
        assert validated["is_demo"] is True and len(validated["jobs"]) == 1
        assert content_digest(validated) == stored["digest"]
        assert validated["jobs"][0]["requirements"]["coverage"] in ("complete", "partial", "unknown")

        # Repeating publish on the same draft makes NO additional HTTP call.
        pub2 = _payload(await mcp.call_tool("publish_job_report", {
            "action": "publish", "draft_id": prep["draft_id"],
        }))
        assert pub2["ok"] and pub2["reused"] is True
        assert pub2["url"] == pub["url"] and len(state.posts) == 2

        # Sending the exact saved body + external id again gets 200 with the
        # same URL/report id; receiver keeps a single report (idempotent).
        async with db.connect(s.db_path) as conn:
            snap = await jr.load_request_snapshot(conn, prep["draft_id"])
        assert snap is not None and snap["external_report_id"] == saved_id
        body_bytes = snap["body_json"].encode("utf-8")
        res = await jr.publish_http(base, KEY, body_bytes, external_report_id=saved_id)
        assert res["ok"] and res["status_code"] == 200
        assert res["payload"]["url"] == pub["url"]
        assert res["payload"]["report_id"] == pub["report_id"]
        assert len(state.posts) == 3 and len(state.reports) == 1

        # Redirect is refused; no key forwarded to the Location host.
        state.redirect_next = True
        red = await jr.publish_http(base, KEY, body_bytes, external_report_id=saved_id)
        assert red["ok"] is False and red["error_code"] == "redirect_refused"
        assert len(state.posts) == 4

        # 413 mapped without retry; key never leaks even if receiver echoes text.
        state.force_statuses = [413]
        too_big = await jr.publish_http(base, KEY, body_bytes, external_report_id=saved_id)
        assert too_big["ok"] is False and too_big["status_code"] == 413
        assert too_big["attempts"] == 1 and KEY not in json.dumps(too_big)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_tool_refuses_foreign_or_http_url_from_receiver(tmp_path: Path, monkeypatch) -> None:
    """A server response whose URL does not match the trusted base is never
    returned as a published link; the draft stays local/pending."""
    s = _settings(tmp_path)
    job = {"job_id": "job_urlcheck", "title": "Data Analyst", "rank": 1,
           "description": _desc_data("Data Analyst"),
           "url": "https://example.test/jobs/urlcheck", "salary_min": 38000,
           "salary_max": 38000, "salary_period": "year"}
    mcp = await _seed_search(s, search_id="sch_urlcheck", cv_id="cv_data", cv_text=CV_DATA,
                             role_domain="data_engineering", query="Data Analyst", jobs=[job])
    prep = _payload(await mcp.call_tool("publish_job_report", {
        "action": "prepare", "search_ids": ["sch_urlcheck"], "top_n": 5,
    }))
    await _enrich_draft(mcp, prep["draft_id"])
    monkeypatch.setenv("JOB_REVIEW_BASE_URL", "https://devbot.remart.ovh/job")
    monkeypatch.setenv("JOB_REVIEW_PUBLISH_KEY", "k")

    async def evil_http(base_url, key, body, **kwargs):
        return {"ok": True, "status_code": 201, "attempts": 1, "payload": {
            "report_id": "99999999-9999-4999-8999-999999999999",
            "url": "https://evil.example/job/r/99999999-9999-4999-8999-999999999999",
            "job_count": 1, "created_at": "2026-12-27T00:10:00Z"}}

    monkeypatch.setattr(jr, "publish_http", evil_http)
    out = _payload(await mcp.call_tool("publish_job_report", {
        "action": "publish", "draft_id": prep["draft_id"],
    }))
    assert out["ok"] is False and out["code"] == "unconfirmed_response"
    assert "url" not in out and "saved_locally" in out
