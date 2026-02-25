#!/usr/bin/env python3
"""
Google Business Profile Scraper — powered by parse.bot
--------------------------------------------------------
parse.bot reverse-engineers the underlying network requests
(no headless browser needed) and gives you a private API endpoint.

SETUP (one-time, in your browser):
  1. Go to https://parse.bot and sign in
  2. Click "New Chat"
  3. Paste a Google Business search URL, e.g.:
       https://www.google.com/search?q=coffee+shops+toronto+ontario&tbm=lcl
  4. In plain English, tell it what to extract:
       "Extract each business listing: name, address, phone number,
        website, star rating, review count, category, hours of operation,
        and the direct Google Maps link."
  5. Once the scraper is generated, go to the API tab
  6. Copy your SCRAPER_ID and API_KEY — paste them below.

HOW IT WORKS:
  - parse.bot builds a browserless scraper at the HTTP/network layer
  - ~10-100x faster than Selenium/Playwright, fractions of a cent per call
  - Handles cookies, CSRF tokens, and anti-bot measures automatically
  - Returns clean structured JSON you just iterate over
"""

import asyncio
import aiohttp
import csv
import json
import time
import urllib.parse
from dataclasses import dataclass, asdict, field
from typing import List, Optional

# ─────────────────────────────────────────────
#  Config — fill these in after parse.bot setup
# ─────────────────────────────────────────────

PARSE_BOT_API_KEY  = "ff29d069-d527-42a4-b734-6632d2e860a2"        # From parse.bot dashboard
PARSE_BOT_SCRAPER_ID = "6b2da18b-85f2-4c87-91e0-33d2fb416a9d"  # From parse.bot → API tab

API_ENDPOINT = f"https://api.parse.bot/v1/scrapers/{PARSE_BOT_SCRAPER_ID}/run"

# ─────────────────────────────────────────────
#  Data model
# ─────────────────────────────────────────────

@dataclass
class GBPListing:
    name: str         = ""
    category: str     = ""
    address: str      = ""
    phone: str        = ""
    website: str      = ""
    rating: str       = ""
    review_count: str = ""
    hours: str        = ""
    maps_url: str     = ""
    search_query: str = ""   # track which query this came from
    raw: dict         = field(default_factory=dict, repr=False)

    @classmethod
    def from_parse_response(cls, data: dict, query: str) -> "GBPListing":
        """
        Map parse.bot JSON output → GBPListing.
        Key names depend on what you told parse.bot to extract —
        adjust the .get() keys to match your scraper's output.
        """
        return cls(
            name         = data.get("name", data.get("business_name", "")),
            category     = data.get("category", data.get("type", "")),
            address      = data.get("address", data.get("location", "")),
            phone        = data.get("phone", data.get("phone_number", "")),
            website      = data.get("website", data.get("url", "")),
            rating       = str(data.get("rating", data.get("stars", ""))),
            review_count = str(data.get("review_count", data.get("reviews", ""))),
            hours        = data.get("hours", data.get("hours_of_operation", "")),
            maps_url     = data.get("maps_url", data.get("google_maps_link", "")),
            search_query = query,
            raw          = data,
        )


# ─────────────────────────────────────────────
#  Build search URLs
# ─────────────────────────────────────────────

def build_google_business_url(query: str, location: str, page: int = 0) -> str:
    """
    Constructs a Google local search URL.
    `tbm=lcl` targets the local/business results panel.
    `start` paginates (0, 10, 20 ...).
    """
    params = {
        "q":    f"{query} {location}",
        "tbm":  "lcl",
        "start": page * 10,
    }
    return "https://www.google.com/search?" + urllib.parse.urlencode(params)


# ─────────────────────────────────────────────
#  parse.bot API caller
# ─────────────────────────────────────────────

async def call_parse_bot(
    session: aiohttp.ClientSession,
    target_url: str,
    query: str,
    retries: int = 3,
) -> List[GBPListing]:
    """
    POST to your parse.bot scraper endpoint with the target URL as a variable.
    parse.bot's AI scraper fetches the page at the network layer and returns JSON.
    """
    headers = {
        "Authorization": f"Bearer {PARSE_BOT_API_KEY}",
        "Content-Type":  "application/json",
    }
    payload = {
        "variables": {
            "url": target_url,
            # Optional: pass extra variables your parse.bot scraper expects
            # "location": location,
            # "page": page_number,
        }
    }

    for attempt in range(1, retries + 1):
        try:
            async with session.post(API_ENDPOINT, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    # parse.bot returns either a list or {"results": [...]}
                    raw_results = data if isinstance(data, list) else data.get("results", [data])
                    return [GBPListing.from_parse_response(r, query) for r in raw_results if r]

                elif resp.status == 429:
                    wait = 2 ** attempt
                    print(f"  [!] Rate limited. Waiting {wait}s...")
                    await asyncio.sleep(wait)

                else:
                    text = await resp.text()
                    print(f"  [!] HTTP {resp.status}: {text[:200]}")
                    return []

        except asyncio.TimeoutError:
            print(f"  [!] Timeout on attempt {attempt}/{retries}")

        except Exception as e:
            print(f"  [!] Error on attempt {attempt}: {e}")

    return []


# ─────────────────────────────────────────────
#  Main scraper
# ─────────────────────────────────────────────

async def scrape_google_business(
    queries: List[str],
    location: str,
    pages_per_query: int = 3,         # each page = ~10 listings → 3 pages = ~30 per query
    concurrency: int = 3,             # parallel parse.bot calls
    output_csv: str = "gbp_results.csv",
    output_json: str = "gbp_results.json",
    delay_between_calls: float = 0.5, # polite delay (parse.bot handles anti-bot, but still)
):
    """
    Scrape Google Business Profiles for multiple queries across multiple pages.

    Args:
        queries           : List of business types, e.g. ["dentist", "gym", "pharmacy"]
        location          : Target city/region, e.g. "Toronto, Ontario"
        pages_per_query   : Pages of results to pull per query (10 listings/page)
        concurrency       : Number of simultaneous API calls
        output_csv        : CSV export path
        output_json       : JSON export path
        delay_between_calls: Seconds between requests (reduces rate-limit risk)
    """
    # Build all (url, query) pairs up front
    jobs = []
    for q in queries:
        for page in range(pages_per_query):
            url = build_google_business_url(q, location, page)
            jobs.append((url, q))

    print(f"\n[*] parse.bot scraper for Google Business Profiles")
    print(f"    Location  : {location}")
    print(f"    Queries   : {queries}")
    print(f"    Total jobs: {len(jobs)}  ({pages_per_query} pages × {len(queries)} queries)")
    print(f"    Est. yield: ~{len(jobs) * 10} listings\n")

    semaphore = asyncio.Semaphore(concurrency)
    all_results: List[GBPListing] = []

    async def bounded_call(url: str, query: str, idx: int):
        async with semaphore:
            print(f"[{idx:>3}/{len(jobs)}] {query!r} p{idx} → {url[:70]}")
            listings = await call_parse_bot(session, url, query)
            print(f"         └─ Got {len(listings)} listings")
            await asyncio.sleep(delay_between_calls)
            return listings

    connector = aiohttp.TCPConnector(limit=concurrency)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [bounded_call(url, q, i+1) for i, (url, q) in enumerate(jobs)]
        results_nested = await asyncio.gather(*tasks)

    for batch in results_nested:
        all_results.extend(batch)

    # Deduplicate by name + address
    seen = set()
    deduped = []
    for r in all_results:
        key = (r.name.lower().strip(), r.address.lower().strip())
        if key not in seen:
            seen.add(key)
            deduped.append(r)

    print(f"\n[+] Total collected : {len(all_results)}")
    print(f"[+] After dedup     : {len(deduped)}")

    # Export
    if deduped:
        rows = [asdict(r) for r in deduped]
        # Drop the raw field from CSV (keep in JSON)
        csv_rows = [{k: v for k, v in row.items() if k != "raw"} for row in rows]

        with open(output_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=csv_rows[0].keys())
            writer.writeheader()
            writer.writerows(csv_rows)

        with open(output_json, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2, ensure_ascii=False)

        print(f"\n[✓] CSV  saved → {output_csv}")
        print(f"[✓] JSON saved → {output_json}")

    return deduped


# ─────────────────────────────────────────────
#  Entry point — edit to your needs
# ─────────────────────────────────────────────

if __name__ == "__main__":
    asyncio.run(
        scrape_google_business(
            queries           = ["coffee shop", "gym", "dentist", "pharmacy"],
            location          = "Toronto, Ontario",
            pages_per_query   = 3,       # ~30 listings per query
            concurrency       = 3,       # parallel parse.bot API calls
            output_csv        = "gbp_results.csv",
            output_json       = "gbp_results.json",
            delay_between_calls = 0.5,
        )
    )
