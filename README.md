# Google Business Scraper

Multi-provider scraper for Google Business Profile / local listings.

**Providers:** SerpApi (Google Maps), Playwright (browser), selfhosted HTTP. Exports CSV and JSON.

## Setup

```bash
uv sync
uv run playwright install chromium   # for Playwright provider
```

**Env (per provider):**
- SerpApi: `SERPAPI_KEY`
- ParseBot: `PARSE_API_KEY` (optional)

## Usage

Outputs go to **`data/`** by default (`data/gbp_results.csv`, `data/gbp_results.json`).

```bash
uv run python src/gbp_scraper_v2.py --location "Denver Colorado" --queries "coffee shops" "gyms" --provider serpapi
uv run python src/gbp_scraper_v2.py --help
```

Or use the Makefile: `make serpapi`, `make playwright`, `make html-file`.

Discovery (Option B / from-scratch):

```bash
uv run python src/discover_endpoints.py
# Optional: DISCOVER_QUERY=... DISCOVER_HEADED=1 DISCOVER_FILTER=1
# Writes to discovery_output/ at project root
```
