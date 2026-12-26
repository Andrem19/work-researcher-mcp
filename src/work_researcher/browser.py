"""Embedded Playwright browser for job applications — agent-optimized.

Design rules (why this is fast for an agent):

1. Every mutating action (click/fill/select/check/upload/type+Enter) returns
   the FRESH compact snapshot automatically — no separate browser_snapshot
   round-trip after each step, and element numbers never go stale.
2. Snapshots are surgical: interactive elements only, names capped, page text
   capped. Use browser_text() to read, browser_snapshot() to look,
   browser_find() to locate, browser_form() for application forms.
3. Popups/new tabs opened by an action are adopted automatically (job boards
   love target="_blank"), with browser_tabs to navigate between them.
4. A per-candidate persistent profile keeps board logins between runs without
   sharing authenticated sessions across candidates.
   Headed by default — the user can step in for 2FA/captcha.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlparse, urlsplit, urlunsplit

from .config import Settings
from .safety import assert_disposable_path
from .textutils import detect_currency, slugify

_TAGGER_JS = r"""
(offset = 0) => {
  const sel = 'a[href], button, input, select, textarea, [role="button"], '
            + '[role="link"], [role="tab"], [role="checkbox"], [role="radio"], '
            + '[role="dialog"], [role="listbox"], [role="option"], '
            + '[contenteditable="true"], [onclick]';
  const els = Array.from(document.querySelectorAll(sel));
  const out = [];
  let nextRef = offset;
  const visible = (el) => {
    // file inputs are ALWAYS included even when display:none — boards hide
    // them behind custom buttons and uploads must reach them directly
    if (el.tagName === 'INPUT' && el.type === 'file') return true;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0 && el.tagName !== 'INPUT'
        && el.tagName !== 'SELECT' && el.tagName !== 'TEXTAREA') return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  els.forEach((el) => {
    if (!visible(el)) return;
    let n = parseInt(el.getAttribute('data-wr-n') || '', 10);
    if (!Number.isFinite(n)) {
      n = nextRef++;
      el.setAttribute('data-wr-n', String(n));
    }
    const name = (el.getAttribute('aria-label') || el.getAttribute('placeholder')
      || el.innerText || el.value || el.title || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    out.push({
      n, tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || (el.tagName === 'SELECT' ? 'select' : null),
      name: name || null,
      value: (el.value || '').slice(0, 50) || null,
      options: el.tagName === 'SELECT'
        ? Array.from(el.options).slice(0, 25).map(o => ({v: o.value, t: o.text.trim().slice(0, 50)}))
        : undefined,
    });
  });
  return {url: location.href, title: document.title, elements: out, next_ref: nextRef};
}
"""

_FORM_JS = r"""
() => {
  const forms = Array.from(document.forms);
  let best = null, bestCount = -1;
  for (const f of forms) {
    const count = f.querySelectorAll('input, select, textarea').length;
    if (count > bestCount) { best = f; bestCount = count; }
  }
  // Workday/Greenhouse often render without <form>: fall back to the DOM
  const root = (best && bestCount >= 3) ? best : document;
  const fields = [];
  let n = 0;
  document.querySelectorAll('[data-wr-n]').forEach(el => el.removeAttribute('data-wr-n'));
  for (const el of root.querySelectorAll('input, select, textarea')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0 && !el.id && !el.name) continue;
    if (el.type === 'hidden') continue;
    el.setAttribute('data-wr-n', String(n));
    let label = '';
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) label = l.innerText.trim();
    }
    if (!label) {
      const wrap = el.closest('label, [data-automation-label], div, li, fieldset');
      if (wrap) label = (wrap.innerText || '').trim().split('\n')[0];
    }
    label = (label || el.getAttribute('aria-label') || el.placeholder || '').trim().slice(0, 90);
    fields.push({
      n, tag: el.tagName.toLowerCase(), type: el.type || null, label,
      name: el.name || el.id || null,
      accept: el.type === 'file' ? (el.accept || null) : undefined,
      required: el.required || el.hasAttribute('aria-required'),
      value: (el.value || '').slice(0, 50) || null,
      options: el.tagName === 'SELECT'
        ? Array.from(el.options).slice(0, 25).map(o => ({v: o.value, t: o.text.trim().slice(0, 50)}))
        : undefined,
    });
    n++;
  }
  return {url: location.href, fields,
          submit_buttons: Array.from(
            document.querySelectorAll('button, [role="button"], input[type=submit]'))
            .map(b => (b.innerText || b.value || '').trim())
            .filter(t => /apply|submit|next|continue|save|upload/i.test(t))
            .slice(0, 6)};
}
"""


_JOBS_JS = r"""
() => {
  const clean = (v, n) => String(v || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const abs = (u) => { try { return new URL(String(u || ''), location.href).href; } catch (e) { return ''; } };
  const strip = (html) => {
    const d = document.createElement('div');
    d.innerHTML = String(html || '');
    return clean(d.textContent || '', 600);
  };
  const inferMode = (t) => {
    const s = String(t || '').toLowerCase();
    if (/\bhybrid\b/.test(s)) return 'hybrid';
    if (/\b(fully remote|remote|work from home|telecommute)\b/.test(s)) return 'remote';
    if (/\b(on-?site|onsite|office[- ]based)\b/.test(s)) return 'on_site';
    if (/\b(field[- ]based|fieldwork|field role)\b/.test(s)) return 'field';
    return null;
  };
  const jobs = [];
  const seen = new Set();
  const add = (j) => {
    if (!j || (!j.url && !j.title)) return;
    const k = String(j.url || j.title || '').toLowerCase();
    if (seen.has(k)) return;
    seen.add(k);
    if (j.url) j.url = abs(j.url);
    jobs.push(j);
  };
  const locText = (jl) => {
    if (!jl) return null;
    if (typeof jl === 'string') return clean(jl, 160);
    const a = jl.address || jl;
    if (Array.isArray(a)) return a.map(locText).filter(Boolean).slice(0, 2).join('; ') || null;
    if (typeof a === 'string') return clean(a, 160);
    const parts = [a.addressLocality, a.addressRegion, a.postalCode, a.addressCountry].filter(Boolean);
    return parts.length ? clean(parts.join(', '), 160) : null;
  };
  const salaryText = (b) => {
    if (!b) return null;
    if (typeof b === 'string') return clean(b, 100);
    const v = b.value || b;
    const cur = b.currency || '';
    const unit = v.unitText || '';
    if (typeof v === 'number' || typeof v === 'string') return clean(cur + ' ' + v + ' ' + unit, 100);
    const mn = v.minValue != null ? v.minValue : v.value;
    const mx = v.maxValue != null ? v.maxValue : v.value;
    if (mn != null && mx != null && mn !== mx) return clean(cur + ' ' + mn + ' - ' + mx + ' ' + unit, 100);
    if (mn != null) return clean(cur + ' ' + mn + ' ' + unit, 100);
    return null;
  };
  const jsonLd = [];
  document.querySelectorAll('script[type="application/ld+json"]').forEach((s) => {
    try {
      const data = JSON.parse(s.textContent || '');
      const visit = (obj) => {
        if (!obj || typeof obj !== 'object') return;
        if (Array.isArray(obj)) { obj.forEach(visit); return; }
        const t = obj['@type'];
        const types = Array.isArray(t) ? t : [t];
        if (types.includes('JobPosting')) jsonLd.push(obj);
        if (obj['@graph']) visit(obj['@graph']);
      };
      visit(data);
    } catch (e) {}
  });
  jsonLd.forEach((obj) => {
    const id = obj.identifier && (typeof obj.identifier === 'string' ? obj.identifier : obj.identifier.value);
    const txt = strip(obj.description || '');
    const org = obj.hiringOrganization;
    const company = org && typeof org === 'object' ? org.name : org;
    add({
      external_id: id != null ? String(id) : null,
      url: obj.url || obj.applyUrl || obj.sameAs || null,
      title: clean(obj.title, 200) || null,
      company: clean(company, 160) || null,
      location_text: locText(obj.jobLocation) || locText(obj.applicantLocationRequirements) || null,
      salary_raw: salaryText(obj.baseSalary),
      work_mode: String(obj.jobLocationType || '').toUpperCase().includes('TELECOMMUTE') ? 'remote' : inferMode(txt),
      text: txt,
      posted_at: obj.datePosted || null,
      application_deadline: obj.validThrough || null,
      extraction: 'jsonld',
    });
  });
  if (!jobs.length) {
    const anchors = Array.from(document.querySelectorAll('a[href]'));
    for (const a of anchors) {
      if (jobs.length >= 20) break;
      const href = abs(a.getAttribute('href') || '');
      if (!href || href.startsWith('javascript:') || href.startsWith('#')) continue;
      const card = a.closest('article, li, [data-job-id], [data-jk], [data-jobkey], [class*="job" i], [class*="result" i], [class*="card" i]');
      const hrefJob = /(job|vacanc|career|position|viewjob|requisition|\/jobs?\/)/i.test(href);
      if (!card && !hrefJob) continue;
      const container = card || a;
      const linkText = clean(a.innerText || a.getAttribute('aria-label') || '', 200);
      if (/^(back\b|home\b|next\b|previous\b|sign|log\s*in|register|privacy|cookie|menu|search\b|view\b|apply\b|more\b|details\b|see\b)/i.test(linkText)) continue;
      const text = clean(container.innerText || container.textContent || '', 900);
      if (text.length < 20) continue;
      const titleEl = a.querySelector('h1,h2,h3,h4,[class*="title" i]') || container.querySelector('h1,h2,h3,h4,[class*="title" i]');
      const title = clean(titleEl && titleEl.innerText || linkText, 200);
      if (!title) continue;
      const pick = (sel) => {
        const el = container.querySelector(sel);
        return el ? (clean(el.innerText || el.textContent || '', 160) || null) : null;
      };
      const dataId = (card && (card.getAttribute('data-job-id') || card.getAttribute('data-jk')
        || card.getAttribute('data-jobkey') || card.getAttribute('data-id')))
        || a.getAttribute('data-job-id') || a.getAttribute('data-jk') || null;
      const salMatch = text.match(/(?:£|\$|€)\s?[0-9,]+(?:\.[0-9]+)?(?:\s?[-–]\s?(?:£|\$|€)?\s?[0-9,]+)?(?:\s*(?:per\s+year|a\s+year|p\/a|annum))?/i);
      const salary = pick('[class*="salary" i],[class*="pay" i],[data-salary]') || (salMatch ? salMatch[0] : null);
      add({
        external_id: dataId,
        url: href,
        title,
        company: pick('[class*="company" i],[class*="employer" i],[data-company]'),
        location_text: pick('[class*="location" i],[class*="place" i],[data-location]'),
        salary_raw: salary ? clean(salary, 100) : null,
        work_mode: inferMode(text),
        text,
        extraction: 'dom_cards',
      });
    }
  }
  return {
    jobs: jobs.slice(0, 20),
    total_found: jobs.length,
    extraction_method: jobs.length ? (jobs[0].extraction || 'dom_cards') : 'none',
  };
}
"""


_JOB_DETAIL_JS = r"""
() => {
  const clean = (v, n) => String(v || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const textOf = (el) => clean((el && (el.innerText || el.textContent)) || '', 16000);
  const pickText = (sels) => {
    for (const s of sels) {
      const el = document.querySelector(s);
      if (el) { const t = clean(textOf(el), 120); if (t) return t; }
    }
    return null;
  };
  let ld = null;
  document.querySelectorAll('script[type="application/ld+json"]').forEach((s) => {
    try {
      const data = JSON.parse(s.textContent || '');
      const visit = (o) => {
        if (!o || typeof o !== 'object' || ld) return;
        if (Array.isArray(o)) { o.forEach(visit); return; }
        const ts = Array.isArray(o['@type']) ? o['@type'] : [o['@type']];
        if (ts.includes('JobPosting')) ld = o;
        if (o['@graph']) visit(o['@graph']);
      };
      visit(data);
    } catch (e) {}
  });
  const locText = (jl) => {
    if (!jl) return null;
    if (typeof jl === 'string') return clean(jl, 160);
    const a = jl.address || jl;
    if (Array.isArray(a)) return a.map(locText).filter(Boolean).slice(0, 2).join('; ') || null;
    if (typeof a === 'string') return clean(a, 160);
    const parts = [a.addressLocality, a.addressRegion, a.postalCode, a.addressCountry].filter(Boolean);
    return parts.length ? clean(parts.join(', '), 160) : null;
  };
  const salaryText = (b) => {
    if (!b) return null;
    if (typeof b === 'string') return clean(b, 120);
    const v = b.value || b;
    const cur = b.currency || '';
    const unit = v.unitText || '';
    if (typeof v === 'number' || typeof v === 'string') return clean(cur + ' ' + v + ' ' + unit, 120);
    const mn = v.minValue != null ? v.minValue : v.value;
    const mx = v.maxValue != null ? v.maxValue : v.value;
    if (mn != null && mx != null && mn !== mx) return clean(cur + ' ' + mn + ' - ' + mx + ' ' + unit, 120);
    if (mn != null) return clean(cur + ' ' + mn + ' ' + unit, 120);
    return null;
  };
  const bodyText = clean((document.body && document.body.innerText) || '', 16000);
  const descEl = document.querySelector(
    '[class*="job-description" i],[class*="jobDescription" i],#jobDescription,[data-testid*="description" i],'
    + 'article,main');
  let description = descEl ? textOf(descEl) : bodyText;
  if (ld && ld.description) {
    const div = document.createElement('div');
    div.innerHTML = String(ld.description);
    const ldText = clean(div.textContent || '', 16000);
    if (ldText.length > description.length || description.length < 250) description = ldText;
  }
  if (!description || description.length < 250) description = bodyText;
  const heading = document.querySelector('h1');
  const jsonTitle = ld && (ld.title || ld.name);
  const title = clean(jsonTitle || (heading && heading.innerText) || document.title, 220);
  const org = ld && ld.hiringOrganization;
  const company = clean((org && typeof org === 'object' ? org.name : org) || pickText([
    '[class*="company" i],[class*="employer" i],[data-company],[data-testid*="company" i]',
    '[itemprop="hiringOrganization"]', 'a[href*="/company/"]'
  ]), 180);
  const location_text = locText(ld && ld.jobLocation) || locText(ld && ld.applicantLocationRequirements) || pickText([
    '[class*="location" i],[data-testid*="location" i],[itemprop="jobLocation"]'
  ]);
  const salMatch = bodyText.match(/(?:£|\$|€)\s?[0-9][0-9,]*(?:\.\d+)?(?:\s*(?:-|–|to)\s*(?:£|\$|€)?\s?[0-9][0-9,]*)?(?:\s*(?:per\s+year|a\s+year|p\/a|annum|per\s+hour|per\s+day))?/i);
  const salary_raw = salaryText(ld && ld.baseSalary) || pickText([
    '[class*="salary" i],[class*="pay" i],[data-salary],[data-testid*="salary" i]'
  ]) || (salMatch ? clean(salMatch[0], 120) : null);
  let apply_url = null;
  for (const el of Array.from(document.querySelectorAll('a,button'))) {
    const t = clean(el.innerText || el.value || el.getAttribute('aria-label') || '', 80);
    if (/apply|start application|submit application/i.test(t)) {
      const href = el.getAttribute('href');
      if (href && !/^(#|javascript:)/i.test(href)) {
        try { apply_url = new URL(href, location.href).href; } catch (e) {}
        if (apply_url) break;
      }
    }
  }
  const idSource = (ld && ld.identifier && (typeof ld.identifier === 'string' ? ld.identifier : ld.identifier.value)) || null;
  const m = location.href.match(/[?&](?:jk|jobId|job_id|id|requisitionId|reqId|vacancyId)=([A-Za-z0-9_-]{3,48})/)
    || location.href.match(/\/(?:jobs?|vacancies|careers?)\/([A-Za-z0-9_-]{4,48})(?:[/?#]|$)/);
  return {
    url: location.href,
    title: title || null,
    company: company || null,
    location_text: location_text || null,
    salary_raw: salary_raw || null,
    description: description,
    apply_url: apply_url,
    source_job_id: (m && m[1]) || (idSource != null ? String(idSource) : null),
    work_mode: ld && String(ld.jobLocationType || '').toUpperCase().includes('TELECOMMUTE') ? 'remote' : null,
    posted_at: (ld && ld.datePosted) || null,
    application_deadline: (ld && ld.validThrough) || null,
    extraction: ld ? 'jsonld+dom' : 'dom',
  };
}
"""

_STATE_JS = r"""
() => {
  const vals = Array.from(document.querySelectorAll('input,select,textarea'))
    .slice(0, 120).map(e => (e.name || e.id || '') + ':' + (e.type === 'checkbox' || e.type === 'radio' ? (e.checked ? '1' : '0') : String(e.value || '').slice(0, 60)));
  const t = document.body ? String(document.body.innerText || '') : '';
  return location.href + '|' + document.title + '|' + t.length + '|' + vals.join(';') + '|' + t.slice(0, 300);
}
"""

COMPACT_RESPONSE_BYTES = 24_000
COMPACT_ACTION_MAX_BYTES = 2_800
_EVIDENCE_REF_RE = re.compile(r"^ev_[a-z][a-z0-9_]{0,31}_[0-9a-f]{12}$")

# Short, verified portal hints returned only while on that portal host.
PORTAL_PLAYBOOKS: dict[str, dict[str, Any]] = {
    "successfactors": {
        "portal": "SAP SuccessFactors",
        "tips": [
            "SAP UI5 pages may render fields/buttons inside shadow DOM or iframes; call browser_form first for the full field list and profile suggestions.",
            "Use browser_form(autofill=true, employer=..., job_source=...) to fill independent fields in one call; handle dependent selects separately with browser_wait/browser_set.",
            "After Save/Next wait for concrete text/state with browser_wait(text=...) instead of repeated browser_eval polling; verify confirmation page before record_application.",
        ],
    },
    "workday": {
        "portal": "Workday",
        "tips": [
            "Workday flows are multi-page: use browser_snapshot(extract='job') on the advert and browser_form(autofill=true) on each page.",
            "Wait for the next page heading/button text with browser_wait before filling; upload CV with browser_upload and verify upload.confirmed.",
        ],
    },
    "indeed": {
        "portal": "Indeed",
        "tips": [
            "Indeed Smart Apply is an in-page modal: use browser_snapshot(modal_only=true) for wizard questions and browser_form(autofill=true) for mapped fields.",
            "Avoid repeated DOM queries; wait for known confirmation text with browser_wait(text=...).",
        ],
    },
    "reed": {
        "portal": "Reed",
        "tips": [
            "Reed apply wizard is a modal: never close it; use browser_snapshot(modal_only=true) for each question page.",
            "Use browser_form(autofill=true) for profile-mapped answers; verify the attached CV filename before Submit.",
        ],
    },
    "smartrecruiters": {
        "portal": "SmartRecruiters",
        "tips": [
            "One long application form: call browser_form(autofill=true) once to fill all mapped fields, then review only ask_user/dynamic fields.",
            "Upload CV with browser_upload on the file input ref and verify upload.confirmed.",
        ],
    },
    "eploy": {
        "portal": "Eploy",
        "tips": [
            "Long equal-opportunities and availability form: browser_form(autofill=true) fills mapped selects in one call; review unmapped questions manually.",
        ],
    },
    "ashby": {
        "portal": "Ashby",
        "tips": [
            "Ashby forms are React-controlled: use browser_form(autofill=true) (dispatches input/change events) and verify fields_after values; wait for confirmation text.",
        ],
    },
}


def portal_playbook(url: str | None) -> dict[str, Any] | None:
    low = (url or "").lower()
    for key, pb in PORTAL_PLAYBOOKS.items():
        if key in low:
            return pb
    return None


def _json_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))


def compact_payload(data: dict[str, Any], max_bytes: int = COMPACT_RESPONSE_BYTES) -> dict[str, Any]:
    """Keep browser responses under the client truncation boundary.

    The response stays self-contained; when it had to be shortened it reports
    `compacted`, `elements_total` and a hint for fetching focused details
    (browser_snapshot/focus/filter_text or extract="job").
    """
    if _json_size(data) <= max_bytes:
        return data
    out = dict(data)
    orig_elements = len(out.get("elements") or [])
    steps: list[str] = []

    def slim(el: dict[str, Any], opt_n: int = 8, name_n: int = 70) -> dict[str, Any]:
        e = dict(el)
        if isinstance(e.get("name"), str):
            e["name"] = e["name"][:name_n]
        if isinstance(e.get("options"), list) and len(e["options"]) > opt_n:
            e["options"] = e["options"][:opt_n]
            e["options_truncated"] = True
        return e

    if isinstance(out.get("text"), str) and len(out["text"]) > 600:
        out["text"] = out["text"][:600] + "…"
        steps.append("text:600")
    if isinstance(out.get("jobs"), list):
        jobs = []
        for j in out["jobs"][:10]:
            jj = dict(j) if isinstance(j, dict) else j
            if isinstance(jj, dict):
                for k in ("text", "description"):
                    if isinstance(jj.get(k), str) and len(jj[k]) > 600:
                        jj[k] = jj[k][:600] + "…"
            jobs.append(jj)
        out["jobs"] = jobs
        steps.append("jobs:10x600")
    if isinstance(out.get("elements"), list):
        out["elements"] = [slim(e) for e in out["elements"][:90]]
        steps.append("elements:90")
    if _json_size(out) > max_bytes and isinstance(out.get("elements"), list):
        out["elements"] = [slim(e, 4, 45) for e in out["elements"][:50]]
        steps.append("elements:50")
    if _json_size(out) > max_bytes and isinstance(out.get("elements"), list):
        out["elements"] = [
            {k: e.get(k) for k in ("n", "tag", "type", "name", "value") if k in e}
            for e in out["elements"][:30]
        ]
        steps.append("elements:30-min")
    if _json_size(out) > max_bytes:
        out["text"] = ""
        steps.append("text:omitted")
    if _json_size(out) > max_bytes and isinstance(out.get("jobs"), list):
        out["jobs"] = out["jobs"][:5]
        steps.append("jobs:5")
    if _json_size(out) > max_bytes:
        out["elements"] = []
        steps.append("elements:omitted")
    out["compacted"] = True
    out["compaction"] = steps
    out["elements_total"] = orig_elements
    out["details_hint"] = (
        "Response compacted to stay under the client transfer limit; use "
        "browser_snapshot(focus='inputs'|'buttons'|'links', filter_text=..., text_chars=..., "
        "extract='job'|'jobs') or browser_form(autofill=true) for focused details."
    )
    return out


_PAGE_SUMMARY_JS = r"""
() => {
  const clean = (v, n = 200) => String(v || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const visible = (el) => {
    if (!el || !el.isConnected) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden'
        || parseFloat(s.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const roots = [];
  const seenRoots = new Set();
  const walk = (root) => {
    if (!root || seenRoots.has(root)) return;
    seenRoots.add(root);
    roots.push(root);
    let nodes = [];
    try { nodes = Array.from(root.querySelectorAll('*')); } catch (e) { nodes = []; }
    for (const el of nodes) {
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  let inputs = 0, buttons = 0, links = 0, fileInputs = 0;
  const errors = [];
  const errRe = /error|invalid|required|please (?:enter|select|upload|attach|provide|complete)|must |failed|unsupported|not accepted|cannot|fix the following|enter your|select a|choose a/i;
  const addError = (txt) => {
    const t = clean(txt, 200);
    if (!t) return;
    if (errors.some(x => x.toLowerCase() === t.toLowerCase())) return;
    if (errors.length < 8) errors.push(t);
  };
  for (const root of roots) {
    let nodes = [];
    try {
      nodes = Array.from(root.querySelectorAll(
        'input, select, textarea, [contenteditable="true"], button, [role="button"], '
        + 'a[href], [role="alert"], [role="alertdialog"], [aria-live], '
        + '[aria-invalid="true"], [class*="error" i], [id*="error" i], '
        + '[class*="invalid" i], [class*="validation" i], [data-error]'));
    } catch (e) { nodes = []; }
    for (const el of nodes) {
      const tag = el.tagName.toLowerCase();
      const typ = (el.getAttribute('type') || '').toLowerCase();
      if (tag === 'input') {
        if (typ === 'hidden') continue;
        if (typ === 'file') fileInputs += 1;
        if (!visible(el)) continue;
        if (typ === 'submit' || typ === 'button' || typ === 'reset') buttons += 1;
        else inputs += 1;
        continue;
      }
      if (tag === 'select' || tag === 'textarea'
          || el.getAttribute('contenteditable') === 'true') {
        if (visible(el)) inputs += 1;
        continue;
      }
      if (tag === 'button' || el.getAttribute('role') === 'button') {
        if (visible(el)) buttons += 1;
        continue;
      }
      if (tag === 'a' && el.hasAttribute('href')) {
        if (visible(el)) links += 1;
        continue;
      }
      const role = (el.getAttribute('role') || '').toLowerCase();
      const live = (el.getAttribute('aria-live') || '').toLowerCase();
      const attr = (el.getAttribute('class') || '') + ' ' + (el.id || '')
        + ' ' + (el.getAttribute('data-error') || '');
      if (!visible(el)) continue;
      const txt = clean(el.innerText || el.textContent
                       || el.getAttribute('aria-label') || '', 220);
      if (!txt) continue;
      const explicitlyInvalid = el.getAttribute('aria-invalid') === 'true';
      if (role === 'alert' || role === 'alertdialog' || live === 'assertive'
          || explicitlyInvalid || errRe.test(txt)
          || (/error|invalid|validation/i.test(attr) && errRe.test(txt))) {
        addError(txt);
      }
    }
    try {
      root.querySelectorAll('input, select, textarea').forEach(el => {
        if (el.getAttribute('aria-invalid') !== 'true') return;
        let t = clean(el.validationMessage || el.getAttribute('data-error-message') || '', 200);
        if (!t) {
          const ids = (el.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
          const parts = ids.map(id => {
            const d = root.getElementById ? root.getElementById(id) : document.getElementById(id);
            return d ? clean(d.innerText || d.textContent || '', 120) : '';
          }).filter(Boolean);
          t = parts.join(' ').slice(0, 200);
        }
        if (t) addError(t);
      });
    } catch (e) {}
  }
  let textChars = 0;
  try {
    textChars = ((document.body && document.body.innerText) || '')
      .replace(/\s+/g, ' ').trim().length;
  } catch (e) {}
  return {
    inputs, buttons, links, file_inputs: fileInputs,
    validation_errors: errors.slice(0, 5),
    validation_error_count: errors.length,
    text_chars: textChars,
  };
}
"""


_CONFIRMATION_JS = r"""
() => {
  const clean = (v, n = 12000) => String(v || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const text = clean((document.body && document.body.innerText) || '');
  const patterns = [
    /application\s+(?:is\s+)?(?:complete|completed|submitted|received)/i,
    /(?:your\s+)?application\s+has\s+been\s+(?:submitted|received|sent)/i,
    /thank\s+you\s+for\s+(?:applying|your\s+application|your\s+interest)/i,
    /(?:submitted|applied)\s+successfully/i,
    /successfully\s+(?:submitted|applied)/i,
    /we(?:'ve|\s+have)\s+received\s+your\s+application/i,
    /confirmation\s+(?:number|id|reference)/i,
  ];
  const matches = [];
  const lower = text.toLowerCase();
  for (const re of patterns) {
    const m = text.match(re);
    if (!m) continue;
    const idx = lower.indexOf(m[0].toLowerCase());
    if (idx >= 0) matches.push({idx, len: m[0].length});
  }
  if (!matches.length) return {confirmed: false};
  matches.sort((a, b) => a.idx - b.idx);
  const first = matches[0];
  const last = matches[matches.length - 1];
  let start = Math.max(0, first.idx - 40);
  let end = Math.min(text.length, last.idx + last.len + 180);
  if (last.idx - first.idx > 400) {
    start = Math.max(0, last.idx - 60);
    end = Math.min(text.length, last.idx + last.len + 200);
  }
  let snippet = text.slice(start, end).trim();
  if (snippet.length > 600) snippet = snippet.slice(0, 600);
  const refMatch = text.match(
    /\b(?:reference|ref|confirmation)\s*(?:number|no\.?|id|code|#)?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-\/]{2,31})\b/i)
    || text.match(/\bapplication\s+(?:number|no\.?|id|code|#)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-\/]{2,31})\b/i);
  return {
    confirmed: true,
    text: snippet,
    reference: refMatch ? refMatch[1] : null,
    url: location.href,
    title: document.title || '',
  };
}
"""


_INSPECT_FORM_JS = r"""
(arg) => {
  arg = arg || {};
  const offset = Number.isFinite(arg.offset) ? arg.offset : 0;
  const includeOptions = arg.include_options !== false;
  const maxOptions = Number.isFinite(arg.max_options) ? arg.max_options : 40;
  const maxControls = 400;
  const clean = (v, n = 160) => String(v == null ? '' : v).replace(/\s+/g, ' ').trim().slice(0, n);
  const visible = (el) => {
    if (!el || !el.isConnected) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden'
        || parseFloat(s.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const cssEscape = (s) => {
    if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(String(s));
    return String(s).replace(/[^a-zA-Z0-9_-]/g, (c) => '\\' + c);
  };
  const selectorFor = (el, root) => {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) {
      const q = '#' + cssEscape(el.id);
      try { if (root.querySelectorAll && root.querySelectorAll(q).length === 1) return q; } catch (e) {}
    }
    for (const attr of ['data-testid', 'data-test', 'data-automation-id', 'data-qa', 'data-wr-ref']) {
      const v = el.getAttribute(attr);
      if (!v) continue;
      const q = '[' + attr + '="' + String(v).replace(/"/g, '\\"') + '"]';
      try { if (root.querySelectorAll && root.querySelectorAll(q).length === 1) return q; } catch (e) {}
    }
    const name = el.getAttribute('name');
    const typ = el.getAttribute('type');
    if (name) {
      let q = el.tagName.toLowerCase() + '[name="' + String(name).replace(/"/g, '\\"') + '"]';
      if (typ) q += '[type="' + String(typ).replace(/"/g, '\\"') + '"]';
      try { if (root.querySelectorAll && root.querySelectorAll(q).length === 1) return q; } catch (e) {}
    }
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== root && cur !== document.documentElement) {
      let idx = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName === cur.tagName) idx += 1;
        sib = sib.previousElementSibling;
      }
      parts.unshift(cur.tagName.toLowerCase() + ':nth-of-type(' + idx + ')');
      cur = cur.parentElement;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  };
  const labelFor = (el, root) => {
    let t = el.getAttribute('aria-label') || '';
    if (!t) {
      const lb = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
      const parts = lb.map(id => {
        const d = root.getElementById ? root.getElementById(id) : document.getElementById(id);
        return d ? (d.innerText || d.textContent || '') : '';
      }).filter(Boolean);
      if (parts.length) t = parts.join(' ');
    }
    if (!t && el.id) {
      try {
        const l = root.querySelector('label[for="' + cssEscape(el.id) + '"]');
        if (l) t = l.innerText || l.textContent || '';
      } catch (e) {}
    }
    if (!t && el.closest) {
      const wrap = el.closest('label');
      if (wrap) {
        const clone = wrap.cloneNode(true);
        clone.querySelectorAll('input, select, textarea, button').forEach(x => x.remove());
        t = clone.innerText || clone.textContent || '';
      }
    }
    if (!t) t = el.getAttribute('placeholder') || el.getAttribute('title') || '';
    if (!t && el.parentElement) {
      const prev = el.parentElement.querySelector(':scope > label');
      if (prev) t = prev.innerText || prev.textContent || '';
    }
    return clean(t, 120);
  };
  const cssSel = 'input, select, textarea, [contenteditable="true"], [role="combobox"], '
    + 'button, [role="button"], [data-dropzone], [class*="dropzone" i], '
    + '[class*="drop-area" i], [data-testid*="drop" i]';
  const roots = [];
  const seenRoots = new Set();
  const closedHosts = [];
  const addRoot = (root, shadowPath) => {
    if (!root || seenRoots.has(root)) return;
    seenRoots.add(root);
    roots.push({root, shadowPath});
    let nodes = [];
    try { nodes = Array.from(root.querySelectorAll('*')); } catch (e) { nodes = []; }
    for (const el of nodes) {
      if (el.shadowRoot) {
        addRoot(el.shadowRoot, shadowPath.concat([selectorFor(el, root)]));
      } else if ((el.tagName.includes('-') && el.childElementCount === 0)
                 || el.hasAttribute('data-closed-shadow')) {
        closedHosts.push({tag: el.tagName.toLowerCase(),
                          selector: selectorFor(el, root), shadow_path: shadowPath.slice()});
      }
    }
  };
  addRoot(document, []);
  let nextRef = offset;
  const controls = [];
  const validation = [];
  const seenEls = new Map();
  const errorElements = [];
  const errorById = new Map();
  const errRe = /error|invalid|required|please (?:enter|select|upload|attach|provide|complete)|must |failed|unsupported|not accepted|cannot|fix the following|enter your|select a|choose a/i;
  const ensureRef = (el) => {
    let n = parseInt(el.getAttribute('data-wr-n') || '', 10);
    if (!Number.isFinite(n)) {
      n = nextRef++;
      el.setAttribute('data-wr-n', String(n));
    } else if (n >= nextRef) {
      nextRef = n + 1;
    }
    return n;
  };
  const dataTest = (el) => el.getAttribute('data-testid') || el.getAttribute('data-test')
    || el.getAttribute('data-test-id') || el.getAttribute('data-automation-id')
    || el.getAttribute('data-qa') || null;
  const optionsFor = (el, root) => {
    let raw = [];
    let selectedValues = [];
    if (el.tagName === 'SELECT') {
      raw = Array.from(el.options || []);
      selectedValues = Array.from(el.selectedOptions || []).map(o => clean(o.value || '', 90));
    } else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox') {
      const ids = (el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || '')
        .split(/\s+/).filter(Boolean);
      let list = null;
      for (const id of ids) {
        list = (root.getElementById ? root.getElementById(id) : document.getElementById(id)) || list;
        if (list) break;
      }
      if (!list) {
        let n = el.nextElementSibling;
        while (n && !list) {
          if (n.getAttribute('role') === 'listbox'
              || (n.querySelector && n.querySelector('[role="option"]'))) list = n;
          n = n.nextElementSibling;
        }
      }
      if (list) raw = Array.from(list.querySelectorAll('[role="option"], option'));
      selectedValues = raw.filter(o => o.getAttribute
        && o.getAttribute('aria-selected') === 'true')
        .map(o => clean(o.getAttribute('data-value') || o.value || o.textContent || '', 90));
    }
    const total = raw.length;
    const out = [];
    if (includeOptions) {
      for (const o of raw.slice(0, maxOptions)) {
        const rawVal = o.tagName === 'OPTION'
          ? (o.value != null ? o.value : (o.getAttribute('value') || o.textContent || ''))
          : (o.getAttribute('data-value') || o.getAttribute('value')
             || o.getAttribute('aria-valuetext') || o.textContent || '');
        const opt = {
          label: clean(o.label || o.textContent || o.innerText || '', 90),
          value: clean(rawVal, 90),
        };
        if (o.disabled || o.getAttribute('aria-disabled') === 'true') opt.disabled = true;
        if ((o.tagName === 'OPTION' ? !!o.selected
          : (o.getAttribute('aria-selected') === 'true'))) opt.selected = true;
        out.push(opt);
      }
    }
    return {options: out, options_total: total,
            options_truncated: includeOptions ? Math.max(0, total - out.length) : 0,
            selected_values: selectedValues};
  };
  // Index visible validation-error elements first so controls can link to them.
  for (const {root, shadowPath} of roots) {
    let nodes = [];
    try {
      nodes = Array.from(root.querySelectorAll(
        '[role="alert"], [role="alertdialog"], [aria-live="assertive"], [aria-live="polite"], '
        + '[class*="error" i], [id*="error" i], [class*="invalid" i], '
        + '[class*="validation" i], [data-error]'));
    } catch (e) { nodes = []; }
    for (const el of nodes) {
      if (!visible(el)) continue;
      const tag = el.tagName.toLowerCase();
      if (tag === 'input' || tag === 'select' || tag === 'textarea' || tag === 'button') continue;
      const txt = clean(el.innerText || el.textContent || el.getAttribute('aria-label') || '', 220);
      if (!txt || !errRe.test(txt)) continue;
      const role = (el.getAttribute('role') || '').toLowerCase();
      const live = (el.getAttribute('aria-live') || '').toLowerCase();
      const attr = (el.getAttribute('class') || '') + ' ' + (el.id || '') + ' '
        + (el.getAttribute('data-error') || '');
      if (role === 'alert' || role === 'alertdialog' || live === 'assertive'
          || errRe.test(txt) || /error|invalid|validation/i.test(attr)) {
        const rec = {text: txt.slice(0, 180), id: el.id || null,
                     selector: selectorFor(el, root), shadow_path: shadowPath.slice(),
                     field_ref: null};
        errorElements.push(rec);
        if (rec.id) errorById.set(rec.id, rec.text);
      }
    }
  }
  for (const {root, shadowPath} of roots) {
    let nodes = [];
    try { nodes = Array.from(root.querySelectorAll(cssSel)); } catch (e) { nodes = []; }
    // Visible drag/drop/upload panels that are not covered by class/test attribute selectors.
    try {
      for (const el of Array.from(root.querySelectorAll('div, section, label, p, span'))) {
        if (nodes.includes(el) || !visible(el)) continue;
        const txt = clean(el.innerText || el.textContent || '', 120).toLowerCase();
        if (txt && txt.length <= 100
            && /(drag|drop|upload|attach).*(cv|file|resume)|dropzone|drop area/.test(txt)
            && !el.querySelector('input, select, textarea, button')) {
          nodes.push(el);
        }
      }
    } catch (e) {}
    for (const el of nodes) {
      if (controls.length >= maxControls) break;
      const tag = el.tagName.toLowerCase();
      const role = (el.getAttribute('role') || '').toLowerCase();
      const typ = (el.getAttribute('type') || '').toLowerCase();
      const classLow = (el.getAttribute('class') || '').toLowerCase();
      const dtLow = (el.getAttribute('data-testid') || '').toLowerCase();
      const isDrop = el.hasAttribute('data-dropzone') || classLow.includes('dropzone')
        || classLow.includes('drop-area') || dtLow.includes('drop')
        || ((tag === 'div' || tag === 'section' || tag === 'label' || tag === 'p' || tag === 'span')
            && !el.querySelector('input, select, textarea, button')
            && /(drag|drop|upload|attach)/i.test(el.innerText || el.textContent || ''));
      if (tag === 'input') {
        if (typ === 'hidden') continue;
        if (!visible(el) && typ !== 'file') continue;
      } else if (tag === 'select' || tag === 'textarea'
                 || el.getAttribute('contenteditable') === 'true' || role === 'combobox') {
        if (!visible(el)) continue;
      } else if (tag === 'button' || role === 'button') {
        if (!visible(el)) continue;
      } else if (isDrop) {
        if (!visible(el)) continue;
      } else {
        continue;
      }
      if (seenEls.has(el)) continue;
      let kind = 'input';
      if (tag === 'select') kind = 'select';
      else if (tag === 'textarea') kind = 'textarea';
      else if (tag === 'input' && typ === 'file') kind = 'file';
      else if (tag === 'input' && typ === 'checkbox') kind = 'checkbox';
      else if (tag === 'input' && typ === 'radio') kind = 'radio';
      else if (tag === 'input' && ['submit', 'button', 'reset', 'image'].includes(typ)) kind = 'button';
      else if (tag === 'button' || role === 'button') kind = 'button';
      else if (role === 'combobox') kind = 'combobox';
      else if (el.getAttribute('contenteditable') === 'true') kind = 'contenteditable';
      else if (isDrop) kind = 'dropzone';
      const n = ensureRef(el);
      const label = kind === 'button'
        ? clean(el.innerText || el.getAttribute('aria-label') || el.value || '', 120)
        : labelFor(el, root);
      const name = el.getAttribute('name') || null;
      const id = el.id || null;
      const dt = dataTest(el);
      const auto = (el.getAttribute('autocomplete') || '').toLowerCase();
      const sens = typ === 'password'
        || /password|passcode|token|secret|otp|cvv|cvc|security.?answer/i.test(
          [name, id, auto, label, dt].filter(Boolean).join(' '))
        || auto.includes('one-time-code');
      let value = null;
      let checked = null;
      if (kind === 'checkbox' || kind === 'radio') {
        checked = !!el.checked;
        value = sens ? null : clean(el.value || '', 80);
      }
      else if (kind === 'select') value = sens ? null : clean(el.value || '', 160);
      else if (kind === 'combobox') value = sens ? null : clean(
        el.getAttribute('data-value') || el.getAttribute('aria-valuetext')
        || el.value || el.textContent || '', 160);
      else if (tag === 'input' || tag === 'textarea'
               || el.getAttribute('contenteditable') === 'true') {
        value = sens ? null : clean(el.value != null ? el.value : el.textContent || '', 160);
      }
      let error = null;
      const describedIds = (el.getAttribute('aria-describedby') || el.getAttribute('aria-errormessage') || '')
        .split(/\s+/).filter(Boolean);
      for (const eid of describedIds) {
        if (errorById.has(eid)) { error = errorById.get(eid); break; }
        const d = root.getElementById ? root.getElementById(eid) : document.getElementById(eid);
        if (d) {
          const t = clean(d.innerText || d.textContent || '', 180);
          if (t && errRe.test(t)) { error = t; break; }
        }
      }
      if (!error && el.getAttribute('aria-invalid') === 'true') {
        const vm = clean(el.validationMessage || el.getAttribute('data-error-message') || '', 180);
        if (vm) error = vm;
      }
      let entryType = typ;
      if (!entryType) {
        if (kind === 'select') entryType = 'select';
        else if (kind === 'combobox') entryType = 'combobox';
        else if (kind === 'textarea') entryType = 'textarea';
        else if (kind === 'button') {
          entryType = (tag === 'button' && el.closest('form')) ? 'submit' : 'button';
        } else if (kind === 'input' || kind === 'contenteditable') entryType = 'text';
      }
      const entry = {
        ref: n, kind, type: entryType || kind,
        label: label || null,
        required: !!(el.required || el.getAttribute('aria-required') === 'true'),
        disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
        selector: selectorFor(el, root),
      };
      if (name) entry.name = name;
      if (id) entry.id = id;
      if (dt) entry.data_test = dt;
      if (value !== null) entry.value = value;
      if (checked !== null) entry.checked = checked;
      if (shadowPath.length) entry.shadow_path = shadowPath.slice();
      if (error) entry.error = error;
      if (sens) entry.sensitive = true;
      if (kind === 'button') {
        const txt = (label || '').toLowerCase();
        let purpose = 'other';
        if (/submit|apply|send|confirm|finish|complete/.test(txt)
            || entryType === 'submit'
            || (tag === 'button' && !el.getAttribute('type') && el.closest('form'))) {
          purpose = 'submit';
        } else if (/next|continue/.test(txt)) purpose = 'next';
        else if (/back|previous/.test(txt)) purpose = 'back';
        else if (/save/.test(txt)) purpose = 'save';
        else if (/upload|choose/.test(txt)) purpose = 'upload';
        else if (/primary/.test(classLow)) purpose = 'primary';
        entry.purpose = purpose;
      }
      if (kind === 'file' || kind === 'dropzone') {
        const accept = el.getAttribute('accept');
        if (accept) entry.accept = accept;
        if (el.multiple || el.hasAttribute('multiple')) entry.multiple = true;
        if (tag === 'input' && !visible(el)) entry.hidden = true;
      }
      if (kind === 'select' || kind === 'combobox') {
        const oi = optionsFor(el, root);
        entry.options_total = oi.options_total;
        if (oi.options_truncated) entry.options_truncated = oi.options_truncated;
        if (oi.selected_values && oi.selected_values.length) {
          entry.selected_values = oi.selected_values;
        }
        if (includeOptions) entry.options = oi.options;
      }
      controls.push(entry);
      seenEls.set(el, entry);
    }
  }
  // Link error rows to controls where possible, then include control-embedded errors.
  for (const err of errorElements) {
    for (const {root} of roots) {
      let linked = [];
      try {
        linked = Array.from(root.querySelectorAll('[aria-describedby], [aria-errormessage]'));
      } catch (e) { linked = []; }
      for (const el of linked) {
        const ids = (el.getAttribute('aria-describedby') || el.getAttribute('aria-errormessage') || '')
          .split(/\s+/).filter(Boolean);
        if (err.id && ids.includes(err.id) && seenEls.has(el)) {
          err.field_ref = seenEls.get(el).ref;
          break;
        }
      }
      if (err.field_ref != null) break;
    }
    if (validation.length < 60 && !validation.some(v => v.text === err.text && v.selector === err.selector)) {
      validation.push(err);
    }
  }
  for (const c of controls) {
    if (!c.error) continue;
    if (validation.length < 60 && !validation.some(v => v.text === c.error)) {
      validation.push({text: c.error, id: null, selector: c.selector,
                       shadow_path: c.shadow_path.slice(), field_ref: c.ref});
    }
  }
  return {
    url: location.href, title: document.title || '',
    controls, validation_errors: validation, closed_shadow_hosts: closedHosts,
    next_ref: nextRef, truncated_controls: controls.length >= maxControls,
  };
}
"""

FORM_INSPECT_MAX_BYTES = 7_800
EXTRACT_CARDS_MAX_BYTES = 5_800


_EXTRACT_CARDS_JS = r"""
(arg) => {
  arg = arg || {};
  const offset = Number.isFinite(arg.offset) ? arg.offset : 0;
  let nextRef = offset;
  const frameId = Number.isFinite(arg.frame_id) ? arg.frame_id : 0;
  const clean = (v, n = 200) => String(v == null ? '' : v).replace(/\s+/g, ' ').trim().slice(0, n);
  const visible = (el) => {
    if (!el || !el.isConnected) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden'
        || parseFloat(s.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const cssEscape = (s) => {
    if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(String(s));
    return String(s).replace(/[^a-zA-Z0-9_-]/g, (c) => '\\' + c);
  };
  const selectorFor = (el, root) => {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) {
      const q = '#' + cssEscape(el.id);
      try { if (root.querySelectorAll && root.querySelectorAll(q).length === 1) return q; } catch (e) {}
    }
    for (const attr of ['data-testid', 'data-test', 'data-automation-id', 'data-qa']) {
      const v = el.getAttribute(attr);
      if (!v) continue;
      const q = '[' + attr + '="' + String(v).replace(/"/g, '\\"') + '"]';
      try { if (root.querySelectorAll && root.querySelectorAll(q).length === 1) return q; } catch (e) {}
    }
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== root && cur !== document.documentElement) {
      let idx = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName === cur.tagName) idx += 1;
        sib = sib.previousElementSibling;
      }
      parts.unshift(cur.tagName.toLowerCase() + ':nth-of-type(' + idx + ')');
      cur = cur.parentElement;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  };
  const roots = [];
  const seenRoots = new Set();
  const addRoot = (root, shadowPath) => {
    if (!root || seenRoots.has(root)) return;
    seenRoots.add(root);
    roots.push({root, shadowPath});
    let nodes = [];
    try { nodes = Array.from(root.querySelectorAll('*')); } catch (e) { nodes = []; }
    for (const el of nodes) {
      if (el.shadowRoot) addRoot(el.shadowRoot, shadowPath.concat([selectorFor(el, root)]));
    }
  };
  addRoot(document, []);
  const canonical = (raw) => {
    try {
      const u = new URL(raw, location.href);
      u.hash = '';
      for (const k of ['utm_source', 'utm_medium', 'utm_campaign', 'utm_term',
                       'utm_content', 'trk', 'from', 'src', 'ref', 'search_id', 'locationHash']) {
        u.searchParams.delete(k);
      }
      return u.href;
    } catch (e) {
      return String(raw || '');
    }
  };
  const textOf = (el, n = 180) => clean(el && (el.innerText || el.textContent
    || el.getAttribute('content') || ''), n);
  const pick = (card, selector) => {
    if (!card) return null;
    try { return card.querySelector(selector); } catch (e) { return null; }
  };
  const fieldText = (card, selectors) => {
    for (const sel of selectors) {
      const el = pick(card, sel);
      const t = textOf(el, 180);
      if (t) return t;
    }
    return '';
  };
  const attrOf = (card, a, attrs) => {
    for (const el of [card, a]) {
      for (const attr of attrs) {
        const v = el && el.getAttribute(attr);
        if (v) return clean(v, 80);
      }
    }
    return null;
  };
  const parseIds = (card, a, href, rawText) => {
    let sourceId = attrOf(card, a, [
      'data-job-id', 'data-jobkey', 'data-jk', 'data-source-job-id', 'data-jobid', 'data-id',
    ]);
    if (!sourceId && card && card.getAttribute) {
      const mcid = String(card.getAttribute('id') || '').match(/^job-item-(\d{4,})$/i);
      if (mcid) sourceId = clean(mcid[1], 60);
    }
    let reqId = attrOf(card, a, [
      'data-requisition-id', 'data-req-id', 'data-requisition', 'data-requisitionid',
    ]);
    const domLabelTexts = [];
    for (const sel of [
      '[class*="job-id" i]', '[data-testid*="job-id" i]',
      '[class*="requisition" i]', '[data-testid*="requisition" i]',
      '[data-automation-id*="requisition" i]', '[data-automation-id*="jobPostingId" i]',
    ]) {
      const t = textOf(pick(card, sel), 120);
      if (t) domLabelTexts.push(t);
    }
    const applyLabels = (t) => {
      // Strong labels may omit the colon; ambiguous "ref/reference" require an
      // explicit separator and a full word boundary so prose fragments never match.
      let m = t.match(/(?:^|[^A-Za-z])(?:job\s*id|posting\s*id|vacancy\s*id)(?![A-Za-z])\s*(?:[:#\-]\s*|\s+)([A-Za-z0-9][A-Za-z0-9_\/\-]{1,40})/i);
      if (!m) m = t.match(/(?:^|[^A-Za-z])(?:reference|ref)(?![A-Za-z])\s*[:#\-]\s*([A-Za-z0-9][A-Za-z0-9_\/\-]{1,40})/i);
      if (m && !sourceId) sourceId = clean(m[1], 60);
      let m2 = t.match(/(?:^|[^A-Za-z])(?:job\s+)?requisition(?:\s*(?:id|number|no\.?))?(?![A-Za-z])\s*[:#\-]?\s*([A-Za-z0-9][A-Za-z0-9_\/\-]{1,40})/i);
      if (m2 && !reqId) reqId = clean(m2[1], 60);
      if (!reqId) {
        const m3 = t.match(/(?:^|[^A-Za-z])(?:stellen)?referenz(?:nummer)?(?![A-Za-z])\s*[:#\-]\s*(\d{3,})/i);
        if (m3) reqId = clean(m3[1], 60);
      }
    };
    // Explicit DOM label elements outrank URL-derived fallbacks (e.g. Job ID: JOB-778).
    for (const t of domLabelTexts) applyLabels(t);
    // URL/path IDs come FIRST for known boards/ATS: a canonical numeric ID in
    // the URL must outrank ambiguous label fragments in German prose
    // ("Stellenreferenznummer: ..." previously yielded source_job_id="erenznummer").
    try {
      const u = new URL(href);
      const host = u.hostname.toLowerCase();
      const sourceKeys = ['jk', 'jobId', 'job_id', 'jobid', 'jl', 'id', 'vacancyId', 'vacancy_id', 'gh_jid', 'ashby_jid'];
      for (const k of sourceKeys) {
        const v = u.searchParams.get(k);
        if (v && !sourceId) sourceId = clean(v, 60);
      }
      for (const k of ['requisitionId', 'reqId', 'req_id', 'career_job_req_id']) {
        const v = u.searchParams.get(k);
        if (v && !reqId) reqId = clean(v, 60);
      }
      // Path-based IDs only for known job boards/ATS; a generic site's
      // /jobs/778899 path is NOT assumed to be a source job ID (unknown stays unknown).
      const knownPathHost = /(?:^|\.)(?:reed\.co\.uk|linkedin\.com|myworkdayjobs\.com|smartrecruiters\.com|cv-library\.co\.uk|totaljobs\.com|rigzone\.com|lever\.co|ashbyhq\.com|greenhouse\.io|eploy\.net|halliburton\.com|bakerhughes\.com|slb\.com|airswift\.com|nesfircroft\.com|successfactors\.[a-z.]+)$/.test(host);
      if (knownPathHost) {
        const segs = u.pathname.split('/').filter(Boolean);
        for (let i = segs.length - 1; i >= 0; i--) {
          const s = decodeURIComponent(segs[i]);
          // Requisition embedded at end of a slug: Tender-Engineer_R0032767 / Job-Name-R175014
          let mreq = s.match(/(?:^|[_-])((?:R|REQ[-_]?|JR)\d{3,})$/i);
          if (mreq) {
            const val = clean(mreq[1], 60);
            if (!reqId) reqId = val;
            if (!sourceId && !/myworkdayjobs\.com$|bakerhughes\.com$/.test(host)) sourceId = val;
          }
          // Job-board / ATS numeric prefix segment: 1298075_MWD_Specialist
          let mnum = s.match(/^(\d{4,})[_-]/);
          if (mnum && !sourceId && /(?:rigzone|totaljobs|cv-library|halliburton|bakerhughes|reed|linkedin)\./.test(host)) {
            sourceId = clean(mnum[1], 60);
          }
          if (!sourceId && /(?:^|\.)totaljobs\.com$/.test(host)) {
            const mjob = s.match(/-job(\d{4,})$/i);
            if (mjob) sourceId = clean(mjob[1], 60);
          }
          // Airswift / NES Fircroft job cards: /jobs/<slug>-<numeric-id> or /job/<slug>-<numeric-id>
          if (/(?:^|\.)(?:airswift|nesfircroft)\.com$/.test(host) && !sourceId) {
            const mtail = s.match(/-(\d{4,})$/);
            if (mtail) sourceId = clean(mtail[1], 60);
          }
          if (/^\d{4,}$/.test(s) && !sourceId) sourceId = clean(s, 60);
          if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(s) && !sourceId) {
            sourceId = clean(s, 60);
          }
        }
      }
    } catch (e) {}
    // Free-text labels are a last-resort fallback after URL/attribute IDs.
    if (rawText) applyLabels(clean(rawText, 900));
    return {source_job_id: sourceId || null, requisition_id: reqId || null};
  };
  const extractLabeledValue = (text, labels) => {
    for (const label of labels) {
      const re = new RegExp(
        label + '\\s*(?::|-)?\\s*([^\\n]{1,90}?)(?=\\s+(?:locations?|time\\s+type|job\\s+requisition|'
        + 'job\\s+family|remote\\s+type|work\\s+mode|posted|posting|apply|save|share|R\\d{3,}|'
        + 'JR\\d{3,}|\\d+\\s+Locations)\\b|$)',
        'i',
      );
      const m = String(text || '').match(re);
      if (m && clean(m[1], 70)) return clean(m[1], 70);
    }
    return null;
  };
  const normalizeWorkModes = (raw) => {
    let s = clean(raw, 160).toLowerCase();
    // Remove label words so "remote type" is never mistaken for the value "remote".
    s = s.replace(/\b(?:remote\s+type|work\s+mode|workplace\s+type|work\s+arrangement|location\s+type)\b/g, ' ');
    s = s.replace(/\b(?:no|not|without|unable\s+to\s+offer)\s+(?:remote|hybrid|on[- ]?site|offshore|field)\b/g, ' ');
    const modes = [];
    const add = (m) => { if (m && !modes.includes(m)) modes.push(m); };
    if (/\bhybrid\b/.test(s)) add('hybrid');
    if (/\bremote\b|work\s+from\s+home|\bwfh\b|telecommute/.test(s)) add('remote');
    if (/\bon[- ]?site\b|\bonsite\b|office[- ]based|in[- ]office|\bsite[- ]based\b/.test(s)) add('onsite');
    if (/\boffshore\b/.test(s)) add('offshore');
    if (/\bonshore\b|field[- ]based/.test(s)) add('field');
    const rotation = /(?:^|[^a-z])(fifo|fly[-\s]?in[-\s]?fly[-\s]?out)(?:[^a-z]|$)/.test(s) ? 'fifo'
      : /\bresidential\b|\blocal resident\b|\bno rotation\b/.test(s) ? 'residential'
      : /\b(?:rotational|rotation|rota)\b|\b\d{1,2}\s*\/\s*\d{1,2}\b|\b\d{1,2}\s*(?:weeks?|days?)\s+on\b/.test(s) ? 'rotation'
      : null;
    return {modes, rotation};
  };
  const detectWorkMode = (card, a) => {
    const explicitAttr = attrOf(card, a, ['data-work-mode', 'data-workmode', 'data-remote']);
    const text = textOf(card, 1600) || '';
    const labeled = extractLabeledValue(text, [
      'remote\\s+type', 'work\\s+mode', 'mode\\s+of\\s+working', 'workplace\\s+type', 'work\\s+arrangement', 'location\\s+type',
    ]);
    let parsed;
    if (explicitAttr) {
      const lowAttr = String(explicitAttr).toLowerCase();
      const attrRaw = ['true', 'yes', '1'].includes(lowAttr) ? 'remote'
        : ['false', 'no', '0'].includes(lowAttr) ? '' : explicitAttr;
      parsed = normalizeWorkModes(attrRaw);
    } else if (labeled) {
      parsed = normalizeWorkModes(labeled);
    } else {
      // Conservative generic scan: only clear role-work-mode phrases, never a bare
      // "remote" word from arbitrary description text.
      const cleaned = text.replace(/\b(?:remote\s+type|work\s+mode|workplace\s+type|work\s+arrangement|location\s+type)\b/gi, ' ');
      const modes = [];
      const add = (m) => { if (m && !modes.includes(m)) modes.push(m); };
      if (/\bhybrid\s+(?:role|working|work|position|arrangement)\b|\bhybrid\s*\/\s*remote\b|(?:^|[-–|,]\s*)hybrid\b/i.test(cleaned)) add('hybrid');
      if (/\b(?:fully\s+remote|remote\s+(?:[a-z][a-z/-]*\s+){0,3}(?:role|position|job|opportunity|working|work)\b|work(?:ing)?\s+(?:fully\s+)?remote\b|work\s+from\s+home)\b|(?:^|[-–|,]\s*)remote\b/i.test(cleaned)) add('remote');
      if (/\bon[- ]?site\s+(?:role|position|work|based)\b|\bonsite\b|\bsite[- ]based\b|\boffice[- ]based\b|\bin[- ]office\b|(?:^|[-–|,]\s*)on[- ]?site\b/i.test(cleaned)) add('onsite');
      if (/\boffshore\b[^.]{0,45}\b(?:role|rotation|work|survey|geologist|engineer|technician|geotechnical|operations?)\b|\bwork(?:ing)?\s+offshore\b/i.test(cleaned)) add('offshore');
      if (/\bfield[- ]based\b|\bonshore\b/i.test(cleaned)) add('field');
      const rot = /(?:^|[^a-z])(fifo|fly[-\s]?in[-\s]?fly[-\s]?out)(?:[^a-z]|$)/i.test(cleaned) ? 'fifo'
        : /\bresidential\b|\blocal resident\b|\bno rotation\b/i.test(cleaned) ? 'residential'
        : /\b(?:rotational\s+(?:schedule|work|basis|roster)|rotation\s+schedule|field\s+rotations?)\b/i.test(cleaned) ? 'rotation'
        : null;
      parsed = {modes, rotation: rot};
    }
    let rotation = parsed.rotation;
    if (!rotation) {
      rotation = /\b(?:fifo|fly[-\s]?in[-\s]?fly[-\s]?out)\b/i.test(text) ? 'fifo'
        : /\b(?:no rotation|residential|live locally)\b/i.test(text) ? 'residential'
        : /\b\d{1,2}\s*\/\s*\d{1,2}\b|\b(?:rotational|rotation)\s+(?:schedule|rota|basis|pattern|work)\b|\b\d{1,2}\s*(?:weeks?|days?)\s+on\b/i.test(text) ? 'rotation'
        : null;
    }
    return {
      work_mode: parsed.modes.length === 1 ? parsed.modes[0] : null,
      work_modes: parsed.modes.length > 1 ? parsed.modes : null,
      rotation_pattern: rotation,
    };
  };
  const parsePortalMeta = (container, text, href, frameId, title) => {
    const out = {company: null, location: null};
    let host = '';
    try { host = new URL(href).hostname.toLowerCase(); } catch (e) {}
    if (/(?:^|\.)rigzone\.com$/.test(host)) {
      const holder = container && container.querySelector ? container.querySelector('.holder') : null;
      const src = holder ? String(holder.innerText || '') : String(container.innerText || '');
      let lines = src.split(/\n+/).map(l => clean(l, 180)).filter(Boolean);
      if (lines.length && title && (
        lines[0] === title || title.startsWith(lines[0].slice(0, 40)) || lines[0].startsWith(title.slice(0, 40))
      )) {
        lines = lines.slice(1);
      }
      if (lines.length >= 2) {
        const rawComp = clean(lines[0].replace(/Featured Employer/ig, ''), 120);
        const comp = clean(rawComp, 120);
        const loc = clean(lines[1], 100);
        if (comp && comp.length <= 90 && !/^(posted|date)/i.test(comp)) out.company = comp;
        if (loc && loc.length <= 80 && !/^\d+$/.test(loc) && !/^(posted|date)/i.test(loc)) out.location = loc;
      } else if (lines.length === 1 && /Featured Employer/i.test(lines[0])) {
        out.company = clean(lines[0].replace(/Featured Employer/ig, ''), 120) || null;
      }
    }
    if (/myworkdayjobs\.com$/.test(host)) {
      const locVal = extractLabeledValue(text, ['locations?']);
      const multiLoc = /\b\d+\s+Locations?\b|\bmultiple\s+locations?\b|\bvarious\s+locations?\b/i.test(text)
        || (locVal && /^(?:\d+\s+locations?|multiple\s+locations?|various\s+locations?)$/i.test(locVal));
      if (multiLoc) {
        out.location = 'Multiple Locations';
      } else if (locVal && !/^\d+$/.test(locVal)) {
        out.location = clean(locVal, 100);
      }
      if (!out.location) {
        try {
          const segs = new URL(href).pathname.split('/').filter(Boolean);
          const ji = segs.indexOf('job');
          if (ji >= 0 && segs[ji + 1] && !/^\d+$/.test(segs[ji + 1])) {
            const rawLoc = decodeURIComponent(segs[ji + 1]).replace(/[-_]+/g, ' ').replace(/\s+/g, ' ').trim();
            if (rawLoc && rawLoc.length <= 70 && !/[.!?]/.test(rawLoc)) out.location = rawLoc;
          }
        } catch (e) {}
      }
    }
    if (!out.location && container) {
      // Table/row cards (e.g. Halliburton): a short comma-separated line after the title is the location.
      const lines = String(container.innerText || '').split(/\n+/).map(l => clean(l, 140)).filter(Boolean);
      for (const line of lines.slice(0, 5)) {
        if (/^(?:posted|date|location)\s*:/i.test(line)) continue;
        if (/^[A-Za-z][A-Za-z .'-]{1,40}(?:,\s*[A-Za-z0-9 .'-]{1,35}){1,4}$/.test(line) && line.split(/\s+/).length <= 10) {
          out.location = clean(line, 100);
          break;
        }
      }
    }
    return out;
  };
  const detectContract = (card, a) => {
    const explicit = attrOf(card, a, ['data-contract-type', 'data-contract', 'data-employment-type']);
    const raw = String(explicit || textOf(card, 1200) || '').toLowerCase().replace(/_/g, '-');
    const patterns = [
      ['permanent', /\bpermanent\b/],
      ['fixed_term', /\bfixed[- ]term\b/],
      ['contract', /\bcontract(?:or)?\b/],
      ['temporary', /\btemporary\b|\btemp\b/],
      ['part_time', /\bpart[- ]time\b/],
      ['full_time', /\bfull[- ]time\b/],
      ['internship', /\binternship\b/],
      ['apprenticeship', /\bapprenticeship\b/],
      ['locum', /\blocum\b/],
      ['freelance', /\bfreelance\b/],
    ];
    for (const pair of patterns) if (pair[1].test(raw)) return pair[0];
    return null;
  };
  const strongCardSel = '[data-job-id],[data-jobid],[data-jobkey],[data-jk],[data-requisition-id],'
    + '[data-at="job-item"],[data-testid="job-item"],'
    + '[data-qa*="job-card" i],[data-testid*="job-card" i],[data-test="jobListing"],'
    + '[class*="JobCard_jobCard" i],[class*="JobsList_jobListItem" i],[class*="job-card" i],'
    + '[class*="job-result" i],[class*="job-listing" i],[class*="job-item" i],'
    + '[class*="vacancy-card" i],[class*="search-result" i],[class*="result-card" i],'
    + 'article,li,[role="listitem"]';
  const cardContainers = strongCardSel;
  const strongCardLike = (el) => {
    if (!el) return false;
    if (el.hasAttribute('data-job-id') || el.hasAttribute('data-jobid') || el.hasAttribute('data-jobkey') || el.hasAttribute('data-jk')
        || el.hasAttribute('data-requisition-id')) return true;
    if ((el.getAttribute('data-at') || '') === 'job-item'
        || (el.getAttribute('data-testid') || '') === 'job-item'
        || /^job-item-\d+$/i.test(el.id || '')) return true;
    if (/^joblisting$/i.test(el.getAttribute('data-test') || '')) return true;
    const cls = ' ' + [el.getAttribute('class') || '', el.getAttribute('data-qa') || '',
      el.getAttribute('data-testid') || ''].join(' ') + ' ';
    if (/^job-card-/i.test(el.getAttribute('data-qa') || '')) return true;
    if (/JobCard_jobCard|JobsList_jobListItem/i.test(cls)) return true;
    // Token-aware: c-card-job-item matches, but BEM children such as
    // c-card-job-item__title and c-footer__job-item do NOT (so Airswift's
    // article is the card container, never only its title paragraph/footer).
    return /(?:^|[\s-])(?:job[-_ ]?(?:card|item|result|listing)|vacancy-card|search-result|result-card)(?=$|\s)/i.test(cls);
  };
  const metaSignal = (el) => !!el && !!el.querySelector && !!el.querySelector(
    '[data-company],[data-location],[data-salary],[itemprop="hiringOrganization"],'
    + '[class*="company" i],[class*="employer" i],[class*="location" i],[class*="salary" i],'
    + '[data-qa*="company" i],[data-qa*="location" i],[data-qa*="salary" i],'
    + '[data-testid*="company" i],[data-testid*="location" i],[data-testid*="salary" i]'
  );
  const jobHrefRe = /\/jobs?\/|viewjob|jobId=|job_id=|jk=|requisition|vacanc|careers?\//i;
  const urlHasStrongId = (u) => {
    const keys = ['jk', 'jobId', 'job_id', 'jobid', 'vacancyId', 'vacancy_id', 'requisitionId',
      'reqId', 'req_id', 'gh_jid', 'ashby_jid', 'career_job_req_id', 'id'];
    for (const k of keys) {
      const v = u.searchParams.get(k);
      if (v && /[A-Za-z0-9_-]{3,}/.test(v)) return true;
    }
    return false;
  };
  const isJobDetailHref = (href, a, card, strongLike) => {
    let u;
    try { u = new URL(href); } catch (e) { return false; }
    const host = u.hostname.toLowerCase();
    const path = u.pathname.toLowerCase();
    const searchLow = u.search.toLowerCase();
    // Account/saved/alerts/help and generic search/category links are never job cards.
    if (/\/account\/|shortlisted|saved-jobs|job-alerts|applied-jobs|\/login|\/sign-?in|\/register|\/help\b|\/privacy|\/cookies|\/terms\b|\/blog\b/.test(path)) return false;
    if (/(?:keywords|locationname|search|query)=\w/i.test(searchLow) && !urlHasStrongId(u)) return false;
    if (/\/jobs\/search\b|\/search\/jobs\b/.test(path)) return false;
    // Listing roots ("View all jobs", "Find jobs") are navigation, never a vacancy.
    if (/^\/(?:jobs?|careers?|vacanc(?:y|ies)|search|positions?|openings?)\/?$/i.test(path)) return false;
    if (/(?:^|\.)airswift\.com$/.test(host)) {
      return /^\/jobs\/[a-z0-9][a-z0-9._-]*-\d{4,}\/?$/i.test(path);
    }
    // Reed: real cards are /jobs/<slug>/<numeric-id>; category/search pages end -jobs.
    if (/(?:^|\.)reed\.co\.uk$/.test(host)) {
      return /\/jobs\/[^/]+\/\d{3,}(?:\/|$)/.test(path) && !/\/account\//.test(path);
    }
    if (/(?:^|\.)indeed\.(?:com|co\.uk)$/.test(host)) {
      // Only real vacancy links (viewjob / sponsored click redirects with jk).
      // Indeed navigation, messages, saved jobs and alert links often carry jk
      // too and must never be extracted as job cards.
      if (/(?:^|\/)(?:messages?|inbox|msg|notifications?|account|preferences|my-jobs|saved|job-alerts|alerts)\b/.test(path)) return false;
      const jk = u.searchParams.get('jk') || u.searchParams.get('jobKey');
      if (!jk) return false;
      return /^\/viewjob/i.test(path)
        || /^\/rc\/clk/i.test(path)
        || /^\/pagead\/clk/i.test(path)
        || /^\/m\/viewjob/i.test(path);
    }
    if (/(?:^|\.)linkedin\.com$/.test(host)) {
      return /\/jobs\/view\/\d+/.test(path) || /^\d{4,}$/.test(u.searchParams.get('currentJobId') || '');
    }
    if (/(?:^|\.)glassdoor\.(?:co\.uk|com|ie)$/.test(host)) {
      // Glassdoor job cards use /job-listing/<slug>...?jl=<id>; the hidden
      // /partner/jobListing.htm overlay and nav links are not job cards.
      return /^\/job-listing\/[a-z0-9]/i.test(path);
    }
    if (/(?:^|\.)cv-library\.co\.uk$/.test(host)) {
      return /^\/job\/\d{5,}(?:\/|$)/i.test(path);
    }
    if (/(?:^|\.)totaljobs\.com$/.test(host)) {
      // Real Totaljobs cards link to /job/<slug>/<company>-job<id> (or
      // /job/<company>-job<id>). Company logo links (/jobs/<company>?cmpId=...)
      // and facet/search URLs (/jobs/<kw>/in-<loc>?...) are not vacancies.
      return /^\/job\/(?:[^/]+\/)?[^/]+-job\d{4,}\/?$/i.test(path)
        || /^\/job\/(?:[^/]+\/)?\d{4,}\/?$/.test(path);
    }
    if (/(?:^|\.)rigzone\.com$/.test(host)) return /\/oil\/jobs\/postings\/\d+/.test(path);
    if (/myworkdayjobs\.com$|\.wd\d+\.myworkdayjobs\.com$/.test(host)) {
      return /\/job\//.test(path) && (/[\/_-](?:R\d{3,}|\d{4,})(?:\/|$)/i.test(path) || /\/(?:details?|apply)\//.test(path));
    }
    if (/greenhouse\.io$/.test(host)) return /\/jobs\/\d+/.test(path);
    if (/lever\.co$/.test(host)) return /\/[^/]+\/[0-9a-f-]{16,}/i.test(path);
    if (/ashbyhq\.com$/.test(host)) return /\/[^/]+\/[0-9a-f-]{16,}/i.test(path);
    if (/smartrecruiters\.com$/.test(host)) return /\/(?:jobs\/)?\d{6,}/.test(path) || /\/jobs\/[^/]+\/\d{6,}/.test(path);
    if (/successfactors\.(?:com|eu|cn)$/.test(host)) {
      return /career_job_req_id=\d+/i.test(u.search) || /\/job\/[^/]+\/\d{4,}/.test(path);
    }
    if (urlHasStrongId(u)) return true;
    const jobPath = /(?:^|\/)(?:jobs?|vacanc(?:y|ies)|careers?|positions?|openings?|postings?|requisition)(?:\/|$)/.test(path);
    const idInPath = /(?:^|[\/_-])(?:\d{3,}|[0-9a-f]{8}-[0-9a-f-]{27,}|R\d{3,}|REQ[-_]?\d+|JR\d+)(?:\/|$)/i.test(path);
    if (jobPath && idInPath) return true;
    // Non-ID career-site detail links are accepted only inside an explicit job-card container.
    return !!strongLike && jobPath;
  };
  const cards = [];
  const seenAnchors = new Set();
  const jobHrefs = new Set();
  for (const {root, shadowPath} of roots) {
    let anchors = [];
    try { anchors = Array.from(root.querySelectorAll('a[href]')); } catch (e) { anchors = []; }
    for (const a of anchors) {
      if (seenAnchors.has(a)) continue;
      seenAnchors.add(a);
      if (!visible(a)) continue;
      // Footer/nav/sidebar links are site chrome, never job cards (Airswift
      // "View all jobs", category links, legal links, etc.).
      if (a.closest('footer,nav,aside,[role="navigation"],[role="contentinfo"]')) continue;
      if (a.closest('header') && !a.closest('main')) continue;
      const rawHref = a.getAttribute('href') || '';
      if (!rawHref || /^(#|javascript:|mailto:|tel:)/i.test(rawHref)) continue;
      const href = canonical(rawHref);
      if (!/^https?:/i.test(href)) continue;
      let card = null;
      try { card = a.closest(cardContainers); } catch (e) { card = null; }
      let strongLike = strongCardLike(card);
      if (!card || (!strongLike && !metaSignal(card))) {
        // Climb to a nearby wrapper that actually carries job metadata
        // (Reed/custom markups often wrap the title link separately from the
        // company/location/salary block).
        let cur = card || a.parentElement || a;
        let steps = 0;
        let found = null;
        let metaFound = null;
        while (cur && steps < 6 && cur !== document.body) {
          if (strongCardLike(cur)) { found = cur; break; }
          if (!metaFound && metaSignal(cur)) metaFound = cur;
          cur = cur.parentElement;
          steps += 1;
        }
        if (!found) found = metaFound;
        if (found) { card = found; strongLike = strongCardLike(card); }
      }
      const cardJobLike = strongLike;
      if (!isJobDetailHref(href, a, card, cardJobLike)) continue;
      const title = clean(a.innerText || a.textContent || a.getAttribute('aria-label')
        || a.getAttribute('title') || '', 160)
        || textOf(pick(card, 'h1,h2,h3,h4'), 160);
      if (!title || title.length < 2) continue;
      if (/^(?:view\s+all|find|browse|search|see\s+all|all)\s+(?:jobs?|vacancies|positions|openings)|^jobs?\s+in\s+/i.test(title)
          && !/\d{4,}/.test(href)) continue;
      const container = card || a.parentElement || a;
      let company = fieldText(container, [
        '[data-at="job-item-company-name"]', '[data-testid="job-item-company-name"]',
        '[data-company]', '[data-qa*="company" i]', '[data-testid*="employerName" i]',
        '[class*="compactEmployerName" i]', '[class*="employerName" i]',
        '[itemprop="hiringOrganization"]', '[class*="company" i]',
        '[class*="employer" i]', '[class*="recruiter" i]', '[data-testid*="company" i]',
      ]) || null;
      let locationText = fieldText(container, [
        '[data-at="job-item-location"]', '[data-testid="job-item-location"]',
        '[data-location]', '[data-qa*="location" i]', '[data-testid="emp-location"]',
        '[itemprop="jobLocation"]', '[class*="JobCard_location" i]',
        '[class*="location" i]', '[class*="place" i]', '[data-testid*="location" i]',
      ]) || null;
      const salaryRaw = fieldText(container, [
        '[data-at="job-item-salary-info"]', '[data-testid="job-item-salary-info"]',
        '[data-salary]', '[data-qa*="salary" i]', '[data-testid="detailSalary"]',
        '[itemprop*="salary" i]', '[class*="salaryEstimate" i]',
        '[class*="salary" i]', '[class*="pay" i]', '[data-testid*="salary" i]',
      ]) || null;
      let posted = null;
      for (const sel of [
        'time[datetime]', 'time[data-qa*="posted" i]', '[data-qa*="posted" i]',
        '[data-testid="job-age"]', '[class*="listingAge" i]',
        '[data-at="job-item-timeago"]', '[data-testid="job-item-timeago"]',
        '[data-posted]', '[data-posted-at]',
        '[class*="posted" i]', '[class*="date" i]', '[data-testid*="date" i]',
      ]) {
        const el = pick(container, sel);
        if (!el) continue;
        const v = clean(el.getAttribute('datetime') || el.getAttribute('data-posted')
          || el.getAttribute('data-posted-at') || el.innerText || el.textContent || '', 80);
        if (v) { posted = v; break; }
      }
      if (!posted) {
        const m = textOf(container, 1200).match(
          /(?:posted|date posted|published)\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9 ,\/\-]{2,40})/i);
        if (m) posted = clean(m[1], 60);
      }
      try {
        const hostLow = new URL(href).hostname.toLowerCase();
        if (!posted && /(?:^|\.)airswift\.com$/.test(hostLow)) {
          const dEl = pick(container, '.c-card-job-item__top-cell--right');
          if (dEl) posted = clean(dEl.innerText || dEl.textContent || '', 60) || null;
        }
      } catch (e) {}
      const rawText = textOf(container, 1600);
      const portalMeta = parsePortalMeta(container, rawText, href, frameId, title);
      company = company || portalMeta.company || null;
      locationText = locationText || portalMeta.location || null;
      let hostForMeta = '';
      try { hostForMeta = new URL(href).hostname.toLowerCase(); } catch (e) {}
      // CV-Library prefixes the location line with the work mode
      // ("Hybrid in Manchester, Greater Manchester (40 miles)") and appends a
      // distance; split it into structured work_mode + a clean place name.
      let locMode = null;
      if (locationText) {
        const lm = String(locationText).match(/^(Hybrid|Remote|On[- ]?site|Onsite|Field|Offshore)\s+in\s+(.+)$/i);
        if (lm) {
          const rawMode = lm[1].toLowerCase().replace(/[^a-z]/g, '');
          locMode = rawMode === 'onsite' ? 'onsite' : rawMode;
          locationText = clean(lm[2], 140);
        }
        if (/(?:^|\.)(?:cv-library\.co\.uk|glassdoor\.(?:co\.uk|com|ie))$/.test(hostForMeta)) {
          locationText = clean(String(locationText).replace(/\s*\(\d+(?:\.\d+)?\s*miles?\)\s*$/i, ''), 140);
        }
      }
      const ids = parseIds(container, a, href, rawText);
      const workInfo = detectWorkMode(container, a);
      let explicitMode = null;
      // CV-Library also states the mode inside the description snippet
      // ("Mode of working: Hybrid /2 days in office"); only this host uses the
      // override because Workday's labelled "remote type" values are already
      // handled precisely by detectWorkMode.
      if (/(?:^|\.)cv-library\.co\.uk$/.test(hostForMeta)) {
        const em = String(rawText || '').match(/(?:work\s*mode|mode\s+of\s+working)\s*[:\-]?\s*(hybrid|remote|on[- ]?site|onsite|field|offshore)\b/i);
        if (em) {
          const rawM = em[1].toLowerCase().replace(/[^a-z]/g, '');
          explicitMode = rawM === 'onsite' ? 'onsite' : rawM;
        }
      }
      if (explicitMode || locMode) {
        // A labelled mode ("Mode of working: Hybrid", "Hybrid in <place>")
        // is authoritative over generic phrase guesses (e.g. "in office").
        workInfo.work_mode = explicitMode || locMode;
        workInfo.work_modes = null;
      }
      const contractType = detectContract(container, a);
      const descSnippet = fieldText(container, [
        '[data-test="descSnippet"]', '[class*="jobDescriptionSnippet" i]',
        '[data-at="jobcard-content"]', '[data-at="job-item-middle"]',
        '[data-qa*="description" i]', '[class*="descText" i]',
        '[class*="desktopDescription" i]',
      ]);
      let snippet = descSnippet || rawText || textOf(container, 900);
      if (!descSnippet) {
        for (const p of [title, company, locationText, salaryRaw, posted]) {
          if (p) snippet = snippet.split(p).join(' ');
        }
      }
      snippet = clean(snippet, 220);
      if (/(?:^|\.)totaljobs\.com$/.test(hostForMeta)) {
        const ageOnly = /^(?:\d+\+?\s*(?:minute|hour|day|week|month)s?\s+ago|new|today|just posted)$/i;
        snippet = clean(String(snippet || '')
          .replace(/^(?:(?:Featured|New|Good Fit|Strong Fit)\s+)+/i, '')
          .replace(/\s+more$/i, ''), 220);
        if (ageOnly.test(snippet)) snippet = '';
        if (!descSnippet) {
          const sLow = snippet.toLowerCase();
          const tLow = clean(title, 160).toLowerCase();
          if (!snippet || sLow === tLow || (tLow && sLow.startsWith(tLow) && sLow.length <= tLow.length + 20)) {
            snippet = '';
          }
        }
      }
      const cardObj = {
        title, company, location: locationText, href,
        snippet: snippet || clean(textOf(a, 200), 220),
        posted_at: posted, salary_raw: salaryRaw,
        source_job_id: ids.source_job_id, requisition_id: ids.requisition_id,
        work_mode: workInfo.work_mode, work_modes: workInfo.work_modes,
        rotation_pattern: workInfo.rotation_pattern,
        contract_type: contractType, frame: frameId,
      };
      if (shadowPath.length) cardObj.shadow_path = shadowPath.slice();
      cards.push(cardObj);
      jobHrefs.add(href);
    }
  }
  // Structured JobPosting JSON-LD (official career sites / ATS pages).
  const addJsonLd = (node, shadowPath) => {
    if (!node) return;
    if (Array.isArray(node)) { for (const x of node) addJsonLd(x, shadowPath); return; }
    if (typeof node !== 'object') return;
    const types = Array.isArray(node['@type']) ? node['@type'] : [node['@type']];
    if (types.some(t => String(t || '').toLowerCase() === 'jobposting')) {
      const rawUrl = node.url || node.sameAs || (Array.isArray(node.sameAs) ? node.sameAs[0] : null);
      if (!rawUrl) return;
      const href = canonical(String(rawUrl));
      if (!/^https?:/i.test(href)) return;
      const org = node.hiringOrganization;
      const company = clean(typeof org === 'string' ? org : (org && (org.name || org.legalName)) || '', 120) || null;
      const locs = Array.isArray(node.jobLocation) ? node.jobLocation : [node.jobLocation];
      const locParts = [];
      for (const loc of locs) {
        if (!loc) continue;
        if (typeof loc === 'string') { locParts.push(clean(loc, 80)); continue; }
        const addr = loc.address || loc;
        const one = [addr.addressLocality, addr.addressRegion, addr.addressCountry]
          .map(v => clean(typeof v === 'string' ? v : (v && (v.name || v.addressCountry)) || '', 60))
          .filter(Boolean).join(', ');
        if (one) locParts.push(one);
        else if (loc.name) locParts.push(clean(loc.name, 80));
      }
      let sal = null;
      const bs = node.baseSalary;
      if (bs) {
        const v = bs.value || bs;
        const amt = v.value != null ? v.value : (v.minValue != null ? v.minValue : v.maxValue);
        if (amt != null) {
          const cur = clean(bs.currency || v.currency || '', 8);
          const unit = clean(v.unitText || '', 16).toLowerCase();
          const period = /hour/.test(unit) ? 'per hour' : /day/.test(unit) ? 'per day'
            : /week/.test(unit) ? 'per week' : /month/.test(unit) ? 'per month' : 'per year';
          sal = clean([cur, amt, period].filter(Boolean).join(' '), 100);
        }
      }
      const ident = node.identifier;
      const sid = clean(typeof ident === 'string' ? ident : (ident && (ident.value || ident.name)) || '', 60) || null;
      const desc = clean(String(node.description || '').replace(/<[^>]*>/g, ' '), 220);
      const emp = String(Array.isArray(node.employmentType) ? node.employmentType.join(' ') : (node.employmentType || '')).toLowerCase();
      const contract = /permanent/.test(emp) ? 'permanent' : /part[-\s]?time/.test(emp) ? 'part_time'
        : /contract|contractor/.test(emp) ? 'contract' : /temporary/.test(emp) ? 'temporary'
        : /internship/.test(emp) ? 'internship' : /apprenticeship/.test(emp) ? 'apprenticeship'
        : /full[-\s]?time/.test(emp) ? 'full_time' : null;
      const wmText = String(node.jobLocationType || node.workMode || '').toLowerCase();
      const workMode = /telecommute|remote/.test(wmText) ? 'remote' : /hybrid/.test(wmText) ? 'hybrid'
        : /offshore/.test(wmText) ? 'offshore' : null;
      const obj = {
        title: clean(node.title || node.name || '', 160), company,
        location: clean(locParts.join(' / '), 120) || null, href,
        snippet: desc, posted_at: clean(node.datePosted || '', 80) || null,
        salary_raw: sal, source_job_id: sid, requisition_id: null,
        work_mode: workMode, contract_type: contract, frame: frameId,
      };
      if (shadowPath.length) obj.shadow_path = shadowPath.slice();
      if (obj.title) cards.push(obj);
      return;
    }
    for (const key of ['@graph', 'itemListElement', 'item']) {
      if (node[key]) addJsonLd(node[key], shadowPath);
    }
  };
  for (const {root, shadowPath} of roots) {
    let scripts = [];
    try { scripts = Array.from(root.querySelectorAll('script[type*="ld+json" i]')); } catch (e) { scripts = []; }
    for (const sc of scripts) {
      try {
        const txt = (sc.textContent || '').trim();
        if (!txt || txt.length > 200000) continue;
        addJsonLd(JSON.parse(txt), shadowPath);
      } catch (e) {}
    }
  }
  if (cards.length === 0) {
    // Coveo Atomic web components (e.g. careers.slb.com): cards live in atomic-result.result
    for (const {root, shadowPath} of roots) {
      let ars = [];
      try { ars = Array.from(root.querySelectorAll('atomic-result')); } catch (e) { ars = []; }
      for (const el of ars) {
        const r = el && el.result;
        if (!r || typeof r !== 'object') continue;
        const raw = r.raw || {};
        const title = clean(r.title || raw.title || '', 160);
        const href = canonical(r.clickUri || r.uri || '');
        if (!title || !/^https?:/i.test(href)) continue;
        if (jobHrefs.has(href)) continue;
        jobHrefs.add(href);
        const locParts = [];
        for (const v of [raw.city, raw.state, raw.country, raw.location]) {
          if (Array.isArray(v)) {
            const s = v.map(x => clean(x, 60)).filter(Boolean).join(', ');
            if (s && !locParts.includes(s)) locParts.push(s);
          } else if (v) {
            const s = clean(v, 60);
            if (s && !locParts.includes(s)) locParts.push(s);
          }
        }
        const ids = parseIds(el, el, href, '');
        const obj = {
          title, company: clean(raw.company || raw.employer || '', 100) || null,
          location: clean(locParts.join(', '), 100) || null, href,
          snippet: clean(r.excerpt || raw.description || '', 220),
          posted_at: clean(raw.date || raw.posteddate || '', 80) || null,
          salary_raw: null, source_job_id: ids.source_job_id, requisition_id: ids.requisition_id,
          work_mode: null, contract_type: null, frame: frameId,
        };
        if (shadowPath.length) obj.shadow_path = shadowPath.slice();
        cards.push(obj);
      }
    }
  }
  let next = null;
  for (const {root, shadowPath} of roots) {
    let nodes = [];
    try {
      nodes = Array.from(root.querySelectorAll(
        'a[href], button, [role="button"], [role="link"]'));
    } catch (e) { nodes = []; }
    for (const el of nodes) {
      if (!visible(el)) continue;
      const tag = el.tagName.toLowerCase();
      const label = clean(el.innerText || el.getAttribute('aria-label')
        || el.getAttribute('title') || el.getAttribute('value') || '', 80);
      const aria = clean(el.getAttribute('aria-label') || '', 80);
      const titleAttr = clean(el.getAttribute('title') || '', 80);
      const rel = (el.getAttribute('rel') || '').toLowerCase().split(/\s+/);
      const cls = (el.getAttribute('class') || '').toLowerCase();
      const dt = ((el.getAttribute('data-testid') || '') + ' '
        + (el.getAttribute('data-qa') || '') + ' '
        + (el.getAttribute('data-automation-id') || '')).toLowerCase();
      // Glassdoor's data-test="show-more-cta" is a job-detail panel expand
      // toggle ("Show more"/"Show less"), NOT result pagination.
      const navMeta = `${label} ${aria} ${titleAttr} ${cls} ${dt}`;
      // Never mistake First / Previous / Last ("»", ">>", "Last Page") for Next.
      if (/\b(?:last|first|prev|previous)\b/i.test(navMeta) && !/\bnext\b/i.test(navMeta)) continue;
      if (/^(?:»|>>|«|<<)$/.test(label) && !/\bnext\b/i.test(aria + ' ' + titleAttr + ' ' + rel.join(' '))) continue;
      const textNext = /^(next|next\s+page|next\s*[›»>]|›|>)$/i.test(label)
        || /^(?:next|next\s+page|go\s+to\s+next\s+page)$/i.test(titleAttr)
        || /next\s+page/i.test(aria);
      let href = null;
      if (tag === 'a' && el.getAttribute('href')) {
        href = canonical(el.getAttribute('href'));
        if (!/^https?:/i.test(href)) href = null;
      }
      // Pagination context allows a numeric page link ("2") or a page/startrow param
      // with class pagination__next / pager-next to be recognised.
      let inPager = false;
      try {
        inPager = !!el.closest(
          'nav[aria-label*="pagination" i],[role="navigation"][aria-label*="page" i],'
          + '[class*="pagination" i],[class*="pager" i],[data-testid*="pagination" i],'
          + '[data-qa*="pagination" i]');
      } catch (e) { inPager = false; }
      let pageParamNext = false;
      let pageParamDelta = null;
      if (href) {
        try {
          const u = new URL(href);
          const cur = new URL(location.href);
          const pk = ['page', 'p', 'pg', 'pageNumber', 'page_no', 'startrow', 'offset', 'from', 's']
            .find(k => u.searchParams.get(k) !== null);
          if (pk) {
            const pv = parseInt(u.searchParams.get(pk), 10);
            const defaultCur = ['startrow', 'offset', 'from', 's'].includes(pk) ? '0' : '1';
            const cv = parseInt(cur.searchParams.get(pk) || defaultCur, 10);
            const samePath = u.pathname === cur.pathname;
            if (Number.isFinite(pv) && Number.isFinite(cv) && pv > cv && samePath) {
              pageParamNext = true;
              pageParamDelta = pv - cv;
            }
          }
        } catch (e) {}
      }
      const clsNext = /(?:^|[\s_-])(?:next|next-page|pagination__next|pagination-next|pager-next|page-next|nextLink)(?:$|[\s_-])/.test(cls);
      const isNext = rel.includes('next') || textNext || /next/.test(dt)
        || (inPager && pageParamNext)
        || (clsNext && (inPager || /next/i.test(label + ' ' + aria + ' ' + titleAttr)
            || pageParamNext));
      if (!isNext) continue;
      if (href && jobHrefs.has(href)) continue;
      const disabled = !!(el.disabled || el.getAttribute('aria-disabled') === 'true'
        || /\bdisabled\b/.test(cls));
      let score = 0;
      if (rel.includes('next')) score += 10;
      if (textNext) score += 7;
      if (/next\s+page/i.test(aria + ' ' + titleAttr)) score += 8;
      if (/next/.test(dt)) score += 8;
      if (clsNext) score += 6;
      if (inPager && pageParamNext) score += 5;
      if (href) score += 3;
      if (!disabled) score += 5;
      // Among numeric pager links (e.g. page 2 vs page 15 / startrow=25 vs startrow=375),
      // strongly prefer the immediate next step (smallest positive delta).
      const better = !next
        || score > next.score
        || (score === next.score && pageParamDelta !== null
            && (next._delta === null || pageParamDelta < next._delta));
      if (better) {
        let n = parseInt(el.getAttribute('data-wr-n') || '', 10);
        if (!Number.isFinite(n)) { n = nextRef++; el.setAttribute('data-wr-n', String(n)); }
        else if (n >= nextRef) nextRef = n + 1;
        next = {
          score, _delta: pageParamDelta, type: href ? 'link' : 'button', next_url: href,
          next_text: label || aria || null, disabled, ref: n,
          selector: selectorFor(el, root), shadow_path: shadowPath.slice(),
          frame: frameId,
        };
      }
    }
  }
  if (next) { delete next.score; delete next._delta; }
  return {
    url: location.href, title: document.title || '',
    body_text_sample: clean(document.body && document.body.innerText || '', 2000),
    cards, pagination: next,
    shadow_roots_visited: roots.length - 1, next_ref: nextRef,
  };
}
"""


def _compact_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8"))


def _persist_browser_evidence(settings: Settings, action: str, payload: dict[str, Any]) -> tuple[str, Path]:
    canonical = json.dumps(
        payload, ensure_ascii=False, default=str, sort_keys=True, separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    safe_action = re.sub(r"[^a-z0-9_]", "_", action.lower())[:24] or "action"
    ref = f"ev_{safe_action}_{digest}"
    directory = (Path(settings.data_dir) / "browser_evidence").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    path = (directory / f"{ref}.json").resolve()
    if path.parent != directory:
        raise BrowserError("could not persist browser evidence outside data_dir")
    if not path.exists():
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return ref, path


def _shorten(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def _looks_like_submission(target: dict[str, Any] | None) -> bool:
    if not isinstance(target, dict):
        return False
    tag = str(target.get("tag") or "").lower()
    typ = str(target.get("type") or "").lower()
    if tag == "input" and typ in ("submit", "image"):
        return True
    if typ == "submit":
        return True
    text = " ".join(
        str(target.get(k) or "") for k in ("text", "aria", "value", "label")
    )
    return bool(re.search(
        r"\b(?:submit|send application|confirm application|finish application|"
        r"complete application|send submission)\b",
        text, re.I,
    ))


def _canonical_card_href(raw: str | None) -> str | None:
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        parts = urlsplit(raw)
        drop = {
            "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
            "trk", "from", "src", "ref", "q", "s", "sk", "sl", "search", "page",
            "search_id", "locationHash",
        }
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in drop]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    except Exception:  # noqa: BLE001
        return raw.split("#", 1)[0]


def _source_from_href(href: str | None) -> str:
    try:
        from urllib.parse import urlsplit

        host = (urlsplit(href or "").netloc or "").lower().removeprefix("www.")
    except Exception:  # noqa: BLE001
        host = ""
    host = host.split(":")[0]
    if "indeed" in host:
        return "indeed"
    if "reed.co.uk" in host:
        return "reed"
    if "adzuna" in host:
        return "adzuna"
    if "linkedin" in host:
        return "linkedin"
    if "glassdoor" in host:
        return "glassdoor"
    if "cv-library" in host:
        return "cv-library"
    if "totaljobs" in host:
        return "totaljobs"
    if "jobs.service.gov.uk" in host or "findajob" in host:
        return "govuk-workhub"
    return host or "unknown"


_OFFICIAL_PORTAL_BRANDS = {
    "fugro": "Fugro",
    "bakerhughes": "Baker Hughes",
    "halliburton": "Halliburton",
    "slb": "SLB",
    "gardline": "Gardline",
    "boskalis": "Boskalis",
    "soprahr": "Sopra HR",
    "soprasteria": "Sopra Steria",
}


def _infer_employer_from_href(href: str | None) -> str | None:
    """Confirmed employer branding from an official employer career portal.

    Applied only when the card itself has no company and only for hosts whose
    ownership is unambiguous (Workday tenant subdomain or employer's own
    careers/jobs host). Job boards and agency hosts return None.
    """
    try:
        from urllib.parse import urlsplit

        host = (urlsplit(href or "").netloc or "").lower().removeprefix("www.")
    except Exception:  # noqa: BLE001
        return None
    if not host:
        return None
    if host.endswith("myworkdayjobs.com"):
        tenant = host.split(".")[0]
        if not tenant or tenant in {"www", "careers", "jobs", "wd1", "wd3", "wd5"}:
            return None
        return _OFFICIAL_PORTAL_BRANDS.get(tenant) or tenant.replace("-", " ").replace("_", " ").title()
    for suffix, brand in (
        ("halliburton.com", "Halliburton"),
        ("bakerhughes.com", "Baker Hughes"),
        ("slb.com", "SLB"),
        ("fugro.com", "Fugro"),
        ("gardline.com", "Gardline"),
        ("boskalis.com", "Boskalis"),
    ):
        if host == suffix or host.endswith("." + suffix):
            labels = host.split(".")
            # Require an employer careers/jobs portal host, not a proxy/agency subdomain.
            if any(lbl in ("careers", "jobs", "job", "recruiting", "apply") for lbl in labels) or host == suffix:
                return brand
    return None


def _ids_from_url(url: str | None) -> dict[str, str | None]:
    """Extract source/requisition IDs from known job-board/ATS URL formats."""
    from urllib.parse import parse_qs, urlsplit

    out: dict[str, str | None] = {"source_job_id": None, "requisition_id": None}
    try:
        parts = urlsplit(str(url or ""))
    except Exception:  # noqa: BLE001
        return out
    host = (parts.netloc or "").lower()
    path = (parts.path or "").rstrip("/")
    query = parse_qs(parts.query or "")
    segs = [s for s in path.split("/") if s]
    last = segs[-1] if segs else ""
    src = out["source_job_id"]
    req = out["requisition_id"]
    if "rigzone.com" in host:
        m = re.search(r"/oil/jobs/postings/(\d{4,})", path)
        if m:
            src = m.group(1)
    elif "myworkdayjobs.com" in host:
        m = re.search(r"(?:^|[_-])([A-Za-z]{0,4}\d{3,}(?:-\d+)?)$", last)
        if m:
            req = m.group(1)
    elif "halliburton.com" in host:
        m = re.search(r"/job/[^/]+/(\d{5,})$", path)
        if m:
            src = m.group(1)
    elif "bakerhughes.com" in host:
        m = re.search(r"/job/[^/]+/(?:[^/]*[_-])?((?:R|REQ[-_]?|JR)?\d{4,})$", path, re.I)
        if m:
            req = m.group(1)
    elif "slb.com" in host:
        if query.get("id"):
            src = query["id"][0]
    elif "indeed." in host:
        if query.get("jk"):
            src = query["jk"][0]
    elif "reed.co.uk" in host:
        m = re.search(r"/jobs/[^/]+/(\d{5,})$", path)
        if m:
            src = m.group(1)
    elif "linkedin.com" in host:
        m = re.search(r"/jobs/view/(?:[^/]*-)?(\d{7,})$", path)
        if m:
            src = m.group(1)
    elif "cv-library.co.uk" in host:
        m = re.search(r"/job/(\d{5,})", path)
        if m:
            src = m.group(1)
    elif "smartrecruiters.com" in host:
        m = re.search(r"/(?:jobs/)?(\d{6,})(?:/|$)", path)
        if m:
            src = m.group(1)
    if not src:
        for k in ("jk", "jobId", "job_id", "jobid", "vacancyId", "vacancy_id", "gh_jid", "ashby_jid", "id"):
            if query.get(k):
                src = str(query[k][0])[:60]
                break
    if not req:
        for k in ("requisitionId", "reqId", "req_id", "career_job_req_id"):
            if query.get(k):
                req = str(query[k][0])[:60]
                break
    out["source_job_id"] = src
    out["requisition_id"] = req
    return out


def _parse_salary_display(raw: str | None) -> dict[str, Any] | None:
    if not raw or not str(raw).strip():
        return None
    text = re.sub(r"\s+", " ", str(raw)).strip()
    low = text.lower()
    currency = detect_currency(text)
    period = None
    for pat, value in (
        (r"\b(?:per\s+year|a\s+year|per\s+annum|annum|yearly|annual|p\.?a\.?|/\s*yr|per\s+yr)\b", "year"),
        (r"\b(?:per\s+month|a\s+month|monthly|/\s*mo(?:nth)?)\b", "month"),
        (r"\b(?:per\s+week|a\s+week|weekly|/\s*wk)\b", "week"),
        (r"\b(?:per\s+day|a\s+day|daily|day\s+rate|/\s*day)\b", "day"),
        (r"\b(?:per\s+hour|an\s+hour|hourly|hour\s+rate|/\s*hr)\b", "hour"),
        (r"\bper\s+contract\b", "contract"),
    ):
        if re.search(pat, low):
            period = value
            break
    return {"raw": _shorten(text, 160), "currency": currency, "period": period}


def _fit_compact_payload(
    payload: dict[str, Any],
    *,
    settings: Settings,
    action: str,
    full_evidence: dict[str, Any],
    max_bytes: int = COMPACT_ACTION_MAX_BYTES,
) -> dict[str, Any]:
    """Deterministically keep a compact action response within the byte cap.

    When detail cannot fit, the full evidence is persisted under data_dir and an
    explicit ref is returned; retrieval is browser_snapshot(evidence_ref=...).
    Critical outcome fields (upload confirmation, submission status/reference,
    validation errors) are never dropped.
    """
    if _compact_json_bytes(payload) <= max_bytes:
        return payload
    ref, _path = _persist_browser_evidence(settings, action, full_evidence)
    out = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    out["evidence_ref"] = {"ref": ref, "retrieve_with": f"browser_snapshot(evidence_ref='{ref}')"}
    out["trimmed"] = True

    if isinstance(out.get("summary"), dict):
        s = out["summary"]
        errs = s.get("validation_errors")
        if isinstance(errs, list):
            s["validation_errors"] = [str(x)[:140] for x in errs[:3]]
    if isinstance(out.get("jobs"), list):
        slim_jobs: list[dict[str, Any]] = []
        for j in out["jobs"][:5]:
            if not isinstance(j, dict):
                continue
            keep = (
                "job_id", "title", "company", "location_text", "salary_raw", "url",
                "source", "source_job_id", "work_mode", "posted_at", "apply_url",
            )
            slim = {k: j.get(k) for k in keep if k in j}
            if j.get("text"):
                slim["text"] = str(j["text"])[:160]
            if j.get("description"):
                slim["description"] = str(j["description"])[:200]
            slim_jobs.append(slim)
        out["jobs"] = slim_jobs
        if isinstance(out.get("job_count"), int) and out["job_count"] > len(slim_jobs):
            out["job_count"] = len(slim_jobs)
        out["jobs_truncated"] = True
    if isinstance(out.get("job"), dict):
        job = out["job"]
        job["description"] = str(job.get("description") or "")[:500]
        req = job.get("requirements")
        if isinstance(req, dict):
            for k in ("mandatory", "desirable"):
                if isinstance(req.get(k), list):
                    req[k] = [str(x)[:140] for x in req[k][:6]]
        out["job_truncated"] = True
    if isinstance(out.get("upload"), dict):
        up = out["upload"]
        for k in ("preview_text", "error", "message"):
            if isinstance(up.get(k), str):
                up[k] = _shorten(up[k], 170)
        if isinstance(up.get("input_files"), list) and len(up["input_files"]) > 2:
            up["input_files"] = up["input_files"][:2]
            up["input_files_truncated"] = True
    if isinstance(out.get("submission"), dict):
        sub = out["submission"]
        for k in ("confirmation_text", "reason"):
            if isinstance(sub.get(k), str):
                sub[k] = _shorten(sub[k], 320)
        if isinstance(sub.get("validation_errors"), list):
            sub["validation_errors"] = [str(x)[:140] for x in sub["validation_errors"][:3]]

    def _bytes() -> int:
        return _compact_json_bytes(out)

    # Drop bulky payload bodies but retain their counts and the evidence ref.
    if _bytes() > max_bytes and isinstance(out.get("jobs"), list):
        out["jobs_truncated"] = True
        out.pop("jobs", None)
        out["jobs_omitted"] = True
    if _bytes() > max_bytes and isinstance(out.get("job"), dict):
        job = out["job"]
        out["job_summary"] = {k: job.get(k) for k in ("title", "company", "url", "apply_url") if k in job}
        out["job_truncated"] = True
        out.pop("job", None)
        out["job_omitted"] = True
    if _bytes() > max_bytes and isinstance(out.get("upload"), dict):
        up = out["upload"]
        keep = (
            "ok", "confirmed", "status", "method", "filename", "document_filename",
            "size", "evidence", "processing_state", "retryable", "duplicate_prevented",
            "error", "message",
        )
        out["upload"] = {k: up[k] for k in keep if k in up}
    if _bytes() > max_bytes and isinstance(out.get("submission"), dict):
        sub = out["submission"]
        keep = (
            "status", "confirmed", "confirmation_text", "reference", "url",
            "title", "reason", "validation_errors",
        )
        out["submission"] = {k: sub[k] for k in keep if k in sub}
        if isinstance(out["submission"].get("confirmation_text"), str):
            out["submission"]["confirmation_text"] = _shorten(
                out["submission"]["confirmation_text"], 160,
            )

    out["url"] = _shorten(out.get("url"), 400)
    out["title"] = _shorten(out.get("title"), 120)
    if isinstance(out.get("error"), str):
        out["error"] = _shorten(out["error"], 400)

    optional = (
        "job_summary", "extraction_method", "total_found", "portal_playbook",
        "input_files", "sha256", "frame_url", "preview_text",
    )
    for key in optional:
        if _bytes() <= max_bytes:
            break
        out.pop(key, None)
    if _bytes() > max_bytes and isinstance(out.get("upload"), dict):
        for key in ("size", "method", "processing_state", "message"):
            if _bytes() <= max_bytes:
                break
            out["upload"].pop(key, None)
    if _bytes() > max_bytes and isinstance(out.get("submission"), dict):
        out["submission"].pop("title", None)
        if _bytes() > max_bytes:
            out["submission"].pop("confirmation_text", None)
    if _bytes() > max_bytes:
        out["include_snapshot_hint"] = "call browser_snapshot() or pass include_snapshot=true"
        if isinstance(out.get("summary"), dict):
            out["summary"].pop("text_chars", None)
            out["summary"]["validation_errors"] = out["summary"].get("validation_errors", [])[:1]
    if _bytes() > max_bytes:
        # Conservative final form: keep only the action's critical outcome and ref.
        fallback: dict[str, Any] = {
            k: out[k] for k in (
                "ok", "action", "url", "title", "http_status", "navigation", "summary",
                "state_changed", "no_change_streak", "field", "target", "submission",
                "upload", "evidence_ref", "trimmed", "snapshot_omitted", "error", "code",
            ) if k in out
        }
        fallback["include_snapshot_hint"] = "call browser_snapshot() or pass include_snapshot=true"
        out = fallback
    if _bytes() > max_bytes and isinstance(out.get("upload"), dict):
        out["upload"].pop("message", None)
    if _bytes() > max_bytes and isinstance(out.get("submission"), dict):
        out["submission"].pop("reason", None)
    return out


UPLOAD_SETTLE_TIMEOUT_S = 4.0
UPLOAD_POLL_MS = 100

_UPLOAD_STATE_JS = r"""
() => {
  const clean = (v, n) => String(v || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const visible = (el) => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 || r.height > 0;
  };
  const sel = '[id*="preview" i],[class*="preview" i],[id*="upload" i],[class*="upload" i],'
            + '[id*="file" i],[class*="file" i],[id*="document" i],[class*="document" i],'
            + '[id*="status" i],[class*="status" i],[aria-live],[role="status"],[role="alert"],'
            + '[id*="error" i],[class*="error" i],[data-upload-status],[data-preview]';
  const snippets = [];
  const seen = new Set();
  document.querySelectorAll(sel).forEach((el) => {
    if (!visible(el)) return;
    const t = clean(el.innerText || el.textContent || '', 500);
    if (!t) return;
    const key = (el.id || '') + '|' + t;
    if (seen.has(key)) return;
    seen.add(key);
    snippets.push({
      text: t,
      id: el.id || null,
      cls: String(el.className || '').slice(0, 80),
      role: el.getAttribute('role') || null,
    });
  });
  return {url: location.href, snippets: snippets.slice(0, 30)};
}
"""


_MODAL_TAGGER_JS = r"""
(offset = 0) => {
  // Modal element numbers must be the only active namespace. Without clearing
  // the background page, browser_set(0) can resolve the first page field with
  // data-wr-n="0" instead of the modal control the agent just observed.
  document.querySelectorAll('[data-wr-n]').forEach(
    el => el.removeAttribute('data-wr-n'));
  const dialogs = Array.from(document.querySelectorAll(
    '[role="dialog"], [role="alertdialog"], .modal.show, [aria-modal="true"]'));
  // keep only the truly visible dialog (hidden templates like
  // 'Session expired' sit in the DOM with display:none)
  const visibleDialog = dialogs.find(d => {
    const s = getComputedStyle(d);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = d.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  if (!visibleDialog) {
    return {url: location.href, title: document.title, elements: []};
  }
  const sel = 'button, input, select, textarea, [role="button"], '
            + '[role="radio"], [role="checkbox"], [role="listbox"], '
            + '[role="option"], a[href], [contenteditable="true"]';
  const els = Array.from(visibleDialog.querySelectorAll(sel));
  const out = [];
  let nextRef = offset;
  els.forEach((el) => {
    const isFileInput = el.tagName === 'INPUT' && el.type === 'file';
    if (!isFileInput) {
      const s = getComputedStyle(el);
      if (s.display === 'none' || s.visibility === 'hidden') return;
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0
          && el.tagName !== 'INPUT' && el.tagName !== 'SELECT') return;
    }
    let n = parseInt(el.getAttribute('data-wr-n') || '', 10);
    if (!Number.isFinite(n)) {
      n = nextRef++;
      el.setAttribute('data-wr-n', String(n));
    }
    const label = (el.getAttribute('aria-label') || el.getAttribute('placeholder')
      || el.innerText || el.value || el.title || '').trim()
      .replace(/\s+/g, ' ').slice(0, 90);
    out.push({
      n, tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || (el.tagName === 'SELECT' ? 'select' : null),
      name: label || null,
      value: (el.value || '').slice(0, 50) || null,
      options: el.tagName === 'SELECT'
        ? Array.from(el.options).slice(0, 25)
          .map(o => ({v: o.value, t: o.text.trim().slice(0, 60)}))
        : undefined,
    });
  });
  const q = (visibleDialog.innerText || '')
    .replace(/\s+/g, ' ').trim().slice(0, 600);
  return {url: location.href, title: document.title,
          modal_question: q, elements: out, next_ref: nextRef};
}
"""


def candidate_browser_channels(configured: str | None,
                               platform_name: str | None = None) -> list[str | None]:
    """Ordered Playwright channels for the current OS/config (no hardcoded paths)."""
    plat = platform_name if platform_name is not None else os.name
    ch = str(configured or "").strip()
    if not ch or ch.lower() == "auto":
        if plat == "nt":
            return ["msedge", "chrome", None]
        return [None, "chrome", "msedge"]
    return [ch, None]


class BrowserError(RuntimeError):
    pass


class ChallengeRequiredError(RuntimeError):
    """Raised by batch helpers when an anti-bot challenge stops the source."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(str(payload.get("error") or "challenge_required"))
        self.payload = dict(payload)


_TRANSIENT_NAVIGATION_MARKERS = (
    "err_http2_protocol_error", "err_http_protocol_error",
    "err_connection_reset", "err_connection_closed", "err_connection_aborted",
    "err_timed_out", "err_empty_response", "err_socket_not_connected",
    "err_network_changed", "err_internet_disconnected", "err_name_not_resolved",
    "http2 protocol error", "http2_protocol_error", "protocol error",
    "connection reset", "connection closed", "connection aborted",
    "connection timed out", "socket hang up", "temporarily unavailable",
    "page.goto: timeout", "navigation timeout", "econnreset", "etimedout",
    "timed out after",
)
_ANTI_BOT_NAVIGATION_MARKERS = (
    "challenge", "cloudflare", "akamai", "captcha", "access denied",
    "forbidden", "http 403", "http 429", "status 403", "status 429", "blocked",
)


def is_transient_navigation_error(exc: BaseException | None) -> bool:
    """True only for network/protocol/timeout navigation errors.

    Anti-bot challenge/403/429 and access-control errors are explicitly NOT
    transient: they must stop the source without automatic retry. This covers
    e.g. Totaljobs' intermittent `net::ERR_HTTP2_PROTOCOL_ERROR` on page.goto.
    """
    if exc is None:
        return False
    msg = f"{type(exc).__name__}: {exc}".lower()
    if any(marker in msg for marker in _ANTI_BOT_NAVIGATION_MARKERS):
        return False
    if isinstance(exc, TimeoutError):
        return True
    return any(marker in msg for marker in _TRANSIENT_NAVIGATION_MARKERS)


_COMPUTER_USE_STEPS = (
    "MCP releases the Playwright browser for this verification and (when available) opens a "
    "NORMAL non-Playwright Microsoft Edge window with the Work Researcher persistent profile on "
    "the challenged URL. Switch to computer-use:computer-use (mcp__node_repl__js, main agent "
    "only, never a subagent) and attach to that native Edge window (native_edge.pid).",
    "Dismiss Edge 'Restore pages' popup (Close) and any one-time Edge welcome prompts. Do not "
    "close Edge, and never use stealth/proxy/fingerprint tricks or third-party CAPTCHA solvers.",
    "Attempt loop (hard cap max_attempts=10 consecutive attempts): observe screenshot + AX. "
    "Success means the REAL Indeed jobs page is visible (title/heading shows jobs, not "
    "'Just a moment...', 'Security Check' or 'Additional Verification Required').",
    "If the Turnstile checkbox 'Verify you are human' is present, re-query the current elements "
    "and click its fresh index (AXPress/click); never reuse a stale index. If no checkbox is "
    "visible, reload the page under computer-use and count that as the next attempt.",
    "After each click, poll screenshot + AX for up to verify_timeout_s (35 seconds): "
    "'Additional Verification Required' is often a TRANSITIONAL page and can redirect to the "
    "jobs page several seconds later — do not declare failure immediately.",
    "Repeat until the real page appears or max_attempts=10 consecutive attempts are exhausted. "
    "After 10 attempts stop, record source status challenge_required and report manual_review_url "
    "to the user; never continue beyond 10 consecutive attempts.",
    "On the real jobs page close the native Edge window GRACEFULLY (native_edge.close_hint / "
    "CloseMainWindow or its Close X) so the Cloudflare clearance cookie is flushed to the "
    "Work Researcher profile; wait until that Edge process has exited.",
    "Return to work-researcher and call browser_open(url, captcha_verified=true) ONCE to reopen "
    "the persistent profile with the saved clearance cookie and continue the search / "
    "browser_extract_cards; if a Playwright page is still open instead confirm with "
    "browser_snapshot or browser_wait once. If Playwright still sees a challenge, resume only with "
    "the remaining attempt budget; never exceed 10 consecutive attempts. MCP never auto-retries CAPTCHA.",
)


def find_native_edge_executable(settings: Settings | None = None) -> str | None:
    """Locate native Microsoft Edge on Windows for non-Playwright verification."""
    if os.name != "nt":
        return None
    candidates: list[str] = []
    if settings is not None:
        bcfg = getattr(settings, "browser", None) or {}
        configured = str(bcfg.get("native_edge_path") or "").strip()
        if configured:
            candidates.append(configured)
    for env_name in ("WORK_RESEARCHER_EDGE_PATH", "EDGE_PATH"):
        val = str(os.environ.get(env_name) or "").strip()
        if val:
            candidates.append(val)
    for base_var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = str(os.environ.get(base_var) or "").strip()
        if base:
            candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    candidates.extend([
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ])
    seen: set[str] = set()
    for cand in candidates:
        key = cand.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if Path(cand).is_file():
                return cand
        except OSError:
            continue
    return None


def launch_native_edge_verification(
    profile_dir: Path, url: str, executable: str,
) -> dict[str, Any]:
    """Launch a normal (non-Playwright) visible Edge window on the user's desktop.

    This is intentionally plain Edge with the persistent Work Researcher
    profile and NO automation/stealth flags: Cloudflare verification succeeds
    in a normal Edge window and writes the clearance cookie into that profile,
    which the Playwright session reuses after the window is closed.  First-run
    and Microsoft-account sync prompts are disabled with the same benign
    switches Playwright uses, so opening the dedicated profile natively never
    re-triggers the Welcome/sync wizard and does not diverge from the Playwright
    session state.
    """
    cmd = [
        str(executable),
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        f"--user-data-dir={profile_dir}",
        "--new-window",
        str(url),
    ]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(cmd, **kwargs)
    return {
        "pid": int(proc.pid),
        "executable": str(executable),
        "profile_dir": str(profile_dir),
        "url": str(url),
    }


# Sources known to serve Cloudflare/Akamai anti-bot challenges. These are paced
# ONLY when the browser is driven on them; official ATS/API sources are untouched.
SOURCE_HOST_SUFFIXES: dict[str, tuple[str, ...]] = {
    "indeed": ("indeed.com", "indeed.co.uk", "indeed.ie", "indeed.ca", "indeed.com.au"),
    "totaljobs": ("totaljobs.com",),
    "glassdoor": ("glassdoor.co.uk", "glassdoor.com", "glassdoor.ie"),
    "cv-library": ("cv-library.co.uk",),
    "linkedin": ("linkedin.com",),
}

PACING_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "force_headed": True,
    "paced_sources": ["indeed", "totaljobs", "glassdoor", "cv-library", "linkedin"],
    "extra_paced_hosts": ["adnoc.ae", "qatarenergy.qa", "saipem.com", "geoxyz.com"],
    "persist_learned_hosts": True,
    "browser_first_sources": ["totaljobs"],
    "click_delay_min_s": 1.0,
    "click_delay_max_s": 2.0,
    "navigation_delay_min_s": 2.0,
    "navigation_delay_max_s": 4.0,
    "max_consecutive_navigations": 3,
    "burst_cooldown_min_s": 10.0,
    "burst_cooldown_max_s": 20.0,
    "max_network_retries": 1,
    "computer_use_sources": ["indeed"],
    "captcha_max_attempts": 10,
    "captcha_verify_timeout_s": 35.0,
    "native_edge_verification": True,
}

_CLOUDFLARE_MARKERS = (
    "just a moment", "checking your browser", "verify you are human",
    "cf-turnstile", "cf-chl", "cf_chl", "challenges.cloudflare.com",
    "attention required! | cloudflare", "enable javascript and cookies to continue",
    "cloudflare ray id",
)
_AKAMAI_MARKERS = (
    "challenge validation", "cp_clge_done", "akamai bot manager",
    "reference #18.", "akamai reference",
)


def url_hostname(url_or_host: str | None) -> str:
    raw = str(url_or_host or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            host = (urlparse(raw).hostname or "").lower()
        except Exception:  # noqa: BLE001
            host = ""
    else:
        host = raw.split("/")[0].split(":")[0].lower()
    return host.removeprefix("www.")


def source_for_host(host: str) -> str:
    h = str(host or "").strip().lower().removeprefix("www.")
    if not h:
        return "unknown"
    for source, suffixes in SOURCE_HOST_SUFFIXES.items():
        for suffix in suffixes:
            if h == suffix or h.endswith("." + suffix):
                return source
    return h


_GLASSDOOR_HOSTS = ("glassdoor.co.uk", "glassdoor.com", "glassdoor.ie")
_GLASSDOOR_LOCATION_CACHE: dict[tuple[str, str], list[dict[str, Any]]] = {}
_GLASSDOOR_UK_WORDS = {"", "uk", "united kingdom", "remote", "anywhere", "nationwide"}


def glassdoor_base_serp_url(url: str | None) -> str:
    """Canonical Glassdoor search-results URL (without ?jl= selection)."""
    try:
        p = urlsplit(str(url or "").strip())
        host = (p.hostname or "").lower()
        if not any(host == h or host.endswith("." + h) for h in _GLASSDOOR_HOSTS):
            return ""
        path = p.path or ""
        low = path.lower()
        if not low.startswith("/job/") or low.startswith("/job-listing"):
            return ""
        return urlunsplit((p.scheme or "https", p.netloc, path, "", ""))
    except Exception:  # noqa: BLE001
        return ""


def is_glassdoor_serp_url(url: str | None) -> bool:
    return bool(glassdoor_base_serp_url(url))


def glassdoor_select_job_url(serp_url: str | None, job_listing_id: str | int | None) -> str:
    """Add ?jl=<jobListingId> to a Glassdoor SERP URL to select its detail pane."""
    base = glassdoor_base_serp_url(serp_url) or str(serp_url or "")
    if not base or not job_listing_id:
        return base
    try:
        p = urlsplit(base)
        q = parse_qs(p.query, keep_blank_values=True)
        q["jl"] = [str(job_listing_id)]
        flat = {k: (v[0] if isinstance(v, list) and v else "") for k, v in q.items()}
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(flat), ""))
    except Exception:  # noqa: BLE001
        return base


def build_glassdoor_search_url(host: str | None, keyword: str,
                               location_slug: str | None, location_id: str | int | None) -> str:
    """Build the canonical Glassdoor SEO SERP URL from keyword + location."""
    host = str(host or "www.glassdoor.co.uk").strip()
    if "://" in host:
        try:
            hp = urlsplit(host)
            host = hp.netloc or hp.path
        except Exception:  # noqa: BLE001
            pass
    host = host.strip("/")
    loc_slug = slugify(location_slug or "")
    kw_slug = slugify(keyword or "")
    try:
        loc_id = int(location_id)
    except (TypeError, ValueError):
        return ""
    if not host or not loc_slug or not kw_slug or loc_id <= 0:
        return ""
    start = len(loc_slug) + 1
    end = start + len(kw_slug)
    return (
        f"https://{host}/Job/{loc_slug}-{kw_slug}-jobs-"
        f"SRCH_IL.0,{len(loc_slug)}_IC{loc_id}_KO{start},{end}.htm"
    )


def _pick_glassdoor_location(candidates: list[dict[str, Any]], location: str) -> dict[str, Any] | None:
    if not candidates:
        return None
    target = str(location or "").strip().lower().split(",")[0].strip()

    def _score(c: dict[str, Any]) -> int:
        score = 0
        iso = str(c.get("country2LetterIso") or "").upper()
        country = str(c.get("countryName") or "").lower()
        if iso == "GB" or "united kingdom" in country:
            score += 10
        name = str(c.get("cityName") or c.get("locationName") or "").strip().lower()
        if target and (name == target or target in name or name in target):
            score += 5
        if str(c.get("locationType") or "").upper() == "C":
            score += 2
        if c.get("locationId") or c.get("id"):
            score += 1
        return score

    return max(candidates, key=_score)


async def _fetch_glassdoor_locations(host: str, term: str) -> list[dict[str, Any]]:
    """Resolve a Glassdoor UK location name to its locationId via the public
    autocomplete JSON endpoint used by the search form (cached in memory)."""
    key = (str(host).lower().removeprefix("www."), str(term).strip().lower())
    if key in _GLASSDOOR_LOCATION_CACHE:
        return _GLASSDOOR_LOCATION_CACHE[key]
    result: list[dict[str, Any]] = []
    try:
        import httpx

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-GB,en;q=0.9",
            "Referer": f"https://{host}/Job/jobs.htm",
        }
        params = {
            "locationTypeFilters": "CITY,STATE,COUNTRY",
            "caller": "jobs",
            "term": str(term).strip(),
        }
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(f"https://{host}/autocomplete/location",
                                    params=params, headers=headers)
        if resp.status_code == 200:
            raw = resp.json()
            if isinstance(raw, list):
                result = [x for x in raw if isinstance(x, dict)][:10]
                _GLASSDOOR_LOCATION_CACHE[key] = result
    except Exception:  # noqa: BLE001 - resolver failure falls back to UK-wide URL
        result = []
    return result


async def resolve_glassdoor_search_url(url: str) -> str:
    """Turn a friendly Glassdoor URL such as
    https://www.glassdoor.co.uk/Job/jobs.htm?sc.keyword=data+analyst&sc.location=Blackpool
    into the canonical location-aware SEO SERP URL (one visible-Edge navigation).
    """
    raw = str(url or "")
    try:
        p = urlsplit(raw)
        host = (p.hostname or "").lower()
        if not any(host == h or host.endswith("." + h) for h in _GLASSDOOR_HOSTS):
            return raw
        path_low = (p.path or "").lower()
        if path_low.startswith(("/job-listing", "/partner")):
            return raw
        q = parse_qs(p.query, keep_blank_values=True)
        keyword = str((q.get("sc.keyword") or q.get("keyword") or [""])[0]).strip()
        location = str((q.get("sc.location") or q.get("location") or [""])[0]).strip()
        if not keyword:
            return raw
        if not location or location.lower() in _GLASSDOOR_UK_WORDS:
            if "sc.location" in q or "location" in q:
                return f"https://{p.netloc}/Job/jobs.htm?sc.keyword={quote_plus(keyword)}"
            return raw
        if path_low not in ("/job/jobs.htm", "/job/jobs"):
            return raw
        candidates = await _fetch_glassdoor_locations(p.netloc, location)
        picked = _pick_glassdoor_location(candidates, location)
        base = f"https://{p.netloc}/Job/jobs.htm?sc.keyword={quote_plus(keyword)}"
        if not picked:
            return base
        loc_slug = slugify(str(picked.get("cityName") or picked.get("locationName") or location.split(",")[0]))
        canonical = build_glassdoor_search_url(
            p.netloc, keyword, loc_slug, picked.get("locationId") or picked.get("id"),
        )
        return canonical or base
    except Exception:  # noqa: BLE001
        return raw


_TOTALJOBS_HOSTS = ("totaljobs.com",)
_TOTALJOBS_UK_WORDS = {"", "uk", "united kingdom", "england", "great britain"}


def build_totaljobs_search_url(
    host: str | None, keyword: str, location: str | None = None,
) -> str:
    """Build the canonical Totaljobs search URL.

    The modern site only applies the location filter when the URL has the
    two-segment form ``/jobs/<keyword>/in-<location>``.  The legacy single
    slug ``/jobs/<keyword>-in-<location>`` is parsed as one keyword phrase
    with an EMPTY location field, returning UK-wide jobs for "Blackpool".
    """
    host = str(host or "www.totaljobs.com").strip()
    if "://" in host:
        try:
            host = urlsplit(host).netloc or host
        except Exception:  # noqa: BLE001
            pass
    host = host.strip("/") or "www.totaljobs.com"
    kw_slug = slugify(keyword or "")
    if not kw_slug:
        return ""
    loc_raw = str(location or "").strip()
    if loc_raw.lower() in _TOTALJOBS_UK_WORDS:
        return f"https://{host}/jobs/{kw_slug}"
    loc_slug = slugify(loc_raw)
    if not loc_slug:
        return f"https://{host}/jobs/{kw_slug}"
    return f"https://{host}/jobs/{kw_slug}/in-{loc_slug}"


def resolve_totaljobs_search_url(url: str | None) -> str:
    """Normalize Totaljobs search URLs to the localized two-segment form.

    Handles legacy ``/jobs/<keyword>-in-<location>``, ``?location=<place>``
    and the old ``?radius=25`` variants (which Totaljobs can reset with
    ``net::ERR_HTTP2_PROTOCOL_ERROR``) without touching detail ``/job/...``
    or company ``/jobs-at/...`` URLs.
    """
    raw = str(url or "").strip()
    if not raw:
        return raw
    try:
        p = urlsplit(raw)
        host = (p.hostname or "").lower()
        if not any(host == h or host.endswith("." + h) for h in _TOTALJOBS_HOSTS):
            return raw
        path = p.path or ""
        if not path.startswith("/jobs/"):
            return raw
        segs = [s for s in path.split("/") if s]
        if len(segs) < 2 or segs[0].lower() != "jobs":
            return raw
        q = parse_qs(p.query, keep_blank_values=True)
        if any(k in q for k in ("cmpId", "cmp", "jobId", "job_id", "jk")):
            return raw
        # Totaljobs pagination needs siteId+page; radius/location/l are either
        # redundant after canonicalization or can break HTTP/2.  Preserve real
        # selected filters (age, salary, contract, postedWithin, action facets)
        # so page 2 does not silently reset the result set.
        kept = {
            k: v[0] for k, v in q.items()
            if k not in ("radius", "location", "l", "loc") and v and str(v[0]).strip()
        }
        query_slug = ""
        loc_slug = ""
        if len(segs) == 2:
            slug = segs[1]
            loc_raw = str(
                (q.get("location") or q.get("l") or q.get("loc") or [""])[0]
            ).strip()
            slug_has_place = "-in-" in slug.lower()
            if slug_has_place:
                left, right = slug.rsplit("-in-", 1)
                if left:
                    query_slug = left
                    loc_slug = slugify(loc_raw) if (
                        loc_raw and loc_raw.lower() not in _TOTALJOBS_UK_WORDS
                    ) else right
                else:
                    query_slug = slug
            elif loc_raw and loc_raw.lower() not in _TOTALJOBS_UK_WORDS:
                query_slug, loc_slug = slug, slugify(loc_raw)
            else:
                query_slug = slug
            new_path = (
                f"/jobs/{query_slug}/in-{loc_slug}" if loc_slug
                else f"/jobs/{query_slug}"
            )
        elif len(segs) >= 3 and segs[1] and segs[2].lower().startswith("in-"):
            # Already canonical: /jobs/<keyword>/in-<location>
            new_path = f"/jobs/{segs[1]}/{segs[2]}"
            if len(segs) > 3:
                new_path = "/" + "/".join([segs[0], segs[1], segs[2], *segs[3:]])
        else:
            return raw
        qs = urlencode(kept) if kept else ""
        return urlunsplit((p.scheme or "https", p.netloc, new_path, qs, ""))
    except Exception:  # noqa: BLE001
        return raw


def pacing_config(settings: Settings) -> dict[str, Any]:
    browser_cfg = getattr(settings, "browser", None) or {}
    raw = browser_cfg.get("pacing") if isinstance(browser_cfg, dict) else None
    cfg = dict(PACING_DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in ("paced_sources", "extra_paced_hosts", "browser_first_sources"):
                if isinstance(value, (list, tuple, set)):
                    cfg[key] = [str(x) for x in value if str(x).strip()]
                continue
            cfg[key] = value
    return cfg


def _learned_hosts_path(settings: Settings | Any) -> Path | None:
    data_dir = getattr(settings, "data_dir", None)
    if not data_dir:
        return None
    try:
        return Path(data_dir) / "pacing_learned_hosts.json"
    except (TypeError, ValueError):
        return None


def _load_learned_hosts(settings: Settings | Any) -> list[str]:
    path = _learned_hosts_path(settings)
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    items = raw.get("hosts") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for item in items:
        host = str(item or "").strip().lower().removeprefix("www.")
        if host and host not in out and len(host) <= 253:
            out.append(host)
    return out[:200]


def _save_learned_hosts(settings: Settings | Any, hosts: set[str] | list[str]) -> None:
    path = _learned_hosts_path(settings)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        hosts_sorted = sorted({
            str(h).strip().lower().removeprefix("www.")
            for h in hosts if str(h).strip()
        })
        payload = json.dumps({"hosts": hosts_sorted}, ensure_ascii=False, indent=2)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        pass


def is_paced_url(settings: Settings, url: str | None) -> bool:
    """True only for configured/learned anti-bot sources (no ATS/API slowdown)."""
    cfg = pacing_config(settings)
    if not bool(cfg.get("enabled", True)):
        return False
    host = url_hostname(url)
    if not host:
        return False
    paced = {str(x).strip().lower() for x in cfg.get("paced_sources") or [] if str(x).strip()}
    if source_for_host(host) in paced:
        return True
    extras = [str(x).strip().lower().removeprefix("www.") for x in cfg.get("extra_paced_hosts") or [] if str(x).strip()]
    if any(host == x or host.endswith("." + x) for x in extras):
        return True
    if bool(cfg.get("persist_learned_hosts", True)):
        learned = _load_learned_hosts(settings)
        return any(host == x or host.endswith("." + x) for x in learned)
    return False


def detect_challenge_page(http_status: Any, title: str | None, text: str | None) -> dict[str, Any] | None:
    """Classify Cloudflare/Akamai/403/429 anti-bot pages; None for normal pages."""
    try:
        status = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        status = None
    t = str(title or "").strip()
    raw_text = str(text or "")
    title_low = t.lower()
    hay = (title_low + " " + raw_text[:3000].lower())
    kind = None
    marker = None
    for m in _CLOUDFLARE_MARKERS:
        if m in hay:
            kind, marker = "cloudflare", m
            break
    if kind is None:
        for m in _AKAMAI_MARKERS:
            if m in hay:
                kind, marker = "akamai", m
                break
    if kind is None and "access denied" in title_low:
        kind, marker = "access_denied", "title:access denied"
    if kind is None and status in (401, 403) and "access denied" in hay:
        kind, marker = "access_denied", "access denied"
    if kind is None and status == 429:
        kind, marker = "rate_limited", "HTTP 429"
    if kind is None and status == 403:
        kind, marker = "http_403", "HTTP 403"
    if kind is None:
        return None
    return {
        "detected": True,
        "kind": kind,
        "http_status": status,
        "title": t[:160],
        "marker": marker,
    }


class PacingPolicy:
    """Careful paced browser policy for anti-bot protected job boards.

    - real headed Edge/profile is enforced by BrowserSession when force_headed;
    - random 1-2s delay before interactive actions (click/type/set/press/upload);
    - random 2-4s delay before each new navigation;
    - at most N consecutive navigations, then a 10-20s burst cooldown;
    - first challenge/403 stops the source: no automatic retry, user_action_required.
    Only paced hosts are affected; all other sites stay fast.
    """

    def __init__(self, settings: Settings):
        cfg = pacing_config(settings)
        self.settings = settings
        self.config = cfg
        self.enabled = bool(cfg.get("enabled", True))
        self.force_headed = bool(cfg.get("force_headed", True))
        self.paced_sources = {
            str(x).strip().lower() for x in cfg.get("paced_sources") or [] if str(x).strip()
        }
        self.extra_hosts = [
            str(x).strip().lower().removeprefix("www.")
            for x in cfg.get("extra_paced_hosts") or [] if str(x).strip()
        ]
        self.click_min = max(0.0, float(cfg.get("click_delay_min_s", 1.0)))
        self.click_max = max(self.click_min, float(cfg.get("click_delay_max_s", 2.0)))
        self.nav_min = max(0.0, float(cfg.get("navigation_delay_min_s", 2.0)))
        self.nav_max = max(self.nav_min, float(cfg.get("navigation_delay_max_s", 4.0)))
        self.max_consecutive_navigations = max(1, int(cfg.get("max_consecutive_navigations", 3)))
        self.cooldown_min = max(0.0, float(cfg.get("burst_cooldown_min_s", 10.0)))
        self.cooldown_max = max(self.cooldown_min, float(cfg.get("burst_cooldown_max_s", 20.0)))
        self.max_network_retries = max(0, min(5, int(cfg.get("max_network_retries", 1))))
        self.computer_use_sources = {
            str(x).strip().lower() for x in cfg.get("computer_use_sources") or []
            if str(x).strip()
        }
        # Hard upper bound: never more than 10 consecutive CAPTCHA attempts.
        self.captcha_max_attempts = max(1, min(10, int(cfg.get("captcha_max_attempts", 10))))
        self.captcha_verify_timeout_s = max(
            5.0, min(120.0, float(cfg.get("captcha_verify_timeout_s", 35.0)))
        )
        self.native_edge_verification = bool(cfg.get("native_edge_verification", True))
        # Injectable clock/random/sleep hooks keep unit tests deterministic.
        self._random = random.uniform
        self._sleep = asyncio.sleep
        self._clock = time.monotonic
        self._last_action: dict[str, float] = {}
        self._last_navigation: dict[str, float] = {}
        self._nav_count: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._challenge: dict[str, dict[str, Any]] = {}
        self.persist_learned_hosts = bool(cfg.get("persist_learned_hosts", True))
        self._learned_hosts: set[str] = (
            set(_load_learned_hosts(settings)) if self.persist_learned_hosts else set()
        )
        self.events: list[dict[str, Any]] = []

    # -- host/source helpers ------------------------------------------------
    def host_of(self, url_or_host: str | None) -> str:
        return url_hostname(url_or_host)

    def source_key(self, url_or_host: str | None) -> str:
        host = self.host_of(url_or_host)
        if not host:
            return "unknown"
        mapped = source_for_host(host)
        if mapped != host:
            return mapped
        for extra in self.extra_hosts:
            if host == extra or host.endswith("." + extra):
                return extra
        for learned in sorted(self._learned_hosts, key=len, reverse=True):
            if host == learned or host.endswith("." + learned):
                return learned
        return host

    def is_paced_host(self, url_or_host: str | None) -> bool:
        if not self.enabled:
            return False
        host = self.host_of(url_or_host)
        if not host:
            return False
        key = self.source_key(url_or_host)
        if key in self.paced_sources:
            return True
        if any(host == x or host.endswith("." + x) for x in self.extra_hosts):
            return True
        if any(host == x or host.endswith("." + x) for x in self._learned_hosts):
            return True
        return False

    def _record(self, event: str, **fields: Any) -> None:
        item = {"event": event, "at": round(self._clock(), 3), **fields}
        self.events.append(item)
        if len(self.events) > 200:
            self.events = self.events[-200:]

    def _uniform(self, lo: float, hi: float) -> float:
        if hi <= lo:
            return float(lo)
        try:
            value = float(self._random(lo, hi))
        except Exception:  # noqa: BLE001
            value = (lo + hi) / 2.0
        return round(max(lo, min(hi, value)), 2)

    # -- challenge state ----------------------------------------------------
    def active_challenge(self, url: str | None) -> dict[str, Any] | None:
        key = self.source_key(url)
        state = self._challenge.get(key)
        return dict(state) if isinstance(state, dict) and state.get("active") else None

    def clear_challenge(self, url: str | None) -> bool:
        """Clear an active challenge after the user/main agent verified it."""
        key = self.source_key(url)
        removed = self._challenge.pop(key, None)
        self._nav_count[key] = 0
        self._cooldown_until.pop(key, None)
        if removed is not None:
            self._record("challenge_verified", source=key, url=str(url or ""))
        return removed is not None

    def mark_challenge(self, url: str, detection: dict[str, Any], *,
                       action: str = "open", http_status: Any = None) -> dict[str, Any]:
        host = self.host_of(url)
        key = self.source_key(url)
        if host:
            self._learned_hosts.add(host)
            if self.persist_learned_hosts:
                _save_learned_hosts(self.settings, self._learned_hosts)
        state = {
            "active": True,
            "source": key,
            "host": host,
            "kind": str(detection.get("kind") or "challenge"),
            "http_status": detection.get("http_status", http_status),
            "title": detection.get("title"),
            "marker": detection.get("marker"),
            "url": url,
            "action": action,
            "detected_at": round(self._clock(), 3),
        }
        self._challenge[key] = state
        self._nav_count[key] = 0
        self._cooldown_until.pop(key, None)
        self._record("challenge_detected", source=key, host=host, kind=state["kind"],
                     http_status=state.get("http_status"), url=url, action=action)
        return dict(state)

    def observe_page(self, url: str | None, title: str | None, text: str | None, *,
                     http_status: Any = None, action: str = "page_observe") -> dict[str, Any] | None:
        detection = detect_challenge_page(http_status, title, text)
        key = self.source_key(url)
        if detection:
            return self.mark_challenge(str(url or ""), detection, action=action, http_status=http_status)
        if key in self._challenge:
            # Only clear after a visible real page has appeared (e.g. the user
            # completed the challenge and browser_snapshot/browser_wait shows it).
            if str(title or "").strip() or len(str(text or "").strip()) >= 30:
                self._challenge.pop(key, None)
                self._nav_count[key] = 0
                self._cooldown_until.pop(key, None)
                self._record("challenge_cleared", source=key, url=url)
        return None

    def _challenge_blocked(self, key: str, challenge: dict[str, Any], action: str) -> dict[str, Any]:
        return {
            "paced": True,
            "blocked": True,
            "blocked_reason": "challenge_active",
            "source": key,
            "action": action,
            "challenge": dict(challenge),
        }

    # -- timing -------------------------------------------------------------
    async def before_navigation(self, url: str) -> dict[str, Any]:
        if not self.is_paced_host(url):
            return {"paced": False}
        key = self.source_key(url)
        active = self.active_challenge(url)
        if active:
            return self._challenge_blocked(key, active, "open")
        navs = int(self._nav_count.get(key, 0))
        burst = 0.0
        if navs >= self.max_consecutive_navigations:
            burst = self._uniform(self.cooldown_min, self.cooldown_max)
            await self._sleep(burst)
            self._nav_count[key] = 0
            navs = 0
        delay = self._uniform(self.nav_min, self.nav_max)
        await self._sleep(delay)
        self._nav_count[key] = navs + 1
        self._last_navigation[key] = self._clock()
        info = {
            "paced": True,
            "source": key,
            "host": self.host_of(url),
            "action": "open",
            "delay_s": round(delay + burst, 2),
            "navigation_delay_s": round(delay, 2),
            "burst_cooldown_s": round(burst, 2),
            "consecutive_navigations": navs + 1,
            "max_consecutive_navigations": self.max_consecutive_navigations,
        }
        self._record("navigation_paced", **{k: info[k] for k in ("source", "delay_s", "burst_cooldown_s", "consecutive_navigations")}, url=url)
        return info

    async def before_action(self, url: str | None, action: str) -> dict[str, Any]:
        if not self.is_paced_host(url):
            return {"paced": False}
        key = self.source_key(url)
        active = self.active_challenge(url)
        if active:
            return self._challenge_blocked(key, active, action)
        navs = int(self._nav_count.get(key, 0))
        burst = 0.0
        if navs >= self.max_consecutive_navigations:
            burst = self._uniform(self.cooldown_min, self.cooldown_max)
            await self._sleep(burst)
            self._nav_count[key] = 0
            navs = 0
        delay = self._uniform(self.click_min, self.click_max)
        await self._sleep(delay)
        self._last_action[key] = self._clock()
        info = {
            "paced": True,
            "source": key,
            "host": self.host_of(url),
            "action": action,
            "delay_s": round(delay + burst, 2),
            "click_delay_s": round(delay, 2),
            "burst_cooldown_s": round(burst, 2),
            "consecutive_navigations": navs,
            "max_consecutive_navigations": self.max_consecutive_navigations,
        }
        self._record("action_paced", **{k: info[k] for k in ("source", "action", "delay_s", "burst_cooldown_s", "consecutive_navigations")}, url=url)
        return info

    def note_navigation(self, url: str | None, via: str = "click") -> dict[str, Any] | None:
        if not self.is_paced_host(url):
            return None
        key = self.source_key(url)
        navs = int(self._nav_count.get(key, 0)) + 1
        self._nav_count[key] = navs
        self._last_navigation[key] = self._clock()
        info = {
            "paced": True,
            "source": key,
            "via": via,
            "consecutive_navigations": navs,
            "max_consecutive_navigations": self.max_consecutive_navigations,
            "cooldown_next": navs >= self.max_consecutive_navigations,
        }
        self._record("click_navigation", source=key, via=via, consecutive_navigations=navs, url=url)
        return info

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "force_headed": self.force_headed,
            "paced_sources": sorted(self.paced_sources),
            "extra_paced_hosts": list(self.extra_hosts),
            "click_delay_s": [self.click_min, self.click_max],
            "navigation_delay_s": [self.nav_min, self.nav_max],
            "max_consecutive_navigations": self.max_consecutive_navigations,
            "burst_cooldown_s": [self.cooldown_min, self.cooldown_max],
            "max_network_retries": self.max_network_retries,
            "computer_use_sources": sorted(self.computer_use_sources),
            "captcha_max_attempts": self.captcha_max_attempts,
            "captcha_verify_timeout_s": self.captcha_verify_timeout_s,
            "native_edge_verification": self.native_edge_verification,
            "persist_learned_hosts": self.persist_learned_hosts,
            "active_challenges": sorted(self._challenge),
            "learned_hosts": sorted(self._learned_hosts),
        }


def source_for_url(url: str | None, settings: Settings | None = None) -> str:
    host = url_hostname(url)
    if settings is not None:
        return PacingPolicy(settings).source_key(url)
    return source_for_host(host)


class BrowserSession:
    def __init__(self, settings: Settings):
        assert_disposable_path(getattr(settings, "data_dir", None), kind="browser data")
        assert_disposable_path(getattr(settings, "browser_profile_dir", None), kind="browser profile")
        self.settings = settings
        self._pw = None
        self._context = None
        self._page = None
        self._lock = asyncio.Lock()
        self._last_click = 0.0  # popups are adopted only right after a click
        self._trace_path: Path | None = None
        self._ref_frames: dict[int, Any] = {}
        self._next_ref: int = 0
        self._confirmed_uploads: dict[tuple[str, str], dict[str, Any]] = {}
        # Loop/state guards: compare lightweight page state before/after each
        # action and stop identical no-op repeats instead of burning calls.
        self._state_sig: str | None = None
        self._last_action_sig: str | None = None
        self._no_change_streak: int = 0
        self._recent_evals: list[dict[str, Any]] = []
        self._pacing = PacingPolicy(settings)
        self._headless: bool | None = None
        self._channel_used: str | None = None
        self._native_verification_pending: bool = False
        self._rewait_profile_lock: bool = False

    @property
    def running(self) -> bool:
        return self._page is not None and not self._page.is_closed()

    async def ensure(self, headless: bool | None = None):
        async with self._lock:
            if self.running:
                return self._page
            # context alive but the page closed (site closed the tab): reuse
            if self._context is not None:
                pages = [p for p in self._context.pages if not p.is_closed()]
                if pages:
                    self._page = pages[-1]
                    return self._page
            from playwright.async_api import async_playwright

            if self._pw is None:
                self._pw = await async_playwright().start()
            headless = self.settings.browser.get("headless", False) if headless is None else headless
            self._headless = bool(headless)
            configured_channel = str(self.settings.browser.get("channel", "") or "").strip()
            candidate_channels = candidate_browser_channels(configured_channel)
            self.settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
            launch = dict(
                user_data_dir=str(self.settings.browser_profile_dir),
                headless=headless,
                viewport={"width": 1440, "height": 900},
                locale="en-GB",
                timezone_id="Europe/London",
            )
            # Keep Edge clean: no --no-sandbox and no stealth flags (they show
            # up as unsupported command-line flags and break Cloudflare
            # verification). Windows Edge supports the sandbox natively; keep
            # Playwright defaults on Linux where CI sandboxes may restrict it.
            if os.name == "nt":
                launch["chromium_sandbox"] = True
            last_exc: Exception | None = None
            killed_once = False
            chosen_channel: str | None = None
            for ch in candidate_channels:
                kwargs = {**launch, "channel": ch} if ch else launch
                try:
                    self._context = await self._pw.chromium.launch_persistent_context(**kwargs)
                    last_exc = None
                    chosen_channel = ch
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    msg = str(exc).lower()
                    is_profile_lock = (
                        "profile is already in use" in msg
                        or "existing browser session" in msg
                        or "singleton" in msg
                    )
                    if is_profile_lock and self._rewait_profile_lock:
                        # A native Edge verification window may still be
                        # closing; wait for it to flush cookies instead of
                        # force-killing it and losing the clearance cookie.
                        for _ in range(20):
                            await asyncio.sleep(0.5)
                            try:
                                self._context = await self._pw.chromium.launch_persistent_context(**kwargs)
                                last_exc = None
                                chosen_channel = ch
                                break
                            except Exception as exc2:  # noqa: BLE001
                                last_exc = exc2
                                msg2 = str(exc2).lower()
                                if not (
                                    "profile is already in use" in msg2
                                    or "existing browser session" in msg2
                                    or "singleton" in msg2
                                ):
                                    break
                        if self._context is not None:
                            break
                        raise BrowserError(
                            "Work Researcher browser profile is still in use by the native Edge "
                            "verification window. Close that window gracefully (use "
                            "native_edge.close_hint / Close X) so the Cloudflare clearance cookie "
                            "is flushed to disk, then call browser_open(url, captcha_verified=true) "
                            "again."
                        ) from last_exc
                    if (not killed_once) and is_profile_lock:
                        killed_once = True
                        self._kill_profile_processes()
                        try:
                            self._context = await self._pw.chromium.launch_persistent_context(**kwargs)
                            last_exc = None
                            chosen_channel = ch
                            break
                        except Exception as exc2:  # noqa: BLE001
                            last_exc = exc2
                            continue
            if self._context is None and last_exc is not None:
                raise BrowserError(
                    f"Could not launch browser (tried channels={candidate_channels}): {last_exc}. "
                    "On Linux ensure Chromium/Playwright is installed (`uv run playwright install chromium`)."
                ) from last_exc
            self._channel_used = chosen_channel or "bundled"
            self._context.set_default_timeout(
                int(self.settings.browser.get("default_timeout_ms", 15000))
            )
            configured_trace = str(self.settings.browser.get("trace_path", "")).strip()
            if configured_trace:
                self._trace_path = Path(configured_trace)
                self._trace_path.parent.mkdir(parents=True, exist_ok=True)
                await self._context.tracing.start(
                    screenshots=True,
                    snapshots=True,
                    sources=True,
                )
            self._context.on("page", self._on_popup)
            # Edge restores tabs from the previous run in a persistent
            # profile — keep one clean page and close the leftovers, so
            # navigation never lands on a stale tab.
            pages = [p for p in self._context.pages if not p.is_closed()]
            blank = next(
                (p for p in pages if p.url in ("about:blank", "")), None)
            self._page = blank if blank is not None else await self._context.new_page()
            for p in pages:
                if p is not self._page:
                    try:
                        await p.close()
                    except Exception:  # noqa: BLE001 - restored tabs may resist
                        pass
            return self._page

    def _kill_profile_processes(self) -> None:
        """Kill stale browser processes holding the automation profile."""
        import subprocess

        profile = str(self.settings.browser_profile_dir)
        try:
            if os.name == "nt":
                process_env = os.environ.copy()
                process_env["WORK_RESEARCHER_BROWSER_PROFILE"] = profile
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "$wrProfile = $env:WORK_RESEARCHER_BROWSER_PROFILE; "
                     "Get-CimInstance Win32_Process | Where-Object { "
                     "$_.CommandLine -like ('*' + $wrProfile + '*') } | "
                     "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                    capture_output=True, timeout=15, env=process_env)
            else:
                subprocess.run(["pkill", "-f", profile], capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001 - never block the launch
            pass
        import time as _t

        _t.sleep(1.5)

    def _on_popup(self, page) -> None:
        """Adopt target=_blank popups opened by OUR clicks. Pages appearing
        outside a click window (Edge session-restore tabs at launch) must NOT
        steal the active page — they stay reachable via browser_tabs."""
        import time as _time

        if _time.monotonic() - self._last_click < 6 and not page.is_closed():
            self._page = page

    def _active(self):
        if not self.running:
            raise BrowserError("browser not open — call browser_open first")
        return self._page

    async def _settle(self, timeout_ms: int = 3500) -> None:
        page = self._active()
        try:
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except Exception:  # noqa: BLE001 - networkidle often times out; that's fine
            pass

    async def _quick_state(self) -> str:
        """Cheap page state signature for change/loop detection."""
        if not self.running:
            return ""
        try:
            sig = await self._active().evaluate(_STATE_JS)
            return str(sig or "")
        except Exception:  # noqa: BLE001
            return ""

    def _annotate_state(self, snap: dict[str, Any], before: str | None,
                        after: str | None, action_sig: str | None) -> dict[str, Any]:
        if before is None or after is None:
            snap["state_changed"] = True
            return snap
        changed = after != before
        if action_sig and action_sig == self._last_action_sig and not changed:
            self._no_change_streak += 1
        elif changed or (action_sig and action_sig != self._last_action_sig):
            self._no_change_streak = 0
        if action_sig:
            self._last_action_sig = action_sig
        self._state_sig = after
        snap["state_changed"] = bool(changed)
        snap["no_change_streak"] = int(self._no_change_streak)
        return snap

    def _loop_guard(self, action_sig: str) -> dict[str, Any] | None:
        if action_sig == self._last_action_sig and self._no_change_streak >= 2:
            return {
                "ok": False,
                "code": "repeated_noop_action",
                "error": (
                    "The same action was repeated without any page state change; "
                    "do not repeat it again."
                ),
                "no_change_streak": self._no_change_streak,
                "next_action": (
                    "Take a fresh browser_snapshot (or browser_form / browser_wait for a concrete "
                    "text/selector/url state) to see why nothing changed; if CAPTCHA/MFA/manual "
                    "confirmation is present, stop and ask the user."
                ),
            }
        return None

    def _enrich_extracted_jobs(self, jobs: list[dict]) -> list[dict]:
        from . import dedup

        host_map = {
            "cv-library.co.uk": "cv-library",
            "glassdoor.co.uk": "glassdoor",
            "glassdoor.com": "glassdoor",
            "earthworks-jobs.com": "earthworks",
        }
        out: list[dict] = []
        for raw in jobs[:20]:
            if not isinstance(raw, dict):
                continue
            url = str(raw.get("url") or "").strip() or None
            title = raw.get("title")
            text = raw.get("text")
            ext = raw.get("external_id")
            ident = dedup.extract_external_identity(
                source="", source_job_id=str(ext) if ext else None,
                url=url, title=title, description=text,
            )
            host = ""
            if url:
                try:
                    from urllib.parse import urlsplit

                    host = (urlsplit(url).netloc or "").lower().removeprefix("www.")
                except Exception:  # noqa: BLE001
                    host = ""
            source = (
                host_map.get(host)
                or ident.get("host_family")
                or (host.split(":")[0] if host else "browser")
            ).replace("www.", "")
            out.append({
                "source": source,
                "source_job_id": ident.get("external_id") or (str(ext) if ext else None),
                "url": url,
                "canonical_url_key": dedup._url_key(url) if url else None,
                "external_id": ident.get("external_id"),
                "external_identity": ident,
                "title": title,
                "company": raw.get("company"),
                "location_text": raw.get("location_text"),
                "salary_raw": raw.get("salary_raw"),
                "work_mode": raw.get("work_mode"),
                "text": text,
                "posted_at": raw.get("posted_at"),
                "application_deadline": raw.get("application_deadline"),
                "frame_url": raw.get("frame_url"),
                "extraction": raw.get("extraction") or "dom_cards",
            })
        return out

    async def _extract_jobs(self, page) -> dict:
        raw_jobs: list[dict] = []
        methods: set[str] = set()
        total = 0
        for frame in self._page_frames(page):
            try:
                data = await frame.evaluate(_JOBS_JS)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            total += int(data.get("total_found") or 0)
            method = data.get("extraction_method")
            if isinstance(method, str) and method != "none":
                methods.add(method)
            for job in data.get("jobs") or []:
                if isinstance(job, dict):
                    item = dict(job)
                    item["frame_url"] = frame.url
                    raw_jobs.append(item)
        jobs = self._enrich_extracted_jobs(raw_jobs)
        return {
            "jobs": jobs[:20],
            "job_count": min(len(jobs), 20),
            "total_found": max(total, len(jobs)),
            "extraction_method": "+".join(sorted(methods)) if methods else "none",
        }

    async def _snap(self, text_chars: int = 0, focus: str | None = None,
                    filter_text: str | None = None, extract: str | None = None) -> dict:
        page = self._active()
        collected: list[dict] = []
        ref_map: dict[int, Any] = {}
        meta: dict = {"url": page.url, "title": ""}
        for frame in self._page_frames(page):
            data = None
            for attempt in range(2):
                try:
                    data = await frame.evaluate(_TAGGER_JS, self._next_ref)
                    break
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    if attempt == 1 or not (
                            "destroyed" in msg or "Target closed" in msg
                            or "Execution context" in msg or "detached" in msg.lower()):
                        data = None
                        break
                    try:
                        await page.wait_for_timeout(150)
                    except Exception:  # noqa: BLE001
                        pass
            if not isinstance(data, dict):
                continue
            nr = data.get("next_ref")
            if isinstance(nr, int) and nr > self._next_ref:
                self._next_ref = nr
            if frame == page.main_frame:
                meta["url"] = data.get("url") or meta["url"]
                meta["title"] = data.get("title") or meta["title"]
            for el in data.get("elements") or []:
                if len(collected) >= 180:
                    break
                n = el.get("n")
                if not isinstance(n, int):
                    n = len(collected)
                    el["n"] = n
                el["frame_url"] = str(data.get("url") or "")
                ref_map[n] = frame
                collected.append(el)
        data = meta
        elements = collected
        self._ref_frames = ref_map
        if focus:
            groups = {
                "inputs": {"input", "select", "textarea"},
                "buttons": {"button"},
                "links": {"a"},
            }
            wanted = groups.get(focus)
            if wanted:
                elements = [e for e in elements if e["tag"] in wanted]
        if filter_text:
            low = filter_text.lower()
            elements = [e for e in elements
                        if low in (e.get("name") or "").lower()
                        or low in (e.get("value") or "").lower()]
        data["elements"] = elements[:180]
        data["frame_count"] = len(self._page_frames(page))
        if text_chars:
            try:
                text = await page.main_frame.evaluate(
                    "() => (document.body.innerText || '').replace(/\\s+/g, ' ')"
                )
            except Exception:  # noqa: BLE001
                text = ""
            # Include frame text when content lives inside an iframe.
            frame_texts = []
            for frame in self._page_frames(page):
                if frame == page.main_frame:
                    continue
                try:
                    ft = await frame.evaluate(
                        "() => (document.body && document.body.innerText || '').replace(/\\s+/g, ' ')"
                    )
                    if ft and ft.strip():
                        frame_texts.append(ft.strip())
                except Exception:  # noqa: BLE001
                    continue
            full_text = " ".join([text] + frame_texts).strip()
            data["text"] = full_text[:text_chars]
        if extract == "jobs":
            extracted = await self._extract_jobs(page)
            data["jobs"] = extracted["jobs"]
            data["job_count"] = extracted["job_count"]
            data["total_found"] = extracted["total_found"]
            data["extraction_method"] = extracted["extraction_method"]
        elif extract == "job":
            detail = await self._extract_job_detail(page)
            data["job"] = detail["job"]
            data["job_count"] = 1 if detail["job"] else 0
            data["extraction_method"] = detail["extraction_method"]
        pb = portal_playbook(data.get("url"))
        if pb:
            data["portal_playbook"] = pb
        return compact_payload(data)

    async def _extract_job_detail(self, page) -> dict[str, Any]:
        """One-call structured job detail extraction (JSON-LD + DOM + requirements)."""
        from . import requirements as req_mod

        best: dict[str, Any] = {}
        methods: set[str] = set()
        for frame in self._page_frames(page):
            try:
                data = await frame.evaluate(_JOB_DETAIL_JS)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            if data.get("extraction"):
                methods.add(str(data["extraction"]))
            score = len(str(data.get("description") or "")) + len(str(data.get("title") or "")) * 5
            best_score = len(str(best.get("description") or "")) + len(str(best.get("title") or "")) * 5
            if not best or score > best_score:
                best = data
        if not best:
            return {"job": None, "extraction_method": "none"}
        description = str(best.get("description") or "").strip()
        reqs = req_mod.extract_requirements(description) if description else {
            "hard": [], "desirable": [], "experience_years": None,
        }
        desirable_values = [str(r.get("value"))[:160] for r in (reqs.get("desirable") or [])[:8]]
        if description:
            try:
                from .evaluation import _extract_extra_desirable_items

                for item in _extract_extra_desirable_items(description):
                    if item not in desirable_values:
                        desirable_values.append(item[:160])
            except Exception:  # noqa: BLE001
                pass
            # Inline "... experience with X desirable." phrasing.
            for m in re.finditer(
                r"(?:experience\s+(?:with|in|of)|knowledge\s+of|proficiency\s+(?:with|in))\s+"
                r"([A-Za-z0-9+#.,/() -]{3,55}?)\s+desirable\b",
                description, re.I,
            ):
                val = re.sub(r"\s+", " ", m.group(1)).strip(" .,;:-")
                if val and val not in desirable_values:
                    desirable_values.append(val[:160])
        job_url = best.get("url") or page.url
        company = best.get("company") or _infer_employer_from_href(str(job_url or ""))
        location_text = best.get("location_text")
        if not location_text and description:
            loc_m = re.search(
                r"\b(?:location|based in)\s*[:\-]?\s*([A-Z][A-Za-z .'-]{2,70}?)(?:\s*[.;\n]|$)",
                description[:2000], re.I,
            )
            if loc_m:
                location_text = re.sub(r"\s+", " ", loc_m.group(1)).strip(" .,;:-")[:100]
        ids_from_url = _ids_from_url(job_url)
        job = {
            "url": job_url,
            "title": best.get("title"),
            "company": company,
            "location_text": location_text,
            "salary_raw": best.get("salary_raw"),
            "description": description[:12000],
            "requirements": {
                "mandatory": [str(r.get("value"))[:160] for r in (reqs.get("hard") or [])[:12]],
                "desirable": desirable_values[:8],
                "experience_years": reqs.get("experience_years"),
            },
            "apply_url": best.get("apply_url") or best.get("url") or page.url,
            "source_job_id": ids_from_url.get("source_job_id") or best.get("source_job_id"),
            "requisition_id": ids_from_url.get("requisition_id") or best.get("requisition_id"),
            "work_mode": best.get("work_mode"),
            "posted_at": best.get("posted_at"),
            "application_deadline": best.get("application_deadline"),
            "extraction": best.get("extraction"),
        }
        return {"job": job, "extraction_method": "+".join(sorted(methods)) or "none"}

    def _page_frames(self, page) -> list:
        frames = []
        try:
            frames.append(page.main_frame)
            for f in page.frames:
                if f is not page.main_frame and not f.is_detached():
                    frames.append(f)
        except Exception:  # noqa: BLE001
            pass
        return frames

    async def _page_summary(self) -> dict[str, Any]:
        """Compact, frame-aware counts + visible validation errors (no DOM dump)."""
        page = self._active()
        frames = self._page_frames(page)
        totals: dict[str, Any] = {
            "inputs": 0, "buttons": 0, "links": 0, "file_inputs": 0,
            "validation_errors": [], "validation_error_count": 0,
            "frames": len(frames), "inaccessible_frames": 0, "text_chars": 0,
        }
        seen: set[str] = set()
        error_total = 0
        for frame in frames:
            try:
                data = await frame.evaluate(_PAGE_SUMMARY_JS)
            except Exception:  # noqa: BLE001
                totals["inaccessible_frames"] += 1
                continue
            if not isinstance(data, dict):
                totals["inaccessible_frames"] += 1
                continue
            for key in ("inputs", "buttons", "links", "file_inputs", "text_chars"):
                try:
                    totals[key] += int(data.get(key) or 0)
                except (TypeError, ValueError):
                    pass
            error_total += int(data.get("validation_error_count") or 0)
            for err in data.get("validation_errors") or []:
                text = str(err or "").strip()[:200]
                low = text.lower()
                if text and low not in seen and len(totals["validation_errors"]) < 5:
                    seen.add(low)
                    totals["validation_errors"].append(text)
        totals["validation_error_count"] = max(error_total, len(totals["validation_errors"]))
        return totals

    async def _detect_confirmation(self) -> dict[str, Any]:
        page = self._active()
        for frame in self._page_frames(page):
            try:
                data = await frame.evaluate(_CONFIRMATION_JS)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get("confirmed"):
                frame_url = getattr(frame, "url", None)
                return {
                    "confirmed": True,
                    "status": "confirmed",
                    "confirmation_text": str(data.get("text") or "")[:600],
                    "reference": data.get("reference"),
                    "url": str(data.get("url") or page.url),
                    "title": str(data.get("title") or ""),
                    "frame_url": frame_url,
                }
        return {"confirmed": False, "status": "not_found"}

    async def get_evidence(self, ref: str) -> dict[str, Any]:
        """Retrieve persisted full evidence referenced by a compact response."""
        if not isinstance(ref, str) or not _EVIDENCE_REF_RE.match(ref):
            raise BrowserError("invalid evidence_ref format")
        directory = (Path(self.settings.data_dir) / "browser_evidence").resolve()
        path = (directory / f"{ref}.json").resolve()
        if path.parent != directory or not path.is_file():
            raise BrowserError(f"evidence_ref {ref} not found")
        data = json.loads(path.read_text(encoding="utf-8"))
        return {"evidence_ref": ref, "evidence": data}

    async def _compact_action_response(
        self,
        action: str,
        snap: dict[str, Any],
        *,
        include_snapshot: bool,
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if include_snapshot:
            return snap
        if summary is None:
            summary = await self._page_summary()
        payload: dict[str, Any] = {
            "ok": bool(snap.get("error") is None),
            "action": action,
            "url": snap.get("url"),
            "title": snap.get("title"),
            "summary": summary,
            "state_changed": snap.get("state_changed"),
            "no_change_streak": snap.get("no_change_streak"),
            "snapshot_omitted": True,
            "include_snapshot_hint": (
                "call browser_snapshot(focus=..., filter_text=..., extract=...) or repeat "
                "with include_snapshot=true for full elements/text"
            ),
        }
        meta = snap.get("action") if isinstance(snap.get("action"), dict) else {}
        if action == "open":
            payload["http_status"] = snap.get("http_status")
            payload["navigation"] = meta.get("navigation") or {
                "http_status": snap.get("http_status"),
                "ok": snap.get("http_status") is None
                or 200 <= int(snap.get("http_status") or 0) < 400,
            }
            if isinstance(snap.get("job"), dict):
                payload["job"] = snap["job"]
                payload["job_count"] = 1
            if isinstance(snap.get("jobs"), list):
                payload["jobs"] = snap["jobs"]
                payload["job_count"] = snap.get("job_count", len(snap["jobs"]))
                payload["total_found"] = snap.get("total_found")
            if snap.get("extraction_method"):
                payload["extraction_method"] = snap.get("extraction_method")
        elif action == "click":
            if meta.get("target"):
                payload["target"] = meta["target"]
            if "url_changed" in meta:
                payload["url_changed"] = bool(meta.get("url_changed"))
            if isinstance(meta.get("submission"), dict):
                payload["submission"] = meta["submission"]
        elif action == "set":
            if isinstance(meta.get("field"), dict):
                payload["field"] = meta["field"]
        elif action == "upload":
            if isinstance(snap.get("upload"), dict):
                payload["upload"] = snap["upload"]
        pacing = snap.get("pacing") if isinstance(snap.get("pacing"), dict) else None
        if pacing is None and isinstance(meta, dict) and isinstance(meta.get("pacing"), dict):
            pacing = meta["pacing"]
        if isinstance(pacing, dict) and pacing.get("paced"):
            payload["pacing"] = pacing
        challenge = snap.get("challenge")
        if isinstance(challenge, dict) and challenge.get("active"):
            payload["ok"] = False
            payload["status"] = "challenge_required"
            payload["code"] = "challenge_required"
            payload["error"] = "Anti-bot challenge detected — automatic retries are disabled."
            payload["challenge"] = {
                k: challenge.get(k) for k in (
                    "kind", "http_status", "title", "marker", "url", "source",
                    "action", "detected_at",
                ) if challenge.get(k) is not None
            }
            payload["user_action_required"] = True
            payload["auto_retry"] = False
            payload["manual_review_url"] = challenge.get("url") or snap.get("url")
            payload["next_action"] = (
                "Stop automatic retries. Ask the user to complete the verification in the visible "
                "Edge window, then call browser_snapshot or browser_wait to confirm the real page "
                "loaded and continue once. Do not reopen the same URL automatically. If this is a "
                "job-detail page, use manual_review_url or resolve the original employer/ATS posting."
            )
            self._attach_challenge_handoff(
                payload, challenge.get("source") or self._pacing.source_key(str(snap.get("url") or ""))
            )
        full_evidence = {"action": action, "snapshot": snap, "summary": summary}
        return _fit_compact_payload(
            payload,
            settings=self.settings,
            action=action,
            full_evidence=full_evidence,
        )

    def _challenge_blocked_payload(self, action: str, url: str,
                                   info: dict[str, Any] | None = None,
                                   *, http_status: Any = None) -> dict[str, Any]:
        info = info or {}
        ch = info.get("challenge") if isinstance(info.get("challenge"), dict) else None
        ch = ch or self._pacing.active_challenge(url) or {}
        source = info.get("source") or ch.get("source") or self._pacing.source_key(url)
        out = {
            "ok": False,
            "action": action,
            "status": "challenge_required",
            "code": "challenge_required",
            "url": url,
            "source": source,
            "http_status": ch.get("http_status", http_status),
            "pacing": {
                "paced": True,
                "source": source,
                "stopped": True,
                "auto_retry": False,
            },
            "challenge": {
                k: ch.get(k) for k in (
                    "kind", "http_status", "title", "marker", "url", "source",
                    "action", "detected_at",
                ) if ch.get(k) is not None
            },
            "error": "Anti-bot challenge detected — automatic retries are disabled.",
            "user_action_required": True,
            "auto_retry": False,
            "manual_review_url": ch.get("url") or url,
            "next_action": (
                "Stop automatic retries. Ask the user to complete the verification in the visible "
                "Edge window, then call browser_snapshot or browser_wait to confirm the real page "
                "loaded and continue once. Do not reopen the same URL automatically. If this is a "
                "job-detail page, use manual_review_url or resolve the original employer/ATS posting."
            ),
        }
        return self._attach_challenge_handoff(out, source)

    def note_challenge(self, url: str, http_status: Any = None, title: str = "",
                       text: str = "", action: str = "fetch_job_description") -> dict[str, Any] | None:
        """Public helper for non-snapshot callers (e.g. fetch_job_description)."""
        detection = detect_challenge_page(http_status, title, text)
        if detection:
            return self._pacing.mark_challenge(url, detection, action=action, http_status=http_status)
        return self._pacing.active_challenge(url)

    def _attach_snap_challenge(self, snap: dict[str, Any], url: str | None,
                               http_status: Any = None) -> dict[str, Any] | None:
        url = str(url or snap.get("url") or "")
        ch = self._pacing.observe_page(
            url, snap.get("title"), str(snap.get("text") or ""),
            http_status=http_status, action="page_observe",
        )
        if ch:
            snap["challenge"] = ch
            snap["challenge_required"] = True
            if isinstance(snap.get("action"), dict):
                snap["action"]["status"] = "challenge_required"
            self._attach_challenge_handoff(snap, ch.get("source") or self._pacing.source_key(url))
        return ch

    def _computer_use_handoff(self, source: str | None) -> dict[str, Any] | None:
        src = str(source or "").strip().lower()
        if src not in self._pacing.computer_use_sources:
            return None
        return {
            "required": True,
            "skill": "computer-use:computer-use",
            "tool": "mcp__node_repl__js",
            "main_agent_only": True,
            "target": "visible Edge window (Work Researcher persistent profile)",
            "max_attempts": self._pacing.captcha_max_attempts,
            "verify_timeout_s": self._pacing.captcha_verify_timeout_s,
            "steps": list(_COMPUTER_USE_STEPS),
        }

    def _attach_challenge_handoff(self, payload: dict[str, Any], source: str | None) -> dict[str, Any]:
        handoff = self._computer_use_handoff(source)
        if not handoff:
            return payload
        max_attempts = handoff["max_attempts"]
        timeout_s = handoff["verify_timeout_s"]
        payload["computer_use_required"] = True
        payload["computer_use"] = handoff
        payload["next_action"] = (
            "Switch to computer-use:computer-use (mcp__node_repl__js, main agent only) and complete "
            "the Indeed/Cloudflare verification in the visible Edge window. Try up to "
            f"{max_attempts} consecutive attempts: observe screenshot/AX, click 'Verify you are human' "
            "using a fresh element index, then wait/poll up to "
            f"{timeout_s:.0f}s after each click for the real Indeed jobs page "
            "('Additional Verification Required' is often transitional). On success close native "
            "Edge gracefully and call browser_open(url, captcha_verified=true) once (or "
            "browser_snapshot/browser_wait if a Playwright page is still open) to confirm the real "
            f"page and continue. Never auto-retry via MCP; if all {max_attempts} attempts fail, stop "
            "and ask the user or use manual_review_url."
        )
        return payload

    async def _prepare_native_verification(
        self, payload: dict[str, Any], url: str, source: str | None,
    ) -> dict[str, Any]:
        """On a real-headless-Edge challenge, release Playwright and open a normal
        Edge window on the same persistent profile so computer-use verification
        can pass Cloudflare and persist the clearance cookie (Windows)."""
        handoff = payload.get("computer_use")
        if not isinstance(handoff, dict):
            return payload
        max_attempts = self._pacing.captcha_max_attempts
        timeout_s = self._pacing.captcha_verify_timeout_s
        handoff["max_attempts"] = max_attempts
        handoff["verify_timeout_s"] = timeout_s
        src = str(source or "").strip().lower()
        if (
            src not in self._pacing.computer_use_sources
            or not self._pacing.native_edge_verification
        ):
            return payload
        if self._headless:
            return payload
        exe = find_native_edge_executable(self.settings)
        if not exe:
            handoff["native_edge"] = {
                "launched": False,
                "reason": (
                    "Microsoft Edge executable not found (native verification is Windows-only); "
                    "use the currently open visible Edge window via computer-use."
                ),
                "max_attempts": max_attempts,
                "verify_timeout_s": timeout_s,
            }
            payload["next_action"] = (
                f"Switch to computer-use:computer-use (mcp__node_repl__js, main agent only) and try up to "
                f"{max_attempts} consecutive attempts in the visible Edge window: click 'Verify you are human' "
                f"using a fresh element index, then wait/poll up to {timeout_s:.0f}s for the real Indeed jobs page "
                "('Additional Verification Required' can be transitional). On success call "
                "browser_snapshot/browser_wait once to confirm the real page (or browser_open(url, "
                f"captcha_verified=true) if the browser was closed), then continue. Never auto-retry via MCP; "
                f"if all {max_attempts} attempts fail, stop and ask the user or use manual_review_url."
            )
            return payload
        try:
            was_running = bool(self._context is not None or self._page is not None)
            await self.close()
            if was_running:
                await asyncio.sleep(0.4)
            info = launch_native_edge_verification(
                self.settings.browser_profile_dir, url, exe,
            )
            pid = info.get("pid")
            close_hint = (
                f'powershell -NoProfile -Command "(Get-Process -Id {pid}).CloseMainWindow()"'
                if pid else "close the native Edge window with its Close (X) button"
            )
            handoff["target"] = (
                "visible Edge window (normal non-Playwright Microsoft Edge with the Work Researcher "
                "persistent profile)"
            )
            handoff["native_edge"] = {
                **info,
                "launched": True,
                "released_playwright_browser": was_running,
                "max_attempts": max_attempts,
                "verify_timeout_s": timeout_s,
                "required_labels": ["Verify you are human"],
                "transitional_markers": [
                    "Additional Verification Required", "Just a moment...", "Security Check",
                ],
                "success_conditions": (
                    "real Indeed jobs page visible (title/heading shows jobs; no Just a moment, "
                    "Security Check or Additional Verification Required)"
                ),
                "resume_call": f'browser_open(url={url!r}, captcha_verified=true)',
                "close_hint": close_hint,
            }
            self._native_verification_pending = True
            payload["native_edge_verification"] = True
            payload["browser_released_for_verification"] = True
            payload["next_action"] = (
                f"Native Edge verification window launched (pid={pid}) with the Work Researcher profile; "
                "Playwright released the profile. Switch to computer-use:computer-use (mcp__node_repl__js, "
                "main agent only), attach to that Edge window, dismiss Restore pages / one-time welcome "
                f"prompts, and try up to {max_attempts} consecutive attempts: click 'Verify you are human' "
                f"with a fresh element index, then poll up to {timeout_s:.0f}s for the REAL Indeed jobs page "
                "('Additional Verification Required' is often transitional, do not stop immediately). On "
                "success close native Edge gracefully using native_edge.close_hint (CloseMainWindow) so the "
                "clearance cookie is flushed, then call browser_open(url, captcha_verified=true) ONCE and "
                "continue browser_extract_cards/search. Never auto-retry via MCP; never use stealth/proxy/"
                f"fingerprint/third-party CAPTCHA solvers; if all {max_attempts} attempts fail, stop and ask "
                "the user or use manual_review_url."
            )
        except Exception as exc:  # noqa: BLE001
            handoff["native_edge"] = {
                "launched": False,
                "error": _shorten(str(exc), 260),
                "profile_dir": str(self.settings.browser_profile_dir),
                "max_attempts": max_attempts,
                "verify_timeout_s": timeout_s,
            }
            payload["next_action"] = (
                "Native Edge launch failed. Switch to computer-use:computer-use (mcp__node_repl__js, main agent "
                f"only) and try up to {max_attempts} consecutive attempts in the visible Edge window (or ask the "
                f"user to open Edge with profile {self.settings.browser_profile_dir}). After success call "
                "browser_open(url, captcha_verified=true) once (or browser_snapshot/browser_wait if a Playwright "
                f"page is open), then continue. Never auto-retry via MCP; if all {max_attempts} attempts fail, "
                "stop and ask the user or use manual_review_url."
            )
        return payload

    def _attach_pacing(self, snap: dict[str, Any], info: dict[str, Any] | None) -> None:
        if isinstance(info, dict) and info.get("paced"):
            snap["pacing"] = {
                k: info.get(k) for k in (
                    "paced", "source", "host", "action", "delay_s", "click_delay_s",
                    "navigation_delay_s", "burst_cooldown_s", "consecutive_navigations",
                    "max_consecutive_navigations", "network_retries",
                ) if info.get(k) is not None
            }
            if isinstance(snap.get("action"), dict):
                snap["action"]["pacing"] = snap["pacing"]

    # ------------------------------------------------------------- actions ----
    async def _clear_stale_akamai_cookie(self, url: str) -> list[str]:
        """Drop only the stale Akamai bot-session cookie before a bounded retry.

        A stale ``ak_bmsc`` cookie in the persistent Edge profile triggers
        ``net::ERR_HTTP2_PROTOCOL_ERROR`` on some Totaljobs pagination pages
        while login/auth cookies are unaffected. Never clears other cookies.
        """
        if self._context is None:
            return []
        domains: set[str] = set()
        try:
            cookies = await self._context.cookies([url])
            for c in cookies or []:
                if str(c.get("name") or "") == "ak_bmsc" and c.get("domain"):
                    domains.add(str(c["domain"]))
        except Exception:  # noqa: BLE001
            pass
        host = url_hostname(url)
        if not domains and host:
            parts = host.split(".")
            domains.add(host)
            if len(parts) >= 2:
                domains.add("." + ".".join(parts[-2:]))
        cleared: list[str] = []
        for domain in sorted(domains):
            try:
                await self._context.clear_cookies(name="ak_bmsc", domain=domain)
                cleared.append(domain)
            except Exception:  # noqa: BLE001
                continue
        return cleared

    async def open(self, url: str, headless: bool | None = None,
                   extract: str | None = None, include_snapshot: bool = True,
                   captcha_verified: bool = False) -> dict:
        if extract not in (None, "jobs", "job"):
            raise BrowserError("extract must be 'jobs', 'job' or omitted")
        # Friendly Glassdoor/Totaljobs search URLs are resolved to their
        # canonical location-aware URLs before the single paced navigation.
        url = await resolve_glassdoor_search_url(url)
        url = resolve_totaljobs_search_url(url)
        paced_requested = self._pacing.is_paced_host(url)
        if paced_requested and self._pacing.force_headed:
            # These boards are always opened in the REAL headed Edge persistent
            # profile; a previously launched headless session is replaced once.
            if self.running and self._headless is True:
                await self.close()
            headless = False
        if captcha_verified:
            self._pacing.clear_challenge(url)
        pre = await self._pacing.before_navigation(url)
        if pre.get("blocked"):
            return self._challenge_blocked_payload("open", url, pre)
        if pre.get("paced"):
            pre = {**pre, "network_retries": 0}
        if captcha_verified:
            self._rewait_profile_lock = True
        try:
            page = await self.ensure(headless)
        finally:
            self._rewait_profile_lock = False
        if paced_requested:
            # Anti-bot challenge/403/429 is NEVER retried; one paced retry is
            # allowed only for transient network/protocol/timeout errors such
            # as Totaljobs' intermittent net::ERR_HTTP2_PROTOCOL_ERROR.
            attempts = 0
            while True:
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded")
                    break
                except Exception as exc:  # noqa: BLE001
                    if is_transient_navigation_error(exc) and attempts < self._pacing.max_network_retries:
                        attempts += 1
                        cleared_cookie_domains = await self._clear_stale_akamai_cookie(url)
                        retry_pre = await self._pacing.before_navigation(url)
                        if retry_pre.get("blocked"):
                            return self._challenge_blocked_payload("open", url, retry_pre)
                        if retry_pre.get("paced"):
                            pre = {**retry_pre, "network_retries": attempts}
                        self._pacing._record(
                            "navigation_retry",
                            source=self._pacing.source_key(url),
                            attempt=attempts,
                            error=f"{type(exc).__name__}: {str(exc)[:180]}",
                            url=url,
                            stale_cookie_cleared=bool(cleared_cookie_domains),
                        )
                        continue
                    if is_transient_navigation_error(exc):
                        raise BrowserError(
                            f"Transient navigation failure on paced source after "
                            f"{attempts + 1} attempt(s): {type(exc).__name__}: {str(exc)[:260]}. "
                            "Automatic network retries are exhausted; record source status='error' "
                            "(not blocked/challenge) and continue with the direct/original-source fallback."
                        ) from exc
                    raise BrowserError(
                        "Navigation failed on a paced anti-bot source; automatic retry is disabled. "
                        "Complete any user verification in the visible Edge window, or use the "
                        "direct link/original-source fallback without reopening repeatedly."
                    ) from exc
        else:
            try:
                resp = await page.goto(url, wait_until="domcontentloaded")
            except Exception:  # noqa: BLE001
                await page.wait_for_timeout(1500)
                resp = await page.goto(url, wait_until="domcontentloaded")
        await self._settle()
        self._confirmed_uploads.clear()
        self._recent_evals.clear()
        self._last_action_sig = None
        self._no_change_streak = 0
        out = await self._snap(text_chars=600, extract=extract)
        status = resp.status if resp else None
        nav_ok = status is None or 200 <= int(status) < 400
        out["http_status"] = status
        out["action"] = {
            "type": "open",
            "navigation": {
                "http_status": status,
                "ok": nav_ok,
                "status": "ok" if nav_ok else "http_error",
            },
        }
        self._attach_pacing(out, pre)
        challenge = self._attach_snap_challenge(out, url, status)
        if challenge:
            payload = self._challenge_blocked_payload(
                "open", url,
                {"challenge": challenge, "source": self._pacing.source_key(url)},
                http_status=status,
            )
            return await self._prepare_native_verification(
                payload, url, self._pacing.source_key(url),
            )
        if captcha_verified:
            self._native_verification_pending = False
        self._state_sig = await self._quick_state()
        out["state_changed"] = True
        return await self._compact_action_response(
            "open", out, include_snapshot=include_snapshot,
        )

    async def snapshot(self, focus: str | None = None, filter_text: str | None = None,
                       text_chars: int = 800, modal_only: bool = False,
                       extract: str | None = None) -> dict:
        """Surgical page view. extract="jobs" adds structured job cards
        (url, source/ID, title, company, location, salary, work_mode, text);
        extract="job" returns one job detail (title, employer, location,
        salary, description, mandatory/desirable requirements, apply_url,
        source_job_id) in the same pass; modal_only=true shows only the active dialog."""
        if extract not in (None, "jobs", "job"):
            raise BrowserError("extract must be 'jobs', 'job' or omitted")
        if modal_only:
            snap = await self._snap_modal(filter_text)
            self._attach_snap_challenge(snap, snap.get("url"))
            return snap
        snap = await self._snap(text_chars=text_chars, focus=focus,
                                filter_text=filter_text, extract=extract)
        # Read-only observation: after the user resolves a challenge in the
        # visible window this clears the per-source block once a real page shows.
        self._attach_snap_challenge(snap, snap.get("url"))
        return snap

    async def inspect_form(
        self,
        *,
        limit: int = 60,
        offset: int = 0,
        include_options: bool = True,
        frame_url: str | None = None,
        shadow_host: str | None = None,
        field_ref: str | None = None,
        since_state_token: str | None = None,
    ) -> dict[str, Any]:
        """Single-call form inspection across light DOM, nested open Shadow DOM
        and accessible iframes. Returns bounded, frame/shadow-aware locators
        (data-wr-n ref + stable selector/path), validation errors, native/custom
        options and explicit coverage limitations."""
        page = self._active()
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        frames = self._page_frames(page)
        frames_info: list[dict[str, Any]] = []
        inaccessible: list[dict[str, Any]] = []
        raw_controls: list[dict[str, Any]] = []
        validation_errors: list[dict[str, Any]] = []
        closed_roots: list[dict[str, Any]] = []
        frame_ref_map: dict[int, Any] = {}
        current_offset = self._next_ref
        main_url = page.url
        main_title = ""
        any_frame_truncated = False
        for idx, frame in enumerate(frames):
            furl = str(getattr(frame, "url", "") or "")
            fname = str(getattr(frame, "name", "") or "")
            finfo: dict[str, Any] = {"id": idx, "url": furl, "name": fname or None}
            try:
                data = await frame.evaluate(
                    _INSPECT_FORM_JS,
                    {"offset": current_offset, "include_options": bool(include_options)},
                )
            except Exception as exc:  # noqa: BLE001
                inaccessible.append({
                    "frame_index": idx, "url": furl, "name": fname or None,
                    "error": _shorten(str(exc), 200),
                })
                frames_info.append({**finfo, "accessible": False, "controls": 0})
                continue
            if not isinstance(data, dict):
                inaccessible.append({
                    "frame_index": idx, "url": furl, "name": fname or None,
                    "error": "inspection returned no data",
                })
                frames_info.append({**finfo, "accessible": False, "controls": 0})
                continue
            nr = data.get("next_ref")
            if isinstance(nr, int) and nr > self._next_ref:
                self._next_ref = nr
            if idx == 0:
                main_url = str(data.get("url") or main_url)
                main_title = str(data.get("title") or main_title)
            frame_controls = [c for c in (data.get("controls") or []) if isinstance(c, dict)]
            for c in frame_controls:
                ref = c.get("ref")
                if isinstance(ref, int):
                    frame_ref_map[ref] = frame
                item = dict(c)
                item["frame"] = idx
                raw_controls.append(item)
            for err in data.get("validation_errors") or []:
                if isinstance(err, dict):
                    item = dict(err)
                    item["frame"] = idx
                    validation_errors.append(item)
            for host in data.get("closed_shadow_hosts") or []:
                if isinstance(host, dict):
                    item = dict(host)
                    item["frame"] = idx
                    closed_roots.append(item)
            if data.get("truncated_controls"):
                any_frame_truncated = True
            frames_info.append({**finfo, "accessible": True, "controls": len(frame_controls)})
        for ref, frame in frame_ref_map.items():
            self._ref_frames[ref] = frame

        # State token uses unfiltered form state and is independent of pagination/options flag.
        state_controls = []
        for c in raw_controls:
            state_controls.append({
                k: c.get(k) for k in (
                    "frame", "ref", "kind", "type", "name", "id", "value",
                    "checked", "disabled", "required", "options_total",
                    "selected_values", "error", "sensitive",
                )
            })
        state_material = {
            "url": main_url,
            "frames": [
                {"id": f["id"], "url": f["url"], "accessible": f.get("accessible")}
                for f in frames_info
            ],
            "controls": state_controls,
            "validation_errors": [e.get("text") for e in validation_errors],
            "closed_shadow_roots": [
                {"frame": h.get("frame"), "selector": h.get("selector")} for h in closed_roots
            ],
        }
        token = "ifs_" + hashlib.sha256(
            json.dumps(state_material, ensure_ascii=False, default=str, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]

        warnings: list[str] = []
        frame_filter = frame_url.strip().lower() if frame_url else None
        filtered = list(raw_controls)
        if frame_filter:
            frame_ids = {
                f["id"] for f in frames_info
                if frame_filter in str(f.get("url") or "").lower()
                or frame_filter in str(f.get("name") or "").lower()
            }
            if not frame_ids:
                warnings.append(f"no accessible frame matched frame_url={frame_url!r}")
                filtered = []
            else:
                filtered = [c for c in filtered if c.get("frame") in frame_ids]
                validation_errors = [
                    e for e in validation_errors if e.get("frame") in frame_ids
                ]
                closed_roots = [h for h in closed_roots if h.get("frame") in frame_ids]
        if shadow_host:
            needle = shadow_host.lower()
            filtered = [
                c for c in filtered
                if any(needle in str(p).lower() for p in (c.get("shadow_path") or []))
                or needle in str(c.get("selector") or "").lower()
            ]
            if not filtered:
                warnings.append(f"no controls matched shadow_host={shadow_host!r}")
        targeted = bool(field_ref)
        if field_ref:
            needle_ref = str(field_ref)
            filtered = [
                c for c in filtered
                if str(c.get("ref")) == needle_ref
                or str(c.get("selector")) == needle_ref
                or str(c.get("id")) == needle_ref
            ]
            if not filtered:
                warnings.append(f"no controls matched field_ref={field_ref!r}")
            matched_refs = {c.get("ref") for c in filtered}
            validation_errors = [
                e for e in validation_errors
                if e.get("field_ref") in matched_refs
                or any(
                    c.get("selector") == e.get("selector") or c.get("id") == e.get("id")
                    for c in filtered
                )
            ]

        errors_out: list[dict[str, Any]] = []
        for e in validation_errors[:40]:
            errors_out.append({
                "text": _shorten(str(e.get("text") or ""), 180),
                "field_ref": e.get("field_ref"),
                "selector": e.get("selector"),
                "shadow_path": e.get("shadow_path") or [],
                "frame": e.get("frame"),
            })
        closed_out: list[dict[str, Any]] = []
        for h in closed_roots[:30]:
            item = {
                "tag": h.get("tag"),
                "selector": h.get("selector"),
                "frame": h.get("frame"),
            }
            if h.get("shadow_path"):
                item["shadow_path"] = h["shadow_path"]
            closed_out.append(item)
        limitations = [
            "Closed shadow roots are not traversable from page JS; reported by heuristic only.",
            "Inaccessible iframes are listed explicitly; their controls cannot be inspected.",
            "Controls/options are capped and paginated; use offset/limit, frame_url, shadow_host or field_ref.",
        ]
        if any_frame_truncated:
            limitations.append("A frame hit the per-frame control cap (400).")
        out: dict[str, Any] = {
            "ok": True,
            "url": main_url,
            "title": main_title,
            "state_token": token,
            "stale": bool(since_state_token and since_state_token != token),
            "state_unchanged": bool(since_state_token and since_state_token == token),
            "targeted": targeted,
            "frames": frames_info,
            "inaccessible_frames": inaccessible,
            "closed_shadow_roots": closed_out,
            "limitations": limitations,
            "controls": [],
            "validation_errors": errors_out,
            "controls_total": len(filtered),
            "controls_total_all": len(raw_controls),
            "controls_returned": 0,
            "controls_truncated": False,
            "offset": offset,
            "limit": limit,
            "has_more": False,
            "next_offset": None,
            "options_truncated": 0,
            "options_included": bool(include_options),
            "frame_control_cap_hit": bool(any_frame_truncated),
            "warnings": warnings,
            "detail_hint": (
                "Use ref with browser_set/click/upload; selector/shadow_path/frame give stable "
                "locators. Pass since_state_token or field_ref/frame_url/shadow_host as needed."
            ),
        }
        if since_state_token:
            if out["stale"]:
                out["previous_state_token"] = since_state_token
                out["stale_hint"] = (
                    "Page/form state changed since the previous inspection; discard old "
                    "refs/selectors and use the fresh controls below."
                )
            else:
                out["stale_hint"] = "Page/form state unchanged since the previous inspection."

        def _render_state(
            entries: list[dict[str, Any]],
            errs: list[dict[str, Any]],
            closed: list[dict[str, Any]],
            cut: bool,
        ) -> int:
            out["controls"] = entries
            out["validation_errors"] = errs
            out["closed_shadow_roots"] = closed
            returned = len(entries)
            out["controls_returned"] = returned
            next_off = offset + returned if offset + returned < len(filtered) else None
            out["has_more"] = next_off is not None
            out["next_offset"] = next_off
            out["controls_truncated"] = bool(
                next_off is not None or cut or any_frame_truncated
            )
            out["page_limited_by_budget"] = bool(cut)
            out["options_truncated"] = sum(
                int(c.get("options_truncated") or 0) for c in entries
            )
            return _compact_json_bytes(out)

        # Ensure metadata alone fits; trim diagnostics before touching controls.
        while _render_state([], errors_out, closed_out, False) > FORM_INSPECT_MAX_BYTES:
            if len(errors_out) > 2:
                errors_out = errors_out[: max(1, len(errors_out) // 2)]
            elif len(closed_out) > 2:
                closed_out = closed_out[: max(1, len(closed_out) // 2)]
            elif len(out["limitations"]) > 1:
                out["limitations"] = out["limitations"][:1]
            else:
                break

        option_cap = 30 if targeted else 12

        def _slim_control(control: dict[str, Any], max_options: int) -> dict[str, Any]:
            item = dict(control)
            opts = item.get("options")
            if isinstance(opts, list):
                item["options"] = opts[:max_options]
                if item.get("options_total") is not None:
                    item["options_truncated"] = max(
                        0, int(item["options_total"]) - len(item["options"]),
                    )
            return item

        window = filtered[offset: offset + limit]
        visible: list[dict[str, Any]] = []
        cut_by_budget = False
        for control in window:
            rec = _slim_control(control, option_cap)
            if _render_state(visible + [rec], errors_out, closed_out, False) <= FORM_INSPECT_MAX_BYTES:
                visible.append(rec)
                continue
            if not visible:
                fitted = None
                for cap in (4, 0):
                    alt = _slim_control(control, cap)
                    if cap == 0:
                        alt = {k: v for k, v in alt.items() if k != "options"}
                    if _render_state([alt], errors_out, closed_out, True) <= FORM_INSPECT_MAX_BYTES:
                        fitted = alt
                        break
                if fitted is None and errors_out:
                    errors_out = errors_out[:2]
                    if _render_state([_slim_control(control, 0)], errors_out, closed_out, True) <= FORM_INSPECT_MAX_BYTES:
                        fitted = _slim_control(control, 0)
                        fitted = {k: v for k, v in fitted.items() if k != "options"}
                if fitted is not None:
                    visible.append(fitted)
                cut_by_budget = True
            else:
                cut_by_budget = True
            break
        _render_state(visible, errors_out, closed_out, cut_by_budget)
        # Last-resort metadata shrink if a pathological single control pushed over budget.
        while _compact_json_bytes(out) > FORM_INSPECT_MAX_BYTES and errors_out:
            errors_out = errors_out[:-1]
            _render_state(visible, errors_out, closed_out, cut_by_budget)
        while _compact_json_bytes(out) > FORM_INSPECT_MAX_BYTES and closed_out:
            closed_out = closed_out[:-1]
            _render_state(visible, errors_out, closed_out, cut_by_budget)
        if _compact_json_bytes(out) > FORM_INSPECT_MAX_BYTES and visible:
            visible = [
                {
                    k: v for k, v in c.items()
                    if k in (
                        "ref", "kind", "type", "label", "name", "id", "data_test",
                        "required", "value", "checked", "disabled", "selector",
                        "shadow_path", "frame", "purpose", "error", "sensitive",
                    )
                }
                for c in visible
            ]
            _render_state(visible, errors_out, closed_out, cut_by_budget)
        return out

    async def extract_cards(
        self,
        *,
        limit: int = 25,
        offset: int = 0,
        keyword_filter: str | None = None,
    ) -> dict[str, Any]:
        """Extract deduplicated job listing cards + next-page control from the
        current page (light DOM + nested open shadowRoots + accessible frames)
        in one browser round-trip."""
        page = self._active()
        active_challenge = self._pacing.active_challenge(page.url)
        if active_challenge:
            return self._challenge_blocked_payload(
                "extract_cards", page.url,
                {"challenge": active_challenge, "source": self._pacing.source_key(page.url)},
            )
        if str(page.url or "").startswith("chrome-error://"):
            return {
                "ok": False, "status": "error", "code": "network_error",
                "action": "extract_cards", "url": page.url,
                "error": (
                    "Browser is showing a chrome-error:// network interstitial; no cards "
                    "were read. Record source status='error' (not blocked/empty) and keep "
                    "the last successful page's saved findings."
                ),
                "cards": [], "total": 0, "total_unfiltered": 0, "returned": 0,
                "limit": int(limit), "offset": int(offset),
                "has_more": False, "next_offset": None,
                "pagination": {
                    "found": False, "type": None, "next_url": None, "next_text": None,
                    "disabled": False, "ref": None, "selector": None,
                    "shadow_path": [], "frame": None,
                },
                "next_action": None,
            }
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        raw_cards: list[dict[str, Any]] = []
        pagination: dict[str, Any] | None = None
        inaccessible: list[dict[str, Any]] = []
        main_url = page.url
        main_title = ""
        main_text = ""
        shadow_roots_visited = 0

        async def _scan_frames() -> None:
            nonlocal pagination, main_url, main_title, main_text, shadow_roots_visited
            frames = self._page_frames(page)
            current_offset = self._next_ref
            for idx, frame in enumerate(frames):
                furl = str(getattr(frame, "url", "") or "")
                fname = str(getattr(frame, "name", "") or "")
                try:
                    data = await frame.evaluate(
                        _EXTRACT_CARDS_JS,
                        {"offset": current_offset, "frame_id": idx},
                    )
                except Exception as exc:  # noqa: BLE001
                    inaccessible.append({
                        "frame_index": idx, "url": furl, "name": fname or None,
                        "error": _shorten(str(exc), 200),
                    })
                    continue
                if not isinstance(data, dict):
                    inaccessible.append({
                        "frame_index": idx, "url": furl, "name": fname or None,
                        "error": "card extraction returned no data",
                    })
                    continue
                nr = data.get("next_ref")
                if isinstance(nr, int) and nr > self._next_ref:
                    self._next_ref = nr
                if idx == 0:
                    main_url = str(data.get("url") or main_url)
                    main_title = str(data.get("title") or main_title)
                    main_text = str(data.get("body_text_sample") or main_text)
                try:
                    shadow_roots_visited += int(data.get("shadow_roots_visited") or 0)
                except (TypeError, ValueError):
                    pass
                for c in data.get("cards") or []:
                    if isinstance(c, dict):
                        item = dict(c)
                        item["frame"] = int(item.get("frame", idx))
                        raw_cards.append(item)
                p = data.get("pagination")
                if isinstance(p, dict):
                    if isinstance(p.get("ref"), int):
                        self._ref_frames[p["ref"]] = frame
                    if pagination is None or (idx == 0 and pagination.get("frame") != 0):
                        pagination = dict(p)

        await _scan_frames()
        # Brief single settle retry for JS SPAs (NES Fircroft, Coveo, Workday, Oracle)
        # that hydrate job cards ~1-2s after load.
        if not raw_cards and offset == 0 and str(main_url or "").startswith(("http://", "https://")):
            try:
                await page.wait_for_timeout(1500)
                inaccessible.clear()
                shadow_roots_visited = 0
                await _scan_frames()
            except Exception:  # noqa: BLE001
                pass

        challenge = self._pacing.observe_page(
            main_url, main_title, main_text, action="extract_cards",
        )
        if challenge:
            return self._challenge_blocked_payload(
                "extract_cards", main_url,
                {"challenge": challenge, "source": self._pacing.source_key(main_url)},
            )

        def _pagination_out(p: dict[str, Any] | None) -> dict[str, Any]:
            if not isinstance(p, dict):
                return {
                    "found": False, "type": None, "next_url": None, "next_text": None,
                    "disabled": False, "ref": None, "selector": None,
                    "shadow_path": [], "frame": None,
                }
            return {
                "found": bool(
                    p.get("next_url") or p.get("next_text") or p.get("ref") is not None
                ),
                "type": p.get("type"),
                "next_url": _shorten(p.get("next_url"), 500) if p.get("next_url") else None,
                "next_text": _shorten(p.get("next_text"), 80) if p.get("next_text") else None,
                "disabled": bool(p.get("disabled")),
                "ref": p.get("ref"),
                "selector": p.get("selector"),
                "shadow_path": p.get("shadow_path") or [],
                "frame": p.get("frame"),
            }

        deduped: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        for c in raw_cards:
            href = _canonical_card_href(c.get("href"))
            if not href:
                continue
            source = _source_from_href(href)
            sid_raw = c.get("source_job_id")
            rid_raw = c.get("requisition_id")
            sid = str(sid_raw).strip() if sid_raw is not None and str(sid_raw).strip() else None
            rid = str(rid_raw).strip() if rid_raw is not None and str(rid_raw).strip() else None
            id_keys = []
            if sid:
                id_keys.append(f"{source}|sid|{sid}")
            if rid:
                id_keys.append(f"{source}|rid|{rid}")
            if href in seen_urls or any(k in seen_ids for k in id_keys):
                continue
            seen_urls.add(href)
            seen_ids.update(id_keys)
            company = _shorten(c.get("company"), 120) if c.get("company") else None
            if not company:
                company = _infer_employer_from_href(href)
            work_modes = [
                str(x) for x in (c.get("work_modes") or [])
                if x in ("remote", "hybrid", "onsite", "offshore", "field")
            ]
            rotation_pattern = c.get("rotation_pattern") if c.get("rotation_pattern") in (
                "rotation", "fifo", "residential",
            ) else None
            card = {
                "title": _shorten(str(c.get("title") or ""), 160),
                "company": company,
                "location": _shorten(c.get("location"), 100) if c.get("location") else None,
                "href": href,
                "snippet": _shorten(str(c.get("snippet") or ""), 220),
                "posted_at": _shorten(c.get("posted_at"), 80) if c.get("posted_at") else None,
                "salary": _parse_salary_display(c.get("salary_raw")),
                "source_job_id": sid,
                "requisition_id": rid,
                "work_mode": c.get("work_mode") if c.get("work_mode") in (
                    "remote", "hybrid", "onsite", "offshore", "field",
                ) else None,
                "contract_type": c.get("contract_type") or None,
                "source": source,
                "frame": int(c.get("frame") or 0),
            }
            if len(work_modes) > 1:
                card["work_modes"] = work_modes
            if rotation_pattern:
                card["rotation_pattern"] = rotation_pattern
            if c.get("shadow_path"):
                card["shadow_path"] = list(c["shadow_path"])
            if source == "glassdoor":
                serp_base = glassdoor_base_serp_url(main_url)
                if serp_base:
                    card["source_page_url"] = serp_base
            deduped.append(card)

        # Search-relevance layer for an explicit page query (e.g. Rigzone ?sk=MWD):
        # m/w/d is stripped by term_coverage, so German gender-marker adverts with no
        # real MWD context are not presented as matching results. Genuine cards that
        # contain both MWD and m/w/d keep their positive relevance and are never
        # dropped merely for the gender marker. Zero-relevance cards are hidden only
        # when at least one positive match exists on the page; the count is reported.
        from urllib.parse import parse_qs, urlparse
        from .textutils import query_terms, term_coverage

        page_query = ""
        try:
            qs = parse_qs(urlparse(main_url).query)
            for qk in ("sk", "search", "q", "query", "keywords", "keyword", "searchTerm", "term"):
                vals = qs.get(qk)
                if vals and str(vals[0]).strip():
                    page_query = str(vals[0]).strip()
                    break
        except Exception:  # noqa: BLE001
            page_query = ""
        relevance_filtered = 0
        if page_query and deduped:
            rel_terms = query_terms(page_query)
            if rel_terms:
                scored: list[tuple[float, dict[str, Any]]] = []
                for c in deduped:
                    hay = f"{c.get('title') or ''} {str(c.get('snippet') or '')[:160]}"
                    scored.append((round(term_coverage(rel_terms, hay), 2), c))
                if any(score > 0 for score, _ in scored):
                    kept = [c for score, c in scored if score > 0]
                    relevance_filtered = len(deduped) - len(kept)
                    deduped = kept

        kw = str(keyword_filter).strip().lower() if keyword_filter else ""
        warnings: list[str] = []
        if kw:
            def _match(c: dict[str, Any]) -> bool:
                parts = [
                    c.get("title"), c.get("company"), c.get("location"), c.get("snippet"),
                    c.get("source_job_id"), c.get("requisition_id"), c.get("work_mode"),
                    " ".join(c.get("work_modes") or []), c.get("rotation_pattern"),
                    c.get("contract_type"), c.get("posted_at"), c.get("source"),
                    (c.get("salary") or {}).get("raw") if isinstance(c.get("salary"), dict) else None,
                ]
                return kw in " ".join(str(p) for p in parts if p).lower()

            filtered = [c for c in deduped if _match(c)]
            if not filtered:
                warnings.append(f"no job cards matched keyword_filter={keyword_filter!r}")
        else:
            filtered = list(deduped)
        if not deduped:
            warnings.append("no job cards found on the current page")
        if inaccessible:
            warnings.append(f"{len(inaccessible)} inaccessible frame(s) skipped; see inaccessible_frames")

        out: dict[str, Any] = {
            "ok": True,
            "url": main_url,
            "title": main_title,
            "total_unfiltered": len(deduped),
            "total": len(filtered),
            "returned": 0,
            "offset": offset,
            "limit": limit,
            "has_more": False,
            "next_offset": None,
            "truncated_by_budget": False,
            "page_limited_by_budget": False,
            "cards": [],
            "pagination": _pagination_out(pagination),
            "shadow_roots_visited": shadow_roots_visited,
            "inaccessible_frames": inaccessible,
            "warnings": warnings,
            "detail_hint": (
                "Cards are preliminary. Follow next_action: finish this card page "
                "(offset/next_offset) before the next site page; use browser_open on cards[].href."
            ),
            **({"query": page_query} if page_query else {}),
            **({"query_relevance_filtered": relevance_filtered} if relevance_filtered else {}),
        }
        window = filtered[offset: offset + limit]
        visible: list[dict[str, Any]] = []
        broke = False
        overflow = False
        for card in window:
            trial = visible + [card]
            out["cards"] = trial
            out["returned"] = len(trial)
            nxt = offset + len(trial) if offset + len(trial) < len(filtered) else None
            out["has_more"] = nxt is not None
            out["next_offset"] = nxt
            if _compact_json_bytes(out) <= EXTRACT_CARDS_MAX_BYTES:
                visible = trial
                continue
            if not visible:
                small = dict(card)
                small["title"] = _shorten(small.get("title"), 100) or ""
                small["snippet"] = _shorten(small.get("snippet"), 80) or ""
                if isinstance(small.get("salary"), dict):
                    small["salary"] = {
                        "raw": _shorten(small["salary"].get("raw"), 80),
                        "currency": small["salary"].get("currency"),
                        "period": small["salary"].get("period"),
                    }
                out["cards"] = [small]
                out["returned"] = 1
                nxt = offset + 1 if offset + 1 < len(filtered) else None
                out["has_more"] = nxt is not None
                out["next_offset"] = nxt
                if _compact_json_bytes(out) <= EXTRACT_CARDS_MAX_BYTES:
                    visible = [small]
                else:
                    minimal = {
                        "title": _shorten(small.get("title"), 80) or "",
                        "company": small.get("company"),
                        "location": small.get("location"),
                        "href": small.get("href"),
                        "snippet": _shorten(small.get("snippet"), 40) or "",
                        "posted_at": small.get("posted_at"),
                        "salary": small.get("salary"),
                        "source_job_id": small.get("source_job_id"),
                        "requisition_id": small.get("requisition_id"),
                        "work_mode": small.get("work_mode"),
                        "contract_type": small.get("contract_type"),
                        "source": small.get("source"),
                        "frame": small.get("frame", 0),
                    }
                    out["cards"] = [minimal]
                    out["returned"] = 1
                    if _compact_json_bytes(out) <= EXTRACT_CARDS_MAX_BYTES:
                        visible = [minimal]
                    else:
                        # Even a minimal card does not fit: drop optional
                        # diagnostics before giving an explicit, advancing error page.
                        for key in ("warnings", "inaccessible_frames", "detail_hint"):
                            out.pop(key, None)
                            if _compact_json_bytes(out) <= EXTRACT_CARDS_MAX_BYTES:
                                visible = [minimal]
                                break
                        if not visible:
                            overflow = True
                broke = True
            else:
                broke = True
            break
        if overflow:
            skipped_href = window[0].get("href") if window else None
            nxt = offset + 1 if offset + 1 < len(filtered) else None
            out["cards"] = []
            out["returned"] = 0
            out["has_more"] = nxt is not None
            out["next_offset"] = nxt
            out["truncated_by_budget"] = True
            out["page_limited_by_budget"] = True
            out["page_error"] = {
                "code": "page_budget_exceeded",
                "message": "Even a minimal card exceeds the page byte budget",
                "href": skipped_href,
                "next_action": (
                    "continue with next_offset/offset; parse the skipped card URL "
                    "manually or with a narrower keyword_filter"
                ),
            }
            out["skipped_card_hrefs"] = [skipped_href] if skipped_href else []
            return out
        if len(visible) < len(window):
            broke = True
        out["cards"] = visible
        out["returned"] = len(visible)
        nxt = offset + len(visible) if offset + len(visible) < len(filtered) else None
        if not visible and nxt == offset:
            nxt = None
        out["has_more"] = nxt is not None
        out["next_offset"] = nxt
        out["truncated_by_budget"] = bool(broke)
        out["page_limited_by_budget"] = bool(broke)
        pag_out = out.get("pagination") or {}
        if out["has_more"]:
            args = {"offset": nxt, "limit": limit}
            if keyword_filter:
                args["keyword_filter"] = keyword_filter
            out["next_action"] = {
                "tool": "browser_extract_cards",
                "arguments": args,
                "reason": "current card page still has more cards; read until has_more=false before moving to the next site page",
            }
        elif pag_out.get("found") and not pag_out.get("disabled"):
            if pag_out.get("next_url"):
                out["next_action"] = {
                    "tool": "browser_open",
                    "arguments": {"url": pag_out.get("next_url")},
                    "reason": "all cards on this page read; open the next site page and call browser_extract_cards",
                }
            elif pag_out.get("ref") is not None:
                out["next_action"] = {
                    "tool": "browser_click",
                    "arguments": {"ref": pag_out.get("ref")},
                    "reason": (
                        "all cards on this page read; click the next control (page/Show more) "
                        "and call browser_extract_cards"
                    ),
                    "then": {
                        "tool": "browser_extract_cards",
                        "arguments": {"offset": int(out.get("total") or 0), "limit": limit},
                    },
                }
            else:
                out["next_action"] = None
        else:
            out["next_action"] = None
        while _compact_json_bytes(out) > EXTRACT_CARDS_MAX_BYTES and out["warnings"]:
            out["warnings"] = out["warnings"][:-1]
        while _compact_json_bytes(out) > EXTRACT_CARDS_MAX_BYTES and out["inaccessible_frames"]:
            out["inaccessible_frames"] = out["inaccessible_frames"][:-1]
        if _compact_json_bytes(out) > EXTRACT_CARDS_MAX_BYTES:
            for key in ("detail_hint", "next_action", "warnings", "inaccessible_frames"):
                out.pop(key, None)
                if _compact_json_bytes(out) <= EXTRACT_CARDS_MAX_BYTES:
                    break
        return out

    async def _snap_modal(self, filter_text: str | None = None) -> dict:
        """Elements of the VISIBLE [role=dialog] only (Reed apply wizard,
        confirmation dialogs). Hidden templates (display:none 'Session
        expired' etc.) are filtered out by visibility checks."""
        page = self._active()
        data: dict = {"url": page.url, "title": "", "elements": [], "modal_question": ""}
        ref_map: dict[int, Any] = {}
        for frame in self._page_frames(page):
            try:
                fdata = await frame.evaluate(_MODAL_TAGGER_JS, self._next_ref)
            except Exception:  # noqa: BLE001
                continue
            nr = fdata.get("next_ref")
            if isinstance(nr, int) and nr > self._next_ref:
                self._next_ref = nr
            els = fdata.get("elements") or []
            if not els:
                continue
            for el in els:
                n = el.get("n")
                if isinstance(n, int):
                    ref_map[n] = frame
            data["elements"].extend(els)
            data["modal_question"] = fdata.get("modal_question") or data["modal_question"]
            data["url"] = fdata.get("url") or data["url"]
            data["title"] = fdata.get("title") or data["title"]
            if data["elements"]:
                break
        self._ref_frames = ref_map
        elements = data["elements"]
        if filter_text:
            low = filter_text.lower()
            elements = [e for e in elements
                        if low in (e.get("name") or "").lower()
                        or low in (e.get("value") or "").lower()]
        data["elements"] = elements[:60]
        if not elements:
            data["note"] = ("no visible modal — if a wizard was expected, "
                            "click Apply / reopen it first")
        pb = portal_playbook(data.get("url"))
        if pb:
            data["portal_playbook"] = pb
        return compact_payload(data)

    async def set(self, ref: int | str, value: str | list[str] | bool,
                  include_snapshot: bool = True) -> dict:
        """One mental model: set element #n to one value, whatever it is.
        input/textarea → fill; select → select_option (list or 'value');
        checkbox/radio → check('true'/true) or uncheck."""
        action_sig = f"set:{ref}:{json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)}"
        guard = self._loop_guard(action_sig)
        if guard:
            return guard
        page = self._active()
        pacing = await self._pacing.before_action(page.url, "set")
        if pacing.get("blocked"):
            return self._challenge_blocked_payload("set", page.url, pacing)
        before = await self._quick_state()
        tag = ""
        if isinstance(ref, int):
            el = await self._locate(ref)
            tag = (await el.evaluate("e => e.tagName.toLowerCase()")) or ""
            typ = (await el.get_attribute("type") or "").lower()
        else:
            el = page.locator(ref).first
            tag = ref.strip("<> ").split()[0].lower() if "<" in ref else ""
            typ = (await el.get_attribute("type") or "") if tag else ""
            if not tag:
                try:
                    tag = (await el.evaluate("e => e.tagName.toLowerCase()")) or ""
                except Exception:  # noqa: BLE001
                    tag = ""
            typ = typ.lower()
        if tag == "select":
            await el.select_option(value if isinstance(value, list) else [str(value)])
        elif tag == "input" and typ in ("checkbox", "radio"):
            truthy = value in (True, "true", "True", "1", "yes", True)
            if typ == "radio" and isinstance(value, str):
                try:
                    own = (await el.get_attribute("value") or "").strip()
                    if own and value.strip().lower() == own.lower():
                        truthy = True
                except Exception:  # noqa: BLE001
                    pass
            await (el.check() if truthy else el.uncheck())
        else:
            is_combobox = False
            try:
                is_combobox = bool(await el.evaluate(
                    "e => (e.getAttribute('role') || '').toLowerCase() === 'combobox' "
                    "|| (e.getAttribute('aria-haspopup') || '').toLowerCase() === 'listbox'"
                ))
            except Exception:  # noqa: BLE001
                is_combobox = False
            if is_combobox:
                chosen = await el.evaluate(
                    """(el, val) => {
                        const want = String(val == null ? '' : val).trim().toLowerCase();
                        const norm = s => String(s == null ? '' : s).replace(/\\s+/g, ' ').trim().toLowerCase();
                        let scope = el.getRootNode ? el.getRootNode() : document;
                        const ids = (el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || '')
                          .split(/\\s+/).filter(Boolean);
                        let list = null;
                        for (const id of ids) {
                          list = (scope.getElementById && scope.getElementById(id))
                            || (document.getElementById && document.getElementById(id));
                          if (list) break;
                        }
                        if (!list) {
                          let n = el.nextElementSibling;
                          while (n && !list) {
                            if (n.getAttribute('role') === 'listbox'
                                || (n.querySelector && n.querySelector('[role="option"], option'))) {
                              list = n; break;
                            }
                            n = n.nextElementSibling;
                          }
                        }
                        if (!list && el.parentElement) {
                          list = el.parentElement.querySelector('[role="listbox"]');
                        }
                        if (!list) return null;
                        const opts = Array.from(list.querySelectorAll('[role="option"], option'));
                        const pick = opts.find(o => {
                          const vals = [
                            o.getAttribute('data-value'), o.getAttribute('value'),
                            o.getAttribute('aria-label'), o.textContent,
                          ].map(norm);
                          return vals.includes(want);
                        });
                        if (!pick) return null;
                        try { pick.scrollIntoView({block: 'nearest'}); } catch (e) {}
                        pick.click();
                        const v = pick.getAttribute('data-value') || pick.getAttribute('value')
                          || String(pick.textContent || '').trim();
                        try {
                          el.dispatchEvent(new Event('input', {bubbles: true}));
                          el.dispatchEvent(new Event('change', {bubbles: true}));
                        } catch (e) {}
                        return {value: v, label: String(pick.textContent || '').trim()};
                    }""",
                    str(value),
                )
                if chosen is None:
                    raise BrowserError(
                        f"combobox #{ref} has no option matching {value!r}; inspect options via browser_inspect_form and pass a valid value"
                    )
                # Custom combobox value is part of the response evidence.
                value = chosen.get("label") or chosen.get("value") or str(value)
            else:
                await el.fill(str(value))
        snap = await self._snap(text_chars=800 if include_snapshot else 0)
        snap = self._annotate_state(snap, before, await self._quick_state(), action_sig)
        field = {"ref": ref, "tag": tag or None, "type": typ or None}
        if typ == "password":
            field["value_redacted"] = True
        else:
            raw_value = value if isinstance(value, (str, bool)) else json.dumps(value, ensure_ascii=False)
            field["value"] = _shorten(str(raw_value), 80)
        snap["action"] = {
            "type": "set",
            "field": field,
            "outcome": "set",
            "state_changed": snap.get("state_changed"),
        }
        self._attach_pacing(snap, pacing)
        self._attach_snap_challenge(snap, page.url)
        summary = await self._page_summary()
        return await self._compact_action_response(
            "set", snap, include_snapshot=include_snapshot, summary=summary,
        )

    async def form(self) -> dict:
        page = self._active()
        return await page.evaluate(_FORM_JS)

    async def _locate(self, ref: int | str):
        page = self._active()
        if isinstance(ref, int):
            mapped = self._ref_frames.get(ref)
            frames = []
            if mapped is not None and not mapped.is_detached():
                frames.append(mapped)
            for frame in self._page_frames(page):
                if frame not in frames:
                    frames.append(frame)
            for frame in frames:
                try:
                    el = frame.locator(f'[data-wr-n="{ref}"]')
                    if await el.count() > 0:
                        return el.first
                except Exception:  # noqa: BLE001
                    continue
            available = await self._describe_file_inputs()
            raise BrowserError(
                f"element #{ref} not found — the page/DOM changed or a popup/tab/iframe "
                "navigated; take a fresh snapshot (browser_snapshot or the fresh snapshot "
                "returned by the last action) and use its new ref. "
                + (f"File inputs available: {available}" if available else "")
            )
        return page.locator(ref).first

    async def _describe_file_inputs(self) -> list[dict]:
        page = self._active()
        out: list[dict] = []
        for frame in self._page_frames(page):
            try:
                loc = frame.locator('input[type="file"]')
                count = await loc.count()
                for i in range(min(count, 6)):
                    el = loc.nth(i)
                    info = await el.evaluate(
                        "e => ({ref: e.getAttribute('data-wr-n'), id: e.id || null, "
                        "name: e.name || null, hidden: e.offsetParent === null, "
                        "accept: e.accept || null})"
                    )
                    info["frame_url"] = frame.url
                    out.append(info)
            except Exception:  # noqa: BLE001
                continue
        return out

    async def click(self, ref: int | str, timeout_ms: int | None = None,
                    include_snapshot: bool = True) -> dict:
        import time as _time

        action_sig = f"click:{ref}"
        guard = self._loop_guard(action_sig)
        if guard:
            return guard
        page = self._active()
        pacing = await self._pacing.before_action(page.url, "click")
        if pacing.get("blocked"):
            return self._challenge_blocked_payload("click", page.url, pacing)
        before = await self._quick_state()
        el = await self._locate(ref)
        target_info: dict[str, Any] = {}
        try:
            target_info = await el.evaluate(
                "e => ({tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || '').toLowerCase(), "
                "text: String(e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120), "
                "aria: String(e.getAttribute('aria-label') || '').trim().slice(0, 120), "
                "value: String(e.value || '').trim().slice(0, 80), "
                "href: (e.getAttribute('href') || '').trim().slice(0, 500)})"
            )
        except Exception:  # noqa: BLE001
            target_info = {}
        before_url = self._active().url
        target_url = None
        if target_info.get("tag") == "a" and target_info.get("href"):
            try:
                target_url = urljoin(before_url, str(target_info.get("href")))
                target_url = resolve_totaljobs_search_url(target_url)
            except Exception:  # noqa: BLE001
                target_url = None
        before_confirmation = await self._detect_confirmation()
        before_confirmation_key = (
            json.dumps(before_confirmation, sort_keys=True, default=str)
            if before_confirmation.get("confirmed") else ""
        )
        self._last_click = _time.monotonic()
        old_page = self._page

        async def _retry_paced_target() -> tuple[int, dict[str, Any] | None]:
            # Recover on the SAME tab/session with at most max_network_retries
            # bounded direct navigations to the link's canonical href (never
            # reopen a burst or bypass a challenge). A stale ak_bmsc cookie is
            # cleared before the retry; login/auth cookies are preserved.
            retries_allowed = max(0, int(self._pacing.max_network_retries))
            if retries_allowed <= 0:
                raise BrowserError(
                    "Transient navigation failure on paced source after 1 attempt(s): "
                    "automatic network retries are exhausted; record source "
                    "status='error' (not blocked/challenge) and continue with the "
                    "direct/original-source fallback."
                )
            attempts = 0
            while attempts < retries_allowed:
                attempts += 1
                cleared_domains = await self._clear_stale_akamai_cookie(target_url)
                retry_pre = await self._pacing.before_navigation(target_url)
                if retry_pre.get("blocked"):
                    return attempts, self._challenge_blocked_payload(
                        "click", target_url, retry_pre,
                    )
                self._pacing._record(
                    "navigation_retry",
                    source=self._pacing.source_key(target_url),
                    attempt=attempts,
                    error="retrying after transient click/navigation error",
                    url=target_url,
                    stale_cookie_cleared=bool(cleared_domains),
                )
                try:
                    await page.goto(target_url, wait_until="domcontentloaded")
                    if str(page.url or "").startswith("chrome-error://"):
                        raise BrowserError(
                            "Page landed on chrome-error:// (net::ERR_HTTP2_PROTOCOL_ERROR/network error)"
                        )
                    return attempts, None
                except Exception as exc2:  # noqa: BLE001
                    transient = (
                        is_transient_navigation_error(exc2)
                        or "chrome-error" in str(exc2).lower()
                    )
                    if not transient:
                        raise
                    if attempts >= retries_allowed:
                        raise BrowserError(
                            f"Transient navigation failure on paced source after "
                            f"{attempts + 1} attempt(s): {type(exc2).__name__}: "
                            f"{str(exc2)[:260]}. Automatic network retries are exhausted; "
                            "record source status='error' (not blocked/challenge) and "
                            "continue with the direct/original-source fallback."
                        ) from exc2
            raise BrowserError(
                "Transient navigation failure on paced source: automatic network "
                "retries are exhausted; record source status='error' (not "
                "blocked/challenge) and continue with the direct/original-source fallback."
            )

        try:
            await el.click(timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            if not (
                target_url
                and self._pacing.is_paced_host(before_url)
                and is_transient_navigation_error(exc)
            ):
                raise
            # A paced link click can hit the same intermittent HTTP/2 protocol
            # failure as page.goto.
            net_retries, blocked_payload = await _retry_paced_target()
            if blocked_payload is not None:
                return blocked_payload
            pacing = {**pacing, "network_retries": net_retries}
        if self._page is not None and self._page is not old_page:
            try:
                await self._page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:  # noqa: BLE001
                pass
        await self._settle()
        active = self._active()
        if str(active.url or "").startswith("chrome-error://"):
            # Chromium reports a failed main-frame navigation as a chrome-error://
            # interstitial without throwing from element.click(). Treat it as the
            # same bounded transient navigation failure, retry canonical href once
            # on this tab, then report an explicit error instead of empty cards.
            if target_url and self._pacing.is_paced_host(before_url):
                net_retries, blocked_payload = await _retry_paced_target()
                if blocked_payload is not None:
                    return blocked_payload
                pacing = {**pacing, "network_retries": net_retries}
                await self._settle()
                active = self._active()
            if str(active.url or "").startswith("chrome-error://"):
                raise BrowserError(
                    "Transient navigation failure on paced source: click landed on "
                    "chrome-error:// (net::ERR_HTTP2_PROTOCOL_ERROR/network error). "
                    "Automatic network retries are exhausted; record source status='error' "
                    "(not blocked/challenge) and continue with the direct/original-source fallback."
                )
        after_state = await self._quick_state()
        # A short bounded poll catches delayed validation/state changes without
        # turning a no-op click into a fixed multi-second wait.
        if after_state == before and active.url == before_url and self._page is old_page:
            deadline = asyncio.get_running_loop().time() + 0.75
            while asyncio.get_running_loop().time() < deadline:
                await active.wait_for_timeout(75)
                after_state = await self._quick_state()
                active = self._active()
                if after_state != before or active.url != before_url or self._page is not old_page:
                    break
        snap = await self._snap(text_chars=800 if include_snapshot else 400)
        snap = self._annotate_state(snap, before, after_state, action_sig)
        if active.url != before_url:
            nav_info = self._pacing.note_navigation(active.url, via="click")
            if nav_info:
                pacing = {**pacing, "click_navigation": nav_info}
        self._attach_pacing(snap, pacing)
        self._attach_snap_challenge(snap, active.url)
        summary = await self._page_summary()
        is_submission = _looks_like_submission(target_info)
        submission: dict[str, Any] | None = None
        if is_submission:
            after_confirmation = await self._detect_confirmation()
            after_key = (
                json.dumps(after_confirmation, sort_keys=True, default=str)
                if after_confirmation.get("confirmed") else ""
            )
            if after_confirmation.get("confirmed") and after_key != before_confirmation_key:
                submission = {
                    "status": "confirmed",
                    "confirmed": True,
                    "confirmation_text": after_confirmation.get("confirmation_text"),
                    "reference": after_confirmation.get("reference"),
                    "url": after_confirmation.get("url") or snap.get("url"),
                    "title": after_confirmation.get("title") or snap.get("title"),
                    "evidence_kind": "confirmation_text",
                }
            elif summary.get("validation_errors"):
                submission = {
                    "status": "blocked_validation",
                    "confirmed": False,
                    "validation_errors": summary["validation_errors"][:5],
                    "reason": "validation errors are visible; submission not confirmed",
                }
            elif snap.get("state_changed") or active.url != before_url:
                submission = {
                    "status": "ambiguous",
                    "confirmed": False,
                    "reason": (
                        "page changed after click but no explicit confirmation text or "
                        "reference was found; do not record as submitted"
                    ),
                    "url": snap.get("url"),
                }
            else:
                submission = {
                    "status": "unknown",
                    "confirmed": False,
                    "reason": (
                        "click produced no observable page change or confirmation evidence; "
                        "submission not confirmed"
                    ),
                    "url": snap.get("url"),
                }
        snap["action"] = {
            "type": "click",
            "ref": ref,
            "target": target_info or None,
            "is_submission_click": is_submission,
            "url_changed": active.url != before_url,
            "submission": submission,
        }
        return await self._compact_action_response(
            "click", snap, include_snapshot=include_snapshot, summary=summary,
        )

    async def fill(self, ref: int | str, value: str, snapshot_after: bool = True) -> dict:
        action_sig = f"fill:{ref}:{value}" if snapshot_after else None
        guard = self._loop_guard(action_sig) if action_sig else None
        if guard:
            return guard
        before = await self._quick_state() if snapshot_after else None
        el = await self._locate(ref)
        await el.fill(value)
        if not snapshot_after:
            return {"ok": True, "filled": ref}
        snap = await self._snap()
        return self._annotate_state(snap, before, await self._quick_state(), action_sig)

    async def type_text(self, ref: int | str, text: str, submit: bool = False) -> dict:
        action_sig = f"type:{ref}:{text}:{submit}"
        guard = self._loop_guard(action_sig)
        if guard:
            return guard
        page = self._active()
        pacing = await self._pacing.before_action(page.url, "type")
        if pacing.get("blocked"):
            return self._challenge_blocked_payload("type", page.url, pacing)
        before = await self._quick_state()
        el = await self._locate(ref)
        await el.click()
        await el.type(text, delay=25)
        if submit:
            await el.press("Enter")
        await self._settle()
        snap = await self._snap()
        snap = self._annotate_state(snap, before, await self._quick_state(), action_sig)
        self._attach_pacing(snap, pacing)
        self._attach_snap_challenge(snap, page.url)
        return snap

    async def select(self, ref: int | str, values: list[str]) -> dict:
        action_sig = f"select:{ref}:{values}"
        guard = self._loop_guard(action_sig)
        if guard:
            return guard
        before = await self._quick_state()
        el = await self._locate(ref)
        await el.select_option(values)
        snap = await self._snap()
        return self._annotate_state(snap, before, await self._quick_state(), action_sig)

    async def check(self, ref: int | str, state: bool = True) -> dict:
        action_sig = f"check:{ref}:{state}"
        guard = self._loop_guard(action_sig)
        if guard:
            return guard
        before = await self._quick_state()
        el = await self._locate(ref)
        await (el.check() if state else el.uncheck())
        snap = await self._snap()
        return self._annotate_state(snap, before, await self._quick_state(), action_sig)

    async def fill_many(self, assignments: list[dict[str, Any]]) -> dict[str, Any]:
        """Fill several independent fields in one call and verify their values.

        Each item: {n, value, field?, label?}. Skips file inputs and ask_user
        entries; exceptions are reported per field without aborting others.
        Dynamic/dependent controls are left to the agent after the returned
        verification snapshot. Does not submit the form.
        """
        results: list[dict[str, Any]] = []
        filled = skipped = failed = 0
        for item in assignments:
            ref = item.get("n")
            value = item.get("value")
            meta = {"n": ref, "field": item.get("field"), "label": item.get("label")}
            if ref is None or value is None:
                skipped += 1
                results.append({**meta, "status": "skipped", "reason": "no value/ref"})
                continue
            try:
                el = await self._locate(ref)
                tag = (await el.evaluate("e => e.tagName.toLowerCase()")) or ""
                typ = (await el.get_attribute("type") or "").lower()
                if tag == "input" and typ == "file":
                    skipped += 1
                    results.append({**meta, "status": "skipped", "reason": "file input (use browser_upload)"})
                    continue
                if await el.is_disabled():
                    skipped += 1
                    results.append({**meta, "status": "skipped", "reason": "disabled"})
                    continue
                if tag == "select":
                    vals = value if isinstance(value, list) else [str(value)]
                    selected = await el.select_option(vals)
                    actual = await el.evaluate("e => Array.from(e.selectedOptions || []).map(o => o.value)")
                    ok = bool(selected is not None and (actual or selected))
                    results.append({**meta, "status": "filled" if ok else "unverified", "value": actual[:3]})
                elif tag == "input" and typ in ("checkbox", "radio"):
                    truthy = value in (True, "true", "True", "1", "yes", "Yes")
                    if typ == "radio":
                        if truthy:
                            await el.check()
                        else:
                            await el.uncheck()
                    else:
                        await (el.check() if truthy else el.uncheck())
                    checked = await el.is_checked()
                    ok = bool(checked) if truthy else not bool(checked)
                    results.append({**meta, "status": "filled" if ok else "unverified", "value": checked})
                else:
                    text_val = str(value)
                    await el.fill(text_val)
                    actual = await el.input_value()
                    ok = actual == text_val
                    results.append({**meta, "status": "filled" if ok else "unverified", "value": actual[:80]})
                if ok:
                    filled += 1
                else:
                    failed += 1
            except Exception as exc:  # noqa: BLE001 - per-field diagnostics
                failed += 1
                results.append({**meta, "status": "failed", "error": str(exc)[:180]})
        form_after = await self.form()
        current = {f.get("n"): f for f in (form_after.get("fields") or [])}
        verified = 0
        for r in results:
            if r.get("status") != "filled":
                continue
            f = current.get(r.get("n"))
            if not f:
                r["status"] = "unverified"
                continue
            want = str(next((a.get("value") for a in assignments if a.get("n") == r.get("n")), ""))
            got = str(f.get("value") or "")
            if got == want or (got and want.lower() in got.lower()):
                verified += 1
                r["verified"] = True
            else:
                r["verified"] = False
                r["after"] = got[:80]
        self._state_sig = await self._quick_state()
        return {
            "filled": filled,
            "verified": verified,
            "skipped": skipped,
            "failed": failed,
            "results": results,
            "url": form_after.get("url"),
            "submit_buttons": form_after.get("submit_buttons") or [],
            "fields_after": [
                {"n": f.get("n"), "label": f.get("label"), "type": f.get("type"),
                 "required": bool(f.get("required")), "value": f.get("value")}
                for f in (form_after.get("fields") or [])
            ],
        }

    def _validate_upload_file(self, file_path: str) -> tuple[Path, dict]:
        """Validate ONE concrete allowed local file (never a directory)."""
        import hashlib

        p = Path(file_path).expanduser()
        if not p.exists():
            raise BrowserError(f"file not found: {file_path}")
        if not p.is_file():
            raise BrowserError(
                f"refusing to upload non-regular path (directory/accepted: {file_path}); "
                "specify ONE concrete CV/cover-letter file, not a folder"
            )
        ext = p.suffix.lower()
        allowed = {".docx", ".pdf", ".doc", ".txt", ".rtf", ".odt"}
        if ext not in allowed:
            raise BrowserError(
                f"unsupported upload file type '{ext or '(no extension)'}' for {p.name}; "
                f"allowed: {', '.join(sorted(allowed))}"
            )
        size = p.stat().st_size
        if size <= 0:
            raise BrowserError(f"refusing empty file: {p.name}")
        if size > 25 * 1024 * 1024:
            raise BrowserError(f"file too large ({size} bytes > 25MB): {p.name}")
        roots: list[Path] = []
        for base in (self.settings.cv_dir, self.settings.data_dir):
            try:
                roots.append(Path(base).resolve())
            except Exception:  # noqa: BLE001
                continue
        try:
            resolved = p.resolve()
        except Exception as exc:  # noqa: BLE001
            raise BrowserError(f"cannot resolve file path {file_path}: {exc}") from None
        if roots and not any(resolved == r or r in resolved.parents for r in roots):
            raise BrowserError(
                f"file {p.name} is outside the allowed local directories "
                f"({', '.join(str(r) for r in roots)}); keep documents in the profile CV/data folder and retry"
            )
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        return p, {"filename": p.name, "size": size, "sha256": digest}

    async def _file_states(self) -> list[dict]:
        page = self._active()
        states: list[dict] = []
        for frame in self._page_frames(page):
            try:
                items = await frame.evaluate(
                    """() => Array.from(document.querySelectorAll('input[type=file]')).map(e => ({
                        ref: e.getAttribute('data-wr-n'),
                        id: e.id || null, name: e.name || null,
                        accept: e.accept || null,
                        files: Array.from(e.files || []).map(f => ({name: f.name, size: f.size}))
                    }))"""
                )
                for item in items or []:
                    item["frame_url"] = frame.url
                    states.append(item)
            except Exception:  # noqa: BLE001
                continue
        return states

    async def _upload_page_state(self, page) -> dict:
        snippets: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for frame in self._page_frames(page):
            try:
                data = await frame.evaluate(_UPLOAD_STATE_JS)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            for sn in data.get("snippets") or []:
                if not isinstance(sn, dict) or not sn.get("text"):
                    continue
                key = (frame.url, str(sn["text"]).strip().lower())
                if key in seen:
                    continue
                seen.add(key)
                item = dict(sn)
                item["frame_url"] = frame.url
                snippets.append(item)
        return {"snippets": snippets, "text": " ".join(s["text"] for s in snippets)}

    @staticmethod
    def _upload_match_documents(text: str, target: str) -> tuple[bool, list[str], list[str]]:
        import re
        from pathlib import PurePath

        raw = str(text or "")
        names = re.findall(
            r"[A-Za-z0-9\u0400-\u04FF][\w\u0400-\u04FF .()_-]{0,120}\.(?:docx|pdf|txt|doc|rtf|odt)",
            raw, re.I,
        )
        target_name = PurePath(target).name.lower()
        target_stem = PurePath(target).stem.lower()
        target_ext = PurePath(target).suffix.lower()
        matched: list[str] = []
        foreign: list[str] = []
        allowed = {".docx", ".pdf"}
        for cand in names:
            base = cand.strip(" .,;:")
            low = base.lower()
            stem = PurePath(base).stem.lower()
            ext = PurePath(base).suffix.lower()
            ok = (
                low == target_name
                or (ext in allowed and target_ext in allowed and stem == target_stem)
                or (
                    ext in allowed and target_ext in allowed and len(stem) >= 18
                    and (stem == target_stem or target_stem.startswith(stem) or stem.startswith(target_stem))
                    and len(set(stem)) > 3
                )
            )
            if ok:
                if base not in matched:
                    matched.append(base)
            elif base not in foreign:
                foreign.append(base)
        if matched:
            return True, matched, foreign
        if foreign:
            return False, matched, foreign
        direct = bool(
            target_name and target_name in raw.lower()
        ) or bool(
            len(target_stem) >= 8 and re.search(
                r"(?<![a-z0-9])" + re.escape(target_stem) + r"(?![a-z0-9])", raw.lower()
            )
        )
        return direct, matched, foreign

    async def upload(self, ref: int | str, file_path: str,
                     include_snapshot: bool = True) -> dict:
        """Attach ONE allowed file and verify the actual outcome (Stage 2 card 04).

        Success is confirmed only when the exact file remains in the input OR a
        NEW/changed preview after this upload shows the target CV (DOCX->PDF
        equivalent allowed, truncated preview allowed). Old previews, foreign
        CVs and extension-only names do not confirm. Processing/timeout returns
        status='pending'/'unknown' (never confirmed, no blind retry); explicit
        rejection returns status='rejected'. A confirmed/pending attempt for the
        same page+file is not uploaded again."""
        page = self._active()
        p, meta = self._validate_upload_file(file_path)
        key = (page.url.split("#")[0], meta["sha256"])
        cached = self._confirmed_uploads.get(key)
        if cached:
            snap = await self._snap(text_chars=800 if include_snapshot else 0)
            res = dict(cached["result"])
            res["duplicate_prevented"] = True
            snap["upload"] = res
            snap["action"] = {
                "type": "upload",
                "ref": ref,
                "outcome": "duplicate_prevented",
                "status": res.get("status"),
                "confirmed": bool(res.get("confirmed")),
            }
            summary = await self._page_summary()
            return await self._compact_action_response(
                "upload", snap, include_snapshot=include_snapshot, summary=summary,
            )

        pacing = await self._pacing.before_action(page.url, "upload")
        if pacing.get("blocked"):
            return self._challenge_blocked_payload("upload", page.url, pacing)
        before = await self._upload_page_state(page)
        baseline_texts = {str(s["text"]).strip().lower() for s in before["snippets"]}
        el = await self._locate(ref)
        if isinstance(ref, int):
            target_frame = self._ref_frames.get(ref)
        else:
            target_frame = None
        if target_frame is None or target_frame.is_detached():
            target_frame = page.main_frame
        is_file_input = False
        try:
            is_file_input = await el.evaluate(
                "e => e.tagName === 'INPUT' && (e.type === 'file')"
            )
        except Exception:  # noqa: BLE001
            is_file_input = False

        method = None
        if is_file_input:
            await el.set_input_files(str(p))
            method = "set_input_files"
        else:
            chooser_error = None
            try:
                async with page.expect_file_chooser(timeout=5000) as fc_info:
                    await el.click()
                chooser = await fc_info.value
                await chooser.set_files(str(p))
                method = "file_chooser"
            except Exception as exc:  # noqa: BLE001
                chooser_error = exc
            if method is None:
                states = await self._file_states()
                if len(states) != 1:
                    raise BrowserError(
                        f"could not open a file chooser for element #{ref} "
                        f"({type(chooser_error).__name__ if chooser_error else 'no chooser'}); "
                        f"file inputs available: {states or 'none'}. Take a fresh snapshot and target "
                        "the exact input[type=file]; if the portal needs a native/manual dialog, stop and ask the user."
                    )
                for frame in self._page_frames(page):
                    try:
                        loc = frame.locator('input[type="file"]')
                        if await loc.count() == 1:
                            await loc.first.set_input_files(str(p))
                            target_frame = frame
                            method = "single_file_input_fallback"
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if method is None:
                    raise BrowserError(
                        "file input disappeared before upload could be attached; take a fresh snapshot and retry"
                    )

        await self._settle()
        # Give page change handlers a brief tick to clear the input or start converting.
        try:
            await page.wait_for_timeout(120)
        except Exception:  # noqa: BLE001
            pass

        import re as _re

        processing_re = _re.compile(
            r"\b(processing|converting|uploading|please wait|in progress|validating|scanning|analysing|analyzing|preparing)\b",
            _re.I,
        )
        error_re = _re.compile(
            r"\b(error|failed|failure|invalid|unsupported|rejected|not accepted|could not|unable to|too large|wrong file|please upload a valid)\b",
            _re.I,
        )

        async def _evaluate_once() -> tuple[str, dict]:
            states = await self._file_states()
            matched = [
                s for s in states
                if any(
                    str(f.get("name")) == p.name and int(f.get("size") or 0) == meta["size"]
                    for f in (s.get("files") or [])
                )
            ]
            if matched:
                return "confirmed", {
                    "evidence": "input_file_intact",
                    "document_filename": p.name,
                    "input_files": matched[0].get("files") or [],
                    "input_ref": matched[0].get("ref"),
                    "input_id": matched[0].get("id"),
                    "frame_url": matched[0].get("frame_url"),
                    "processing_state": "done",
                }
            state = await self._upload_page_state(page)
            changed = [
                s for s in state["snippets"]
                if str(s["text"]).strip().lower() not in baseline_texts
            ]
            changed_text = " ".join(str(s["text"]) for s in changed)
            proc = bool(processing_re.search(changed_text))
            err_snip = next((s for s in changed if error_re.search(str(s["text"]))), None)
            match_ok, matched_names, foreign = self._upload_match_documents(changed_text, p.name)
            if err_snip and not proc:
                return "rejected", {
                    "evidence": "explicit_error",
                    "error": changed_text[:300],
                    "processing_state": "failed",
                }
            if foreign and not matched_names and not proc:
                return "rejected", {
                    "evidence": "foreign_document",
                    "error": ("preview shows a different document: " + ", ".join(foreign[:3]))[:300],
                    "document_filename": foreign[0][:120],
                    "processing_state": "failed",
                }
            if match_ok and not proc and not err_snip:
                return "confirmed", {
                    "evidence": "converted_preview",
                    "document_filename": (matched_names[0] if matched_names else p.name)[:160],
                    "preview_text": changed_text[:300],
                    "processing_state": "done",
                    "input_files": [],
                }
            if proc:
                return "processing", {
                    "processing_state": "processing",
                    "evidence": "processing_state",
                    "preview_text": changed_text[:300],
                }
            if match_ok or foreign:
                return "processing", {
                    "processing_state": "processing",
                    "evidence": "preview_update",
                    "preview_text": changed_text[:300],
                }
            return "unknown", {
                "processing_state": "unknown",
                "evidence": "no_new_evidence",
                "preview_text": changed_text[:300],
            }

        deadline = asyncio.get_running_loop().time() + float(UPLOAD_SETTLE_TIMEOUT_S)
        saw_processing = False
        outcome = "unknown"
        detail: dict = {}
        while True:
            outcome, detail = await _evaluate_once()
            if outcome == "processing":
                saw_processing = True
            if outcome in ("confirmed", "rejected"):
                break
            if asyncio.get_running_loop().time() >= deadline:
                break
            try:
                await page.wait_for_timeout(UPLOAD_POLL_MS)
            except Exception:  # noqa: BLE001
                break

        confirmed = outcome == "confirmed"
        if outcome == "rejected":
            status = "rejected"
            message = f"Upload rejected for '{p.name}': {detail.get('error') or 'portal refused upload'}; do not retry blindly."
            processing_state = "failed"
        elif confirmed:
            status = "confirmed"
            processing_state = "done"
            message = (
                f"File '{p.name}' attached and verified ({detail.get('evidence')}"
                + (f", document={detail.get('document_filename')}" if detail.get("document_filename") else "")
                + "); do not upload it again."
            )
        elif saw_processing or detail.get("processing_state") == "processing":
            status = "pending"
            processing_state = "processing"
            message = (
                f"Upload for '{p.name}' is still processing/not confirmed after "
                f"{UPLOAD_SETTLE_TIMEOUT_S:.1f}s; do not re-upload — wait and check a fresh snapshot."
            )
        else:
            status = "unknown"
            processing_state = "unknown"
            message = (
                f"Upload for '{p.name}' not confirmed: no new/changed preview evidence; "
                "old preview or extension alone is not proof. Do not re-upload blindly; inspect a fresh snapshot."
            )
        upload_result = {
            "ok": confirmed,
            "confirmed": confirmed,
            "status": status,
            "method": method,
            "filename": p.name,
            "size": meta["size"],
            "sha256": meta["sha256"],
            "processing_state": processing_state,
            "message": message,
            "retryable": False,
        }
        upload_result.update(detail)
        upload_result["ok"] = confirmed
        upload_result["confirmed"] = confirmed
        upload_result["status"] = status
        upload_result["processing_state"] = processing_state
        self._confirmed_uploads[key] = {"result": dict(upload_result)}
        snap = await self._snap(text_chars=800 if include_snapshot else 0)
        snap["upload"] = upload_result
        snap["action"] = {
            "type": "upload",
            "ref": ref,
            "outcome": status,
            "status": status,
            "confirmed": confirmed,
        }
        self._attach_pacing(snap, pacing)
        self._attach_snap_challenge(snap, page.url)
        summary = await self._page_summary()
        return await self._compact_action_response(
            "upload", snap, include_snapshot=include_snapshot, summary=summary,
        )

    async def press(self, key: str) -> dict:
        page = self._active()
        pacing = await self._pacing.before_action(page.url, "press")
        if pacing.get("blocked"):
            return self._challenge_blocked_payload("press", page.url, pacing)
        before_url = page.url
        await page.keyboard.press(key)
        await self._settle()
        active = self._active()
        snap = await self._snap()
        if active.url != before_url:
            self._pacing.note_navigation(active.url, via="press")
        self._attach_pacing(snap, pacing)
        self._attach_snap_challenge(snap, active.url)
        return snap

    async def _wait_text(self, needle: str, *, gone: bool = False, timeout_ms: int = 10000) -> None:
        page = self._active()
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000.0
        while True:
            found = False
            for frame in self._page_frames(page):
                try:
                    found = bool(await frame.evaluate(
                        "(t) => !!((document.body && document.body.innerText) || '').includes(t)",
                        needle,
                    ))
                    if found:
                        break
                except Exception:  # noqa: BLE001
                    continue
            if found != gone:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise BrowserError(
                    f"timed out after {timeout_ms}ms waiting for text "
                    f"{needle!r} to {'disappear' if gone else 'appear'}"
                )
            await asyncio.sleep(0.08)

    async def wait(self, seconds: float | None = None, text: str | None = None,
                   text_gone: str | None = None, selector: str | None = None,
                   url_contains: str | None = None, state: str = "visible",
                   timeout_ms: int = 10000) -> dict:
        """Targeted state wait (text/selector/url) -> fresh snapshot.

        Prefer state waits (text/selector/url_contains) over fixed seconds.
        `seconds` remains only for short legacy pacing when no state is observable."""
        page = self._active()
        timeout_ms = max(500, min(int(timeout_ms), 30000))
        if selector:
            await page.wait_for_selector(selector, state=state, timeout=timeout_ms)
        if url_contains:
            await page.wait_for_url(f"**/*{url_contains}*", timeout=timeout_ms)
        if text:
            await self._wait_text(text, gone=False, timeout_ms=timeout_ms)
        if text_gone:
            await self._wait_text(text_gone, gone=True, timeout_ms=timeout_ms)
        if seconds:
            await page.wait_for_timeout(int(seconds * 1000))
        snap = await self._snap(text_chars=400)
        self._attach_snap_challenge(snap, snap.get("url"))
        after = await self._quick_state()
        self._state_sig = after
        return snap

    async def screenshot(self, name: str | None = None, full_page: bool = False) -> dict:
        page = self._active()
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        path = self.settings.screenshots_dir / f"{name or 'page'}-{stamp}.png"
        self.settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(path), full_page=full_page)
        return {"screenshot": str(path)}

    async def evaluate(self, js: str) -> dict:
        page = self._active()
        before = await self._quick_state()
        # Block the 3rd identical eval that returns the same result on an
        # unchanged page (polling loops belong to browser_wait).
        same = [e for e in self._recent_evals[-8:] if e.get("js") == js]
        if (
            len(same) >= 2
            and same[-1].get("state") == before
            and same[-2].get("state") == before
            and same[-1].get("digest") == same[-2].get("digest")
        ):
            cached = dict(same[-1].get("response") or {"result": same[-1].get("result")})
            cached.update({
                "duplicate_prevented": True,
                "state_changed": False,
                "loop_guard": {
                    "code": "repeated_identical_eval",
                    "no_change_streak": len(same),
                    "next_action": (
                        "Use browser_wait(text=/selector=/url_contains=...) or browser_snapshot "
                        "to observe the concrete page state instead of repeating this eval; "
                        "if CAPTCHA/MFA/manual action is present, stop and ask the user."
                    ),
                },
            })
            return cached
        result = await page.evaluate(js)
        after = await self._quick_state()
        state_changed = after != before
        response: dict[str, Any] = {
            "result": result,
            "state_changed": bool(state_changed),
            "page_url": getattr(page, "url", None),
        }
        result_text = json.dumps(result, ensure_ascii=False, default=str)
        if len(result_text) > 12000:
            response["result"] = result_text[:12000] + "…"
            response["truncated"] = True
            response["full_chars"] = len(result_text)
            response["note"] = (
                "browser_eval result was capped; prefer browser_snapshot(extract='job'|'jobs') "
                "or focused selectors and return compact JSON"
            )
        digest = hashlib.sha256(
            json.dumps(result, ensure_ascii=False, default=str)[:8000].encode("utf-8")
        ).hexdigest()
        self._recent_evals.append({
            "js": js, "state": after, "digest": digest, "result": result, "response": dict(response),
        })
        self._recent_evals = self._recent_evals[-12:]
        if state_changed:
            self._no_change_streak = 0
        self._state_sig = after
        return response

    async def tabs(self, action: str = "list", index: int | None = None) -> dict:
        if self._context is None:
            raise BrowserError("browser not open")
        pages = [p for p in self._context.pages if not p.is_closed()]
        if action == "list":
            return {"tabs": [{"index": i, "url": p.url, "title": None}
                             for i, p in enumerate(pages)]}
        if action == "select" and index is not None and 0 <= index < len(pages):
            self._page = pages[index]
            await self._page.bring_to_front()
            return await self._snap(text_chars=400)
        if action == "close" and index is not None and 0 <= index < len(pages):
            closing_active = pages[index] is self._page
            await pages[index].close()
            if closing_active and self._context.pages:
                self._page = self._context.pages[-1]
            return {"closed": index, "tabs_left": len(self._context.pages)}
        raise BrowserError("tabs: use action=list|select|close with an index")

    async def _dismiss_consent(self) -> bool:
        """Click away cookie/consent walls (OneTrust, Quantcast, CMP) — they
        mask sign-in markers and job content. Looks in frames too."""
        page = self._active()
        selectors = (
            "#onetrust-accept-btn-handler",
            "button:has-text('Accept all')", "button:has-text('Accept All')",
            "button:has-text('Accept all cookies')", "button:has-text('Accept')",
            "button:has-text('I agree')", "button:has-text('Agree')",
            "button:has-text('Got it!')", "button:has-text('Allow all')",
        )
        for frame in page.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel).first
                    if await loc.count():
                        await loc.click(timeout=2500)
                        await page.wait_for_timeout(800)
                        return True
                except Exception:  # noqa: BLE001
                    continue
        return False

    SIGNED_OUT_MARKERS = ("sign in", "log in", "login", "register",
                          "create account", "sign up",
                          "create your gov.uk one login",
                          "sign in or create")
    SIGNED_IN_MARKERS = ("sign out", "log out", "my dashboard", "my account",
                         "account home")
    SIGNIN_PATHS = ("/login", "/account/signin", "/en-GB/candidate/login",
                    "/users/sign_in", "/auth/login")

    async def login_flow(self, url: str, google_account: str | None = None) -> dict:
        """Open a board, check login state, and if signed out walk the
        'Continue with Google' flow choosing google_account.

        The user pre-approved this account for board sign-ins; any 2FA,
        captcha or unexpected consent screen returns needs_user=true — the
        agent must stop and ask.
        """
        opened = await self.open(url)
        if isinstance(opened, dict) and opened.get("status") == "challenge_required":
            opened = dict(opened)
            opened["needs_user"] = True
            return opened
        await self._dismiss_consent()

        async def _wait_for_content(snap: dict) -> dict:
            """SPA pages render late; deciding 'logged in' on an empty page
            is the classic false positive — wait for real content."""
            for _ in range(6):
                els = snap.get("elements") or []
                text = snap.get("text") or ""
                if len(els) >= 5 or len(text) >= 150:
                    return snap
                await self._active().wait_for_timeout(1000)
                snap = await self._snap(text_chars=4000)
            return snap

        def _signed_out(snap: dict) -> bool:
            text = (snap.get("text") or "").lower()
            els = snap.get("elements") or []
            names = " ".join((e.get("name") or "").lower() for e in els)
            return any(m in text or m in names for m in self.SIGNED_OUT_MARKERS)

        def _google_control(snap: dict):
            for e in snap.get("elements") or []:
                name = (e.get("name") or "").lower()
                if "google" in name and e["tag"] in ("button", "a"):
                    if ("continue" in name or "sign" in name or "log" in name
                            or "with google" in name or name.strip() == "google"):
                        return e
            return None

        async def _click_google_in_frames() -> bool:
            """Some boards render the SSO button inside an iframe the
            snapshot collector does not tag — find and click it there."""
            page = self._active()
            for frame in page.frames:
                try:
                    loc = frame.locator(
                        "button:has-text('Google'), a:has-text('Google')")
                    for i in range(await loc.count()):
                        el = loc.nth(i)
                        txt = ((await el.inner_text()) or "").strip().lower()
                        if "google" in txt and any(
                                w in txt for w in ("continue", "sign", "log", "with")):
                            await el.click()
                            await self._active().wait_for_timeout(2500)
                            await self._settle()
                            return True
                except Exception:  # noqa: BLE001 - frames come and go
                    continue
            return False

        def _login_form(snap: dict) -> bool:
            els = snap.get("elements") or []
            has_pw = any(e.get("type") == "password" for e in els)
            has_email = any(
                e["tag"] == "input" and (e.get("type") == "email"
                                         or "email" in (e.get("name") or "").lower())
                for e in els)
            return has_pw and (has_email or len(els) < 15)

        current_snap = await _wait_for_content(
            await self._snap(text_chars=4000))
        for _round in range(8):
            if "accounts.google.com" in (current_snap.get("url") or ""):
                res = await self._google_walk(google_account)
                if res is not None:
                    return res
                await self._dismiss_consent()
                current_snap = await self._snap(text_chars=4000)
            # account chip (e.g. Indeed shows the e-mail in the header when
            # signed in) is a positive login signal
            if google_account and any(
                    google_account.lower() in (e.get("name") or "").lower()
                    for e in current_snap.get("elements") or []):
                return {"logged_in": True, "url": current_snap.get("url"),
                        "note": f"account chip '{google_account}' visible — signed in"}
            _names = " ".join((e.get("name") or "").lower()
                              for e in current_snap.get("elements") or [])
            _page_text = (current_snap.get("text") or "").lower()
            if any(m in _names or m in _page_text
                   for m in self.SIGNED_IN_MARKERS):
                return {"logged_in": True, "url": current_snap.get("url"),
                        "note": "account controls visible (dashboard/sign out)"}
            if not _signed_out(current_snap) and not _login_form(current_snap):
                return {"logged_in": True, "url": current_snap.get("url"),
                        "note": "no sign-in controls visible — already authenticated"}
            # SPA hydration renders the Google button late — retry-scan
            g = _google_control(current_snap)
            if g is None:
                for _retry in range(4):
                    await self._active().wait_for_timeout(1000)
                    current_snap = await self._snap(text_chars=4000)
                    g = _google_control(current_snap)
                    if g is not None:
                        break
            if g is None:
                # Homepages often hide sign-in links (icons/menus): go to a
                # known sign-in URL instead — a login FORM there means signed
                # out; a redirect away from it means signed in.
                from urllib.parse import urljoin

                origin = "/".join(current_snap.get("url", url).split("/")[:3])
                found_signin = False
                for path in self.SIGNIN_PATHS:
                    probe = await self.open(urljoin(origin, path))
                    if isinstance(probe, dict) and probe.get("status") == "challenge_required":
                        probe = dict(probe)
                        probe["needs_user"] = True
                        return probe
                    await self._active().wait_for_timeout(2500)
                    await self._dismiss_consent()
                    probe = await self._snap(text_chars=4000)
                    probe_url = probe.get("url") or ""
                    if path not in probe_url and "/account" not in probe_url \
                            and "/signin" not in probe_url and "/login" not in probe_url:
                        return {"logged_in": True, "url": probe_url,
                                "note": "sign-in URL redirected away — session active"}
                    if _login_form(probe) or _signed_out(probe):
                        for _retry in range(4):
                            g = _google_control(probe)
                            if g is not None or _login_form(probe):
                                break
                            await self._active().wait_for_timeout(1200)
                            probe = await self._snap(text_chars=4000)
                        current_snap = await _wait_for_content(probe)
                        found_signin = True
                        break
                if not found_signin:
                    return {"logged_in": False, "needs_user": True,
                            "url": current_snap.get("url"),
                            "note": "no sign-in page found — ask the user to sign "
                                    "in manually in the browser window"}
                if g is None and await _click_google_in_frames():
                    await self._active().wait_for_timeout(1500)
                    google_result = await self._google_walk(google_account)
                    if google_result is not None:
                        return google_result
                    current_snap = await self._snap(text_chars=4000)
                    continue
                if g is None and google_account and \
                        google_account.lower() in (current_snap.get("text") or "").lower():
                    # Google Identity Services chip: the page shows the
                    # account e-mail with a Continue affordance (often in an
                    # iframe our collector does not tag)
                    clicked = False
                    for e in current_snap.get("elements") or []:
                        name = (e.get("name") or "")
                        if google_account.lower() in name.lower() or \
                                name.strip().lower() in ("continue", "continue as"):
                            await self.click(e["n"])
                            clicked = True
                            break
                    if not clicked:
                        page = self._active()
                        for frame in page.frames:
                            try:
                                cand = frame.locator(
                                    f"text={google_account}").first
                                if await cand.count():
                                    await cand.click(timeout=3000)
                                    clicked = True
                                    break
                                btn = frame.locator(
                                    "button:has-text('Continue'), "
                                    "[role=button]:has-text('Continue')").first
                                if await btn.count():
                                    await btn.click(timeout=3000)
                                    clicked = True
                                    break
                            except Exception:  # noqa: BLE001
                                continue
                    if clicked:
                        await self._active().wait_for_timeout(2000)
                        google_result = await self._google_walk(google_account)
                        if google_result is not None:
                            return google_result
                        current_snap = await self._snap(text_chars=4000)
                        continue
                if g is None:
                    return {"logged_in": False, "needs_user": True,
                            "url": current_snap.get("url"),
                            "note": "login page has no Google option — ask the "
                                    "user to sign in manually (email/password)"}
            await self.click(g["n"])
            await self._active().wait_for_timeout(2500)
            await self._settle()
            # walk the Google account flow: type the pre-approved e-mail,
            # pick the account, stop only at password/2FA
            google_result = await self._google_walk(google_account)
            if google_result is not None:
                return google_result
            current_snap = await self._snap(text_chars=4000)
        return {"logged_in": not _signed_out(current_snap), "needs_user": False,
                "url": current_snap.get("url"),
                "note": "login flow finished — verify by the page state"}

    async def _google_walk(self, google_account: str | None) -> dict | None:
        """Handle accounts.google.com pages after clicking a Google button.

        Fills the identifier (e-mail) step, picks the account from the
        chooser, clicks consent/continue. Returns a terminal dict on
        password/2FA/captcha (needs_user) or when the flow leaves Google
        back to the board (None — caller re-evaluates login state).
        """
        for _step in range(10):
            snap = await self._snap(text_chars=1500)
            url = snap.get("url") or ""
            if "accounts.google.com" not in url:
                return None
            text = (snap.get("text") or "").lower()
            els = snap.get("elements") or []
            # 1) password / 2FA — checked FIRST: the account e-mail appears
            #    as plain text on this page and must not look like a chooser
            if ("/challenge/pwd" in url or "enter your password" in text
                    or any(w in text for w in ("2fa", "two-factor",
                                               "confirm it's you", "captcha"))):
                return {"logged_in": False, "needs_user": True, "url": url,
                        "note": "Google password/2FA step — the user must finish "
                                "in the browser window (one time; the profile "
                                "keeps the session afterwards)"}
            # 2) identifier step: type the e-mail and submit with Enter (the
            #    Next button is covered by a Google anti-automation overlay)
            email_el = next(
                (e for e in els if e["tag"] == "input"
                 and (e.get("type") == "email" or "email" in (e.get("name") or "").lower())),
                None)
            if email_el and google_account:
                await self.fill(email_el["n"], google_account, snapshot_after=False)
                await self._active().keyboard.press("Enter")
                await self._active().wait_for_timeout(2000)
                continue
            # 3) account chooser: click the ELEMENT carrying the account
            #    (plain-text occurrences of the e-mail are not a chooser)
            if google_account:
                acct = next(
                    (e for e in els
                     if google_account.lower() in (e.get("name") or "").lower()),
                    None)
                if acct is not None:
                    await self.click(acct["n"])
                    await self._settle()
                    continue
            # 4) consent / continue screens
            cont = next(
                (e for e in els if e["tag"] == "button"
                 and (e.get("name") or "").strip().lower() in
                 ("continue", "allow", "accept", "next")), None)
            if cont is not None:
                await self.click(cont["n"])
                await self._settle()
                continue
            await self._active().wait_for_timeout(1200)
        return None

    async def close(self) -> dict:
        async with self._lock:
            try:
                if self._context:
                    if self._trace_path is not None:
                        await self._context.tracing.stop(path=str(self._trace_path))
                    await self._context.close()
            finally:
                self._context, self._page = None, None
                if self._pw:
                    await self._pw.stop()
                    self._pw = None
        return {
            "closed": True,
            "at": time.time(),
            "playwright_trace": str(self._trace_path) if self._trace_path else None,
        }


_SESSIONS: dict[str, BrowserSession] = {}


def get_session(settings: Settings) -> BrowserSession:
    key = str(settings.db_path)
    if key not in _SESSIONS:
        _SESSIONS[key] = BrowserSession(settings)
    return _SESSIONS[key]


async def close_profile_session(settings: Settings) -> dict:
    """Close and forget the active profile's browser before profile switching."""
    key = str(settings.db_path)
    session = _SESSIONS.pop(key, None)
    if session is None:
        return {"closed": False, "reason": "not_started"}
    return await session.close()
