# UK Job Boards — Coverage Map (v0.5.11)

Support tiers used by Work Researcher MCP:

- **built-in (api/html)** — searched by fast HTTP/API automatically
- **api-key** — built-in once a free API key is configured (`SETUP.md`)
- **browser** — JS SPA or anti-bot protected; search via `work-researcher`'s `browser_*` tools and save via `submit_job_observations(search_id=...)`. Anti-bot protected sources follow the **Paced anti-bot policy** below (visible Edge, 1-2s action delay, 2-4s navigation delay, max 3 consecutive navigations then 10-20s cooldown, stop on challenge, no auto retry).
- **manual/restricted** — strict ToS; surface links and verify manually

| Board | Tier | v0.5.0 Behavior |
|---|---|---|
| [Reed](https://www.reed.co.uk) | built-in (api/html) | Without API key, HTML fallback supports local city + proximity (`?proximity=<mi>&hideTrainingJobs=true`), deduplicates sponsored duplicates, paginates up to 3 pages |
| [Adzuna](https://www.adzuna.co.uk) | api-key | Validates params, converts miles→km, drops unsupported `work_from_home=1` (fixed HTTP 400), tags `salary_source` (`employer` vs `aggregator_estimate`), empty results return `status="empty"` |
| [Totaljobs](https://www.totaljobs.com) (+ Jobsite) | browser-first (paced) | HTTP provider is skipped by policy; `search_jobs` returns the canonical localized fallback `https://www.totaljobs.com/jobs/<q>/in-<place>`; `extract_cards` reads real `article[data-at="job-item"]` cards + `?siteId=4&page=2` pagination; full JD via `fetch_job_description` (`[data-at="job-ad-content"]`) |
| [Earthworks-jobs](https://www.earthworks-jobs.com) | built-in (niche) | Geoscience queries only (`skipped_by_domain` otherwise); `h2` is a declared dependency with graceful HTTP/1.1 fallback; Firefox 128 UA (site WAF drops Chrome/131 and non-browser UAs); bounded 1 retry then `status="blocked"` for manual browser check |
| [Jooble](https://www.jooble.org) | api-key | When unconfigured returns `status="not_configured"` (no repeated error spam) |
| [GOV.UK Work Hub](https://www.jobs.service.gov.uk/jobs) | browser | JS SPA (`status="browser_required"` in HTTP). Results URL is `/jobs/search?keywords=<q>&locationId=&location=<place>` (old `/jobs?keywords=` lands on homepage with 0 cards). Hosts BOTH Civil Service and non-CS employers — check the actual employer before treating as Civil Service |
| [Indeed UK](https://uk.indeed.com) | browser (paced) | High-volume board; preserves `jk`/`vjk` identity while stripping tracking params; Cloudflare/403 -> `challenge_required` with native-Edge `computer_use` handoff (max 10 attempts, wait 35s per click, graceful close, `browser_open(captcha_verified=true)`) |
| [CV-Library](https://www.cv-library.co.uk) | browser (paced) | Direct SEO URL `/<query>-jobs-in-<place>?distance=<radius>` (fallback-provided); `extract_cards` returns company/location/work_mode/salary/contract/snippet + `pagination.next_url`; detail pages HTTP 200 with `fetch_job_description` |
| [Glassdoor](https://www.glassdoor.co.uk) | browser (paced) | `browser_open .../jobs.htm?sc.keyword=<q>&sc.location=<place>` resolves to canonical SERP; `extract_cards` reads cards + `source_page_url`; full JD via `fetch_job_description` using SERP `?jl=` pane; direct `/job-listing/` remains Cloudflare 403 and is never opened |
| [LinkedIn Jobs](https://www.linkedin.com/jobs) | manual/restricted | ToS restrict automation; save links and follow external employer ATS URLs (Oracle/Taleo/SelectMinds ≠ Easy Apply) |
| [Civil Service Jobs](https://www.jobsearch.civilservicejobs.service.gov.uk) | browser | Statement-assessed applications; `check_statement` mandatory before submission |
| [NHS Jobs](https://www.jobs.nhs.uk) | browser | Employer portal for NHS roles |
| [jobs.ac.uk](https://www.jobs.ac.uk) | browser / manual | Research & academic geology/data roles |
| [Jobserve](https://www.jobserve.com) | browser | JS session search |
| [Monster UK](https://www.monster.co.uk) | — | UK operations closed (2024) |

## Paced anti-bot policy (v0.5.11)

Protected sources/hosts: **Indeed, Totaljobs, Glassdoor, CV-Library, LinkedIn** and
configured/learned blocked hosts (default extras include `adnoc.ae`, `qatarenergy.qa`,
`saipem.com`, `geoxyz.com`). Use only the real visible Edge persistent profile; engine
adds random 1-2s action delay, random 2-4s navigation delay, max 3 consecutive
navigations then 10-20s cooldown. Open one protected page at a time; on first
challenge/403/429/Cloudflare/Akamai stop automatic retries; for Indeed use the bounded
native-Edge computer-use loop (max 10 attempts, wait up to 35s after each click, graceful
native Edge close, then `browser_open(url, captcha_verified=true)` once); for other sources
ask the user to verify in visible Edge and confirm once; otherwise keep `manual_review_url`/
direct link and honest manual-review status.
Official ATS/API pages are not slowed. Newly challenged hosts are learned (persisted in
`data/pacing_learned_hosts.json`) and paced on later visits.
