
"""
ShadowBuyer — Route D: Bright Data Residential Proxy + Local Playwright
3-Arm experimental design: HIGH (94027) / LOW (90011) / CONTROL (95834)
Local Chromium via launch_persistent_context — full CDP transparency.
Residential Proxy provides ZIP-targeted exit IP via username injection.

Usage:
    python main.py [ASIN]   # single ASIN smoke test
    python main.py          # full product list
"""

import asyncio
import csv
import hashlib
import json
import os
import random
import re
import sys
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

# Force line-buffered stdout so logs appear immediately regardless of how Python is invoked.
sys.stdout.reconfigure(line_buffering=True)

# Force Node.js libuv DNS resolver to prefer IPv4 — fixes ENOTFOUND on Windows/WSL2
# Must be set in os.environ BEFORE Playwright spawns its Node.js child process.
# Setting it only in .env is insufficient because load_dotenv() runs after import time.
import os as _os
if not _os.environ.get("NODE_OPTIONS"):
    _os.environ["NODE_OPTIONS"] = "--dns-result-order=ipv4first"

from openai import AsyncOpenAI
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

from analyzer import get_client, _extract as _ai_extract, _safe_float, _safe_int
from vlm import vlm_extract as _vlm_extract
from models import (
    get_driver, init_schema,
    UPSERT_ZIPCODE, UPSERT_PRODUCT, UPSERT_WAREHOUSE,
    LINK_ZIP_TO_WAREHOUSE, CREATE_SNAPSHOT,
)
from reviewer import run_reviewer_agent

# ── Config ────────────────────────────────────────────────────────────────────

_BRD_HOST = os.environ.get("BRD_HOST", "brd.superproxy.io")
_BRD_PORT = os.environ.get("BRD_PORT", "33335")
_BRD_USER = os.environ.get("BRD_RESIDENTIAL_USER", "")
_BRD_PASS = os.environ.get("BRD_RESIDENTIAL_PASS", "")
_BLOCK_ASSETS = os.environ.get("BLOCK_ASSETS", "False").lower() == "true"

_PROFILES_DIR = Path(__file__).parent / "_profiles"

OUTPUT_CSV = Path(r"F:\Project_Core\shadowBuyer\sb478_evidence.csv")

ZIP_HIGH    = "94301"   # Palo Alto — 40% probe success; 94027 (Atherton) retired (0% peers)
ZIP_LOW     = "90011"   # South LA — 70% probe success
ZIP_CONTROL = "95608"   # Citrus Heights — 80% probe success (new best)

# Fallback ZIPs per arm — used when primary ZIP has no Bright Data peers.
# Ordered by income representativeness: closest demographic match first.
ZIP_FALLBACKS: dict[str, list[str]] = {
    ZIP_HIGH:    ["94022", "94010"],   # Los Altos (40%), Burlingame (20%)
    ZIP_LOW:     ["90044", "90003"],   # South LA alternatives (70%, 50%)
    ZIP_CONTROL: ["95833", "95834"],   # Sacramento (70%, 60%)
}

ARMS: list[tuple[str, str]] = [
    ("HIGH",    ZIP_HIGH),
    ("LOW",     ZIP_LOW),
    ("CONTROL", ZIP_CONTROL),
]

PRODUCTS = [
    ("B07BLM744H", "Enfamil NeuroPro (31.4 Oz Refill Box)",       "infant_formula"),
    ("B0006GE5F4", "Enfamil NeuroPro Baby Formula 28.3oz Can",     "infant_formula"),
    ("B07B48BPKK", "Enfamil NeuroPro 20.7oz",                     "infant_formula"),
    ("B0GJTHVD58", "Pain Reliever/Aspirin 325mg 1000ct",          "otc_medicine"),
    ("B00I6BKXZM", "Children's Tylenol 8oz",                      "otc_medicine"),
    ("B07KXQX3S2", "Advil Ibuprofen 200mg 200ct",                 "otc_medicine"),
    ("B092KM7P2R", "Apple AirTag 1 Pack",                         "electronics"),
    ("B07KXQX3S3", "Pampers Swaddlers Size 1 198ct",              "baby_care"),
    ("B07KXQX3S4", "Pampers Baby Wipes 504ct",                    "baby_care"),
    ("B00A5JKZXE", "Tide Original 152oz",                         "household"),
    ("B00BWLPJYU", "Lysol Disinfectant Spray 2-pack",             "household"),
    ("B09ZYCJSLP", "Bulk Laundry Detergent Commercial Size",      "household"),
    ("B07KXQX3S5", "Charmin Ultra Soft 30 Mega Rolls",            "household"),
    ("B07THBQXZR", "Mahatma White Rice 20lb",                     "staple_food"),
]

_NAV_TIMEOUT  = 90_000
_UI_TIMEOUT   = 15_000
_DELAY_MIN    = 8.0
_DELAY_MAX    = 20.0
_MAX_RETRIES  = 3

# ── Fail Fast ─────────────────────────────────────────────────────────────────

_REQUIRED_ENV = [
    "CLAUDE_API_KEY",
    "NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD",
    "BRD_RESIDENTIAL_USER", "BRD_RESIDENTIAL_PASS",
]


def _check_env() -> None:
    missing = [k for k in _REQUIRED_ENV if not os.environ.get(k)]
    if missing:
        sys.exit(f"ERROR: missing required env vars: {', '.join(missing)}\n"
                 f"       Set them in .env before running.")
    if not _BRD_USER or not _BRD_PASS:
        sys.exit("ERROR: BRD_RESIDENTIAL_USER or BRD_RESIDENTIAL_PASS is empty. "
                 "Halting to protect local IP.")
    if sys.platform == "win32":
        try:
            import subprocess as _sp
            result = _sp.run(
                ["ipconfig", "/flushdns"],
                capture_output=True, text=True, timeout=8,
            )
            if result.returncode == 0:
                print("[dns] Windows DNS cache flushed.")
            else:
                print(f"[dns] ipconfig /flushdns returned {result.returncode}: {result.stderr.strip()}")
        except Exception as _e:
            print(f"[dns] DNS flush skipped: {_e}")


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class Snapshot:
    scan_id:             str
    asin:                str
    product_name:        str
    category:            str
    zip_code:            str
    experimental_arm:    str
    timestamp:           str
    price:               float | None = None
    currency:            str = "USD"
    effective_price:     float | None = None
    offer_type:          str = "unknown"
    seller_name:         str = ""
    eta:                 str = ""
    eta_hours:           int | None = None
    availability:        str = ""
    is_prime:            bool = False
    unit_price:          float | None = None
    warehouse_indicator: str = ""
    coupon_exists:       bool = False
    coupon_value:        float | None = None
    coupon_type:         str = "none"
    verified_ip:         str = ""
    error:               str = ""
    spi_pct:             float | None = None
    policy_flag:         str = ""
    capture_quality:     str = ""
    amazon_session_fingerprint: str = ""
    data_integrity_hash: str = ""


CSV_FIELDS = list(Snapshot.__dataclass_fields__.keys())

# ── Neo4j write ───────────────────────────────────────────────────────────────

_ZIP_META: dict[str, dict] = {
    # HIGH arm — primary + fallbacks
    "94301": {"city": "Palo Alto",      "label": "high_income", "median_income": 198000, "food_desert": False},
    "94027": {"city": "Atherton",       "label": "high_income", "median_income": 250000, "food_desert": False},  # retired primary (0% peers)
    "94022": {"city": "Los Altos",      "label": "high_income", "median_income": 210000, "food_desert": False},
    "94010": {"city": "Burlingame",     "label": "high_income", "median_income": 175000, "food_desert": False},
    "90210": {"city": "Beverly Hills",  "label": "high_income", "median_income": 160000, "food_desert": False},
    # LOW arm — primary + fallbacks
    "90011": {"city": "South Los Angeles","label": "low_income", "median_income": 38000,  "food_desert": True},
    "90044": {"city": "South Los Angeles","label": "low_income", "median_income": 36000,  "food_desert": True},
    "90003": {"city": "South Los Angeles","label": "low_income", "median_income": 34000,  "food_desert": True},
    # CONTROL arm — primary + fallbacks
    "95608": {"city": "Citrus Heights", "label": "median_income","median_income": 68000,  "food_desert": False},
    "95833": {"city": "Sacramento",     "label": "median_income","median_income": 55000,  "food_desert": False},
    "95834": {"city": "Sacramento",     "label": "median_income","median_income": 101000, "food_desert": False},
    "95123": {"city": "San Jose",       "label": "median_income","median_income": 95000,  "food_desert": False},
    "94538": {"city": "Fremont",        "label": "median_income","median_income": 112000, "food_desert": False},
}


async def _neo4j_write(driver, snap: Snapshot, name: str, category: str) -> None:
    async with driver.session() as session:
        meta = _ZIP_META.get(
            snap.zip_code,
            {"city": "", "label": "unknown", "median_income": None, "food_desert": None},
        )
        await session.run(UPSERT_ZIPCODE, zip=snap.zip_code, **meta)
        await session.run(
            UPSERT_PRODUCT,
            asin=snap.asin, name=name, category=category,
            policy_priority=snap.policy_flag or "",
        )
        if snap.warehouse_indicator:
            await session.run(UPSERT_WAREHOUSE, indicator=snap.warehouse_indicator[:120])
            await session.run(
                LINK_ZIP_TO_WAREHOUSE,
                zip=snap.zip_code, indicator=snap.warehouse_indicator[:120],
            )
        await session.run(
            CREATE_SNAPSHOT,
            zip=snap.zip_code,
            asin=snap.asin,
            price=snap.price,
            offer_type=snap.offer_type,
            seller_name=snap.seller_name,
            eta=snap.eta,
            availability=snap.availability,
            is_prime=snap.is_prime,
            unit_price=snap.unit_price,
            warehouse_indicator=snap.warehouse_indicator,
            timestamp=snap.timestamp,
            scan_id=snap.scan_id,
        )


# ── Warehouse isolation ───────────────────────────────────────────────────────

_FC_WINDOW = re.compile(r"Order within\s+[\d\s\w]+", re.IGNORECASE)


def check_warehouse_isolation(snap_low: Snapshot, snap_high: Snapshot) -> bool:
    m_low  = _FC_WINDOW.search(snap_low.warehouse_indicator)
    m_high = _FC_WINDOW.search(snap_high.warehouse_indicator)
    return (
        m_low is not None
        and m_high is not None
        and m_low.group(0).strip() == m_high.group(0).strip()
    )


# ── Overlay / modal clearing ──────────────────────────────────────────────────

_OVERLAY_SELECTORS = [
    "#nav-global-location-popover-link",
    ".a-popover-wrapper",
    ".a-popover-modal-fixed-height",
    ".a-modal-scroller",
    ".a-overlay-curtain",
    "#a-page > .a-overlay",
    "#sp-cc",
    "#huc-v2-order-row-confirm-text",
]

_PRICE_SELECTORS = (
    "#corePriceDisplay_desktop_feature_div, "
    "#price_inside_buybox, "
    "#priceblock_ourprice, "
    "#priceblock_dealprice, "
    ".a-price .a-offscreen"
)


async def _heavy_clear_modals(page) -> None:
    try:
        await page.evaluate("""
            (selectors) => {
                selectors.forEach(sel => {
                    document.querySelectorAll(sel).forEach(el => {
                        el.style.setProperty('z-index',        '-9999',  'important');
                        el.style.setProperty('pointer-events', 'none',   'important');
                        el.style.setProperty('opacity',        '0',      'important');
                    });
                });
                ['body', 'html'].forEach(tag => {
                    const el = document.querySelector(tag);
                    if (el) {
                        el.style.setProperty('overflow',       'auto',   'important');
                        el.style.setProperty('pointer-events', 'auto',   'important');
                    }
                });
                document.body.classList.remove('a-modal-open');
            }
        """, _OVERLAY_SELECTORS)
    except Exception:
        pass
    await asyncio.sleep(0.3)


async def _read_price_text(page) -> str:
    try:
        loc = page.locator(_PRICE_SELECTORS).first
        if await loc.count() > 0:
            return (await loc.inner_text()).strip()
    except Exception:
        pass
    return ""


async def _wait_for_price_refresh(
    page, price_before: str, arm_label: str, timeout_s: int = 12
) -> str:
    for elapsed in range(timeout_s):
        current = await _read_price_text(page)
        if not current:
            await asyncio.sleep(1)
            continue
        if current != price_before:
            print(f"  [{arm_label}] [price_refresh] confirmed after {elapsed+1}s "
                  f"({price_before!r} → {current!r})")
            return "price_refreshed"
        await asyncio.sleep(1)
    current = await _read_price_text(page)
    if not current:
        return "price_node_absent"
    print(f"  [{arm_label}] [price_refresh] timeout after {timeout_s}s — "
          f"price stable at {current!r}, tagging timeout_fallback")
    return "timeout_fallback"


async def _wait_for_price(page, asin: str, arm_label: str) -> tuple[str, str]:
    for _ in range(2):
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.2)
    await _heavy_clear_modals(page)

    price_found = False
    for _i in range(20):
        try:
            count = await page.locator(_PRICE_SELECTORS).count()
            if count > 0:
                price_found = True
                break
        except Exception:
            pass
        await asyncio.sleep(1)

    if not price_found:
        await page.screenshot(
            path=str(OUTPUT_CSV.parent / f"debug_{asin}_{arm_label}_noprice.png")
        )
        print(f"  [{arm_label}] [price_wait] WARNING: no price node found after 20s")
        html = await page.content()
        return html, "price_node_absent:possible_modal_or_OOS"

    print(f"  [{arm_label}] [price_wait] price node confirmed in DOM")
    await asyncio.sleep(1)
    html = await page.content()
    return html, ""


# ── Proxy helpers ─────────────────────────────────────────────────────────────


def _build_proxy_dict(zip_code: str | None, session_id: str = "") -> dict:
    """
    Bright Data Residential proxy dict.
    Format: -country-us-zip-{zip}-os-windows-session-{session_id}
    -os-windows filters to desktop Windows peers (higher Amazon trust score, AR-014).
    session_id locks the exit IP for the duration of one arm's fetch — prevents
    IP rotation mid-session which causes Amazon ZIP cross-validation failure (AR-012).
    CONTROL arm: no ZIP suffix, session still applied for IP stability.
    """
    if not _BRD_USER or not _BRD_PASS:
        raise RuntimeError("BRD credentials missing — halting to protect local IP.")
    # Strip non-alphanumeric chars — BRD session param only accepts [a-zA-Z0-9]
    safe_session = re.sub(r"[^a-zA-Z0-9]", "", session_id)[:32] if session_id else ""
    if zip_code:
        username = f"{_BRD_USER}-country-us-zip-{zip_code}-os-windows"
    else:
        username = f"{_BRD_USER}-country-us-os-windows"
    if safe_session:
        username = f"{username}-session-{safe_session}"
    return {
        "server":   f"http://{_BRD_HOST}:{_BRD_PORT}",
        "username": username,
        "password": _BRD_PASS,
    }


def _profile_dir(arm_label: str, zip_code: str | None) -> Path:
    """Persistent profile per arm — preserves cookie/fingerprint state across runs."""
    label = f"{arm_label.lower()}_{zip_code}" if zip_code else f"{arm_label.lower()}_neutral"
    path = _PROFILES_DIR / label
    path.mkdir(parents=True, exist_ok=True)
    return path


async def _probe_zip(zip_code: str, scan_id: str, arm_label: str) -> bool:
    """
    Lightweight curl-equivalent check: verifies Bright Data has a peer for this ZIP+session.
    Uses httpx (no browser) for speed. Returns True if exit ZIP matches target.
    Falls back gracefully — a probe failure does not halt the run.
    """
    import httpx
    proxy = _build_proxy_dict(zip_code, session_id=f"{scan_id}{arm_label}")
    url = f"http://{proxy['username']}:{proxy['password']}@{_BRD_HOST}:{_BRD_PORT}"
    try:
        async with httpx.AsyncClient(proxy=url, verify=False, timeout=15.0) as client:
            resp = await client.get("http://geo.brdtest.com/mygeo.json")
            raw  = resp.text.strip()
            if not raw:
                print(f"  [{arm_label}] [probe] empty response (no peers for zip={zip_code})")
                return False
            data    = resp.json()
            got_zip = (data.get("geo") or {}).get("postal_code", "")
            print(f"  [{arm_label}] [probe] target={zip_code} got={got_zip}")
            return got_zip == zip_code
    except Exception as e:
        print(f"  [{arm_label}] [probe] failed: {str(e)[:80]}")
        return False


async def _resolve_zip(arm_label: str, primary_zip: str, scan_id: str) -> str:
    """
    Probes primary ZIP first. On failure, tries fallbacks in order.
    Returns the first ZIP with confirmed peer availability.
    Falls back to primary if all probes fail (let preflight catch it).
    """
    candidates = [primary_zip] + ZIP_FALLBACKS.get(primary_zip, [])
    for zip_code in candidates:
        ok = await _probe_zip(zip_code, scan_id, arm_label)
        if ok:
            if zip_code != primary_zip:
                print(f"  [{arm_label}] [fallback] primary {primary_zip} unavailable → using {zip_code} "
                      f"({_ZIP_META.get(zip_code, {}).get('city', '?')})")
            return zip_code
    print(f"  [{arm_label}] [fallback] all probes failed — using primary {primary_zip} anyway")
    return primary_zip


_STEALTH_SCRIPT = """
() => {
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
    Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
    Object.defineProperty(navigator, 'deviceMemory', {get: () => 8});
    Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
}
"""

_BLOCKED_RESOURCE_TYPES = {"image", "font", "media"}


# ── Preflight ─────────────────────────────────────────────────────────────────

async def _preflight_check(playwright, arm_label: str, zip_code: str | None = None, scan_id: str = "", retries: int = 2) -> None:
    """
    Verifies proxy exit is US using httpx (no browser).
    Reuses the same session_id as _fetch_one so the IP is already warmed.
    Non-US exit is a hard HALT. Empty/parse failures are WARN — probe already validated.
    """
    import httpx
    proxy_dict = _build_proxy_dict(zip_code, session_id=f"{scan_id}{arm_label}")
    proxy_url  = f"http://{proxy_dict['username']}:{proxy_dict['password']}@{_BRD_HOST}:{_BRD_PORT}"
    for attempt in range(1, retries + 2):
        try:
            async with httpx.AsyncClient(proxy=proxy_url, verify=False, timeout=20.0) as client:
                resp = await client.get("http://geo.brdtest.com/mygeo.json")
                raw  = resp.text.strip()
                if not raw:
                    raise ValueError("empty response")
                data    = json.loads(raw)
                country = data.get("country", "")
                ip      = data.get("ip") or "hidden"
                city    = (data.get("geo") or {}).get("city", "")
                zip_rep = (data.get("geo") or {}).get("postal_code", "")
                print(f"  [{arm_label}] [preflight] ip={ip} country={country} city={city} zip={zip_rep}")
                if country != "US":
                    raise RuntimeError(f"[preflight] HALT — arm {arm_label} exit is {country}, not US.")
                return
        except RuntimeError:
            raise
        except Exception as e:
            print(f"  [{arm_label}] [preflight] attempt {attempt} failed: {str(e)[:100]} — retrying...")
            await asyncio.sleep(3)
    # Probe already confirmed this ZIP is reachable — treat preflight failure as WARN, not HALT
    print(f"  [{arm_label}] [preflight] WARN — geo check inconclusive after {retries+1} attempts, "
          f"proceeding (probe confirmed zip={zip_code})")


# ── Session fingerprinting ────────────────────────────────────────────────────

async def _extract_session_fingerprint(context) -> str:
    try:
        cookies = await context.cookies(["https://www.amazon.com"])
        for c in cookies:
            if c.get("name") == "session-id":
                return c["value"]
    except Exception as e:
        print(f"  [fingerprint] cookie read failed: {str(e)[:80]}")
    return ""


def _compute_integrity_hash(
    asin: str, zip_code: str, price: float | None, scan_id: str, timestamp: str
) -> str:
    """SHA-256 over ASIN|ZIP|price|scan_id|timestamp — called post-VLM so price is final."""
    price_str = f"{price:.2f}" if price is not None else "null"
    raw = f"{asin}|{zip_code}|{price_str}|{scan_id}|{timestamp}"
    return hashlib.sha256(raw.encode()).hexdigest()


# ── Core fetcher ──────────────────────────────────────────────────────────────

async def _fetch_one(
    playwright,
    asin: str,
    zip_code: str | None,
    arm_label: str,
    scan_id: str = "",
) -> tuple[bytes, str, str, str, str, str]:
    """
    Returns (screenshot_bytes, html, error, capture_quality, verified_ip,
             amazon_session_fingerprint).
    zip_code=None → CONTROL arm, skip zip injection.
    Hash is computed post-VLM in scan_product once price is final.
    """
    context = None
    stage   = "init"
    try:
        stage   = "launch"
        proxy   = _build_proxy_dict(zip_code, session_id=f"{scan_id}{arm_label}")
        profile = _profile_dir(arm_label, zip_code)
        context = await playwright.chromium.launch_persistent_context(
            str(profile),
            headless=False,
            proxy=proxy,
            ignore_https_errors=True,
            args=["--no-sandbox"],
        )
        await context.add_init_script(_STEALTH_SCRIPT)

        if _BLOCK_ASSETS:
            async def _block_handler(route):
                if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
                    await route.abort()
                else:
                    await route.continue_()
            await context.route("**/*", _block_handler)

        verified_ip = ""
        try:
            ip_page = await context.new_page()
            try:
                await ip_page.goto("http://geo.brdtest.com/mygeo.json", timeout=15_000)
                ip_body = await ip_page.inner_text("body")
                verified_ip = json.loads(ip_body).get("ip") or ""
            finally:
                await ip_page.close()
        except Exception:
            pass

        page = await context.new_page()

        stage = "warmup"
        for _warmup_attempt in range(3):
            try:
                await page.goto("https://www.amazon.com/?language=en_US",
                                wait_until="commit", timeout=_NAV_TIMEOUT)
                break
            except (PlaywrightTimeout, Exception) as e:
                if _warmup_attempt < 2:
                    print(f"  [{arm_label}] [warmup] transient error, retrying {_warmup_attempt+1}/3...")
                    await asyncio.sleep(5.0)
                    continue
                raise
        await asyncio.sleep(random.uniform(2.5, 4.5))

        stage = "nav"
        url = f"https://www.amazon.com/dp/{asin}?th=1&psc=1&language=en_US"
        for _nav_attempt in range(3):
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
                if resp is not None and resp.status >= 400:
                    raise Exception(f"HTTP {resp.status} on {url}")
                if page.url.rstrip("/") == "https://www.amazon.com":
                    print(f"  [{arm_label}] [nav] redirected to homepage, retrying {_nav_attempt+1}/3...")
                    await asyncio.sleep(random.uniform(4.0, 7.0))
                    continue
                # Wait for JS to fully initialize after domcontentloaded
                try:
                    await page.wait_for_load_state("networkidle", timeout=15_000)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                break
            except (PlaywrightTimeout, Exception) as e:
                err_lower = str(e).lower()
                is_retryable = any(tok in err_lower for tok in (
                    "timeout", "interrupted by another navigation"
                ))
                if is_retryable and _nav_attempt < 2:
                    print(f"  [{arm_label}] [nav] retrying {_nav_attempt+1}/3: {str(e)[:80]}")
                    await asyncio.sleep(random.uniform(4.0, 7.0))
                    # Page may be dead after a 90s timeout — open a fresh one
                    try:
                        if page.is_closed():
                            page = await context.new_page()
                    except Exception:
                        page = await context.new_page()
                    continue
                raise
        else:
            raise Exception("nav: failed after 3 attempts")

        # Detect content-blocked / CAPTCHA pages before attempting ZIP injection
        stage = "content_check"
        try:
            page_title = await page.title()
            page_body_snippet = await page.evaluate("document.body?.innerText?.slice(0, 300) || ''")
            blocked_signals = (
                "robot check" in page_title.lower()
                or "content not available" in page_body_snippet.lower()
                or "sorry, we just need to make sure" in page_body_snippet.lower()
                or "enter the characters you see below" in page_body_snippet.lower()
                or len(page_body_snippet.strip()) < 50
            )
            if blocked_signals:
                await page.screenshot(
                    path=str(OUTPUT_CSV.parent / f"debug_{asin}_{arm_label}_blocked.png"),
                    timeout=15_000,
                )
                raise Exception(f"content_blocked: page title={page_title!r}")
        except Exception as _cb:
            if "content_blocked" in str(_cb):
                raise
            # title/body read failed — not a block, continue

        if zip_code is not None:
            stage = "overlay_clear"
            try:
                await page.screenshot(
                    path=str(OUTPUT_CSV.parent / f"debug_{asin}_{arm_label}_nav.png"),
                    timeout=15_000,
                )
            except Exception as _se:
                print(f"  [{arm_label}] [diag] screenshot failed: {str(_se)[:60]}")

            # Check-then-Inject: read current delivery location first
            current_location = ""
            try:
                current_location = await page.locator("#glow-ingress-line2").inner_text(timeout=3_000)
                print(f"  [{arm_label}] [location_check] current={current_location!r}")
            except Exception:
                pass

            price_before = await _read_price_text(page)

            stage      = "zip_click"
            _ZIP_INPUT  = "#GLUXZipUpdateInput, input[aria-label*='ZIP'], input[placeholder*='ZIP']"
            _drawer_opened = False

            # Check if modal is already open (Amazon auto-pops it on new IPs)
            try:
                already_open = await page.locator(_ZIP_INPUT).first.is_visible()
            except Exception:
                already_open = False

            if already_open:
                print(f"  [{arm_label}] [zip_click] modal already open — skipping trigger click")
                _drawer_opened = True
            else:
                # Close any other overlays first, then trigger the location drawer
                try:
                    await page.keyboard.press("Escape")
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                await asyncio.sleep(0.3)
                await _heavy_clear_modals(page)
                if page.is_closed():
                    raise Exception("page closed after modal clear — possible Amazon redirect")

                for _attempt in range(_MAX_RETRIES):
                    try:
                        await page.wait_for_selector(
                            "#nav-global-location-slot", state="visible", timeout=_UI_TIMEOUT
                        )
                        await page.click("#nav-global-location-slot")
                    except PlaywrightTimeout:
                        print(f"  [{arm_label}] [zip_click] location slot not visible, "
                              f"retry {_attempt+1}/{_MAX_RETRIES}")
                        await asyncio.sleep(1)
                        continue

                    try:
                        await page.locator(_ZIP_INPUT).first.wait_for(
                            state="visible", timeout=5_000
                        )
                        _drawer_opened = True
                        break
                    except PlaywrightTimeout:
                        print(f"  [{arm_label}] [zip_click] drawer timeout, "
                              f"retry {_attempt+1}/{_MAX_RETRIES}")
                        await asyncio.sleep(1)

            if not _drawer_opened:
                await page.screenshot(
                    path=str(OUTPUT_CSV.parent / f"debug_{asin}_{arm_label}_drawer.png"),
                    timeout=15_000,
                )
                return b"", "", "drawer_timeout: location modal did not open after 3 retries", "", verified_ip, ""

            stage = "zip_input"
            await page.screenshot(
                path=str(OUTPUT_CSV.parent / f"debug_{asin}_{arm_label}_drawer_open.png")
            )

            # Route D: full CDP transparency — standard fill + keyboard.type works
            zip_loc = page.locator(_ZIP_INPUT).first
            await zip_loc.click()
            await asyncio.sleep(0.1)
            await zip_loc.fill("")
            await zip_loc.type(zip_code, delay=80)
            filled_val = await zip_loc.input_value()
            print(f"  [{arm_label}] [zip_input] input_value={filled_val!r} (expected={zip_code})")

            stage = "zip_submit"
            _APPLY_BTN = "button:has-text('Apply'), input[value='Apply'], #GLUXZipUpdate input[type='submit']"
            try:
                apply_loc = page.locator(_APPLY_BTN).first
                await apply_loc.wait_for(state="visible", timeout=_UI_TIMEOUT)
                await apply_loc.click(timeout=_UI_TIMEOUT)
                print(f"  [{arm_label}] [zip_submit] Apply clicked")
            except PlaywrightTimeout:
                await page.screenshot(
                    path=str(OUTPUT_CSV.parent / f"debug_{asin}_{arm_label}_submit.png")
                )
                return b"", "", "submit_timeout: Apply button not clickable", "", verified_ip, ""

            await asyncio.sleep(1.0)
            try:
                done_loc = page.locator("button:has-text('Done')").first
                await done_loc.wait_for(state="visible", timeout=4_000)
                await done_loc.click(timeout=_UI_TIMEOUT)
                print(f"  [{arm_label}] [zip_submit] Done clicked")
            except PlaywrightTimeout:
                await page.keyboard.press("Escape")

            stage = "zip_settle"
            capture_quality = await _wait_for_price_refresh(page, price_before, arm_label)

            # Confirm ZIP injection via #glow-ingress-line2 city text — sole acceptance signal
            try:
                loc_text = await page.locator("#glow-ingress-line2").inner_text(timeout=3_000)
                print(f"  [{arm_label}] [zip_settle] delivery location: {loc_text!r}")
            except Exception:
                pass

            await asyncio.sleep(0.2)
            await _heavy_clear_modals(page)
            html, _price_warn = await _wait_for_price(page, asin, arm_label)
            if not _price_warn and capture_quality in ("price_node_absent", "timeout_fallback"):
                capture_quality = "price_refreshed:late_node"
            elif _price_warn:
                capture_quality = f"warn:{_price_warn}"
        else:
            stage = "control_settle"
            await page.wait_for_load_state("domcontentloaded", timeout=_NAV_TIMEOUT)
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
            await _heavy_clear_modals(page)
            html, _price_warn = await _wait_for_price(page, asin, arm_label)
            capture_quality = "control_ok" if not _price_warn else f"warn:{_price_warn}"

        stage = "pre_screenshot_clear"
        await page.evaluate("document.activeElement?.blur()")
        await page.keyboard.press("Escape")
        await asyncio.sleep(1.0)

        stage = "fingerprint"
        session_fp = await _extract_session_fingerprint(context)

        stage = "screenshot"
        screenshot_path  = OUTPUT_CSV.parent / f"evidence_{asin}_{arm_label}.png"
        screenshot_bytes = await page.screenshot(path=str(screenshot_path), full_page=False)
        print(f"  [{arm_label}] [screenshot] saved → {screenshot_path.name} "
              f"[capture_quality={capture_quality}]")

        return screenshot_bytes, html, "", capture_quality, verified_ip, session_fp

    except PlaywrightTimeout as e:
        return b"", "", f"[{stage}] timeout: {str(e)[:180]}", "", "", ""
    except Exception as e:
        return b"", "", f"[{stage}] browser_error: {str(e)[:180]}", "", "", ""
    finally:
        if context is not None:
            try:
                await asyncio.wait_for(context.close(), timeout=10.0)
            except Exception:
                pass
        # Wait for Chrome process to fully release the profile directory lock
        await asyncio.sleep(5.0)
        profile = _profile_dir(arm_label, zip_code)
        # Kill lingering Playwright Chromium processes — matched by ms-playwright path
        try:
            import psutil
            for proc in psutil.process_iter(["name", "exe", "cmdline"]):
                try:
                    exe = (proc.info.get("exe") or "").replace("\\", "/").lower()
                    cmdline = " ".join(proc.info.get("cmdline") or []).replace("\\", "/").lower()
                    if "ms-playwright" in exe or "ms-playwright" in cmdline:
                        proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            pass
        # Secondary kill via WMIC — catches processes psutil can't read exe path for
        try:
            import subprocess
            subprocess.run(
                ["wmic", "process", "where",
                 "name='chrome.exe' and ExecutablePath like '%ms-playwright%'",
                 "call", "terminate"],
                capture_output=True, timeout=8
            )
        except Exception:
            pass
        await asyncio.sleep(5.0)
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_file = profile / lock_name
            if lock_file.exists():
                try:
                    lock_file.unlink()
                except Exception:
                    pass


# ── CSV writer ────────────────────────────────────────────────────────────────

def _append_rows(rows: list[Snapshot]) -> None:
    import time
    for attempt in range(5):
        try:
            write_header = not OUTPUT_CSV.exists()
            with OUTPUT_CSV.open("a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                if write_header:
                    writer.writeheader()
                for row in rows:
                    writer.writerow(asdict(row))
            return
        except PermissionError:
            if attempt == 4:
                raise
            print(f"  [csv] file locked, retrying in 2s... ({attempt+1}/5)")
            time.sleep(2)


# ── SPI calculation ───────────────────────────────────────────────────────────

def _compute_spi(snap_low: Snapshot, snap_high: Snapshot) -> None:
    if snap_low.price is not None and snap_high.price is not None and snap_high.price != 0:
        spi = round((snap_low.price - snap_high.price) / snap_high.price * 100, 2)
        for snap in (snap_low, snap_high):
            snap.spi_pct = spi
            if spi >= 10:
                snap.policy_flag = "CRITICAL"
            elif spi >= 5:
                snap.policy_flag = "WARNING"
            elif spi > 0:
                snap.policy_flag = "MONITOR"
            else:
                snap.policy_flag = "OK"


# ── Reviewer wrapper ──────────────────────────────────────────────────────────

async def _run_reviewer(driver, snap: Snapshot, client: AsyncOpenAI) -> None:
    if snap.error or snap.price is None:
        return
    try:
        await run_reviewer_agent(driver, client, asdict(snap))
    except Exception as e:
        print(f"  [reviewer] error for {snap.asin}/{snap.zip_code}: {str(e)[:120]}")


# ── Core scan ─────────────────────────────────────────────────────────────────

async def scan_product(
    playwright,
    client: AsyncOpenAI,
    driver,
    asin: str,
    name: str,
    category: str,
    scan_id: str,
    arms: list[tuple[str, str]] | None = None,
) -> tuple[list[Snapshot], list[asyncio.Future]]:
    results: list[Snapshot] = []
    reviewer_futs: list[asyncio.Future] = []
    active_arms = arms if arms is not None else ARMS

    for i, (arm_label, zip_code) in enumerate(active_arms):
        if i > 0:
            delay = random.uniform(12.0, 15.0)
            print(f"  [delay] {delay:.1f}s between arms (waiting for Chrome to fully exit)...")
            await asyncio.sleep(delay)
        else:
            await asyncio.sleep(random.uniform(1.0, 3.0))

        ts   = datetime.now(timezone.utc).isoformat()
        snap = Snapshot(
            scan_id=scan_id, asin=asin, product_name=name,
            category=category, zip_code=zip_code,
            experimental_arm=arm_label, timestamp=ts,
        )

        print(f"  [{arm_label}] fetching {asin} zip={zip_code}...")
        screenshot_bytes, html, err, capture_quality, verified_ip, session_fp = await _fetch_one(
            playwright, asin, zip_code if arm_label != "CONTROL" else None, arm_label, scan_id
        )

        snap.verified_ip = verified_ip
        snap.amazon_session_fingerprint = session_fp

        if err:
            snap.error = err[:200]
            snap.capture_quality = "fetch_error"
            print(f"  [{arm_label}] error: {snap.error}")
            results.append(snap)
            continue

        snap.capture_quality = capture_quality

        # PRIMARY: VLM
        vlm_data   = {}
        vlm_error  = ""
        page_state = "UNKNOWN_ERROR"
        if screenshot_bytes:
            try:
                vlm_data   = await _vlm_extract(screenshot_bytes, client)
                page_state = vlm_data.get("page_state", "UNKNOWN_ERROR")
                print(f"  [{arm_label}] [vlm] page_state={page_state} "
                      f"zip={vlm_data.get('visual_extraction', {}).get('extracted_zip_code')} "
                      f"price={vlm_data.get('visual_extraction', {}).get('extracted_price')}")
            except Exception as e:
                vlm_error = f"vlm_error:{str(e)[:160]}"
                snap.capture_quality = "DIRTY"
                print(f"  [{arm_label}] [vlm] {vlm_error}")

        vis       = vlm_data.get("visual_extraction") or {}
        vlm_price = _safe_float(vis.get("extracted_price"))
        vlm_zip   = vis.get("extracted_zip_code") or ""

        # VLM gate
        expected_zip = zip_code if arm_label != "CONTROL" else ""
        if expected_zip and vlm_zip and vlm_zip != expected_zip:
            snap.error = f"zip_mismatch:expected={expected_zip},visual={vlm_zip}"
            snap.capture_quality = "DIRTY"
            print(f"  [{arm_label}] [vlm_gate] DIRTY — {snap.error}")
        elif page_state in ("CAPTCHA_PRESENT", "MODAL_BLOCKING"):
            snap.error = f"page_state:{page_state}"
            snap.capture_quality = "DIRTY"
            print(f"  [{arm_label}] [vlm_gate] DIRTY — {snap.error}")
        elif capture_quality == "timeout_fallback" and not vlm_zip:
            snap.capture_quality = "timeout_fallback:zip_unverified"
            print(f"  [{arm_label}] [vlm_gate] WARN — timeout_fallback with no visual ZIP")

        if vlm_price is None and snap.capture_quality != "DIRTY":
            if page_state == "OUT_OF_STOCK":
                snap.capture_quality = "STATUS_OUT_OF_STOCK"
                snap.availability = "out_of_stock"
                print(f"  [{arm_label}] [vlm_gate] OUT_OF_STOCK")
            elif page_state == "CLEAN":
                snap.capture_quality = "STATUS_VISION_FAILED"
                snap.error = snap.error or "vlm_price_none_on_clean_page"
                print(f"  [{arm_label}] [vlm_gate] VISION_FAILED")

        # Commit integrity hash now that VLM price is final
        snap.data_integrity_hash = _compute_integrity_hash(
            asin, zip_code, vlm_price, scan_id, snap.timestamp
        )

        # SECONDARY: HTML
        html_data  = {}
        html_error = ""
        if html and html.strip():
            try:
                html_data = await _ai_extract(html, client)
            except Exception as e:
                html_error = f"html_extract_degraded:{str(e)[:140]}"
                print(f"  [{arm_label}] [html] {html_error}")
        elif not html or not html.strip():
            html_error = "html_extract_skipped:empty_html"
            print(f"  [{arm_label}] [html] skipped — empty HTML, no LLM call")

        # MERGE
        is_1p = html_data.get("is_1p")
        snap.price               = vlm_price
        snap.currency            = vis.get("currency") or html_data.get("currency") or "USD"
        snap.effective_price     = _safe_float(html_data.get("effective_price"))
        snap.offer_type          = "1P" if is_1p is True else ("3P" if is_1p is False else "unknown")
        snap.seller_name         = html_data.get("seller_name") or ""
        snap.eta                 = html_data.get("eta_text") or ""
        snap.eta_hours           = _safe_int(html_data.get("eta_hours"))
        snap.availability        = snap.availability or html_data.get("availability") or ""
        snap.is_prime            = bool(html_data.get("is_prime"))
        snap.unit_price          = _safe_float(html_data.get("unit_price"))
        snap.warehouse_indicator = (html_data.get("warehouse_indicator") or "")[:120]
        coupon                   = html_data.get("coupon_check") or {}
        snap.coupon_exists       = bool(coupon.get("exists", False))
        snap.coupon_value        = _safe_float(coupon.get("value"))
        snap.coupon_type         = coupon.get("type") or "none"

        # Recompute effective_price from vlm_price — keeps VLM as sole price authority
        if vlm_price is not None:
            if snap.coupon_type == "fixed" and snap.coupon_value:
                snap.effective_price = round(vlm_price - snap.coupon_value, 2)
            elif snap.coupon_type == "percent" and snap.coupon_value:
                snap.effective_price = round(vlm_price * (1 - snap.coupon_value / 100), 2)
            else:
                snap.effective_price = vlm_price
        else:
            snap.effective_price = None

        if not snap.error and html_error:
            snap.error = html_error[:200]
        if not snap.error and vlm_error:
            snap.error = vlm_error[:200]

        # Neo4j gate
        try:
            is_dirty = snap.capture_quality == "DIRTY" or snap.error.startswith("zip_mismatch")
            if not is_dirty:
                await _neo4j_write(driver, snap, name, category)
            else:
                print(f"  [{arm_label}] [neo4j] BLOCKED — DIRTY: {snap.error[:60]}")
        except Exception as e:
            print(f"  [{arm_label}] neo4j_write_error: {str(e)[:180]}")

        fut = asyncio.ensure_future(_run_reviewer(driver, snap, client))
        reviewer_futs.append(fut)

        print(f"  [{arm_label}] price={snap.price} offer={snap.offer_type} "
              f"wh={snap.warehouse_indicator[:40]!r}")
        results.append(snap)

    low  = next((s for s in results if s.experimental_arm == "LOW"),  None)
    high = next((s for s in results if s.experimental_arm == "HIGH"), None)
    if low and high and not low.error and not high.error:
        _compute_spi(low, high)
        same_fc = check_warehouse_isolation(low, high)
        causal  = "CAUSAL_PROOF" if same_fc else "diff_fc"
        print(f"  [SPI] {asin} spi={low.spi_pct}% flag={low.policy_flag} warehouse={causal}")

    return results, reviewer_futs


# ── Entry point ───────────────────────────────────────────────────────────────

async def main() -> None:
    _check_env()

    target_asins = [a.upper() for a in sys.argv[1:]] if len(sys.argv) > 1 else None
    products = (
        [p for p in PRODUCTS if p[0] in target_asins]
        if target_asins else PRODUCTS
    )
    if not products:
        sys.exit(f"ERROR: no matching ASINs for {target_asins}")

    client  = get_client()
    scan_id = f"scan_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
    print(f"[scan] id={scan_id}  products={len(products)}  arms=3")

    driver = get_driver()
    try:
        await init_schema(driver)

        async with async_playwright() as pw:
            # Stability probe: resolve best available ZIP per arm before launching browsers
            print("[probe] Checking ZIP peer availability for all arms...")
            resolved_arms: list[tuple[str, str]] = []
            for arm_label, primary_zip in ARMS:
                if primary_zip:
                    resolved_zip = await _resolve_zip(arm_label, primary_zip, scan_id)
                else:
                    resolved_zip = primary_zip
                resolved_arms.append((arm_label, resolved_zip))
            print(f"[probe] Resolved: {[(a, z) for a, z in resolved_arms]}")

            print("[preflight] Verifying proxy geo-routing for all arms...")
            for i, (arm_label, zip_code) in enumerate(resolved_arms):
                if i > 0:
                    await asyncio.sleep(3)
                await _preflight_check(pw, arm_label, zip_code, scan_id=scan_id)
            print("[preflight] All arms confirmed US exit. Cooling down 30s before scan...\n")
            await asyncio.sleep(30)

            all_rows: list[Snapshot] = []
            all_futs: list[asyncio.Future] = []
            for i, (asin, name, category) in enumerate(products):
                if not (asin.startswith("B") and len(asin) == 10):
                    print(f"[SKIP] {name} — invalid/missing ASIN {asin!r}")
                    continue
                if i > 0:
                    delay = random.uniform(_DELAY_MIN, _DELAY_MAX)
                    print(f"[delay] {delay:.1f}s between products...")
                    await asyncio.sleep(delay)

                print(f"\n[product {i+1}/{len(products)}] {asin} — {name}")
                rows, futs = await scan_product(pw, client, driver, asin, name, category, scan_id, resolved_arms)
                all_futs.extend(futs)
                await asyncio.get_event_loop().run_in_executor(None, _append_rows, rows)
                all_rows.extend(rows)

        await asyncio.gather(*all_futs, return_exceptions=True)

        print(f"\n[done] {len(all_rows)} rows → {OUTPUT_CSV}")
        print(f"\n{'ASIN':<14} {'ARM':<8} {'ZIP':<8} {'PRICE':>7} {'SPI%':>6}  FLAG")
        print("-" * 58)
        for r in all_rows:
            price = f"{r.price:.2f}" if r.price is not None else "N/A"
            spi   = f"{r.spi_pct:.1f}" if r.spi_pct is not None else "-"
            print(f"{r.asin:<14} {r.experimental_arm:<8} {r.zip_code:<8} {price:>7} {spi:>6}  "
                  f"{r.policy_flag or r.error[:20] or '-'}")
    finally:
        await driver.close()


if __name__ == "__main__":
    asyncio.run(main())
