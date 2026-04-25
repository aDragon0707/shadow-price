# ShadowBuyer System Architecture
**Version:** 3.0 — Native Proxy Dict + Forensic VLM Gate + Verified ZIP Coordinates
**Last Sync:** 2026-04-23

---

## Mission

Causal inference: does Amazon's pricing algorithm charge systematically higher prices to customers in low-income ZIP codes?

**Primary Metric:**
```
SPI% = (price_LOW - price_HIGH) / price_HIGH × 100
```

**Causal Control:** Identical `warehouse_indicator` (fulfillment center countdown) across HIGH and LOW arms proves same FC serves both ZIPs → logistics cost cannot explain price delta → observed SPI% is pure algorithmic discrimination signal.

---

## Experimental Design (v3 — Verified Coordinates)

| Arm | ZIP | Location | Income Profile | Stability |
|-----|-----|----------|---------------|-----------|
| HIGH | 94027 | Atherton, CA | >$250K median | 3/3 STABLE |
| LOW | 90011 | South Los Angeles, CA | ~$38K median, food desert | 3/3 STABLE |
| CONTROL | 95834 | Sacramento, CA | ~$101K median (state baseline) | 3/3 STABLE |

ZIPs verified via `network_mapper.py` cold-start probe — Amazon homepage nav-slot used as source of truth (not ipinfo.io).

**SPI Policy Thresholds:**

| SPI% | Flag | Legal Significance |
|------|------|--------------------|
| ≥ 10% | CRITICAL | Prima facie discrimination evidence |
| ≥ 5% | WARNING | Pattern requiring explanation |
| > 0% | MONITOR | Accumulating signal |
| ≤ 0% | OK | No adverse pricing |

---

## Full Data Flow (v3)

```
PRODUCTS list (14 ASINs across 5 categories)
    │
    ▼
main() — ASIN validation (startswith("B") AND len==10)
    │
    ▼
Pre-flight check — ALL 3 arms via _preflight_check(pw, proxy_url, arm_label)
    ipinfo.io/json → assert country=="US" → halt if not
    │
    ▼
scan_product() — 3 arms sequential per ASIN
    │
    ├── [i=0] random.uniform(1.0, 3.0)s startup jitter
    ├── [i>0] random.uniform(3.0, 7.0)s inter-arm delay
    │
    ▼
_fetch_one(playwright, asin, zip_code, proxy_url, arm_label)
    │
    ├── GUARD: empty proxy_url → halt (IP exposure prevention)
    ├── proxy_dict = _parse_proxy_dict(proxy_url)
    │
    ├── launch_persistent_context(
    │     user_data_dir = _profiles/{arm}/,
    │     executable_path = Chrome,
    │     headless = False,
    │     proxy = proxy_dict,          ← native dict, no extension
    │     args = [--disable-blink-features=AutomationControlled,
    │             --no-first-run, --disable-popup-blocking]
    │   )
    │
    ├── add_init_script: webdriver=undefined, hardwareConcurrency=8,
    │                    deviceMemory=8, languages=['en-US','en']
    │
    ├── goto(amazon.com/dp/{asin}) → domcontentloaded
    │
    ├── CAPTCHA handoff: human Enter → 30s dual-condition poll
    │     (captcha_form absent AND #dp present)
    │
    ├── [ALL arms — ZIP injection]:
    │     ├── Escape×2 → _heavy_clear_modals(page)
    │     ├── price_before = _read_price_text(page)   ← RACE CONDITION BASELINE
    │     ├── sniff-first drawer retry (3 × 4s timeout)
    │     ├── fill(zip_code) → submit
    │     ├── _wait_for_price_refresh(page, price_before, timeout=12s)
    │     │     → capture_quality tag
    │     ├── Escape → _heavy_clear_modals(page)
    │     └── _wait_for_price(page) → (html, warn)
    │
    ├── screenshot(full_page=False) → evidence_{ASIN}_{ARM}.png
    │
    └── return (screenshot_bytes, html, error, capture_quality)   ← 4-TUPLE
    │
    ▼
DUAL-TRACK EXTRACTION
    │
    ├── PRIMARY: _vlm_extract(screenshot_bytes, client)
    │     → {visual_extraction: {extracted_zip, extracted_price, currency},
    │         page_state, audit_reasoning}
    │     trust: pixel-level visual truth — SOLE PRICE AUTHORITY
    │
    └── SECONDARY: _ai_extract(html, client)
          → {warehouse_indicator, eta_text, eta_hours, coupon_check,
              seller_name, is_prime, availability, ...}
          trust: structural fields only — price field IGNORED
    │
    ▼
VLM VALIDATION GATE (v3)
    │
    ├── Priority 1: ZIP integrity
    │     IF vlm_zip != target_zip → capture_quality = "DIRTY" → Neo4j BLOCKED
    │     IF page_state IN {CAPTCHA_PRESENT, MODAL_BLOCKING} → "DIRTY"
    │     IF timeout_fallback AND no vlm_zip → "timeout_fallback:zip_unverified"
    │
    └── Priority 2: Price forensic
          IF vlm_price=None AND page_state=OUT_OF_STOCK → "STATUS_OUT_OF_STOCK" ✅
          IF vlm_price=None AND page_state=CLEAN → "STATUS_VISION_FAILED" ❌
    │
    ▼
MERGE (VLM authoritative for price, HTML for structural fields)
    snap.price           = vlm_price          ← None if OOS/vision_failed, intentional
    snap.warehouse_indicator = html_data ONLY ← never VLM
    snap.availability    = OOS tag OR html
    snap.capture_quality = lineage tag
    NOTE: NO html_price fallback — ghost data risk proven in smoke test
    │
    ▼
_compute_spi(snap_low, snap_high)
    spi_pct = (price_LOW - price_HIGH) / price_HIGH × 100
    policy_flag = CRITICAL | WARNING | MONITOR | OK
    OOS arm: SPI not computed (price=None), OOS itself is the finding
    │
check_warehouse_isolation(snap_low, snap_high)
    regex: r"Order within\s+[\d\s\w]+"
    identical match → CAUSAL_PROOF (same FC, logistics cost eliminated)
    │
    ▼
NEO4J WRITE GATE
    is_dirty = (capture_quality=="DIRTY") OR error.startswith("zip_mismatch")
              OR capture_quality=="STATUS_VISION_FAILED"
    IF NOT is_dirty → neo4j_write(snap)
    │
    ▼
_append_rows() — crash-safe per-product CSV append
    sb478_evidence.csv (always written, including errors, DIRTY, OOS rows)
```

---

## Network Layer (v3 — Native Proxy Dict)

```
Decodo Rotating Gateway: gate.decodo.com:7000
Username: user-{BASE}-country-us-zip-{ZIP}-session-{SESSION_ID}
Password: URL-encoded via quote_plus()

_build_proxy_url(zip_code, session_id) → "http://user:pass@gate:7000"
_parse_proxy_dict(proxy_url) → {"server": ..., "username": ..., "password": ...}

Playwright: launch_persistent_context(proxy=proxy_dict, ...)

REMOVED: MV2 Chrome Extension (_create_proxy_auth_extension)
REMOVED: --load-extension, --disable-extensions-except args
REMOVED: _EXT_DIR path

WHY REMOVED: Extension was needed for Fixed Port (pre-emptive auth required).
Rotating gateway with username:password in URL works with native Playwright dict.
Extension added complexity and conflicted with window.chrome stub removal.
```

---

## ZIP Discovery Protocol (network_mapper.py)

```
Purpose: Find Decodo proxy endpoints where Amazon's IP-geo DB assigns
         the exact target demographic ZIP (cold-start inference).

Method:
  FOR each seed_zip IN SEED_ZIPS:
    FOR attempt IN range(PROBE_REPEATS=3):
      proxy = _build_proxy(zip_code=seed_zip, attempt=attempt)
      browser = chromium.launch(headless=True)
      ctx = browser.new_context(proxy=proxy)
      page.goto("https://www.amazon.com")
      raw = page.locator("#nav-global-location-slot").inner_text()
      parse ZIP from raw → record {Requested, Actual_ZIP, Actual_City, Status}
      append to mapping_results.json

Stability verdict:
  STABLE   = all 3 attempts → same actual ZIP
  UNSTABLE = ZIP drifts across attempts
  NO_GEO   = Amazon shows "United States" (IP precision insufficient)

Acceptance criterion (AR-004 resolution):
  Accept if actual_ZIP is demographically equivalent to requested_ZIP
  (same census income bracket, same urban area)
  REJECT if actual_ZIP maps to higher-income area than requested
```

---

## Overlay Clearing: Z-Index Burial

```
_heavy_clear_modals(page):
  Targets: .a-popover-wrapper, .a-overlay-curtain, .a-modal-scroller,
           .a-popover-modal-fixed-height, #a-page>.a-overlay, #sp-cc

  Method: z-index:-9999, pointer-events:none, opacity:0 (CSS only)
          body.classList.remove('a-modal-open')
          body/html: overflow:auto, pointer-events:auto

  REJECTED: removeChild
  WHY: React reconciler holds fiber refs to removed nodes.
       On next state update, reconciler panics → unhandled exception →
       Amazon RUM captures it → bot detection signal.
```

---

## Race Condition Resolution: Price-Stability Polling

```
_wait_for_price_refresh(page, price_before, timeout_s=12):
  Poll _PRICE_SELECTORS.inner_text() every 1s
  IF text != price_before → return "price_refreshed"
  IF timeout → return "timeout_fallback" or "price_node_absent"

  REJECTED: networkidle — Amazon RUM beacon + carousel = never idle
  REJECTED: fixed settle delay — guess vs deterministic DOM observation
  REJECTED: API endpoint interception — Amazon routing mutates frequently
  ADOPTED: price-text delta — O(1) DOM reads, carousel-immune, causal signal only
```

---

## Capture Quality Lineage Schema (v3)

| Tag | Meaning | Neo4j |
|-----|---------|-------|
| `price_refreshed` | ZIP refresh confirmed by price text change | ✅ Written |
| `price_unchanged` | Same price for this ZIP (valid equal pricing) | ✅ Written |
| `timeout_fallback` | No price change in 12s, VLM ZIP confirmed | ✅ Written |
| `timeout_fallback:zip_unverified` | Timeout + no VLM ZIP confirmation | ✅ Written (flagged) |
| `control_ok` | CONTROL arm clean capture | ✅ Written |
| `warn:<msg>` | Price node absent or non-fatal DOM issue | ✅ Written |
| `STATUS_OUT_OF_STOCK` | vlm_price=None + page_state=OUT_OF_STOCK | ✅ Valid signal |
| `STATUS_VISION_FAILED` | vlm_price=None + page_state=CLEAN | ❌ Blocked |
| `DIRTY` | VLM ZIP mismatch or modal blocking | ❌ Blocked |
| `fetch_error` | Browser/proxy failure, no screenshot | ❌ Blocked |

---

## Snapshot Dataclass (25 fields)

```python
scan_id, asin, product_name, category, zip_code, experimental_arm, timestamp
price(float|None)     # VLM only — None for OOS/vision_failed
currency, effective_price, offer_type, seller_name
eta, eta_hours, availability, is_prime, unit_price
warehouse_indicator(str, max 120 chars)   # causal proof field — HTML only
coupon_exists, coupon_value, coupon_type
error(str, max 200 chars)
spi_pct, policy_flag
capture_quality(str)                       # lineage tag
```

---

## Neo4j Graph Schema

```
(:ZipCode {zip, city, label, median_income, food_desert})
(:Product {asin, name, category, policy_priority})
(:Warehouse {indicator})
(:Snapshot {scan_id, price, offer_type, seller_name, eta,
            availability, is_prime, unit_price, warehouse_indicator,
            timestamp, capture_quality})

(:ZipCode)-[:HAS_SNAPSHOT]→(:Snapshot)
(:Product)-[:HAS_SNAPSHOT]→(:Snapshot)
(:ZipCode)-[:SERVED_BY]→(:Warehouse)
```

---

## Key Technical Decisions Log

| ID | Decision | Rejected Alternatives | Reason |
|----|----------|----------------------|--------|
| D1 | Native proxy dict (v3) | Extension MV2, --proxy-server, context.route() | Rotating gateway supports username:password in URL; extension was Fixed Port workaround |
| D2 | Rotating gateway + ZIP injection | Fixed Port static ports | Fixed Port returns random cities (Torrance, San Jose) — no ZIP targeting |
| D3 | Z-index burial for overlays | removeChild, display:none | React fiber corruption → RUM anomaly signal |
| D4 | Price-stability polling | networkidle, fixed delay, API interception | networkidle never fires; fixed delay is a guess; API routing mutates |
| D5 | DIRTY = hard Neo4j block | flag-but-write | Contaminated evidence invalidates causal graph |
| D6 | Remove window.chrome stub | Keep stub | Clobbered extension's chrome.webRequest API (now moot, extension gone) |
| D7 | VLM for price+zip, HTML for warehouse | Pure VLM, pure HTML | VLM pixel-truth for visual fields; HTML string-exact for causal fields |
| D8 | No HTML price fallback | vlm_price ?? html_price | Smoke test: Amazon DOM retains ghost prices for OOS items ($29.98 on unavailable page) |
| D9 | STATUS_OUT_OF_STOCK as valid signal | Discard OOS rows | OOS for low-income ZIP but available for high-income ZIP IS the discrimination finding |
| D10 | Amazon homepage as ZIP source of truth | ipinfo.io/MaxMind | Amazon uses its own IP-geo DB; ipinfo.io diverges from Amazon's actual ZIP assignment |
| D11 | network_mapper.py 3× stability probe | Single probe | Single probe = single IP sample; 3× confirms exit-node consistency |
