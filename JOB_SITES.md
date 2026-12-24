# UK Job Boards — Coverage Map (v0.3.5)

Support tiers used by Work Researcher MCP:

- **built-in (api/html)** — searched by fast HTTP/API automatically
- **api-key** — built-in once a free API key is configured (`SETUP.md`)
- **browser** — JS SPA or anti-bot protected; search via `work-researcher`'s `browser_*` tools and save via `submit_job_observations(search_id=...)`
- **manual/restricted** — strict ToS; surface links and verify manually

| Board | Tier | v0.3.5 Behavior |
|---|---|---|
| [Reed](https://www.reed.co.uk) | built-in (api/html) | Without API key, HTML fallback supports local city + proximity (`?proximity=<mi>&hideTrainingJobs=true`), deduplicates sponsored duplicates, paginates up to 3 pages |
| [Adzuna](https://www.adzuna.co.uk) | api-key | Validates params, converts miles→km, drops unsupported `work_from_home=1` (fixed HTTP 400), tags `salary_source` (`employer` vs `aggregator_estimate`), empty results return `status="empty"` |
| [Totaljobs](https://www.totaljobs.com) (+ Jobsite) | html / browser | Detects Akamai `Challenge Validation` shells and reports `status="blocked"` so agent switches to browser instead of treating 0 cards as OK |
| [Earthworks-jobs](https://www.earthworks-jobs.com) | built-in (niche) | Geoscience queries only (`skipped_by_domain` otherwise); `h2` is a declared dependency with graceful HTTP/1.1 fallback; Firefox 128 UA (site WAF drops Chrome/131 and non-browser UAs); bounded 1 retry then `status="blocked"` for manual browser check |
| [Jooble](https://www.jooble.org) | api-key | When unconfigured returns `status="not_configured"` (no repeated error spam) |
| [GOV.UK Work Hub](https://www.jobs.service.gov.uk/jobs) | browser | JS SPA (`status="browser_required"` in HTTP). Results URL is `/jobs/search?keywords=<q>&locationId=&location=<place>` (old `/jobs?keywords=` lands on homepage with 0 cards). Hosts BOTH Civil Service and non-CS employers — check the actual employer before treating as Civil Service |
| [Indeed UK](https://uk.indeed.com) | browser | High-volume board; preserves `jk`/`vjk` identity while stripping tracking params |
| [CV-Library](https://www.cv-library.co.uk) | browser | Akamai-protected; search via persistent browser |
| [Glassdoor](https://www.glassdoor.co.uk) | browser | Browser only — select the UK country/region first (default region can yield 0 results); never bypass CAPTCHA/paywall |
| [LinkedIn Jobs](https://www.linkedin.com/jobs) | manual/restricted | ToS restrict automation; save links and follow external employer ATS URLs (Oracle/Taleo/SelectMinds ≠ Easy Apply) |
| [Civil Service Jobs](https://www.jobsearch.civilservicejobs.service.gov.uk) | browser | Statement-assessed applications; `check_statement` mandatory before submission |
| [NHS Jobs](https://www.jobs.nhs.uk) | browser | Employer portal for NHS roles |
| [jobs.ac.uk](https://www.jobs.ac.uk) | browser / manual | Research & academic geology/data roles |
| [Jobserve](https://www.jobserve.com) | browser | JS session search |
| [Monster UK](https://www.monster.co.uk) | — | UK operations closed (2024) |
