"""Compact page-card capture and reconciliation for vacancy findings.

Every page actually read by a connector or browser workflow is persisted as a
small ``response_snapshots`` row (kind ``page_cards``): source, external ID,
canonical/apply URL, title, employer, location, salary hint, short snippet and
the search context.  Full HTML is never stored.  The same table is an existing
local store; no separate service is introduced.

Outcomes are recorded per search context (job_id, stored/skipped/previously
applied/error) so an interrupted import can be resumed and the completion gate
can reconcile raw page cards with final decisions instead of claiming that a
shortlist of 7 means 237 jobs were checked.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from . import dedup
from .domain import JobCard
from .textutils import now_iso

SNAPSHOT_KIND = "page_cards"
CAPTURE_SCHEMA = 1
_TERMINAL_OUTCOMES = {"stored", "skipped", "previously_applied", "linked_existing", "unresolved"}


def _clip(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if not text:
        return None
    return text if len(text) <= limit else text[: max(1, limit - 1)].rstrip() + "…"


def _infer_source(source: str | None, url: str | None, identity: dict[str, Any]) -> str | None:
    if source and str(source).strip():
        return str(source).strip().lower()
    hf = str(identity.get("host_family") or "").strip().lower()
    if hf:
        return hf
    if url:
        m = re.match(r"https?://([^/]+)", str(url).strip(), re.I)
        if m:
            host = m.group(1).lower().removeprefix("www.")
            return host or None
    return None


def compact_card(card: JobCard | dict[str, Any], *, index: int | None = None) -> dict[str, Any]:
    """Normalize one card from a connector, browser extractor or manual import."""
    if isinstance(card, JobCard):
        raw: dict[str, Any] = {
            "source": card.source,
            "source_job_id": card.source_job_id,
            "url": card.url,
            "apply_url": card.apply_url,
            "title": card.title,
            "company": card.company,
            "location_text": card.location_text,
            "salary_raw": card.salary_raw,
            "salary_min": card.salary_min,
            "salary_max": card.salary_max,
            "salary_period": card.salary_period,
            "contract_type": card.contract_type,
            "work_from_home": card.work_from_home,
            "description": card.description,
            "posted_at": card.posted_at.isoformat() if card.posted_at else None,
            "extra": card.extra or {},
        }
    else:
        raw = dict(card)
    source = raw.get("source")
    url = raw.get("url") or raw.get("href") or raw.get("apply_url") or raw.get("link")
    apply_url = raw.get("apply_url") or url
    title = raw.get("title") or raw.get("job_title")
    company = raw.get("company") or raw.get("employer")
    location = (
        raw.get("location_text") or raw.get("location")
        or raw.get("location_raw")
    )
    source_job_id = raw.get("source_job_id") or raw.get("external_id") or raw.get("job_id_external")
    requisition_id = raw.get("requisition_id")
    extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
    description = raw.get("description") or raw.get("snippet") or raw.get("description_excerpt") or ""
    identity = dedup.extract_external_identity(
        source=source, source_job_id=source_job_id, url=url, title=title,
        description=description if len(str(description)) <= 2000 else str(description)[:2000],
    )
    if requisition_id and not identity.get("requisition_id"):
        identity["requisition_id"] = str(requisition_id).strip().lower()
    salary_raw = raw.get("salary_raw")
    salary_field = raw.get("salary")
    if not salary_raw and isinstance(salary_field, dict):
        salary_raw = salary_field.get("raw")
    elif not salary_raw and isinstance(salary_field, str):
        salary_raw = salary_field
    work_mode = raw.get("work_mode") or extra.get("work_mode")
    if isinstance(work_mode, str):
        work_mode = work_mode.lower().replace("on-site", "on_site").replace("onsite", "on_site")
    source_norm = _infer_source(source, url, identity)
    ext_id = identity.get("external_id") or (
        str(source_job_id).strip() if source_job_id is not None else None
    )
    url_key = dedup._url_key(url)
    # Prefer a stable strong identity; fall back to canonical URL and title data.
    lookup_key = (
        (f"id::{identity.get('identity_key')}" if identity.get("identity_key") else None)
        or (f"req::{identity.get('requisition_id')}" if identity.get("requisition_id") else None)
        or (f"url::{url_key}" if url_key else None)
        or "text::" + hashlib.sha256(
            "|".join(str(x or "").lower().strip() for x in (source_norm, title, company, location))
            .encode("utf-8")
        ).hexdigest()[:20]
    )
    entry: dict[str, Any] = {
        "index": index,
        "lookup_key": lookup_key,
        "source": source_norm,
        "external_id": str(ext_id) if ext_id is not None else None,
        "source_job_id": str(source_job_id) if source_job_id is not None else None,
        "identity_key": identity.get("identity_key"),
        "requisition_id": identity.get("requisition_id"),
        "url": url,
        "apply_url": apply_url,
        "canonical_url_key": url_key,
        "title": _clip(title, 180),
        "company": _clip(company, 120),
        "location": _clip(location, 120),
        "salary_raw": _clip(salary_raw, 120),
        "work_mode": _clip(work_mode, 40),
        "contract_type": _clip(raw.get("contract_type"), 40),
        "snippet": _clip(description, 300),
        "posted_at": _clip(raw.get("posted_at"), 60),
        "source_page_url": _clip(raw.get("source_page_url") or extra.get("source_page_url"), 500),
        "links": [],
        "outcomes": {},
        "job_id": None,
        "outcome": "captured",
    }
    # Keep parsed salary only when it came from a real connector card.
    for key in ("salary_min", "salary_max", "salary_period"):
        if raw.get(key) is not None:
            entry[key] = raw[key]
    return entry


def _fingerprint(entry: dict[str, Any]) -> str:
    base = entry.get("lookup_key") or ""
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:20]


def _normalized_input_entries(
    cards: list[JobCard | dict[str, Any]], *, start_index: int = 0,
) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    """Collapse identical cards while preserving original indexes and links."""
    unique: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    index_map: list[tuple[int, str]] = []
    for pos, card in enumerate(cards):
        idx = start_index + pos
        entry = compact_card(card, index=idx)
        fp = _fingerprint(entry)
        link = {
            "source": entry.get("source"),
            "source_job_id": entry.get("source_job_id"),
            "url": entry.get("url"),
            "apply_url": entry.get("apply_url"),
            "input_index": idx,
        }
        cur = unique.get(fp)
        if cur is None:
            entry["links"] = [link]
            entry["input_indices"] = [idx]
            entry["_fp"] = fp
            unique[fp] = entry
            order.append(fp)
        else:
            cur["links"].append(link)
            cur["input_indices"].append(idx)
            cur["duplicate_count"] = int(cur.get("duplicate_count", 1)) + 1
            # Preserve richer metadata if a later duplicate has a longer snippet/salary.
            for field in ("snippet", "salary_raw", "work_mode", "company", "location", "title"):
                if (not cur.get(field)) and entry.get(field):
                    cur[field] = entry.get(field)
        index_map.append((idx, fp))
    entries = [unique[fp] for fp in order]
    return entries, index_map


def _snapshot_id(
    entries: list[dict[str, Any]], *, profile_id: str | None, method: str,
    source: str | None, query: str | None, page_url: str | None, page_offset: int | None,
) -> str:
    material = json.dumps({
        "v": CAPTURE_SCHEMA,
        "profile_id": profile_id,
        "method": method,
        "source": source,
        "query": query,
        "page_url": page_url,
        "page_offset": page_offset,
        "cards": sorted((_fingerprint(e), e.get("title"), e.get("company")) for e in entries),
    }, ensure_ascii=False, sort_keys=True)
    return "pcv_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


async def _load_snapshot(conn, snapshot_id: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT payload FROM response_snapshots WHERE id=? AND kind=?",
        (snapshot_id, SNAPSHOT_KIND),
    )
    row = await cur.fetchone()
    if not row:
        return None
    try:
        out = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return out if isinstance(out, dict) else None


async def capture_page_cards(
    conn,
    cards: list[JobCard | dict[str, Any]],
    *,
    profile_id: str | None,
    method: str,
    search_id: str | None = None,
    source: str | None = None,
    query: str | None = None,
    page_url: str | None = None,
    page_offset: int | None = None,
    status: str = "captured",
    warnings: list[str] | None = None,
    allow_empty: bool = False,
) -> dict[str, Any] | None:
    """Persist a compact unique card list derived from one actually read page.

    Returns a small capture receipt including an ``index_map`` for original
    input indexes -> snapshot card fingerprints, or ``None`` when there are no
    cards and no explicit page status.
    """
    if not cards and not allow_empty:
        return None
    entries, index_map = _normalized_input_entries(cards)
    if not entries and not allow_empty:
        return None
    if source is None:
        sources = sorted({str(e.get("source") or "") for e in entries if e.get("source")})
        source = sources[0] if len(sources) == 1 else (",".join(sources) or None)
    snap_id = _snapshot_id(
        entries, profile_id=profile_id, method=method, source=source,
        query=query, page_url=page_url, page_offset=page_offset,
    )
    existing = await _load_snapshot(conn, snap_id)
    now = now_iso()
    search_ids = list((existing or {}).get("search_ids") or [])
    legacy_sid = (existing or {}).get("search_id")
    if legacy_sid and legacy_sid not in search_ids:
        search_ids.append(str(legacy_sid))
    if search_id and search_id not in search_ids:
        search_ids.append(search_id)

    if existing:
        # Keep already captured metadata/outcomes; refresh links and add any new
        # duplicate link occurrences without creating duplicate snapshot rows.
        old_by_fp = {str(e.get("_fp") or _fingerprint(e)): e for e in (existing.get("cards") or [])}
        merged_entries = []
        for entry in entries:
            fp = entry["_fp"]
            old = old_by_fp.get(fp)
            if old:
                merged = dict(old)
                for field in ("source", "external_id", "source_job_id", "identity_key",
                              "requisition_id", "url", "apply_url", "canonical_url_key",
                              "title", "company", "location", "salary_raw", "work_mode",
                              "contract_type", "snippet", "posted_at", "source_page_url"):
                    if entry.get(field):
                        merged[field] = entry[field]
                old_links = list(merged.get("links") or [])
                seen_links = {(x.get("source"), x.get("source_job_id"), x.get("url")) for x in old_links}
                for link in entry.get("links") or []:
                    key = (link.get("source"), link.get("source_job_id"), link.get("url"))
                    if key not in seen_links:
                        old_links.append(link)
                        seen_links.add(key)
                merged["links"] = old_links
                merged["input_indices"] = list(dict.fromkeys(
                    list(merged.get("input_indices") or []) + list(entry.get("input_indices") or [])
                ))
                merged["_fp"] = fp
                merged_entries.append(merged)
            else:
                merged_entries.append(entry)
        payload = existing
        payload.update({
            "schema": CAPTURE_SCHEMA,
            "profile_id": profile_id or existing.get("profile_id"),
            "search_ids": search_ids,
            "method": method,
            "source": source,
            "query": query or existing.get("query"),
            "page_url": page_url or existing.get("page_url"),
            "page_offset": page_offset if page_offset is not None else existing.get("page_offset"),
            "cards": merged_entries,
            "updated_at": now,
        })
        if warnings:
            old_w = list(payload.get("warnings") or [])
            payload["warnings"] = list(dict.fromkeys(old_w + [str(w)[:300] for w in warnings]))
        if status != "captured" or not payload.get("first_captured_at"):
            payload["page_status"] = status
    else:
        payload = {
            "schema": CAPTURE_SCHEMA,
            "profile_id": profile_id,
            "search_ids": search_ids,
            "search_id": search_id,
            "method": method,
            "source": source,
            "query": query,
            "page_url": page_url,
            "page_offset": page_offset,
            "status": "captured",
            "page_status": status,
            "cards": entries,
            "captured_count": len(entries),
            "duplicate_links_collapsed": len(index_map) - len(entries),
            "warnings": [str(w)[:300] for w in (warnings or [])],
            "first_captured_at": now,
            "updated_at": now,
        }
    await conn.execute(
        """INSERT INTO response_snapshots (id, kind, payload, created_at)
           VALUES (?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET payload=excluded.payload""",
        (snap_id, SNAPSHOT_KIND, json.dumps(payload, ensure_ascii=False), now),
    )
    return {
        "snapshot_id": snap_id,
        "captured": len(entries),
        "duplicates_collapsed": len(index_map) - len(entries),
        "search_ids": search_ids,
        "index_map": index_map,
        "fingerprints": [e["_fp"] for e in entries],
    }


async def capture_indexed_page_cards(
    conn,
    indexed_cards: list[tuple[int, JobCard | dict[str, Any]]],
    *,
    profile_id: str | None,
    method: str,
    search_id: str | None = None,
    source: str | None = None,
    query: str | None = None,
    page_url: str | None = None,
    page_offset: int | None = None,
    status: str = "captured",
    warnings: list[str] | None = None,
    allow_empty: bool = False,
) -> dict[str, Any] | None:
    """Capture cards whose original input indexes are not contiguous."""
    if not indexed_cards and not allow_empty:
        return None
    entries: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    index_map: list[tuple[int, str]] = []
    for idx, card in indexed_cards:
        entry = compact_card(card, index=idx)
        fp = _fingerprint(entry)
        link = {
            "source": entry.get("source"), "source_job_id": entry.get("source_job_id"),
            "url": entry.get("url"), "apply_url": entry.get("apply_url"),
            "input_index": idx,
        }
        cur = entries.get(fp)
        if cur is None:
            entry["links"] = [link]
            entry["input_indices"] = [idx]
            entry["_fp"] = fp
            entries[fp] = entry
            order.append(fp)
        else:
            cur["links"].append(link)
            cur["input_indices"].append(idx)
            cur["duplicate_count"] = int(cur.get("duplicate_count", 1)) + 1
            for field in ("snippet", "salary_raw", "work_mode", "company", "location", "title"):
                if (not cur.get(field)) and entry.get(field):
                    cur[field] = entry.get(field)
        index_map.append((idx, fp))
    unique_entries = [entries[fp] for fp in order]
    if source is None:
        sources = sorted({str(e.get("source") or "") for e in unique_entries if e.get("source")})
        source = sources[0] if len(sources) == 1 else (",".join(sources) or None)
    snap_id = _snapshot_id(
        unique_entries, profile_id=profile_id, method=method, source=source,
        query=query, page_url=page_url, page_offset=page_offset,
    )
    existing = await _load_snapshot(conn, snap_id)
    now = now_iso()
    search_ids = list((existing or {}).get("search_ids") or [])
    legacy_sid = (existing or {}).get("search_id")
    if legacy_sid and legacy_sid not in search_ids:
        search_ids.append(str(legacy_sid))
    if search_id and search_id not in search_ids:
        search_ids.append(search_id)
    if existing:
        old_by_fp = {str(e.get("_fp") or _fingerprint(e)): e for e in (existing.get("cards") or [])}
        merged_entries = []
        for entry in unique_entries:
            old = old_by_fp.get(entry["_fp"])
            if old:
                merged = dict(old)
                for field in ("source", "external_id", "source_job_id", "identity_key",
                              "requisition_id", "url", "apply_url", "canonical_url_key",
                              "title", "company", "location", "salary_raw", "work_mode",
                              "contract_type", "snippet", "posted_at", "source_page_url"):
                    if entry.get(field):
                        merged[field] = entry[field]
                old_links = list(merged.get("links") or [])
                seen_links = {(x.get("source"), x.get("source_job_id"), x.get("url")) for x in old_links}
                for link in entry.get("links") or []:
                    key = (link.get("source"), link.get("source_job_id"), link.get("url"))
                    if key not in seen_links:
                        old_links.append(link)
                        seen_links.add(key)
                merged["links"] = old_links
                merged["input_indices"] = list(dict.fromkeys(
                    list(merged.get("input_indices") or []) + list(entry.get("input_indices") or [])
                ))
                merged["_fp"] = entry["_fp"]
                merged_entries.append(merged)
            else:
                merged_entries.append(entry)
        payload = existing
        payload.update({
            "schema": CAPTURE_SCHEMA, "profile_id": profile_id or existing.get("profile_id"),
            "search_ids": search_ids, "method": method, "source": source,
            "query": query or existing.get("query"), "page_url": page_url or existing.get("page_url"),
            "page_offset": page_offset if page_offset is not None else existing.get("page_offset"),
            "cards": merged_entries, "updated_at": now,
        })
        if status != "captured" or not payload.get("first_captured_at"):
            payload["page_status"] = status
    else:
        payload = {
            "schema": CAPTURE_SCHEMA, "profile_id": profile_id, "search_ids": search_ids,
            "search_id": search_id, "method": method, "source": source, "query": query,
            "page_url": page_url, "page_offset": page_offset, "status": "captured",
            "page_status": status, "cards": unique_entries,
            "captured_count": len(unique_entries),
            "duplicate_links_collapsed": len(index_map) - len(unique_entries),
            "warnings": [str(w)[:300] for w in (warnings or [])],
            "first_captured_at": now, "updated_at": now,
        }
    await conn.execute(
        """INSERT INTO response_snapshots (id, kind, payload, created_at) VALUES (?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET payload=excluded.payload""",
        (snap_id, SNAPSHOT_KIND, json.dumps(payload, ensure_ascii=False), now),
    )
    return {
        "snapshot_id": snap_id, "captured": len(unique_entries),
        "duplicates_collapsed": len(index_map) - len(unique_entries),
        "search_ids": search_ids, "index_map": index_map,
        "fingerprints": [e["_fp"] for e in unique_entries],
    }


async def apply_outcomes(
    conn,
    snapshot_id: str,
    outcomes_by_fp: dict[str, dict[str, Any]],
    *,
    search_id: str | None,
    fingerprint_by_input_index: dict[int, str] | None = None,
) -> None:
    """Record per-search outcomes without losing earlier search decisions."""
    payload = await _load_snapshot(conn, snapshot_id)
    if not payload:
        return
    now = now_iso()
    search_ids = list(payload.get("search_ids") or [])
    if search_id and search_id not in search_ids:
        search_ids.append(search_id)
    payload["search_ids"] = search_ids
    if search_id and not payload.get("search_id"):
        payload["search_id"] = search_id
    pending = 0
    outcomes_keys = [
        "job_id", "outcome", "status", "merge_type", "skip_reason",
        "conflict_reason", "already_applied", "rationale", "url",
    ]
    for entry in payload.get("cards") or []:
        fp = str(entry.get("_fp") or _fingerprint(entry))
        out = outcomes_by_fp.get(fp)
        if out is None and fingerprint_by_input_index:
            # In case the caller keyed by an input index rather than fingerprint.
            for link in entry.get("links") or []:
                idx = link.get("input_index")
                if idx in fingerprint_by_input_index:
                    mapped_fp = fingerprint_by_input_index[idx]
                    if mapped_fp == fp:
                        out = outcomes_by_fp.get(f"index:{idx}")
                        if out:
                            break
        if out is None:
            sid_out = ((entry.get("outcomes") or {}).get(search_id) if search_id else None)
            if not sid_out or sid_out.get("outcome") not in _TERMINAL_OUTCOMES:
                pending += 1
            continue
        clean = {k: out.get(k) for k in outcomes_keys if k in out and out.get(k) is not None}
        if search_id:
            entry.setdefault("outcomes", {})[search_id] = clean
        else:
            entry["outcomes"] = {"*": clean}
        if clean.get("job_id"):
            entry["job_id"] = clean["job_id"]
        entry["outcome"] = clean.get("outcome") or "stored"
        if clean.get("outcome") not in _TERMINAL_OUTCOMES:
            pending += 1
    payload["status"] = "processed" if pending == 0 else "partial"
    payload["pending_cards"] = pending
    payload["updated_at"] = now
    await conn.execute(
        "UPDATE response_snapshots SET payload=? WHERE id=? AND kind=?",
        (json.dumps(payload, ensure_ascii=False), snapshot_id, SNAPSHOT_KIND),
    )


async def list_search_snapshots(conn, search_id: str, *, include_unlinked_matches: bool = True) -> list[dict[str, Any]]:
    """Return page card snapshots linked to *search_id* (small payloads only)."""
    cur = await conn.execute(
        "SELECT id, payload, created_at FROM response_snapshots WHERE kind=? ORDER BY created_at",
        (SNAPSHOT_KIND,),
    )
    out = []
    for row in await cur.fetchall():
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        sids = set(str(x) for x in (payload.get("search_ids") or []))
        if payload.get("search_id"):
            sids.add(str(payload["search_id"]))
        if search_id in sids:
            out.append({"id": str(row["id"]), "payload": payload, "created_at": row["created_at"]})
    return out


async def link_import_to_unlinked_snapshots(
    conn, cards: list[JobCard | dict[str, Any]], *,
    profile_id: str | None, search_id: str,
) -> list[str]:
    """Attach search_id to earlier unlinked page captures containing these cards.

    This covers the normal flow where ``browser_extract_cards(search_id=...)`` was
    not given a context and the following ``submit_job_observations(search_id=...)``
    supplies it: the original page snapshot is retained and linked rather than
    recreated, so every other card from that page becomes recoverable too.
    """
    if not cards or not search_id:
        return []
    wanted = {_fingerprint(compact_card(c)) for c in cards}
    linked: list[str] = []
    cur = await conn.execute(
        "SELECT id, payload FROM response_snapshots WHERE kind=?", (SNAPSHOT_KIND,),
    )
    for row in await cur.fetchall():
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if profile_id and payload.get("profile_id") not in (None, profile_id):
            continue
        sids = set(str(x) for x in (payload.get("search_ids") or []))
        if payload.get("search_id"):
            sids.add(str(payload["search_id"]))
        if search_id in sids:
            continue
        fps = {str(e.get("_fp") or _fingerprint(e)) for e in (payload.get("cards") or [])}
        if not (wanted & fps):
            continue
        sids.add(search_id)
        payload["search_ids"] = sorted(sids)
        if not payload.get("search_id"):
            payload["search_id"] = search_id
        payload["updated_at"] = now_iso()
        await conn.execute(
            "UPDATE response_snapshots SET payload=? WHERE id=? AND kind=?",
            (json.dumps(payload, ensure_ascii=False), row["id"], SNAPSHOT_KIND),
        )
        linked.append(str(row["id"]))
    return linked


PAGE_ISSUE_KIND = "page_unavailable"


async def record_page_issue(
    conn, *, profile_id: str | None, search_id: str | None, source: str | None,
    page_url: str | None, status: str, reason: str | None = None, method: str = "browser",
) -> str:
    """Persist a compact unavailable-page marker for coverage honesty."""
    material = "|".join(str(x or "") for x in (profile_id, search_id, source, page_url, status, method))
    snap_id = "pgi_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    cur = await conn.execute(
        "SELECT payload FROM response_snapshots WHERE id=? AND kind=?",
        (snap_id, PAGE_ISSUE_KIND),
    )
    row = await cur.fetchone()
    existing = None
    if row:
        try:
            existing = json.loads(row["payload"])
        except (TypeError, ValueError):
            existing = None
    now = now_iso()
    payload = existing or {
        "schema": 1, "profile_id": profile_id, "search_ids": [search_id] if search_id else [],
        "search_id": search_id, "source": source, "page_url": page_url, "method": method,
        "status": status, "first_seen": now, "occurrences": 0,
    }
    sids = list(payload.get("search_ids") or [])
    if search_id and search_id not in sids:
        sids.append(search_id)
    payload.update({
        "search_ids": sids, "status": status, "reason": _clip(reason, 300),
        "page_url": page_url or payload.get("page_url"), "source": source or payload.get("source"),
        "last_seen": now, "occurrences": int(payload.get("occurrences", 0)) + 1,
    })
    await conn.execute(
        """INSERT INTO response_snapshots (id, kind, payload, created_at) VALUES (?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET payload=excluded.payload""",
        (snap_id, PAGE_ISSUE_KIND, json.dumps(payload, ensure_ascii=False), now),
    )
    return snap_id


async def list_page_issues(conn, search_id: str) -> list[dict[str, Any]]:
    cur = await conn.execute(
        "SELECT id, payload FROM response_snapshots WHERE kind=? ORDER BY created_at",
        (PAGE_ISSUE_KIND,),
    )
    out = []
    for row in await cur.fetchall():
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        sids = set(str(x) for x in (payload.get("search_ids") or []))
        if payload.get("search_id"):
            sids.add(str(payload["search_id"]))
        if search_id in sids:
            out.append({"id": str(row["id"]), **payload})
    return out


async def apply_outcomes_to_search_snapshots(
    conn, search_id: str, outcomes_by_fp: dict[str, dict[str, Any]],
) -> list[str]:
    """Apply outcomes to every snapshot linked to search_id that shares a card."""
    updated: list[str] = []
    target_fps = set(outcomes_by_fp)
    for snap in await list_search_snapshots(conn, search_id):
        fps = {fingerprint_by_lookup(e) for e in (snap["payload"].get("cards") or [])}
        if fps & target_fps:
            await apply_outcomes(conn, snap["id"], outcomes_by_fp, search_id=search_id)
            updated.append(snap["id"])
    return updated


def entry_pending_for_search(entry: dict[str, Any], search_id: str) -> bool:
    outcomes = entry.get("outcomes") or {}
    out = outcomes.get(search_id) if isinstance(outcomes, dict) else None
    if out and out.get("outcome") in _TERMINAL_OUTCOMES:
        return False
    # Legacy/unlinked capture with only a global stored outcome counts as linked
    # if it already names this search ID and has a job_id.
    if not outcomes and entry.get("job_id") and entry.get("outcome") in _TERMINAL_OUTCOMES:
        return False
    return True


def snapshot_to_card(entry: dict[str, Any]) -> JobCard | None:
    """Reconstruct a metadata-only JobCard for resuming/importing a captured finding."""
    url = entry.get("url") or entry.get("apply_url")
    title = entry.get("title")
    if not (title or url):
        return None
    source = entry.get("source") or "browser"
    source_job_id = entry.get("source_job_id") or entry.get("external_id")
    extra = {
        "observed": True,
        "discovered_via": "page_card_reconciliation",
        "observed_at": entry.get("captured_at") or now_iso(),
        "provenance": "captured_page_card",
        "external_identity": {
            "host_family": source,
            "external_id": entry.get("external_id"),
            "identity_key": entry.get("identity_key"),
            "requisition_id": entry.get("requisition_id"),
        },
        "capture_key": entry.get("lookup_key"),
    }
    if entry.get("work_mode"):
        extra["work_mode"] = entry.get("work_mode")
        extra["work_mode_source"] = "observed_payload"
    if entry.get("source_page_url"):
        extra["source_page_url"] = entry.get("source_page_url")
    if entry.get("salary_min") is not None:
        extra["salary_min"] = entry.get("salary_min")
    sal_min = entry.get("salary_min")
    sal_max = entry.get("salary_max")
    sal_period = entry.get("salary_period")
    salary_raw = entry.get("salary_raw")
    if salary_raw and sal_min is None and sal_max is None:
        from .textutils import parse_salary
        try:
            sal_min, sal_max, sal_period = parse_salary(salary_raw)
        except Exception:  # noqa: BLE001 - metadata-only fallback
            pass
    return JobCard(
        source=source,
        source_job_id=str(source_job_id) if source_job_id is not None else None,
        url=url,
        apply_url=entry.get("apply_url") or url,
        title=title,
        company=entry.get("company"),
        location_text=entry.get("location"),
        salary_raw=salary_raw,
        salary_min=sal_min,
        salary_max=sal_max,
        salary_period=sal_period,
        contract_type=entry.get("contract_type"),
        description=entry.get("snippet") or "",
        extra=extra,
    )


def fingerprint_by_lookup(entry: dict[str, Any]) -> str:
    return str(entry.get("_fp") or _fingerprint(entry))


def extract_card_lists_from_eval(result: Any) -> list[dict[str, Any]]:
    """Best-effort extraction of card dicts from a browser_eval/browser_snapshot result."""
    if isinstance(result, str):
        text = result.strip()
        if not text or text[0] not in "[{":
            return []
        try:
            result = json.loads(text)
        except ValueError:
            return []
    found: list[dict[str, Any]] = []
    def _is_card(x: Any) -> bool:
        if not isinstance(x, dict):
            return False
        has_title = any(k in x for k in ("title", "job_title"))
        has_loc = any(k in x for k in ("href", "url", "link", "apply_url", "source_job_id"))
        return bool(has_title and has_loc)
    def _walk(value: Any, depth: int = 0) -> None:
        if depth > 4 or len(found) > 500:
            return
        if isinstance(value, list):
            for item in value:
                if _is_card(item):
                    found.append(item)
                elif isinstance(item, (list, dict)):
                    _walk(item, depth + 1)
        elif isinstance(value, dict):
            if _is_card(value):
                found.append(value)
                return
            for key in ("cards", "jobs", "results", "items", "data", "jobsPreview", "jobCards"):
                if key in value:
                    _walk(value[key], depth + 1)
    _walk(result)
    return found
