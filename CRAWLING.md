# Crawling Notes

Jobs are aggregated by `scripts/scrape_jobs.py` (stdlib only, no dependencies) from
sources listed in `data/sources.json`. The GitHub Action runs it weekdays and commits
`jobs.json`, which `jobs.js` renders on `dashboard.html`.

## Supported source types (public JSON APIs)

| Type | Endpoint |
|------|----------|
| `greenhouse` | `https://boards-api.greenhouse.io/v1/boards/{token}/jobs` |
| `smartrecruiters` | `https://api.smartrecruiters.com/v1/companies/{token}/postings` |
| `workday` | `POST https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs` |
| `neogov` | `GET https://www.governmentjobs.com/careers/home/index?agency={tenant}&page={page}` |
| `icims` | `GET https://{portal}.icims.com/jobs/search?ss=1&in_iframe=1&pr={page}` |
| `ultipro` | `POST https://{host}/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults` |
| `paylocity` | `GET https://recruiting.paylocity.com/recruiting/jobs/All/{token}` |

Notes:
- `neogov` needs the `X-Requested-With: XMLHttpRequest` header (no cookie needed)
  and returns an HTML fragment of 10 postings per page. An optional `department`
  narrows to one agency (e.g. WSDOT, OSOS). Dates are only relative ("2 weeks
  ago"), so the first date seen for a posting is kept.
- `workday` boards are also queried through their own "locations" filter, because
  multi-site postings only say "3 Locations".
- Set `"local": true` on a source whose postings are all in the Spokane area but
  name buildings instead of cities (Spokane County).
- `icims` search results are server-rendered HTML paginated by zero-indexed `pr`.
  List cards omit the posted date, so `posted` is `null` for iCIMS.
- `ultipro` uses `host` + `tenant` + `board` (the GUID in the careers URL);
  locations are built from each address city/state.
- `paylocity` reads the complete board out of `window.pageData` embedded in the
  HTML - one GET per board, no key or pagination.

Add a company by appending an entry to `data/sources.json` - no code changes needed.

## Not yet supported

These render client-side or block bots, so they need HTML parsing or a headless
browser (not free in GitHub Actions without workarounds):

- F5, SEL and WSU (Workday) were removed: Cloudflare answers GitHub's servers
  with a bot check (HTTP 429 with `cf-mitigated: challenge`) and retries cannot
  pass it. They still have cards on the dashboard. Other Workday boards may
  start doing the same (Spokane County has had occasional 429s).
- Paycom (Gesa), PeopleAdmin (Gonzaga), custom sites (NoaNet, Providence, MultiCare)
- Workday tenants that need extra setup: D.A. Davidson, Banner Bank (return HTTP 422)

## Relevance filtering

Criteria live in `data/criteria.json` (no code changes needed to tune):
- `include`: a title must match one of these (help desk, desktop, network, security, ...)
- `exclude`: disciplines to drop (software, mechanical, cloud, financial, ...)
- `region`: Spokane-area places to keep. Remote roles are also kept when they are
  plain, US or Washington remote. Listings with no location are dropped.

Exclude beats include. Lists of accepted college majors in a title are ignored.
Run locally with `python3 scripts/scrape_jobs.py`.

## When a source fails

Requests are retried with backoff. If a source still fails, its earlier results
are kept for up to 14 days, its name is listed in `failedSources` in `jobs.json`
(and shown on the dashboard), and the Actions run shows a warning.
