"""
multi_source_connector.py
Aggregates hackathons / internships / competitions from several sources
into one normalized JSON file (all_listings.json) that dashboard.html
renders as a filterable board.

RUN THIS LOCALLY, NOT IN A SANDBOX WITH RESTRICTED NETWORK ACCESS.
Needs outbound HTTPS to: unstop.com, devpost.com, kaggle.com (with your API
creds), internshala.com, topcoder.com, codechef.com, devfolio.co.

Usage:
    pip install requests beautifulsoup4
    python multi_source_connector.py
Output:
    all_listings.json  (schema documented in normalize_* functions below)

-----------------------------------------------------------------------
HONEST STATUS OF EACH SOURCE (read this before trusting the output)
-----------------------------------------------------------------------
- Unstop      : REAL but UNDOCUMENTED internal API. Can 403 / change shape
                without notice. Your original logic, unchanged.
- Devpost     : REAL public JSON endpoint (devpost.com/api/hackathons) -
                it's the same endpoint Devpost's own site calls to render
                its listing pages, no auth, no JS rendering needed. Also
                undocumented officially, but stable and widely relied on.
- Kaggle      : REAL, OFFICIAL, documented API - but CONFIRMED FROM A REAL
                RUN that calling the raw REST endpoint by hand (basic auth
                over requests.get) now gets 400 Bad Request. Fixed to use
                the official `kaggle` python package instead (pip install
                kaggle), which handles Kaggle's current auth contract.
                Same credential sources as before: ~/.kaggle/kaggle.json or
                KAGGLE_USERNAME/KAGGLE_KEY env vars.
- Internshala : NO internal JSON API. Listings pages are plain server-
                rendered HTML though (no JS required), so a normal HTML
                scrape is realistic. Still fragile: if Internshala changes
                their markup/class names, the selectors below need updating.
- Topcoder    : REAL, OFFICIAL, DOCUMENTED public API (api.topcoder.com/v5).
                No auth needed to read open challenges. On a real run this
                hit a transient 503 (server briefly down/overloaded, not a
                broken endpoint) - now retries with backoff before giving
                up. Still the most trustworthy addition in this file.
- CodeChef    : REAL endpoint their own site calls to render the contest
                list, undocumented officially. CONFIRMED WORKING on a real
                run (5 results). Can still change shape without notice,
                same trust tier as Unstop/Devpost.
- Devfolio    : Attempted GraphQL endpoint, guessed from how Devfolio's
                frontend likely works. CONFIRMED FROM A REAL RUN: 404, not
                a GraphQL error - meaning the endpoint URL itself is wrong,
                not just the query shape. DISABLED BY DEFAULT
                (fetch_devfolio(enabled=False)) rather than left guessing
                further. To fix it yourself: open devfolio.co, DevTools ->
                Network, capture the real POST request their frontend
                makes, then enable it with the corrected URL/query.
- data.gov.in : Dataset CATALOG (OGD platform), not a live "hackathons
                near you" feed. Stub only, needs resource_id + api key.

DROPPED, and why (unchanged from before, plus new additions):
- LeetCode (alfa-leetcode-api): HTTP 429 on a real run, unreliable free-tier
  deployment with no SLA.
- NASA Space Apps: no real API, JS-rendered, plain requests see nothing.
- IEEE DataPort: same problem as NASA - JS-rendered.
- HackerEarth challenges: the public challenge-listing page is a React app
  that fetches its data client-side after load. A plain requests.get() gets
  an empty shell, same dead end as NASA/IEEE. Would need a headless browser
  (Playwright/Selenium) to be worth adding - out of scope for this
  lightweight, no-browser script.
- MLH (Major League Hacking): mlh.io event pages are increasingly rendered
  client-side and there's no stable public JSON endpoint I could verify
  from a live run. Included below ONLY as a disabled stub with a clear
  "verify this yourself" warning - do not trust it blindly, and don't wire
  it into the main run loop until you've confirmed it against a live
  Network-tab capture.
- IIT / IISc institute-run internship programs (IITB SURGE, IITK SURP,
  IISc SRFP, etc.): these are static, seasonal (open ~1-2 months/year),
  and every institute uses different HTML with no shared structure. There
  is no realistic single connector for this - you'd be maintaining 5-6
  fragile one-off scrapers for a handful of weeks of listings per year.
  Not included as code; a plain reference list of direct URLs is more
  useful than a fake "automated" feed here, see IIT_PROGRAM_LINKS below.
- AICTE Internship Portal / PM Internship Scheme (government portals):
  full listing details sit behind login/OTP flows for most use cases.
  Not included - would misrepresent what's actually reachable without auth.
-----------------------------------------------------------------------
"""

import json
import os
import time
from datetime import datetime, timezone
from dotenv import load_dotenv

import requests
load_dotenv()
try:
    from bs4 import BeautifulSoup
    HAVE_BS4 = True
except ImportError:
    HAVE_BS4 = False


# ---------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------

UA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def base_record(**kwargs):
    """Common schema every source normalizes into."""
    rec = {
        "type": None,          # "hackathon" | "internship" | "competition"
        "title": None,
        "organisation": None,
        "deadline": None,      # ISO date string or None
        "start_date": None,
        "location": None,
        "eligibility": None,
        "stipend": None,       # dict or None
        "url": None,
        "source": None,        # "unstop" | "devpost" | "kaggle" | "internshala"
                                # | "topcoder" | "codechef" | "devfolio"
                                # | "data_gov_in"
        "fetched_at": now_iso(),
        "raw_id": None,
    }
    rec.update(kwargs)
    return rec


# ---------------------------------------------------------------------
# 1. Unstop  (your original connector, logic unchanged)
# ---------------------------------------------------------------------

UNSTOP_BASE_URL = "https://unstop.com/api/public/opportunity/search-result"
UNSTOP_CATEGORY_MAP = {
    "hackathon": "hackathons",
    "internship": "internships",
    "competition": "competitions",
}


def fetch_unstop(category: str, max_pages: int = 3, per_page: int = 15, delay: float = 1.0):
    if category not in UNSTOP_CATEGORY_MAP:
        raise ValueError(f"Unknown category '{category}'")

    opp_value = UNSTOP_CATEGORY_MAP[category]
    results = []

    for page in range(1, max_pages + 1):
        params = {"opportunity": opp_value, "page": page, "per_page": per_page, "oppstatus": "open"}
        try:
            resp = requests.get(UNSTOP_BASE_URL, headers=UA_HEADERS, params=params, timeout=15)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"[unstop:{category}] request failed on page {page}: {e}")
            break

        try:
            payload = resp.json()
        except ValueError:
            print(f"[unstop:{category}] non-JSON response on page {page}, stopping.")
            break

        items = (payload.get("data") or {}).get("data") or []
        if not items:
            break

        for item in items:
            results.append(normalize_unstop(item, category))

        page_count = (payload.get("data") or {}).get("page_count", 1)
        if page >= page_count:
            break
        time.sleep(delay)

    return results


def normalize_unstop(item: dict, category: str) -> dict:
    regn = item.get("regnRequirements") or {}
    address = item.get("address_with_country_logo") or {}
    job_detail = item.get("jobDetail") or {}
    eligibility_tags = [f["name"] for f in (item.get("filters") or []) if f.get("type") == "eligible"]

    return base_record(
        type=category,
        title=item.get("title"),
        organisation=(item.get("organisation") or {}).get("name"),
        deadline=regn.get("end_regn_dt") or item.get("end_date"),
        start_date=regn.get("start_regn_dt"),
        location=item.get("region") or address.get("city") or "online",
        eligibility=", ".join(eligibility_tags) if eligibility_tags else None,
        stipend={
            "min": job_detail.get("min_salary"),
            "max": job_detail.get("max_salary"),
            "paid": job_detail.get("paid_unpaid"),
        } if category == "internship" else None,
        url=item.get("seo_url") or f"https://unstop.com/{item.get('public_url', '')}",
        source="unstop",
        raw_id=item.get("id"),
    )


# ---------------------------------------------------------------------
# 2. Devpost  (real public JSON endpoint - the site's own frontend API)
# ---------------------------------------------------------------------

DEVPOST_BASE_URL = "https://devpost.com/api/hackathons"


def fetch_devpost(max_pages: int = 3, status: str = "open", delay: float = 1.0):
    results = []

    for page in range(1, max_pages + 1):
        params = {"page": page, "status[]": status}
        try:
            resp = requests.get(DEVPOST_BASE_URL, headers=UA_HEADERS, params=params, timeout=15)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"[devpost] request failed on page {page}: {e}")
            break

        try:
            payload = resp.json()
        except ValueError:
            print(f"[devpost] non-JSON response on page {page}, stopping.")
            break

        hackathons = payload.get("hackathons") or []
        if not hackathons:
            break

        for item in hackathons:
            results.append(normalize_devpost(item))

        meta = payload.get("meta") or {}
        total_count = meta.get("total_count")
        if total_count is not None and page * 20 >= total_count:
            break
        time.sleep(delay)

    return results


def normalize_devpost(item: dict) -> dict:
    themes = item.get("themes") or []
    theme_names = ", ".join(t.get("name", "") for t in themes if isinstance(t, dict)) or None

    return base_record(
        type="hackathon",
        title=item.get("title"),
        organisation=item.get("organization_name") or "Devpost",
        deadline=item.get("submission_period_dates") or item.get("time_left_to_submission"),
        start_date=None,
        location="online" if item.get("displayed_location", {}).get("location") is None
                  else item.get("displayed_location", {}).get("location"),
        eligibility=theme_names,
        stipend=None,
        url=item.get("url"),
        source="devpost",
        raw_id=item.get("id"),
    )


# ---------------------------------------------------------------------
# 3. Kaggle  (official API - needs credentials)
# ---------------------------------------------------------------------

KAGGLE_FIX_NOTE = ("CONFIRMED FROM A REAL RUN: hitting the raw REST endpoint by hand "
                    "(basic auth over requests.get) returns 400 Bad Request. Kaggle's "
                    "own API has tightened/changed what it expects, and reverse-"
                    "engineering that by hand isn't worth it when they ship an "
                    "official client. Fix: pip install kaggle.")


def fetch_kaggle(max_results: int = 30):
    username = os.environ.get("KAGGLE_USERNAME")
    key = os.environ.get("KAGGLE_KEY")

    if not username or not key:
        kaggle_json = os.path.expanduser("~/.kaggle/kaggle.json")
        if os.path.exists(kaggle_json):
            with open(kaggle_json) as f:
                creds = json.load(f)
            username, key = creds.get("username"), creds.get("key")

    if not username or not key:
        print("[kaggle] no credentials found, skipping "
              "(set KAGGLE_USERNAME/KAGGLE_KEY or ~/.kaggle/kaggle.json)")
        return []

    try:
        from kaggle.api.kaggle_api_extended import KaggleApi
    except ImportError:
        print(f"[kaggle] {KAGGLE_FIX_NOTE}")
        print("[kaggle] `kaggle` package isn't installed - run "
              "`pip install kaggle` to enable this source. Skipping.")
        return []

    try:
        api = KaggleApi()
        api.authenticate()  # picks up the same env vars / kaggle.json
        comps = api.competitions_list(sort_by="latestDeadline")
    except Exception as e:
        print(f"[kaggle] official client call failed: {e}")
        return []

    return [normalize_kaggle_obj(c) for c in comps[:max_results]]


def normalize_kaggle_obj(c) -> dict:
    """The official kaggle package returns Competition objects, not raw
    dicts - same fields, different access pattern than normalize_kaggle."""
    reward = getattr(c, "reward", None)
    return base_record(
        type="competition",
        title=getattr(c, "title", None),
        organisation="Kaggle",
        deadline=str(getattr(c, "deadline", "")) or None,
        start_date=str(getattr(c, "enabledDate", "")) or None,
        location="online",
        eligibility=getattr(c, "category", None),
        stipend={"min": None, "max": reward, "paid": bool(reward)},
        url=getattr(c, "url", None),
        source="kaggle",
        raw_id=getattr(c, "ref", None),
    )


# ---------------------------------------------------------------------
# 4. Internshala  (no JSON API, but plain server-rendered HTML)
# ---------------------------------------------------------------------

INTERNSHALA_URL = "https://internshala.com/internships/page-{page}"


def fetch_internshala(max_pages: int = 3, delay: float = 1.0):
    if not HAVE_BS4:
        print("[internshala] beautifulsoup4 not installed - run "
              "`pip install beautifulsoup4` to enable this source. Skipping.")
        return []

    results = []
    for page in range(1, max_pages + 1):
        url = INTERNSHALA_URL.format(page=page)
        try:
            resp = requests.get(url, headers=UA_HEADERS, timeout=15)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"[internshala] request failed on page {page}: {e}")
            break

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select("div.individual_internship")
        if not cards:
            print(f"[internshala] no listing cards found on page {page} - "
                  f"markup has likely changed, selectors need updating.")
            break

        for card in cards:
            results.append(normalize_internshala(card))

        time.sleep(delay)

    return results


def normalize_internshala(card) -> dict:
    def text_or_none(selector):
        el = card.select_one(selector)
        return el.get_text(strip=True) if el else None

    title = text_or_none("h3.job-internship-name") or text_or_none("a.job-title-href")
    org = text_or_none("p.company-name")
    location = text_or_none("p.locations") or text_or_none("a.location_link")
    stipend_text = text_or_none("span.stipend")
    link_el = card.select_one("a.job-title-href") or card.select_one("a")
    link = link_el.get("href") if link_el else None
    if link and link.startswith("/"):
        link = f"https://internshala.com{link}"

    return base_record(
        type="internship",
        title=title,
        organisation=org,
        deadline=None,
        location=location or "India",
        eligibility=None,
        stipend={"min": None, "max": None, "paid": None, "text": stipend_text} if stipend_text else None,
        url=link,
        source="internshala",
        raw_id=link,
    )


# ---------------------------------------------------------------------
# 5. Topcoder  (REAL, OFFICIAL, DOCUMENTED public API - v5)
# ---------------------------------------------------------------------

TOPCODER_BASE_URL = "https://api.topcoder.com/v5/challenges"


def fetch_topcoder(max_pages: int = 3, per_page: int = 50, status: str = "Active",
                    delay: float = 1.0, max_retries: int = 3):
    """
    This is Topcoder's actual documented public API (v5). Reading open
    challenges needs no auth token at all. Of everything added in this
    file, this is the one you can trust the most - closer to Kaggle's
    tier than to the "internal, undocumented" tier of Unstop/Devpost.

    CONFIRMED FROM A REAL RUN: got a 503 Service Temporarily Unavailable.
    That's Topcoder's server being briefly down/overloaded, not a broken
    endpoint or wrong params - so this retries with backoff instead of
    giving up on the first failure.
    """
    results = []

    for page in range(1, max_pages + 1):
        params = {"status": status, "page": page, "perPage": per_page}
        resp = None
        for attempt in range(1, max_retries + 1):
            try:
                resp = requests.get(TOPCODER_BASE_URL, headers=UA_HEADERS, params=params, timeout=15)
                if resp.status_code in (502, 503, 504):
                    print(f"[topcoder] got {resp.status_code} on page {page}, "
                          f"attempt {attempt}/{max_retries} - retrying after backoff...")
                    time.sleep(delay * attempt * 2)
                    continue
                resp.raise_for_status()
                break
            except requests.RequestException as e:
                print(f"[topcoder] request failed on page {page}, attempt {attempt}/{max_retries}: {e}")
                if attempt == max_retries:
                    resp = None
                time.sleep(delay * attempt)

        if resp is None or resp.status_code != 200:
            print(f"[topcoder] giving up on page {page} after {max_retries} attempts "
                  f"(server may just be down right now - try again later).")
            break

        try:
            items = resp.json()
        except ValueError:
            print(f"[topcoder] non-JSON response on page {page}, stopping.")
            break

        if not items:
            break

        for item in items:
            results.append(normalize_topcoder(item))

        if len(items) < per_page:
            break
        time.sleep(delay)

    return results


def normalize_topcoder(item: dict) -> dict:
    prizes = item.get("prizeSets") or []
    total_prize = None
    for p in prizes:
        if p.get("type") == "placement":
            amounts = [pr.get("value") for pr in (p.get("prizes") or []) if pr.get("value")]
            if amounts:
                total_prize = sum(amounts)

    return base_record(
        type="competition",
        title=item.get("name"),
        organisation="Topcoder",
        deadline=item.get("registrationEndDate") or item.get("submissionEndDate"),
        start_date=item.get("startDate"),
        location="online",
        eligibility=item.get("track"),
        stipend={"min": None, "max": total_prize, "paid": bool(total_prize)},
        url=f"https://www.topcoder.com/challenges/{item.get('id')}" if item.get("id") else None,
        source="topcoder",
        raw_id=item.get("id"),
    )


# ---------------------------------------------------------------------
# 6. CodeChef  (real endpoint the site itself calls, undocumented -
#    same trust tier as Unstop/Devpost)
# ---------------------------------------------------------------------

CODECHEF_URL = "https://www.codechef.com/api/list/contests/all"


def fetch_codechef():
    try:
        resp = requests.get(CODECHEF_URL, headers=UA_HEADERS, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as e:
        print(f"[codechef] request failed: {e}")
        return []
    except ValueError:
        print("[codechef] non-JSON response, stopping.")
        return []

    results = []
    # CodeChef groups contests into future_contests / present_contests /
    # practice_contests - "future" + "present" are the ones worth showing.
    for bucket in ("future_contests", "present_contests"):
        for item in payload.get(bucket, []) or []:
            results.append(normalize_codechef(item))

    return results


def normalize_codechef(item: dict) -> dict:
    return base_record(
        type="competition",
        title=item.get("contest_name"),
        organisation="CodeChef",
        deadline=item.get("contest_end_date_iso") or item.get("contest_end_date"),
        start_date=item.get("contest_start_date_iso") or item.get("contest_start_date"),
        location="online",
        eligibility=None,
        stipend=None,
        url=f"https://www.codechef.com/{item.get('contest_code')}" if item.get("contest_code") else None,
        source="codechef",
        raw_id=item.get("contest_code"),
    )


# ---------------------------------------------------------------------
# 7. Devfolio  (BEST-EFFORT stub - GraphQL query shape is a guess, you
#    need to confirm it against a live Network-tab capture before this
#    is reliable)
# ---------------------------------------------------------------------

DEVFOLIO_GRAPHQL_URL = "https://api.devfolio.co/graphql"

# NOTE: this query is a best-effort reconstruction, not a confirmed-working
# one. Open devfolio.co in a browser, filter/browse hackathons, open
# DevTools -> Network -> find the request to api.devfolio.co/graphql, and
# copy the real query + variables here before relying on this.
DEVFOLIO_GRAPHQL_QUERY = """
query Hackathons($first: Int) {
  hackathons(first: $first) {
    edges {
      node {
        uuid
        name
        slug
        tagline
        startDate
        endDate
        applicationDeadline
        location
        online
      }
    }
  }
}
"""


def fetch_devfolio(first: int = 30, enabled: bool = False):
    """
    CONFIRMED FROM A REAL RUN: this returned 404, not a GraphQL error.
    A 404 means the endpoint URL itself is wrong (not just the query
    shape) - Devfolio's actual GraphQL path may be versioned, behind a
    different subdomain, or may have moved. Disabled by default
    (enabled=False) so it doesn't waste your time on every run.

    To fix: open devfolio.co in a browser, open DevTools -> Network,
    browse/filter hackathons, find the actual POST request Devfolio's
    frontend makes, copy its real URL + query + variables here, then
    call fetch_devfolio(enabled=True).
    """
    if not enabled:
        print("[devfolio] disabled by default - confirmed 404 on the guessed "
              "endpoint URL, needs a real capture from browser DevTools "
              "before it's worth enabling. See docstring.")
        return []

    try:
        resp = requests.post(
            DEVFOLIO_GRAPHQL_URL,
            headers={**UA_HEADERS, "Content-Type": "application/json"},
            json={"query": DEVFOLIO_GRAPHQL_QUERY, "variables": {"first": first}},
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as e:
        print(f"[devfolio] request failed: {e}")
        return []
    except ValueError:
        print("[devfolio] non-JSON response, stopping.")
        return []

    if "errors" in payload:
        print(f"[devfolio] GraphQL returned errors (query shape is likely "
              f"stale - see the note above DEVFOLIO_GRAPHQL_QUERY): "
              f"{payload['errors']}")
        return []

    edges = (((payload.get("data") or {}).get("hackathons") or {}).get("edges")) or []
    return [normalize_devfolio(e.get("node", {})) for e in edges]


def normalize_devfolio(item: dict) -> dict:
    return base_record(
        type="hackathon",
        title=item.get("name"),
        organisation="Devfolio",
        deadline=item.get("applicationDeadline"),
        start_date=item.get("startDate"),
        location="online" if item.get("online") else (item.get("location") or "unknown"),
        eligibility=item.get("tagline"),
        stipend=None,
        url=f"https://{item.get('slug')}.devfolio.co" if item.get("slug") else None,
        source="devfolio",
        raw_id=item.get("uuid"),
    )


# ---------------------------------------------------------------------
# 8. data.gov.in OGD - stub only (this is a dataset catalog, not a feed)
# ---------------------------------------------------------------------

def fetch_data_gov_in(resource_id: str = None, api_key: str = None):
    api_key = api_key or os.environ.get("DATA_GOV_IN_API_KEY")
    if not resource_id or not api_key:
        print("[data_gov_in] skipped - needs a specific resource_id + API "
              "key, this is a dataset catalog not a live opportunities feed")
        return []

    try:
        resp = requests.get(
            f"https://api.data.gov.in/resource/{resource_id}",
            params={"api-key": api_key, "format": "json", "limit": 50},
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as e:
        print(f"[data_gov_in] request failed: {e}")
        return []

    records = payload.get("records", [])
    return [
        base_record(
            type="competition",
            title=r.get("title") or r.get("name"),
            organisation=r.get("organisation") or "Government of India",
            deadline=r.get("deadline") or r.get("end_date"),
            location=r.get("state") or "India",
            url=r.get("url"),
            source="data_gov_in",
            raw_id=r.get("id"),
        )
        for r in records
    ]


# ---------------------------------------------------------------------
# Reference-only: institute internship programs that are NOT worth
# automating (static, seasonal, no shared schema). Direct links only -
# check each site's own dates each year rather than trusting a scraper.
# ---------------------------------------------------------------------

IIT_PROGRAM_LINKS = {
    "IIT Bombay SURGE": "https://www.surge.iitb.ac.in/",
    "IIT Kanpur SURP": "https://www.iitk.ac.in/dord/summer-research-fellowship-programme",
    "IIT Delhi Internship": "https://home.iitd.ac.in/internship.php",
    "IISc SRFP (Summer Research Fellowship)": "https://www.iisc.ac.in/summer-research-fellowship-programme/",
    "IIT Madras Internship": "https://internship.iitm.ac.in/",
}


# ---------------------------------------------------------------------
# Run everything
# ---------------------------------------------------------------------

def run_source(label, fn, *args, **kwargs):
    print(f"\n=== {label} ===")
    try:
        data = fn(*args, **kwargs)
    except Exception as e:
        print(f"  FAILED with an uncaught exception: {e!r}")
        return []
    if len(data) == 0:
        print(f"  -> 0 results. See this source's docstring above for why "
              f"that can legitimately happen (missing credentials, page "
              f"structure changed, no matching dataset, etc).")
    else:
        print(f"  -> {len(data)} results")
    return data


if __name__ == "__main__":
    all_results = []

    for cat in ["hackathon", "internship", "competition"]:
        all_results.extend(run_source(f"Unstop: {cat}", fetch_unstop, cat, max_pages=3))

    all_results.extend(run_source("Devpost hackathons", fetch_devpost, max_pages=3))
    all_results.extend(run_source("Kaggle competitions", fetch_kaggle))
    all_results.extend(run_source("Internshala internships", fetch_internshala, max_pages=3))
    all_results.extend(run_source("Topcoder challenges", fetch_topcoder, max_pages=3))
    all_results.extend(run_source("CodeChef contests", fetch_codechef))
    all_results.extend(run_source("Devfolio hackathons (best-effort, verify query shape)", fetch_devfolio))
    all_results.extend(run_source("data.gov.in (stub - needs resource_id + api key)", fetch_data_gov_in))

    per_source = {}
    for r in all_results:
        per_source[r["source"]] = per_source.get(r["source"], 0) + 1

    print(f"\n{'='*60}")
    print(f"TOTAL: {len(all_results)} listings across {len(per_source)} sources")
    for src, count in sorted(per_source.items()):
        print(f"  {src:20s} {count}")
    if len(all_results) == 0:
        print("\nNothing was fetched at all. Check your internet connection and "
              "that this machine can actually reach unstop.com, devpost.com, "
              "kaggle.com, internshala.com, topcoder.com, codechef.com, "
              "devfolio.co (corporate proxies/firewalls commonly block this).")
    print(f"{'='*60}")

    print(f"\nReference only (not auto-fetched - static/seasonal, check dates yourself):")
    for name, url in IIT_PROGRAM_LINKS.items():
        print(f"  {name:40s} {url}")

    output_filename = "all_listings.json"
    with open(output_filename, "w", encoding="utf-8") as f:
        json.dump(all_results, f, indent=2, ensure_ascii=False)
    print(f"\nSaved to {output_filename}")
    print("Open dashboard.html in the same folder (or serve this folder with "
          "`python -m http.server` and open it in a browser) to view it.")
