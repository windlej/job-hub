#!/usr/bin/env python3
"""Aggregate IT jobs from ATS platforms that expose public JSON APIs.

Supported source types (see data/sources.json):
  - greenhouse:     GET  https://boards-api.greenhouse.io/v1/boards/{token}/jobs
  - smartrecruiters:GET  https://api.smartrecruiters.com/v1/companies/{token}/postings
  - workday:        POST https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
  - neogov:         GET  https://www.governmentjobs.com/careers/home/index?agency={tenant}&page={page}
  - icims:          GET  https://{portal}.icims.com/jobs/search?ss=1&in_iframe=1&pr={page}
  - ultipro:        POST https://{host}/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults
  - paylocity:      GET  https://recruiting.paylocity.com/recruiting/jobs/All/{token}

Relevance criteria live in data/criteria.json so they can be tuned without
touching code. No third-party dependencies; uses only the standard library so
it runs locally and in GitHub Actions without extra installs.
"""
import html
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "data" / "sources.json"
CRITERIA_PATH = ROOT / "data" / "criteria.json"
OUT_PATH = ROOT / "jobs.json"

USER_AGENT = "Mozilla/5.0 (compatible; JobHubBot/1.0; +https://github.com/windlej/job-hub)"
HTTP_TIMEOUT = 30
WORKDAY_PAGE_SIZE = 20
WORKDAY_MAX_JOBS = 2000  # safety stop only; F5 and SEL list a few hundred
WORKDAY_ENRICH_DATES = True  # fetch each matched job's detail for a real posted date
UKG_PAGE_SIZE = 100
UKG_MAX_JOBS = 500
ICIMS_MAX_PAGES = 25
NEOGOV_MAX_PAGES = 80  # 10 postings per page
REQUEST_ATTEMPTS = 4
DETAIL_PAUSE = 1.5
MAX_RETRY_WAIT = 60
STALE_DAYS = 14  # how long a failing source's last good results are kept
# Everything urllib can raise on a flaky network, plus bad payloads.
FETCH_ERRORS = (OSError, http.client.HTTPException, ValueError)


class BlockedError(OSError):
    """The site answered with a bot check instead of data."""


def fetch(url, body=None, headers=None):
    """GET/POST with backoff on rate limits, server errors and timeouts."""
    req = urllib.request.Request(
        url, data=body, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        wait = 5 * 2 ** (attempt - 1)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            # A Cloudflare challenge arrives as a 429 but is not a rate limit:
            # retrying cannot pass it, so give up on this source at once.
            if exc.headers.get("cf-mitigated") == "challenge":
                raise BlockedError("blocked by Cloudflare's bot check") from exc
            if attempt == REQUEST_ATTEMPTS or (exc.code != 429 and exc.code < 500):
                raise
            retry_after = exc.headers.get("Retry-After", "")
            if retry_after.isdigit():
                wait = int(retry_after)
        except (OSError, http.client.HTTPException):
            if attempt == REQUEST_ATTEMPTS:
                raise
        time.sleep(min(wait, MAX_RETRY_WAIT))


def fetch_json(url, payload=None):
    headers = {"Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return json.loads(fetch(url, body, headers))


def fetch_text(url, extra_headers=None):
    headers = {"Accept": "text/html,application/xhtml+xml", **(extra_headers or {})}
    return fetch(url, headers=headers)


def load_criteria():
    return json.loads(CRITERIA_PATH.read_text())


def compile_patterns(keys):
    patterns = []
    for k in keys:
        escaped = re.escape(k)
        if len(k) <= 3:
            # short tokens (it, wa, qa) must stand alone
            patterns.append(re.compile(rf"\b{escaped}\b", re.IGNORECASE))
        else:
            patterns.append(re.compile(rf"\b{escaped}", re.IGNORECASE))
    return patterns


CRITERIA = load_criteria()
INCLUDE_PATTERNS = compile_patterns(CRITERIA["include"])
EXCLUDE_PATTERNS = compile_patterns(CRITERIA["exclude"])
REGION_WORDS = CRITERIA.get("region", [])
# Words that may surround "remote" without tying it to somewhere else.
REMOTE_FILLER = re.compile(
    r"\b(remote|us|u\.s\.a?\.?|usa|united states( of america)?|fully|work|from|home|"
    r"anywhere|nationwide|hybrid)\b",
    re.IGNORECASE,
)
MAJORS_LIST = re.compile(r"\([^)]*\bmajors?\b[^)]*\)", re.IGNORECASE)


def is_it_job(title):
    """Exclude beats include. Lists of accepted college majors are ignored."""
    title = MAJORS_LIST.sub("", title or "")
    if any(p.search(title) for p in EXCLUDE_PATTERNS):
        return False
    return any(p.search(title) for p in INCLUDE_PATTERNS)


def is_remote_for_us(location):
    """True for plain/US/Washington remote, not "Remote - India" and the like."""
    loc = location.lower()
    if "remote" not in loc:
        return False
    if re.search(r"\bwa\b|washington(?!,? d\.?c)", loc):
        return True
    return not re.search(r"[a-z]", REMOTE_FILLER.sub("", loc))


def is_relevant_location(location):
    """Spokane-area (see criteria "region") or remote. Unknown is not local."""
    parts = re.split(r";", location or "")
    return any(
        any(k in part.lower() for k in REGION_WORDS) or is_remote_for_us(part.strip())
        for part in parts
    )


def parse_relative_date(text):
    """Turn Workday's 'Posted 3 Days Ago' style strings into an ISO date."""
    if not text:
        return None
    t = text.lower()
    today = datetime.now(timezone.utc).date()
    if "more than 30 days" in t:
        return (today - timedelta(days=31)).isoformat()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\s*\+?\s*day", t)
    if m:
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    m = re.search(r"(\d+)\s*\+?\s*week", t)
    if m:
        return (today - timedelta(weeks=int(m.group(1)))).isoformat()
    m = re.search(r"(\d+)\s*\+?\s*month", t)
    if m:
        return (today - timedelta(days=30 * int(m.group(1)))).isoformat()
    return None


def edge_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return value


def extract_js_object(text, marker):
    """Pull a balanced {...} JavaScript/JSON object literal out of page HTML."""
    start = text.find(marker)
    if start == -1:
        return {}
    brace = text.find("{", start)
    if brace == -1:
        return {}
    depth = 0
    in_string = False
    escaped = False
    quote = ""
    for i in range(brace, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                in_string = False
            continue
        if ch in ('"', "'"):
            in_string = True
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[brace:i + 1])
                except ValueError:
                    return {}
    return {}


def strip_tags(value):
    return re.sub(r"<[^>]+>", "", html.unescape(value or "")).strip()


def extract_icims_location(card):
    """iCIMS portals vary; try the list-view field, then the detail fields."""
    m = re.search(r'Job Locations</span>\s*<span[^>]*>\s*(.*?)\s*</span>', card, re.S)
    if m:
        return strip_tags(m.group(1))
    fields = {}
    for dt, dd in re.findall(
        r'<dt class="iCIMS_JobHeaderField">(.*?)</dt>\s*'
        r'<dd class="iCIMS_JobHeaderData">\s*<span[^>]*>(.*?)</span>',
        card, re.S,
    ):
        fields[strip_tags(dt)] = strip_tags(dd)
    city = fields.get("City")
    state = fields.get("Select State") or fields.get("State")
    if city:
        return f"{city}, {state}".strip(", ")
    return fields.get("Location", "")


def json_ld_location(page):
    """All "City, ST" pairs from a posting page's schema.org JobPosting."""
    places = []
    for blob in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            found = json.loads(blob).get("jobLocation") or []
        except (ValueError, AttributeError):
            continue
        for place in found if isinstance(found, list) else [found]:
            address = place.get("address") or {}
            city, state = address.get("addressLocality"), address.get("addressRegion")
            if city:
                places.append(f"{city}, {state}" if state else city)
    return "; ".join(places)


def ultipro_location(item):
    parts = []
    for loc in item.get("Locations") or []:
        addr = loc.get("Address") or {}
        city = addr.get("City")
        state = (addr.get("State") or {}).get("Code")
        if city:
            parts.append(f"{city}, {state}" if state else city)
        elif loc.get("LocalizedDescription"):
            parts.append(loc["LocalizedDescription"])
    return "; ".join(parts)


def scrape_greenhouse(source):
    token = source["token"]
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
    jobs = []
    for item in data.get("jobs", []):
        jobs.append({
            "company": source["name"],
            "title": item.get("title", ""),
            "location": (item.get("location") or {}).get("name", ""),
            "url": item.get("absolute_url", ""),
            "posted": edge_iso(item.get("first_published") or item.get("updated_at")),
        })
    return jobs


def scrape_smartrecruiters(source):
    token = source["token"]
    jobs = []
    offset = 0
    limit = 100
    while True:
        url = (
            f"https://api.smartrecruiters.com/v1/companies/{token}/postings"
            f"?limit={limit}&offset={offset}"
        )
        data = fetch_json(url)
        content = data.get("content", [])
        for item in content:
            loc = item.get("location") or {}
            jobs.append({
                "company": source["name"],
                "title": item.get("name", ""),
                "location": loc.get("fullLocation") or loc.get("city", ""),
                "url": f"https://jobs.smartrecruiters.com/{token}/{item.get('id')}",
                "posted": edge_iso(item.get("releasedDate")),
            })
        total = data.get("totalFound", 0)
        offset += limit
        if not content or offset >= total:
            break
    return jobs


def workday_api(source, path):
    tenant, host, site = source["tenant"], source["host"], source["site"]
    return f"https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}"


def workday_postings(source, facets):
    """All postings matching the given search facets, plus the facet list."""
    postings, offset, total, available = [], 0, None, []
    while True:
        payload = {"appliedFacets": facets, "limit": WORKDAY_PAGE_SIZE, "offset": offset, "searchText": ""}
        data = fetch_json(workday_api(source, "/jobs"), payload)
        page = data.get("jobPostings", [])
        # Workday only reports `total` (and full facets) on the first page.
        if offset == 0:
            total, available = data.get("total"), data.get("facets", [])
        postings.extend(page)
        offset += WORKDAY_PAGE_SIZE
        if not page or (total and offset >= total) or offset >= WORKDAY_MAX_JOBS:
            return postings, available


def workday_locations(facets, parameter=None):
    """Yield (name, id) for every value of the board's "locations" filter."""
    for facet in facets:
        if "values" in facet:
            yield from workday_locations(facet["values"], facet.get("facetParameter"))
        elif parameter == "locations":
            yield facet.get("descriptor", ""), facet.get("id")


def scrape_workday(source):
    """List a Workday board.

    Postings open in several places only say "3 Locations", so the board's own
    location filter is used to find which of them include a Spokane-area site.
    """
    base_url = f"https://{source['tenant']}.{source['host']}.myworkdayjobs.com/{source['site']}"
    postings, facets = workday_postings(source, {})
    local = {}
    if not source.get("local"):
        for name, facet_id in workday_locations(facets):
            if is_relevant_location(name):
                matches, _ = workday_postings(source, {"locations": [facet_id]})
                for item in matches:
                    local.setdefault(item.get("externalPath"), name)
    jobs = []
    for item in postings:
        path = item.get("externalPath", "")
        location = item.get("locationsText", "")
        if re.match(r"\d+ Locations", location) and path in local:
            location = f"{local[path]} (1 of {location})"
        jobs.append({
            "company": source["name"],
            "title": item.get("title", ""),
            "location": location,
            "url": base_url + path,
            "external_path": path,
            "posted": parse_relative_date(item.get("postedOn")),
            "approx_date": True,
        })
    return jobs


def backfill_workday_date(source, job):
    """Workday list results sometimes omit `postedOn`."""
    time.sleep(DETAIL_PAUSE)  # bursts of detail requests get rate-limited
    data = fetch_json(workday_api(source, job["external_path"]))
    info = data.get("jobPostingInfo") or {}
    job["posted"] = edge_iso(
        info.get("startDate") or parse_relative_date(info.get("postedOn"))
    )


def scrape_neogov(source):
    """NEOGOV/GovernmentJobs returns an HTML fragment of 10 postings per page.

    The XHR header is required. `department` narrows to a single agency,
    e.g. WSDOT or OSOS. Dates are only given as "Posted 2 weeks ago".
    """
    tenant = source["tenant"]
    query = {"agency": tenant, "sort": "PostingDate", "isDescendingSort": "true"}
    if source.get("department"):
        query["department[0]"] = source["department"]
    jobs = []
    total = None
    for page_number in range(1, NEOGOV_MAX_PAGES + 1):
        query["page"] = page_number
        page = fetch_text(
            "https://www.governmentjobs.com/careers/home/index?"
            + urllib.parse.urlencode(query),
            {"X-Requested-With": "XMLHttpRequest"},
        )
        if total is None:
            count = re.search(r'id="job-postings-number">\s*([\d,]+)', page)
            if not count:
                raise ValueError("no posting count; page layout may have changed")
            total = int(count.group(1).replace(",", ""))
        cards = re.split(r'<li class="list-item"', page)[1:]
        for card in cards:
            link = re.search(
                r'class="item-details-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', card, re.S
            )
            if not link:
                continue
            location = re.search(r'<ul class="list-meta">\s*<li>(.*?)</li>', card, re.S)
            posted = re.search(r'list-entry-starts">\s*<span>(.*?)</span>', card, re.S)
            jobs.append({
                "company": source["name"],
                "title": strip_tags(link.group(2)),
                "location": strip_tags(location.group(1)) if location else "",
                "url": "https://www.governmentjobs.com" + link.group(1),
                "posted": parse_relative_date(posted.group(1)) if posted else None,
                "approx_date": True,
            })
        if not cards or len(jobs) >= total:
            break
    if total and not jobs:
        raise ValueError("postings reported but none parsed")
    return jobs


def scrape_icims(source):
    """iCIMS search is server-rendered HTML; `pr` is a zero-indexed page."""
    portal = source["portal"]
    jobs = []
    seen = set()
    for pr in range(ICIMS_MAX_PAGES):
        url = f"https://{portal}.icims.com/jobs/search?ss=1&in_iframe=1&pr={pr}"
        page = fetch_text(url)
        cards = re.findall(
            r'<li class="[^"]*iCIMS_JobCardItem[^"]*">(.*?)</li>', page, re.S
        )
        if not cards:
            if pr == 0:
                raise ValueError("no job cards; page layout may have changed")
            break
        added = 0
        for card in cards:
            title_match = re.search(r"<h3[^>]*>(.*?)</h3>", card, re.S)
            link_match = re.search(r'href="(https://[^"]+?/job)(?:\?[^"]*)?"', card)
            if not (title_match and link_match):
                continue
            link = link_match.group(1)
            if link in seen:
                continue
            seen.add(link)
            added += 1
            jobs.append({
                "company": source["name"],
                "title": strip_tags(title_match.group(1)),
                "location": extract_icims_location(card),
                "url": link,
                "posted": None,
            })
        if added == 0:
            break
    return jobs


def scrape_ultipro(source):
    """UltiPro/UKG Pro Recruiting public job board search endpoint."""
    host, tenant, board = source["host"], source["tenant"], source["board"]
    endpoint = (
        f"https://{host}/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults"
    )
    base_url = f"https://{host}/{tenant}/JobBoard/{board}"
    jobs = []
    offset = 0
    while True:
        payload = {
            "opportunitySearch": {
                "Top": UKG_PAGE_SIZE,
                "Skip": offset,
                "QueryString": "",
                "OrderBy": [
                    {"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}
                ],
                "Filters": [],
            }
        }
        data = fetch_json(endpoint, payload)
        opportunities = data.get("opportunities", [])
        for item in opportunities:
            jobs.append({
                "company": source["name"],
                "title": item.get("Title", ""),
                "location": ultipro_location(item),
                "url": f"{base_url}/OpportunityDetail?opportunityId={item.get('Id')}",
                "posted": edge_iso(item.get("PostedDate")),
            })
        total = data.get("totalCount")
        offset += UKG_PAGE_SIZE
        if not opportunities or (total is not None and offset >= total) or offset >= UKG_MAX_JOBS:
            break
    return jobs


def scrape_paylocity(source):
    """Paylocity boards embed the full job list as window.pageData (JSON)."""
    token = source["token"]
    page = fetch_text(f"https://recruiting.paylocity.com/recruiting/jobs/All/{token}")
    data = extract_js_object(page, "window.pageData")
    if "Jobs" not in data:
        raise ValueError("no job data; page layout may have changed")
    jobs = []
    for item in data.get("Jobs", []):
        loc = item.get("JobLocation") or {}
        city, state = loc.get("City") or "", loc.get("State") or ""
        name = item.get("LocationName") or ""
        if city and state:
            location = (
                name if city.lower() in name.lower()
                else f"{name} - {city}, {state}".strip(" -")
            )
        else:
            location = name
        jobs.append({
            "company": source["name"],
            "title": item.get("JobTitle", ""),
            "location": location,
            "url": f"https://recruiting.paylocity.com/recruiting/jobs/Details/{item.get('JobId')}",
            "posted": edge_iso(item.get("PublishedDate")),
        })
    return jobs


SCRAPERS = {
    "greenhouse": scrape_greenhouse,
    "smartrecruiters": scrape_smartrecruiters,
    "workday": scrape_workday,
    "neogov": scrape_neogov,
    "icims": scrape_icims,
    "ultipro": scrape_ultipro,
    "paylocity": scrape_paylocity,
}


def find_relevant(source, found):
    """Apply the title and location filters, looking up unclear locations.

    Also returns the URLs of postings whose location lookup failed.
    """
    relevant, unresolved = [], set()
    for job in found:
        if not is_it_job(job["title"]):
            continue
        try:
            if source["type"] == "workday" and not job["posted"]:
                backfill_workday_date(source, job)
            elif source["type"] == "icims" and not job["location"]:
                job["location"] = json_ld_location(
                    fetch_text(job["url"] + "?in_iframe=1")
                )
        except FETCH_ERRORS as exc:
            print(f"  ! {source['name']}: no detail for {job['title']}: {exc}")
            unresolved.add(job["url"])
        job.pop("external_path", None)
        # "local" sources name buildings, not cities (e.g. "County Courthouse").
        if source.get("local") or is_relevant_location(job["location"]):
            relevant.append(job)
    return relevant, unresolved


def carry_over(source, previous, today):
    """Last good results for a failed source, until they are STALE_DAYS old."""
    cutoff = (today - timedelta(days=STALE_DAYS)).isoformat()
    return [
        job for job in previous
        if job.get("company") == source["name"]
        and job.get("seen", "") >= cutoff
        and is_it_job(job.get("title"))
        and (source.get("local") or is_relevant_location(job.get("location")))
    ]


def load_previous():
    try:
        data = json.loads(OUT_PATH.read_text())
    except (OSError, ValueError):
        return []
    updated = (data.get("lastUpdated") or "")[:10]
    return [{**job, "seen": job.get("seen") or updated} for job in data.get("jobs", [])]


def collect(previous):
    sources = json.loads(SOURCES_PATH.read_text())["sources"]
    today = datetime.now(timezone.utc).date()
    first_dates = {j.get("url"): j.get("posted") for j in previous}
    all_jobs, failed = [], []
    for source in sources:
        try:
            scraper = SCRAPERS[source["type"]]
            found = scraper(source)
        except (KeyError, *FETCH_ERRORS) as exc:
            kept = carry_over(source, previous, today)
            # "::warning::" surfaces the failure on the GitHub Actions run page.
            print(f"::warning::{source['name']} failed ({exc}); kept {len(kept)} earlier jobs")
            failed.append(source["name"])
            all_jobs.extend(kept)
            continue
        relevant, unresolved = find_relevant(source, found)
        for job in relevant:
            # Keep relative ("2 weeks ago") dates from drifting run to run.
            if job.pop("approx_date", False):
                job["posted"] = first_dates.get(job["url"]) or job["posted"]
            job["seen"] = today.isoformat()
        # A posting we could not look up keeps its earlier entry, if any.
        found_urls = {j["url"] for j in relevant}
        relevant += [
            j for j in carry_over(source, previous, today)
            if j["url"] in unresolved - found_urls
        ]
        print(f"  {source['name']}: {len(found)} postings -> {len(relevant)} IT matches")
        all_jobs.extend(relevant)
    if len(failed) == len(sources):
        raise SystemExit("Every source failed; leaving jobs.json untouched.")
    return all_jobs, failed


def dedup(jobs):
    seen = set()
    out = []
    for job in jobs:
        key = (job.get("company"), job.get("title"), job.get("url"))
        if key not in seen:
            seen.add(key)
            out.append(job)
    return out


def main():
    print("Scraping job sources...")
    jobs, failed = collect(load_previous())
    jobs = dedup(jobs)
    jobs.sort(key=lambda j: (j.get("posted") or "", j.get("title") or ""), reverse=True)
    result = {
        "lastUpdated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "failedSources": failed,
        "jobs": jobs,
    }
    OUT_PATH.write_text(json.dumps(result, indent=2) + "\n")
    print(f"Wrote {len(jobs)} jobs to {OUT_PATH.name}")


if __name__ == "__main__":
    main()
