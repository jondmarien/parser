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
  uv run python src/gbp_scraper_v2.py --location "Austin Texas"
  uv run python src/gbp_scraper_v2.py --location "Seattle Washington" --queries "coffee shops" "gyms" --provider playwright
  uv run python src/gbp_scraper_v2.py --help
"""

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

# Allow importing gbp_html_parser when run as src/gbp_scraper_v2.py from project root
_src_dir = Path(__file__).resolve().parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))
from gbp_html_parser import parse_local_results_html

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


# ─────────────────────────────────────────────────────────────
#  Playwright provider (Path A: browser → HTML → parse)
# ─────────────────────────────────────────────────────────────

def _search_url(query: str, start: int = 0) -> str:
    base = f"https://www.google.com/search?q={urllib.parse.quote(query)}&tbm=lcl"
    if start > 0:
        base += f"&start={start}"
    return base


def _maps_search_url(query: str) -> str:
    return f"https://www.google.com/maps/search/{urllib.parse.quote(query)}"


def _extract_place_ids_from_vt_urls(urls: List[str]) -> List[str]:
    """Extract /g/11xxx-style place IDs from maps/vt?pb=... request URLs."""
    seen: set = set()
    out: List[str] = []
    # pb param contains !2s%2Fg%2F11lv48k_kh (URL-encoded !2s/g/11lv48k_kh)
    for url in urls:
        for m in re.finditer(r"2s%2Fg%2F([A-Za-z0-9_-]+)", url):
            gid = m.group(1)
            if gid not in seen and len(gid) >= 6:
                seen.add(gid)
                out.append(gid)
    return out


def _clean_text(s: str) -> str:
    """Strip non-printable chars and normalize whitespace."""
    if not s:
        return ""
    s = "".join(c for c in s if c.isprintable() or c in "\n\t")
    return " ".join(s.split()).strip()


def _place_name_from_url(url: str) -> str:
    """Extract place name from Maps URL /place/Name+Here/ for display."""
    if not url or "/place/" not in url:
        return ""
    m = re.search(r"/place/([^/]+?)(?:/data=|\?)", url)
    if m:
        return urllib.parse.unquote_plus(m.group(1).replace("+", " ")).strip()[:80]
    return ""


async def _scrape_place_details_from_maps_page(page: Any, place_url: str) -> Dict[str, Any]:
    """
    Navigate to a Google Maps place URL and scrape the details panel.
    Returns a dict with keys that can be merged into a listing; empty strings when not found.
    """
    out: Dict[str, Any] = {
        "address": "",
        "phone": "",
        "website": "",
        "star_rating": "",
        "review_count": "",
        "hours": "",
        "status": "",
        "category": "",
        "price_range": "",
        "latitude": "",
        "longitude": "",
        "cid": "",
        "neighborhood": "",
    }
    try:
        await page.goto(place_url, wait_until="domcontentloaded", timeout=15000)
        await asyncio.sleep(1.5)
    except Exception:
        return out

    # CID from URL if present (e.g. ?cid=123456)
    cid_m = re.search(r"[?&]cid=(\d+)", place_url)
    if cid_m:
        out["cid"] = cid_m.group(1)

    # Lat/lng from URL: !8m2!3d32.78!4d-96.79
    lat_m = re.search(r"!3d(-?\d+\.?\d*)", place_url)
    lng_m = re.search(r"!4d(-?\d+\.?\d*)", place_url)
    if lat_m:
        out["latitude"] = lat_m.group(1)
    if lng_m:
        out["longitude"] = lng_m.group(1)

    try:
        # Name: h1, or [data-attribution-id="title"], or from URL /place/Name+Here/
        try:
            h1 = page.locator("h1").first
            if await h1.count() > 0:
                name_text = _clean_text(await h1.inner_text())
                if name_text and len(name_text) < 200:
                    out["name"] = name_text
            if not out.get("name"):
                title_el = page.locator('[data-attribution-id="title"]').first
                if await title_el.count() > 0:
                    name_text = _clean_text(await title_el.inner_text())
                    if name_text and len(name_text) < 200:
                        out["name"] = name_text
        except Exception:
            pass
        if not out.get("name") and "/place/" in place_url:
            m = re.search(r"/place/([^/]+?)(?:/data=|\?)", place_url)
            if m:
                out["name"] = urllib.parse.unquote_plus(m.group(1).replace("+", " ")).strip()[:200]

        # Category / type (e.g. "Coffee shop")
        try:
            for sel in ('[data-item-id="type"]', 'button[data-item-id="type"]', '[aria-label*="Category"]', 'button[data-tooltip*="Category"]', '[jsaction*="category"]'):
                el = page.locator(sel).first
                if await el.count() > 0:
                    t = _clean_text(await el.inner_text())
                    if t and len(t) < 100 and "hour" not in t.lower() and "open" not in t.lower():
                        out["category"] = t
                        break
            if not out["category"]:
                for btn in await page.locator('button[aria-label]').all():
                    aria = await btn.get_attribute("aria-label") or ""
                    if "category" in aria.lower() or "type" in aria.lower():
                        t = _clean_text(await btn.inner_text())
                        if t and len(t) < 80:
                            out["category"] = t
                            break
        except Exception:
            pass

        # Address
        try:
            addr_el = page.locator('[data-item-id="address"]').first
            if await addr_el.count() > 0:
                out["address"] = _clean_text(await addr_el.inner_text())
            if not out["address"]:
                addr_btn = page.locator('button[data-item-id="address"], span[data-item-id="address"]').first
                if await addr_btn.count() > 0:
                    out["address"] = _clean_text(await addr_btn.inner_text())
        except Exception:
            pass

        # Phone: tel: link or data-item-id, then scan page for phone pattern
        try:
            tel = page.locator('a[href^="tel:"]').first
            if await tel.count() > 0:
                out["phone"] = _clean_text(await tel.inner_text())
            if not out["phone"]:
                href_tel = page.locator('a[href^="tel:"]').first
                if await href_tel.count() > 0:
                    href = await href_tel.get_attribute("href")
                    if href and href.startswith("tel:"):
                        out["phone"] = re.sub(r"^tel:\s*", "", href).strip()
            if not out["phone"]:
                tel_el = page.locator('[data-item-id="phone:tel"], [data-item-id="phone"], [data-item-id*="phone"]').first
                if await tel_el.count() > 0:
                    out["phone"] = _clean_text(await tel_el.inner_text())
            if not out["phone"]:
                body_text = _clean_text(await page.locator("body").inner_text())
                phone_m = re.search(r"\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}", body_text)
                if phone_m:
                    out["phone"] = phone_m.group(0)
        except Exception:
            pass

        # Website
        try:
            web_el = page.locator('[data-item-id="authority"]').first
            if await web_el.count() > 0:
                href = await web_el.get_attribute("href")
                if href and href.startswith("http") and "google.com" not in href:
                    out["website"] = href.strip()
                else:
                    out["website"] = _clean_text(await web_el.inner_text())
            if not out["website"]:
                for a in await page.locator('a[href^="http"]').all():
                    href = await a.get_attribute("href")
                    if href and "google.com" not in href and "facebook.com" not in href and "twitter.com" not in href:
                        out["website"] = href.strip()
                        break
        except Exception:
            pass

        # Rating and review count: aria-label "4.5 stars · 123 reviews"
        try:
            rating_el = page.locator('span[role="img"][aria-label]').first
            if await rating_el.count() > 0:
                aria = await rating_el.get_attribute("aria-label") or ""
                if "star" in aria.lower():
                    m = re.search(r"([\d.]+)\s*star", aria, re.I)
                    if m:
                        out["star_rating"] = m.group(1)
                    m = re.search(r"([\d,]+)\s*review", aria, re.I)
                    if m:
                        out["review_count"] = m.group(1).replace(",", "")
            if not out["review_count"]:
                for node in await page.locator('button[aria-label*="review"], span:has-text("review")').all():
                    t = _clean_text(await node.inner_text())
                    rm = re.search(r"\(?([\d,]+)\s*review", t, re.I)
                    if rm:
                        out["review_count"] = rm.group(1).replace(",", "")
                        break
        except Exception:
            pass

        # Price range (e.g. "· $$" or "Price: $")
        try:
            for node in await page.locator('[data-item-id="price"], button[aria-label*="Price"], [data-tooltip*="Price"]').all():
                t = _clean_text(await node.inner_text())
                if t and ("$" in t or "Price" in t) and len(t) < 30:
                    out["price_range"] = t.replace("Price:", "").strip()
                    break
            if not out["price_range"]:
                body = await page.locator("body").inner_text()
                pm = re.search(r"[\s·]\$+\s*", body)
                if pm:
                    out["price_range"] = pm.group(0).strip()
        except Exception:
            pass

        # Hours and status: [data-item-id="oh"] – first line is often status (e.g. "Closed · Opens 7 a.m. Wed")
        try:
            hours_section = page.locator('[data-item-id="oh"]').first
            if await hours_section.count() > 0:
                raw = await hours_section.inner_text()
                raw = _clean_text(raw)
                if raw:
                    lines = [ln.strip() for ln in raw.split("\n") if ln.strip() and "see more" not in ln.lower() and "add" not in ln.lower()]
                    if lines:
                        out["status"] = lines[0][:100]
                        out["hours"] = " | ".join(lines[:10])
            if not out["hours"]:
                for sel in ('div[aria-label*="Hours"]', 'div[aria-label*="hours"]', 'button[data-item-id="oh"]', '[data-tooltip*="hour"]'):
                    for el in await page.locator(sel).all():
                        t = _clean_text(await el.inner_text())
                        if t and ("hour" in t.lower() or "open" in t.lower() or "closed" in t.lower()) and len(t) > 4 and len(t) < 500:
                            out["hours"] = t
                            if not out["status"]:
                                out["status"] = t.split("\n")[0][:100] if "\n" in t else t[:100]
                            break
                    if out["hours"]:
                        break
        except Exception:
            pass

        # Status: explicit "Open" / "Closed" if not set from hours
        if not out["status"]:
            try:
                for sel in ('[data-item-id="oh"] button', 'button[aria-label*="Open"]', 'button[aria-label*="Closed"]', '[jsaction*="oh"]'):
                    el = page.locator(sel).first
                    if await el.count() > 0:
                        t = _clean_text(await el.inner_text())
                        if t and len(t) < 80 and ("open" in t.lower() or "closed" in t.lower()):
                            out["status"] = t[:100]
                            break
                if not out["status"]:
                    for node in await page.locator('button, span').all():
                        t = _clean_text(await node.inner_text())
                        if t and len(t) < 80 and ("open now" in t.lower() or (t.lower().strip() == "closed")):
                            out["status"] = t[:100]
                            break
            except Exception:
                pass

        # Neighborhood / area (Maps sometimes shows under address)
        try:
            for sel in ('[data-item-id="neighborhood"]', 'button[data-item-id="neighborhood"]', '[aria-label*="Neighborhood"]', '[data-tooltip*="neighborhood"]', '[data-tooltip*="Area"]'):
                el = page.locator(sel).first
                if await el.count() > 0:
                    t = _clean_text(await el.inner_text())
                    if t and len(t) < 120 and "address" not in t.lower():
                        out["neighborhood"] = t
                        break
        except Exception:
            pass

        # CID from page links if not in URL (e.g. share link)
        if not out["cid"]:
            try:
                for a in await page.locator('a[href*="cid="]').all():
                    href = await a.get_attribute("href") or ""
                    cid_m = re.search(r"cid=(\d+)", href)
                    if cid_m:
                        out["cid"] = cid_m.group(1)
                        break
            except Exception:
                pass
    except Exception:
        pass

    return out


class PlaywrightClient:
    """
    No-API browser provider: uses Google Maps search page and/or tbm=lcl.
    Path 1: Maps search → scrape sidebar place links.
    Path 2: tbm=lcl → capture maps/vt requests for place IDs, then parse HTML.
    """

    def __init__(self, _api_key: str, _session: aiohttp.ClientSession):
        pass

    async def search_and_detail(self, query: str, max_pages: int = 1) -> List[Dict]:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            print("  [Playwright] Install: uv pip install playwright && uv run playwright install chromium")
            return []

        all_results: List[Dict[str, Any]] = []
        vt_urls: List[str] = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; rv:109.0) Gecko/20100101 Firefox/115.0",
                viewport={"width": 1280, "height": 800},
            )

            def on_request(req):
                url = req.url
                if "google.com/maps/vt?" in url and "pb=" in url:
                    vt_urls.append(url)

            page = await context.new_page()
            page.on("request", on_request)

            try:
                # Path 1: Google Maps search – sidebar has place links we can scrape
                # Use "load" not "networkidle"; Maps keeps loading tiles/updates
                maps_url = _maps_search_url(query)
                print(f"  [Playwright] Maps search → {maps_url}")
                await page.goto(maps_url, wait_until="load", timeout=45000)
                # Wait for results list to appear
                try:
                    await page.wait_for_selector('a[href*="/place/"]', timeout=15000)
                except Exception:
                    pass
                await asyncio.sleep(1.5)
                # Sidebar: place links are /maps/place/... (each card has at least one)
                place_links = await page.locator('a[href*="/maps/place/"]').all()
                print(f"  [Playwright] Sidebar links seen: {len(place_links)}")
                seen_hrefs: set = set()
                maps_results_before = len(all_results)
                for node in place_links:
                    try:
                        href = await node.get_attribute("href")
                        if not href:
                            continue
                        if href.startswith("/"):
                            href = "https://www.google.com" + href
                        if href in seen_hrefs:
                            continue
                        seen_hrefs.add(href)
                        name = (await node.inner_text() or "").strip()
                        # Keep even if name is empty; deep-scrape will read the true name from the place page.
                        if name.lower().strip() in ("directions", "save", "share", "send to phone", "nearby", "report"):
                            continue
                        # Extract place_id from URL if present (e.g. !1s0x... or data=!4m2!3m1!1sChIJ...)
                        place_id = ""
                        if "!1s" in href:
                            pm = re.search(r"!1s(0x[0-9a-fA-F]+|ChIJ[^!]+)", href)
                            if pm:
                                place_id = pm.group(1)
                        if "query_place_id=" in href:
                            pm = re.search(r"query_place_id=([^&]+)", href)
                            if pm:
                                place_id = pm.group(1)
                        cid = ""
                        if "cid=" in href:
                            cm = re.search(r"cid=(\d+)", href)
                            if cm:
                                cid = cm.group(1)
                        all_results.append({
                            "name": name or "Place",
                            "place_id": place_id,
                            "cid": cid,
                            "google_maps_link": href,
                            "address": "",
                        })
                    except Exception:
                        continue
                maps_results_after = len(all_results) - maps_results_before
                print(f"  [Playwright] Sidebar listings kept: {maps_results_after}")

                # Deep scrape: visit each place page and fill address, phone, website, rating, hours
                # Only for real place URLs (sidebar); skip search?query_place_id= links
                to_enrich = [r for r in all_results if r.get("google_maps_link") and "/place/" in (r.get("google_maps_link") or "")]
                if to_enrich:
                    print(f"  [Playwright] Deep-scraping {len(to_enrich)} places for details…")
                for idx, listing in enumerate(to_enrich):
                    try:
                        display_name = (listing.get("name") or "").strip()
                        if not display_name or display_name == "Place":
                            display_name = _place_name_from_url(listing.get("google_maps_link") or "") or "(no name)"
                        print(f"    - [{idx+1}/{len(to_enrich)}] {display_name}")
                        details = await _scrape_place_details_from_maps_page(page, listing["google_maps_link"])
                        for k, v in details.items():
                            if v and isinstance(v, str) and v.strip():
                                if k == "name" and ((listing.get("name") or "").startswith("Place ") or (listing.get("name") or "").strip() == "Place"):
                                    listing["name"] = v.strip()
                                elif k != "name":
                                    listing[k] = v.strip()
                        if (idx + 1) % 5 == 0:
                            await asyncio.sleep(0.5)
                        await asyncio.sleep(0.8)
                    except Exception:
                        continue

                # If Maps sidebar gave nothing, try tbm=lcl and vt place IDs + HTML parse
                if not all_results:
                    print("  [Playwright] No sidebar results; trying tbm=lcl HTML parsing…")
                    for page_num in range(max_pages):
                        start = page_num * 20
                        url = _search_url(query, start)
                        print(f"    • tbm=lcl page {page_num+1}: {url}")
                        await page.goto(url, wait_until="load", timeout=45000)
                        await asyncio.sleep(2)
                        html = await page.content()
                        recs = parse_local_results_html(html)
                        if recs:
                            print(f"      → Parsed {len(recs)} listings from tbm=lcl HTML")
                            all_results.extend(recs)
                            break
                    # If still nothing, use place IDs from vt requests (from Maps or search page)
                    if not all_results and vt_urls:
                        place_ids = _extract_place_ids_from_vt_urls(vt_urls)
                        print(f"  [Playwright] Fallback to vt place IDs: {len(place_ids)} found")
                        for gid in place_ids[:20]:
                            all_results.append({
                                "name": f"Place {gid}",
                                "place_id": gid,
                                "cid": "",
                                "google_maps_link": f"https://www.google.com/maps/search/?api=1&query_place_id={gid}",
                                "address": "",
                            })
            finally:
                await context.close()
                await browser.close()

        return all_results

    async def search_places(self, query: str, max_pages: int = 1) -> List[Dict]:
        return await self.search_and_detail(query, max_pages=max_pages)

    async def get_place_details(self, cid: str) -> Dict[str, Any]:
        print("  [Playwright] get_place_details is not implemented; use search_and_detail.")
        return {}


# ─────────────────────────────────────────────────────────────
#  Selfhosted HTTP provider (Path A: aiohttp GET udm=1 → parse)
# ─────────────────────────────────────────────────────────────

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; rv:109.0) Gecko/20100101 Firefox/115.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}


class SelfHostedClient:
    """
    Direct HTTP provider: GET Google search with udm=1, parse HTML (Path A).
    Same parser as Playwright; compare results to see if Google blocks plain HTTP.
    """

    def __init__(self, _api_key: str, session: aiohttp.ClientSession):
        self.session = session

    def _udm_url(self, query: str, start: int = 0) -> str:
        base = f"https://www.google.com/search?q={urllib.parse.quote(query)}&tbm=lcl&udm=1"
        if start > 0:
            base += f"&start={start}"
        return base

    async def search_and_detail(self, query: str, max_pages: int = 1) -> List[Dict]:
        all_results: List[Dict[str, Any]] = []
        for page_num in range(max_pages):
            start = page_num * 20
            url = self._udm_url(query, start)
            try:
                async with self.session.get(
                    url,
                    headers=DEFAULT_HEADERS,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if resp.status != 200:
                        print(f"  [SelfHosted] HTTP {resp.status} for {url[:60]}...")
                        break
                    html = await resp.text()
                    recs = parse_local_results_html(html)
                    if not recs:
                        break
                    all_results.extend(recs)
            except Exception as e:
                print(f"  [SelfHosted] Error: {e}")
                break
        return all_results

    async def search_places(self, query: str, max_pages: int = 1) -> List[Dict]:
        return await self.search_and_detail(query, max_pages=max_pages)

    async def get_place_details(self, cid: str) -> Dict[str, Any]:
        print("  [SelfHosted] get_place_details is not implemented; use search_and_detail.")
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

    if provider_normalized == "playwright":
        return PlaywrightClient(api_key, session)

    if provider_normalized in ("selfhosted", "direct"):
        return SelfHostedClient(api_key, session)

    raise ValueError(f"Unknown GBP provider: {provider}")


# ─────────────────────────────────────────────────────────────
#  Orchestrator
# ─────────────────────────────────────────────────────────────

async def scrape(
    queries: List[str],
    max_pages_per_query: int = 3,
    concurrency: int = 3,
    mode: str = "search_and_detail",   # "search_and_detail" | "search_then_enrich"
    output_csv: str = "data/gbp_results.csv",
    output_json: str = "data/gbp_results.json",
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
    _p = provider.lower()
    if _p == "serpapi":
        provider_label = "SerpApi (Google Maps)"
    elif _p == "playwright":
        provider_label = "Playwright (browser)"
    elif _p in ("selfhosted", "direct"):
        provider_label = "SelfHosted (HTTP)"
    elif _p == "parsebot":
        provider_label = "ParseBot"
    else:
        provider_label = provider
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

    # ── Dedup by CID / place_id / link (so "Place" names don't collapse to one)
    seen = set()
    deduped = []
    for listing in all_listings:
        key = listing.cid or listing.place_id or listing.google_maps_link or listing.name.lower()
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
        for row in rows:
            for k in row:
                if row[k] == "" or row[k] is None:
                    row[k] = "no_data"

        Path(output_csv).parent.mkdir(parents=True, exist_ok=True)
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
        choices=["serpapi", "parsebot", "playwright", "selfhosted"],
        default="serpapi",
        help="Data provider (serpapi, parsebot, playwright, selfhosted). Default: serpapi",
    )
    parser.add_argument(
        "--html-file",
        metavar="PATH",
        help="Parse a saved HTML file (e.g. from discovery or Playwright MCP) and export CSV/JSON; skips live scrape.",
    )
    parser.add_argument(
        "--output-csv",
        default="data/gbp_results.csv",
        help="Output CSV path. Default: data/gbp_results.csv",
    )
    parser.add_argument(
        "--output-json",
        default="data/gbp_results.json",
        help="Output JSON path. Default: data/gbp_results.json",
    )
    args = parser.parse_args()

    # --html-file: parse saved HTML only, no live scrape
    if args.html_file:
        html_path = Path(args.html_file)
        if not html_path.is_file():
            print(f"  !  File not found: {html_path}")
            return
        html = html_path.read_text(encoding="utf-8", errors="replace")
        raw = parse_local_results_html(html)
        listings = [GBPListing.from_dict(r, query="") for r in raw]
        if listings:
            rows = [asdict(l) for l in listings]
            for row in rows:
                for k in row:
                    if row[k] == "" or row[k] is None:
                        row[k] = "no_data"
            Path(args.output_csv).parent.mkdir(parents=True, exist_ok=True)
            with open(args.output_csv, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)
            with open(args.output_json, "w", encoding="utf-8") as f:
                json.dump(rows, f, indent=2, ensure_ascii=False)
            print(f"  Parsed {len(listings)} listings from {html_path.name}")
            print(f"  ✓  CSV   {args.output_csv}")
            print(f"  ✓  JSON  {args.output_json}")
        else:
            print(f"  No listings parsed from {html_path.name}")
        return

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
