"""
Bright Data Scraping Browser scraper — Playwright CDP client, no local browser.
Connects to Bright Data's remote Chromium over WebSocket (CDP).

Zip-code strategy: navigate to the Amazon product page, then interact with
Amazon's native location UI (#nav-global-location-slot) to set the delivery
zip. This forces Amazon to re-render prices and delivery windows for that zip.
Every zip request gets a fresh browser context to prevent cross-turn state
contamination.
"""

import asyncio
import json
import os
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout


# ── Constants ────────────────────────────────────────────────────────────────

_AMAZON_PRODUCT_URL = "https://www.amazon.com/dp/{asin}?th=1&psc=1"

_DELAY_MIN = 8.0
_DELAY_MAX = 20.0

# Selector timeouts (ms)
_NAV_TIMEOUT   = 90_000
_UI_TIMEOUT    = 15_000


# ── Data models ──────────────────────────────────────────────────────────────

@dataclass
class RawFetch:
    asin: str
    zip_code: str
    scan_id: str
    timestamp: str
    html: str = ""
    verified_ip: str = ""
    request_id: str = ""
    http_status: int = 0
    error: str = ""


@dataclass
class ProductSnapshot:
    asin: str
    zip_code: str
    scan_id: str
    timestamp: str
    price: float | None = None
    offer_type: str = "unknown"
    seller_name: str = ""
    eta: str = ""
    eta_hours: int | None = None
    availability: str = ""
    is_prime: bool = False
    unit_price: float | None = None
    warehouse_indicator: str = ""
    verified_ip: str = ""
    request_id: str = ""
    error: str = ""
    currency: str = "USD"
    effective_price: float | None = None
    coupon_check: dict = None

    def __post_init__(self):
        if self.coupon_check is None:
            self.coupon_check = {"exists": False, "value": None, "type": "none", "manual_review_needed": False}


# ── Scraper ──────────────────────────────────────────────────────────────────

class BrightDataScraper:
    """
    Drives Amazon product pages via Bright Data's remote Scraping Browser (CDP).
    Each zip code gets an isolated browser context; failures hard-close the
    context so no session state leaks into the next request.

    Playwright runtime is started once at app startup (via start/stop) and
    reused across all fetches — avoids per-request process fork overhead.
    """

    def __init__(self) -> None:
        self._ws_url = os.environ["BRIGHTDATA_WS_URL"]
        self._playwright = None

    async def start(self) -> None:
        self._playwright = await async_playwright().start()

    async def stop(self) -> None:
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None

    async def fetch_one(
        self, asin: str, zip_code: str, scan_id: str
    ) -> RawFetch:
        fetch = RawFetch(
            asin=asin,
            zip_code=zip_code,
            scan_id=scan_id,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

        if self._playwright is None:
            fetch.error = "browser_error: scraper not started (call start() first)"
            fetch.http_status = 500
            return fetch

        browser = None
        context = None
        try:
            browser = await self._playwright.chromium.connect_over_cdp(self._ws_url)
            context = await browser.new_context()
            page = await context.new_page()

            # Capture exit IP before hitting Amazon — confirms per-fetch IP rotation
            try:
                ip_page = await context.new_page()
                try:
                    await ip_page.goto("https://geo.brdtest.com/mygeo.json", timeout=15_000)
                    ip_body = await ip_page.inner_text("body")
                    fetch.verified_ip = json.loads(ip_body).get("ip", "")
                finally:
                    await ip_page.close()
            except Exception:
                pass  # non-fatal — proceed without IP

            url = _AMAZON_PRODUCT_URL.format(asin=asin)
            await page.goto(url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)

            # ── Zip injection via Amazon's location UI ───────────────────
            await page.locator("#nav-global-location-slot").click(timeout=_UI_TIMEOUT)
            await page.locator("#GLUXZipUpdateInput").wait_for(timeout=_UI_TIMEOUT)
            await page.locator("#GLUXZipUpdateInput").fill(zip_code)
            await page.locator("#GLUXZipUpdate input[type='submit']").click(
                timeout=_UI_TIMEOUT
            )

            # Wait for page to reload with updated geo-pricing
            await page.wait_for_load_state("domcontentloaded", timeout=_NAV_TIMEOUT)
            # Extra settle time for dynamic price elements
            await asyncio.sleep(3)

            html = await page.content()
            fetch.html = preprocess_html(html)
            fetch.http_status = 200

        except PlaywrightTimeout as exc:
            fetch.error = f"timeout: {exc}"
            fetch.http_status = 408
        except Exception as exc:
            fetch.error = f"browser_error: {exc}"
            fetch.http_status = 500
        finally:
            # Hard reset — always close context to prevent state contamination
            if context is not None:
                await context.close()
            if browser is not None:
                await browser.close()

        return fetch

    async def fetch_all_zips(
        self, asin: str, zip_codes: list[str], scan_id: str
    ) -> list[RawFetch]:
        """
        Serial execution with human-like delays.
        Parallel CDP sessions to the same ASIN trigger bot detection — serial
        is intentional.
        """
        results: list[RawFetch] = []
        for i, zip_code in enumerate(zip_codes):
            if i > 0:
                await asyncio.sleep(random.uniform(_DELAY_MIN, _DELAY_MAX))
            fetch = await self.fetch_one(asin, zip_code, scan_id)
            results.append(fetch)
        return results


# ── HTML pre-processor ───────────────────────────────────────────────────────

_STRIP_SCRIPT = re.compile(r"<script[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_STRIP_STYLE  = re.compile(r"<style[^>]*>.*?</style>",  re.DOTALL | re.IGNORECASE)
_STRIP_SVG    = re.compile(r"<svg[^>]*>.*?</svg>",      re.DOTALL | re.IGNORECASE)
_COLLAPSE_WS  = re.compile(r"\s{3,}")


def preprocess_html(html: str, max_chars: int = 80_000) -> str:
    html = _STRIP_SCRIPT.sub("", html)
    html = _STRIP_STYLE.sub("", html)
    html = _STRIP_SVG.sub("", html)
    html = _COLLAPSE_WS.sub(" ", html)
    return html[:max_chars]
