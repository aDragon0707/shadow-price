"""
network_mapper.py — Decodo exit-node ZIP discovery utility

Tests what ZIP/city Amazon's IP-geo database assigns to each Decodo proxy
endpoint via cold-start inference (no ZIP drawer interaction).

Each seed ZIP is probed PROBE_REPEATS times to assess exit-node stability.
Results are appended to mapping_results.json after each probe so a crash
loses at most one in-flight result.

Usage:
    python network_mapper.py

Requires in .env (same dir):
    DECODO_BASE_USER=...
    DECODO_PASSWORD=...
"""

import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

load_dotenv()

# ── Constants ─────────────────────────────────────────────────────────────────

# MVP seed ZIPs: Atherton (extreme high), San Bernardino (urban low),
# Sacramento (state median)
SEED_ZIPS = [
    "90011",  # LOW: South Los Angeles, median income ~$38K, extremely dense
    "90221",  # LOW: Compton, blue-collar/low-income demographic
    "93706",  # LOW: Fresno, Central Valley agricultural/industrial hub
]

# Probe each ZIP this many times to assess exit-node stability.
# If all repeats land on the same city → stable endpoint.
PROBE_REPEATS = 3

OUTPUT_JSON   = Path(__file__).parent / "mapping_results.json"
_GATEWAY      = "gate.decodo.com:7000"
_NAV_TIMEOUT  = 25_000   # ms — homepage is lighter than product pages
_LOC_TIMEOUT  = 12_000   # ms — wait for location slot

# ── Proxy builder ─────────────────────────────────────────────────────────────

def _build_proxy(zip_code: str, attempt: int) -> dict:
    """
    Builds a Playwright proxy dict for the given ZIP.
    session ID encodes zip + attempt so each repeat gets a fresh rotating IP
    while still being traceable in logs.
    Password is URL-encoded — Decodo passwords may contain special chars (=, +, /).
    """
    base_user = os.environ.get("DECODO_BASE_USER", "")
    password  = os.environ.get("DECODO_PASSWORD", "")
    if not base_user or not password:
        sys.exit("ERROR: DECODO_BASE_USER or DECODO_PASSWORD not set in .env")

    session_id = f"map{zip_code}r{attempt}"
    username   = f"user-{base_user}-country-us-zip-{zip_code}-session-{session_id}"
    return {
        "server":   f"http://{_GATEWAY}",
        "username": username,
        "password": quote_plus(password),
    }

# ── JSON output ───────────────────────────────────────────────────────────────

def _append_result(record: dict) -> None:
    """Appends one record to mapping_results.json (creates file if absent)."""
    records: list = []
    if OUTPUT_JSON.exists():
        try:
            records = json.loads(OUTPUT_JSON.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass  # corrupted file — start fresh
    records.append(record)
    OUTPUT_JSON.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")

# ── Location extraction ───────────────────────────────────────────────────────

_ZIP_RE  = re.compile(r"\b(\d{5})\b")
_CITY_RE = re.compile(r"Deliver(?:ing)?\s+to\s+(.+)", re.IGNORECASE)


def _parse_location(raw: str) -> tuple[str, str]:
    """
    Parses the nav-global-location-slot innerText.
    Returns (city_or_label, zip_or_empty).

    Examples:
      "Deliver to Oakland 94611"  → ("Oakland", "94611")
      "Delivering to Oakland 94611" → ("Oakland", "94611")
      "Deliver to United States"  → ("United States", "")
      "Update location"           → ("", "")
    """
    raw = raw.strip()
    zip_match  = _ZIP_RE.search(raw)
    city_match = _CITY_RE.search(raw)

    extracted_zip  = zip_match.group(1)  if zip_match  else ""
    extracted_city = city_match.group(1).strip() if city_match else ""

    # Strip trailing ZIP from city string if present
    if extracted_zip and extracted_city.endswith(extracted_zip):
        extracted_city = extracted_city[: -len(extracted_zip)].strip()

    return extracted_city, extracted_zip

# ── Single probe ──────────────────────────────────────────────────────────────

async def _probe(pw, zip_code: str, attempt: int) -> dict:
    """
    Opens Amazon homepage through the proxy, reads the location slot,
    and returns a result record. Never raises — all errors are caught.
    """
    proxy   = _build_proxy(zip_code, attempt)
    ts      = datetime.now(timezone.utc).isoformat()
    browser = None

    # Mask password in logs
    safe_user = proxy["username"]
    print(f"  → zip={zip_code} attempt={attempt} user={safe_user}")

    try:
        browser = await pw.chromium.launch(headless=True)
        ctx = await browser.new_context(
            proxy=proxy,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            viewport={"width": 1280, "height": 800},
        )
        page = await ctx.new_page()

        await page.goto(
            "https://www.amazon.com",
            wait_until="domcontentloaded",
            timeout=_NAV_TIMEOUT,
        )

        # Wait for the location slot — this is the only node we care about.
        # Amazon renders it server-side so it's present on domcontentloaded,
        # but we give it a short explicit wait for safety.
        loc_selector = "#nav-global-location-slot, #glow-ingress-block"
        try:
            await page.wait_for_selector(loc_selector, timeout=_LOC_TIMEOUT)
        except PlaywrightTimeout:
            return _record(zip_code, attempt, ts, "LOCATION_SLOT_TIMEOUT", "", "", proxy["username"])

        raw_text = await page.locator(loc_selector).first.inner_text()
        print(f"    raw_text={raw_text!r}")

        city, actual_zip = _parse_location(raw_text)

        if actual_zip:
            status = "SUCCESS_MAPPED"
        elif city and city.lower() not in ("", "united states"):
            status = "CITY_ONLY"      # IP geo resolved to city but not ZIP
        else:
            status = "NO_GEO"         # Amazon couldn't infer location from IP

        return _record(zip_code, attempt, ts, status, city, actual_zip, proxy["username"])

    except PlaywrightTimeout:
        print(f"    TIMEOUT")
        return _record(zip_code, attempt, ts, "PROXY_TIMEOUT", "", "", proxy["username"])
    except Exception as e:
        msg = str(e)[:200]
        print(f"    ERROR: {msg}")
        return _record(zip_code, attempt, ts, "ERROR", "", "", proxy["username"], error=msg)
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass


def _record(
    requested: str,
    attempt: int,
    ts: str,
    status: str,
    city: str,
    actual_zip: str,
    proxy_user: str,
    error: str = "",
) -> dict:
    return {
        "Requested":   requested,
        "Attempt":     attempt,
        "Actual_ZIP":  actual_zip,
        "Actual_City": city,
        "Status":      status,
        "Timestamp":   ts,
        "Proxy_User":  proxy_user,
        "Error":       error,
    }

# ── Stability summary ─────────────────────────────────────────────────────────

def _print_summary(all_results: list[dict]) -> None:
    """
    Groups results by requested ZIP and prints a stability assessment.
    A ZIP is STABLE if all successful probes returned the same actual ZIP.
    """
    from collections import defaultdict
    grouped: dict[str, list[dict]] = defaultdict(list)
    for r in all_results:
        grouped[r["Requested"]].append(r)

    print("\n" + "=" * 60)
    print("STABILITY SUMMARY")
    print("=" * 60)
    for req_zip, records in sorted(grouped.items()):
        successes = [r for r in records if r["Status"] == "SUCCESS_MAPPED"]
        actual_zips = {r["Actual_ZIP"] for r in successes}

        if not successes:
            verdict = "NO_DATA — all probes failed or returned no ZIP"
        elif len(actual_zips) == 1:
            verdict = f"STABLE → always maps to {actual_zips.pop()}"
        else:
            verdict = f"UNSTABLE → got multiple ZIPs: {actual_zips}"

        print(f"  {req_zip}: {verdict}")
        for r in records:
            print(f"    attempt={r['Attempt']} status={r['Status']} "
                  f"actual={r['Actual_ZIP'] or r['Actual_City'] or '—'}")
    print("=" * 60)
    print(f"\nFull results → {OUTPUT_JSON}")

# ── Entry point ───────────────────────────────────────────────────────────────

async def main() -> None:
    print(f"[network_mapper] probing {len(SEED_ZIPS)} ZIPs × {PROBE_REPEATS} attempts "
          f"= {len(SEED_ZIPS) * PROBE_REPEATS} total probes")
    print(f"[network_mapper] output → {OUTPUT_JSON}\n")

    all_results: list[dict] = []

    async with async_playwright() as pw:
        for zip_code in SEED_ZIPS:
            print(f"[ZIP {zip_code}]")
            for attempt in range(1, PROBE_REPEATS + 1):
                result = await _probe(pw, zip_code, attempt)
                _append_result(result)
                all_results.append(result)
                # Brief pause between probes — avoid hammering the gateway
                await asyncio.sleep(2)
            print()

    _print_summary(all_results)


if __name__ == "__main__":
    asyncio.run(main())
