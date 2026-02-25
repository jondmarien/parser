#!/usr/bin/env python3
"""
Endpoint discovery for Option B (reverse-engineered HTTP) GBP crawler.

Uses Playwright to open a browser, load Google Search local results (tbm=lcl),
and capture:
  1. XHR/fetch network requests (URLs, headers, response bodies) for replication.
  2. Embedded JSON in the page (e.g. in <script> tags) if present.

Run:
  uv add playwright    # or: pip install playwright
  playwright install chromium
  uv run python src/discover_endpoints.py

Optional env: DISCOVER_QUERY, DISCOVER_HEADED=1 (show browser), DISCOVER_FILTER=1 (only search/maps/complete).
"""

import asyncio
import json
import os
import re
import urllib.parse
from pathlib import Path
from typing import List, Dict, Any

# Optional: use headed browser so you can see what's happening
HEADED = os.getenv("DISCOVER_HEADED", "0").strip().lower() in ("1", "true", "yes")
QUERY = os.getenv("DISCOVER_QUERY", "coffee shops Denver Colorado").strip()
# When 1, only capture requests to search/maps/complete (smaller, easier to analyze)
FILTER_RELEVANT = os.getenv("DISCOVER_FILTER", "0").strip().lower() in ("1", "true", "yes")
# Keep discovery_output at project root when run from src/
OUT_DIR = Path(__file__).resolve().parent.parent / "discovery_output"
SEARCH_URL = "https://www.google.com/search?q=" + urllib.parse.quote(QUERY) + "&tbm=lcl"

def _is_relevant_url(url: str) -> bool:
    if not FILTER_RELEVANT:
        return True
    u = url.lower()
    return "google.com/search" in u or "google.com/maps" in u or "google.com/complete" in u


def extract_embedded_json(html: str) -> List[Dict[str, Any]]:
    """Pull out JSON-like blobs from script tags or window.__INITIAL_STATE__ style."""
    out = []
    # Common pattern: JSON in script tags
    for m in re.finditer(r"<script[^>]*>([^<]+)</script>", html, re.DOTALL | re.IGNORECASE):
        blob = m.group(1).strip()
        if blob.startswith("{"):
            try:
                obj = json.loads(blob)
                out.append(obj)
            except json.JSONDecodeError:
                pass
    # Sometimes data is in a variable assignment
    for m in re.finditer(r"window\.\w+\s*=\s*(\{.*?\});?\s*$", html, re.MULTILINE | re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            out.append(obj)
        except json.JSONDecodeError:
            pass
    return out


async def main() -> None:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("Playwright not installed. Run: uv add playwright && playwright install chromium")
        return

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Query: {QUERY}")
    print(f"URL:   {SEARCH_URL}")
    print(f"Output dir: {OUT_DIR}")
    print()

    captured_requests: List[Dict[str, Any]] = []
    captured_responses: List[Dict[str, Any]] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not HEADED)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; rv:109.0) Gecko/20100101 Firefox/115.0",
            viewport={"width": 1280, "height": 800},
        )

        async def on_request(req):
            try:
                url = req.url
                if not _is_relevant_url(url):
                    return
                if req.resource_type in ("xhr", "fetch") or "google" in url:
                    try:
                        post_data = req.post_data
                    except (UnicodeDecodeError, Exception):
                        post_data = None  # binary or invalid encoding
                    captured_requests.append({
                        "url": url,
                        "method": req.method,
                        "headers": dict(req.headers),
                        "post_data": post_data,
                    })
            except Exception:
                pass  # don't let one request crash the listener

        async def on_response(resp):
            url = resp.url
            if not _is_relevant_url(url):
                return
            if resp.request.resource_type in ("xhr", "fetch") or "google" in url:
                try:
                    body = await resp.body()
                    try:
                        text = body.decode("utf-8", errors="replace")
                        try:
                            data = json.loads(text)
                            captured_responses.append({
                                "url": url,
                                "status": resp.status,
                                "headers": dict(resp.headers),
                                "body_preview": json.dumps(data)[:2000],
                                "body": data,
                            })
                        except json.JSONDecodeError:
                            captured_responses.append({
                                "url": url,
                                "status": resp.status,
                                "headers": dict(resp.headers),
                                "body_preview": text[:2000],
                                "body": None,
                            })
                    except Exception as e:
                        captured_responses.append({
                            "url": url,
                            "status": resp.status,
                            "error": str(e),
                        })
                except Exception as e:
                    captured_responses.append({"url": url, "error": str(e)})

        context.on("request", on_request)
        context.on("response", on_response)

        page = await context.new_page()
        await page.goto(SEARCH_URL, wait_until="networkidle", timeout=30000)

        # Give a moment for any late XHR
        await asyncio.sleep(2)

        html = await page.content()
        embedded = extract_embedded_json(html)

        await context.close()
        await browser.close()

    # Write captured data
    (OUT_DIR / "requests.json").write_text(
        json.dumps(captured_requests, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (OUT_DIR / "responses.json").write_text(
        json.dumps(captured_responses, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    (OUT_DIR / "page.html").write_text(html, encoding="utf-8")
    if embedded:
        (OUT_DIR / "embedded_json.json").write_text(
            json.dumps(embedded, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    print(f"Captured {len(captured_requests)} requests, {len(captured_responses)} responses.")
    print(f"Embedded JSON blobs: {len(embedded)}")
    print()
    print("Saved:")
    print(f"  {OUT_DIR / 'requests.json'}")
    print(f"  {OUT_DIR / 'responses.json'}")
    print(f"  {OUT_DIR / 'page.html'}")
    if embedded:
        print(f"  {OUT_DIR / 'embedded_json.json'}")
    print()
    if captured_responses:
        print("Sample response URLs (for replication):")
        for r in captured_responses[:10]:
            print(f"  [{r.get('status', '?')}] {r.get('url', r.get('error', ''))[:80]}")


if __name__ == "__main__":
    asyncio.run(main())
