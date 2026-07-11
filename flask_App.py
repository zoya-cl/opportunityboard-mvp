"""
multi_source_connector.py
Aggregates hackathons / internships / competitions from several sources
into one normalized JSON file (all_listings.json) that dashboard.html
renders as a filterable board.

RUN THIS LOCALLY, NOT IN A SANDBOX WITH RESTRICTED NETWORK ACCESS.
Needs outbound HTTPS to: unstop.com, devpost.com, kaggle.com (with your API
creds), internshala.com.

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
- Kaggle      : REAL, OFFICIAL, documented API. Needs credentials in
                ~/.kaggle/kaggle.json or KAGGLE_USERNAME/KAGGLE_KEY env vars.
- Internshala : NO internal JSON API. Listings pages are plain server-
                rendered HTML though (no JS required), so a normal HTML
                scrape is realistic - unlike NASA/IEEE this doesn't need a
                headless browser. Still fragile: if Internshala changes
                their markup/class names, the selectors below need updating.
- data.gov.in : This is a dataset CATALOG (OGD platform), not a live
                "hackathons near you" feed. There is no generic endpoint
                that returns "open hackathons" - resource IDs are dataset-
                specific. Included as a stub that fetches one named
                resource if you supply a resource_id + api key; it will
                NOT return meaningful hackathon listings out of the box.

DROPPED from the previous version, and why:
- LeetCode (alfa-leetcode-api): got HTTP 429 (rate limited) on a real run -
  it's someone's free-tier deployment with no SLA, unreliable for this use.
- NASA Space Apps: no real API, the site is JS-rendered, plain requests
  can't see the challenge list at all.
- IEEE DataPort: same problem as NASA - JS-rendered, needs a headless
  browser to get anything, which is out of scope for a lightweight script.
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
        "source": None,        # "unstop" | "devpost" | "kaggle" | "internshala" | "data_gov_in"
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
    """
    Devpost's own site calls this exact endpoint to render its hackathon
    listing pages - no login, no API key, no JS rendering required.
    It's still not an officially documented product API, so field names
    could change without notice, same caveat as Unstop.
    """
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

def fetch_kaggle(max_results: int = 30):
    """
    Uses Kaggle's official API. Needs ~/.kaggle/kaggle.json (downloaded from
    kaggle.com/settings -> API -> Create New Token) OR env vars
    KAGGLE_USERNAME / KAGGLE_KEY.
    """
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
        resp = requests.get(
            "https://www.kaggle.com/api/v1/competitions/list",
            auth=(username, key),
            params={"group": "general", "category": "all", "sortBy": "latestDeadline"},
            timeout=15,
        )
        resp.raise_for_status()
        comps = resp.json()
    except requests.RequestException as e:
        print(f"[kaggle] request failed: {e}")
        return []

    return [normalize_kaggle(c) for c in comps[:max_results]]


def normalize_kaggle(item: dict) -> dict:
    return base_record(
        type="competition",
        title=item.get("title"),
        organisation="Kaggle",
        deadline=item.get("deadline"),
        start_date=item.get("enabledDate"),
        location="online",
        eligibility=item.get("category"),
        stipend={"min": None, "max": item.get("reward"), "paid": bool(item.get("reward"))},
        url=item.get("url"),
        source="kaggle",
        raw_id=item.get("ref"),
    )


# ---------------------------------------------------------------------
# 4. Internshala  (no JSON API, but plain server-rendered HTML - scrapable
#    with requests + BeautifulSoup, no headless browser needed)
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
        # Internshala renders each listing as a container with class
        # "individual_internship" as of last check. If this returns 0,
        # open the page in a browser, inspect a listing card, and update
        # the selectors below - same maintenance model as the Unstop
        # endpoint, just via HTML instead of JSON.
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
        deadline=None,  # not reliably present on the listing card itself
        location=location or "India",
        eligibility=None,
        stipend={"min": None, "max": None, "paid": None, "text": stipend_text} if stipend_text else None,
        url=link,
        source="internshala",
        raw_id=link,
    )


# ---------------------------------------------------------------------
# 5. data.gov.in OGD - stub only (this is a dataset catalog, not a feed)
# ---------------------------------------------------------------------

def fetch_data_gov_in(resource_id: str = None, api_key: str = None):
    """
    data.gov.in / event.data.gov.in are dataset catalogs, not opportunity
    feeds. There's no endpoint that returns "open hackathons" generically -
    you'd need to know the specific resource_id of a dataset someone has
    published (e.g. a state government's list of innovation challenges) and
    an API key from https://data.gov.in/user/register.

    This stub fetches ONE named resource if you provide both. Out of the
    box (no args) it returns [] rather than pretending to have real data.
    """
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
    # Field names vary per dataset - inspect `records[0]` yourself and adjust.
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
# Run everything
# ---------------------------------------------------------------------

def run_source(label, fn, *args, **kwargs):
    """Wraps a fetch_* call so one source failing never kills the whole run,
    and always prints a clear line saying what happened."""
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
              "kaggle.com, internshala.com (corporate proxies/firewalls "
              "commonly block this).")
    print(f"{'='*60}")

    output_filename = "all_listings.json"
    with open(output_filename, "w", encoding="utf-8") as f:
        json.dump(all_results, f, indent=2, ensure_ascii=False)
    print(f"\nSaved to {output_filename}")
    print("Open dashboard.html in the same folder (or serve this folder with "
          "`python -m http.server` and open it in a browser) to view it.")