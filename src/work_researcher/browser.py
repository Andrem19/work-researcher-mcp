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
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from .config import Settings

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


class BrowserSession:
    def __init__(self, settings: Settings):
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
            configured_channel = str(self.settings.browser.get("channel", "") or "").strip()
            candidate_channels = candidate_browser_channels(configured_channel)
            self.settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
            launch = dict(
                user_data_dir=str(self.settings.browser_profile_dir),
                headless=headless,
                viewport={"width": 1440, "height": 900},
                locale="en-GB",
                timezone_id="Europe/London",
                args=["--disable-blink-features=AutomationControlled"],
            )
            last_exc: Exception | None = None
            killed_once = False
            for ch in candidate_channels:
                kwargs = {**launch, "channel": ch} if ch else launch
                try:
                    self._context = await self._pw.chromium.launch_persistent_context(**kwargs)
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    msg = str(exc).lower()
                    if (not killed_once) and ("profile is already in use" in msg or "existing browser session" in msg or "singleton" in msg):
                        killed_once = True
                        self._kill_profile_processes()
                        try:
                            self._context = await self._pw.chromium.launch_persistent_context(**kwargs)
                            last_exc = None
                            break
                        except Exception as exc2:  # noqa: BLE001
                            last_exc = exc2
                            continue
            if self._context is None and last_exc is not None:
                raise BrowserError(
                    f"Could not launch browser (tried channels={candidate_channels}): {last_exc}. "
                    "On Linux ensure Chromium/Playwright is installed (`uv run playwright install chromium`)."
                ) from last_exc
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

    async def _settle(self) -> None:
        page = self._active()
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001 - networkidle often times out; that's fine
            pass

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
        return data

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

    # ------------------------------------------------------------- actions ----
    async def open(self, url: str, headless: bool | None = None,
                   extract: str | None = None) -> dict:
        if extract not in (None, "jobs"):
            raise BrowserError("extract must be 'jobs' or omitted")
        page = await self.ensure(headless)
        try:
            resp = await page.goto(url, wait_until="domcontentloaded")
        except Exception:  # noqa: BLE001 - transient h2/anti-bot drops: retry once
            await page.wait_for_timeout(1500)
            resp = await page.goto(url, wait_until="domcontentloaded")
        await self._settle()
        self._confirmed_uploads.clear()
        out = await self._snap(text_chars=600, extract=extract)
        out["http_status"] = resp.status if resp else None
        return out

    async def snapshot(self, focus: str | None = None, filter_text: str | None = None,
                       text_chars: int = 800, modal_only: bool = False,
                       extract: str | None = None) -> dict:
        """Surgical page view. extract="jobs" adds structured job cards
        (url, source/ID, title, company, location, salary, work_mode, text)
        in the same pass; modal_only=true shows only the active dialog."""
        if extract not in (None, "jobs"):
            raise BrowserError("extract must be 'jobs' or omitted")
        if modal_only:
            return await self._snap_modal(filter_text)
        return await self._snap(text_chars=text_chars, focus=focus,
                                filter_text=filter_text, extract=extract)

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
        return data

    async def set(self, ref: int | str, value: str | list[str] | bool) -> dict:
        """One mental model: set element #n to a value, whatever it is.
        input/textarea → fill; select → select_option (list or 'value');
        checkbox/radio → check('true'/true) or uncheck."""
        page = self._active()
        tag = ""
        if isinstance(ref, int):
            el = await self._locate(ref)
            tag = (await el.evaluate("e => e.tagName.toLowerCase()")) or ""
            typ = (await el.get_attribute("type") or "").lower()
        else:
            el = page.locator(ref).first
            tag = ref.strip("<> ").split()[0].lower() if "<" in ref else ""
            typ = ""
        if tag == "select":
            await el.select_option(value if isinstance(value, list) else [str(value)])
        elif tag == "input" and typ in ("checkbox", "radio"):
            truthy = value in (True, "true", "True", "1", "yes", True)
            await (el.check() if truthy else el.uncheck())
        else:
            await el.fill(str(value))
        return await self._snap()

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

    async def click(self, ref: int | str, timeout_ms: int | None = None) -> dict:
        import time as _time

        el = await self._locate(ref)
        self._last_click = _time.monotonic()
        old_page = self._page
        await el.click(timeout=timeout_ms)
        if self._page is not None and self._page is not old_page:
            try:
                await self._page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:  # noqa: BLE001
                pass
        await self._settle()
        return await self._snap(text_chars=400)

    async def fill(self, ref: int | str, value: str, snapshot_after: bool = True) -> dict:
        el = await self._locate(ref)
        await el.fill(value)
        if not snapshot_after:
            return {"ok": True, "filled": ref}
        return await self._snap()

    async def type_text(self, ref: int | str, text: str, submit: bool = False) -> dict:
        el = await self._locate(ref)
        await el.click()
        await el.type(text, delay=25)
        if submit:
            await el.press("Enter")
        await self._settle()
        return await self._snap()

    async def select(self, ref: int | str, values: list[str]) -> dict:
        el = await self._locate(ref)
        await el.select_option(values)
        return await self._snap()

    async def check(self, ref: int | str, state: bool = True) -> dict:
        el = await self._locate(ref)
        await (el.check() if state else el.uncheck())
        return await self._snap()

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

    async def upload(self, ref: int | str, file_path: str) -> dict:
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
            snap = await self._snap()
            res = dict(cached["result"])
            res["duplicate_prevented"] = True
            snap["upload"] = res
            return snap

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
        snap = await self._snap()
        snap["upload"] = upload_result
        return snap

    async def press(self, key: str) -> dict:
        page = self._active()
        await page.keyboard.press(key)
        await self._settle()
        return await self._snap()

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
        return await self._snap(text_chars=400)

    async def screenshot(self, name: str | None = None, full_page: bool = False) -> dict:
        page = self._active()
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        path = self.settings.screenshots_dir / f"{name or 'page'}-{stamp}.png"
        self.settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(path), full_page=full_page)
        return {"screenshot": str(path)}

    async def evaluate(self, js: str) -> dict:
        page = self._active()
        result = await page.evaluate(js)
        return {"result": result}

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
        await self.open(url)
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
