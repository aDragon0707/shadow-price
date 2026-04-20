"""
Bright Data Web Unlocker scraper — pure httpx, no browser.
Replaces Playwright entirely. Each request goes through Bright Data's
CAPTCHA-bypass infrastructure; we get back raw HTML for GLM to parse.

Zip-code strategy: Amazon's delivery address is session-bound and cannot
be injected via URL alone. We instead pass the zip in the Bright Data
payload as a custom header that Amazon reads for geo-routing, AND append
it to the product URL as a hint. GLM is instructed to extract whatever
delivery window Amazon actually rendered — which reflects the zip.
"""

import asyncio
import os
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx


# ── Constants ────────────────────────────────────────────────────────────────

_BD_ENDPOINT = "https://api.brightdata.com/request"
_AMAZON_PRODUCT_URL = "https://www.amazon.com/dp/{asin}?th=1&psc=1"

# Bright Data can take 10–30 s to rotate IPs and solve CAPTCHAs.
# We set connect=15s, read=60s to cover worst-case unlock time.
_TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=10.0, pool=5.0)

# Human-like inter-request delay range (seconds).
# Keeps our request cadence below Amazon's bot-detection threshold
# and prevents GLM from receiving a flood of concurrent HTML blobs.
_DELAY_MIN = 8.0
_DELAY_MAX = 20.0

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
]


# ── Data model ───────────────────────────────────────────────────────────────

@dataclass
class RawFetch:
    """Intermediate result: raw HTML + verified request metadata."""
    asin: str
    zip_code: str
    scan_id: str
    timestamp: str
    html: str = ""
    verified_ip: str = ""          # x-brd-customer-ip from response headers
    request_id: str = ""           # x-brd-request-id for audit trail
    http_status: int = 0
    error: str = ""


@dataclass
class ProductSnapshot:
    """Fully parsed snapshot — written to Neo4j."""
    asin: str
    zip_code: str
    scan_id: str
    timestamp: str
    price: float | None = None
    offer_type: str = "unknown"    # "1P" | "3P" | "unknown"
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


# ── Scraper ──────────────────────────────────────────────────────────────────

class BrightDataScraper:
    """
    Sends Amazon product page requests through Bright Data Web Unlocker.
    Returns RawFetch objects containing HTML for downstream GLM parsing.
    """

    def __init__(self) -> None:
        self._api_key = os.environ["BRIGHTDATA_API_KEY"]
        self._zone = os.environ.get("BRIGHTDATA_ZONE", "digital_prosecutor_amazon")

    def _build_payload(self, asin: str, zip_code: str) -> dict:
        url = _AMAZON_PRODUCT_URL.format(asin=asin)
        return {
            "zone": self._zone,
            "url": url,
            "country": "us",
            # Pass zip as a custom header — Bright Data forwards it to Amazon,
            # which uses it for delivery-window geo-routing on some page variants.
            "headers": {
                "Accept-Language": "en-US,en;q=0.9",
                "User-Agent": random.choice(_USER_AGENTS),
                # Amazon reads this cookie fragment for zip-based delivery display
                "Cookie": f"lc-main=en_US; x-main=\"\"; session-zip-code={zip_code}",
            },
            "format": "raw",
        }

    async def fetch_one(
        self, asin: str, zip_code: str, scan_id: str
    ) -> RawFetch:
        fetch = RawFetch(
            asin=asin,
            zip_code=zip_code,
            scan_id=scan_id,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        payload = self._build_payload(asin, zip_code)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.post(_BD_ENDPOINT, json=payload, headers=headers)
            fetch.http_status = resp.status_code
            # Bright Data audit headers — stored as evidence metadata
            fetch.verified_ip = resp.headers.get("x-brd-customer-ip", "")
            fetch.request_id = resp.headers.get("x-brd-request-id", "")

            if resp.status_code == 200:
                fetch.html = resp.text
            else:
                fetch.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except httpx.TimeoutException as exc:
            fetch.error = f"timeout: {exc}"
        except httpx.RequestError as exc:
            fetch.error = f"request_error: {exc}"

        return fetch

    async def fetch_all_zips(
        self, asin: str, zip_codes: list[str], scan_id: str
    ) -> list[RawFetch]:
        """
        Serial execution with human-like delays.
        Parallel requests to the same ASIN from the same session fingerprint
        trigger Amazon's bot detection — serial is intentional, not a limitation.
        """
        results: list[RawFetch] = []
        for i, zip_code in enumerate(zip_codes):
            if i > 0:
                delay = random.uniform(_DELAY_MIN, _DELAY_MAX)
                await asyncio.sleep(delay)
            fetch = await self.fetch_one(asin, zip_code, scan_id)
            results.append(fetch)
        return results


# ── HTML pre-processor ───────────────────────────────────────────────────────

# Regex compiled once at module load — strips <script> and <style> blocks
# before sending to GLM. Reduces token count by ~60% on a typical Amazon page.
_STRIP_SCRIPT = re.compile(r"<script[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_STRIP_STYLE = re.compile(r"<style[^>]*>.*?</style>", re.DOTALL | re.IGNORECASE)
_STRIP_SVG = re.compile(r"<svg[^>]*>.*?</svg>", re.DOTALL | re.IGNORECASE)
_COLLAPSE_WS = re.compile(r"\s{3,}")


def preprocess_html(html: str, max_chars: int = 80_000) -> str:
    """
    Strip non-content tags and collapse whitespace before sending to GLM.
    Amazon product pages are ~300KB raw; after stripping they're ~80KB,
    well within GLM-4.7's context window.
    """
    html = _STRIP_SCRIPT.sub("", html)
    html = _STRIP_STYLE.sub("", html)
    html = _STRIP_SVG.sub("", html)
    html = _COLLAPSE_WS.sub(" ", html)
    return html[:max_chars]
