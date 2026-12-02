# Country source discovery — 2026-12-03

Goal: find **additional** job sources for every country, including countries
that already have a live scraper. This is a discovery pass only — no new
scrapers were built.

## Result

- **762 additional live sources across all 197 countries.**
- 555 HTTP-verified (2xx) and 207 reachable but bot-blocked (401/403/405/429).
- Types: **156 national, 252 regional, 11 government**, 343 aggregator country editions.
- Per region: Europe 242, Asia 223, Americas 132, Africa 125, Oceania 40.

### Deepening pass (same day)

The first pass was aggregator-heavy (341 of 470). A second pass added independent
boards: specific national sites, regional networks that genuinely serve a
country (Bayt, CaribbeanJobs, Computrabajo, BrighterMonday, Fuzu, Jobartis,
Careers24, PNet, StepStone, etc.) and government portals. Independent sources
rose from 129 to **419**, and countries with no independent new source fell from
**90 to 20** (mostly very small markets with no additional online board, which
keep a LinkedIn country-search entry).

## Method

1. Started from the 197-country × 3-portal list in `Country Coverage (197)` and
   the 402 domains already known to the project.
2. Added curated national/regional/government boards plus country editions of
   Indeed, Jooble, Careerjet, Jobrapido, Trovit, Jobsora, Adzuna, Glassdoor,
   Monster, StepStone, Joblift, JobisJob and Jora.
3. Deduplicated **per country**, so a regional board that serves several
   countries is listed once under each of them.
4. Checked DNS, then HTTP with a Chrome fingerprint (`curl_cffi`). Dropped
   NXDOMAIN, 5xx, timeouts and parked/for-sale pages. Kept bot-blocked hosts
   because they are real job sites.
5. Countries with no surviving local/regional candidate got a LinkedIn Jobs
   country-search entry, so every country is represented.

## Where it lives

- Data: `config/country_sources_expanded.json`
- Workbook sheet: **`Country Sources (expanded)`** in
  `job_sites_uniform_master.xlsx`
- Executive Summary: the **EXPANDED COUNTRY SOURCES** section

## Caveats

- A bot-blocked host (403/405/429) is a real site, but its listings may need a
  browser or a residential proxy before a scraper can read them.
- Aggregator rows are country editions of global boards, not independent local
  boards.
- These are **candidates for the backlog**, not registered scrapers. Building
  one means adding a site config and registry entry (see the existing scraper
  framework) and verifying it in CI.
- Jora's non-Australian editions redirect to Australia or display "closed"
  notices, so only `au.jora.com` is retained.