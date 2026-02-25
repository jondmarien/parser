# Google Business Scraper – run targets (use: uv run ...)
# Prereq: uv run playwright install chromium  (for playwright target)
# Outputs go to data/ (data/gbp_results.csv, data/gbp_results.json).

.PHONY: serpapi playwright selfhosted html-file help

# SerpApi (default) → data/gbp_results.csv, data/gbp_results.json
serpapi:
	uv run python src/gbp_scraper_v2.py --location "Dallas Texas" --queries "coffee shops" "gyms" --provider serpapi

# Playwright (browser) – needs: uv run playwright install chromium
playwright:
	uv run python src/gbp_scraper_v2.py --location "Dallas Texas" --queries "coffee shops" --provider playwright

# SelfHosted (plain HTTP – may get different or blocked results)
selfhosted:
	uv run python src/gbp_scraper_v2.py --location "Dallas Texas" --queries "coffee shops" --provider selfhosted

# Parse a saved HTML file (e.g. from discovery or MCP) → data/from_html.csv, data/from_html.json
html-file:
	uv run python src/gbp_scraper_v2.py --html-file discovery_output/page.html --output-csv data/from_html.csv --output-json data/from_html.json

help:
	@echo "Targets:"
	@echo "  make serpapi     - Run with SerpApi (Dallas, coffee + gyms) → data/"
	@echo "  make playwright  - Run with Playwright browser → data/"
	@echo "  make selfhosted  - Run with selfhosted HTTP → data/"
	@echo "  make html-file   - Parse discovery_output/page.html → data/from_html.csv/json"
	@echo "  make help        - This help"
