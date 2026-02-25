#!/usr/bin/env python3
"""
parse.bot API debug probe — run this first to inspect raw responses
Usage: uv run python gbp_debug.py
"""

import os, json, requests

API_KEY    = os.getenv("PARSE_API_KEY", "ff29d069-d527-42a4-b734-6632d2e860a2")
SCRAPER_ID = "6b2da18b-85f2-4c87-91e0-33d2fb416a9d"
BASE_URL   = f"https://api.parse.bot/scraper/{SCRAPER_ID}"

# Only pass X-API-Key — no Content-Type on GET requests
HEADERS = {"X-API-Key": API_KEY}

def call(endpoint, **params):
    url = f"{BASE_URL}/{endpoint}"
    print(f"\nGET {url}")
    print(f"Params: {params}")
    resp = requests.get(url, headers=HEADERS, params=params, timeout=60)
    print(f"Status : {resp.status_code}")
    print(f"Headers: {dict(resp.headers)}")
    try:
        data = resp.json()
        print(f"Body (pretty):")
        print(json.dumps(data, indent=2)[:2000])
        return data
    except Exception as e:
        print(f"Body (raw): {resp.text[:500]}")
        print(f"JSON parse error: {e}")
        return None

if __name__ == "__main__":
    print("=" * 60)
    print("TEST 1: search_places (1 page)")
    print("=" * 60)
    call("search_places", query="coffee shops toronto ontario", max_pages=1)

    print("\n" + "=" * 60)
    print("TEST 2: search_and_detail (1 page)")
    print("=" * 60)
    call("search_and_detail", query="coffee shops toronto ontario", max_pages=1)