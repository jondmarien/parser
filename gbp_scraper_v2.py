#!/usr/bin/env python3
"""
Google Business Profile (GBP) Scraper
======================================
Multi-provider scraper for local business listings (name, address, phone,
website, hours, ratings, etc.). Supports SerpApi (Google Maps), ParseBot, and
pluggable backends.

Setup:
  pip install aiohttp
  SerpApi:  export SERPAPI_KEY="your_key"
  ParseBot: export PARSE_API_KEY="your_key"  (optional, for provider=parsebot)

Usage:
  python gbp_scraper_v2.py --location "Austin Texas"
  python gbp_scraper_v2.py --location "Seattle Washington" --queries "coffee shops" "gyms" "dentists" --pages 2
  python gbp_scraper_v2.py --help
"""

import argparse
import asyncio
import csv
import json
import os
import re
import time
from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List, Optional

import aiohttp

# ─────────────────────────────────────────────────────────────
#  CONFIG — ParseBot provider only (ignored when using SerpApi)
# ─────────────────────────────────────────────────────────────

SCRAPER_ID = "6b2da18b-85f2-4c87-91e0-33d2fb416a9d"
API_KEY    = os.getenv("PARSE_API_KEY", "ff29d069-d527-42a4-b734-6632d2e860a2")
BASE_URL   = f"https://api.parse.bot/scraper/{SCRAPER_ID}"

# When True, log requests without calling the API (ParseBot only).
DRY_RUN: bool = True

# ─────────────────────────────────────────────────────────────
#  Data model — normalized GBP listing schema
# ─────────────────────────────────────────────────────────────

@dataclass
class GBPListing:
    cid: str              = ""
    place_id: str         = ""
    name: str             = ""
    category: str         = ""
    all_categories: str   = ""   # stored as comma-separated string for CSV
    status: str           = ""
    address: str          = ""
    neighborhood: str     = ""
    phone: str            = ""
    website: str          = ""
    star_rating: str      = ""
    review_count: str     = ""
    price_range: str      = ""
    hours: str            = ""   # stored as JSON string for CSV
    latitude: str         = ""
    longitude: str        = ""
    google_maps_link: str = ""
    source_query: str     = ""

    @classmethod
    def from_dict(cls, data: Dict[str, Any], query: str = "") -> "GBPListing":
        hours = data.get("hours") or {}
        if isinstance(hours, dict):
            hours_str = " | ".join(f"{d}: {t}" for d, t in hours.items()) if hours else ""
        else:
            # Allow providers that pass a preformatted hours string.
            hours_str = str(hours) if hours else ""

        cats = data.get("all_categories") or []
        if isinstance(cats, list):
            cats_str = ", ".join(cats)
        else:
            cats_str = str(cats) if cats else ""
        if not cats_str:
            cats_str = data.get("category", data.get("type", ""))

        gps = data.get("gps_coordinates") or {}
        latitude = data.get("latitude", gps.get("latitude", ""))
        longitude = data.get("longitude", gps.get("longitude", ""))

        place_id_val = data.get("place_id", "")
        gmaps = data.get("google_maps_link", "") or data.get("link", "")
        if not gmaps and place_id_val:
            gmaps = f"https://www.google.com/maps/search/?api=1&query_place_id={place_id_val}"

        cid_val = str(data.get("cid", "") or data.get("data_cid", ""))
        if not cid_val and gmaps and "cid=" in gmaps:
            m = re.search(r"cid=(\d+)", gmaps)
            if m:
                cid_val = m.group(1)

        status_val = data.get("status", "") or ""
        if not status_val and hours_str:
            status_val = hours_str.split(" | ")[0].strip() if " | " in hours_str else hours_str

        return cls(
            cid              = cid_val,
            place_id         = place_id_val,
            name             = data.get("name", data.get("title", "")),
            category         = data.get("category", data.get("type", "")),
            all_categories   = cats_str,
            status           = status_val,
            address          = data.get("address", "") or data.get("full_address", ""),
            neighborhood     = data.get("neighborhood", "") or "",
            phone            = data.get("phone", "") or "",
            website          = data.get("website", "") or "",
            star_rating      = str(data.get("star_rating", data.get("rating", "")) or ""),
            review_count     = str(data.get("review_count", data.get("reviews", "")) or ""),
            price_range      = data.get("price_range", data.get("price", "")) or "",
            hours            = hours_str,
            latitude         = str(latitude or ""),
            longitude        = str(longitude or ""),
            google_maps_link = gmaps,
            source_query     = query,
        )


# ─────────────────────────────────────────────────────────────
#  ParseBot provider client
# ─────────────────────────────────────────────────────────────

class ParseBotClient:
    def __init__(self, api_key: str, session: aiohttp.ClientSession):
        self.headers = {
            "X-API-Key": api_key,
        }
        self.session = session

    async def _get(self, endpoint: str, retries: int = 3, **params) -> Dict[str, Any]:
        url = f"{BASE_URL}/{endpoint}"

        if DRY_RUN:
            print(f"  [dry-run] GET {url}")
            print(f"           params={ {k: v for k, v in params.items() if v is not None} }")
            # Shape this like the unwrapped body the real API would return.
            return {
                "status": "dry_run",
                "total_results": 0,
                "listings": [],
            }

        for attempt in range(1, retries + 1):
            try:
                async with self.session.get(
                    url,
                    headers=self.headers,
                    params={k: v for k, v in params.items() if v is not None},
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as resp:
                    if resp.status == 200:
                        body = await resp.json()
                        # unwrap {"data": {...}} envelope if present
                        data = body.get("data", body)
                        try:
                            print(f"  [raw] {json.dumps(body)[:300]}")
                        except Exception:
                            # Fallback if body isn't JSON-serializable
                            pass
                        return data
                    elif resp.status == 429:
                        wait = 2 ** attempt
                        print(f"  [rate limit] waiting {wait}s...")
                        await asyncio.sleep(wait)
                    elif resp.status == 401:
                        raise ValueError("Invalid API key — check PARSE_API_KEY for provider=parsebot")
                    else:
                        text = await resp.text()
                        print(f"  [HTTP {resp.status}] {text[:120]}")
                        return {}
            except asyncio.TimeoutError:
                print(f"  [timeout] attempt {attempt}/{retries}")
            except Exception as e:
                print(f"  [error] {e}")
            await asyncio.sleep(1.5 * attempt)
        return {}

    async def search_and_detail(self, query: str, max_pages: int = 1) -> List[Dict]:
        """
        Best endpoint — returns fully enriched listings in one call.
        ~20 results per page × max_pages.
        """
        data = await self._get("search_and_detail", query=query, max_pages=max_pages)
        return data.get("listings", [])

    async def search_places(self, query: str, max_pages: int = 3) -> List[Dict]:
        """Lightweight search — returns basic info + CID for each listing."""
        data = await self._get("search_places", query=query, max_pages=max_pages)
        return data.get("listings", [])

    async def get_place_details(self, cid: str) -> Dict[str, Any]:
        """Enrich a single listing by CID — use when search_and_detail isn't enough."""
        return await self._get("get_place_details", cid=cid)


class SerpApiClient:
    """
    SerpApi provider using the Google Maps engine.
    Returns enriched local_results (search + details in one call).
    """

    BASE_URL = "https://serpapi.com/search"

    def __init__(self, api_key: str, session: aiohttp.ClientSession):
        self.api_key = api_key
        self.session = session

    async def _get(self, **params) -> Dict[str, Any]:
        query_params: Dict[str, Any] = {
            "api_key": self.api_key,
            "engine": "google_maps",
            "type": "search",
        }
        query_params.update({k: v for k, v in params.items() if v is not None})

        async with self.session.get(
            self.BASE_URL,
            params=query_params,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status == 200:
                return await resp.json()
            text = await resp.text()
            print(f"  [SerpApi HTTP {resp.status}] {text[:160]}")
            return {}

    async def search_and_detail(self, query: str, max_pages: int = 1) -> List[Dict]:
        all_results: List[Dict[str, Any]] = []
        for page in range(max_pages):
            start = page * 20  # Google Maps typically paginates in 20s
            data = await self._get(q=query, start=start)
            local_results = data.get("local_results", []) or []
            if not local_results:
                break
            all_results.extend(local_results)
        return all_results

    async def search_places(self, query: str, max_pages: int = 1) -> List[Dict]:
        # For SerpApi, local_results already contain rich details, so we
        # simply delegate to search_and_detail.
        return await self.search_and_detail(query, max_pages=max_pages)

    async def get_place_details(self, cid: str) -> Dict[str, Any]:
        # SerpApi can look up a specific place by data_id or place_id, but
        # for now we rely on the enriched search results and keep this as
        # a no-op to satisfy the interface.
        print("  [SerpApi] get_place_details is not implemented; use search_and_detail instead.")
        return {}


def get_gbp_provider(provider: str, api_key: str, session: aiohttp.ClientSession):
    """
    Factory for GBP data providers (SerpApi, ParseBot, etc.).
    Returns a client with search_and_detail, search_places, get_place_details.
    """
    provider_normalized = (provider or "parsebot").lower()

    if provider_normalized == "parsebot":
        return ParseBotClient(api_key, session)

    if provider_normalized == "serpapi":
        serpapi_key = os.getenv("SERPAPI_KEY", "")
        if not serpapi_key:
            raise ValueError("SERPAPI_KEY environment variable is required for provider='serpapi'")
        return SerpApiClient(serpapi_key, session)

    # Future: add concrete providers here, e.g.:
    # - "dataforseo" → DataForSEO Google Maps / Business Data client

    # Placeholder for future providers; we fail fast if an unknown provider
    # name is used so it's easy to spot misconfiguration.
    raise ValueError(f"Unknown GBP provider: {provider}")


# ─────────────────────────────────────────────────────────────
#  Orchestrator
# ─────────────────────────────────────────────────────────────

async def scrape(
    queries: List[str],
    max_pages_per_query: int = 3,
    concurrency: int = 3,
    mode: str = "search_and_detail",   # "search_and_detail" | "search_then_enrich"
    output_csv: str = "gbp_results.csv",
    output_json: str = "gbp_results.json",
    provider: str = "parsebot",
):
    """
    Scrape Google Business Profiles for a list of queries.

    Args:
        queries              : e.g. ["coffee shops toronto", "gyms toronto"]
        max_pages_per_query  : Pages per query (20 results/page)
        concurrency          : Parallel API calls
        mode                 : 
            "search_and_detail"  → single call per query, all details included (fast)
            "search_then_enrich" → search first, then fetch details per CID (slower, more control)
        output_csv           : Export path for CSV
        output_json          : Export path for JSON
        provider             : Backend (e.g. "serpapi", "parsebot")
    """

    estimated = len(queries) * max_pages_per_query * 20
    provider_label = "SerpApi (Google Maps)" if provider.lower() == "serpapi" else "ParseBot"
    w1, w2 = 18, 36
    total_dashes = 61
    def row(left: str, right: str) -> str:
        return f"  │ {left:<{w1}} │ {right:<{w2}} │"
    print()
    print("  ╭" + "─" * total_dashes + "╮")
    print(row("GBP Scraper", provider_label))
    print("  ├" + "─" * (w1 + 2) + "┼" + "─" * (w2 + 2) + "┤")
    print(row("Queries", str(len(queries))))
    print(row("Pages/query", f"{max_pages_per_query}  (~20/page)"))
    print(row("Mode", mode))
    print(row("Est. yield", f"~{estimated}"))
    print("  ╰" + "─" * (w1 + 2) + "┴" + "─" * (w2 + 2) + "╯")
    print()

    semaphore = asyncio.Semaphore(concurrency)
    all_listings: List[GBPListing] = []
    start_time = time.perf_counter()

    connector = aiohttp.TCPConnector(limit=concurrency, ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        client = get_gbp_provider(provider, API_KEY, session)

        # ── Mode 1: search_and_detail (one call per query) ──────────
        if mode == "search_and_detail":
            async def run_query(q: str, idx: int):
                async with semaphore:
                    q_start = time.perf_counter()
                    raw = await client.search_and_detail(q, max_pages=max_pages_per_query)
                    listings = [GBPListing.from_dict(r, query=q) for r in raw]
                    elapsed = time.perf_counter() - q_start
                    n = len(listings)
                    sample = ", ".join(l.name for l in listings[:3]) if n else "(none)"
                    if n > 3:
                        sample += f" … +{n - 3} more"
                    print(f"  [{idx:>2}/{len(queries)}]  {q}")
                    print(f"       → {n} listings  ({elapsed:.1f}s)   {sample}")
                    return listings

            tasks = [run_query(q, i+1) for i, q in enumerate(queries)]
            results = await asyncio.gather(*tasks)
            for batch in results:
                all_listings.extend(batch)

        # ── Mode 2: search_places → get_place_details (per CID) ─────
        elif mode == "search_then_enrich":
            # Step A: collect all CIDs
            cid_queue: List[tuple[str, str]] = []   # (cid, source_query)
            for i, q in enumerate(queries, 1):
                print(f"  [{i:>2}/{len(queries)}]  search_places  {q}")
                raw = await client.search_places(q, max_pages=max_pages_per_query)
                for r in raw:
                    cid = str(r.get("cid", ""))
                    if cid:
                        cid_queue.append((cid, q))
                print(f"       → {len(raw)} CIDs collected")

            # Dedup CIDs across queries
            seen_cids = set()
            unique_cids = []
            for cid, q in cid_queue:
                if cid not in seen_cids:
                    seen_cids.add(cid)
                    unique_cids.append((cid, q))
            print(f"  Unique CIDs: {len(unique_cids)} — enriching…")
            print()

            # Step B: enrich each CID concurrently
            async def enrich(cid: str, query: str, idx: int):
                async with semaphore:
                    data = await client.get_place_details(cid)
                    return GBPListing.from_dict(data, query=query) if data else None

            tasks = [enrich(cid, q, i+1) for i, (cid, q) in enumerate(unique_cids)]
            results = await asyncio.gather(*tasks)
            all_listings = [r for r in results if r is not None]

    # ── Dedup by CID ────────────────────────────────────────────
    seen = set()
    deduped = []
    for listing in all_listings:
        key = listing.cid or listing.name.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(listing)

    total_elapsed = time.perf_counter() - start_time
    print()
    print("  ╭" + "─" * 58 + "╮")
    summary = f"  Collected  {len(all_listings):>4}   Deduped  {len(deduped):>4}   Time  {total_elapsed:.1f}s"
    print("  │  " + summary.ljust(54) + "  │")
    print("  ╰" + "─" * 58 + "╯")

    # ── Export ───────────────────────────────────────────────────
    if deduped:
        rows = [asdict(l) for l in deduped]

        with open(output_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

        with open(output_json, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2, ensure_ascii=False)

        print()
        print(f"  ✓  CSV   {output_csv}")
        print(f"  ✓  JSON  {output_json}")
    else:
        print()
        print("  !  No results to export.")

    return deduped


# ─────────────────────────────────────────────────────────────
#  Entry point — use --location and optional flags
# ─────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape Google Business Profile listings (SerpApi, ParseBot, etc.).",
    )
    parser.add_argument(
        "--location",
        default="Denver Colorado",
        metavar="PLACE",
        help="Location to search (e.g. 'Denver Colorado', 'Austin Texas'). Default: Denver Colorado",
    )
    parser.add_argument(
        "--queries",
        nargs="+",
        default=["coffee shops", "gyms"],
        metavar="Q",
        help="Query stems to combine with --location (e.g. 'coffee shops' 'gyms'). Default: coffee shops gyms",
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=1,
        metavar="N",
        help="Max pages per query (~20 listings/page; e.g. 5 => ~100 per query). Default: 1",
    )
    parser.add_argument(
        "--provider",
        choices=["serpapi", "parsebot"],
        default="serpapi",
        help="Data provider. Default: serpapi",
    )
    parser.add_argument(
        "--output-csv",
        default="gbp_results.csv",
        help="Output CSV path. Default: gbp_results.csv",
    )
    parser.add_argument(
        "--output-json",
        default="gbp_results.json",
        help="Output JSON path. Default: gbp_results.json",
    )
    args = parser.parse_args()

    location = args.location.strip()
    query_stems = [q.strip() for q in args.queries]
    queries = [f"{stem} {location}" for stem in query_stems]

    asyncio.run(scrape(
        queries=queries,
        max_pages_per_query=args.pages,
        concurrency=1,
        mode="search_and_detail",
        output_csv=args.output_csv,
        output_json=args.output_json,
        provider=args.provider,
    ))


if __name__ == "__main__":
    main()
